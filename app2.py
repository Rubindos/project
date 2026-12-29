# ==============================================================================
# БЛОК 1. НАСТРОЙКИ И КОНСТАНТЫ
# ==============================================================================
import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ezdxf
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
import webview
from flask import Flask, jsonify, request, send_file
from matplotlib.patches import Rectangle

app = Flask(__name__)

BASE_DIR = Path(".")
DXF_IN_DIR = BASE_DIR / "dxf_in"
OUT_DIR = BASE_DIR / "out_ui"
ORDER_FILE = OUT_DIR / "cut_order.json"
LAYER_PROFILES_FILE = OUT_DIR / "layer_profiles.json"
REMNANTS_FILE = OUT_DIR / "remnants.json"

DEFAULT_SHEET_W = 1830.0
DEFAULT_SHEET_H = 2750.0
DEFAULT_CUTTER_D = 4.0
DEFAULT_PART_GAP = 4.0
DEFAULT_MARGIN = 10.0
EDGE_MARK_INSET_MM = 20.0
LOGO_CANDIDATES = ("логотип черная.jpg", "логотип черная.png", "logo.png", "logo.jpg")
EPS = 1e-6

ALLOWED_STRATEGIES = ("contour_out", "contour_in", "pocket_offset", "drill")

DEFAULT_LAYER_RULE = {
    "strategy": "pocket_offset",
    "direction": "CCW",
    "depth": 12.5,
    "pass_depth": 6.0,
    "feed_z": 4500.0,
    "feed_xy": 4300.0,
    "rpm": 18000,
    "stepover_pct": 50.0,
    "allowance": -0.1,
    "pocket_start": "inside",
    "spiral_entry": False,
}


# ==============================================================================
# БЛОК 2. ЧТЕНИЕ DXF И РАБОТА С ДЕТАЛЯМИ / КРОМКОЙ / ОБОРОТОМ
# ==============================================================================
@dataclass
class PartTemplate:
    name: str
    qty: int
    thickness: str
    width: float
    height: float
    area: float
    contours: List[Tuple[str, List[Tuple[float, float]]]]
    holes: List[Tuple[str, float, float, float]] = field(default_factory=list)
    back_holes: List[Tuple[str, float, float, float]] = field(default_factory=list)
    back_source: Optional[str] = None
    layers: List[str] = field(default_factory=list)
    edge_sides: List[str] = field(default_factory=list)


@dataclass
class PlacedPart:
    uid: str
    name: str
    label: str
    thickness: str
    angle: int
    x: float
    y: float
    w: float
    h: float
    contours: List[Tuple[str, List[Tuple[float, float]]]]
    holes: List[Tuple[str, float, float, float]]
    back_holes: List[Tuple[str, float, float, float]] = field(default_factory=list)
    back_source: Optional[str] = None
    edge_sides: List[str] = field(default_factory=list)


def is_back_side_name(name: str) -> bool:
    return bool(re.search(r"_O(?:_|$)", name.strip(), re.IGNORECASE))


def base_part_key(name: str) -> str:
    s = re.sub(r"_O(?=_|$)", "", name.strip(), flags=re.IGNORECASE)
    s = re.sub(r"__+", "_", s).strip("_")
    return s.upper()


def is_contour_layer(layer: str) -> bool:
    return bool(re.match(r"^FK_\d+", layer.strip(), re.IGNORECASE)) or layer.upper() == "CONTOUR"


def extract_thickness(layer: str) -> Optional[str]:
    m = re.match(r"^FK_(\d+)", layer.strip(), re.IGNORECASE)
    return m.group(1) if m else None


def is_edge_layer(layer: str) -> bool:
    return layer.strip().upper().startswith("ED_")


def parse_qty_from_name(name: str) -> int:
    m = re.match(r"^I_\d+(?:_O)?_(\d+)$", name.strip(), re.IGNORECASE)
    return int(m.group(1)) if m else 1


