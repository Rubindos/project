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
from PIL import Image, ImageDraw, ImageFont

try:
    import win32print
except ImportError:
    win32print = None

app = Flask(__name__)

BASE_DIR = Path(".")
DXF_IN_DIR = BASE_DIR / "dxf_in"
OUT_DIR = BASE_DIR / "out_ui"
ORDER_FILE = OUT_DIR / "cut_order.json"
LAYER_PROFILES_FILE = OUT_DIR / "layer_profiles.json"
REMNANTS_FILE = OUT_DIR / "remnants.json"
SCRAP_FILE = OUT_DIR / "scrap_queue.json"
PRINTER_SETTINGS_FILE = OUT_DIR / "printer_settings.json"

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
    "allowance": 0.0,
    "pocket_start": "inside",
    "spiral_entry": False,
}

DEFAULT_THERMAL_SETTINGS = {
    "printer_name": "",
    "label_w_mm": 75.0,
    "label_h_mm": 120.0,
    "gap_mm": 2.0,
    "dpi": 203,
    "speed": 4,
    "density": 10,
    "direction": 1,
    "offset_x_mm": 0.0,
    "offset_y_mm": 0.0,
    "rotate": 0,
    "copies": 1,
    "layout_mode": "two_up",
    "show_logo": True,
    "show_edges": True,
    "show_qr": False,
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
    back_contours: List[Tuple[str, List[Tuple[float, float]]]] = field(default_factory=list)
    back_source: Optional[str] = None
    layers: List[str] = field(default_factory=list)
    edge_sides: List[str] = field(default_factory=list)
    open_paths: List[Tuple[str, List[Tuple[float, float]]]] = field(default_factory=list)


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
    back_contours: List[Tuple[str, List[Tuple[float, float]]]] = field(default_factory=list)
    back_source: Optional[str] = None
    edge_sides: List[str] = field(default_factory=list)
    open_paths: List[Tuple[str, List[Tuple[float, float]]]] = field(default_factory=list)


def is_back_side_name(name: str) -> bool:
    return bool(re.search(r"_O(?:_|$)", name.strip(), re.IGNORECASE))


def base_part_key(name: str) -> str:
    s = re.sub(r"_O(?=_|$)", "", name.strip(), flags=re.IGNORECASE)
    s = re.sub(r"__+", "_", s).strip("_")
    return s.upper()


def is_back_layer(layer: str) -> bool:
    return layer.strip().upper().startswith("B_")


def is_outer_contour_layer(layer: str) -> bool:
    u = re.sub(r"^B_", "", layer.strip().upper())
    return bool(re.match(r"^FK_\d+", u)) or u == "CONTOUR"


def is_inner_contour_layer(layer: str) -> bool:
    u = re.sub(r"^B_", "", layer.strip().upper())
    return bool(re.match(r"^IK_\d+", u))


def is_groove_layer(layer: str) -> bool:
    u = re.sub(r"^B_", "", layer.strip().upper())
    return bool(re.match(r"^(?:NZ|N2|VO)(?:_|$)", u))


def is_contour_layer(layer: str) -> bool:
    return (
        is_outer_contour_layer(layer)
        or is_inner_contour_layer(layer)
        or is_groove_layer(layer)
    )


def extract_thickness(layer: str) -> Optional[str]:
    m = re.match(r"^(?:B_)?(?:FK|IK|S)_(\d+)", layer.strip(), re.IGNORECASE)
    return m.group(1) if m else None


def is_edge_layer(layer: str) -> bool:
    return layer.strip().upper().startswith("ED_")


def parse_qty_from_name(name: str) -> int:
    m = re.match(r"^(?:[IVXLCDM]+_)?\d+(?:_O)?_(\d+)$", name.strip(), re.IGNORECASE)
    if not m:
        return 1
    return max(1, int(m.group(1)))


def clean_poly(pts: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-6:
            out.append(p)
    if len(out) > 2 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= 1e-6:
        out.pop()
    return out


def _circle_to_poly(cx: float, cy: float, r: float, segs: int = 48) -> List[Tuple[float, float]]:
    if r <= 1e-6:
        return []
    return [
        (cx + r * math.cos(2.0 * math.pi * i / segs), cy + r * math.sin(2.0 * math.pi * i / segs))
        for i in range(segs)
    ]


def _segment_to_strip_poly(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    half_width: float = 0.5,
) -> List[Tuple[float, float]]:
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    ln = math.hypot(dx, dy)
    if ln <= 1e-6:
        return []
    nx, ny = -dy / ln * half_width, dx / ln * half_width
    return [
        (p1[0] + nx, p1[1] + ny),
        (p2[0] + nx, p2[1] + ny),
        (p2[0] - nx, p2[1] - ny),
        (p1[0] - nx, p1[1] - ny),
    ]


def _arc_points_from_bulge(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    bulge: float,
    min_segs: int = 8,
    max_segs: int = 48,
) -> List[Tuple[float, float]]:
    if abs(bulge) < 1e-6:
        return [p2]
    x1, y1 = p1
    x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    if chord < 1e-6:
        return [p2]

    theta = 4.0 * math.atan(bulge)
    sin_half = math.sin(abs(theta) / 2.0)
    if sin_half < 1e-6:
        return [p2]
    radius = chord / (2.0 * sin_half)

    dist_center = radius * math.cos(abs(theta) / 2.0)
    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    ux, uy = -dy / chord, dx / chord
    sign = 1.0 if bulge > 0 else -1.0
    cx = mx + sign * ux * dist_center
    cy = my + sign * uy * dist_center

    start_ang = math.atan2(y1 - cy, x1 - cx)
    segs = max(min_segs, min(max_segs, int(math.ceil(abs(theta) / (math.pi / 16.0)))))

    pts: List[Tuple[float, float]] = []
    for k in range(1, segs):
        ang = start_ang + theta * (k / segs)
        pts.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    pts.append(p2)
    return pts


def _lwpoly_to_points_with_arcs(entity) -> List[Tuple[float, float]]:
    raw = list(entity.get_points("xyseb"))
    if not raw:
        return []
    n = len(raw)
    is_closed = bool(getattr(entity, "closed", False))
    out: List[Tuple[float, float]] = [(float(raw[0][0]), float(raw[0][1]))]
    seg_count = n if is_closed else n - 1
    for i in range(seg_count):
        x1, y1, _, _, bulge = raw[i]
        x2, y2, _, _, _ = raw[(i + 1) % n]
        p1 = (float(x1), float(y1))
        p2 = (float(x2), float(y2))
        out.extend(_arc_points_from_bulge(p1, p2, float(bulge)))
    return clean_poly(out)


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
    u_clean = re.sub(r"^B_", "", u)

    m_fk = re.match(r"^FK_(\d+)", u_clean)
    if m_fk or u_clean == "CONTOUR":
        depth = float(m_fk.group(1)) + 0.3 if m_fk else 16.3
        return {
            **DEFAULT_LAYER_RULE,
            "strategy": "contour_out",
            "direction": "CCW",
            "depth": depth,
            "pass_depth": 6.0,
            "feed_z": 3000.0,
            "feed_xy": 4500.0,
            "allowance": 0.0,
            "spiral_entry": False,
        }

    m_ik = re.match(r"^IK_(\d+)", u_clean)
    if m_ik:
        depth = float(m_ik.group(1)) + 0.3
        return {
            **DEFAULT_LAYER_RULE,
            "strategy": "contour_in",
            "direction": "CCW",
            "depth": depth,
            "pass_depth": 6.0,
            "feed_z": 3000.0,
            "feed_xy": 4500.0,
            "allowance": 0.0,
            "spiral_entry": False,
        }

    if u_clean.startswith(("NZ_", "N2_", "VO_")):
        parts = u_clean.split("_")
        depth = 4.0
        if len(parts) >= 2:
            try:
                depth = float(parts[-1].replace(",", "."))
            except ValueError:
                depth = 4.0
        return {
            **DEFAULT_LAYER_RULE,
            "strategy": "pocket_offset",
            "direction": "CCW",
            "depth": depth,
            "pass_depth": min(3.0, depth) if depth > 0 else 3.0,
            "feed_z": 4500.0,
            "feed_xy": 4300.0,
            "allowance": 0.0,
            "pocket_start": "inside",
            "spiral_entry": False,
        }

    if u_clean.startswith("Z_"):
        parts = u_clean.split("_")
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
            "allowance": 0.0,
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
    try:
        merged["allowance"] = float(merged.get("allowance", 0.0))
    except (TypeError, ValueError):
        merged["allowance"] = 0.0
    return merged


def load_part(dxf_path: Path) -> PartTemplate:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    part_name = dxf_path.stem
    thickness: Optional[str] = None
    contours: List[Tuple[str, List[Tuple[float, float]]]] = []
    back_contours: List[Tuple[str, List[Tuple[float, float]]]] = []
    open_paths: List[Tuple[str, List[Tuple[float, float]]]] = []
    holes: List[Tuple[str, float, float, float]] = []
    edge_segs: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    layers_set = set()
    outer_xs, outer_ys = [], []
    all_xs, all_ys = [], []

    for e in msp:
        etype = e.dxftype()
        layer = (e.dxf.layer or "0").strip()
        u_layer = layer.upper()
        if (
            not is_edge_layer(u_layer)
            and u_layer not in ("NAME", "SHEET")
            and not u_layer.startswith(("S_", "HO"))
        ):
            layers_set.add(u_layer)

        if etype == "MTEXT" and u_layer == "NAME":
            txt = (getattr(e, "text", "") or "").strip()
            if txt:
                part_name = txt
        elif etype == "CIRCLE":
            cx, cy, r = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            if is_inner_contour_layer(u_layer):
                if thickness is None:
                    thickness = extract_thickness(u_layer)
                poly = _circle_to_poly(cx, cy, r)
                if len(poly) >= 3:
                    if is_back_layer(u_layer):
                        back_contours.append((u_layer, poly))
                    else:
                        contours.append((u_layer, poly))
                    all_xs.extend([cx - r, cx + r])
                    all_ys.extend([cy - r, cy + r])
            elif not is_contour_layer(u_layer) and not is_edge_layer(u_layer):
                holes.append((u_layer, cx, cy, r))
        elif etype == "LWPOLYLINE":
            pts = _lwpoly_to_points_with_arcs(e)
            if is_contour_layer(u_layer):
                if thickness is None:
                    thickness = extract_thickness(u_layer)
                # NZ/N2 — пазы: открытая полилиния является осевой траекторией
                # фрезы, а не узким замкнутым карманом. Закрытая геометрия
                # (например, выемка VO) остаётся контуром для pocket_offset.
                if is_groove_layer(u_layer) and not bool(getattr(e, "closed", False)):
                    if len(pts) >= 2:
                        if is_back_layer(u_layer):
                            back_contours.append((u_layer, pts))
                        else:
                            open_paths.append((u_layer, pts))
                        all_xs.extend(x for x, _ in pts)
                        all_ys.extend(y for _, y in pts)
                elif len(pts) >= 3:
                    if is_back_layer(u_layer):
                        back_contours.append((u_layer, pts))
                    else:
                        contours.append((u_layer, pts))
                    if is_outer_contour_layer(u_layer):
                        for x, y in pts:
                            outer_xs.append(x)
                            outer_ys.append(y)
                    for x, y in pts:
                        all_xs.append(x)
                        all_ys.append(y)
            elif is_edge_layer(u_layer) and len(pts) >= 2:
                for i in range(len(pts) - 1):
                    edge_segs.append((pts[i], pts[i + 1]))
        elif etype == "LINE":
            p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
            p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
            if is_edge_layer(u_layer):
                edge_segs.append((p1, p2))
            elif is_groove_layer(u_layer):
                if is_back_layer(u_layer):
                    back_contours.append((u_layer, [p1, p2]))
                else:
                    open_paths.append((u_layer, [p1, p2]))
                all_xs.extend([p1[0], p2[0]])
                all_ys.extend([p1[1], p2[1]])

    if not contours and not back_contours and not open_paths:
        if holes:
            all_xs = [h[1] - h[3] for h in holes] + [h[1] + h[3] for h in holes]
            all_ys = [h[2] - h[3] for h in holes] + [h[2] + h[3] for h in holes]
        else:
            raise ValueError(f"Нет контура в {dxf_path.name}")

    xs = outer_xs if outer_xs else all_xs
    ys = outer_ys if outer_ys else all_ys
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx, dy = -min_x, -min_y

    contours = [(lay, [(x + dx, y + dy) for x, y in pts]) for lay, pts in contours]
    back_contours = [(lay, [(x + dx, y + dy) for x, y in pts]) for lay, pts in back_contours]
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
        back_contours,
        None,
        sorted(layers_set),
        edge_sides,
        open_paths,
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
                for lay, pts in m.back_contours:
                    mirrored = [(max(0.0, f.width - x), y) for x, y in pts]
                    f.back_contours.append((lay, mirrored))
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
        return (sheet_w - x, y) if False else (x - sheet_w, y)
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
    back_contours = [
        (lay, [transform_pt(pt, ang, tx, ty, cx, cy) for pt in pts]) for lay, pts in tpl.back_contours
    ]
    open_paths = [
        (lay, [transform_pt(pt, ang, tx, ty, cx, cy) for pt in pts]) for lay, pts in tpl.open_paths
    ]
    rotated_edges = rotate_edge_sides(tpl.edge_sides, ang)
    return poly, holes, back_holes, back_contours, rotated_edges, open_paths


def part_dict_to_template(part_dict: dict, thickness: str) -> PartTemplate:
    w = float(part_dict.get("w", 0.0))
    h = float(part_dict.get("h", 0.0))
    px = float(part_dict.get("x", 0.0))
    py = float(part_dict.get("y", 0.0))

    contours: List[Tuple[str, List[Tuple[float, float]]]] = []
    for c in part_dict.get("contours") or []:
        lay = str(c.get("layer", "FK_16")).upper()
        pts = [(float(x) - px, float(y) - py) for x, y in (c.get("points") or [])]
        if len(pts) >= 3:
            contours.append((lay, pts))
    if not contours and w > 0 and h > 0:
        contours.append((f"FK_{thickness}", [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]))

    holes = [
        (str(h_item.get("layer", "DRILL")).upper(), float(h_item["x"]) - px, float(h_item["y"]) - py, float(h_item["r"]))
        for h_item in (part_dict.get("holes") or [])
    ]
    back_holes = [
        (str(h_item.get("layer", "DRILL")).upper(), float(h_item["x"]) - px, float(h_item["y"]) - py, float(h_item["r"]))
        for h_item in (part_dict.get("back_holes") or [])
    ]
    back_contours = [
        (str(c.get("layer", "B_NZ_4")).upper(), [(float(x) - px, float(y) - py) for x, y in (c.get("points") or [])])
        for c in (part_dict.get("back_contours") or [])
        if len(c.get("points") or []) >= 3
    ]
    layers = sorted({lay for lay, _ in contours} | {lay for lay, _, _, _ in holes} | {lay for lay, _ in back_contours})
    name = str(part_dict.get("name") or part_dict.get("label") or "SCRAP")
    return PartTemplate(
        name=name,
        qty=1,
        thickness=str(thickness),
        width=w,
        height=h,
        area=w * h,
        contours=contours,
        holes=holes,
        back_holes=back_holes,
        back_contours=back_contours,
        back_source=part_dict.get("back_source"),
        layers=layers,
        edge_sides=list(part_dict.get("edge_sides") or []),
    )


def make_short_nc_name(sheet: dict) -> str:
    th = str(sheet.get("thickness") or "X").replace("unknown", "X")
    idx = sheet.get("sheet_idx", 1)
    if sheet.get("is_scrap"):
        tag = "P"
    elif sheet.get("is_remnant"):
        tag = "R"
    else:
        tag = "L"
    return f"{th}_{tag}{idx}.nc"


# ==============================================================================
# БЛОК 3. РАСКЛАДКА ДЕТАЛЕЙ НА ЛИСТЕ (АЛГОРИТМ MAXRECTS + ТЕКСТУРА ПО Y)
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
    allow_new_sheets: bool = True,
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
            if allow_new_sheets:
                new_sh = MaxRectsSheet(
                    usable_w, usable_h, gap, heuristic=heuristic, is_remnant=False, orig_w=sheet_w, orig_h=sheet_h
                )
                if new_sh.try_place(tpl, label, allow_rotate):
                    sheets.append(new_sh)
                else:
                    unplaced_count += 1
            else:
                unplaced_count += 1

    out: List[Tuple[float, float, bool, str, List[PlacedPart]]] = []
    for s_idx, sh in enumerate(sheets):
        if not sh.placed:
            continue
        parts: List[PlacedPart] = []
        for p_idx, (tpl, label, ang, px, py, pw, ph) in enumerate(sh.placed):
            wx, wy = px + margin, py + margin
            poly, holes, back_holes, back_contours, edges, open_paths = _place_geom(tpl, ang, wx, wy, pw, ph)
            uid = f"s{s_idx}_{p_idx}_{label}"
            parts.append(
                PlacedPart(uid, tpl.name, label, tpl.thickness, ang, wx, wy, pw, ph, poly, holes, back_holes, back_contours, tpl.back_source, edges, open_paths)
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
    allow_new_sheets: bool = True,
) -> List[Tuple[float, float, bool, str, List[PlacedPart]]]:
    gap = max(0.0, part_gap)
    base_instances = [(t, f"{t.name}#{i + 1}") for t in templates for i in range(t.qty)]

    if not allow_rotate:
        sort_strategies = [
            ("GROUP_WIDTH", lambda x: (round(x[0].width / 5.0), x[0].height, x[0].area)),
            ("WIDTH", lambda x: (x[0].width, x[0].height)),
            ("HEIGHT", lambda x: (x[0].height, x[0].width)),
            ("GROUP_HEIGHT", lambda x: (round(x[0].height / 5.0), x[0].width, x[0].area)),
            ("AREA", lambda x: (x[0].area, x[0].height)),
            ("MAX_SIDE", lambda x: (max(x[0].width, x[0].height), x[0].area)),
        ]
        heuristics = ["STRIP_Y", "LEFT_BL", "BSSF_X", "BAF_X", "CP_X", "BLSF_X", "BSSF", "BAF"]
    else:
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
                ordered, sheet_w, sheet_h, gap, margin, allow_rotate, h_name, remnants_for_th,
                allow_new_sheets=allow_new_sheets,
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


def offset_poly_outward(
    pts: List[Tuple[float, float]],
    offset: float,
    miter_limit: float = 1.6,
) -> List[Tuple[float, float]]:
    if len(pts) < 3 or abs(offset) <= 1e-6:
        return list(pts)
    area = poly_area_signed(pts)
    if abs(area) <= 1e-9:
        return list(pts)
    out_sign = 1.0 if area > 0 else -1.0
    n = len(pts)
    out: List[Tuple[float, float]] = []
    d = abs(offset)
    dir_sign = 1.0 if offset >= 0 else -1.0
    max_dist = d * max(1.0, miter_limit)

    for i in range(n):
        p0 = pts[(i - 1) % n]
        p1 = pts[i]
        p2 = pts[(i + 1) % n]

        v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 1e-6 or l2 < 1e-6:
            out.append(p1)
            continue

        n1x = out_sign * (v1y / l1)
        n1y = out_sign * (-v1x / l1)
        n2x = out_sign * (v2y / l2)
        n2y = out_sign * (-v2x / l2)

        bx, by = n1x + n2x, n1y + n2y
        bl = math.hypot(bx, by)
        if bl < 1e-6:
            out.append((p1[0] + dir_sign * n1x * d, p1[1] + dir_sign * n1y * d))
            continue

        miter_len = min((2.0 * d) / bl, max_dist)
        ux, uy = bx / bl, by / bl
        out.append((p1[0] + dir_sign * ux * miter_len, p1[1] + dir_sign * uy * miter_len))
    return out


def offset_poly_inward(pts: List[Tuple[float, float]], offset: float) -> List[Tuple[float, float]]:
    return offset_poly_outward(pts, -abs(offset))


def z_passes(depth: float, pass_depth: float) -> List[float]:
    total = abs(depth)
    step = max(0.5, abs(pass_depth))
    n = max(1, math.ceil(total / step))
    return [-round(total * i / n, 3) for i in range(1, n + 1)]


def emit_drill(lines: List[str], hx: float, hy: float, depth: float, pass_depth: float, fz: float) -> None:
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
    allowance: float = 0.0,
    pocket_start: str = "inside",
    spiral_entry: bool = False,
) -> None:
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


def emit_open_groove_path(
    lines: List[str],
    pts: List[Tuple[float, float]],
    depth: float,
    pass_depth: float,
    fz: float,
    fxy: float,
) -> None:
    """Фрезерование открытого паза по его осевой линии без замыкания контура."""
    if len(pts) < 2:
        return
    z_list = z_passes(depth, pass_depth)
    sx, sy = pts[0]
    lines.append(f"G0 X{sx:.3f} Y{sy:.3f} Z10.000")
    for z in z_list:
        # Каждый проход начинается с начала паза: после предыдущего
        # прохода фреза находится на его дальнем конце.
        lines.append("G0 Z2.000")
        lines.append(f"G0 X{sx:.3f} Y{sy:.3f}")
        lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
        for x, y in pts[1:]:
            lines.append(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}")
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
    allowance: float = 0.0,
    pocket_start: str = "inside",
    spiral_entry: bool = False,
) -> None:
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
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)
        center_loop = [(cx + (x - cx) * 0.2, cy + (y - cy) * 0.2) for x, y in work_pts]
        loops = [set_poly_direction(center_loop, direction)]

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
# БЛОК 5. БИРКИ (ПЕЧАТЬ НА ЛИСТЕ И ТЕРМОПРИНТЕР XPRINTER 420B TSPL)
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


