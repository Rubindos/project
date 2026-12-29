import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ezdxf
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

# Вертикальная ориентация листа по умолчанию: ширина (X) × высота/длина (Y)
DEFAULT_SHEET_W = 1830.0
DEFAULT_SHEET_H = 2750.0
DEFAULT_CUTTER_D = 4.0
DEFAULT_MARGIN = 10.0
DEFAULT_ALLOW_ROTATE = True
DEFAULT_COMMON_LINE = True
EXTRA_GAP = 0.0
EDGE_MARK_INSET_MM = 20.0

# Настройки G-кода (Mach2 mm)
GCODE_SAFE_Z = 10.0
GCODE_SPINDLE_RPM = 18000
GCODE_FEED_Z = 3000.0
GCODE_FEED_XY = 4500.0
GCODE_PASS_DEPTH = 6.0
GCODE_SPOILBOARD_EPS = 0.3
GCODE_DEFAULT_THICKNESS = 16.0
COMMON_LINE_TOL = 0.05

EDGE_LAYER_PREFIX = "ED_"
NAME_LAYER = "NAME"
LOGO_CANDIDATES = ("логотип черная.jpg", "логотип черная.png", "logo.png", "logo.jpg")

CORNERS = {
    "1": ("BL", "Левый нижний"),
    "2": ("BR", "Правый нижний"),
    "3": ("TL", "Левый верхний"),
    "4": ("TR", "Правый верхний"),
}


@dataclass
class PartTemplate:
    name: str
    qty: int
    thickness: str
    width: float
    height: float
    area: float
    entities: List[dict]
    back_side_name: Optional[str] = None
    edge_sides: List[str] = field(default_factory=list)


@dataclass
class PlacedPart:
    tpl: PartTemplate
    label: str
    angle: int
    x: float
    y: float
    w: float
    h: float


@dataclass
class Segment2D:
    p1: Tuple[float, float]
    p2: Tuple[float, float]
    is_shared: bool = False
    normal: Tuple[float, float] = (0.0, 0.0)


def is_contour_layer(layer: str) -> bool:
    return bool(re.match(r"^FK_\d+", layer.strip(), re.IGNORECASE)) or layer.upper() == "CONTOUR"


def extract_thickness(layer: str) -> Optional[str]:
    m = re.match(r"^FK_(\d+)", layer.strip(), re.IGNORECASE)
    return m.group(1) if m else None


def is_edge_layer(layer: str) -> bool:
    return layer.strip().upper().startswith(EDGE_LAYER_PREFIX)


def parse_qty_from_name(name: str) -> int:
    m = re.match(r"^I_\d+_(\d+)$", name.strip(), re.IGNORECASE)
    return int(m.group(1)) if m else 1


def parse_back_side_base_name(name: str) -> Optional[str]:
    m = re.match(r"^(I_\d+)_[OО]_(\d+)$", name.strip(), re.IGNORECASE)
    if m:
        return f"{m.group(1)}_{m.group(2)}"
    return None