def clean_poly(pts: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-6:
            out.append(p)
    if len(out) > 2 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= 1e-6:
        out.pop()
    return out


def detect_edge_sides(
    edge_segments: List[Tuple[Tuple[float, float], Tuple[float, float]]],
    width: float,
    height: float,
) -> List[str]:
    if width <= 0 or height <= 0:
        return []
    tol_x = max(5.0, width * 0.05)
    tol_y = max(5.0, height * 0.05)
    found = set()
    for p1, p2 in edge_segments:
        mx, my = (p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0
        if abs(p2[0] - p1[0]) >= abs(p2[1] - p1[1]):
            if my <= tol_y:
                found.add("Низ")
            elif my >= height - tol_y:
                found.add("Верх")
        else:
            if mx <= tol_x:
                found.add("Лево")
            elif mx >= width - tol_x:
                found.add("Право")
    return [s for s in ("Верх", "Низ", "Лево", "Право") if s in found]


def rotate_edge_sides(sides: List[str], angle: int) -> List[str]:
    if not sides or (angle % 360) == 0:
        return list(sides)
    turns = (angle % 360) // 90
    rot_map = {"Право": "Верх", "Верх": "Лево", "Лево": "Низ", "Низ": "Право"}
    cur = list(sides)
    for _ in range(turns):
        cur = [rot_map.get(s, s) for s in cur]
    return [s for s in ("Верх", "Низ", "Лево", "Право") if s in cur]


def default_rule_for_layer(layer: str) -> dict:
    u = layer.strip().upper()
    if is_contour_layer(u):
        return {
            **DEFAULT_LAYER_RULE,
            "strategy": "contour_out",
            "direction": "CCW",
            "depth": 16.3,
            "pass_depth": 6.0,
            "feed_z": 3000.0,
            "feed_xy": 4500.0,
            "allowance": 0.0,
            "spiral_entry": False,
        }
    if u.startswith("Z_"):
        parts = u.split("_")
        depth = 12.5
        if len(parts) >= 3:
            try:
                depth = float(parts[-1].replace(",", "."))
            except ValueError:
                depth = 12.5
        return {
            **DEFAULT_LAYER_RULE,
            "strategy": "pocket_offset",
            "direction": "CCW",
            "depth": depth,
            "pass_depth": min(3.0, depth) if depth > 0 else 3.0,
            "feed_z": 4500.0,
            "feed_xy": 4300.0,
            "allowance": -0.1,
            "pocket_start": "inside",
            "spiral_entry": False,
        }
    return {
        **DEFAULT_LAYER_RULE,
        "strategy": "drill",
        "direction": "CCW",
        "depth": 10.0,
        "pass_depth": 10.0,
        "feed_z": 2500.0,
        "feed_xy": 4000.0,
        "allowance": 0.0,
        "pocket_start": "inside",
        "spiral_entry": False,
    }


def normalize_rule(rule: dict) -> dict:
    merged = {**DEFAULT_LAYER_RULE, **(rule or {})}
    if merged.get("strategy") not in ALLOWED_STRATEGIES:
        merged["strategy"] = "pocket_offset"
    merged["spiral_entry"] = bool(merged.get("spiral_entry", False))
    return merged


def load_part(dxf_path: Path) -> PartTemplate:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    part_name = dxf_path.stem
    thickness: Optional[str] = None
    contours: List[Tuple[str, List[Tuple[float, float]]]] = []
    holes: List[Tuple[str, float, float, float]] = []
    edge_segs: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    layers_set = set()
    xs, ys = [], []

    for e in msp:
        etype = e.dxftype()
        layer = (e.dxf.layer or "0").strip()
        u_layer = layer.upper()
        if not is_edge_layer(u_layer) and u_layer not in ("NAME", "SHEET"):
            layers_set.add(u_layer)

        if etype == "MTEXT" and u_layer == "NAME":
            part_name = e.text.strip() or part_name
        elif etype == "CIRCLE":
            cx, cy, r = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            if not is_contour_layer(layer) and not is_edge_layer(layer):
                holes.append((u_layer, cx, cy, r))
        elif etype == "LWPOLYLINE":
            pts = clean_poly([(float(p[0]), float(p[1])) for p in e.get_points()])
            if is_contour_layer(layer) and len(pts) >= 3:
                if thickness is None:
                    thickness = extract_thickness(layer)
                contours.append((u_layer, pts))
                for x, y in pts:
                    xs.append(x)
                    ys.append(y)
            elif is_edge_layer(layer) and len(pts) >= 2:
                for i in range(len(pts) - 1):
                    edge_segs.append((pts[i], pts[i + 1]))
        elif etype == "LINE" and is_edge_layer(layer):
            edge_segs.append(
                ((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)))
            )

    if not contours:
        if holes:
            xs = [h[1] - h[3] for h in holes] + [h[1] + h[3] for h in holes]
            ys = [h[2] - h[3] for h in holes] + [h[2] + h[3] for h in holes]
        else:
            raise ValueError(f"Нет контура в {dxf_path.name}")

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx, dy = -min_x, -min_y
    contours = [(lay, [(x + dx, y + dy) for x, y in pts]) for lay, pts in contours]
    holes = [(lay, x + dx, y + dy, r) for lay, x, y, r in holes]
    edge_segs = [((a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy)) for a, b in edge_segs]

    w = max_x - min_x
    h = max_y - min_y
    edge_sides = detect_edge_sides(edge_segs, w, h)
    return PartTemplate(
        part_name,
        parse_qty_from_name(part_name),
        thickness or "unknown",
        w,
        h,
        w * h,
        contours,
        holes,
        [],
        None,
        sorted(layers_set),
        edge_sides,
    )


def attach_back_sides(templates: List[PartTemplate]) -> List[PartTemplate]:
    fronts: List[PartTemplate] = []
    backs_by_key: Dict[str, List[PartTemplate]] = defaultdict(list)

    for t in templates:
        if is_back_side_name(t.name):
            backs_by_key[base_part_key(t.name)].append(t)
        else:
            fronts.append(t)

    for f in fronts:
        key = base_part_key(f.name)
        matched = backs_by_key.get(key) or []
        if matched:
            f.back_source = ", ".join(m.name for m in matched)
            for m in matched:
                for lay, hx, hy, hr in m.holes:
                    mx = max(0.0, f.width - hx)
                    f.back_holes.append((lay, mx, hy, hr))
    return fronts


def transform_pt(
    pt: Tuple[float, float], angle: int, tx: float, ty: float, cx: float, cy: float
) -> Tuple[float, float]:
    if angle == 0:
        return (pt[0] + tx, pt[1] + ty)
    rad = math.radians(angle)
    c, s = math.cos(rad), math.sin(rad)
    x, y = pt[0] - cx, pt[1] - cy
    return (x * c - y * s + cx + tx, x * s + y * c + cy + ty)


def apply_origin(x: float, y: float, sheet_w: float, sheet_h: float, origin: str) -> Tuple[float, float]:
    o = (origin or "BL").upper()
    if o == "BR":
        return (x - sheet_w, y)
    if o == "TL":
        return (x, y - sheet_h)
    if o == "TR":
        return (x - sheet_w, y - sheet_h)
    return (x, y)


def _place_geom(tpl: PartTemplate, ang: int, px: float, py: float, pw: float, ph: float):
    cx, cy = tpl.width / 2.0, tpl.height / 2.0
    tx, ty = px + pw / 2.0 - cx, py + ph / 2.0 - cy
    poly = [(lay, [transform_pt(pt, ang, tx, ty, cx, cy) for pt in pts]) for lay, pts in tpl.contours]
    holes = [(lay, *transform_pt((hx, hy), ang, tx, ty, cx, cy), hr) for lay, hx, hy, hr in tpl.holes]
    back_holes = [
        (lay, *transform_pt((hx, hy), ang, tx, ty, cx, cy), hr) for lay, hx, hy, hr in tpl.back_holes
    ]
    rotated_edges = rotate_edge_sides(tpl.edge_sides, ang)
    return poly, holes, back_holes, rotated_edges


# ==============================================================================
# БЛОК 3. РАСКЛАДКА ДЕТАЛЕЙ НА ЛИСТЕ (АЛГОРИТМ MAXRECTS)
# ==============================================================================
class MaxRectsSheet:
    def __init__(self, width: float, height: float, gap: float, heuristic: str = "STRIP_Y", is_remnant: bool = False, remnant_id: str = "", orig_w: float = 0.0, orig_h: float = 0.0):
        self.width = width
        self.height = height
        self.gap = gap
        self.heuristic = heuristic
        self.is_remnant = is_remnant
        self.remnant_id = remnant_id
        self.orig_w = orig_w
        self.orig_h = orig_h
        self.free_rects: List[Tuple[float, float, float, float]] = [(0.0, 0.0, width, height)]
        self.placed: List[Tuple[PartTemplate, str, int, float, float, float, float]] = []

    def _current_max_x(self) -> float:
        if not self.placed:
            return 0.0
        return max(p[3] + p[5] + self.gap for p in self.placed)

    def _contact_score(self, x: float, y: float, w: float, h: float) -> float:
        score = 0.0
        eps = 1.0
        if x <= eps or x + w >= self.width - eps:
            score += h
        if y <= eps or y + h >= self.height - eps:
            score += w
        for _, _, _, px, py, pw_raw, ph_raw in self.placed:
            pw, ph = pw_raw + self.gap, ph_raw + self.gap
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
                if rw <= fw + EPS and rh <= fh + EPS:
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
        self.placed.append((tpl, label, best_angle, px, py, best_w, best_h))
        return True

    def _split_free_rects(self, px: float, py: float, pw: float, ph: float) -> None:
        new_free: List[Tuple[float, float, float, float]] = []
        pr = px + pw
        pt = py + ph

        for fx, fy, fw, fh in self.free_rects:
            fr = fx + fw
            ft = fy + fh
            if px >= fr - EPS or pr <= fx + EPS or py >= ft - EPS or pt <= fy + EPS:
                new_free.append((fx, fy, fw, fh))
                continue

            if px > fx + EPS:
                new_free.append((fx, fy, px - fx, fh))
            if pr < fr - EPS:
                new_free.append((pr, fy, fr - pr, fh))
            if py > fy + EPS:
                new_free.append((fx, fy, fw, py - fy))
            if pt < ft - EPS:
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
                if ax >= bx - EPS and ay >= by - EPS and ar <= bx + bw + EPS and at <= by + bh + EPS:
                    contained = True
                    break
            if not contained:
                pruned.append((ax, ay, aw, ah))
        self.free_rects = pruned


def _run_maxrects_packing(
    instances: List[Tuple[PartTemplate, str]],
    sheet_w: float,
    sheet_h: float,
    gap: float,
    margin: float,
    allow_rotate: bool,
    heuristic: str,
    remnants_for_th: List[dict],
) -> Tuple[List[Tuple[float, float, bool, str, List[PlacedPart]]], int]:
    sheets: List[MaxRectsSheet] = []
    for rem in remnants_for_th:
        rw = float(rem.get("w", 0))
        rh = float(rem.get("h", 0))
        if rw > 2 * margin + 20 and rh > 2 * margin + 20:
            sheets.append(
                MaxRectsSheet(
                    rw - 2 * margin + gap,
                    rh - 2 * margin + gap,
                    gap,
                    heuristic=heuristic,
                    is_remnant=True,
                    remnant_id=str(rem.get("id", "")),
                    orig_w=rw,
                    orig_h=rh,
                )
            )

    usable_w = sheet_w - 2 * margin + gap
    usable_h = sheet_h - 2 * margin + gap
    unplaced_count = 0

    for tpl, label in instances:
        placed_ok = False
        for sh in sheets:
            if sh.try_place(tpl, label, allow_rotate):
                placed_ok = True
                break

        if not placed_ok:
            new_sh = MaxRectsSheet(
                usable_w, usable_h, gap, heuristic=heuristic, is_remnant=False, orig_w=sheet_w, orig_h=sheet_h
            )
            if new_sh.try_place(tpl, label, allow_rotate):
                sheets.append(new_sh)
            else:
                unplaced_count += 1

    out: List[Tuple[float, float, bool, str, List[PlacedPart]]] = []
    for s_idx, sh in enumerate(sheets):
        if not sh.placed:
            continue
        parts: List[PlacedPart] = []
        for p_idx, (tpl, label, ang, px, py, pw, ph) in enumerate(sh.placed):
            wx, wy = px + margin, py + margin
            poly, holes, back_holes, edges = _place_geom(tpl, ang, wx, wy, pw, ph)
            uid = f"s{s_idx}_{p_idx}_{label}"
            parts.append(
                PlacedPart(uid, tpl.name, label, tpl.thickness, ang, wx, wy, pw, ph, poly, holes, back_holes, tpl.back_source, edges)
            )
        out.append((sh.orig_w, sh.orig_h, sh.is_remnant, sh.remnant_id, parts))

    return out, unplaced_count


def pack_sheets_with_remnants(
    templates: List[PartTemplate],
    sheet_w: float,
    sheet_h: float,
    part_gap: float,
    margin: float,
    allow_rotate: bool,
    remnants_for_th: List[dict],
    compact: bool = True,
    variant: int = 0,
) -> List[Tuple[float, float, bool, str, List[PlacedPart]]]:
    gap = max(0.0, part_gap)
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

    candidates = []
    for _, key_fn in sort_strategies:
        ordered = sorted(base_instances, key=key_fn, reverse=True)
        for h_name in heuristics:
            sheets, unplaced_cnt = _run_maxrects_packing(
                ordered, sheet_w, sheet_h, gap, margin, allow_rotate, h_name, remnants_for_th
            )
            last_sheet_max_x = 0.0
            last_sheet_fill = 0.0
            if sheets:
                last_sw, last_sh, _, _, last_parts = sheets[-1]
                last_sheet_max_x = max((p.x + p.w) for p in last_parts) / max(1.0, last_sw)
                last_sheet_fill = sum(p.w * p.h for p in last_parts) / max(1.0, last_sw * last_sh)
            score = (unplaced_cnt, len(sheets), last_sheet_max_x, -last_sheet_fill)
            candidates.append((score, sheets))
            if not compact:
                break
        if not compact:
            break

    candidates.sort(key=lambda x: x[0])
    if not candidates:
        return []
    if compact and variant > 0:
        best_count = (candidates[0][0][0], candidates[0][0][1])
        top_same = [c[1] for c in candidates if (c[0][0], c[0][1]) == best_count]
        return top_same[variant % len(top_same)]
    return candidates[0][1]


# ==============================================================================
# БЛОК 4. ГЕОМЕТРИЯ И ГЕНЕРАЦИЯ G-КОДА (СТРАТЕГИИ ОБРАБОТКИ)
# ==============================================================================
def poly_area_signed(pts: List[Tuple[float, float]]) -> float:
    a = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        a += x1 * y2 - x2 * y1
    return 0.5 * a


def set_poly_direction(pts: List[Tuple[float, float]], direction: str) -> List[Tuple[float, float]]:
    if len(pts) < 3 or direction == "AUTO":
        return pts
    is_ccw = poly_area_signed(pts) > 0
    want_ccw = direction.upper() == "CCW"
    return list(reversed(pts)) if is_ccw != want_ccw else pts


def rotate_poly_to_nearest(pts: List[Tuple[float, float]], target_xy: Tuple[float, float]) -> List[Tuple[float, float]]:
    if len(pts) < 2:
        return pts
    tx, ty = target_xy
    best_i = min(range(len(pts)), key=lambda i: math.hypot(pts[i][0] - tx, pts[i][1] - ty))
    return pts[best_i:] + pts[:best_i]


def offset_poly_outward(pts: List[Tuple[float, float]], offset: float) -> List[Tuple[float, float]]:
    if len(pts) < 3 or abs(offset) <= 1e-6:
        return pts
    sign = -1.0 if poly_area_signed(pts) > 0 else 1.0
    n = len(pts)
    out = []
    for i in range(n):
        p0, p1, p2 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n]
        v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 1e-6 or l2 < 1e-6:
            out.append(p1)
            continue
        n1x, n1y = sign * (v1y / l1), sign * (-v1x / l1)
        n2x, n2y = sign * (v2y / l2), sign * (-v2x / l2)
        bx, by = n1x + n2x, n1y + n2y
        bl = math.hypot(bx, by)
        if bl < 1e-6:
            out.append((p1[0] + n1x * offset, p1[1] + n1y * offset))
        else:
            sc = min(abs(offset) * 2.0 / bl, abs(offset) * 2.5)
            if offset < 0:
                sc = -sc
            out.append((p1[0] + bx * sc, p1[1] + by * sc))
    return out


def offset_poly_inward(pts: List[Tuple[float, float]], offset: float) -> List[Tuple[float, float]]:
    return offset_poly_outward(pts, -abs(offset))


def z_passes(depth: float, pass_depth: float) -> List[float]:
    total = abs(depth)
    step = max(0.5, abs(pass_depth))
    n = max(1, math.ceil(total / step))
    return [-round(total * i / n, 3) for i in range(1, n + 1)]


def emit_drill(lines: List[str], hx: float, hy: float, depth: float, pass_depth: float, fz: float) -> None:
    """Сверление по центру (X, Y) на заданную глубину с шагом pass_depth."""
    lines.append(f"G0 X{hx:.3f} Y{hy:.3f} Z10.000")
    lines.append("G0 Z2.000")
    for z in z_passes(depth, pass_depth):
        lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
    lines.append("G0 Z10.000")


def emit_circle_contour(
    lines: List[str],
    hx: float,
    hy: float,
    r: float,
    depth: float,
    pass_depth: float,
    fz: float,
    fxy: float,
    direction: str = "CCW",
    spiral_entry: bool = False,
) -> None:
    if r <= 0.05:
        return
    segs = 36
    sign_dir = 1.0 if str(direction).upper() != "CW" else -1.0
    z_list = z_passes(depth, pass_depth)
    lines.append(f"G0 X{hx + r:.3f} Y{hy:.3f} Z10.000")
    prev_z = 0.0
    for z in z_list:
        if spiral_entry:
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                cz = prev_z + (z - prev_z) * (k / segs)
                lines.append(f"G1 X{hx + r * math.cos(ang):.3f} Y{hy + r * math.sin(ang):.3f} Z{cz:.3f} F{fxy:.0f}")
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                lines.append(f"G1 X{hx + r * math.cos(ang):.3f} Y{hy + r * math.sin(ang):.3f} F{fxy:.0f}")
        else:
            lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                lines.append(f"G1 X{hx + r * math.cos(ang):.3f} Y{hy + r * math.sin(ang):.3f} F{fxy:.0f}")
        prev_z = z
    lines.append("G0 Z10.000")


