"""Hermetic unit tests for Windows display probing, Win32 placement, and optimal GPC grids."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from display_layout import optimal_grid_shape, optimal_max_streams, plan_layout
from display_probe import bind_displays, probe_displays
from manual_layout import validate_manual_layout, manual_placements
from native_host import launch_allowed, GECKO_ID, NAME
from session_planner import validate_spec
import win32_windows


class OptimalGridTests(unittest.TestCase):
    def test_4k_grid_shapes_maximize_16_9_area(self):
        self.assertEqual(optimal_grid_shape(3840, 2160, 1), (1, 1))
        self.assertEqual(optimal_grid_shape(3840, 2160, 2), (2, 1))
        self.assertEqual(optimal_grid_shape(3840, 2160, 4), (2, 2))
        self.assertEqual(optimal_grid_shape(3840, 2160, 6), (3, 2))
        self.assertEqual(optimal_grid_shape(3840, 2160, 9), (3, 3))
        self.assertEqual(optimal_grid_shape(3840, 2160, 12), (4, 3))

    def test_ultrawide_8_up_uses_4x2_for_larger_16_9_tiles(self):
        self.assertEqual(optimal_grid_shape(3440, 1440, 8), (4, 2))

    def test_optimal_max_streams_scales_with_resolution(self):
        self.assertEqual(optimal_max_streams(1920, 1080), 9)
        self.assertEqual(optimal_max_streams(2560, 1600), 12)
        self.assertEqual(optimal_max_streams(3024, 1964), 12)
        self.assertEqual(optimal_max_streams(3840, 2160), 12)
        self.assertEqual(optimal_max_streams(1280, 720), 4)

    def test_gpc_plan_layout_9_and_12_streams_stay_within_bounds(self):
        displays = {"gpc": {"x": 0, "y": 0, "width": 3840, "height": 2160, "max_streams": 12}}
        for n in (1, 2, 4, 6, 7, 8, 9, 12):
            ids = [f"g{i}" for i in range(n)]
            placed = plan_layout(displays, "gpc", "grid", ids)
            self.assertEqual(len(placed), n)
            for p in placed:
                self.assertGreaterEqual(p["x"], 0)
                self.assertGreaterEqual(p["y"], 0)
                self.assertLessEqual(p["x"] + p["width"], 3840)
                self.assertLessEqual(p["y"] + p["height"], 2160)
                self.assertGreater(p["width"], 0)
                self.assertGreater(p["height"], 0)
        # 9-up on 4K gives exact 1280x720 cells.
        placed9 = plan_layout(displays, "gpc", "grid", [f"g{i}" for i in range(9)])
        self.assertTrue(all(p["width"] == 1280 and p["height"] == 720 for p in placed9))

    def test_gpc_manual_layout_and_session_spec(self):
        displays = {"gpc": {"x": 0, "y": 0, "width": 3024, "height": 1964, "max_streams": 12}}
        spec = validate_spec({"sports": ["hockey"], "display": "gpc"})
        self.assertEqual(spec["display"], "gpc")
        layout = validate_manual_layout(
            {"presets": {"gpc": 9}, "assignments": [{"game_id": f"game-{i}", "display": "gpc", "slot": i} for i in range(9)]},
            displays,
        )
        placed = manual_placements(layout, displays, {f"game-{i}" for i in range(9)})
        self.assertEqual(len(placed), 9)


class Win32ProbeAndPlacementTests(unittest.IsolatedAsyncioTestCase):
    def test_bind_displays_primary_and_auto_capacity(self):
        outputs = [
            {"name": r"\\.\DISPLAY1", "connected": True, "enabled": True, "primary": False, "x": 0, "y": 0, "width": 3440, "height": 1440},
            {"name": r"\\.\DISPLAY2", "connected": True, "enabled": True, "primary": True, "x": 3440, "y": 0, "width": 3024, "height": 1964},
        ]
        displays, availability = bind_displays({"gpc": {"output": "primary", "auto_capacity": True, "max_streams": 12}}, outputs)
        self.assertEqual(availability, {"gpc": "connected"})
        self.assertEqual(displays["gpc"]["output"], r"\\.\DISPLAY2")
        self.assertEqual(displays["gpc"]["width"], 3024)
        self.assertEqual(displays["gpc"]["max_streams"], 12)

    def test_bind_displays_auto_capacity_caps_smaller_display(self):
        outputs = [{"name": r"\\.\DISPLAY1", "connected": True, "enabled": True, "primary": True, "x": 0, "y": 0, "width": 1920, "height": 1080}]
        displays, _ = bind_displays({"gpc": {"output": "primary", "auto_capacity": True, "max_streams": 12}}, outputs)
        self.assertEqual(displays["gpc"]["max_streams"], 9)

    async def test_probe_displays_win32_backend(self):
        fake = [{"name": r"\\.\DISPLAY1", "connected": True, "enabled": True, "primary": True, "x": 0, "y": 0, "width": 3840, "height": 2160}]
        with patch("win32_windows.probe_monitors", return_value=fake):
            res = await probe_displays({"gpc": {"output": "primary", "auto_capacity": True}}, preferred_backend="win32")
        self.assertEqual(res["state"], "available")
        self.assertEqual(res["backend"], "win32")
        self.assertEqual(res["displays"]["gpc"]["width"], 3840)

    async def test_win32_arrange_windows_tags_moves_verifies_and_restores_title(self):
        titles = {"g1": "Blues vs Lightning", "g2": "Canadiens vs Blue Jackets"}
        pages = {}
        for sid in titles:
            def make_page(s):
                async def get_title():
                    return titles[s]
                async def evaluate(_src, val):
                    titles[s] = val
                return SimpleNamespace(title=get_title, evaluate=evaluate)
            pages[sid] = SimpleNamespace(page=make_page(sid))
        placements = [
            {"stream_id": "g1", "display": "gpc", "x": 0, "y": 0, "width": 1920, "height": 2160},
            {"stream_id": "g2", "display": "gpc", "x": 1920, "y": 0, "width": 1920, "height": 2160},
        ]
        moved = {}
        def fake_find(markers):
            return {m: 100 + i for i, m in enumerate(markers)}
        def fake_move(hwnd, bounds, borderless=True):
            moved[hwnd] = (bounds["x"], bounds["y"], bounds["width"], bounds["height"], borderless)
        def fake_rect(hwnd):
            return moved[hwnd][:4]
        with patch.object(win32_windows, "find_windows_by_markers", side_effect=fake_find), \
             patch.object(win32_windows, "move_window", side_effect=fake_move), \
             patch.object(win32_windows, "get_window_rect", side_effect=fake_rect):
            res = await win32_windows.arrange_windows(pages, placements, borderless=True)
        self.assertTrue(res["success"])
        self.assertEqual(len(moved), 2)
        self.assertEqual(titles["g1"], "Blues vs Lightning")
        self.assertEqual(titles["g2"], "Canadiens vs Blue Jackets")

    def test_native_host_launch_allowed_windows_args(self):
        self.assertTrue(launch_allowed([f"C:\\Users\\Ben\\stream-keepalive\\build\\{NAME}.firefox.json", GECKO_ID]))
        self.assertFalse(launch_allowed(["C:\\evil.json", GECKO_ID]))

    def test_spotlight_layout_hero_and_non_overlapping_tiles(self):
        displays = {"gpc": {"x": 0, "y": 0, "width": 2560, "height": 1600, "max_streams": 12}}
        for n in (1, 2, 4, 6, 8, 9, 12):
            ids = [f"g{i}" for i in range(n)]
            placed = plan_layout(displays, "gpc", "spotlight", ids)
            self.assertEqual(len(placed), n)
            for p in placed:
                self.assertGreaterEqual(p["x"], 0)
                self.assertGreaterEqual(p["y"], 0)
                self.assertLessEqual(p["x"] + p["width"], 2560)
                self.assertLessEqual(p["y"] + p["height"], 1600)
                self.assertGreater(p["width"], 0)
                self.assertGreater(p["height"], 0)
            # Zero pairwise overlap
            for i in range(len(placed)):
                a = placed[i]
                for j in range(i + 1, len(placed)):
                    b = placed[j]
                    overlap = (a["x"] < b["x"] + b["width"] and b["x"] < a["x"] + a["width"]
                               and a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"])
                    self.assertFalse(overlap, f"Overlap for n={n}: {a} vs {b}")
            if n > 1:
                hero_area = placed[0]["width"] * placed[0]["height"]
                for side in placed[1:]:
                    self.assertGreater(hero_area, side["width"] * side["height"])

    def test_manual_layout_preserves_spotlight_style(self):
        displays = {"gpc": {"x": 0, "y": 0, "width": 2560, "height": 1600, "max_streams": 12}}
        layout = validate_manual_layout({
            "presets": {"gpc": 6},
            "layout_style": "spotlight",
            "assignments": [{"game_id": f"g{i}", "display": "gpc", "slot": i} for i in range(6)],
        }, displays)
        self.assertEqual(layout.get("layout_style"), "spotlight")
        placed = manual_placements(layout, displays, {f"g{i}" for i in range(6)})
        self.assertEqual(placed[0]["width"], 2560 * 2 // 3)
        self.assertEqual(placed[0]["height"], 1600 * 2 // 3)

    def test_gpc_5_and_10_games_fill_100_percent_with_balanced_rows(self):
        displays = {"gpc": {"x": 0, "y": 0, "width": 2560, "height": 1600, "max_streams": 12}}
        for n, expected_rows in ((5, [3, 2]), (7, [3, 2, 2]), (10, [4, 3, 3])):
            placed = plan_layout(displays, "gpc", "grid", [f"g{i}" for i in range(n)])
            total_area = sum(p["width"] * p["height"] for p in placed)
            self.assertEqual(total_area, 2560 * 1600)
            by_y = {}
            for p in placed:
                by_y.setdefault(p["y"], []).append(p)
            self.assertEqual([len(by_y[y]) for y in sorted(by_y)], expected_rows)

    def test_matchora_and_streamfree_mirrors_updated(self):
        from catalog_providers import PROVIDERS
        by_name = {p.name: p for p in PROVIDERS}
        self.assertIn("https://matchora.st/api/v1/schedule?watchable=1", by_name["matchora"].urls)
        self.assertIn("https://strmfree.pk/api/v1/streams", by_name["streamfree"].urls)

    def test_dynamic_gpc_display_preserves_session_and_manual_layout_on_reload(self):
        import json, tempfile
        from pathlib import Path
        from regular_browser import RegularBrowserKeeper

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "regular-session.json"
            state_file.write_text(json.dumps({
                "session": {"id": "sess1", "group_id": "a" * 32, "group_epoch": 34, "spec": {"sports": ["hockey"], "browser": "firefox", "display": "gpc"}, "until_ms": 0},
                "manual_layout": {
                    "presets": {"gpc": 5},
                    "assignments": [{"game_id": f"g{i}", "display": "gpc", "slot": i} for i in range(5)],
                },
                "group_epochs": {"a" * 32: 34},
                "streams": {},
            }))
            cfg = {
                "session": {"state_file": str(state_file), "max_open_streams": 12},
                "layout": {"backend": "win32", "displays": {"gpc": {"output": "primary", "auto_capacity": True, "min_tile_width": 640, "max_streams": 12}}},
            }
            keeper = RegularBrowserKeeper(cfg)
            self.assertIsNotNone(keeper.session)
            self.assertEqual(keeper.session["group_id"], "a" * 32)
            self.assertEqual(keeper.session["group_epoch"], 34)
            self.assertEqual(keeper.manual_layout["presets"], {"gpc": 5})
            self.assertEqual(keeper.errors, [])


if __name__ == "__main__":
    unittest.main()