def clean_poly_points(pts: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    cleaned: List[Tuple[float, float]] = []
    for p in pts:
        if not cleaned or math.hypot(p[0] - cleaned[-1][0], p[1] - cleaned[-1][1]) > 1e-6:
            cleaned.append(p)
    if len(cleaned) > 2 and math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-6:
        cleaned.pop()
    return cleaned


def detect_edge_sides(entities: List[dict], width: float, height: float) -> List[str]:
    if width <= 0 or height <= 0:
        return []
    tol_x = max(5.0, width * 0.05)
    tol_y = max(5.0, height * 0.05)
    found = set()

    def check_segment(p1: Tuple[float, float], p2: Tuple[float, float]) -> None:
        mx = (p1[0] + p2[0]) / 2.0
        my = (p1[1] + p2[1]) / 2.0
        dx = abs(p2[0] - p1[0])
        dy = abs(p2[1] - p1[1])
        if dx >= dy:
            if my <= tol_y:
                found.add("Низ")
            elif my >= height - tol_y:
                found.add("Верх")
        else:
            if mx <= tol_x:
                found.add("Лево")
            elif mx >= width - tol_x:
                found.add("Право")

    for item in entities:
        if not is_edge_layer(item["layer"]):
            continue
        if item["type"] == "LINE":
            check_segment(item["start"], item["end"])
        elif item["type"] == "LWPOLYLINE":
            pts = item["points"]
            for i in range(len(pts) - 1):
                check_segment(pts[i], pts[i + 1])
            if item.get("closed") and len(pts) > 2:
                check_segment(pts[-1], pts[0])

    order = ["Верх", "Низ", "Лево", "Право"]
    return [s for s in order if s in found]


def load_part(dxf_path: Path) -> PartTemplate:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()

    raw_entities: List[dict] = []
    contour_xs: List[float] = []
    contour_ys: List[float] = []
    fallback_xs: List[float] = []
    fallback_ys: List[float] = []
    part_name = dxf_path.stem
    thickness: Optional[str] = None

    for e in msp:
        etype = e.dxftype()
        layer = e.dxf.layer
        contour = is_contour_layer(layer)
        edge = is_edge_layer(layer)
        ignore_extent = (layer == NAME_LAYER) or edge

        if contour and thickness is None:
            thickness = extract_thickness(layer)

        if etype == "MTEXT" and layer == NAME_LAYER:
            part_name = e.text.strip() or part_name
            raw_entities.append({
                "type": "MTEXT",
                "layer": layer,
                "text": e.text,
                "insert": (float(e.dxf.insert.x), float(e.dxf.insert.y)),
                "height": float(e.dxf.char_height),
            })
        elif etype == "CIRCLE":
            cx, cy, r = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            raw_entities.append({"type": "CIRCLE", "layer": layer, "center": (cx, cy), "radius": r})
            if not ignore_extent:
                fallback_xs.extend([cx - r, cx + r])
                fallback_ys.extend([cy - r, cy + r])
            if contour:
                contour_xs.extend([cx - r, cx + r])
                contour_ys.extend([cy - r, cy + r])
        elif etype == "LWPOLYLINE":
            pts = clean_poly_points([(float(p[0]), float(p[1])) for p in e.get_points()])
            closed = bool(getattr(e, "closed", False)) or (contour and len(pts) >= 3)
            raw_entities.append({"type": "LWPOLYLINE", "layer": layer, "points": pts, "closed": closed})
            if contour:
                for x, y in pts:
                    contour_xs.append(x)
                    contour_ys.append(y)
            elif not ignore_extent:
                for x, y in pts:
                    fallback_xs.append(x)
                    fallback_ys.append(y)
        elif etype == "LINE":
            p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
            p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
            raw_entities.append({"type": "LINE", "layer": layer, "start": p1, "end": p2})
            if contour:
                contour_xs.extend([p1[0], p2[0]])
                contour_ys.extend([p1[1], p2[1]])
            elif not ignore_extent:
                fallback_xs.extend([p1[0], p2[0]])
                fallback_ys.extend([p1[1], p2[1]])

    xs = contour_xs if contour_xs else fallback_xs
    ys = contour_ys if contour_ys else fallback_ys
    if not xs or not ys:
        raise ValueError(f"Не удалось определить габариты детали в {dxf_path.name}")

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx, dy = -min_x, -min_y

    for item in raw_entities:
        if item["type"] == "CIRCLE":
            item["center"] = (item["center"][0] + dx, item["center"][1] + dy)
        elif item["type"] == "LWPOLYLINE":
            item["points"] = [(x + dx, y + dy) for x, y in item["points"]]
        elif item["type"] == "LINE":
            item["start"] = (item["start"][0] + dx, item["start"][1] + dy)
            item["end"] = (item["end"][0] + dx, item["end"][1] + dy)
        elif item["type"] == "MTEXT":
            item["insert"] = (item["insert"][0] + dx, item["insert"][1] + dy)

    width = max_x - min_x
    height = max_y - min_y
    area = width * height
    qty = parse_qty_from_name(part_name)
    edge_sides = detect_edge_sides(raw_entities, width, height)
    return PartTemplate(part_name, qty, thickness or "unknown", width, height, area, raw_entities, edge_sides=edge_sides)


def merge_back_sides(templates: List[PartTemplate]) -> List[PartTemplate]:
    by_name = {t.name.upper(): t for t in templates}
    merged: List[PartTemplate] = []
    skipped_backs = set()

    for t in templates:
        base_name = parse_back_side_base_name(t.name)
        if base_name and base_name.upper() in by_name:
            front = by_name[base_name.upper()]
            front.back_side_name = t.name
            skipped_backs.add(t.name.upper())
            print(f"Объединено: {t.name} -> обратная сторона детали {front.name}")

    for t in templates:
        if t.name.upper() not in skipped_backs:
            merged.append(t)

    return merged


def transform_point(
    pt: Tuple[float, float],
    angle_deg: float,
    tx: float,
    ty: float,
    cx: float,
    cy: float,
) -> Tuple[float, float]:
    if angle_deg == 0:
        return (pt[0] + tx, pt[1] + ty)
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    x, y = pt[0] - cx, pt[1] - cy
    return (x * cos_a - y * sin_a + cx + tx, x * sin_a + y * cos_a + cy + ty)


def apply_corner_mirror(
    placed: List[PlacedPart],
    corner_code: str,
    sheet_w: float,
    sheet_h: float,
) -> List[PlacedPart]:
    if corner_code == "BL":
        return placed
    out: List[PlacedPart] = []
    for p in placed:
        nx = sheet_w - (p.x + p.w) if "R" in corner_code else p.x
        ny = sheet_h - (p.y + p.h) if "T" in corner_code else p.y
        out.append(PlacedPart(p.tpl, p.label, p.angle, nx, ny, p.w, p.h))
    return out


class MaxRectsSheet:
    def __init__(self, width: float, height: float, gap: float, heuristic: str = "STRIP_Y"):
        self.width = width
        self.height = height
        self.gap = gap
        self.heuristic = heuristic
        self.free_rects: List[Tuple[float, float, float, float]] = [(0.0, 0.0, width, height)]
        self.placed: List[PlacedPart] = []

    def _current_max_x(self) -> float:
        if not self.placed:
            return 0.0
        return max(p.x + p.w + self.gap for p in self.placed)

    def _contact_score(self, x: float, y: float, w: float, h: float) -> float:
        score = 0.0
        eps = 1.0
        if x <= eps or x + w >= self.width - eps:
            score += h
        if y <= eps or y + h >= self.height - eps:
            score += w
        for p in self.placed:
            px, py, pw, ph = p.x, p.y, p.w + self.gap, p.h + self.gap
            if abs(px + pw - x) <= eps or abs(x + w - px) <= eps:
                score += max(0.0, min(y + h, py + ph) - max(y, py))
            if abs(py + ph - y) <= eps or abs(y + h - py) <= eps:
                score += max(0.0, min(x + w, px + pw) - max(x, px))
        return score

    def try_place(self, tpl: PartTemplate, label: str, allow_rotate: bool) -> bool:
        req_w = tpl.width + self.gap
        req_h = tpl.height + self.gap
        angles = (0, 90) if allow_rotate else (0,)

        best_score = None
        best_rect = None
        best_angle = 0
        best_w = 0.0
        best_h = 0.0
        cur_max_x = self._current_max_x()

        for fx, fy, fw, fh in self.free_rects:
            for angle in angles:
                rw, rh = (req_w, req_h) if angle == 0 else (req_h, req_w)
                if rw <= fw + 1e-6 and rh <= fh + 1e-6:
                    leftover_h = abs(fw - rw)
                    leftover_v = abs(fh - rh)
                    short_side = min(leftover_h, leftover_v)
                    long_side = max(leftover_h, leftover_v)
                    area_fit = fw * fh - rw * rh
                    new_right = max(cur_max_x, fx + rw)

                    if self.heuristic == "STRIP_Y":
                        score = (new_right, fx, fy, short_side)
                    elif self.heuristic == "LEFT_BL":
                        score = (fx, fy, short_side, long_side)
                    elif self.heuristic == "BSSF_X":
                        score = (new_right, short_side, long_side, fx, fy)
                    elif self.heuristic == "BLSF_X":
                        score = (new_right, long_side, short_side, fx, fy)
                    elif self.heuristic == "BAF_X":
                        score = (new_right, area_fit, short_side, fx, fy)
                    elif self.heuristic == "CP_X":
                        cp = self._contact_score(fx, fy, rw, rh)
                        score = (new_right, -cp, fx, fy)
                    elif self.heuristic == "BSSF":
                        score = (short_side, long_side, fx, fy)
                    else:
                        score = (area_fit, short_side, fx, fy)

                    if best_score is None or score < best_score:
                        best_score = score
                        best_rect = (fx, fy, rw, rh)
                        best_angle = angle
                        best_w = tpl.width if angle == 0 else tpl.height
                        best_h = tpl.height if angle == 0 else tpl.width

        if best_rect is None:
            return False

        px, py, pw, ph = best_rect
        self._split_free_rects(px, py, pw, ph)
        self._prune_free_rects()
        self.placed.append(PlacedPart(tpl, label, best_angle, px, py, best_w, best_h))
        return True

    def _split_free_rects(self, px: float, py: float, pw: float, ph: float) -> None:
        new_free: List[Tuple[float, float, float, float]] = []
        pr = px + pw
        pt = py + ph

        for fx, fy, fw, fh in self.free_rects:
            fr = fx + fw
            ft = fy + fh
            if px >= fr - 1e-6 or pr <= fx + 1e-6 or py >= ft - 1e-6 or pt <= fy + 1e-6:
                new_free.append((fx, fy, fw, fh))
                continue

            if px > fx + 1e-6:
                new_free.append((fx, fy, px - fx, fh))
            if pr < fr - 1e-6:
                new_free.append((pr, fy, fr - pr, fh))
            if py > fy + 1e-6:
                new_free.append((fx, fy, fw, py - fy))
            if pt < ft - 1e-6:
                new_free.append((fx, pt, fw, ft - pt))

        self.free_rects = new_free

    def _prune_free_rects(self) -> None:
        pruned: List[Tuple[float, float, float, float]] = []
        n = len(self.free_rects)
        for i in range(n):
            ax, ay, aw, ah = self.free_rects[i]
            ar, at = ax + aw, ay + ah
            contained = False
            for j in range(n):
                if i == j:
                    continue
                bx, by, bw, bh = self.free_rects[j]
                if ax >= bx - 1e-6 and ay >= by - 1e-6 and ar <= bx + bw + 1e-6 and at <= by + bh + 1e-6:
                    contained = True
                    break
            if not contained:
                pruned.append((ax, ay, aw, ah))
        self.free_rects = pruned


def _run_packing(
    instances: List[Tuple[PartTemplate, str]],
    sheet_w: float,
    sheet_h: float,
    gap: float,
    margin: float,
    allow_rotate: bool,
    heuristic: str,
) -> Tuple[List[List[PlacedPart]], List[str]]:
    usable_w = sheet_w - 2 * margin + gap
    usable_h = sheet_h - 2 * margin + gap
    sheets: List[MaxRectsSheet] = []
    unplaced: List[str] = []

    for tpl, label in instances:
        fits_0 = tpl.width + 2 * margin <= sheet_w + 1e-6 and tpl.height + 2 * margin <= sheet_h + 1e-6
        fits_90 = allow_rotate and (
            tpl.height + 2 * margin <= sheet_w + 1e-6 and tpl.width + 2 * margin <= sheet_h + 1e-6
        )
        if not (fits_0 or fits_90):
            unplaced.append(label)
            continue

        placed_ok = False
        for sheet in sheets:
            if sheet.try_place(tpl, label, allow_rotate):
                placed_ok = True
                break

        if not placed_ok:
            new_sheet = MaxRectsSheet(usable_w, usable_h, gap, heuristic=heuristic)
            if new_sheet.try_place(tpl, label, allow_rotate):
                sheets.append(new_sheet)
            else:
                unplaced.append(label)

    result = [
        [PlacedPart(p.tpl, p.label, p.angle, p.x + margin, p.y + margin, p.w, p.h) for p in s.placed]
        for s in sheets
    ]
    return result, unplaced


def nest_parts_auto_best(
    templates: List[PartTemplate],
    sheet_w: float,
    sheet_h: float,
    cutter_d: float,
    margin: float,
    allow_rotate: bool,
    corner_code: str,
    common_line: bool = DEFAULT_COMMON_LINE,
) -> Tuple[List[List[PlacedPart]], List[str]]:
    gap = 0.0 if common_line else max(0.0, cutter_d + EXTRA_GAP)
    base_instances = [(t, f"{t.name}#{i + 1}") for t in templates for i in range(t.qty)]

    sort_strategies = [
        ("AREA", lambda x: (x[0].area, max(x[0].width, x[0].height))),
        ("MAX_SIDE", lambda x: (max(x[0].width, x[0].height), x[0].area)),
        ("MIN_SIDE", lambda x: (min(x[0].width, x[0].height), x[0].area)),
        ("PERIMETER", lambda x: (x[0].width + x[0].height, x[0].area)),
        ("WIDTH", lambda x: (x[0].width, x[0].height)),
        ("HEIGHT", lambda x: (x[0].height, x[0].width)),
        ("GROUP_WIDTH", lambda x: (round(x[0].width / 10.0), x[0].height, x[0].area)),
        ("GROUP_HEIGHT", lambda x: (round(x[0].height / 10.0), x[0].width, x[0].area)),
        ("RATIO", lambda x: (max(x[0].width, x[0].height) / max(1.0, min(x[0].width, x[0].height)), x[0].area)),
    ]
    heuristics = ["STRIP_Y", "LEFT_BL", "BSSF_X", "BAF_X", "BLSF_X", "CP_X", "BSSF", "BAF"]

    best_score = None
    best_sheets: List[List[PlacedPart]] = []
    best_unplaced: List[str] = []
    best_name = ""

    for s_name, key_fn in sort_strategies:
        ordered = sorted(base_instances, key=key_fn, reverse=True)
        for h_name in heuristics:
            sheets, unplaced = _run_packing(ordered, sheet_w, sheet_h, gap, margin, allow_rotate, h_name)
            last_sheet_max_x = 0.0
            last_sheet_fill = 0.0
            if sheets:
                last_parts = sheets[-1]
                last_sheet_max_x = max((p.x + p.w) for p in last_parts) / sheet_w
                last_sheet_fill = sum(p.tpl.area for p in last_parts) / (sheet_w * sheet_h)
            score = (len(unplaced), len(sheets), last_sheet_max_x, -last_sheet_fill)
            if best_score is None or score < best_score:
                best_score = score
                best_sheets = sheets
                best_unplaced = unplaced
                best_name = f"{s_name}+{h_name}"

    mode_lbl = "ОБЩИЙ РЕЗ (gap=0)" if common_line else f"РАЗДЕЛЬНЫЙ РЕЗ (gap={gap:.1f})"
    print(f"Выбран алгоритм: {best_name} | {mode_lbl} | Листов: {len(best_sheets)}")
    final_sheets = [apply_corner_mirror(s, corner_code, sheet_w, sheet_h) for s in best_sheets]
    return final_sheets, best_unplaced


def _poly_signed_area(pts: List[Tuple[float, float]]) -> float:
    area = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return 0.5 * area


def _z_passes(target_z: float, step_z: float) -> List[float]:
    total = abs(target_z)
    n_passes = max(1, math.ceil(total / max(0.5, step_z)))
    return [-round(total * i / n_passes, 3) for i in range(1, n_passes + 1)]


def _rect_segments_with_normals(pts: List[Tuple[float, float]]) -> List[Segment2D]:
    pts = clean_poly_points(pts)
    if len(pts) < 3:
        return []
    ccw = _poly_signed_area(pts) > 0
    out_sign = -1.0 if ccw else 1.0
    segs: List[Segment2D] = []
    n = len(pts)
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length <= 1e-4:
            continue
        nx = out_sign * (dy / length)
        ny = out_sign * (-dx / length)
        segs.append(Segment2D(a, b, is_shared=False, normal=(nx, ny)))
    return segs


def _overlap_1d(a1: float, a2: float, b1: float, b2: float) -> Optional[Tuple[float, float]]:
    lo = max(min(a1, a2), min(b1, b2))
    hi = min(max(a1, a2), max(b1, b2))
    if hi - lo > COMMON_LINE_TOL:
        return (lo, hi)
    return None


def _build_cut_segments_with_centerline(
    placed: List[PlacedPart],
    cutter_d: float,
    common_line: bool,
) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    cutter_r = cutter_d / 2.0
    part_segs: List[Tuple[int, Segment2D]] = []

    for p_idx, p in enumerate(placed):
        tpl = p.tpl
        cx, cy = tpl.width / 2.0, tpl.height / 2.0
        tx, ty = p.x + p.w / 2.0 - cx, p.y + p.h / 2.0 - cy
        for item in tpl.entities:
            if item["type"] != "LWPOLYLINE" or not is_contour_layer(item["layer"]):
                continue
            pts = [transform_point(pt, p.angle, tx, ty, cx, cy) for pt in item["points"]]
            for seg in _rect_segments_with_normals(pts):
                part_segs.append((p_idx, seg))

    if not common_line:
        out: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
        for _, seg in part_segs:
            ox, oy = seg.normal[0] * cutter_r, seg.normal[1] * cutter_r
            out.append(((seg.p1[0] + ox, seg.p1[1] + oy), (seg.p2[0] + ox, seg.p2[1] + oy)))
        return out

    n = len(part_segs)
    used_shared = [False] * n
    centerline_cuts: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []

    for i in range(n):
        idx_i, s1 = part_segs[i]
        if used_shared[i]:
            continue
        x1a, y1a = s1.p1
        x1b, y1b = s1.p2
        horiz1 = abs(y1a - y1b) <= COMMON_LINE_TOL and abs(x1a - x1b) > COMMON_LINE_TOL
        vert1 = abs(x1a - x1b) <= COMMON_LINE_TOL and abs(y1a - y1b) > COMMON_LINE_TOL
        if not (horiz1 or vert1):
            continue

        for j in range(i + 1, n):
            idx_j, s2 = part_segs[j]
            if idx_i == idx_j or used_shared[j]:
                continue
            x2a, y2a = s2.p1
            x2b, y2b = s2.p2

            if horiz1 and abs(y2a - y2b) <= COMMON_LINE_TOL and abs(x2a - x2b) > COMMON_LINE_TOL:
                if abs(y1a - y2a) <= COMMON_LINE_TOL:
                    ov = _overlap_1d(x1a, x1b, x2a, x2b)
                    if ov:
                        mid_y = 0.5 * (y1a + y2a)
                        dir_y = 1.0 if s1.normal[1] >= 0 else -1.0
                        cut_y = mid_y + dir_y * cutter_r
                        centerline_cuts.append(((ov[0], cut_y), (ov[1], cut_y)))
                        used_shared[i] = True
                        used_shared[j] = True
                        break

            if vert1 and abs(x2a - x2b) <= COMMON_LINE_TOL and abs(y2a - y2b) > COMMON_LINE_TOL:
                if abs(x1a - x2a) <= COMMON_LINE_TOL:
                    ov = _overlap_1d(y1a, y1b, y2a, y2b)
                    if ov:
                        mid_x = 0.5 * (x1a + x2a)
                        dir_x = 1.0 if s1.normal[0] >= 0 else -1.0
                        cut_x = mid_x + dir_x * cutter_r
                        centerline_cuts.append(((cut_x, ov[0]), (cut_x, ov[1])))
                        used_shared[i] = True
                        used_shared[j] = True
                        break

    final_segments: List[Tuple[Tuple[float, float], Tuple[float, float]]] = list(centerline_cuts)
    for i, (_, seg) in enumerate(part_segs):
        if used_shared[i]:
            continue
        ox, oy = seg.normal[0] * cutter_r, seg.normal[1] * cutter_r
        final_segments.append(((seg.p1[0] + ox, seg.p1[1] + oy), (seg.p2[0] + ox, seg.p2[1] + oy)))

    return final_segments


def _chain_segments(
    segments: List[Tuple[Tuple[float, float], Tuple[float, float]]],
    tol: float = COMMON_LINE_TOL,
) -> List[List[Tuple[float, float]]]:
    unused = list(segments)
    chains: List[List[Tuple[float, float]]] = []

    while unused:
        a, b = unused.pop(0)
        chain = [a, b]
        extended = True
        while extended:
            extended = False
            end_pt = chain[-1]
            for idx, (s1, s2) in enumerate(unused):
                if math.hypot(s1[0] - end_pt[0], s1[1] - end_pt[1]) <= tol:
                    chain.append(s2)
                    unused.pop(idx)
                    extended = True
                    break
                if math.hypot(s2[0] - end_pt[0], s2[1] - end_pt[1]) <= tol:
                    chain.append(s1)
                    unused.pop(idx)
                    extended = True
                    break
        chains.append(chain)

    return chains


def export_gcode_mach2(
    placed: List[PlacedPart],
    thickness: str,
    sheet_idx: int,
    cutter_d: float,
    out_dir: Path,
    common_line: bool = DEFAULT_COMMON_LINE,
) -> Path:
    prefix = f"{thickness}mm_sheet_{sheet_idx}" if thickness != "unknown" else f"sheet_{sheet_idx}"
    out_nc = out_dir / f"nested_{prefix}.nc"

    try:
        thick_mm = float(thickness)
    except (TypeError, ValueError):
        thick_mm = GCODE_DEFAULT_THICKNESS

    target_z = -(thick_mm + GCODE_SPOILBOARD_EPS)
    z_list = _z_passes(target_z, GCODE_PASS_DEPTH)
    cutter_r = cutter_d / 2.0

    lines: List[str] = [
        "G90",
        "G49",
        f"M3 S{GCODE_SPINDLE_RPM}",
        f"G0 Z{GCODE_SAFE_Z:.3f}",
    ]

    for p in placed:
        tpl = p.tpl
        cx, cy = tpl.width / 2.0, tpl.height / 2.0
        tx, ty = p.x + p.w / 2.0 - cx, p.y + p.h / 2.0 - cy
        for item in tpl.entities:
            if item["type"] != "CIRCLE" or is_contour_layer(item["layer"]) or is_edge_layer(item["layer"]):
                continue
            hx, hy = transform_point(item["center"], p.angle, tx, ty, cx, cy)
            r = float(item["radius"])
            lines.append(f"G0 X{hx:.3f} Y{hy:.3f}")
            lines.append("G0 Z2.000")
            if r <= cutter_r + 0.2:
                for z in z_list:
                    lines.append(f"G1 Z{z:.3f} F{GCODE_FEED_Z:.0f}")
            else:
                eff_r = max(0.1, r - cutter_r)
                segs = 24
                for z in z_list:
                    lines.append(f"G1 Z{z:.3f} F{GCODE_FEED_Z:.0f}")
                    for k in range(segs + 1):
                        ang = 2.0 * math.pi * k / segs
                        px = hx + eff_r * math.cos(ang)
                        py = hy + eff_r * math.sin(ang)
                        lines.append(f"G1 X{px:.3f} Y{py:.3f} F{GCODE_FEED_XY:.0f}")
            lines.append(f"G0 Z{GCODE_SAFE_Z:.3f}")

    segments = _build_cut_segments_with_centerline(placed, cutter_d, common_line=common_line)
    chains = _chain_segments(segments)

    for chain in chains:
        sx, sy = chain[0]
        lines.append(f"G0 X{sx:.3f} Y{sy:.3f}")
        lines.append("G0 Z2.000")
        for z in z_list:
            lines.append(f"G1 Z{z:.3f} F{GCODE_FEED_Z:.0f}")
            for x, y in chain[1:]:
                lines.append(f"G1 X{x:.3f} Y{y:.3f} F{GCODE_FEED_XY:.0f}")
        lines.append(f"G0 Z{GCODE_SAFE_Z:.3f}")

    lines.extend([
        f"G0 Z{GCODE_SAFE_Z:.3f}",
        "G0 X0.000 Y0.000",
        "M05",
        "M02",
    ])

    out_nc.write_text("\n".join(lines) + "\n", encoding="ascii")
    print(
        f"G-код: {out_nc.name} (цепочек: {len(chains)}, сдвиг по центру: {cutter_r:.1f} мм, "
        f"конечный Z={target_z:.3f})"
    )
    return out_nc


def find_logo_image():
    for name in LOGO_CANDIDATES:
        p = Path(name)
        if p.exists():
            try:
                return mpimg.imread(str(p))
            except Exception:
                return None
    return None


def _draw_inset_edge_tick(
    ax,
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    part_center: Tuple[float, float],
    part_min_side: float,
    inset_mm: float = EDGE_MARK_INSET_MM,
) -> None:
    mx = (p1[0] + p2[0]) / 2.0
    my = (p1[1] + p2[1]) / 2.0
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    seg_len = math.hypot(dx, dy)
    if seg_len <= 1e-3:
        return

    ux, uy = dx / seg_len, dy / seg_len
    nx1, ny1 = -uy, ux
    nx2, ny2 = uy, -ux

    to_cx = part_center[0] - mx
    to_cy = part_center[1] - my
    if nx1 * to_cx + ny1 * to_cy >= nx2 * to_cx + ny2 * to_cy:
        nx, ny = nx1, ny1
    else:
        nx, ny = nx2, ny2

    safe_inset = min(inset_mm, max(3.0, part_min_side * 0.35))
    smx = mx + nx * safe_inset
    smy = my + ny * safe_inset
    half_tick = min(seg_len * 0.25, 45.0)
    ax.plot(
        [smx - ux * half_tick, smx + ux * half_tick],
        [smy - uy * half_tick, smy + uy * half_tick],
        linewidth=3.5,
        color="black",
        zorder=6,
    )


def export_labels_bw_png(
    placed: List[PlacedPart],
    prefix: str,
    thickness: str,
    sheet_idx: int,
    sheet_w: float,
    sheet_h: float,
    out_dir: Path,
) -> None:
    if not placed:
        return

    logo_img = find_logo_image()
    out_labels = out_dir / f"labels_bw_{prefix}.png"
    cols = 3
    rows = math.ceil(len(placed) / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 3.8, rows * 4.8))
    axes_list = [axes] if (rows == 1 and cols == 1) else list(axes.flat)

    th_text = f"{thickness} мм" if thickness != "unknown" else "-"

    for idx, ax in enumerate(axes_list):
        if idx >= len(placed):
            ax.axis("off")
            continue

        target = placed[idx]
        ax.set_xlim(0, sheet_w)
        ax.set_ylim(0, sheet_h)
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])

        ax.add_patch(
            Rectangle((0, 0), sheet_w, sheet_h, fill=True, facecolor="white", edgecolor="black", linewidth=1.2)
        )

        for p in placed:
            if p is target:
                continue
            ax.add_patch(
                Rectangle((p.x, p.y), p.w, p.h, fill=True, facecolor="white", edgecolor="#999999", linewidth=0.5, zorder=2)
            )

        tpl = target.tpl
        cx, cy = tpl.width / 2.0, tpl.height / 2.0
        tx, ty = target.x + target.w / 2.0 - cx, target.y + target.h / 2.0 - cy
        part_center = (target.x + target.w / 2.0, target.y + target.h / 2.0)
        part_min_side = min(target.w, target.h)

        ax.add_patch(
            Rectangle((target.x, target.y), target.w, target.h, fill=True, facecolor="#e6e6e6", edgecolor="black", linewidth=1.1, zorder=3)
        )

        for item in tpl.entities:
            edge = is_edge_layer(item["layer"])
            if item["type"] == "LWPOLYLINE":
                pts = [transform_point(pt, target.angle, tx, ty, cx, cy) for pt in item["points"]]
                if not pts:
                    continue
                closed = item.get("closed", True)
                if edge:
                    for i in range(len(pts) - 1):
                        _draw_inset_edge_tick(ax, pts[i], pts[i + 1], part_center, part_min_side, EDGE_MARK_INSET_MM)
                    if closed and len(pts) > 2:
                        _draw_inset_edge_tick(ax, pts[-1], pts[0], part_center, part_min_side, EDGE_MARK_INSET_MM)
                elif is_contour_layer(item["layer"]):
                    plot_pts = pts + [pts[0]] if closed else pts
                    ax.plot([pt[0] for pt in plot_pts], [pt[1] for pt in plot_pts], linewidth=1.1, color="black", zorder=4)
            elif item["type"] == "LINE":
                p1 = transform_point(item["start"], target.angle, tx, ty, cx, cy)
                p2 = transform_point(item["end"], target.angle, tx, ty, cx, cy)
                if edge:
                    _draw_inset_edge_tick(ax, p1, p2, part_center, part_min_side, EDGE_MARK_INSET_MM)
                elif is_contour_layer(item["layer"]):
                    ax.plot([p1[0], p2[0]], [p1[1], p2[1]], linewidth=1.1, color="black", zorder=4)

        back_info = f" (обр.: {tpl.back_side_name})" if tpl.back_side_name else ""
        edge_info = ", ".join(tpl.edge_sides) if tpl.edge_sides else "нет"
        ax.set_title(
            f"{target.label}{back_info}\n"
            f"{int(round(tpl.width))}×{int(round(tpl.height))} мм | Лист {sheet_idx} ({th_text})\n"
            f"Кромка: {edge_info}",
            fontsize=7.5,
            fontweight="bold",
            pad=10,
            loc="left",
        )

        if logo_img is not None:
            ax_logo = ax.inset_axes([0.60, 1.02, 0.40, 0.14])
            ax_logo.imshow(logo_img)
            ax_logo.axis("off")

    plt.tight_layout()
    plt.savefig(str(out_labels), dpi=200, bbox_inches="tight")
    plt.close(fig)
    print(f"Ч/Б бирки: {out_labels.name} ({len(placed)} шт.)")