def emit_contour_spiral(
    lines: List[str],
    pts: List[Tuple[float, float]],
    depth: float,
    pass_depth: float,
    fz: float,
    fxy: float,
) -> None:
    """Рез контура с плавной врезкой по спирали (рампой) вдоль периметра."""
    closed = pts + [pts[0]]
    seg_lens = [math.hypot(closed[i + 1][0] - closed[i][0], closed[i + 1][1] - closed[i][1]) for i in range(len(pts))]
    total_len = max(1e-6, sum(seg_lens))
    z_list = z_passes(depth, pass_depth)
    sx, sy = pts[0]
    lines.extend([f"G0 X{sx:.3f} Y{sy:.3f}", "G0 Z2.000"])
    prev_z = 0.0
    for z in z_list:
        acc_len = 0.0
        for i, sl in enumerate(seg_lens):
            acc_len += sl
            cz = prev_z + (z - prev_z) * (acc_len / total_len)
            nx, ny = closed[i + 1]
            lines.append(f"G1 X{nx:.3f} Y{ny:.3f} Z{cz:.3f} F{fxy:.0f}")
        for x, y in pts[1:]:
            lines.append(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}")
        lines.append(f"G1 X{sx:.3f} Y{sy:.3f} F{fxy:.0f}")
        prev_z = z
    lines.append("G0 Z10.000")


def emit_pocket_circle_offset(
    lines: List[str],
    hx: float,
    hy: float,
    hr: float,
    cutter_r: float,
    depth: float,
    pass_depth: float,
    fz: float,
    fxy: float,
    direction: str = "CCW",
    stepover_pct: float = 50.0,
    allowance: float = -0.1,
    pocket_start: str = "inside",
    spiral_entry: bool = False,
) -> None:
    """Выборка круга со смещением (концентрическими кольцами). Перекрытие % = % от диаметра фрезы."""
    target_r = max(0.2, hr - allowance)
    outer_r = max(0.2, target_r - cutter_r)
    ratio = max(0.05, min(0.99, stepover_pct / 100.0))
    step = max(0.2, (cutter_r * 2.0) * ratio)
    segs = 36

    radii: List[float] = []
    r = outer_r
    while r > cutter_r * 0.45 + 1e-6:
        radii.append(round(r, 3))
        r -= step
    if not radii:
        radii.append(round(outer_r, 3))
    radii = sorted(set(radii))

    if (pocket_start or "inside").lower() == "outside":
        radii.reverse()

    sign_dir = 1.0 if str(direction).upper() != "CW" else -1.0
    z_list = z_passes(depth, pass_depth)

    r0 = radii[0]
    lines.append(f"G0 X{hx + r0:.3f} Y{hy:.3f} Z10.000")
    prev_z = 0.0
    for z_val in z_list:
        if spiral_entry:
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                cz = prev_z + (z_val - prev_z) * (k / segs)
                lines.append(f"G1 X{hx + r0 * math.cos(ang):.3f} Y{hy + r0 * math.sin(ang):.3f} Z{cz:.3f} F{fxy:.0f}")
        else:
            lines.append(f"G1 Z{z_val:.3f} F{fz:.0f}")
        for idx, rad in enumerate(radii):
            if idx > 0:
                lines.append(f"G1 X{hx + rad:.3f} Y{hy:.3f} F{fxy:.0f}")
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                lines.append(f"G1 X{hx + rad * math.cos(ang):.3f} Y{hy + rad * math.sin(ang):.3f} F{fxy:.0f}")
        prev_z = z_val
    lines.append("G0 Z10.000")


def emit_pocket_offset(
    lines: List[str],
    pts: List[Tuple[float, float]],
    cutter_r: float,
    depth: float,
    pass_depth: float,
    fz: float,
    fxy: float,
    direction: str = "CCW",
    stepover_pct: float = 50.0,
    allowance: float = -0.1,
    pocket_start: str = "inside",
    spiral_entry: bool = False,
) -> None:
    """Выборка прямоугольника/многоугольника со смещением. Перекрытие % = % от диаметра фрезы."""
    work_pts = offset_poly_outward(pts, -allowance) if abs(allowance) > 1e-6 else pts
    ratio = max(0.05, min(0.99, stepover_pct / 100.0))
    step = max(0.2, (cutter_r * 2.0) * ratio)
    z_list = z_passes(depth, pass_depth)

    xs = [p[0] for p in work_pts]
    ys = [p[1] for p in work_pts]
    half_min = min(max(xs) - min(xs), max(ys) - min(ys)) / 2.0

    loops: List[List[Tuple[float, float]]] = []
    cur_off = cutter_r
    while cur_off < half_min - 0.1:
        loop = offset_poly_inward(work_pts, cur_off)
        if len(loop) < 3 or abs(poly_area_signed(loop)) < 1.0:
            break
        loops.append(set_poly_direction(loop, direction))
        cur_off += step

    if not loops:
        return

    if (pocket_start or "inside").lower() == "inside":
        loops.reverse()

    sx, sy = loops[0][0]
    lines.append(f"G0 X{sx:.3f} Y{sy:.3f} Z10.000")
    prev_z = 0.0
    for z in z_list:
        if spiral_entry:
            first_loop = loops[0]
            closed = first_loop + [first_loop[0]]
            seg_lens = [math.hypot(closed[i + 1][0] - closed[i][0], closed[i + 1][1] - closed[i][1]) for i in range(len(first_loop))]
            total_len = max(1e-6, sum(seg_lens))
            acc_len = 0.0
            for i, sl in enumerate(seg_lens):
                acc_len += sl
                cz = prev_z + (z - prev_z) * (acc_len / total_len)
                nx, ny = closed[i + 1]
                lines.append(f"G1 X{nx:.3f} Y{ny:.3f} Z{cz:.3f} F{fxy:.0f}")
        else:
            lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
        for loop in loops:
            lx0, ly0 = loop[0]
            lines.append(f"G1 X{lx0:.3f} Y{ly0:.3f} F{fxy:.0f}")
            for x, y in loop[1:]:
                lines.append(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}")
            lines.append(f"G1 X{lx0:.3f} Y{ly0:.3f} F{fxy:.0f}")
        prev_z = z
    lines.append("G0 Z10.000")


# ==============================================================================
# БЛОК 5. БИРКИ (ПЕЧАТЬ НА ЛИСТЕ И ТЕРМОПРИНТЕР)
# ==============================================================================
def find_logo_image():
    for name in LOGO_CANDIDATES:
        p = BASE_DIR / name
        if p.exists():
            try:
                return mpimg.imread(str(p))
            except Exception:
                return None
    return None


def export_labels_bw_png(sheet: dict, ordered_parts: List[dict], out_path: Path, cols: int = 3, show_logo: bool = True, show_edges: bool = True) -> None:
    if not ordered_parts:
        return
    logo_img = find_logo_image() if show_logo else None
    sheet_w, sheet_h = float(sheet["sheet_w"]), float(sheet["sheet_h"])
    th_text = f"{sheet['thickness']} мм" if sheet["thickness"] != "unknown" else "-"
    cols = max(1, min(4, int(cols)))
    rows = math.ceil(len(ordered_parts) / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 3.8, rows * 4.8))
    axes_list = [axes] if (rows == 1 and cols == 1) else list(axes.flat)
    for idx, ax in enumerate(axes_list):
        if idx >= len(ordered_parts):
            ax.axis("off")
            continue
        target = ordered_parts[idx]
        ax.set_xlim(0, sheet_w)
        ax.set_ylim(0, sheet_h)
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
        ax.add_patch(Rectangle((0, 0), sheet_w, sheet_h, fill=True, facecolor="white", edgecolor="black", linewidth=1.2))
        for p in ordered_parts:
            if p is not target:
                ax.add_patch(Rectangle((p["x"], p["y"]), p["w"], p["h"], fill=True, facecolor="white", edgecolor="#999999", linewidth=0.5, zorder=2))
        ax.add_patch(Rectangle((target["x"], target["y"]), target["w"], target["h"], fill=True, facecolor="#e6e6e6", edgecolor="black", linewidth=1.1, zorder=3))
        for c in target.get("contours", []):
            pts = c["points"]
            if len(pts) >= 3:
                poly = pts + [pts[0]]
                ax.plot([pt[0] for pt in poly], [pt[1] for pt in poly], linewidth=1.1, color="black", zorder=4)
        edge_sides = target.get("edge_sides") or []
        if show_edges:
            cx, cy = target["x"] + target["w"] / 2.0, target["y"] + target["h"] / 2.0
            inset = min(EDGE_MARK_INSET_MM, max(3.0, min(target["w"], target["h"]) * 0.35))
            if "Верх" in edge_sides:
                ax.plot([cx - 35, cx + 35], [target["y"] + target["h"] - inset, target["y"] + target["h"] - inset], linewidth=3.5, color="black", zorder=6)
            if "Низ" in edge_sides:
                ax.plot([cx - 35, cx + 35], [target["y"] + inset, target["y"] + inset], linewidth=3.5, color="black", zorder=6)
            if "Лево" in edge_sides:
                ax.plot([target["x"] + inset, target["x"] + inset], [cy - 35, cy + 35], linewidth=3.5, color="black", zorder=6)
            if "Право" in edge_sides:
                ax.plot([target["x"] + target["w"] - inset, target["x"] + target["w"] - inset], [cy - 35, cy + 35], linewidth=3.5, color="black", zorder=6)
        edge_info = ", ".join(edge_sides) if edge_sides else "нет"
        tag = " [ОСТ]" if sheet.get("is_remnant") else ""
        back_tag = " | Оборот: есть" if target.get("back_source") else ""
        ax.set_title(f"#{idx + 1} {target['label']}{tag}\n{int(round(target['w']))}×{int(round(target['h']))} мм | Лист {sheet['sheet_idx']} ({th_text})\nКромка: {edge_info}{back_tag}", fontsize=7.5, fontweight="bold", pad=10, loc="left")
        if logo_img is not None:
            ax_logo = ax.inset_axes([0.60, 1.02, 0.40, 0.14])
            ax_logo.imshow(logo_img)
            ax_logo.axis("off")
    plt.tight_layout()
    plt.savefig(str(out_path), dpi=200, bbox_inches="tight")
    plt.close(fig)


