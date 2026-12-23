"""Deterministic stream layout planning; coordinates are desktop pixels."""
import math

CAPACITIES = {"tv": 1, "comm": 1, "widescreen": 6, "secondary": 4, "laptop": 4, "gpc": 12}


def optimal_grid_shape(width: int, height: int, count: int) -> tuple[int, int]:
    """Choose (max_columns, rows) maximizing total balanced-row 16:9 video area for count streams."""
    if count <= 1:
        return (1, 1)
    best_shape = (1, count)
    best_score = None
    for rows in range(1, count + 1):
        base, extra = divmod(count, rows)
        row_counts = [base + (1 if r < extra else 0) for r in range(rows)]
        cell_h = height / rows
        total_area = 0.0
        min_area = float("inf")
        for rc in row_counts:
            cell_w = width / rc
            video_w = min(cell_w, cell_h * 16.0 / 9.0)
            area = video_w * (video_w * 9.0 / 16.0)
            total_area += area * rc
            min_area = min(min_area, area)
        # Prefer largest total 16:9 video area across balanced rows, then largest minimum tile, then fewer rows on landscape.
        score = (round(total_area, 1), round(min_area, 1), -rows if width >= height else -max(row_counts))
        if best_score is None or score > best_score:
            best_score = score
            best_shape = (max(row_counts), rows)
    return best_shape


def optimal_max_streams(width: int, height: int, min_tile_width: int = 640, cap: int = 12) -> int:
    """Largest stream count (1..cap) whose optimal 16:9 tile stays at least min_tile_width px wide."""
    cap = max(1, min(int(cap), 16))
    best = 1
    for n in range(1, cap + 1):
        cols, rows = optimal_grid_shape(width, height, n)
        video_w = min(width / cols, (height / rows) * 16.0 / 9.0)
        if video_w >= min_tile_width:
            best = n
    return best


def _plan_spotlight(region: dict, selected: list[str], name: str) -> list[dict]:
    """Hero slot 0 enlarged (~60-67%), remaining games tiled cleanly along right and bottom."""
    n = len(selected)
    if n == 0:
        return []
    ox, oy, w, h = region["x"], region["y"], region["width"], region["height"]
    if n == 1:
        return [{"stream_id": selected[0], "display": name, "x": ox, "y": oy, "width": w, "height": h}]
    out = []
    if n <= 4:
        hero_w = w * 2 // 3
        out.append({"stream_id": selected[0], "display": name, "x": ox, "y": oy, "width": hero_w, "height": h})
        side = selected[1:]
        for i, sid in enumerate(side):
            y0 = h * i // len(side)
            y1 = h * (i + 1) // len(side)
            out.append({"stream_id": sid, "display": name, "x": ox + hero_w, "y": oy + y0, "width": w - hero_w, "height": y1 - y0})
        return out
    if n <= 8:
        hero_w = w * 2 // 3
        hero_h = h * 2 // 3
        out.append({"stream_id": selected[0], "display": name, "x": ox, "y": oy, "width": hero_w, "height": hero_h})
        right = selected[1:3]
        for i, sid in enumerate(right):
            y0 = hero_h * i // len(right)
            y1 = hero_h * (i + 1) // len(right)
            out.append({"stream_id": sid, "display": name, "x": ox + hero_w, "y": oy + y0, "width": w - hero_w, "height": y1 - y0})
        bottom = selected[3:]
        for i, sid in enumerate(bottom):
            x0 = w * i // len(bottom)
            x1 = w * (i + 1) // len(bottom)
            out.append({"stream_id": sid, "display": name, "x": ox + x0, "y": oy + hero_h, "width": x1 - x0, "height": h - hero_h})
        return out
    # 9..12 streams: 60%x60% hero, 2-column right rail spanning full height, bottom strip under hero.
    hero_w = w * 3 // 5
    hero_h = h * 3 // 5
    out.append({"stream_id": selected[0], "display": name, "x": ox, "y": oy, "width": hero_w, "height": hero_h})
    rest = selected[1:]
    bottom_count = 3 if n >= 10 else 2
    right = rest[:-bottom_count]
    bottom = rest[-bottom_count:]
    r_cols = 2
    r_rows = math.ceil(len(right) / r_cols)
    rw = w - hero_w
    for i, sid in enumerate(right):
        row, col = divmod(i, r_cols)
        row_cols = min(r_cols, len(right) - row * r_cols)
        x0 = rw * col // row_cols
        x1 = rw * (col + 1) // row_cols
        y0 = h * row // r_rows
        y1 = h * (row + 1) // r_rows
        out.append({"stream_id": sid, "display": name, "x": ox + hero_w + x0, "y": oy + y0, "width": x1 - x0, "height": y1 - y0})
    for i, sid in enumerate(bottom):
        x0 = hero_w * i // len(bottom)
        x1 = hero_w * (i + 1) // len(bottom)
        out.append({"stream_id": sid, "display": name, "x": ox + x0, "y": oy + hero_h, "width": x1 - x0, "height": h - hero_h})
    return out