def export_sheet(
    placed: List[PlacedPart],
    thickness: str,
    sheet_idx: int,
    sheet_w: float,
    sheet_h: float,
    cutter_d: float,
    common_line: bool,
    out_dir: Path,
) -> None:
    prefix = f"{thickness}mm_sheet_{sheet_idx}" if thickness != "unknown" else f"sheet_{sheet_idx}"
    out_dxf = out_dir / f"nested_{prefix}.dxf"
    out_png = out_dir / f"nested_{prefix}.png"

    doc = ezdxf.new("R2000")
    msp = doc.modelspace()

    msp.add_lwpolyline(
        [(0, 0), (sheet_w, 0), (sheet_w, sheet_h), (0, sheet_h)],
        close=True,
        dxfattribs={"layer": "SHEET"},
    )

    used_area = sum(p.tpl.area for p in placed)
    fill_pct = (used_area / (sheet_w * sheet_h)) * 100.0 if sheet_w * sheet_h > 0 else 0.0

    fig, ax = plt.subplots(figsize=(7.5, 11.0))
    ax.set_xlim(0, sheet_w)
    ax.set_ylim(0, sheet_h)
    ax.set_aspect("equal")
    ax.plot([0, sheet_w, sheet_w, 0, 0], [0, 0, sheet_h, sheet_h, 0], color="black", linewidth=1.0)
    th_title = f"{thickness} мм" if thickness != "unknown" else "без толщины"
    ax.set_title(
        f"Лист {sheet_idx} ({th_title}) | {int(sheet_w)}×{int(sheet_h)} мм | "
        f"Деталей: {len(placed)} | Заполнение: {fill_pct:.1f}%"
    )

    for p in placed:
        tpl = p.tpl
        cx, cy = tpl.width / 2, tpl.height / 2
        tx, ty = p.x + p.w / 2 - cx, p.y + p.h / 2 - cy

        for item in tpl.entities:
            layer = item["layer"]
            edge = is_edge_layer(layer)
            if item["type"] == "CIRCLE":
                center = transform_point(item["center"], p.angle, tx, ty, cx, cy)
                msp.add_circle(center, item["radius"], dxfattribs={"layer": layer})
                ax.add_patch(plt.Circle(center, item["radius"], fill=False, linewidth=0.5, color="gray"))
            elif item["type"] == "LWPOLYLINE":
                pts = [transform_point(pt, p.angle, tx, ty, cx, cy) for pt in item["points"]]
                if not pts:
                    continue
                closed = item.get("closed", False)
                msp.add_lwpolyline(pts, close=closed, dxfattribs={"layer": layer})
                plot_pts = pts + [pts[0]] if closed else pts
                if edge:
                    ax.plot([pt[0] for pt in plot_pts], [pt[1] for pt in plot_pts], linewidth=1.6, linestyle="--", color="red")
                else:
                    ax.plot([pt[0] for pt in plot_pts], [pt[1] for pt in plot_pts], linewidth=1.1, color="#1f77b4")
            elif item["type"] == "LINE":
                p1 = transform_point(item["start"], p.angle, tx, ty, cx, cy)
                p2 = transform_point(item["end"], p.angle, tx, ty, cx, cy)
                msp.add_line(p1, p2, dxfattribs={"layer": layer})
                if edge:
                    ax.plot([p1[0], p2[0]], [p1[1], p2[1]], linewidth=1.6, linestyle="--", color="red")
                else:
                    ax.plot([p1[0], p2[0]], [p1[1], p2[1]], linewidth=1.0, color="#1f77b4")
            elif item["type"] == "MTEXT":
                pos = transform_point(item["insert"], p.angle, tx, ty, cx, cy)
                height = item["height"] if item["height"] > 0 else 10.0
                msp.add_mtext(
                    item["text"],
                    dxfattribs={"layer": layer, "char_height": height, "insert": pos},
                )

        text_lbl = f"{p.label}\n(обр. {tpl.back_side_name})" if tpl.back_side_name else p.label
        ax.text(p.x + p.w / 2, p.y + p.h / 2, text_lbl, ha="center", va="center", fontsize=6.0)

    doc.saveas(str(out_dxf))
    plt.tight_layout()
    plt.savefig(str(out_png), dpi=200)
    plt.close(fig)
    print(f"Сохранено: {out_dxf.name}, {out_png.name} (деталей: {len(placed)}, заполнение: {fill_pct:.1f}%)")

    export_labels_bw_png(placed, prefix, thickness, sheet_idx, sheet_w, sheet_h, out_dir)
    export_gcode_mach2(placed, thickness, sheet_idx, cutter_d, out_dir, common_line=common_line)