def export_thermal_labels_png(sheet: dict, ordered_parts: List[dict], out_path: Path, label_w_mm: float = 100.0, label_h_mm: float = 60.0, dpi: int = 203, show_logo: bool = True, show_edges: bool = True) -> None:
    if not ordered_parts:
        return
    logo_img = find_logo_image() if show_logo else None
    sheet_w, sheet_h = float(sheet["sheet_w"]), float(sheet["sheet_h"])
    th_text = f"{sheet['thickness']} мм" if sheet["thickness"] != "unknown" else "-"
    w_in, h_in = max(1.2, label_w_mm / 25.4), max(1.0, label_h_mm / 25.4)
    n = len(ordered_parts)
    fig, axes = plt.subplots(n, 1, figsize=(w_in, h_in * n))
    axes_list = [axes] if n == 1 else list(axes.flat)
    for idx, (ax, target) in enumerate(zip(axes_list, ordered_parts)):
        ax.set_xlim(0, 100)
        ax.set_ylim(0, 100)
        ax.axis("off")
        ax.add_patch(Rectangle((1, 1), 98, 98, fill=True, facecolor="white", edgecolor="black", linewidth=1.5))
        ax_map = ax.inset_axes([0.04, 0.14, 0.28, 0.72])
        ax_map.set_xlim(0, sheet_w)
        ax_map.set_ylim(0, sheet_h)
        ax_map.set_aspect("equal")
        ax_map.set_xticks([])
        ax_map.set_yticks([])
        ax_map.add_patch(Rectangle((0, 0), sheet_w, sheet_h, fill=True, facecolor="white", edgecolor="black", linewidth=0.8))
        for p in ordered_parts:
            is_t = p is target
            ax_map.add_patch(Rectangle((p["x"], p["y"]), p["w"], p["h"], fill=True, facecolor="#d1d5db" if is_t else "white", edgecolor="black" if is_t else "#9ca3af", linewidth=1.0 if is_t else 0.4))
        edge_sides = target.get("edge_sides") or []
        edge_info = ", ".join(edge_sides) if edge_sides else "нет"
        back_tag = " | ОБОРОТ" if target.get("back_source") else ""
        tag = " [ОСТ]" if sheet.get("is_remnant") else ""
        ax.text(36, 78, f"#{idx + 1}  {target['label']}{tag}", fontsize=11, fontweight="bold", va="top", ha="left", color="black")
        ax.text(36, 54, f"{int(round(target['w']))} × {int(round(target['h']))} мм  |  {th_text}  |  Лист {sheet['sheet_idx']}", fontsize=8.5, va="top", ha="left", color="black")
        if show_edges:
            ax.text(36, 31, f"Кромка: {edge_info}{back_tag}", fontsize=8.5, fontweight="bold", va="top", ha="left", color="black")
        if logo_img is not None:
            ax_logo = ax.inset_axes([0.78, 0.72, 0.18, 0.22])
            ax_logo.imshow(logo_img)
            ax_logo.axis("off")
    plt.subplots_adjust(left=0.01, right=0.99, top=0.99, bottom=0.01, hspace=0.08)
    plt.savefig(str(out_path), dpi=dpi, bbox_inches="tight", pad_inches=0.02)
    plt.close(fig)