def plan_layout(displays: dict, display: str, mode: str, stream_ids: list[str]) -> list[dict]:
    if mode not in ("grid", "side-by-side", "focus", "spotlight"):
        raise ValueError("mode must be grid, side-by-side, focus, or spotlight")
    names = [n for n in ("widescreen", "laptop", "secondary") if n in displays] if display == "dock" else [display]
    if len(set(stream_ids)) != len(stream_ids):
        raise ValueError("stream_ids must be unique")
    regions = []
    for name in names:
        if name not in CAPACITIES or name not in displays:
            raise ValueError(f"Display {name!r} is not configured")
        region = displays[name]
        if not isinstance(region, dict) or any(type(region.get(k)) is not int for k in ("x", "y", "width", "height")):
            raise ValueError(f"Display {name!r} requires integer x/y/width/height")
        if region["width"] <= 0 or region["height"] <= 0:
            raise ValueError("Display dimensions must be positive")
        limit=region.get("max_streams",CAPACITIES[name])
        if type(limit)is not int or not 1<=limit<=(4 if name=="tv" else CAPACITIES[name]):raise ValueError("Invalid display stream limit")
        limit=min(limit,CAPACITIES[name])
        capacity = limit if mode in ("grid", "spotlight") else min(limit,2 if mode == "side-by-side" else 1)
        regions.append((name, region, capacity))
    if not regions:raise ValueError("No connected displays available for this layout")
    if len(stream_ids) > sum(r[2] for r in regions):
        raise ValueError("Too many selected streams for this layout")
    result = []
    remaining = list(stream_ids)
    for name, region, capacity in regions:
        selected, remaining = remaining[:capacity], remaining[capacity:]
        if mode == "spotlight":
            result.extend(_plan_spotlight(region, selected, name))
            continue
        if name == "gpc":
            n = len(selected)
            if n == 0:
                continue
            columns, rows = optimal_grid_shape(region["width"], region["height"], n)
            # Distribute streams evenly across rows (e.g. 10 -> 3,3,2,2) so there are zero empty holes.
            base_per_row, extra = divmod(n, rows)
            row_counts = [base_per_row + (1 if r < extra else 0) for r in range(rows)]
            idx = 0
            for row, row_columns in enumerate(row_counts):
                y0 = region["height"] * row // rows
                y1 = region["height"] * (row + 1) // rows
                for col in range(row_columns):
                    sid = selected[idx]
                    idx += 1
                    x0 = region["width"] * col // row_columns
                    x1 = region["width"] * (col + 1) // row_columns
                    result.append({"stream_id": sid, "display": name, "x": region["x"] + x0,
                                   "y": region["y"] + y0, "width": x1 - x0, "height": y1 - y0})
            continue
        # The second monitor never shows a 3-up grid: three streams use 2x2 with one empty cell.
        n = 4 if name == "secondary" and len(selected) == 3 else len(selected)
        columns = 1 if n <= 1 or region["height"] > region["width"] else (3 if n > 4 else 2)
        rows = (n + columns - 1) // columns
        for i, sid in enumerate(selected):
            row, col = divmod(i, columns)
            # Fill a partial final row evenly as well; no unused half-cell.
            row_columns = min(columns, n - row * columns)
            x0 = region["width"] * col // row_columns
            x1 = region["width"] * (col + 1) // row_columns
            # Row height follows its stream count, keeping partial-row areas equal.
            y0 = region["height"] * (row * columns) // n
            y1 = region["height"] * (row * columns + row_columns) // n
            result.append({"stream_id": sid, "display": name, "x": region["x"] + x0,
                           "y": region["y"] + y0, "width": x1 - x0, "height": y1 - y0})
    return result