def ask_float(prompt: str, default: float) -> float:
    raw = input(f"{prompt} [{default}]: ").strip()
    return float(raw.replace(",", ".")) if raw else default


if __name__ == "__main__":
    print("=== Экономный авто-нестинг БАЗИС + G-код Mach2 (с поддержкой общего реза) ===")
    sheet_w = ask_float("Ширина листа по X (мм)", DEFAULT_SHEET_W)
    sheet_h = ask_float("Высота/длина листа по Y (мм)", DEFAULT_SHEET_H)
    cutter_d = ask_float("Диаметр фрезы (мм)", DEFAULT_CUTTER_D)
    margin = ask_float("Отступ от краев листа (мм)", DEFAULT_MARGIN)
    rot_raw = input(
        f"Разрешить поворот на 90°? (y/n) [{'y' if DEFAULT_ALLOW_ROTATE else 'n'}]: "
    ).strip().lower()
    allow_rotate = DEFAULT_ALLOW_ROTATE if not rot_raw else rot_raw in ("y", "yes", "д", "да", "1")

    cl_raw = input(
        f"Общий рез стыкующихся линий (gap=0)? (y/n) [{'y' if DEFAULT_COMMON_LINE else 'n'}]: "
    ).strip().lower()
    common_line = DEFAULT_COMMON_LINE if not cl_raw else cl_raw in ("y", "yes", "д", "да", "1")

    print("С какого угла начинать раскладку?")
    for k, (_, title) in CORNERS.items():
        print(f"  {k} - {title}")
    c_raw = input("Выбор [1]: ").strip()
    corner_code, corner_title = CORNERS.get(c_raw, CORNERS["1"])
    print(f"Старт: {corner_title}")

    in_dir = Path("dxf_in")
    files_map = (
        {p.resolve(): p for p in in_dir.iterdir() if p.is_file() and p.suffix.lower() == ".dxf"}
        if in_dir.exists()
        else {}
    )
    files = sorted(files_map.values())
    if not files:
        print("В папке dxf_in не найдены DXF-файлы.")
        raise SystemExit(1)

    templates = [load_part(f) for f in files]
    templates = merge_back_sides(templates)

    by_thickness: Dict[str, List[PartTemplate]] = defaultdict(list)
    for tpl in templates:
        by_thickness[tpl.thickness].append(tpl)

    out_dir = Path(".")
    total_sheets = 0
    for thickness in sorted(by_thickness.keys()):
        group = by_thickness[thickness]
        sheets, unplaced = nest_parts_auto_best(
            group,
            sheet_w,
            sheet_h,
            cutter_d,
            margin,
            allow_rotate=allow_rotate,
            corner_code=corner_code,
            common_line=common_line,
        )
        total_sheets += len(sheets)
        for idx, sheet_parts in enumerate(sheets, start=1):
            export_sheet(sheet_parts, thickness, idx, sheet_w, sheet_h, cutter_d, common_line, out_dir)
        if unplaced:
            print(f"[{thickness} мм] Не влезли даже на пустой лист:", unplaced)

    print(f"Всего листов: {total_sheets}")