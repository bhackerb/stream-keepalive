"""Deterministic stream layout planning; coordinates are desktop pixels."""
import math

CAPACITIES = {"tv": 1, "comm": 1, "widescreen": 6, "secondary": 4, "laptop": 4, "gpc": 12}


def optimal_grid_shape(width: int, height: int, count: int) -> tuple[int, int]:
    """Choose (columns, rows) maximizing fitted 16:9 video area for count streams."""
    if count <= 1:
        return (1, 1)
    best_shape = (1, count)
    best_score = (-1.0, -1, 0)
    for cols in range(1, count + 1):
        rows = math.ceil(count / cols)
        cell_w = width / cols
        cell_h = height / rows
        video_w = min(cell_w, cell_h * 16.0 / 9.0)
        video_area = video_w * (video_w * 9.0 / 16.0)
        empty_cells = cols * rows - count
        # Prefer largest 16:9 video area, then fewest empty cells, then fewer rows on landscape.
        score = (round(video_area, 2), -empty_cells, -rows if width >= height else -cols)
        if score > best_score:
            best_score = score
            best_shape = (cols, rows)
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


def plan_layout(displays: dict, display: str, mode: str, stream_ids: list[str]) -> list[dict]:
    if mode not in ("grid", "side-by-side", "focus"):
        raise ValueError("mode must be grid, side-by-side, or focus")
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
        capacity = limit if mode == "grid" else min(limit,2 if mode == "side-by-side" else 1)
        regions.append((name, region, capacity))
    if not regions:raise ValueError("No connected displays available for this layout")
    if len(stream_ids) > sum(r[2] for r in regions):
        raise ValueError("Too many selected streams for this layout")
    result = []
    remaining = list(stream_ids)
    for name, region, capacity in regions:
        selected, remaining = remaining[:capacity], remaining[capacity:]
        if name == "gpc":
            n = len(selected)
            columns, rows = optimal_grid_shape(region["width"], region["height"], n)
            for i, sid in enumerate(selected):
                row, col = divmod(i, columns)
                row_columns = min(columns, n - row * columns)
                x0 = region["width"] * col // row_columns
                x1 = region["width"] * (col + 1) // row_columns
                y0 = region["height"] * row // rows
                y1 = region["height"] * (row + 1) // rows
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
