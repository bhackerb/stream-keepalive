"""Hermetic unit tests for off-hours isolated stream sandbox."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import stream_sandbox as sb
from playback_reliability import PlaybackReliability


class StreamSandboxTests(unittest.IsolatedAsyncioTestCase):
    def test_ad_url_filter_and_embed_unwrap(self):
        self.assertTrue(sb.is_blocked_ad_url("https://ads.doubleclick.net/pixel"))
        self.assertTrue(sb.is_blocked_ad_url("https://budgetezy.org/pop"))
        self.assertFalse(sb.is_blocked_ad_url("https://streamer.st/embed/nhl/cgy-dal"))
        self.assertEqual(
            sb.unwrap_embed_url("https://hitcast.click/totview.php?src=https://daddylive1.cx/my/stream-12.php"),
            "https://daddylive1.cx/my/stream-12.php",
        )

    def test_extract_candidate_probe_urls_prefers_clean_embeds_and_events(self):
        html = '''
        <a href="/events/dallas-stars-vs-calgary-flames">Stars vs Flames</a>
        <a href="https://doubleclick.net/embed/ad">Ad</a>
        '''
        self.assertEqual(
            sb.extract_candidate_probe_urls("https://totalsport-ek.st/", html),
            ["https://totalsport-ek.st/events/dallas-stars-vs-calgary-flames"],
        )
        inner = '<a href="https://hitcast.click/totview.php?src=https://embedcenter.st/embed/ch57.php">Link</a>'
        self.assertEqual(
            sb.extract_candidate_probe_urls("https://totalsport-ek.st/events/x", inner),
            ["https://embedcenter.st/embed/ch57.php"],
        )

    async def test_busy_guard_skips_run_when_live_streams_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_probe = AsyncMock()
            report = await sb.run_sandbox(
                mode="both",
                base_dir=base,
                probe_fn=fake_probe,
                idle_fn=AsyncMock(return_value=(False, "Active streams on: gpc (5 stream(s))")),
            )
            self.assertTrue(report["skipped"])
            self.assertIn("gpc", report["skip_reason"])
            self.assertEqual(report["probes_run"], 0)
            fake_probe.assert_not_called()
            saved = json.loads((base / "sandbox-report.json").read_text())
            self.assertTrue(saved["skipped"])

    def test_candidate_promotion_threshold_and_reliability_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hist = base / "sandbox-history.jsonl"
            rows = [
                {"at": 1000, "kind": "candidate", "site": "totalsport-ek.st", "label": "TotalSportek", "outcome": "playing", "seconds_to_play": 7.5, "resolution": "1280x720", "buffering_pct": 0.0, "ads_blocked": 2},
                {"at": 2000, "kind": "candidate", "site": "totalsport-ek.st", "label": "TotalSportek", "outcome": "playing", "seconds_to_play": 8.2, "resolution": "1280x720", "buffering_pct": 1.0, "ads_blocked": 1},
                {"at": 3000, "kind": "candidate", "site": "totalsport-ek.st", "label": "TotalSportek", "outcome": "playing", "seconds_to_play": 6.8, "resolution": "1280x720", "buffering_pct": 0.0, "ads_blocked": 3},
                {"at": 3100, "kind": "candidate", "site": "flaky.example", "label": "Flaky", "outcome": "no_video", "ads_blocked": 0},
                {"at": 3200, "kind": "provider", "name": "ppv", "outcome": "playing", "seconds_to_play": 5.0, "buffering_pct": 0.0, "resolution": "1280x720"},
            ]
            hist.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            provs, cands = sb.summarize_history(hist)
            self.assertEqual(provs["ppv"]["pass_rate"], 100.0)
            by_site = {c["site"]: c for c in cands}
            self.assertTrue(by_site["totalsport-ek.st"]["ready_to_promote"])
            self.assertFalse(by_site["flaky.example"]["ready_to_promote"])

            rel = PlaybackReliability(base / "playback-reliability.json")
            import time as _time
            sb.record_sandbox_reliability(rel, "matchora", "hockey", "https://matchora.st/e/1",
                                          {"outcome": "playing", "playing_seconds": 25.0, "buffering_seconds": 0.0, "seconds_to_play": 6.0},
                                          _time.time())
            rel.save(force=True)
            reloaded = PlaybackReliability(base / "playback-reliability.json")
            self.assertEqual(len(reloaded.rows), 1)
            row = next(iter(reloaded.rows.values()))
            self.assertEqual(row["provider"], "matchora")
            self.assertEqual(row["playing"], 25.0)


if __name__ == "__main__":
    unittest.main()