# ==============================================================================
# БЛОК 6. СЕРВЕРНЫЕ ДАННЫЕ И БАЗА (ОСТАТКИ, ПРОФИЛИ СЛОЁВ, ФЛЕШКА)
# ==============================================================================
def load_layer_profiles() -> Dict[str, dict]:
    if LAYER_PROFILES_FILE.exists():
        try:
            data = json.loads(LAYER_PROFILES_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {k.upper(): normalize_rule(v) for k, v in data.items()}
        except Exception:
            pass
    return {}


def save_layer_profiles(profiles: Dict[str, dict]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    normalized = {k.upper(): normalize_rule(v) for k, v in profiles.items()}
    LAYER_PROFILES_FILE.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")


def load_remnants() -> List[dict]:
    if REMNANTS_FILE.exists():
        try:
            data = json.loads(REMNANTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def save_remnants(remnants: List[dict]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    REMNANTS_FILE.write_text(json.dumps(remnants, ensure_ascii=False, indent=2), encoding="utf-8")


def build_sheets_cache(
    sheet_w=DEFAULT_SHEET_W, sheet_h=DEFAULT_SHEET_H, cutter_d=DEFAULT_CUTTER_D,
    part_gap=DEFAULT_PART_GAP, margin=DEFAULT_MARGIN, allow_rotate=True,
    use_remnants=True, compact=True, variant=0,
):
    files = sorted(DXF_IN_DIR.glob("*.dxf")) if DXF_IN_DIR.exists() else []
    raw_templates = [load_part(f) for f in files]
    templates = attach_back_sides(raw_templates)
    saved_profiles = load_layer_profiles()
    saved_layer_names = sorted(saved_profiles.keys())
    all_layers = sorted({lay for t in raw_templates for lay in t.layers})
    new_layers = [lay for lay in all_layers if lay not in saved_profiles]
    profiles = dict(saved_profiles)
    for lay in new_layers:
        profiles[lay] = default_rule_for_layer(lay)
    all_remnants = load_remnants() if use_remnants else []
    by_th: Dict[str, List[PartTemplate]] = defaultdict(list)
    for t in templates:
        by_th[t.thickness].append(t)
    sheets_payload = []
    for th in sorted(by_th.keys()):
        rems_th = [r for r in all_remnants if str(r.get("thickness", "")) == str(th)]
        packed = pack_sheets_with_remnants(
            by_th[th], sheet_w, sheet_h, part_gap, margin, allow_rotate, rems_th,
            compact=compact, variant=variant,
        )
        for idx, (sw, sh, is_rem, rem_id, parts) in enumerate(packed, start=1):
            parts_area = sum(p.w * p.h for p in parts)
            fill_pct = round(100.0 * parts_area / max(1.0, sw * sh), 1)
            max_y = max((p.y + p.h for p in parts), default=0.0)
            rem_h = max(0.0, round(sh - max_y - margin, 1))
            sheets_payload.append({
                "id": f"{th}mm_{'rem' if is_rem else 'sheet'}_{idx}",
                "thickness": th, "sheet_idx": idx, "sheet_w": sw, "sheet_h": sh,
                "fill_pct": fill_pct, "remnant_h": rem_h,
                "is_remnant": is_rem, "remnant_id": rem_id,
                "cutter_d": cutter_d, "part_gap": part_gap,
                "parts": [
                    {
                        "uid": p.uid, "name": p.name, "label": p.label,
                        "x": p.x, "y": p.y, "w": p.w, "h": p.h,
                        "edge_sides": p.edge_sides, "back_source": p.back_source,
                        "contours": [{"layer": lay, "points": pts} for lay, pts in p.contours],
                        "holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.holes],
                        "back_holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.back_holes],
                    }
                    for p in parts
                ],
            })
    return sheets_payload, all_layers, new_layers, saved_layer_names, profiles


def detect_removable_drives() -> List[str]:
    drives: List[str] = []
    if os.name == "nt":
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = f"{chr(65 + i)}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(letter) == 2:
                    drives.append(letter)
    return drives


CACHE = {"sheets": [], "layers": [], "saved_layers": [], "new_layers": [], "profiles": {}, "cutter_d": DEFAULT_CUTTER_D, "part_gap": DEFAULT_PART_GAP, "variant": 0}


# ==============================================================================
# БЛОК 7. ИНТЕРФЕЙС (HTML / CSS / JS)
# ==============================================================================
HTML_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>ЧПУ Раскрой: Контур, Выборка, Сверление</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: Arial, sans-serif; margin: 0; background: #14171c; color: #e8ecf1; display: flex; flex-direction: column; height: 100vh; }
  .tabs { display: flex; gap: 6px; padding: 8px 12px; background: #101318; border-bottom: 1px solid #2b3342; }
  .tab-btn { width: auto; padding: 8px 18px; border-radius: 6px; border: 1px solid #303846; background: #1d222b; color: #cbd5e1; cursor: pointer; font-weight: bold; font-size: 13px; }
  .tab-btn.active { background: #2563eb; border-color: #3b82f6; color: #fff; }
  .tab-panel { display: none; flex: 1; overflow: hidden; }
  .tab-panel.active { display: flex; }
  .sidebar { width: 410px; background: #1d222b; padding: 12px; overflow-y: auto; border-right: 1px solid #303846; }
  .main { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 12px; overflow: auto; }
  button, select, input { padding: 6px; margin: 3px 0; border-radius: 5px; border: 1px solid #3f4a5c; background: #262d3a; color: #fff; font-size: 12px; width: 100%; }
  button { cursor: pointer; }
  button.primary { background: #2563eb; border-color: #3b82f6; font-weight: bold; }
  button.success { background: #15803d; border-color: #22c55e; font-weight: bold; }
  button.danger { background: #7f1d1d; border-color: #dc2626; }
  canvas { background: #ffffff; border-radius: 6px; cursor: crosshair; max-width: 100%; max-height: 90vh; box-shadow: 0 8px 30px rgba(0,0,0,.5); }
  .layer-card { background: #242b37; border: 1px solid #343e50; border-radius: 6px; padding: 8px; margin: 6px 0; }
  .layer-card.new-layer { border-color: #f59e0b; background: #2b261c; }
  .layer-title { font-weight: bold; font-size: 12px; margin-bottom: 4px; color: #93c5fd; display: flex; justify-content: space-between; }
  .badge-new { background: #d97706; color: #fff; padding: 1px 6px; border-radius: 4px; font-size: 10px; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .order-item { padding: 4px 6px; border-bottom: 1px solid #2d3544; display: flex; justify-content: space-between; font-size: 12px; }
  .hint { font-size: 11px; color: #9fb0c7; line-height: 1.35; }
  .checkbox-row { display: flex; align-items: center; gap: 6px; font-size: 12px; margin: 4px 0; }
  .checkbox-row input { width: auto; margin: 0; }
  .toggle-saved { background: #2d3748; border-color: #4a5568; font-size: 12px; margin-top: 6px; }
  .hidden-box { display: none; }
  .file-list { width: 300px; background: #1d222b; border-right: 1px solid #303846; padding: 12px; overflow-y: auto; }
  .file-item { padding: 8px; margin: 4px 0; background: #242b37; border: 1px solid #343e50; border-radius: 5px; cursor: pointer; font-size: 12px; word-break: break-all; }
  .file-item.active { border-color: #3b82f6; background: #1e3a5f; }
  .label-preview { max-width: 100%; max-height: 76vh; background: #fff; border-radius: 6px; box-shadow: 0 8px 30px rgba(0,0,0,.5); transition: transform .15s; }
  .gcode-view { width: 100%; height: 78vh; background: #0d1015; color: #93f9b9; font-family: Consolas, monospace; font-size: 12px; border: 1px solid #303846; border-radius: 6px; padding: 10px; resize: none; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; width: 100%; margin-bottom: 8px; align-items: center; }
  .toolbar button, .toolbar select, .toolbar input { width: auto; padding: 6px 10px; margin: 0; }
  @media print {
    .tabs, .file-list, .toolbar { display: none !important; }
    .tab-panel { display: none !important; }
    #tab-labels { display: block !important; }
    .main { padding: 0; }
    .label-preview { max-width: 100%; max-height: none; box-shadow: none; }
  }
</style>
</head>
<body>

<div class="tabs">
  <button class="tab-btn active" onclick="openTab('nest', this)">Раскрой и слои</button>
  <button class="tab-btn" onclick="openTab('labels', this)">Бирки (печать и термо)</button>
  <button class="tab-btn" onclick="openTab('gcode', this)">G-код (.nc)</button>
</div>

<div id="tab-nest" class="tab-panel active">
  <div class="sidebar">
    <button class="toggle-saved" id="toggleSheetBtn" onclick="toggleSheetSettings()">Скрыть параметры листа</button>
    <div id="sheetSettingsBox">
      <h3>Параметры листа и раскроя</h3>
      <div class="grid2">
        <div><label class="hint">Ширина листа (мм)</label><input id="sheetW" type="number" step="1" value="1830" onchange="scheduleAutoReload()"></div>
        <div><label class="hint">Высота листа (мм)</label><input id="sheetH" type="number" step="1" value="2750" onchange="scheduleAutoReload()"></div>
        <div><label class="hint">Фреза Ø (мм)</label><input id="cutterD" type="number" step="0.5" value="4" oninput="syncGapWithCutter(); scheduleAutoReload()"></div>
        <div><label class="hint">Отступ от края (мм)</label><input id="margin" type="number" step="1" value="10" onchange="scheduleAutoReload()"></div>
      </div>
      <div class="grid2" style="align-items:end;">
        <div><label class="hint">Зазор между деталями (мм)</label><input id="partGap" type="number" step="0.5" value="4" onchange="scheduleAutoReload()"></div>
        <label class="checkbox-row" style="padding-bottom:6px;"><input id="gapAuto" type="checkbox" checked onchange="syncGapWithCutter(); scheduleAutoReload()"><span>Зазор = Ø фрезы</span></label>
      </div>
      <label class="hint">Точка отсчёта (ноль X0 Y0 в G-коде)</label>
      <select id="originSelect" onchange="draw()">
        <option value="BL">Нижний-левый угол (BL)</option>
        <option value="BR">Нижний-правый угол (BR)</option>
        <option value="TL">Верхний-левый угол (TL)</option>
        <option value="TR">Верхний-правый угол (TR)</option>
      </select>
      <label class="checkbox-row"><input id="useRemnants" type="checkbox" checked onchange="scheduleAutoReload()"><span>Использовать сохранённые остатки в раскрое</span></label>
    </div>

    <div class="grid2">
      <button class="primary" onclick="reloadSheets(false, false)">Обновить DXF</button>
      <button class="success" onclick="reloadSheets(true, true)">Уплотнить (авто-пересчёт)</button>
    </div>

    <label class="hint">Текущий лист / остаток</label>
    <select id="sheetSelect"></select>

    <button class="success" onclick="saveCurrentRemnant()">Сохранить свободный остаток листа</button>
    <div id="remnantsInfo" class="hint"></div>

    <h4>Слои и стратегии</h4>
    <div id="newLayersBox"></div>
    <button class="toggle-saved" id="toggleSavedBtn" onclick="toggleSavedLayers()">Показать сохранённые слои (0)</button>
    <div id="savedLayersBox" class="hidden-box"></div>
    <button class="primary" onclick="saveLayers()">Сохранить настройки слоёв</button>

    <h4>Порядок контуров</h4>
    <button onclick="autoFillRemaining()">Добавить остальные по порядку</button>
    <button class="danger" onclick="clearOrder()">Очистить номера и врезки</button>
    <button class="primary" onclick="exportNC()">Сформировать G-код, DXF и бирки</button>
    <div id="status" class="hint"></div>
    <div id="orderList"></div>
  </div>
  <div class="main"><canvas id="c" width="760" height="1060"></canvas></div>
</div>

<div id="tab-labels" class="tab-panel">
  <div class="file-list">
    <h4>Файлы бирок (out_ui)</h4>
    <button onclick="loadLabelsList()">Обновить список</button>
    <div id="labelsList"></div>
  </div>
  <div class="main">
    <div class="toolbar">
      <label class="hint">Режим:</label>
      <select id="labelMode" onchange="toggleThermalControls()">
        <option value="sheet">Лист / сетка</option>
        <option value="thermal">Термопринтер (1 этикетка)</option>
      </select>
      <span id="sheetLabelOpts">
        <label class="hint">Колонок:</label>
        <select id="labelCols"><option value="2">2</option><option value="3" selected>3</option><option value="4">4</option></select>
      </span>
      <span id="thermalLabelOpts" style="display:none">
        <select id="thermalPreset" onchange="applyThermalPreset()">
          <option value="100x60">100×60 мм</option>
          <option value="58x40">58×40 мм</option>
          <option value="75x50">75×50 мм</option>
          <option value="100x150">100×150 мм</option>
        </select>
        <input id="thermalW" type="number" value="100" style="width:60px">
        <input id="thermalH" type="number" value="60" style="width:60px">
        <select id="thermalDpi"><option value="203" selected>203 DPI</option><option value="300">300 DPI</option></select>
      </span>
      <label class="hint">Масштаб %:</label>
      <input id="labelScale" type="number" min="40" max="150" step="5" value="100" style="width:65px" onchange="applyLabelPrintStyle()">
      <label class="checkbox-row"><input id="labelLogo" type="checkbox" checked><span>Лого</span></label>
      <label class="checkbox-row"><input id="labelEdges" type="checkbox" checked><span>Кромка</span></label>
      <button onclick="rebuildCurrentLabel()">Сформировать бирки</button>
      <button class="primary" onclick="window.print()">Печать</button>
      <a id="downloadLabelLink" href="#" download style="display:none"><button type="button">Скачать PNG</button></a>
    </div>
    <img id="labelPreview" class="label-preview" alt="Выберите файл бирок слева" style="display:none">
    <div id="labelEmpty" class="hint">Нажмите «Сформировать G-код, DXF и бирки» во вкладке «Раскрой и слои».</div>
  </div>
</div>

<div id="tab-gcode" class="tab-panel">
  <div class="file-list">
    <h4>Файлы G-кода (.nc)</h4>
    <button onclick="loadGcodeList()">Обновить список</button>
    <div id="gcodeList"></div>
  </div>
  <div class="main" style="align-items:stretch; justify-content:flex-start;">
    <div class="toolbar">
      <select id="usbSelect" style="min-width:140px"></select>
      <input id="usbCustomPath" type="text" placeholder="Или путь к флешке (E:\\)" style="width:170px">
      <button onclick="loadUsbDrives()">Найти флешку</button>
      <button class="success" onclick="sendToUsb(false)">Отправить на флешку</button>
      <button class="success" onclick="sendToUsb(true)">Отправить все .nc</button>
      <button onclick="openOutFolder()">Открыть out_ui</button>
      <button class="primary" onclick="copyGcode()">Копировать</button>
      <a id="downloadNcLink" href="#" download style="display:none"><button type="button">Скачать .nc</button></a>
    </div>
    <div id="gcodeStatus" class="hint" style="margin-bottom:6px;"></div>
    <textarea id="gcodeView" class="gcode-view" readonly placeholder="Выберите .nc файл слева..."></textarea>
  </div>
</div>

<script>
let sheets = [], allLayers = [], savedLayersSet = new Set(), newLayersSet = new Set();
let savedExpanded = false, sheetSettingsHidden = false, profiles = {}, currentSheet = null;
let orderMap = {}, entryMap = {}, currentLabelFile = '', currentGcodeFile = '', reloadTimer = null, compactVariant = 0;
const canvas = document.getElementById('c'), ctx = canvas.getContext('2d');

function toggleSheetSettings() {
  sheetSettingsHidden = !sheetSettingsHidden;
  document.getElementById('sheetSettingsBox').classList.toggle('hidden-box', sheetSettingsHidden);
  document.getElementById('toggleSheetBtn').textContent = sheetSettingsHidden ? 'Показать параметры листа' : 'Скрыть параметры листа';
}
function scheduleAutoReload() { if (reloadTimer) clearTimeout(reloadTimer); reloadTimer = setTimeout(() => reloadSheets(true, false), 250); }
function syncGapWithCutter() {
  const auto = document.getElementById('gapAuto').checked, gapInput = document.getElementById('partGap');
  gapInput.disabled = auto;
  if (auto) gapInput.value = document.getElementById('cutterD').value || '4';
}
function openTab(name, btn) {
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active'); btn.classList.add('active');
  if (name === 'labels') loadLabelsList();
  if (name === 'gcode') { loadGcodeList(); loadUsbDrives(); }
}
function toggleThermalControls() {
  const isThermal = document.getElementById('labelMode').value === 'thermal';
  document.getElementById('sheetLabelOpts').style.display = isThermal ? 'none' : 'inline';
  document.getElementById('thermalLabelOpts').style.display = isThermal ? 'inline' : 'none';
}
function applyThermalPreset() {
  const [w, h] = document.getElementById('thermalPreset').value.split('x').map(Number);
  document.getElementById('thermalW').value = w; document.getElementById('thermalH').value = h;
}
async function reloadSheets(compact = true, cycleVariant = false) {
  syncGapWithCutter();
  const prevCount = sheets.length, prevId = currentSheet ? currentSheet.id : null;
  if (cycleVariant) compactVariant = (compactVariant + 1) % 6;
  const sheet_w = parseFloat(document.getElementById('sheetW').value) || 1830;
  const sheet_h = parseFloat(document.getElementById('sheetH').value) || 2750;
  const cutter_d = parseFloat(document.getElementById('cutterD').value) || 4;
  const part_gap = parseFloat(document.getElementById('partGap').value);
  const gap_val = Number.isFinite(part_gap) ? Math.max(0, part_gap) : cutter_d;
  const margin = parseFloat(document.getElementById('margin').value) || 10;
  const use_remnants = document.getElementById('useRemnants').checked ? 1 : 0;
  const res = await fetch(`/api/sheets?sheet_w=${sheet_w}&sheet_h=${sheet_h}&cutter_d=${cutter_d}&part_gap=${gap_val}&margin=${margin}&use_remnants=${use_remnants}&compact=${compact?1:0}&variant=${compactVariant}`);
  const data = await res.json();
  sheets = data.sheets || []; allLayers = data.layers || [];
  savedLayersSet = new Set(data.saved_layers || []); newLayersSet = new Set(data.new_layers || []);
  profiles = data.profiles || {}; savedExpanded = false;
  document.getElementById('remnantsInfo').textContent = `В базе остатков: ${(data.remnants || []).length} шт.`;
  const sel = document.getElementById('sheetSelect'); sel.innerHTML = '';
  let restoreIdx = 0;
  sheets.forEach((s, i) => {
    if (s.id === prevId) restoreIdx = i;
    const opt = document.createElement('option'); opt.value = i;
    opt.textContent = `${s.is_remnant ? '[ОСТАТОК]' : '[ЛИСТ]'} ${s.id} (${Math.round(s.sheet_w)}×${Math.round(s.sheet_h)}, ${s.parts.length} дет., ${s.fill_pct}%, ост. ${Math.round(s.remnant_h)}мм)`;
    sel.appendChild(opt);
  });
  sel.value = String(restoreIdx);
  sel.onchange = () => { currentSheet = sheets[sel.value] || null; draw(); renderOrder(); };
  currentSheet = sheets[restoreIdx] || null;
  if (compact) {
    const avgFill = sheets.length ? (sheets.reduce((a, b) => a + (b.fill_pct || 0), 0) / sheets.length).toFixed(1) : '0.0';
    document.getElementById('status').textContent = `Пересчитано (вар. ${compactVariant}): листов ${prevCount || sheets.length} → ${sheets.length}, ср. заполнение ${avgFill}%`;
  }
  renderLayers(); draw(); renderOrder();
}
async function saveCurrentRemnant() {
  if (!currentSheet) return;
  const margin = parseFloat(document.getElementById('margin').value) || 10;
  const res = await fetch('/api/remnants/save_from_sheet', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ sheet_id: currentSheet.id, margin }) });
  const data = await res.json();
  document.getElementById('status').textContent = data.message || 'Готово';
  if (typeof data.total === 'number') document.getElementById('remnantsInfo').textContent = `В базе остатков: ${data.total} шт.`;
}
function buildLayerCard(lay, isNew) {
  const r = profiles[lay] || { strategy: 'pocket_offset', direction: 'CCW', depth: 12.5, pass_depth: 6, feed_z: 4500, feed_xy: 4300, rpm: 18000, stepover_pct: 50, allowance: -0.1, pocket_start: 'inside', spiral_entry: false };
  const allowanceVal = (r.allowance !== undefined && r.allowance !== null) ? r.allowance : -0.1;
  const pocketStart = r.pocket_start || 'inside';
  const allowed = ['contour_out', 'contour_in', 'pocket_offset', 'drill'];
  const curStrat = allowed.includes(r.strategy) ? r.strategy : 'pocket_offset';
  return `<div class="layer-card ${isNew ? 'new-layer' : ''}"><div class="layer-title"><span>${lay}</span>${isNew ? '<span class="badge-new">НОВЫЙ</span>' : ''}</div>
    <select onchange="setRule('${lay}','strategy',this.value)">
      <option value="contour_out" ${curStrat==='contour_out'?'selected':''}>Контур снаружи</option>
      <option value="contour_in" ${curStrat==='contour_in'?'selected':''}>Контур внутри</option>
      <option value="pocket_offset" ${curStrat==='pocket_offset'?'selected':''}>Выборка</option>
      <option value="drill" ${curStrat==='drill'?'selected':''}>Сверление</option>
    </select>
    <label class="checkbox-row"><input type="checkbox" ${r.spiral_entry?'checked':''} onchange="setRule('${lay}','spiral_entry',this.checked)"><span>Врезка по спирали</span></label>
    <div class="grid2">
      <div><span class="hint">Направление</span><select onchange="setRule('${lay}','direction',this.value); draw();"><option value="CCW" ${r.direction==='CCW'?'selected':''}>CCW</option><option value="CW" ${r.direction==='CW'?'selected':''}>CW</option><option value="AUTO" ${r.direction==='AUTO'?'selected':''}>AUTO</option></select></div>
      <div><span class="hint">Старт выборки</span><select onchange="setRule('${lay}','pocket_start',this.value)"><option value="inside" ${pocketStart==='inside'?'selected':''}>Внутри</option><option value="outside" ${pocketStart==='outside'?'selected':''}>Снаружи</option></select></div>
      <div><span class="hint">Глубина Z</span><input type="number" step="0.1" value="${r.depth}" onchange="setRule('${lay}','depth',parseFloat(this.value)||0)"></div>
      <div><span class="hint">Шаг Z</span><input type="number" step="0.5" value="${r.pass_depth}" onchange="setRule('${lay}','pass_depth',parseFloat(this.value)||1)"></div>
      <div><span class="hint">Припуск (мм)</span><input type="number" step="0.05" value="${allowanceVal}" onchange="setRule('${lay}','allowance',parseFloat(this.value) || 0)"></div>
      <div><span class="hint">Перекрытие % (от Ø фрезы)</span><input type="number" step="5" min="5" max="99" value="${r.stepover_pct || 50}" onchange="setRule('${lay}','stepover_pct',parseFloat(this.value)||50)"></div>
      <div><span class="hint">Подача Z</span><input type="number" step="100" value="${r.feed_z}" onchange="setRule('${lay}','feed_z',parseFloat(this.value)||1000)"></div>
      <div><span class="hint">Подача XY</span><input type="number" step="100" value="${r.feed_xy}" onchange="setRule('${lay}','feed_xy',parseFloat(this.value)||1000)"></div>
    </div></div>`;
}
function renderLayers() {
  const newList = allLayers.filter(l => newLayersSet.has(l)), savedList = allLayers.filter(l => !newLayersSet.has(l));
  document.getElementById('newLayersBox').innerHTML = newList.map(l => buildLayerCard(l, true)).join('');
  document.getElementById('savedLayersBox').innerHTML = savedList.map(l => buildLayerCard(l, false)).join('');
  const btn = document.getElementById('toggleSavedBtn'), savedBox = document.getElementById('savedLayersBox');
  if (!savedList.length) { btn.style.display = 'none'; savedBox.classList.add('hidden-box'); }
  else { btn.style.display = 'block'; btn.textContent = savedExpanded ? `Скрыть сохранённые слои (${savedList.length})` : `Показать сохранённые слои (${savedList.length})`; savedBox.classList.toggle('hidden-box', !savedExpanded); }
}
function toggleSavedLayers() { savedExpanded = !savedExpanded; renderLayers(); }
function setRule(lay, key, val) { if (!profiles[lay]) profiles[lay] = { strategy: 'pocket_offset', direction: 'CCW', depth: 12.5, pass_depth: 6, feed_z: 4500, feed_xy: 4300, rpm: 18000, stepover_pct: 50, allowance: -0.1, pocket_start: 'inside', spiral_entry: false }; profiles[lay][key] = val; }
async function saveLayers() {
  const res = await fetch('/api/layers', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ profiles }) });
  const data = await res.json(); document.getElementById('status').textContent = data.message || 'Сохранено';
  allLayers.forEach(l => savedLayersSet.add(l)); newLayersSet.clear(); savedExpanded = false; renderLayers();
}
function getTransform() { const pad = 24, scale = Math.min((canvas.width - pad * 2) / currentSheet.sheet_w, (canvas.height - pad * 2) / currentSheet.sheet_h); return { pad, scale }; }
function signedArea(pts) { let a = 0; for (let i = 0; i < pts.length; i++) { const [x1, y1] = pts[i], [x2, y2] = pts[(i + 1) % pts.length]; a += x1 * y2 - x2 * y1; } return 0.5 * a; }
function orientPoints(pts, dir) { if (!pts || pts.length < 3 || dir === 'AUTO') return pts; const isCCW = signedArea(pts) > 0; return (isCCW !== (dir === 'CCW')) ? [...pts].reverse() : pts; }
function drawArrow(x1, y1, x2, y2) {
  const dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy); if (len < 12) return;
  const ux = dx / len, uy = dy / len, mx = x1 + ux * Math.min(35, len * 0.45), my = y1 + uy * Math.min(35, len * 0.45), sz = 7;
  ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(mx - ux * sz - uy * sz * 0.6, my - uy * sz + ux * sz * 0.6); ctx.lineTo(mx - ux * sz + uy * sz * 0.6, my - uy * sz - ux * sz * 0.6); ctx.closePath(); ctx.fillStyle = '#16a34a'; ctx.fill();
}
function toScreenX(x, pad, scale) { return pad + x * scale; }
function toScreenY(y, pad, scale) { return canvas.height - (pad + y * scale); }
function rectsOverlap(a, b, gap = 0) {
  return a.x < b.x + b.w + gap && a.x + a.w + gap > b.x && a.y < b.y + b.h + gap && a.y + a.h + gap > b.y;
}
function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height); if (!currentSheet) return;
  const { pad, scale } = getTransform(), toX = x => toScreenX(x, pad, scale), toY = y => toScreenY(y, pad, scale);
  ctx.strokeStyle = currentSheet.is_remnant ? '#b45309' : '#111'; ctx.lineWidth = 2.2;
  ctx.strokeRect(toX(0), toY(currentSheet.sheet_h), currentSheet.sheet_w * scale, currentSheet.sheet_h * scale);
  const origin = document.getElementById('originSelect').value || 'BL';
  const ox = (origin === 'BR' || origin === 'TR') ? currentSheet.sheet_w : 0, oy = (origin === 'TL' || origin === 'TR') ? currentSheet.sheet_h : 0;
  ctx.beginPath(); ctx.arc(toX(ox), toY(oy), 7, 0, Math.PI * 2); ctx.fillStyle = '#dc2626'; ctx.fill();
  const ord = orderMap[currentSheet.id] || [];
  const gap = parseFloat(currentSheet.part_gap) || 0;
  const badSet = new Set();
  currentSheet.parts.forEach((a, i) => {
    if (a.x < 0 || a.y < 0 || a.x + a.w > currentSheet.sheet_w || a.y + a.h > currentSheet.sheet_h) badSet.add(a.uid);
    for (let j = i + 1; j < currentSheet.parts.length; j++) {
      const b = currentSheet.parts[j];
      if (rectsOverlap(a, b, Math.max(0, gap - 0.5))) { badSet.add(a.uid); badSet.add(b.uid); }
    }
  });
  currentSheet.parts.forEach(p => {
    const idx = ord.indexOf(p.uid);
    const isBad = badSet.has(p.uid);
    (p.contours || []).forEach(c => {
      const rule = profiles[c.layer] || { direction: 'CCW' }, pts = orientPoints(c.points, rule.direction || 'CCW');
      ctx.beginPath(); pts.forEach(([x, y], i) => i === 0 ? ctx.moveTo(toX(x), toY(y)) : ctx.lineTo(toX(x), toY(y))); ctx.closePath();
      ctx.fillStyle = isBad ? 'rgba(220, 38, 38, 0.25)' : (idx >= 0 ? 'rgba(37, 99, 235, 0.20)' : 'rgba(203, 213, 225, 0.35)'); ctx.fill();
      ctx.strokeStyle = isBad ? '#dc2626' : (idx >= 0 ? '#1d4ed8' : '#334155'); ctx.lineWidth = isBad ? 3.0 : (idx >= 0 ? 2.4 : 1.2); ctx.stroke();
      if (idx >= 0) {
        const ep = entryMap[p.uid]; let startIdx = 0;
        if (ep) { let bestD = Infinity; pts.forEach(([x, y], vi) => { const d = Math.hypot(x - ep.x, y - ep.y); if (d < bestD) { bestD = d; startIdx = vi; } }); }
        pts.forEach(([x, y], vi) => { ctx.beginPath(); ctx.arc(toX(x), toY(y), vi === startIdx ? 6.5 : 4.5, 0, Math.PI * 2); ctx.fillStyle = vi === startIdx ? '#16a34a' : '#f59e0b'; ctx.fill(); ctx.lineWidth = 1.5; ctx.strokeStyle = '#0f172a'; ctx.stroke(); });
        const a = pts[startIdx], b = pts[(startIdx + 1) % pts.length]; drawArrow(toX(a[0]), toY(a[1]), toX(b[0]), toY(b[1]));
      }
    });
    (p.holes || []).forEach(h => { ctx.beginPath(); ctx.arc(toX(h.x), toY(h.y), Math.max(1.5, h.r * scale), 0, Math.PI * 2); ctx.strokeStyle = '#dc2626'; ctx.lineWidth = 1.2; ctx.stroke(); });
    ctx.fillStyle = isBad ? '#991b1b' : '#0f172a'; ctx.font = 'bold 12px Arial'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText((idx >= 0 ? `#${idx + 1} ${p.label}` : p.label) + (p.back_source ? ' [О]' : ''), toX(p.x + p.w / 2), toY(p.y + p.h / 2));
  });
}
canvas.addEventListener('click', (e) => {
  if (!currentSheet) return;
  const rect = canvas.getBoundingClientRect(), mx = (e.clientX - rect.left) * (canvas.width / rect.width), my = (e.clientY - rect.top) * (canvas.height / rect.height);
  const { pad, scale } = getTransform(), wx = (mx - pad) / scale, wy = (canvas.height - my - pad) / scale, ord = orderMap[currentSheet.id] || [];
  for (const p of currentSheet.parts) {
    if (!ord.includes(p.uid)) continue;
    for (const c of (p.contours || [])) for (const [vx, vy] of c.points) if (Math.hypot(toScreenX(vx, pad, scale) - mx, toScreenY(vy, pad, scale) - my) <= 10) { entryMap[p.uid] = { x: vx, y: vy }; draw(); return; }
  }
  const hit = currentSheet.parts.find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h); if (!hit) return;
  const i = ord.indexOf(hit.uid); if (i >= 0) { ord.splice(i, 1); delete entryMap[hit.uid]; } else ord.push(hit.uid);
  orderMap[currentSheet.id] = ord; draw(); renderOrder();
});
function autoFillRemaining() { if (!currentSheet) return; const ord = orderMap[currentSheet.id] || []; currentSheet.parts.forEach(p => { if (!ord.includes(p.uid)) ord.push(p.uid); }); orderMap[currentSheet.id] = ord; draw(); renderOrder(); }
function clearOrder() { if (!currentSheet) return; orderMap[currentSheet.id] = []; currentSheet.parts.forEach(p => delete entryMap[p.uid]); draw(); renderOrder(); }
function renderOrder() {
  const box = document.getElementById('orderList'); if (!currentSheet) { box.innerHTML = ''; return; }
  const ord = orderMap[currentSheet.id] || [], byUid = Object.fromEntries(currentSheet.parts.map(p => [p.uid, p]));
  box.innerHTML = ord.map((uid, i) => `<div class="order-item"><span>#${i + 1}</span><span>${byUid[uid]?.label || uid}${byUid[uid]?.back_source ? ' • оборот' : ''}${entryMap[uid] ? ' • врезка' : ''}</span></div>`).join('');
}
async function exportNC() {
  if (!currentSheet) return;
  const res = await fetch('/api/export', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({
    sheet_id: currentSheet.id, order: orderMap[currentSheet.id] || [], entry_points: entryMap,
    cutter_d: parseFloat(document.getElementById('cutterD').value) || 4, origin: document.getElementById('originSelect').value || 'BL',
    profiles, label_cols: parseInt(document.getElementById('labelCols').value || '3', 10),
    label_logo: document.getElementById('labelLogo').checked, label_edges: document.getElementById('labelEdges').checked
  })});
  const data = await res.json(); document.getElementById('status').textContent = data.message || 'Готово';
}
function applyLabelPrintStyle() { const scale = (parseFloat(document.getElementById('labelScale').value) || 100) / 100; const img = document.getElementById('labelPreview'); img.style.transform = `scale(${scale})`; img.style.transformOrigin = 'top center'; }
async function loadLabelsList() {
  const res = await fetch('/api/files'), data = await res.json(), files = data.labels || [], box = document.getElementById('labelsList');
  if (!files.length) { box.innerHTML = '<div class="hint">Бирок пока нет.</div>'; return; }
  box.innerHTML = files.map((f, i) => `<div class="file-item ${i===0?'active':''}" onclick="selectLabel('${f}', this)">${f}</div>`).join('');
  selectLabel(files[0], box.firstChild);
}
function selectLabel(name, el) {
  currentLabelFile = name; document.querySelectorAll('#labelsList .file-item').forEach(x => x.classList.remove('active')); if (el) el.classList.add('active');
  const img = document.getElementById('labelPreview'); img.src = `/api/label/${encodeURIComponent(name)}?t=${Date.now()}`; img.style.display = 'block'; applyLabelPrintStyle();
  document.getElementById('labelEmpty').style.display = 'none'; const dl = document.getElementById('downloadLabelLink'); dl.href = `/api/label/${encodeURIComponent(name)}`; dl.style.display = 'inline-block';
}
async function rebuildCurrentLabel() {
  if (!currentLabelFile) return;
  const res = await fetch('/api/labels/rebuild', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({
    filename: currentLabelFile, mode: document.getElementById('labelMode').value, cols: parseInt(document.getElementById('labelCols').value || '3', 10),
    thermal_w: parseFloat(document.getElementById('thermalW').value) || 100, thermal_h: parseFloat(document.getElementById('thermalH').value) || 60,
    thermal_dpi: parseInt(document.getElementById('thermalDpi').value || '203', 10), show_logo: document.getElementById('labelLogo').checked, show_edges: document.getElementById('labelEdges').checked
  })});
  const data = await res.json();
  if (res.ok) { const outName = data.filename || currentLabelFile; await loadLabelsList(); const el = Array.from(document.querySelectorAll('#labelsList .file-item')).find(x => x.textContent === outName); selectLabel(outName, el || null); }
  else alert(data.message || 'Ошибка');
}
async function loadGcodeList() {
  const res = await fetch('/api/files'), data = await res.json(), files = data.gcode || [], box = document.getElementById('gcodeList');
  if (!files.length) { box.innerHTML = '<div class="hint">Файлов .nc пока нет.</div>'; return; }
  box.innerHTML = files.map((f, i) => `<div class="file-item ${i===0?'active':''}" onclick="selectGcode('${f}', this)">${f}</div>`).join('');
  selectGcode(files[0], box.firstChild);
}
async function selectGcode(name, el) {
  currentGcodeFile = name; document.querySelectorAll('#gcodeList .file-item').forEach(x => x.classList.remove('active')); if (el) el.classList.add('active');
  const res = await fetch(`/api/gcode/${encodeURIComponent(name)}`); document.getElementById('gcodeView').value = await res.text();
  const dl = document.getElementById('downloadNcLink'); dl.href = `/api/gcode/${encodeURIComponent(name)}?download=1`; dl.style.display = 'inline-block';
}
async function loadUsbDrives() {
  const res = await fetch('/api/usb'), data = await res.json(), sel = document.getElementById('usbSelect'), drives = data.drives || [];
  sel.innerHTML = '';
  if (!drives.length) { const o = document.createElement('option'); o.value = ''; o.textContent = 'Флешки не найдены'; sel.appendChild(o); }
  else drives.forEach(d => { const o = document.createElement('option'); o.value = d; o.textContent = `Флешка ${d}`; sel.appendChild(o); });
}
async function sendToUsb(allFiles) {
  const drive = document.getElementById('usbCustomPath').value.trim() || document.getElementById('usbSelect').value;
  if (!drive) { document.getElementById('gcodeStatus').textContent = 'Выберите флешку или укажите путь.'; return; }
  const res = await fetch('/api/gcode/send_usb', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ target_dir: drive, filename: currentGcodeFile, all_files: allFiles }) });
  const data = await res.json(); document.getElementById('gcodeStatus').textContent = data.message || 'Готово';
}
async function openOutFolder() { await fetch('/api/open_out', { method: 'POST' }); }
function copyGcode() { const v = document.getElementById('gcodeView'); v.select(); document.execCommand('copy'); }

syncGapWithCutter();
reloadSheets(true, false);
</script>
</body>
</html>
"""


# ==============================================================================
# БЛОК 8. API-МАРШРУТЫ FLASK И ЗАПУСК ОКНА
# ==============================================================================
@app.get("/")
def index():
    return HTML_PAGE


@app.get("/api/sheets")
def api_sheets():
    sheet_w = float(request.args.get("sheet_w", DEFAULT_SHEET_W))
    sheet_h = float(request.args.get("sheet_h", DEFAULT_SHEET_H))
    cutter_d = float(request.args.get("cutter_d", DEFAULT_CUTTER_D))
    part_gap = float(request.args.get("part_gap", cutter_d))
    margin = float(request.args.get("margin", DEFAULT_MARGIN))
    use_remnants = request.args.get("use_remnants", "1") == "1"
    compact = request.args.get("compact", "1") == "1"
    variant = int(request.args.get("variant", "0"))
    sheets, all_layers, new_layers, saved_layers, profiles = build_sheets_cache(
        sheet_w=sheet_w, sheet_h=sheet_h, cutter_d=cutter_d, part_gap=part_gap, margin=margin,
        use_remnants=use_remnants, compact=compact, variant=variant,
    )
    CACHE.update({"sheets": sheets, "layers": all_layers, "new_layers": new_layers, "saved_layers": saved_layers, "profiles": profiles, "cutter_d": cutter_d, "part_gap": part_gap, "variant": variant})
    return jsonify({"sheets": sheets, "layers": all_layers, "new_layers": new_layers, "saved_layers": saved_layers, "profiles": profiles, "remnants": load_remnants()})


@app.post("/api/remnants/save_from_sheet")
def api_save_remnant():
    payload = request.get_json(force=True)
    sheet = next((s for s in CACHE["sheets"] if s["id"] == payload.get("sheet_id")), None)
    if not sheet:
        return jsonify({"message": "Лист не найден"}), 404
    margin = float(payload.get("margin", DEFAULT_MARGIN))
    max_y = max((float(p["y"]) + float(p["h"]) for p in (sheet.get("parts") or [])), default=0.0)
    rem_w, rem_h = round(float(sheet["sheet_w"]), 1), round(float(sheet["sheet_h"]) - max_y - margin, 1)
    if rem_h < 100.0:
        return jsonify({"message": f"Свободная высота сверху всего {rem_h:.0f} мм (слишком мало для остатка)."}), 400
    remnants = load_remnants()
    remnants.append({"id": f"rem_{sheet['thickness']}mm_{int(time.time())}", "thickness": sheet["thickness"], "w": rem_w, "h": rem_h})
    save_remnants(remnants)
    return jsonify({"message": f"Сохранён остаток {int(round(rem_w))}×{int(round(rem_h))} мм ({sheet['thickness']} мм)", "total": len(remnants)})


@app.post("/api/layers")
def api_layers():
    payload = request.get_json(force=True)
    profiles = load_layer_profiles()
    for k, v in (payload.get("profiles") or {}).items():
        profiles[k.upper()] = normalize_rule(v)
    save_layer_profiles(profiles)
    CACHE.update({"profiles": profiles, "saved_layers": sorted(profiles.keys()), "new_layers": []})
    return jsonify({"message": f"Сохранено слоёв: {len(profiles)} ({LAYER_PROFILES_FILE})"})


@app.get("/api/files")
def api_files():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    return jsonify({"labels": sorted([p.name for p in OUT_DIR.glob("labels_*.png")], reverse=True), "gcode": sorted([p.name for p in OUT_DIR.glob("*.nc")], reverse=True)})


@app.get("/api/label/<filename>")
def api_label(filename: str):
    path = (OUT_DIR / Path(filename).name).resolve()
    if not path.exists() or path.parent != OUT_DIR.resolve():
        return "Not found", 404
    return send_file(str(path), mimetype="image/png")


@app.post("/api/labels/rebuild")
def api_labels_rebuild():
    payload = request.get_json(force=True)
    filename = Path(payload.get("filename", "")).name
    m = re.match(r"^labels_(?:bw|thermal)_(.+)\.png$", filename)
    if not m:
        return jsonify({"message": "Некорректное имя файла бирок"}), 400
    sheet_id = m.group(1)
    sheet = next((s for s in CACHE["sheets"] if s["id"] == sheet_id), None)
    if not sheet:
        return jsonify({"message": "Данные листа не найдены в кэше"}), 404
    order = json.loads(ORDER_FILE.read_text(encoding="utf-8")).get("order") or [] if ORDER_FILE.exists() else []
    parts_by_uid = {p["uid"]: p for p in sheet["parts"]}
    ordered_parts = [parts_by_uid[u] for u in order if u in parts_by_uid] + [p for p in sheet["parts"] if p["uid"] not in order]
    if str(payload.get("mode", "sheet")) == "thermal":
        out_name = f"labels_thermal_{sheet_id}.png"
        export_thermal_labels_png(sheet, ordered_parts, OUT_DIR / out_name, label_w_mm=float(payload.get("thermal_w", 100.0)), label_h_mm=float(payload.get("thermal_h", 60.0)), dpi=int(payload.get("thermal_dpi", 203)), show_logo=bool(payload.get("show_logo", True)), show_edges=bool(payload.get("show_edges", True)))
    else:
        out_name = f"labels_bw_{sheet_id}.png"
        export_labels_bw_png(sheet, ordered_parts, OUT_DIR / out_name, cols=int(payload.get("cols", 3)), show_logo=bool(payload.get("show_logo", True)), show_edges=bool(payload.get("show_edges", True)))
    return jsonify({"message": "Бирки пересобраны", "filename": out_name})


@app.get("/api/gcode/<filename>")
def api_gcode(filename: str):
    path = (OUT_DIR / Path(filename).name).resolve()
    if not path.exists() or path.parent != OUT_DIR.resolve():
        return "Not found", 404
    if request.args.get("download") == "1":
        return send_file(str(path), as_attachment=True, download_name=path.name)
    return path.read_text(encoding="ascii", errors="replace"), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/api/usb")
def api_usb():
    return jsonify({"drives": detect_removable_drives()})


@app.post("/api/gcode/send_usb")
def api_send_usb():
    payload = request.get_json(force=True)
    target = Path(str(payload.get("target_dir", "")).strip())
    if not target.exists():
        return jsonify({"message": f"Путь не найден: {target}"}), 400
    dest_dir = target / "NC_OUT"
    dest_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(OUT_DIR.glob("*.nc")) if payload.get("all_files") else ([OUT_DIR / Path(payload.get("filename", "")).name] if (OUT_DIR / Path(payload.get("filename", "")).name).exists() else [])
    if not files:
        return jsonify({"message": "Нет .nc файлов для отправки"}), 404
    copied = [shutil.copy2(str(f), str(dest_dir / f.name)) and f.name for f in files]
    return jsonify({"message": f"Отправлено на {dest_dir}: {', '.join(copied)}"})


@app.post("/api/open_out")
def api_open_out():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(OUT_DIR.resolve()))
    else:
        subprocess.Popen(["xdg-open", str(OUT_DIR.resolve())])
    return jsonify({"ok": True})


@app.post("/api/export")
def api_export():
    payload = request.get_json(force=True)
    sheet_id, order, entry_points = payload.get("sheet_id"), payload.get("order", []), payload.get("entry_points") or {}
    cutter_r = float(payload.get("cutter_d", DEFAULT_CUTTER_D)) / 2.0
    origin = str(payload.get("origin", "BL"))
    profiles = load_layer_profiles()
    for k, v in (payload.get("profiles") or {}).items():
        profiles[k.upper()] = normalize_rule(v)
    save_layer_profiles(profiles)
    sheet = next((s for s in CACHE["sheets"] if s["id"] == sheet_id), None)
    if not sheet:
        return jsonify({"message": "Лист не найден"}), 404
    sw, sh = float(sheet["sheet_w"]), float(sheet["sheet_h"])
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ORDER_FILE.write_text(json.dumps({"sheet_id": sheet_id, "order": order, "entry_points": entry_points, "origin": origin}, ensure_ascii=False, indent=2), encoding="utf-8")
    parts_by_uid = {p["uid"]: p for p in sheet["parts"]}
    ordered_parts = [parts_by_uid[u] for u in order if u in parts_by_uid] + [p for p in sheet["parts"] if p["uid"] not in order]
    lines = ["G90", "G49", "M3 S18000", "G0 Z10.000"]

    # 1. Круги (отверстия / круглые выборки / сверление)
    for p in ordered_parts:
        for h in p.get("holes", []):
            rule = normalize_rule(profiles.get(h["layer"].upper(), default_rule_for_layer(h["layer"])))
            strat_h = rule["strategy"]
            hx, hy = apply_origin(float(h["x"]), float(h["y"]), sw, sh, origin)
            hr = float(h["r"])
            depth = float(rule.get("depth", 12.5))
            pass_depth = float(rule.get("pass_depth", 6.0))
            fz = float(rule.get("feed_z", 4500.0))
            fxy = float(rule.get("feed_xy", 4300.0))
            direction = str(rule.get("direction", "CCW"))
            stepover_pct = float(rule.get("stepover_pct", 50.0))
            allowance = float(rule.get("allowance", -0.1))
            pocket_start = str(rule.get("pocket_start", "inside"))
            spiral_entry = bool(rule.get("spiral_entry", False))

            if strat_h == "drill":
                emit_drill(lines, hx, hy, depth, pass_depth, fz)
            elif strat_h == "pocket_offset":
                emit_pocket_circle_offset(
                    lines, hx, hy, hr, cutter_r, depth, pass_depth, fz, fxy,
                    direction=direction, stepover_pct=stepover_pct,
                    allowance=allowance, pocket_start=pocket_start,
                    spiral_entry=spiral_entry,
                )
            elif strat_h == "contour_out":
                emit_circle_contour(lines, hx, hy, hr + cutter_r - allowance, depth, pass_depth, fz, fxy, direction=direction, spiral_entry=spiral_entry)
            else:  # contour_in
                emit_circle_contour(lines, hx, hy, max(0.1, hr - cutter_r - allowance), depth, pass_depth, fz, fxy, direction=direction, spiral_entry=spiral_entry)

    # 2. Прямоугольники и контуры
    for p in ordered_parts:
        ep = entry_points.get(p["uid"])
        for c in p.get("contours", []):
            rule = normalize_rule(profiles.get(c["layer"].upper(), default_rule_for_layer(c["layer"])))
            strat = rule["strategy"]
            pts = [(float(x), float(y)) for x, y in c["points"]]
            if len(pts) < 3:
                continue

            fz = float(rule.get("feed_z", 3000.0))
            fxy = float(rule.get("feed_xy", 4500.0))
            depth = float(rule.get("depth", 16.3))
            pass_depth = float(rule.get("pass_depth", 6.0))
            direction = str(rule.get("direction", "CCW"))
            stepover_pct = float(rule.get("stepover_pct", 50.0))
            allowance = float(rule.get("allowance", -0.1))
            pocket_start = str(rule.get("pocket_start", "inside"))
            spiral_entry = bool(rule.get("spiral_entry", False))

            if strat == "drill":
                cx = sum(x for x, _ in pts) / len(pts)
                cy = sum(y for _, y in pts) / len(pts)
                hx, hy = apply_origin(cx, cy, sw, sh, origin)
                emit_drill(lines, hx, hy, depth, pass_depth, fz)
                continue

            if strat == "pocket_offset":
                pts_orig = [apply_origin(x, y, sw, sh, origin) for x, y in pts]
                emit_pocket_offset(
                    lines, pts_orig, cutter_r, depth, pass_depth, fz, fxy,
                    direction=direction, stepover_pct=stepover_pct,
                    allowance=allowance, pocket_start=pocket_start,
                    spiral_entry=spiral_entry,
                )
                continue

            if strat == "contour_out":
                pts = offset_poly_outward(pts, cutter_r - allowance)
            else:  # contour_in
                pts = offset_poly_inward(pts, cutter_r + allowance)

            pts = set_poly_direction(pts, direction)
            if ep and "x" in ep and "y" in ep:
                pts = rotate_poly_to_nearest(pts, (float(ep["x"]), float(ep["y"])))
            pts = [apply_origin(x, y, sw, sh, origin) for x, y in pts]

            if spiral_entry:
                emit_contour_spiral(lines, pts, depth, pass_depth, fz, fxy)
            else:
                sx, sy = pts[0]
                lines.extend([f"G0 X{sx:.3f} Y{sy:.3f}", "G0 Z2.000"])
                for z in z_passes(depth, pass_depth):
                    lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
                    lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}" for x, y in pts[1:])
                    lines.append(f"G1 X{sx:.3f} Y{sy:.3f} F{fxy:.0f}")
                lines.append("G0 Z10.000")

    lines.extend(["G0 Z10.000", "G0 X0.000 Y0.000", "M05", "M02"])
    nc_path = OUT_DIR / f"nested_{sheet_id}.nc"
    nc_path.write_text("\n".join(lines) + "\n", encoding="ascii")
    doc = ezdxf.new("R2000")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (sw, 0), (sw, sh), (0, sh)], close=True, dxfattribs={"layer": "SHEET"})
    for idx, p in enumerate(ordered_parts, start=1):
        for c in p.get("contours", []):
            msp.add_lwpolyline(c["points"], close=True, dxfattribs={"layer": c["layer"]})
        for h in p.get("holes", []):
            msp.add_circle((h["x"], h["y"]), h["r"], dxfattribs={"layer": h["layer"]})
        msp.add_text(f"{idx}:{p['label']}", dxfattribs={"height": 25.0, "insert": (p["x"] + 15, p["y"] + 15)})
    dxf_path = OUT_DIR / f"nested_{sheet_id}.dxf"
    doc.saveas(str(dxf_path))
    labels_path = OUT_DIR / f"labels_bw_{sheet_id}.png"
    export_labels_bw_png(sheet, ordered_parts, labels_path, cols=int(payload.get("label_cols", 3)), show_logo=bool(payload.get("label_logo", True)), show_edges=bool(payload.get("label_edges", True)))
    return jsonify({"message": f"Сохранено (ноль {origin}): {nc_path}, {dxf_path}, {labels_path}"})


if __name__ == "__main__":
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=5050, debug=False, use_reloader=False), daemon=True).start()
    webview.create_window("ЧПУ Раскрой — Mach2", "http://127.0.0.1:5050", width=1360, height=900)
    webview.start()