def find_logo_pil() -> Optional[Image.Image]:
    for name in LOGO_CANDIDATES:
        p = BASE_DIR / name
        if p.exists():
            try:
                return Image.open(str(p)).convert("L")
            except Exception:
                return None
    return None


def load_thermal_settings() -> dict:
    if PRINTER_SETTINGS_FILE.exists():
        try:
            data = json.loads(PRINTER_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {**DEFAULT_THERMAL_SETTINGS, **data}
        except Exception:
            pass
    return dict(DEFAULT_THERMAL_SETTINGS)


def save_thermal_settings(cfg: dict) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    merged = {**DEFAULT_THERMAL_SETTINGS, **(cfg or {})}
    PRINTER_SETTINGS_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def list_windows_printers() -> List[str]:
    if win32print is None or os.name != "nt":
        return []
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    return [p[2] for p in win32print.EnumPrinters(flags)]


def _load_ttf(size: int, bold: bool = False):
    candidates = (
        ["arialbd.ttf", "DejaVuSans-Bold.ttf"] if bold else ["arial.ttf", "DejaVuSans.ttf"]
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> List[str]:
    words = text.split()
    if not words:
        return [""]
    lines: List[str] = []
    cur = words[0]
    for w in words[1:]:
        test = cur + " " + w
        bbox = draw.textbbox((0, 0), test, font=font)
        if (bbox[2] - bbox[0]) <= max_w:
            cur = test
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _draw_sheet_sketch(
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    sheet: dict,
    target: dict,
    show_edges: bool = True,
) -> None:
    bx0, by0, bx1, by1 = box
    bw = max(10, bx1 - bx0)
    bh = max(10, by1 - by0)
    sheet_w = max(1.0, float(sheet["sheet_w"]))
    sheet_h = max(1.0, float(sheet["sheet_h"]))
    scale = min(bw / sheet_w, bh / sheet_h)
    sw_px = sheet_w * scale
    sh_px = sheet_h * scale
    ox = bx0 + (bw - sw_px) / 2.0
    oy = by0 + (bh - sh_px) / 2.0

    draw.rectangle([ox, oy, ox + sw_px, oy + sh_px], fill=255, outline=0, width=2)

    for p in sheet.get("parts", []):
        px1 = ox + float(p["x"]) * scale
        py2 = oy + sh_px - float(p["y"]) * scale
        px2 = ox + (float(p["x"]) + float(p["w"])) * scale
        py1 = oy + sh_px - (float(p["y"]) + float(p["h"])) * scale
        is_t = p.get("uid") == target.get("uid")

        if not is_t:
            draw.rectangle([px1, py1, px2, py2], fill=255, outline=0, width=1)
        else:
            draw.rectangle([px1, py1, px2, py2], fill=255, outline=0, width=4)

            if show_edges:
                edge_sides = p.get("edge_sides") or []
                dw = max(1.0, px2 - px1)
                dh = max(1.0, py2 - py1)
                inset = max(4.0, min(dw, dh) * 0.16)
                ew = min(6, max(3, int(round(min(dw, dh) * 0.08))))
                if "Верх" in edge_sides:
                    draw.line([(px1 + inset, py1 + inset), (px2 - inset, py1 + inset)], fill=0, width=ew)
                if "Низ" in edge_sides:
                    draw.line([(px1 + inset, py2 - inset), (px2 - inset, py2 - inset)], fill=0, width=ew)
                if "Лево" in edge_sides:
                    draw.line([(px1 + inset, py1 + inset), (px1 + inset, py2 - inset)], fill=0, width=ew)
                if "Право" in edge_sides:
                    draw.line([(px2 - inset, py1 + inset), (px2 - inset, py2 - inset)], fill=0, width=ew)


def _draw_one_label_on_canvas(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    rect: Tuple[int, int, int, int],
    sheet: dict,
    target: dict,
    idx: int,
    cfg: dict,
    orientation: str = "portrait",
    compact: bool = False,
) -> None:
    x0, y0, x1, y1 = rect
    w = x1 - x0
    h = y1 - y0
    pad = max(6, int(round(min(w, h) * 0.035)))
    draw.rectangle([x0 + 2, y0 + 2, x1 - 2, y1 - 2], fill=255, outline=0, width=2)

    th_text = f"{sheet['thickness']} мм" if sheet.get("thickness") != "unknown" else "-"
    edge_sides = target.get("edge_sides") or []
    edge_info = ", ".join(edge_sides) if edge_sides else "нет"
    back_tag = " | ОБОРОТ" if target.get("back_source") else ""
    tag = " [ОСТ]" if sheet.get("is_remnant") else ""

    if orientation == "landscape" or compact:
        map_w = int(w * (0.32 if not compact else 0.30))
        sketch_box = (x0 + pad, y0 + pad, x0 + pad + map_w, y1 - pad)
        _draw_sheet_sketch(draw, sketch_box, sheet, target, show_edges=bool(cfg.get("show_edges", True)))

        tx = x0 + pad * 2 + map_w
        max_tw = max(40, x1 - tx - pad)
        f_title = _load_ttf(max(16, int(h * (0.11 if not compact else 0.13))), bold=True)
        f_size = _load_ttf(max(14, int(h * (0.085 if not compact else 0.10))), bold=True)
        f_body = _load_ttf(max(12, int(h * (0.072 if not compact else 0.085))), bold=False)

        ty = y0 + pad + (0 if compact else int(h * 0.04))
        for ln in _wrap_text(draw, f"#{idx} {target['label']}{tag}", f_title, max_tw)[:2]:
            draw.text((tx, ty), ln, fill=0, font=f_title)
            ty += int(f_title.size * 1.18)

        ty += int(h * 0.03)
        draw.text((tx, ty), f"{int(round(target['w']))} x {int(round(target['h']))} мм  |  {th_text}", fill=0, font=f_size)
        ty += int(f_size.size * 1.35)
        draw.text((tx, ty), f"Лист: {sheet['sheet_idx']}{back_tag}", fill=0, font=f_body)
        if cfg.get("show_edges", True):
            ty += int(f_body.size * 1.35)
            for ln in _wrap_text(draw, f"Кромка: {edge_info}", f_size, max_tw)[:2]:
                draw.text((tx, ty), ln, fill=0, font=f_size)
                ty += int(f_size.size * 1.18)
    else:
        sketch_h = int(h * 0.48)
        sketch_box = (x0 + pad * 2, y0 + pad * 2, x1 - pad * 2, y0 + pad + sketch_h)
        _draw_sheet_sketch(draw, sketch_box, sheet, target, show_edges=bool(cfg.get("show_edges", True)))

        tx = x0 + pad * 2
        ty = y0 + pad * 2 + sketch_h
        max_tw = max(40, w - pad * 4)

        f_title = _load_ttf(max(18, int(w * 0.085)), bold=True)
        f_size = _load_ttf(max(16, int(w * 0.068)), bold=True)
        f_body = _load_ttf(max(14, int(w * 0.058)), bold=False)

        for ln in _wrap_text(draw, f"#{idx} {target['label']}{tag}", f_title, max_tw)[:2]:
            draw.text((tx, ty), ln, fill=0, font=f_title)
            ty += int(f_title.size * 1.18)

        ty += int(h * 0.018)
        draw.text((tx, ty), f"{int(round(target['w']))} x {int(round(target['h']))} мм", fill=0, font=f_size)
        ty += int(f_size.size * 1.3)
        draw.text((tx, ty), f"Толщина: {th_text}  |  Лист: {sheet['sheet_idx']}{back_tag}", fill=0, font=f_body)
        if cfg.get("show_edges", True):
            ty += int(f_body.size * 1.35)
            for ln in _wrap_text(draw, f"Кромка: {edge_info}", f_size, max_tw)[:2]:
                draw.text((tx, ty), ln, fill=0, font=f_size)
                ty += int(f_size.size * 1.18)

    if cfg.get("show_logo", True):
        logo = find_logo_pil()
        if logo is not None:
            max_lw = int(w * (0.24 if not compact else 0.18))
            max_lh = int(h * (0.12 if not compact else 0.22))
            lc = logo.copy()
            lc.thumbnail((max_lw, max_lh))
            logo_l = lc.point(lambda px: 0 if px < 160 else 255, "L")
            img.paste(logo_l, (x1 - pad - 4 - logo_l.width, y1 - pad - 4 - logo_l.height))


def render_single_thermal_image(sheet: dict, target: dict, idx: int, cfg: dict) -> Image.Image:
    dpi = int(cfg.get("dpi", 203))
    dpmm = dpi / 25.4
    w_px = max(120, int(round(float(cfg.get("label_w_mm", 75.0)) * dpmm)))
    h_px = max(100, int(round(float(cfg.get("label_h_mm", 120.0)) * dpmm)))
    mode = str(cfg.get("layout_mode", "portrait"))

    if mode == "landscape":
        lw, lh = (max(w_px, h_px), min(w_px, h_px))
        img = Image.new("L", (lw, lh), 255)
        draw = ImageDraw.Draw(img)
        _draw_one_label_on_canvas(img, draw, (0, 0, lw, lh), sheet, target, idx, cfg, orientation="landscape")
        if h_px > w_px:
            img = img.rotate(90, expand=True)
    else:
        img = Image.new("L", (w_px, h_px), 255)
        draw = ImageDraw.Draw(img)
        _draw_one_label_on_canvas(img, draw, (0, 0, w_px, h_px), sheet, target, idx, cfg, orientation="portrait")

    rot = int(cfg.get("rotate", 0)) % 360
    if rot in (90, 180, 270):
        img = img.rotate(rot, expand=True)
    return img.convert("1")


def render_two_up_thermal_image(
    sheet: dict,
    pair: List[Tuple[int, dict]],
    cfg: dict,
) -> Image.Image:
    dpi = int(cfg.get("dpi", 203))
    dpmm = dpi / 25.4
    w_px = max(120, int(round(float(cfg.get("label_w_mm", 75.0)) * dpmm)))
    h_px = max(100, int(round(float(cfg.get("label_h_mm", 120.0)) * dpmm)))
    img = Image.new("L", (w_px, h_px), 255)
    draw = ImageDraw.Draw(img)

    half_h = h_px // 2
    gap = max(4, int(round(1.0 * dpmm)))

    if len(pair) >= 1:
        idx1, t1 = pair[0]
        _draw_one_label_on_canvas(img, draw, (0, 0, w_px, half_h - gap), sheet, t1, idx1, cfg, orientation="landscape", compact=True)

    dash = max(6, int(round(2.0 * dpmm)))
    for x in range(0, w_px, dash * 2):
        draw.line([(x, half_h), (min(w_px, x + dash), half_h)], fill=0, width=1)

    if len(pair) >= 2:
        idx2, t2 = pair[1]
        _draw_one_label_on_canvas(img, draw, (0, half_h + gap, w_px, h_px), sheet, t2, idx2, cfg, orientation="landscape", compact=True)

    rot = int(cfg.get("rotate", 0)) % 360
    if rot in (90, 180, 270):
        img = img.rotate(rot, expand=True)
    return img.convert("1")


def image_to_tspl_bitmap(img: Image.Image, cfg: dict) -> bytes:
    mono = img.convert("1")
    w_px, h_px = mono.size
    w_bytes = (w_px + 7) // 8
    raw = bytearray()
    for y in range(h_px):
        row_bits = 0
        bit_cnt = 0
        row_bytes = bytearray()
        for x in range(w_px):
            px = mono.getpixel((x, y))
            bit = 0 if px else 1
            row_bits = (row_bits << 1) | bit
            bit_cnt += 1
            if bit_cnt == 8:
                row_bytes.append(row_bits)
                row_bits = 0
                bit_cnt = 0
        if bit_cnt > 0:
            row_bytes.append(row_bits << (8 - bit_cnt))
        raw.extend(row_bytes)

    w_mm = float(cfg.get("label_w_mm", 75.0))
    h_mm = float(cfg.get("label_h_mm", 120.0))
    gap_mm = float(cfg.get("gap_mm", 2.0))
    speed = max(1, min(6, int(cfg.get("speed", 4))))
    density = max(0, min(15, int(cfg.get("density", 10))))
    direction = 1 if int(cfg.get("direction", 1)) else 0
    ox = int(round(float(cfg.get("offset_x_mm", 0.0)) * (int(cfg.get("dpi", 203)) / 25.4)))
    oy = int(round(float(cfg.get("offset_y_mm", 0.0)) * (int(cfg.get("dpi", 203)) / 25.4)))
    copies = max(1, int(cfg.get("copies", 1)))

    header = (
        f"SIZE {w_mm:.1f} mm, {h_mm:.1f} mm\r\n"
        f"GAP {gap_mm:.1f} mm, 0 mm\r\n"
        f"SPEED {speed}\r\n"
        f"DENSITY {density}\r\n"
        f"DIRECTION {direction}\r\n"
        f"REFERENCE {ox},{oy}\r\n"
        f"CLS\r\n"
        f"BITMAP 0,0,{w_bytes},{h_px},0,"
    ).encode("ascii")
    footer = f"\r\nPRINT {copies},1\r\n".encode("ascii")
    return header + bytes(raw) + footer


def send_raw_to_windows_printer(printer_name: str, data: bytes) -> None:
    if win32print is None:
        raise RuntimeError("Не установлен pywin32 (pip install pywin32)")
    h_printer = win32print.OpenPrinter(printer_name)
    try:
        win32print.StartDocPrinter(h_printer, 1, ("CNC Label", None, "RAW"))
        try:
            win32print.StartPagePrinter(h_printer)
            win32print.WritePrinter(h_printer, data)
            win32print.EndPagePrinter(h_printer)
        finally:
            win32print.EndDocPrinter(h_printer)
    finally:
        win32print.ClosePrinter(h_printer)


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
        ax.add_patch(Rectangle((target["x"], target["y"]), target["w"], target["h"], fill=False, edgecolor="black", linewidth=2.2, zorder=3))
        for c in target.get("contours", []):
            pts = c["points"]
            if len(pts) >= 3:
                poly = pts + [pts[0]]
                ax.plot([pt[0] for pt in poly], [pt[1] for pt in poly], linewidth=1.6, color="black", zorder=4)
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


def export_thermal_labels_png(
    sheet: dict,
    ordered_parts: List[dict],
    out_path: Path,
    label_w_mm: float = 75.0,
    label_h_mm: float = 120.0,
    dpi: int = 203,
    show_logo: bool = True,
    show_edges: bool = True,
    layout_mode: str = "two_up",
) -> None:
    if not ordered_parts:
        return
    cfg = {
        "label_w_mm": label_w_mm,
        "label_h_mm": label_h_mm,
        "dpi": dpi,
        "show_logo": show_logo,
        "show_edges": show_edges,
        "layout_mode": layout_mode,
        "rotate": 0,
    }
    imgs: List[Image.Image] = []
    if layout_mode == "two_up":
        indexed = list(enumerate(ordered_parts, start=1))
        for i in range(0, len(indexed), 2):
            imgs.append(render_two_up_thermal_image(sheet, indexed[i:i + 2], cfg))
    else:
        for idx, p in enumerate(ordered_parts, start=1):
            imgs.append(render_single_thermal_image(sheet, p, idx, cfg))

    if not imgs:
        return
    gap_px = 16
    total_w = max(im.width for im in imgs)
    total_h = sum(im.height for im in imgs) + gap_px * (len(imgs) - 1)
    canvas = Image.new("1", (total_w, total_h), 1)
    y = 0
    for im in imgs:
        canvas.paste(im.convert("1"), (0, y))
        y += im.height + gap_px
    canvas.save(str(out_path))


# ==============================================================================
# БЛОК 6. СЕРВЕРНЫЕ ДАННЫЕ И БАЗА (ОСТАТКИ, БРАК, ПРОФИЛИ СЛОЁВ, ФЛЕШКА)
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


def load_scrap_queue() -> List[dict]:
    if SCRAP_FILE.exists():
        try:
            data = json.loads(SCRAP_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def save_scrap_queue(items: List[dict]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    SCRAP_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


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
                "is_remnant": is_rem, "remnant_id": rem_id, "cut_done": False,
                "cutter_d": cutter_d, "part_gap": part_gap,
                "grain_lock_y": not allow_rotate,
                "parts": [
                    {
                        "uid": p.uid, "name": p.name, "label": p.label,
                        "x": p.x, "y": p.y, "w": p.w, "h": p.h,
                        "edge_sides": p.edge_sides, "back_source": p.back_source,
                        "contours": [{"layer": lay, "points": pts} for lay, pts in p.contours],
                        "open_paths": [{"layer": lay, "points": pts} for lay, pts in p.open_paths],
                        "holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.holes],
                        "back_holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.back_holes],
                        "back_contours": [{"layer": lay, "points": pts} for lay, pts in p.back_contours],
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
  button.warn { background: #b45309; border-color: #f59e0b; font-weight: bold; }
  button.warn.active { background: #dc2626; border-color: #fca5a5; }
  button.cutmode { background: #334155; border-color: #64748b; font-weight: bold; }
  button.cutmode.active { background: #0f766e; border-color: #2dd4bf; }
  canvas { background: #ffffff; border-radius: 6px; cursor: crosshair; max-width: 100%; max-height: 90vh; box-shadow: 0 8px 30px rgba(0,0,0,.5); }
  .layer-card { background: #242b37; border: 1px solid #343e50; border-radius: 6px; padding: 8px; margin: 6px 0; }
  .layer-card.new-layer { border-color: #f59e0b; background: #2b261c; }
  .layer-title { font-weight: bold; font-size: 12px; margin-bottom: 4px; color: #93c5fd; display: flex; justify-content: space-between; }
  .badge-new { background: #d97706; color: #fff; padding: 1px 6px; border-radius: 4px; font-size: 10px; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
  .order-item, .scrap-item { padding: 4px 6px; border-bottom: 1px solid #2d3544; display: flex; justify-content: space-between; align-items: center; font-size: 12px; gap: 6px; }
  .scrap-box { background: #26191b; border: 1px solid #991b1b; border-radius: 6px; padding: 8px; margin: 6px 0; }
  .printer-box { background: #1a2433; border: 1px solid #2e4361; border-radius: 6px; padding: 8px; margin-top: 10px; }
  .hint { font-size: 11px; color: #9fb0c7; line-height: 1.35; }
  .checkbox-row { display: flex; align-items: center; gap: 6px; font-size: 12px; margin: 4px 0; }
  .checkbox-row input { width: auto; margin: 0; }
  .toggle-saved { background: #2d3748; border-color: #4a5568; font-size: 12px; margin-top: 6px; }
  .hidden-box { display: none; }
  .file-list { width: 350px; background: #1d222b; border-right: 1px solid #303846; padding: 12px; overflow-y: auto; }
  .file-item { padding: 8px; margin: 4px 0; background: #242b37; border: 1px solid #343e50; border-radius: 5px; cursor: pointer; font-size: 12px; word-break: break-all; }
  .file-item.active { border-color: #3b82f6; background: #1e3a5f; }
  .label-preview { max-width: 100%; max-height: 76vh; background: #fff; border-radius: 6px; box-shadow: 0 8px 30px rgba(0,0,0,.5); transition: transform .15s; }
  .gcode-view { width: 100%; height: 78vh; background: #0d1015; color: #93f9b9; font-family: Consolas, monospace; font-size: 12px; border: 1px solid #303846; border-radius: 6px; padding: 10px; resize: none; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; width: 100%; margin-bottom: 8px; align-items: center; }
  .toolbar button, .toolbar select, .toolbar input { width: auto; padding: 6px 10px; margin: 0; }
  .part-pick-list { max-height: 220px; overflow-y: auto; border: 1px solid #343e50; border-radius: 5px; background: #141922; padding: 4px; margin-top: 4px; }
  .part-pick-item { display: flex; align-items: center; justify-content: space-between; gap: 4px; padding: 3px 4px; border-bottom: 1px solid #232b38; font-size: 11px; }
  .part-pick-item label { display: flex; align-items: center; gap: 5px; cursor: pointer; flex: 1; min-width: 0; }
  .part-pick-item input[type=checkbox] { width: auto; margin: 0; }
  .part-pick-item button { width: auto; padding: 2px 6px; margin: 0; font-size: 10px; }
  .scrap-cut-list { max-height: 260px; overflow-y: auto; border: 1px solid #5c2828; border-radius: 4px; background: #1a1112; padding: 4px; margin: 4px 0; }
  .acc-panel { display: none; border: 1px solid #3f4a5c; border-radius: 6px; padding: 8px; margin: 6px 0; background: #181c24; }
  .acc-panel.open { display: block; }
  .acc-btn { width: 100%; text-align: left; display: flex; justify-content: space-between; align-items: center; font-weight: bold; }
  .scrap-cut-item { display: flex; align-items: center; gap: 6px; font-size: 11px; padding: 2px 4px; }
  .scrap-cut-item input { width: auto; margin: 0; }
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
      <label class="checkbox-row"><input id="grainLockY" type="checkbox" onchange="scheduleAutoReload()"><span>Текстура по Y (запретить поворот на 90°)</span></label>
    </div>

    <div class="grid2">
      <button class="primary" onclick="reloadSheets(false, false)">Обновить DXF</button>
      <button class="success" onclick="reloadSheets(true, true)">Уплотнить (авто-пересчёт)</button>
    </div>

    <label class="hint">Текущий лист / остаток / дорезка</label>
    <select id="sheetSelect"></select>

    <button class="success" onclick="saveCurrentRemnant()">Сохранить свободный остаток листа</button>
    <div id="remnantsInfo" class="hint"></div>

    <div class="scrap-box">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
        <strong style="font-size:12px; color:#fca5a5;">Перераскрой</strong>
        <span id="scrapCount" class="hint">0 шт.</span>
      </div>

      <button type="button" id="scrapModeBtn" class="warn acc-btn" onclick="toggleScrapPanel()">
        <span id="scrapBtnText">Брак (0)</span>
        <span id="scrapArrow">▼</span>
      </button>
      <div id="scrapPanel" class="acc-panel">
        <div class="hint" style="margin-bottom:4px;">Кликайте по испорченным деталям на листе или добавляйте по номеру:</div>
        <label class="hint">Добавить брак по номеру:</label>
        <input id="scrapNumberInput" type="text" placeholder="напр. 79 или 79_3#1" oninput="updateScrapDropdown()" autocomplete="off">
        <div style="display:flex; gap:4px; align-items:center;">
          <select id="scrapDropdown" style="flex:1;"><option value="">— выберите деталь —</option></select>
          <button style="width:auto; padding:6px 10px;" class="warn" onclick="addScrapByNumber()">+</button>
        </div>
        <div style="margin-top:6px;" class="scrap-cut-list" id="scrapList"></div>
        <button onclick="clearScrapQueue()">Очистить список брака</button>
      </div>

      <button type="button" id="cutModeBtn" class="cutmode acc-btn" onclick="toggleCutPanel()" style="margin-top:6px;">
        <span id="cutBtnText">Порезано (0)</span>
        <span id="cutArrow">▼</span>
      </button>
      <div id="cutPanel" class="acc-panel">
        <div class="hint" style="margin-bottom:4px;">Кликайте по порезанным деталям на листе или добавляйте по номеру (исключаются из перераскладки):</div>
        <label class="hint">Добавить порезанную дет. по номеру:</label>
        <input id="cutNumberInput" type="text" placeholder="напр. 79 или 79_3#1" oninput="updateCutDropdown()" autocomplete="off">
        <div style="display:flex; gap:4px; align-items:center;">
          <select id="cutDropdown" style="flex:1;"><option value="">— выберите деталь —</option></select>
          <button style="width:auto; padding:6px 10px;" class="cutmode" onclick="addCutPartByNumber()">+</button>
        </div>
        <div class="hint" style="margin-top:6px;">Выбранные порезанные детали:</div>
        <div id="cutPartsList" class="scrap-cut-list"></div>
        <div class="hint" style="margin-top:6px;">Уже порезанные листы (исключены из перераскладки):</div>
        <div id="cutSheetsList" class="scrap-cut-list"></div>
      </div>

      <button class="success" style="margin-top:8px;" onclick="repackScrapIntoOtherSheets()">Перераскрой в остальные листы</button>
      <div id="scrapHint" class="hint" style="margin-top:4px;"></div>
    </div>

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
    <div class="printer-box">
      <strong style="font-size:12px; color:#93c5fd;">Xprinter 420B (прямая печать TSPL)</strong>
      <label class="hint">Принтер Windows</label>
      <select id="printerSelect"></select>
      <button onclick="loadPrinters()">Обновить принтеры</button>
      <label class="hint">Макет этикетки</label>
      <select id="tpLayout">
        <option value="portrait">Книжный (75×120 мм)</option>
        <option value="landscape">Альбомный (поворот на 90°)</option>
        <option value="two_up" selected>2 бирки на 1 этикетку</option>
      </select>
      <div class="grid2">
        <div><label class="hint">Ширина (мм)</label><input id="tpW" type="number" step="0.5" value="75"></div>
        <div><label class="hint">Высота (мм)</label><input id="tpH" type="number" step="0.5" value="120"></div>
        <div><label class="hint">Зазор GAP (мм)</label><input id="tpGap" type="number" step="0.5" value="2"></div>
        <div><label class="hint">DPI</label><select id="tpDpi"><option value="203" selected>203</option><option value="300">300</option></select></div>
        <div><label class="hint">Скорость (1-6)</label><input id="tpSpeed" type="number" min="1" max="6" value="4"></div>
        <div><label class="hint">Плотность (0-15)</label><input id="tpDensity" type="number" min="0" max="15" value="10"></div>
        <div><label class="hint">Сдвиг X (мм)</label><input id="tpOffsetX" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Сдвиг Y (мм)</label><input id="tpOffsetY" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Поворот</label><select id="tpRotate"><option value="0">0°</option><option value="90">90°</option><option value="180">180°</option><option value="270">270°</option></select></div>
        <div><label class="hint">Направление</label><select id="tpDirection"><option value="1" selected>1 (вверх)</option><option value="0">0 (вниз)</option></select></div>
        <div><label class="hint">Копий</label><input id="tpCopies" type="number" min="1" value="1"></div>
      </div>
      <button onclick="savePrinterSettings()">Сохранить настройки Xprinter</button>
      <button class="success" onclick="printThermalDirect(false)">Печать всех бирок листа</button>
      <button class="primary" onclick="printThermalDirect(true)">Печать только выбранных</button>
      <div id="printerStatus" class="hint" style="margin-top:4px;"></div>

      <div style="margin-top:8px; border-top:1px solid #2e4361; padding-top:6px;">
        <div style="display:flex; justify-content:space-between; align-items:center;">
          <strong style="font-size:11px; color:#cbd5e1;">Выбор бирок (печать по одной):</strong>
          <span style="display:flex; gap:4px;">
            <button style="width:auto; padding:2px 6px; font-size:10px;" onclick="toggleAllLabelParts(true)">Все</button>
            <button style="width:auto; padding:2px 6px; font-size:10px;" onclick="toggleAllLabelParts(false)">Снять</button>
          </span>
        </div>
        <div id="labelPartsList" class="part-pick-list"></div>
      </div>
    </div>

    <h4 style="margin-top:12px;">Файлы бирок (out_ui)</h4>
    <button onclick="loadLabelsList()">Обновить список</button>
    <div id="labelsList"></div>
  </div>
  <div class="main">
    <div class="toolbar">
      <label class="hint">Режим:</label>
      <select id="labelMode" onchange="toggleThermalControls()">
        <option value="sheet">Лист / сетка</option>
        <option value="thermal" selected>Термопринтер (этикетка)</option>
      </select>
      <span id="sheetLabelOpts" style="display:none">
        <label class="hint">Колонок:</label>
        <select id="labelCols"><option value="2">2</option><option value="3" selected>3</option><option value="4">4</option></select>
      </span>
      <span id="thermalLabelOpts" style="display:inline">
        <select id="thermalPreset" onchange="applyThermalPreset()">
          <option value="75x120" selected>75×120 мм</option>
          <option value="100x60">100×60 мм</option>
          <option value="58x40">58×40 мм</option>
          <option value="75x50">75×50 мм</option>
          <option value="100x150">100×150 мм</option>
        </select>
        <input id="thermalW" type="number" value="75" style="width:55px">
        <input id="thermalH" type="number" value="120" style="width:55px">
        <select id="thermalDpi"><option value="203" selected>203 DPI</option><option value="300">300 DPI</option></select>
      </span>
      <label class="hint">Масштаб %:</label>
      <input id="labelScale" type="number" min="40" max="150" step="5" value="100" style="width:60px" onchange="applyLabelPrintStyle()">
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
let orderMap = {}, entryMap = {}, scrapItems = [], scrapMode = false, cutMode = false;
let scrapPanelOpen = false, cutPanelOpen = false;
let cutSheetIds = new Set();
let cutPartKeys = new Set();
let currentLabelFile = '', currentGcodeFile = '', reloadTimer = null, compactVariant = 0;
const canvas = document.getElementById('c'), ctx = canvas.getContext('2d');

function escAttr(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;');
}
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
  if (name === 'labels') { loadLabelsList(); loadPrinters(); renderLabelPartsList(); }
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
  document.getElementById('tpW').value = w; document.getElementById('tpH').value = h;
}
function readPrinterSettingsFromUI() {
  return {
    printer_name: document.getElementById('printerSelect').value || '',
    layout_mode: document.getElementById('tpLayout').value || 'two_up',
    label_w_mm: parseFloat(document.getElementById('tpW').value) || 75,
    label_h_mm: parseFloat(document.getElementById('tpH').value) || 120,
    gap_mm: parseFloat(document.getElementById('tpGap').value) || 2,
    dpi: parseInt(document.getElementById('tpDpi').value || '203', 10),
    speed: parseInt(document.getElementById('tpSpeed').value || '4', 10),
    density: parseInt(document.getElementById('tpDensity').value || '10', 10),
    offset_x_mm: parseFloat(document.getElementById('tpOffsetX').value) || 0,
    offset_y_mm: parseFloat(document.getElementById('tpOffsetY').value) || 0,
    rotate: parseInt(document.getElementById('tpRotate').value || '0', 10),
    direction: parseInt(document.getElementById('tpDirection').value || '1', 10),
    copies: parseInt(document.getElementById('tpCopies').value || '1', 10),
    show_logo: document.getElementById('labelLogo').checked,
    show_edges: document.getElementById('labelEdges').checked,
  };
}
function renderLabelPartsList() {
  const box = document.getElementById('labelPartsList');
  if (!box) return;
  if (!currentSheet || !(currentSheet.parts || []).length) {
    box.innerHTML = '<div class="hint">Сначала выберите лист во вкладке «Раскрой и слои» или файл бирок.</div>';
    return;
  }
  const ord = orderMap[currentSheet.id] || [];
  const byUid = Object.fromEntries(currentSheet.parts.map(p => [p.uid, p]));
  const ordered = [
    ...ord.filter(u => byUid[u]).map(u => byUid[u]),
    ...currentSheet.parts.filter(p => !ord.includes(p.uid))
  ];
  box.innerHTML = ordered.map((p, i) => `
    <div class="part-pick-item">
      <label><input type="checkbox" class="label-part-cb" value="${escAttr(p.uid)}"> <span>#${i + 1} ${escAttr(p.label)} (${Math.round(p.w)}×${Math.round(p.h)})</span></label>
      <button class="success" data-uid="${escAttr(p.uid)}" onclick="printSingleLabel(this.dataset.uid)">Печать</button>
    </div>
  `).join('');
}
function toggleAllLabelParts(checked) {
  document.querySelectorAll('.label-part-cb').forEach(cb => { cb.checked = checked; });
}
async function printSingleLabel(uid) {
  if (!currentSheet) return;
  document.getElementById('printerStatus').textContent = 'Отправка 1 бирки...';
  const res = await fetch('/api/labels/print_thermal', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ sheet_id: currentSheet.id, part_uids: [uid], settings: readPrinterSettingsFromUI() })
  });
  const data = await res.json();
  document.getElementById('printerStatus').textContent = data.message || 'Готово';
}
async function loadPrinters() {
  const res = await fetch('/api/printers');
  const data = await res.json();
  const sel = document.getElementById('printerSelect');
  const list = data.printers || [];
  const cfg = data.settings || {};
  sel.innerHTML = '';
  if (!list.length) {
    const o = document.createElement('option');
    o.value = ''; o.textContent = 'Принтеры не найдены (нужен pywin32)';
    sel.appendChild(o);
  } else {
    list.forEach(name => {
      const o = document.createElement('option');
      o.value = name; o.textContent = name;
      if (name === cfg.printer_name) o.selected = true;
      sel.appendChild(o);
    });
  }
  if (cfg.layout_mode) document.getElementById('tpLayout').value = cfg.layout_mode;
  if (cfg.label_w_mm !== undefined) { document.getElementById('tpW').value = cfg.label_w_mm; document.getElementById('thermalW').value = cfg.label_w_mm; }
  if (cfg.label_h_mm !== undefined) { document.getElementById('tpH').value = cfg.label_h_mm; document.getElementById('thermalH').value = cfg.label_h_mm; }
  if (cfg.gap_mm !== undefined) document.getElementById('tpGap').value = cfg.gap_mm;
  if (cfg.dpi !== undefined) document.getElementById('tpDpi').value = String(cfg.dpi);
  if (cfg.speed !== undefined) document.getElementById('tpSpeed').value = cfg.speed;
  if (cfg.density !== undefined) document.getElementById('tpDensity').value = cfg.density;
  if (cfg.offset_x_mm !== undefined) document.getElementById('tpOffsetX').value = cfg.offset_x_mm;
  if (cfg.offset_y_mm !== undefined) document.getElementById('tpOffsetY').value = cfg.offset_y_mm;
  if (cfg.rotate !== undefined) document.getElementById('tpRotate').value = String(cfg.rotate);
  if (cfg.direction !== undefined) document.getElementById('tpDirection').value = String(cfg.direction);
  if (cfg.copies !== undefined) document.getElementById('tpCopies').value = cfg.copies;
}
async function savePrinterSettings() {
  const res = await fetch('/api/printers/settings', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(readPrinterSettingsFromUI())
  });
  const data = await res.json();
  document.getElementById('printerStatus').textContent = data.message || 'Сохранено';
}
async function printThermalDirect(selectedOnly = false) {
  if (!currentSheet) {
    document.getElementById('printerStatus').textContent = 'Сначала выберите лист во вкладке «Раскрой и слои».';
    return;
  }
  let part_uids = null;
  if (selectedOnly) {
    part_uids = Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb => cb.value);
    if (!part_uids.length) {
      document.getElementById('printerStatus').textContent = 'Отметьте галочкой хотя бы одну бирку.';
      return;
    }
  }
  document.getElementById('printerStatus').textContent = 'Отправка в Xprinter...';
  const res = await fetch('/api/labels/print_thermal', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ sheet_id: currentSheet.id, part_uids, settings: readPrinterSettingsFromUI() })
  });
  const data = await res.json();
  document.getElementById('printerStatus').textContent = data.message || 'Готово';
}
function syncModeButtons() {
  const bBtn = document.getElementById('scrapModeBtn');
  const cBtn = document.getElementById('cutModeBtn');
  const sPanel = document.getElementById('scrapPanel');
  const cPanel = document.getElementById('cutPanel');

  if (sPanel) sPanel.classList.toggle('open', scrapPanelOpen);
  if (cPanel) cPanel.classList.toggle('open', cutPanelOpen);

  if (bBtn) {
    bBtn.classList.toggle('active', scrapMode);
    document.getElementById('scrapBtnText').textContent = `Брак (${scrapItems.length}) ${scrapMode ? '— режим ВКЛ' : ''}`;
    document.getElementById('scrapArrow').textContent = scrapPanelOpen ? '▲' : '▼';
  }
  if (cBtn) {
    cBtn.classList.toggle('active', cutMode);
    const totalCut = cutPartKeys.size + cutSheetIds.size;
    document.getElementById('cutBtnText').textContent = `Порезано (${totalCut}) ${cutMode ? '— режим ВКЛ' : ''}`;
    document.getElementById('cutArrow').textContent = cutPanelOpen ? '▲' : '▼';
  }
  if (scrapMode) {
    document.getElementById('scrapHint').textContent = 'Режим «Брак»: кликайте по испорченным деталям на листе.';
  } else if (cutMode) {
    document.getElementById('scrapHint').textContent = 'Режим «Порезано»: кликайте по порезанным деталям на холсте (или по пустому месту листа).';
  } else {
    document.getElementById('scrapHint').textContent = '';
  }
}
function toggleScrapPanel() {
  scrapPanelOpen = !scrapPanelOpen;
  scrapMode = scrapPanelOpen;
  if (scrapPanelOpen) { cutPanelOpen = false; cutMode = false; }
  syncModeButtons();
}
function toggleCutPanel() {
  cutPanelOpen = !cutPanelOpen;
  cutMode = cutPanelOpen;
  if (cutPanelOpen) { scrapPanelOpen = false; scrapMode = false; }
  syncModeButtons();
}
function renderCutPartsList() {
  const box = document.getElementById('cutPartsList');
  if (!box) return;
  if (!cutPartKeys.size) {
    box.innerHTML = '<div class="hint">Порезанные детали не добавлены.</div>';
    syncModeButtons();
    return;
  }
  const labelsByKey = new Map();
  sheets.forEach(s => (s.parts || []).forEach(p => {
    labelsByKey.set(`${s.id}::${p.uid}`, `${s.thickness}мм ${p.label} (${Math.round(p.w)}×${Math.round(p.h)})`);
  }));
  box.innerHTML = Array.from(cutPartKeys).map(key => {
    const title = labelsByKey.get(key) || key;
    return `<div class="scrap-item"><span>${escAttr(title)}</span><button style="width:auto; padding:2px 7px;" class="danger" data-key="${escAttr(key)}" onclick="removeCutPart(this.dataset.key)">×</button></div>`;
  }).join('');
  syncModeButtons();
}
function toggleCutPart(part, sheet) {
  const key = `${sheet.id}::${part.uid}`;
  if (cutPartKeys.has(key)) {
    cutPartKeys.delete(key);
  } else {
    if (scrapItems.some(x => x.key === key)) {
      document.getElementById('status').textContent = `Деталь ${part.label} уже в списке «Брак» — нельзя отметить как «Порезано».`;
      return;
    }
    cutPartKeys.add(key);
  }
  renderCutPartsList();
  updateScrapDropdown();
  updateCutDropdown();
  draw();
}
function removeCutPart(key) {
  cutPartKeys.delete(key);
  renderCutPartsList();
  updateScrapDropdown();
  updateCutDropdown();
  draw();
}
function getFilteredPartCandidates(queryStr, mode) {
  const q = (queryStr || '').trim().toUpperCase();
  const scrapSet = new Set(scrapItems.map(x => x.key));
  const searchOrder = currentSheet ? [currentSheet, ...sheets.filter(s => s.id !== currentSheet.id)] : sheets;
  const out = [];
  for (const s of searchOrder) {
    const isSheetCut = Boolean(s.cut_done || cutSheetIds.has(s.id));
    for (const p of (s.parts || [])) {
      const key = `${s.id}::${p.uid}`;
      if (mode === 'scrap' && (scrapSet.has(key) || cutPartKeys.has(key) || isSheetCut)) continue;
      if (mode === 'cut' && (cutPartKeys.has(key) || scrapSet.has(key))) continue;
      const lbl = (p.label || '').toUpperCase();
      const nm = (p.name || '').toUpperCase();
      if (!q || lbl === q || nm === q || lbl.startsWith(q + '_') || lbl.startsWith(q + '#') || lbl.includes(q)) {
        out.push({ key, sheet: s, part: p });
      }
    }
  }
  return out;
}
function findPartByKey(key) {
  for (const s of sheets) {
    for (const p of (s.parts || [])) {
      if (`${s.id}::${p.uid}` === key) return { sheet: s, part: p };
    }
  }
  return null;
}
function updateScrapDropdown() {
  const inp = document.getElementById('scrapNumberInput');
  const sel = document.getElementById('scrapDropdown');
  if (!inp || !sel) return;
  const matches = getFilteredPartCandidates(inp.value, 'scrap');
  if (!matches.length) {
    sel.innerHTML = '<option value="">— нет доступных деталей —</option>';
    return;
  }
  sel.innerHTML = matches.map(m =>
    `<option value="${escAttr(m.key)}">${escAttr(m.part.label)} (${Math.round(m.part.w)}×${Math.round(m.part.h)}, ${escAttr(m.sheet.thickness)}мм Лист ${m.sheet.sheet_idx})</option>`
  ).join('');
}
function updateCutDropdown() {
  const inp = document.getElementById('cutNumberInput');
  const sel = document.getElementById('cutDropdown');
  if (!inp || !sel) return;
  const matches = getFilteredPartCandidates(inp.value, 'cut');
  if (!matches.length) {
    sel.innerHTML = '<option value="">— нет доступных деталей —</option>';
    return;
  }
  sel.innerHTML = matches.map(m =>
    `<option value="${escAttr(m.key)}">${escAttr(m.part.label)} (${Math.round(m.part.w)}×${Math.round(m.part.h)}, ${escAttr(m.sheet.thickness)}мм Лист ${m.sheet.sheet_idx})</option>`
  ).join('');
}
function addCutPartByNumber() {
  const inp = document.getElementById('cutNumberInput');
  const sel = document.getElementById('cutDropdown');
  let key = sel ? sel.value : '';
  if (!key) {
    const matches = getFilteredPartCandidates(inp.value, 'cut');
    if (matches.length) key = matches[0].key;
  }
  const found = key ? findPartByKey(key) : null;
  if (!found) {
    document.getElementById('status').textContent = `Деталь с номером «${(inp.value || '').trim()}» не найдена (или уже в «Порезано»/«Брак»).`;
    return;
  }
  inp.value = '';
  toggleCutPart(found.part, found.sheet);
  document.getElementById('status').textContent = `Порезано (исключено из перераскладки и брака): ${found.part.label}`;
}
function renderCutSheetsList() {
  const box = document.getElementById('cutSheetsList');
  if (!box) return;
  if (!sheets.length) { box.innerHTML = '<div class="hint">Листов нет.</div>'; syncModeButtons(); return; }
  box.innerHTML = sheets.map(s => {
    const isCut = Boolean(s.cut_done || cutSheetIds.has(s.id));
    if (s.cut_done) cutSheetIds.add(s.id);
    const labelTxt = `${s.thickness}мм Лист ${s.sheet_idx} (${s.parts.length} дет.)`;
    return `<label class="scrap-cut-item"><input type="checkbox" ${isCut ? 'checked' : ''} data-sid="${escAttr(s.id)}" onchange="toggleCutSheet(this.dataset.sid, this.checked)"><span>${escAttr(labelTxt)}${s.is_scrap ? ' [ПЕРЕРАСКРОЙ]' : ''}</span></label>`;
  }).join('');
  syncModeButtons();
}
function toggleCutSheet(sheetId, checked) {
  if (checked) cutSheetIds.add(sheetId);
  else cutSheetIds.delete(sheetId);
  const sh = sheets.find(x => x.id === sheetId);
  if (sh) sh.cut_done = checked;
  rebuildSheetSelect(currentSheet ? currentSheet.id : null);
  updateScrapDropdown();
  updateCutDropdown();
  syncModeButtons();
  draw();
}
function renderScrapList() {
  const box = document.getElementById('scrapList');
  document.getElementById('scrapCount').textContent = `${scrapItems.length} шт.`;
  if (!scrapItems.length) {
    box.innerHTML = '<div class="hint">Список брака пуст.</div>';
    syncModeButtons();
    return;
  }
  box.innerHTML = scrapItems.map((it, i) => `
    <div class="scrap-item">
      <span>${escAttr(it.label)} (${Math.round(it.w)}×${Math.round(it.h)}, ${escAttr(it.thickness)}мм)</span>
      <button style="width:auto; padding:2px 7px;" class="danger" onclick="removeScrapItem(${i})">×</button>
    </div>
  `).join('');
  syncModeButtons();
}
async function addScrapByNumber() {
  const inp = document.getElementById('scrapNumberInput');
  const sel = document.getElementById('scrapDropdown');
  let key = sel ? sel.value : '';
  if (!key) {
    const matches = getFilteredPartCandidates(inp.value, 'scrap');
    if (matches.length) key = matches[0].key;
  }
  const found = key ? findPartByKey(key) : null;
  if (!found) {
    document.getElementById('status').textContent = `Деталь с номером «${(inp.value || '').trim()}» не найдена (или уже в «Брак»/«Порезано»).`;
    return;
  }
  inp.value = '';
  await toggleScrapPart(found.part, found.sheet);
  document.getElementById('status').textContent = `Добавлено в брак: ${found.part.label}`;
}
async function syncScrapToServer() {
  await fetch('/api/scrap', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ items: scrapItems }) });
}
async function toggleScrapPart(part, sheet) {
  const key = `${sheet.id}::${part.uid}`;
  const idx = scrapItems.findIndex(x => x.key === key);
  if (idx >= 0) {
    scrapItems.splice(idx, 1);
  } else {
    if (cutPartKeys.has(key) || sheet.cut_done || cutSheetIds.has(sheet.id)) {
      document.getElementById('status').textContent = `Деталь ${part.label} уже в «Порезано» — нельзя добавить в «Брак».`;
      return;
    }
    scrapItems.push({
      key, source_sheet_id: sheet.id, thickness: sheet.thickness,
      name: part.name, label: part.label, w: part.w, h: part.h, x: part.x, y: part.y,
      edge_sides: part.edge_sides || [], back_source: part.back_source || null,
      contours: part.contours || [], holes: part.holes || [], back_holes: part.back_holes || [],
      back_contours: part.back_contours || [],
    });
  }
  renderScrapList();
  updateScrapDropdown();
  updateCutDropdown();
  await syncScrapToServer();
  draw();
}
async function removeScrapItem(i) {
  scrapItems.splice(i, 1);
  renderScrapList();
  updateScrapDropdown();
  updateCutDropdown();
  await syncScrapToServer();
  draw();
}
async function clearScrapQueue() {
  scrapItems = [];
  renderScrapList();
  updateScrapDropdown();
  updateCutDropdown();
  await syncScrapToServer();
  draw();
}
function rebuildSheetSelect(focusId = null) {
  const sel = document.getElementById('sheetSelect');
  sel.innerHTML = '';
  sheets.forEach((s, i) => {
    const opt = document.createElement('option'); opt.value = i;
    const isCut = Boolean(s.cut_done || cutSheetIds.has(s.id));
    const tag = isCut ? '[ПОРЕЗАНО]' : (s.is_scrap ? '[ПЕРЕРАСКРОЙ]' : (s.is_remnant ? '[ОСТАТОК]' : '[ЛИСТ]'));
    opt.textContent = `${tag}${s.grain_lock_y ? '[Т-Y]' : ''} ${s.id} (${Math.round(s.sheet_w)}×${Math.round(s.sheet_h)}, ${s.parts.length} дет., ${s.fill_pct}%, ост. ${Math.round(s.remnant_h)}мм)`;
    sel.appendChild(opt);
  });
  let targetIdx = 0;
  if (focusId) {
    const idx = sheets.findIndex(s => s.id === focusId);
    if (idx >= 0) targetIdx = idx;
  } else if (currentSheet) {
    const idx = sheets.findIndex(s => s.id === currentSheet.id);
    if (idx >= 0) targetIdx = idx;
  }
  sel.value = String(targetIdx);
  sel.onchange = () => { currentSheet = sheets[sel.value] || null; draw(); renderOrder(); renderLabelPartsList(); updateScrapDropdown(); updateCutDropdown(); };
  currentSheet = sheets[targetIdx] || null;
  renderLabelPartsList();
  renderCutSheetsList();
  renderCutPartsList();
  updateScrapDropdown();
  updateCutDropdown();
}
async function repackScrapIntoOtherSheets() {
  if (!scrapItems.length && !cutPartKeys.size && !cutSheetIds.size) {
    document.getElementById('status').textContent = 'Отметьте детали в «Брак» или «Порезано».';
    return;
  }
  const payload = {
    items: scrapItems,
    cut_sheet_ids: Array.from(cutSheetIds),
    cut_part_keys: Array.from(cutPartKeys),
    sheet_w: parseFloat(document.getElementById('sheetW').value) || 1830,
    sheet_h: parseFloat(document.getElementById('sheetH').value) || 2750,
    cutter_d: parseFloat(document.getElementById('cutterD').value) || 4,
    part_gap: parseFloat(document.getElementById('partGap').value) || 4,
    margin: parseFloat(document.getElementById('margin').value) || 10,
    allow_rotate: document.getElementById('grainLockY').checked ? 0 : 1,
    use_remnants: document.getElementById('useRemnants').checked ? 1 : 0,
  };
  const res = await fetch('/api/scrap/repack', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
  const data = await res.json();
  if (!res.ok) { document.getElementById('status').textContent = data.message || 'Ошибка перераскроя'; return; }
  sheets = data.sheets || [];
  scrapItems = [];
  scrapPanelOpen = false;
  cutPanelOpen = false;
  scrapMode = false;
  cutMode = false;
  renderScrapList();
  rebuildSheetSelect(data.focus_sheet_id || (sheets[0] && sheets[0].id));
  syncModeButtons();
  draw(); renderOrder();
  document.getElementById('status').textContent = data.message || 'Готово';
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
  const allow_rotate = document.getElementById('grainLockY').checked ? 0 : 1;
  const res = await fetch(`/api/sheets?sheet_w=${sheet_w}&sheet_h=${sheet_h}&cutter_d=${cutter_d}&part_gap=${gap_val}&margin=${margin}&use_remnants=${use_remnants}&allow_rotate=${allow_rotate}&compact=${compact?1:0}&variant=${compactVariant}`);
  const data = await res.json();
  sheets = data.sheets || []; allLayers = data.layers || [];
  savedLayersSet = new Set(data.saved_layers || []); newLayersSet = new Set(data.new_layers || []);
  profiles = data.profiles || {}; scrapItems = data.scrap || []; savedExpanded = false;
  cutSheetIds.clear();
  cutPartKeys.clear();
  renderScrapList();
  document.getElementById('remnantsInfo').textContent = `В базе остатков: ${(data.remnants || []).length} шт.`;
  rebuildSheetSelect(prevId);
  if (compact) {
    const avgFill = sheets.length ? (sheets.reduce((a, b) => a + (b.fill_pct || 0), 0) / sheets.length).toFixed(1) : '0.0';
    const modeTxt = allow_rotate ? 'свободно' : 'текстура по Y';
    document.getElementById('status').textContent = `Пересчитано (${modeTxt}, вар. ${compactVariant}): листов ${prevCount || sheets.length} → ${sheets.length}, ср. заполнение ${avgFill}%`;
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
  const r = profiles[lay] || { strategy: 'pocket_offset', direction: 'CCW', depth: 12.5, pass_depth: 6, feed_z: 4500, feed_xy: 4300, rpm: 18000, stepover_pct: 50, allowance: 0.0, pocket_start: 'inside', spiral_entry: false };
  const allowanceVal = (r.allowance !== undefined && r.allowance !== null) ? r.allowance : 0.0;
  const pocketStart = r.pocket_start || 'inside';
  const allowed = ['contour_out', 'contour_in', 'pocket_offset', 'drill'];
  const curStrat = allowed.includes(r.strategy) ? r.strategy : 'pocket_offset';
  return `<div class="layer-card ${isNew ? 'new-layer' : ''}"><div class="layer-title"><span>${escAttr(lay)}</span>${isNew ? '<span class="badge-new">НОВЫЙ</span>' : ''}</div>
    <select data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'strategy',this.value)">
      <option value="contour_out" ${curStrat==='contour_out'?'selected':''}>Контур снаружи</option>
      <option value="contour_in" ${curStrat==='contour_in'?'selected':''}>Контур внутри</option>
      <option value="pocket_offset" ${curStrat==='pocket_offset'?'selected':''}>Выборка</option>
      <option value="drill" ${curStrat==='drill'?'selected':''}>Сверление</option>
    </select>
    <label class="checkbox-row"><input type="checkbox" ${r.spiral_entry?'checked':''} data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'spiral_entry',this.checked)"><span>Врезка по спирали</span></label>
    <div class="grid2">
      <div><span class="hint">Направление</span><select data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'direction',this.value); draw();"><option value="CCW" ${r.direction==='CCW'?'selected':''}>CCW</option><option value="CW" ${r.direction==='CW'?'selected':''}>CW</option><option value="AUTO" ${r.direction==='AUTO'?'selected':''}>AUTO</option></select></div>
      <div><span class="hint">Старт выборки</span><select data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'pocket_start',this.value)"><option value="inside" ${pocketStart==='inside'?'selected':''}>Внутри</option><option value="outside" ${pocketStart==='outside'?'selected':''}>Снаружи</option></select></div>
      <div><span class="hint">Глубина Z</span><input type="number" step="0.1" value="${r.depth}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'depth',parseFloat(this.value)||0)"></div>
      <div><span class="hint">Шаг Z</span><input type="number" step="0.5" value="${r.pass_depth}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'pass_depth',parseFloat(this.value)||1)"></div>
      <div><span class="hint">Припуск (мм)</span><input type="number" step="0.05" value="${allowanceVal}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'allowance',parseFloat(this.value) || 0)"></div>
      <div><span class="hint">Перекрытие % (от Ø фрезы)</span><input type="number" step="5" min="5" max="99" value="${r.stepover_pct || 50}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'stepover_pct',parseFloat(this.value)||50)"></div>
      <div><span class="hint">Подача Z</span><input type="number" step="100" value="${r.feed_z}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'feed_z',parseFloat(this.value)||1000)"></div>
      <div><span class="hint">Подача XY</span><input type="number" step="100" value="${r.feed_xy}" data-lay="${escAttr(lay)}" onchange="setRule(this.dataset.lay,'feed_xy',parseFloat(this.value)||1000)"></div>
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
function setRule(lay, key, val) { if (!profiles[lay]) profiles[lay] = { strategy: 'pocket_offset', direction: 'CCW', depth: 12.5, pass_depth: 6, feed_z: 4500, feed_xy: 4300, rpm: 18000, stepover_pct: 50, allowance: 0.0, pocket_start: 'inside', spiral_entry: false }; profiles[lay][key] = val; }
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
  const isCut = Boolean(currentSheet.cut_done || cutSheetIds.has(currentSheet.id));
  ctx.strokeStyle = isCut ? '#0f766e' : (currentSheet.is_scrap ? '#dc2626' : (currentSheet.is_remnant ? '#b45309' : '#111'));
  ctx.lineWidth = isCut ? 4.0 : 2.2;
  ctx.strokeRect(toX(0), toY(currentSheet.sheet_h), currentSheet.sheet_w * scale, currentSheet.sheet_h * scale);

  if (document.getElementById('grainLockY')?.checked) {
    ctx.save();
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.25)';
    ctx.lineWidth = 1;
    for (let gx = 100; gx < currentSheet.sheet_w; gx += 100) {
      ctx.beginPath();
      ctx.moveTo(toX(gx), toY(0));
      ctx.lineTo(toX(gx), toY(currentSheet.sheet_h));
      ctx.stroke();
    }
    ctx.restore();
  }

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
  const scrapSet = new Set(scrapItems.map(x => x.key));
  currentSheet.parts.forEach(p => {
    const idx = ord.indexOf(p.uid);
    const pKey = `${currentSheet.id}::${p.uid}`;
    const isScrap = scrapSet.has(pKey);
    const isPartCut = cutPartKeys.has(pKey);
    const isBad = badSet.has(p.uid) || isScrap;
    (p.contours || []).forEach(c => {
      const rule = profiles[c.layer] || { direction: 'CCW' }, pts = orientPoints(c.points, rule.direction || 'CCW');
      ctx.beginPath(); pts.forEach(([x, y], i) => i === 0 ? ctx.moveTo(toX(x), toY(y)) : ctx.lineTo(toX(x), toY(y))); ctx.closePath();
      ctx.fillStyle = isScrap ? 'rgba(220, 38, 38, 0.35)' : (isPartCut ? 'rgba(15, 118, 110, 0.28)' : (isBad ? 'rgba(220, 38, 38, 0.25)' : (isCut ? 'rgba(15, 118, 110, 0.14)' : (idx >= 0 ? 'rgba(37, 99, 235, 0.20)' : 'rgba(203, 213, 225, 0.35)')))); ctx.fill();
      ctx.strokeStyle = isBad ? '#dc2626' : ((isPartCut || isCut) ? '#0f766e' : (idx >= 0 ? '#1d4ed8' : '#334155')); ctx.lineWidth = isScrap ? 3.4 : (isBad ? 3.0 : (idx >= 0 ? 2.4 : 1.2)); ctx.stroke();
      if (idx >= 0) {
        const ep = entryMap[p.uid]; let startIdx = 0;
        if (ep) { let bestD = Infinity; pts.forEach(([x, y], vi) => { const d = Math.hypot(x - ep.x, y - ep.y); if (d < bestD) { bestD = d; startIdx = vi; } }); }
        pts.forEach(([x, y], vi) => { ctx.beginPath(); ctx.arc(toX(x), toY(y), vi === startIdx ? 6.5 : 4.5, 0, Math.PI * 2); ctx.fillStyle = vi === startIdx ? '#16a34a' : '#f59e0b'; ctx.fill(); ctx.lineWidth = 1.5; ctx.strokeStyle = '#0f172a'; ctx.stroke(); });
        const a = pts[startIdx], b = pts[(startIdx + 1) % pts.length]; drawArrow(toX(a[0]), toY(a[1]), toX(b[0]), toY(b[1]));
      }
    });
    (p.holes || []).forEach(h => { ctx.beginPath(); ctx.arc(toX(h.x), toY(h.y), Math.max(1.5, h.r * scale), 0, Math.PI * 2); ctx.strokeStyle = '#dc2626'; ctx.lineWidth = 1.2; ctx.stroke(); });
    ctx.fillStyle = isBad ? '#991b1b' : (isPartCut ? '#0f766e' : '#0f172a'); ctx.font = 'bold 12px Arial'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText((isScrap ? 'БРАК ' : (isPartCut ? 'ПОРЕЗАНО ' : '')) + (idx >= 0 ? `#${idx + 1} ${p.label}` : p.label) + (p.back_source ? ' [О]' : ''), toX(p.x + p.w / 2), toY(p.y + p.h / 2));
  });
  if (isCut) {
    ctx.fillStyle = 'rgba(15, 118, 110, 0.9)';
    ctx.font = 'bold 14px Arial';
    ctx.textAlign = 'left';
    ctx.fillText('ПОРЕЗАНО (исключено из перераскладки)', toX(15), toY(currentSheet.sheet_h - 25));
  }
}
canvas.addEventListener('click', (e) => {
  if (!currentSheet) return;
  const rect = canvas.getBoundingClientRect(), mx = (e.clientX - rect.left) * (canvas.width / rect.width), my = (e.clientY - rect.top) * (canvas.height / rect.height);
  const { pad, scale } = getTransform(), wx = (mx - pad) / scale, wy = (canvas.height - my - pad) / scale, ord = orderMap[currentSheet.id] || [];
  if (cutMode) {
    const hit = currentSheet.parts.find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
    if (hit) {
      toggleCutPart(hit, currentSheet);
      document.getElementById('status').textContent = `Обновлена отметка «Порезано» для детали ${hit.label}.`;
    } else {
      const nextState = !(currentSheet.cut_done || cutSheetIds.has(currentSheet.id));
      toggleCutSheet(currentSheet.id, nextState);
      document.getElementById('status').textContent = nextState
        ? `Лист ${currentSheet.id} отмечен как «Порезано».`
        : `С листа ${currentSheet.id} снята отметка «Порезано».`;
    }
    return;
  }
  if (scrapMode) {
    const hit = currentSheet.parts.find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
    if (hit) toggleScrapPart(hit, currentSheet);
    return;
  }
  for (const p of currentSheet.parts) {
    if (!ord.includes(p.uid)) continue;
    for (const c of (p.contours || [])) for (const [vx, vy] of c.points) if (Math.hypot(toScreenX(vx, pad, scale) - mx, toScreenY(vy, pad, scale) - my) <= 10) { entryMap[p.uid] = { x: vx, y: vy }; draw(); return; }
  }
  const hit = currentSheet.parts.find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h); if (!hit) return;
  const i = ord.indexOf(hit.uid); if (i >= 0) { ord.splice(i, 1); delete entryMap[hit.uid]; } else ord.push(hit.uid);
  orderMap[currentSheet.id] = ord; draw(); renderOrder(); renderLabelPartsList();
});
function autoFillRemaining() { if (!currentSheet) return; const ord = orderMap[currentSheet.id] || []; currentSheet.parts.forEach(p => { if (!ord.includes(p.uid)) ord.push(p.uid); }); orderMap[currentSheet.id] = ord; draw(); renderOrder(); renderLabelPartsList(); }
function clearOrder() { if (!currentSheet) return; orderMap[currentSheet.id] = []; currentSheet.parts.forEach(p => delete entryMap[p.uid]); draw(); renderOrder(); renderLabelPartsList(); }
function renderOrder() {
  const box = document.getElementById('orderList'); if (!currentSheet) { box.innerHTML = ''; return; }
  const ord = orderMap[currentSheet.id] || [], byUid = Object.fromEntries(currentSheet.parts.map(p => [p.uid, p]));
  box.innerHTML = ord.map((uid, i) => `<div class="order-item"><span>#${i + 1}</span><span>${escAttr(byUid[uid]?.label || uid)}${byUid[uid]?.back_source ? ' • оборот' : ''}${entryMap[uid] ? ' • врезка' : ''}</span></div>`).join('');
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
  box.innerHTML = files.map((f, i) => `<div class="file-item ${i===0?'active':''}" data-fname="${escAttr(f)}" onclick="selectLabel(this.dataset.fname, this)">${escAttr(f)}</div>`).join('');
  selectLabel(files[0], box.firstChild);
}
function selectLabel(name, el) {
  currentLabelFile = name;
  document.querySelectorAll('#labelsList .file-item').forEach(x => x.classList.remove('active'));
  if (el) el.classList.add('active');
  const m = name.match(/^labels_(?:bw|thermal)_(.+)\.png$/);
  if (m) {
    const sheetId = m[1];
    const matchedSheet = sheets.find(s => s.id === sheetId);
    if (matchedSheet) {
      currentSheet = matchedSheet;
      const sel = document.getElementById('sheetSelect');
      if (sel) sel.value = String(sheets.indexOf(matchedSheet));
      renderLabelPartsList();
      draw();
      renderOrder();
    } else {
      const box = document.getElementById('labelPartsList');
      if (box) box.innerHTML = `<div class="hint">Выбран архивный файл «${escAttr(sheetId)}» — кнопка «Сформировать бирки» возьмёт детали из его сохранённого файла.</div>`;
    }
  } else {
    renderLabelPartsList();
  }
  const img = document.getElementById('labelPreview'); img.src = `/api/label/${encodeURIComponent(name)}?t=${Date.now()}`; img.style.display = 'block'; applyLabelPrintStyle();
  document.getElementById('labelEmpty').style.display = 'none'; const dl = document.getElementById('downloadLabelLink'); dl.href = `/api/label/${encodeURIComponent(name)}`; dl.style.display = 'inline-block';
}
async function rebuildCurrentLabel() {
  if (!currentLabelFile) {
    alert('Сначала выберите файл бирок (labels_bw_...) в списке слева.');
    return;
  }
  const part_uids = Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb => cb.value);

  let mode = document.getElementById('labelMode').value;
  let layout_mode = document.getElementById('tpLayout').value || 'two_up';
  if (currentLabelFile.startsWith('labels_bw_')) {
    mode = 'thermal';
    layout_mode = 'two_up';
    document.getElementById('labelMode').value = 'thermal';
    document.getElementById('tpLayout').value = 'two_up';
    toggleThermalControls();
  }

  const res = await fetch('/api/labels/rebuild', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      filename: currentLabelFile,
      mode: mode,
      cols: parseInt(document.getElementById('labelCols').value || '3', 10),
      layout_mode: layout_mode,
      thermal_w: parseFloat(document.getElementById('thermalW').value) || 75,
      thermal_h: parseFloat(document.getElementById('thermalH').value) || 120,
      thermal_dpi: parseInt(document.getElementById('thermalDpi').value || '203', 10),
      show_logo: document.getElementById('labelLogo').checked,
      show_edges: document.getElementById('labelEdges').checked,
      part_uids: part_uids.length ? part_uids : null
    })
  });
  const data = await res.json();
  if (res.ok) {
    const outName = data.filename || currentLabelFile;
    await loadLabelsList();
    const el = Array.from(document.querySelectorAll('#labelsList .file-item')).find(x => x.textContent === outName);
    selectLabel(outName, el || null);
  } else {
    alert(data.message || 'Ошибка');
  }
}
async function loadGcodeList() {
  const res = await fetch('/api/files'), data = await res.json(), files = data.gcode || [], box = document.getElementById('gcodeList');
  if (!files.length) { box.innerHTML = '<div class="hint">Файлов .nc пока нет.</div>'; return; }
  box.innerHTML = files.map((f, i) => `<div class="file-item ${i===0?'active':''}" data-fname="${escAttr(f)}" onclick="selectGcode(this.dataset.fname, this)">${escAttr(f)}</div>`).join('');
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
syncModeButtons();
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
    allow_rotate = request.args.get("allow_rotate", "1") == "1"
    compact = request.args.get("compact", "1") == "1"
    variant = int(request.args.get("variant", "0"))
    sheets, all_layers, new_layers, saved_layers, profiles = build_sheets_cache(
        sheet_w=sheet_w, sheet_h=sheet_h, cutter_d=cutter_d, part_gap=part_gap, margin=margin,
        allow_rotate=allow_rotate, use_remnants=use_remnants, compact=compact, variant=variant,
    )
    CACHE.update({"sheets": sheets, "layers": all_layers, "new_layers": new_layers, "saved_layers": saved_layers, "profiles": profiles, "cutter_d": cutter_d, "part_gap": part_gap, "variant": variant})
    return jsonify({"sheets": sheets, "layers": all_layers, "new_layers": new_layers, "saved_layers": saved_layers, "profiles": profiles, "remnants": load_remnants(), "scrap": load_scrap_queue()})


@app.post("/api/scrap")
def api_scrap_save():
    payload = request.get_json(force=True) or {}
    items = payload.get("items") or []
    save_scrap_queue(items)
    return jsonify({"ok": True, "total": len(items)})


@app.post("/api/scrap/repack")
def api_scrap_repack():
    payload = request.get_json(force=True) or {}
    items = payload.get("items") or []
    cut_sheet_ids = {str(x) for x in (payload.get("cut_sheet_ids") or [])}
    cut_part_keys = {str(x) for x in (payload.get("cut_part_keys") or [])}

    if not items and not cut_sheet_ids and not cut_part_keys:
        return jsonify({"message": "Нет выбранных деталей для перераскроя или отметки «Порезано»"}), 400

    sheet_w = float(payload.get("sheet_w", DEFAULT_SHEET_W))
    sheet_h = float(payload.get("sheet_h", DEFAULT_SHEET_H))
    cutter_d = float(payload.get("cutter_d", DEFAULT_CUTTER_D))
    part_gap = float(payload.get("part_gap", DEFAULT_PART_GAP))
    margin = float(payload.get("margin", DEFAULT_MARGIN))
    allow_rotate = bool(payload.get("allow_rotate", True))
    use_remnants = bool(payload.get("use_remnants", True))
    all_remnants = load_remnants() if use_remnants else []

    scrap_thicknesses = {str(it.get("thickness") or "unknown") for it in items}
    if not scrap_thicknesses and cut_part_keys:
        for s in CACHE["sheets"]:
            th = str(s.get("thickness") or "unknown")
            if any(f"{s['id']}::{p.get('uid')}" in cut_part_keys for p in (s.get("parts") or [])):
                scrap_thicknesses.add(th)

    kept_sheets: List[dict] = []
    pool_by_th: Dict[str, List[dict]] = defaultdict(list)
    excluded_parts_count = 0

    for s in CACHE["sheets"]:
        th = str(s.get("thickness") or "unknown")
        if s["id"] in cut_sheet_ids:
            s_copy = dict(s)
            s_copy["cut_done"] = True
            kept_sheets.append(s_copy)
        elif th in scrap_thicknesses:
            kept_parts: List[dict] = []
            for p in (s.get("parts") or []):
                p_key = f"{s['id']}::{p.get('uid')}"
                if p_key in cut_part_keys:
                    kept_parts.append(p)
                    excluded_parts_count += 1
                else:
                    pool_by_th[th].append(p)
            if kept_parts:
                s_kept = dict(s)
                s_kept["parts"] = kept_parts
                kept_sheets.append(s_kept)
        else:
            kept_sheets.append(s)

    for it in items:
        it_key = str(it.get("key") or "")
        if it_key and it_key in cut_part_keys:
            continue
        th = str(it.get("thickness") or "unknown")
        pool_by_th[th].append(it)

    repacked_sheets: List[dict] = []
    stamp = int(time.time())
    existing_idx_by_th = defaultdict(int)
    for s in kept_sheets:
        th = str(s.get("thickness") or "unknown")
        existing_idx_by_th[th] = max(existing_idx_by_th[th], int(s.get("sheet_idx") or 0))

    for th in sorted(pool_by_th.keys()):
        rems_th = [r for r in all_remnants if str(r.get("thickness", "")) == th]
        tpls = [part_dict_to_template(it, th) for it in pool_by_th[th]]
        packed = pack_sheets_with_remnants(
            tpls, sheet_w, sheet_h, part_gap, margin, allow_rotate, rems_th,
            compact=True, variant=0, allow_new_sheets=True,
        )
        for idx, (psw, psh, is_rem, rem_id, parts) in enumerate(packed, start=1):
            sheet_num = existing_idx_by_th[th] + idx
            parts_area = sum(p.w * p.h for p in parts)
            fill_pct = round(100.0 * parts_area / max(1.0, psw * psh), 1)
            max_y = max((p.y + p.h for p in parts), default=0.0)
            rem_h_new = max(0.0, round(psh - max_y - margin, 1))
            repacked_sheets.append({
                "id": f"{th}mm_repack_{stamp}_{sheet_num}",
                "thickness": th, "sheet_idx": sheet_num, "sheet_w": psw, "sheet_h": psh,
                "fill_pct": fill_pct, "remnant_h": rem_h_new,
                "is_remnant": is_rem, "remnant_id": rem_id, "is_scrap": True, "cut_done": False,
                "cutter_d": cutter_d, "part_gap": part_gap,
                "grain_lock_y": not allow_rotate,
                "parts": [
                    {
                        "uid": p.uid, "name": p.name, "label": p.label,
                        "x": p.x, "y": p.y, "w": p.w, "h": p.h,
                        "edge_sides": p.edge_sides, "back_source": p.back_source,
                        "contours": [{"layer": lay, "points": pts} for lay, pts in p.contours],
                        "open_paths": [{"layer": lay, "points": pts} for lay, pts in p.open_paths],
                        "holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.holes],
                        "back_holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in p.back_holes],
                        "back_contours": [{"layer": lay, "points": pts} for lay, pts in p.back_contours],
                    }
                    for p in parts
                ],
            })

    final_sheets = kept_sheets + repacked_sheets
    CACHE["sheets"] = final_sheets
    save_scrap_queue([])
    focus_id = repacked_sheets[0]["id"] if repacked_sheets else (final_sheets[0]["id"] if final_sheets else None)
    return jsonify({
        "message": f"Перераскрой: брак ({len(items)} шт.) + непорезанные листы → {len(repacked_sheets)} лист(а/ов). Исключено листов: {len(cut_sheet_ids)}, деталей: {excluded_parts_count}. Список брака очищен.",
        "sheets": final_sheets,
        "focus_sheet_id": focus_id,
    })


@app.post("/api/remnants/save_from_sheet")
def api_save_remnant():
    payload = request.get_json(force=True) or {}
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
    payload = request.get_json(force=True) or {}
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
    payload = request.get_json(force=True) or {}
    filename = Path(payload.get("filename", "")).name
    m = re.match(r"^labels_(?:bw|thermal)_(.+)\.png$", filename)
    if not m:
        return jsonify({"message": "Некорректное имя файла бирок"}), 400
    sheet_id = m.group(1)
    meta_path = OUT_DIR / f"labels_meta_{sheet_id}.json"
    sheet = None
    ordered_parts = None

    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sheet = meta.get("sheet")
            ordered_parts = meta.get("ordered_parts")
        except Exception:
            sheet = None
            ordered_parts = None
    if not sheet or not ordered_parts:
        sheet = next((s for s in CACHE["sheets"] if s["id"] == sheet_id), None)
        if sheet:
            order = []
            if ORDER_FILE.exists():
                try:
                    order = json.loads(ORDER_FILE.read_text(encoding="utf-8")).get("order") or []
                except Exception:
                    order = []
            parts_by_uid = {p["uid"]: p for p in sheet["parts"]}
            ordered_parts = [parts_by_uid[u] for u in order if u in parts_by_uid] + [p for p in sheet["parts"] if p["uid"] not in order]

    if not sheet or not ordered_parts:
        return jsonify({
            "message": f"Для файла «{filename}» нет сохранённых данных листа. Сначала сформируйте бирки заново во вкладке «Раскрой и слои»."
        }), 404

    part_uids = payload.get("part_uids")
    if part_uids:
        uid_set = set(part_uids)
        ordered_parts = [p for p in ordered_parts if p["uid"] in uid_set]
    if str(payload.get("mode", "thermal")) == "thermal":
        out_name = f"labels_thermal_{sheet_id}.png"
        export_thermal_labels_png(
            sheet, ordered_parts, OUT_DIR / out_name,
            label_w_mm=float(payload.get("thermal_w", 75.0)),
            label_h_mm=float(payload.get("thermal_h", 120.0)),
            dpi=int(payload.get("thermal_dpi", 203)),
            show_logo=bool(payload.get("show_logo", True)),
            show_edges=bool(payload.get("show_edges", True)),
            layout_mode=str(payload.get("layout_mode", "two_up")),
        )
    else:
        out_name = f"labels_bw_{sheet_id}.png"
        export_labels_bw_png(sheet, ordered_parts, OUT_DIR / out_name, cols=int(payload.get("cols", 3)), show_logo=bool(payload.get("show_logo", True)), show_edges=bool(payload.get("show_edges", True)))
    return jsonify({"message": "Бирки пересобраны", "filename": out_name})


@app.get("/api/printers")
def api_printers():
    return jsonify({
        "printers": list_windows_printers(),
        "settings": load_thermal_settings(),
    })


@app.post("/api/printers/settings")
def api_printers_save():
    cfg = save_thermal_settings(request.get_json(force=True) or {})
    return jsonify({"ok": True, "settings": cfg, "message": "Настройки Xprinter сохранены"})


@app.post("/api/labels/print_thermal")
def api_print_thermal():
    payload = request.get_json(force=True) or {}
    sheet_id = payload.get("sheet_id")
    part_uids = payload.get("part_uids")
    cfg = save_thermal_settings(payload.get("settings") or {})
    printer_name = str(cfg.get("printer_name") or "").strip()
    if not printer_name:
        return jsonify({"message": "Выберите принтер Xprinter 420B в списке."}), 400

    sheet = next((s for s in CACHE["sheets"] if s["id"] == sheet_id), None)
    if not sheet:
        return jsonify({"message": "Лист не найден в кэше."}), 404

    order = []
    if ORDER_FILE.exists():
        try:
            order = json.loads(ORDER_FILE.read_text(encoding="utf-8")).get("order") or []
        except Exception:
            order = []
    parts_by_uid = {p["uid"]: p for p in sheet["parts"]}
    ordered_parts = [parts_by_uid[u] for u in order if u in parts_by_uid] + [
        p for p in sheet["parts"] if p["uid"] not in order
    ]
    indexed_parts = list(enumerate(ordered_parts, start=1))

    if part_uids:
        uid_set = set(part_uids)
        indexed_parts = [(idx, p) for idx, p in indexed_parts if p["uid"] in uid_set]

    if not indexed_parts:
        return jsonify({"message": "Нет выбранных бирок для печати."}), 400

    layout_mode = str(cfg.get("layout_mode", "two_up"))
    if layout_mode == "two_up":
        raw_batch = b"".join(
            image_to_tspl_bitmap(render_two_up_thermal_image(sheet, indexed_parts[i:i + 2], cfg), cfg)
            for i in range(0, len(indexed_parts), 2)
        )
    else:
        raw_batch = b"".join(
            image_to_tspl_bitmap(render_single_thermal_image(sheet, p, idx, cfg), cfg)
            for idx, p in indexed_parts
        )
    try:
        send_raw_to_windows_printer(printer_name, raw_batch)
    except Exception as exc:
        return jsonify({"message": f"Ошибка печати: {exc}"}), 500

    return jsonify({"message": f"Отправлено на {printer_name}: {len(indexed_parts)} бирок ({layout_mode})."})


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
    payload = request.get_json(force=True) or {}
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
    payload = request.get_json(force=True) or {}
    sheet_id, order, entry_points = payload.get("sheet_id"), payload.get("order", []), payload.get("entry_points") or {}
    cutter_d = float(payload.get("cutter_d", DEFAULT_CUTTER_D))
    cutter_r = cutter_d / 2.0
    origin = str(payload.get("origin", "BL")).upper()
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
    lines = [
        "G90",
        "G49",
        f"(SHEET {sheet_id} {sw:.1f}x{sh:.1f} ORIGIN {origin} CUTTER D={cutter_d:.2f})",
        "M3 S18000",
        "G0 Z10.000",
    ]

    for p in ordered_parts:
        for h in p.get("holes", []):
            if is_back_layer(str(h["layer"])):
                continue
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
            allowance = float(rule.get("allowance", 0.0))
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
            else:
                emit_circle_contour(lines, hx, hy, max(0.1, hr - cutter_r - allowance), depth, pass_depth, fz, fxy, direction=direction, spiral_entry=spiral_entry)

    for p in ordered_parts:
        # Открытые NZ/N2-полилинии обрабатываются по осевой линии паза.
        # Не превращаем их в маленький замкнутый карман и не замыкаем в конце.
        for groove in p.get("open_paths", []):
            layer_u = str(groove.get("layer", "")).upper()
            if is_back_layer(layer_u):
                continue
            rule = normalize_rule(profiles.get(layer_u, default_rule_for_layer(layer_u)))
            pts = [(float(x), float(y)) for x, y in groove.get("points", [])]
            pts_final = [apply_origin(x, y, sw, sh, origin) for x, y in pts]
            emit_open_groove_path(
                lines, pts_final,
                float(rule.get("depth", 8.0)),
                float(rule.get("pass_depth", 3.0)),
                float(rule.get("feed_z", 4500.0)),
                float(rule.get("feed_xy", 4300.0)),
            )

        ep = entry_points.get(p["uid"])
        for c in p.get("contours", []):
            layer_u = str(c["layer"]).upper()
            if is_back_layer(layer_u):
                continue
            rule = normalize_rule(profiles.get(layer_u, default_rule_for_layer(layer_u)))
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
            allowance = float(rule.get("allowance", 0.0))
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

            pts_dir = set_poly_direction(pts, direction)
            if strat == "contour_out":
                offset_val = max(0.0, cutter_r - allowance)
                pts_off = offset_poly_outward(pts_dir, offset_val, miter_limit=1.45)
            else:
                offset_val = max(0.0, cutter_r + allowance)
                pts_off = offset_poly_inward(pts_dir, offset_val)

            if ep and "x" in ep and "y" in ep:
                pts_off = rotate_poly_to_nearest(pts_off, (float(ep["x"]), float(ep["y"])))

            pts_final = [apply_origin(x, y, sw, sh, origin) for x, y in pts_off]

            if spiral_entry:
                emit_contour_spiral(lines, pts_final, depth, pass_depth, fz, fxy)
            else:
                sx, sy = pts_final[0]
                lines.extend([f"G0 X{sx:.3f} Y{sy:.3f}", "G0 Z2.000"])
                for z in z_passes(depth, pass_depth):
                    lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
                    lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}" for x, y in pts_final[1:])
                    lines.append(f"G1 X{sx:.3f} Y{sy:.3f} F{fxy:.0f}")
                lines.append("G0 Z10.000")

    lines.extend(["G0 Z10.000", "G0 X0.000 Y0.000", "M05", "M02"])

    short_nc_name = make_short_nc_name(sheet)
    nc_path = OUT_DIR / short_nc_name
    nc_path.write_text("\n".join(lines) + "\n", encoding="ascii")

    doc = ezdxf.new("R2000")
    msp = doc.modelspace()
    s0x, s0y = apply_origin(0.0, 0.0, sw, sh, origin)
    s1x, s1y = apply_origin(sw, sh, sw, sh, origin)
    msp.add_lwpolyline([(s0x, s0y), (s1x, s0y), (s1x, s1y), (s0x, s1y)], close=True, dxfattribs={"layer": "SHEET"})
    for idx, p in enumerate(ordered_parts, start=1):
        for c in p.get("contours", []):
            c_pts = [apply_origin(float(x), float(y), sw, sh, origin) for x, y in c["points"]]
            msp.add_lwpolyline(c_pts, close=True, dxfattribs={"layer": c["layer"]})
        for h in p.get("holes", []):
            hx, hy = apply_origin(float(h["x"]), float(h["y"]), sw, sh, origin)
            msp.add_circle((hx, hy), h["r"], dxfattribs={"layer": h["layer"]})
        tx, ty = apply_origin(float(p["x"]) + 15.0, float(p["y"]) + 15.0, sw, sh, origin)
        msp.add_text(f"{idx}:{p['label']}", dxfattribs={"height": 25.0, "insert": (tx, ty)})
    dxf_path = OUT_DIR / f"nested_{sheet_id}.dxf"
    doc.saveas(str(dxf_path))
    labels_path = OUT_DIR / f"labels_bw_{sheet_id}.png"
    meta_path = OUT_DIR / f"labels_meta_{sheet_id}.json"
    meta_path.write_text(
        json.dumps({"sheet": sheet, "ordered_parts": ordered_parts}, ensure_ascii=False),
        encoding="utf-8",
    )
    export_labels_bw_png(sheet, ordered_parts, labels_path, cols=int(payload.get("label_cols", 3)), show_logo=bool(payload.get("label_logo", True)), show_edges=bool(payload.get("label_edges", True)))
    return jsonify({"message": f"Сохранено (ноль {origin}): {short_nc_name}, {dxf_path.name}, {labels_path.name}"})


if __name__ == "__main__":
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=5050, debug=False, use_reloader=False), daemon=True).start()
    webview.create_window("ЧПУ Раскрой — Mach2", "http://127.0.0.1:5050", width=1360, height=900)
    webview.start()