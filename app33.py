# ==============================================================================
# БЛОК 0. КОНТРАКТЫ ДАННЫХ (DTO) — ЕДИНЫЙ ЯЗЫК МЕЖДУ МОДУЛЯМИ
# ==============================================================================
from __future__ import annotations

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
from typing import Dict, Iterable, List, Literal, Optional, Sequence, Tuple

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

Point2D = Tuple[float, float]
ContourTuple = Tuple[str, List[Point2D]]
HoleTuple = Tuple[str, float, float, float]
OriginType = Literal["BL", "BR", "TL", "TR"]

DEFAULT_SHEET_W = 1830.0
DEFAULT_SHEET_H = 2750.0
DEFAULT_CUTTER_D = 4.0
DEFAULT_PART_GAP = 4.0
DEFAULT_MARGIN = 10.0
EDGE_MARK_INSET_MM = 20.0
LOGO_CANDIDATES = ("логотип черная.jpg", "логотип черная.png", "logo.png", "logo.jpg")
EPS = 1e-6

ALLOWED_STRATEGIES = ("ignore", "contour_out", "contour_in", "pocket_offset", "drill")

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


@dataclass(frozen=True)
class NestingConfigDTO:
    sheet_w: float = DEFAULT_SHEET_W
    sheet_h: float = DEFAULT_SHEET_H
    cutter_d: float = DEFAULT_CUTTER_D
    part_gap: float = DEFAULT_PART_GAP
    margin: float = DEFAULT_MARGIN
    allow_rotate: bool = True
    use_remnants: bool = True
    compact: bool = True
    variant: int = 0


@dataclass(frozen=True)
class PlacedPartDTO:
    uid: str
    name: str
    label: str
    thickness: str
    angle: int
    x: float
    y: float
    w: float
    h: float
    contours: Tuple[ContourTuple, ...] = ()
    holes: Tuple[HoleTuple, ...] = ()
    back_holes: Tuple[HoleTuple, ...] = ()
    back_contours: Tuple[ContourTuple, ...] = ()
    back_source: Optional[str] = None
    edge_sides: Tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "uid": self.uid,
            "name": self.name,
            "label": self.label,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "edge_sides": list(self.edge_sides),
            "back_source": self.back_source,
            "contours": [{"layer": lay, "points": [list(pt) for pt in pts]} for lay, pts in self.contours],
            "holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in self.holes],
            "back_holes": [{"layer": lay, "x": hx, "y": hy, "r": hr} for lay, hx, hy, hr in self.back_holes],
            "back_contours": [{"layer": lay, "points": [list(pt) for pt in pts]} for lay, pts in self.back_contours],
        }


@dataclass(frozen=True)
class SheetDTO:
    id: str
    thickness: str
    sheet_idx: int
    sheet_w: float
    sheet_h: float
    fill_pct: float
    remnant_h: float
    is_remnant: bool
    remnant_id: str
    is_scrap: bool = False
    cut_done: bool = False
    cutter_d: float = DEFAULT_CUTTER_D
    part_gap: float = DEFAULT_PART_GAP
    grain_lock_y: bool = False
    parts: Tuple[PlacedPartDTO, ...] = ()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "thickness": self.thickness,
            "sheet_idx": self.sheet_idx,
            "sheet_w": self.sheet_w,
            "sheet_h": self.sheet_h,
            "fill_pct": self.fill_pct,
            "remnant_h": self.remnant_h,
            "is_remnant": self.is_remnant,
            "remnant_id": self.remnant_id,
            "is_scrap": self.is_scrap,
            "cut_done": self.cut_done,
            "cutter_d": self.cutter_d,
            "part_gap": self.part_gap,
            "grain_lock_y": self.grain_lock_y,
            "parts": [p.to_dict() for p in self.parts],
        }


@dataclass(frozen=True)
class GCodeJobDTO:
    sheet: SheetDTO
    ordered_parts: Tuple[PlacedPartDTO, ...]
    order_uids: Tuple[str, ...]
    entry_points: Dict[str, Point2D]
    cutter_d: float
    origin: OriginType
    profiles: Dict[str, dict]


@dataclass(frozen=True)
class GCodeResultDTO:
    filename: str
    lines: Tuple[str, ...]
    warnings: Tuple[str, ...]


@dataclass(frozen=True)
class LabelJobDTO:
    sheet: SheetDTO
    ordered_parts: Tuple[PlacedPartDTO, ...]
    config: dict
    selected_uids: Optional[Sequence[str]] = None


# ==============================================================================
# БЛОК 1. НАСТРОЙКИ И ПУТИ
# ==============================================================================
app = Flask(__name__)

BASE_DIR = Path(".")
DXF_IN_DIR = BASE_DIR / "dxf_in"
OUT_DIR = BASE_DIR / "out_ui"
ORDER_FILE = OUT_DIR / "cut_order.json"
LAYER_PROFILES_FILE = OUT_DIR / "layer_profiles.json"
REMNANTS_FILE = OUT_DIR / "remnants.json"
SCRAP_FILE = OUT_DIR / "scrap_queue.json"
PRINTER_SETTINGS_FILE = OUT_DIR / "printer_settings.json"


def _dto_from_part_dict(part_dict: dict, default_thickness: str = "unknown") -> PlacedPartDTO:
    return PlacedPartDTO(
        uid=str(part_dict.get("uid") or ""),
        name=str(part_dict.get("name") or part_dict.get("label") or "PART"),
        label=str(part_dict.get("label") or part_dict.get("name") or "PART"),
        thickness=str(part_dict.get("thickness") or default_thickness),
        angle=int(part_dict.get("angle") or 0),
        x=float(part_dict.get("x") or 0.0),
        y=float(part_dict.get("y") or 0.0),
        w=float(part_dict.get("w") or 0.0),
        h=float(part_dict.get("h") or 0.0),
        contours=tuple(
            (
                str(c.get("layer", "FK_16")).upper(),
                [(float(pt[0]), float(pt[1])) for pt in (c.get("points") or []) if len(pt) >= 2],
            )
            for c in (part_dict.get("contours") or [])
        ),
        holes=tuple(
            (str(h.get("layer", "DRILL")).upper(), float(h["x"]), float(h["y"]), float(h["r"]))
            for h in (part_dict.get("holes") or [])
        ),
        back_holes=tuple(
            (str(h.get("layer", "DRILL")).upper(), float(h["x"]), float(h["y"]), float(h["r"]))
            for h in (part_dict.get("back_holes") or [])
        ),
        back_contours=tuple(
            (
                str(c.get("layer", "B_NZ_4")).upper(),
                [(float(pt[0]), float(pt[1])) for pt in (c.get("points") or []) if len(pt) >= 2],
            )
            for c in (part_dict.get("back_contours") or [])
        ),
        back_source=part_dict.get("back_source"),
        edge_sides=tuple(str(s) for s in (part_dict.get("edge_sides") or [])),
    )


def _dto_from_sheet_dict(s: dict) -> SheetDTO:
    th = str(s.get("thickness") or "unknown")
    return SheetDTO(
        id=str(s.get("id") or ""),
        thickness=th,
        sheet_idx=int(s.get("sheet_idx") or 1),
        sheet_w=float(s.get("sheet_w") or DEFAULT_SHEET_W),
        sheet_h=float(s.get("sheet_h") or DEFAULT_SHEET_H),
        fill_pct=float(s.get("fill_pct") or 0.0),
        remnant_h=float(s.get("remnant_h") or 0.0),
        is_remnant=bool(s.get("is_remnant", False)),
        remnant_id=str(s.get("remnant_id") or ""),
        is_scrap=bool(s.get("is_scrap", False)),
        cut_done=bool(s.get("cut_done", False)),
        cutter_d=float(s.get("cutter_d") or DEFAULT_CUTTER_D),
        part_gap=float(s.get("part_gap") or DEFAULT_PART_GAP),
        grain_lock_y=bool(s.get("grain_lock_y", False)),
        parts=tuple(_dto_from_part_dict(p, th) for p in (s.get("parts") or [])),
    )


def resolve_ordered_parts(
    sheet: SheetDTO,
    order_uids: Sequence[str],
    selected_uids: Optional[Sequence[str]] = None,
) -> Tuple[PlacedPartDTO, ...]:
    by_uid = {p.uid: p for p in sheet.parts}
    ordered = [by_uid[u] for u in order_uids if u in by_uid]
    seen = {p.uid for p in ordered}
    for p in sheet.parts:
        if p.uid not in seen:
            ordered.append(p)
    if selected_uids is not None:
        sel = set(selected_uids)
        ordered = [p for p in ordered if p.uid in sel]
    return tuple(ordered)


# ==============================================================================
# БЛОК 2. СЕРВИС РАСКРОЙКИ (DXF-АДАПТЕР ДЛЯ РАЗНЫХ ФОРМАТОВ + MAXRECTS)
# ==============================================================================
@dataclass
class PartTemplate:
    name: str
    qty: int
    thickness: str
    width: float
    height: float
    area: float
    contours: List[ContourTuple]
    holes: List[HoleTuple] = field(default_factory=list)
    back_holes: List[HoleTuple] = field(default_factory=list)
    back_contours: List[ContourTuple] = field(default_factory=list)
    back_source: Optional[str] = None
    layers: List[str] = field(default_factory=list)
    edge_sides: List[str] = field(default_factory=list)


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
    return bool(re.match(r"^FK_\d+", u)) or u in ("CONTOUR", "OUTER", "CUT")


def is_inner_contour_layer(layer: str) -> bool:
    u = re.sub(r"^B_", "", layer.strip().upper())
    return bool(re.match(r"^IK_\d+", u)) or u in ("INNER", "HOLE_CONTOUR")


def is_groove_layer(layer: str) -> bool:
    u = re.sub(r"^B_", "", layer.strip().upper())
    return bool(re.match(r"^(?:NZ|N2|VO|Z)(?:_|$)", u))


def is_contour_layer(layer: str) -> bool:
    return is_outer_contour_layer(layer) or is_inner_contour_layer(layer) or is_groove_layer(layer)


def extract_thickness(layer: str) -> Optional[str]:
    m = re.match(r"^(?:B_)?(?:FK|IK|S|Z)_(\d+)", layer.strip(), re.IGNORECASE)
    return m.group(1) if m else None


def is_edge_layer(layer: str) -> bool:
    return layer.strip().upper().startswith("ED_")


def parse_qty_from_name(name: str) -> int:
    m = re.match(r"^(?:[IVXLCDM]+_)?\d+(?:_O)?_(\d+)$", name.strip(), re.IGNORECASE)
    return max(1, int(m.group(1))) if m else 1


def clean_poly(pts: List[Point2D]) -> List[Point2D]:
    out: List[Point2D] = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > 1e-6:
            out.append(p)
    if len(out) > 2 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= 1e-6:
        out.pop()
    return out


def _circle_to_poly(cx: float, cy: float, r: float, segs: int = 48) -> List[Point2D]:
    if r <= 1e-6:
        return []
    return [
        (cx + r * math.cos(2.0 * math.pi * i / segs), cy + r * math.sin(2.0 * math.pi * i / segs))
        for i in range(segs)
    ]


def _segment_to_strip_poly(p1: Point2D, p2: Point2D, half_width: float = 0.5) -> List[Point2D]:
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


def _arc_points_from_bulge(p1: Point2D, p2: Point2D, bulge: float, min_segs: int = 8, max_segs: int = 48) -> List[Point2D]:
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
    pts = [
        (cx + radius * math.cos(start_ang + theta * (k / segs)), cy + radius * math.sin(start_ang + theta * (k / segs)))
        for k in range(1, segs)
    ]
    pts.append(p2)
    return pts


def _lwpoly_to_points_with_arcs(entity) -> List[Point2D]:
    raw = list(entity.get_points("xyseb"))
    if not raw:
        return []
    n = len(raw)
    is_closed = bool(getattr(entity, "closed", False))
    out: List[Point2D] = [(float(raw[0][0]), float(raw[0][1]))]
    seg_count = n if is_closed else n - 1
    for i in range(seg_count):
        x1, y1, _, _, bulge = raw[i]
        x2, y2, _, _, _ = raw[(i + 1) % n]
        out.extend(_arc_points_from_bulge((float(x1), float(y1)), (float(x2), float(y2)), float(bulge)))
    return clean_poly(out)


def detect_edge_sides(edge_segments: List[Tuple[Point2D, Point2D]], width: float, height: float) -> List[str]:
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


def rotate_edge_sides(sides: Sequence[str], angle: int) -> List[str]:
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
    if u_clean in ("0", "NAME", "SHEET", "DEFPOINTS") or u_clean.startswith(("ED_", "S_", "HO")):
        return {**DEFAULT_LAYER_RULE, "strategy": "ignore", "depth": 0.0, "pass_depth": 1.0}
    m_fk = re.match(r"^FK_(\d+)", u_clean)
    if m_fk or u_clean in ("CONTOUR", "OUTER", "CUT"):
        depth = float(m_fk.group(1)) + 0.3 if m_fk else 16.3
        return {**DEFAULT_LAYER_RULE, "strategy": "contour_out", "depth": depth, "feed_z": 3000.0, "feed_xy": 4500.0}
    m_ik = re.match(r"^IK_(\d+)", u_clean)
    if m_ik or u_clean in ("INNER", "HOLE_CONTOUR"):
        depth = float(m_ik.group(1)) + 0.3 if m_ik else 16.3
        return {**DEFAULT_LAYER_RULE, "strategy": "contour_in", "depth": depth, "feed_z": 3000.0, "feed_xy": 4500.0}
    if u_clean.startswith(("NZ_", "VO_", "Z_")):
        parts = u_clean.split("_")
        depth = 4.0 if not u_clean.startswith("Z_") else 12.5
        try:
            depth = float(parts[-1].replace(",", "."))
        except ValueError:
            pass
        return {**DEFAULT_LAYER_RULE, "strategy": "pocket_offset", "depth": depth, "pass_depth": min(3.0, depth) if depth > 0 else 3.0}
    return {**DEFAULT_LAYER_RULE, "strategy": "drill", "depth": 10.0, "pass_depth": 10.0, "feed_z": 2500.0, "feed_xy": 4000.0}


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


def _collect_dxf_entities(msp, contours, back_contours, holes, edge_segs, layers_set, outer_xs, outer_ys, all_xs, all_ys, name_holder):
    for e in msp:
        etype = e.dxftype()
        layer = (e.dxf.layer or "0").strip()
        u_layer = layer.upper()
        layers_set.add(u_layer)

        if etype in ("MTEXT", "TEXT") and u_layer == "NAME":
            txt = (getattr(e, "text", None) or getattr(e.dxf, "text", "") or "").strip()
            if txt:
                name_holder[0] = txt
        elif etype == "INSERT":
            try:
                blk = e.doc.blocks.get(e.dxf.name)
                if blk is not None:
                    _collect_dxf_entities(blk, contours, back_contours, holes, edge_segs, layers_set, outer_xs, outer_ys, all_xs, all_ys, name_holder)
            except Exception:
                pass
        elif etype == "CIRCLE":
            cx, cy, r = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            if r <= 1e-6:
                continue
            if is_inner_contour_layer(u_layer):
                poly = _circle_to_poly(cx, cy, r)
                if len(poly) >= 3:
                    (back_contours if is_back_layer(u_layer) else contours).append((u_layer, poly))
                    all_xs.extend([cx - r, cx + r])
                    all_ys.extend([cy - r, cy + r])
            elif not is_contour_layer(u_layer) and not is_edge_layer(u_layer):
                holes.append((u_layer, cx, cy, r))
        elif etype in ("LWPOLYLINE", "POLYLINE"):
            pts = _lwpoly_to_points_with_arcs(e) if etype == "LWPOLYLINE" else clean_poly([(float(v.dxf.location.x), float(v.dxf.location.y)) for v in e.vertices])
            if is_contour_layer(u_layer):
                if is_groove_layer(u_layer) and len(pts) == 2:
                    pts = _segment_to_strip_poly(pts[0], pts[1], half_width=0.5)
                if len(pts) >= 3:
                    (back_contours if is_back_layer(u_layer) else contours).append((u_layer, pts))
                    if is_outer_contour_layer(u_layer):
                        outer_xs.extend(x for x, _ in pts)
                        outer_ys.extend(y for _, y in pts)
                    all_xs.extend(x for x, _ in pts)
                    all_ys.extend(y for _, y in pts)
            elif is_edge_layer(u_layer) and len(pts) >= 2:
                for i in range(len(pts) - 1):
                    edge_segs.append((pts[i], pts[i + 1]))
        elif etype == "LINE":
            p1 = (float(e.dxf.start.x), float(e.dxf.start.y))
            p2 = (float(e.dxf.end.x), float(e.dxf.end.y))
            if is_edge_layer(u_layer):
                edge_segs.append((p1, p2))
            elif is_groove_layer(u_layer):
                poly = _segment_to_strip_poly(p1, p2, half_width=0.5)
                if len(poly) >= 3:
                    (back_contours if is_back_layer(u_layer) else contours).append((u_layer, poly))
                    all_xs.extend([p1[0], p2[0]])
                    all_ys.extend([p1[1], p2[1]])


def load_part(dxf_path: Path) -> PartTemplate:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    name_holder = [dxf_path.stem]
    contours: List[ContourTuple] = []
    back_contours: List[ContourTuple] = []
    holes: List[HoleTuple] = []
    edge_segs: List[Tuple[Point2D, Point2D]] = []
    layers_set = {str(layer.dxf.name).strip().upper() for layer in doc.layers}
    outer_xs, outer_ys, all_xs, all_ys = [], [], [], []

    _collect_dxf_entities(msp, contours, back_contours, holes, edge_segs, layers_set, outer_xs, outer_ys, all_xs, all_ys, name_holder)

    thickness: Optional[str] = None
    for lay in sorted(layers_set):
        th = extract_thickness(lay)
        if th:
            thickness = th
            break

    if not contours and not back_contours:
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

    w, h = max(1.0, max_x - min_x), max(1.0, max_y - min_y)
    part_name = name_holder[0]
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
        detect_edge_sides(edge_segs, w, h),
    )


def attach_back_sides(templates: Sequence[PartTemplate]) -> List[PartTemplate]:
    fronts: List[PartTemplate] = []
    backs_by_key: Dict[str, List[PartTemplate]] = defaultdict(list)
    for t in templates:
        (backs_by_key[base_part_key(t.name)] if is_back_side_name(t.name) else fronts).append(t)
    for f in fronts:
        matched = backs_by_key.get(base_part_key(f.name)) or []
        if matched:
            f.back_source = ", ".join(m.name for m in matched)
            for m in matched:
                f.back_holes.extend((lay, max(0.0, f.width - hx), hy, hr) for lay, hx, hy, hr in m.holes)
                f.back_contours.extend((lay, [(max(0.0, f.width - x), y) for x, y in pts]) for lay, pts in m.back_contours)
    return fronts


def transform_pt(pt: Point2D, angle: int, tx: float, ty: float, cx: float, cy: float) -> Point2D:
    if angle == 0:
        return (pt[0] + tx, pt[1] + ty)
    rad = math.radians(angle)
    c, s = math.cos(rad), math.sin(rad)
    x, y = pt[0] - cx, pt[1] - cy
    return (x * c - y * s + cx + tx, x * s + y * c + cy + ty)


def apply_origin(x: float, y: float, sheet_w: float, sheet_h: float, origin: str) -> Point2D:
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
    poly = tuple((lay, [transform_pt(pt, ang, tx, ty, cx, cy) for pt in pts]) for lay, pts in tpl.contours)
    holes = tuple((lay, *transform_pt((hx, hy), ang, tx, ty, cx, cy), hr) for lay, hx, hy, hr in tpl.holes)
    back_holes = tuple((lay, *transform_pt((hx, hy), ang, tx, ty, cx, cy), hr) for lay, hx, hy, hr in tpl.back_holes)
    back_contours = tuple((lay, [transform_pt(pt, ang, tx, ty, cx, cy) for pt in pts]) for lay, pts in tpl.back_contours)
    edges = tuple(rotate_edge_sides(tpl.edge_sides, ang))
    return poly, holes, back_holes, back_contours, edges


def part_dict_to_template(part_dict: dict, thickness: str) -> PartTemplate:
    w, h = float(part_dict.get("w", 0.0)), float(part_dict.get("h", 0.0))
    px, py = float(part_dict.get("x", 0.0)), float(part_dict.get("y", 0.0))
    contours = [
        (str(c.get("layer", "FK_16")).upper(), [(float(x) - px, float(y) - py) for x, y in (c.get("points") or [])])
        for c in (part_dict.get("contours") or [])
        if len(c.get("points") or []) >= 3
    ]
    if not contours and w > 0 and h > 0:
        contours.append((f"FK_{thickness}", [(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)]))
    holes = [(str(item.get("layer", "DRILL")).upper(), float(item["x"]) - px, float(item["y"]) - py, float(item["r"])) for item in (part_dict.get("holes") or [])]
    back_holes = [(str(item.get("layer", "DRILL")).upper(), float(item["x"]) - px, float(item["y"]) - py, float(item["r"])) for item in (part_dict.get("back_holes") or [])]
    back_contours = [(str(c.get("layer", "B_NZ_4")).upper(), [(float(x) - px, float(y) - py) for x, y in (c.get("points") or [])]) for c in (part_dict.get("back_contours") or []) if len(c.get("points") or []) >= 3]
    layers = sorted({lay for lay, _ in contours} | {lay for lay, _, _, _ in holes} | {lay for lay, _ in back_contours})
    return PartTemplate(str(part_dict.get("name") or part_dict.get("label") or "SCRAP"), 1, str(thickness), w, h, w * h, contours, holes, back_holes, back_contours, part_dict.get("back_source"), layers, list(part_dict.get("edge_sides") or []))


def make_short_nc_name(sheet: SheetDTO) -> str:
    th = str(sheet.thickness or "X").replace("unknown", "X")
    tag = "P" if sheet.is_scrap else ("R" if sheet.is_remnant else "L")
    return f"{th}_{tag}{sheet.sheet_idx}.nc"


class MaxRectsSheet:
    def __init__(self, width: float, height: float, gap: float, heuristic: str = "STRIP_Y", is_remnant: bool = False, remnant_id: str = "", orig_w: float = 0.0, orig_h: float = 0.0):
        self.width, self.height, self.gap, self.heuristic = width, height, gap, heuristic
        self.is_remnant, self.remnant_id, self.orig_w, self.orig_h = is_remnant, remnant_id, orig_w, orig_h
        self.free_rects: List[Tuple[float, float, float, float]] = [(0.0, 0.0, width, height)]
        self.placed: List[Tuple[PartTemplate, str, int, float, float, float, float]] = []

    def _current_max_x(self) -> float:
        return max((p[3] + p[5] + self.gap for p in self.placed), default=0.0)

    def try_place(self, tpl: PartTemplate, label: str, allow_rotate: bool) -> bool:
        req_w, req_h = tpl.width + self.gap, tpl.height + self.gap
        angles = (0, 90) if allow_rotate else (0,)
        best_score = best_rect = None
        best_angle = 0
        best_w = best_h = 0.0
        cur_max_x = self._current_max_x()
        for fx, fy, fw, fh in self.free_rects:
            for angle in angles:
                rw, rh = (req_w, req_h) if angle == 0 else (req_h, req_w)
                if rw <= fw + EPS and rh <= fh + EPS:
                    sh_s, lo_s = min(abs(fw - rw), abs(fh - rh)), max(abs(fw - rw), abs(fh - rh))
                    area_fit, new_right = fw * fh - rw * rh, max(cur_max_x, fx + rw)
                    score = (new_right, fx, fy, sh_s) if self.heuristic == "STRIP_Y" else ((fx, fy, sh_s, lo_s) if self.heuristic == "LEFT_BL" else (area_fit, sh_s, fx, fy))
                    if best_score is None or score < best_score:
                        best_score, best_rect, best_angle = score, (fx, fy, rw, rh), angle
                        best_w, best_h = (tpl.width, tpl.height) if angle == 0 else (tpl.height, tpl.width)
        if best_rect is None:
            return False
        px, py, pw, ph = best_rect
        self._split_free_rects(px, py, pw, ph)
        self._prune_free_rects()
        self.placed.append((tpl, label, best_angle, px, py, best_w, best_h))
        return True

    def _split_free_rects(self, px: float, py: float, pw: float, ph: float) -> None:
        new_free = []
        pr, pt = px + pw, py + ph
        for fx, fy, fw, fh in self.free_rects:
            fr, ft = fx + fw, fy + fh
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
        pruned = []
        for i, (ax, ay, aw, ah) in enumerate(self.free_rects):
            ar, at = ax + aw, ay + ah
            if not any(i != j and ax >= bx - EPS and ay >= by - EPS and ar <= bx + bw + EPS and at <= by + bh + EPS for j, (bx, by, bw, bh) in enumerate(self.free_rects)):
                pruned.append((ax, ay, aw, ah))
        self.free_rects = pruned


def _run_maxrects_packing(instances, cfg: NestingConfigDTO, heuristic: str, remnants_for_th: List[dict], allow_new_sheets: bool = True):
    gap, margin = max(0.0, cfg.part_gap), cfg.margin
    sheets = [
        MaxRectsSheet(float(r["w"]) - 2 * margin + gap, float(r["h"]) - 2 * margin + gap, gap, heuristic=heuristic, is_remnant=True, remnant_id=str(r.get("id", "")), orig_w=float(r["w"]), orig_h=float(r["h"]))
        for r in remnants_for_th if float(r.get("w", 0)) > 2 * margin + 20 and float(r.get("h", 0)) > 2 * margin + 20
    ]
    usable_w, usable_h = cfg.sheet_w - 2 * margin + gap, cfg.sheet_h - 2 * margin + gap
    unplaced_count = 0
    for tpl, label in instances:
        if any(sh.try_place(tpl, label, cfg.allow_rotate) for sh in sheets):
            continue
        if allow_new_sheets:
            sh = MaxRectsSheet(usable_w, usable_h, gap, heuristic=heuristic, orig_w=cfg.sheet_w, orig_h=cfg.sheet_h)
            if sh.try_place(tpl, label, cfg.allow_rotate):
                sheets.append(sh)
            else:
                unplaced_count += 1
        else:
            unplaced_count += 1

    out = []
    for s_idx, sh in enumerate(sheets):
        if not sh.placed:
            continue
        parts = []
        for p_idx, (tpl, label, ang, px, py, pw, ph) in enumerate(sh.placed):
            wx, wy = px + margin, py + margin
            poly, holes, b_holes, b_cont, edges = _place_geom(tpl, ang, wx, wy, pw, ph)
            parts.append(PlacedPartDTO(f"s{s_idx}_{p_idx}_{label}", tpl.name, label, tpl.thickness, ang, wx, wy, pw, ph, poly, holes, b_holes, b_cont, tpl.back_source, edges))
        out.append((sh.orig_w, sh.orig_h, sh.is_remnant, sh.remnant_id, parts))
    return out, unplaced_count


def pack_sheets_with_remnants(templates: Sequence[PartTemplate], cfg: NestingConfigDTO, remnants_for_th: List[dict], allow_new_sheets: bool = True):
    base_instances = [(t, f"{t.name}#{i + 1}") for t in templates for i in range(t.qty)]
    sort_keys = [
        lambda x: (round(x[0].width / 5.0), x[0].height, x[0].area),
        lambda x: (x[0].area, max(x[0].width, x[0].height)),
        lambda x: (max(x[0].width, x[0].height), x[0].area),
    ]
    heuristics = ["STRIP_Y", "LEFT_BL", "BSSF_X", "BAF_X"]
    candidates = []
    for key_fn in sort_keys:
        ordered = sorted(base_instances, key=key_fn, reverse=True)
        for h_name in heuristics:
            packed, unplaced = _run_maxrects_packing(ordered, cfg, h_name, remnants_for_th, allow_new_sheets=allow_new_sheets)
            last_x = max((p.x + p.w for p in packed[-1][4]), default=0.0) / max(1.0, packed[-1][0]) if packed else 0.0
            candidates.append(((unplaced, len(packed), last_x), packed))
            if not cfg.compact:
                break
        if not cfg.compact:
            break
    candidates.sort(key=lambda x: x[0])
    if not candidates:
        return []
    if cfg.compact and cfg.variant > 0:
        best = candidates[0][0][:2]
        same = [c[1] for c in candidates if c[0][:2] == best]
        return same[cfg.variant % len(same)]
    return candidates[0][1]


def build_sheets_dto(cfg: NestingConfigDTO, remnants: List[dict], saved_profiles: Dict[str, dict]):
    files = sorted(DXF_IN_DIR.glob("*.dxf")) if DXF_IN_DIR.exists() else []
    raw_templates = [load_part(f) for f in files]
    templates = attach_back_sides(raw_templates)
    all_layers = sorted({lay for t in raw_templates for lay in t.layers})
    new_layers = [lay for lay in all_layers if lay not in saved_profiles]
    profiles = {**{lay: default_rule_for_layer(lay) for lay in new_layers}, **saved_profiles}

    by_th: Dict[str, List[PartTemplate]] = defaultdict(list)
    for t in templates:
        by_th[t.thickness].append(t)

    sheets: List[SheetDTO] = []
    for th in sorted(by_th.keys()):
        rems_th = [r for r in remnants if str(r.get("thickness", "")) == str(th)]
        packed = pack_sheets_with_remnants(by_th[th], cfg, rems_th)
        for idx, (sw, sh, is_rem, rem_id, parts) in enumerate(packed, start=1):
            fill_pct = round(100.0 * sum(p.w * p.h for p in parts) / max(1.0, sw * sh), 1)
            max_y = max((p.y + p.h for p in parts), default=0.0)
            sheets.append(SheetDTO(f"{th}mm_{'rem' if is_rem else 'sheet'}_{idx}", th, idx, sw, sh, fill_pct, max(0.0, round(sh - max_y - cfg.margin, 1)), is_rem, rem_id, False, False, cfg.cutter_d, cfg.part_gap, not cfg.allow_rotate, tuple(parts)))
    return sheets, all_layers, new_layers, sorted(saved_profiles.keys()), profiles


# ==============================================================================
# БЛОК 3. СЕРВИС G-КОДА (НЕЗАВИСИМ ОТ БИРОК И UI)
# ==============================================================================
def poly_area_signed(pts: Sequence[Point2D]) -> float:
    n = len(pts)
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))


def set_poly_direction(pts: List[Point2D], direction: str) -> List[Point2D]:
    if len(pts) < 3 or direction == "AUTO":
        return pts
    return list(reversed(pts)) if (poly_area_signed(pts) > 0) != (direction.upper() == "CCW") else pts


def rotate_poly_to_nearest(pts: List[Point2D], target_xy: Point2D) -> List[Point2D]:
    if len(pts) < 2:
        return pts
    i = min(range(len(pts)), key=lambda idx: math.hypot(pts[idx][0] - target_xy[0], pts[idx][1] - target_xy[1]))
    return pts[i:] + pts[:i]


def offset_poly_outward(pts: Sequence[Point2D], offset: float, miter_limit: float = 1.6) -> List[Point2D]:
    if len(pts) < 3 or abs(offset) <= 1e-6 or abs(poly_area_signed(pts)) <= 1e-9:
        return list(pts)
    out_sign = 1.0 if poly_area_signed(pts) > 0 else -1.0
    d, dir_sign = abs(offset), (1.0 if offset >= 0 else -1.0)
    max_dist = d * max(1.0, miter_limit)
    out: List[Point2D] = []
    n = len(pts)
    for i in range(n):
        p0, p1, p2 = pts[(i - 1) % n], pts[i], pts[(i + 1) % n]
        v1x, v1y, v2x, v2y = p1[0] - p0[0], p1[1] - p0[1], p2[0] - p1[0], p2[1] - p1[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 1e-6 or l2 < 1e-6:
            out.append(p1)
            continue
        n1x, n1y, n2x, n2y = out_sign * (v1y / l1), out_sign * (-v1x / l1), out_sign * (v2y / l2), out_sign * (-v2x / l2)
        bx, by = n1x + n2x, n1y + n2y
        bl = math.hypot(bx, by)
        if bl < 1e-6:
            out.append((p1[0] + dir_sign * n1x * d, p1[1] + dir_sign * n1y * d))
            continue
        miter_len = min((2.0 * d) / bl, max_dist)
        out.append((p1[0] + dir_sign * (bx / bl) * miter_len, p1[1] + dir_sign * (by / bl) * miter_len))
    return out


def z_passes(depth: float, pass_depth: float) -> List[float]:
    total, step = abs(depth), max(0.5, abs(pass_depth))
    n = max(1, math.ceil(total / step))
    return [-round(total * i / n, 3) for i in range(1, n + 1)]


def emit_drill(lines: List[str], hx: float, hy: float, depth: float, pass_depth: float, fz: float) -> None:
    lines.extend([f"G0 X{hx:.3f} Y{hy:.3f} Z10.000", "G0 Z2.000"])
    lines.extend(f"G1 Z{z:.3f} F{fz:.0f}" for z in z_passes(depth, pass_depth))
    lines.append("G0 Z10.000")


def emit_circle_contour(lines: List[str], hx: float, hy: float, r: float, depth: float, pass_depth: float, fz: float, fxy: float, direction: str = "CCW", spiral_entry: bool = False) -> None:
    if r <= 0.05:
        return
    segs, sign_dir = 36, (1.0 if str(direction).upper() != "CW" else -1.0)
    lines.append(f"G0 X{hx + r:.3f} Y{hy:.3f} Z10.000")
    prev_z = 0.0
    for z in z_passes(depth, pass_depth):
        if spiral_entry:
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                cz = prev_z + (z - prev_z) * (k / segs)
                lines.append(f"G1 X{hx + r * math.cos(ang):.3f} Y{hy + r * math.sin(ang):.3f} Z{cz:.3f} F{fxy:.0f}")
        else:
            lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
        for k in range(1, segs + 1):
            ang = sign_dir * 2.0 * math.pi * k / segs
            lines.append(f"G1 X{hx + r * math.cos(ang):.3f} Y{hy + r * math.sin(ang):.3f} F{fxy:.0f}")
        prev_z = z
    lines.append("G0 Z10.000")


def emit_pocket_circle_offset(lines: List[str], hx: float, hy: float, hr: float, cutter_r: float, depth: float, pass_depth: float, fz: float, fxy: float, direction: str = "CCW", stepover_pct: float = 50.0, allowance: float = 0.0, pocket_start: str = "inside", spiral_entry: bool = False) -> None:
    outer_r = max(0.2, max(0.2, hr - allowance) - cutter_r)
    step = max(0.2, (cutter_r * 2.0) * max(0.05, min(0.99, stepover_pct / 100.0)))
    radii, r = [], outer_r
    while r > cutter_r * 0.45 + 1e-6:
        radii.append(round(r, 3))
        r -= step
    radii = sorted(set(radii or [round(outer_r, 3)]))
    if (pocket_start or "inside").lower() == "outside":
        radii.reverse()
    segs, sign_dir = 36, (1.0 if str(direction).upper() != "CW" else -1.0)
    lines.append(f"G0 X{hx + radii[0]:.3f} Y{hy:.3f} Z10.000")
    for z_val in z_passes(depth, pass_depth):
        lines.append(f"G1 Z{z_val:.3f} F{fz:.0f}")
        for idx, rad in enumerate(radii):
            if idx > 0:
                lines.append(f"G1 X{hx + rad:.3f} Y{hy:.3f} F{fxy:.0f}")
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                lines.append(f"G1 X{hx + rad * math.cos(ang):.3f} Y{hy + rad * math.sin(ang):.3f} F{fxy:.0f}")
    lines.append("G0 Z10.000")


def emit_pocket_offset(lines: List[str], pts: List[Point2D], cutter_r: float, depth: float, pass_depth: float, fz: float, fxy: float, direction: str = "CCW", stepover_pct: float = 50.0, allowance: float = 0.0, pocket_start: str = "inside", spiral_entry: bool = False) -> None:
    work_pts = offset_poly_outward(pts, -allowance) if abs(allowance) > 1e-6 else pts
    step = max(0.2, (cutter_r * 2.0) * max(0.05, min(0.99, stepover_pct / 100.0)))
    xs, ys = [p[0] for p in work_pts], [p[1] for p in work_pts]
    half_min = min(max(xs) - min(xs), max(ys) - min(ys)) / 2.0
    loops, cur_off = [], cutter_r
    while cur_off < half_min - 0.1:
        loop = offset_poly_outward(work_pts, -cur_off)
        if len(loop) < 3 or abs(poly_area_signed(loop)) < 1.0:
            break
        loops.append(set_poly_direction(loop, direction))
        cur_off += step
    if not loops:
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        loops = [set_poly_direction([(cx + (x - cx) * 0.2, cy + (y - cy) * 0.2) for x, y in work_pts], direction)]
    if (pocket_start or "inside").lower() == "inside":
        loops.reverse()
    lines.append(f"G0 X{loops[0][0][0]:.3f} Y{loops[0][0][1]:.3f} Z10.000")
    for z in z_passes(depth, pass_depth):
        lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
        for loop in loops:
            lines.append(f"G1 X{loop[0][0]:.3f} Y{loop[0][1]:.3f} F{fxy:.0f}")
            lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}" for x, y in loop[1:])
            lines.append(f"G1 X{loop[0][0]:.3f} Y{loop[0][1]:.3f} F{fxy:.0f}")
    lines.append("G0 Z10.000")


def generate_gcode_service(job: GCodeJobDTO) -> GCodeResultDTO:
    sheet, sw, sh = job.sheet, job.sheet.sheet_w, job.sheet.sheet_h
    cutter_r, origin = job.cutter_d / 2.0, job.origin
    warnings: List[str] = []
    lines = ["G90", "G49", f"(SHEET {sheet.id} {sw:.1f}x{sh:.1f} ORIGIN {origin} CUTTER D={job.cutter_d:.2f})", "M3 S18000", "G0 Z10.000"]

    for p in job.ordered_parts:
        for lay, hx_raw, hy_raw, hr in p.holes:
            if is_back_layer(lay):
                continue
            rule = normalize_rule(job.profiles.get(lay.upper(), default_rule_for_layer(lay)))
            if rule["strategy"] == "ignore":
                continue
            hx, hy = apply_origin(hx_raw, hy_raw, sw, sh, origin)
            args = (rule["depth"], rule["pass_depth"], rule["feed_z"])
            if rule["strategy"] == "drill":
                emit_drill(lines, hx, hy, *args)
            elif rule["strategy"] == "pocket_offset":
                emit_pocket_circle_offset(lines, hx, hy, hr, cutter_r, *args, rule["feed_xy"], rule["direction"], rule["stepover_pct"], rule["allowance"], rule["pocket_start"], rule["spiral_entry"])
            elif rule["strategy"] == "contour_out":
                emit_circle_contour(lines, hx, hy, hr + cutter_r - rule["allowance"], *args, rule["feed_xy"], rule["direction"], rule["spiral_entry"])
            else:
                emit_circle_contour(lines, hx, hy, max(0.1, hr - cutter_r - rule["allowance"]), *args, rule["feed_xy"], rule["direction"], rule["spiral_entry"])

    def _emit_contours(outer_filter: bool) -> None:
        for p in job.ordered_parts:
            ep = job.entry_points.get(p.uid)
            for lay, pts in p.contours:
                u_lay = lay.upper()
                if is_back_layer(u_lay) or (is_outer_contour_layer(u_lay) != outer_filter):
                    continue
                if len(pts) < 3:
                    warnings.append(f"Пропущен контур {p.label}/{u_lay}: < 3 точек")
                    continue
                rule = normalize_rule(job.profiles.get(u_lay, default_rule_for_layer(u_lay)))
                if rule["strategy"] == "ignore":
                    continue
                if rule["strategy"] == "drill":
                    hx, hy = apply_origin(sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts), sw, sh, origin)
                    emit_drill(lines, hx, hy, rule["depth"], rule["pass_depth"], rule["feed_z"])
                    continue
                if rule["strategy"] == "pocket_offset":
                    emit_pocket_offset(lines, [apply_origin(x, y, sw, sh, origin) for x, y in pts], cutter_r, rule["depth"], rule["pass_depth"], rule["feed_z"], rule["feed_xy"], rule["direction"], rule["stepover_pct"], rule["allowance"], rule["pocket_start"], rule["spiral_entry"])
                    continue
                pts_dir = set_poly_direction(list(pts), rule["direction"])
                pts_off = offset_poly_outward(pts_dir, max(0.0, cutter_r - rule["allowance"]), 1.45) if rule["strategy"] == "contour_out" else offset_poly_outward(pts_dir, -max(0.0, cutter_r + rule["allowance"]))
                if ep and outer_filter:
                    pts_off = rotate_poly_to_nearest(pts_off, ep)
                pts_final = [apply_origin(x, y, sw, sh, origin) for x, y in pts_off]
                sx, sy = pts_final[0]
                lines.extend([f"G0 X{sx:.3f} Y{sy:.3f}", "G0 Z2.000"])
                for z in z_passes(rule["depth"], rule["pass_depth"]):
                    lines.append(f"G1 Z{z:.3f} F{rule['feed_z']:.0f}")
                    lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{rule['feed_xy']:.0f}" for x, y in pts_final[1:])
                    lines.append(f"G1 X{sx:.3f} Y{sy:.3f} F{rule['feed_xy']:.0f}")
                lines.append("G0 Z10.000")

    _emit_contours(False)
    _emit_contours(True)
    lines.extend(["G0 Z10.000", "G0 X0.000 Y0.000", "M05", "M02"])
    return GCodeResultDTO(make_short_nc_name(sheet), tuple(lines), tuple(warnings))


# ==============================================================================
# БЛОК 4. СЕРВИС БИРОК (НЕЗАВИСИМ ОТ G-КОДА И СТРАТЕГИЙ ФРЕЗЕРОВКИ)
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


def _load_ttf(size: int, bold: bool = False):
    for name in (["arialbd.ttf", "DejaVuSans-Bold.ttf"] if bold else ["arial.ttf", "DejaVuSans.ttf"]):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> List[str]:
    words = text.split()
    if not words:
        return [""]
    lines, cur = [], words[0]
    for w in words[1:]:
        test = f"{cur} {w}"
        if (draw.textbbox((0, 0), test, font=font)[2] - draw.textbbox((0, 0), test, font=font)[0]) <= max_w:
            cur = test
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _draw_sheet_sketch(draw: ImageDraw.ImageDraw, box: Tuple[int, int, int, int], sheet: SheetDTO, target: PlacedPartDTO, show_edges: bool = True) -> None:
    bx0, by0, bx1, by1 = box
    scale = min(max(10, bx1 - bx0) / max(1.0, sheet.sheet_w), max(10, by1 - by0) / max(1.0, sheet.sheet_h))
    sw_px, sh_px = sheet.sheet_w * scale, sheet.sheet_h * scale
    ox, oy = bx0 + ((bx1 - bx0) - sw_px) / 2.0, by0 + ((by1 - by0) - sh_px) / 2.0
    draw.rectangle([ox, oy, ox + sw_px, oy + sh_px], fill=255, outline=0, width=2)
    for p in sheet.parts:
        px1, py2 = ox + p.x * scale, oy + sh_px - p.y * scale
        px2, py1 = ox + (p.x + p.w) * scale, oy + sh_px - (p.y + p.h) * scale
        is_t = p.uid == target.uid
        draw.rectangle([px1, py1, px2, py2], fill=255, outline=0, width=4 if is_t else 1)
        if is_t and show_edges:
            inset = max(4.0, min(max(1.0, px2 - px1), max(1.0, py2 - py1)) * 0.16)
            ew = min(6, max(3, int(round(min(max(1.0, px2 - px1), max(1.0, py2 - py1)) * 0.08))))
            for side, coords in (
                ("Верх", [(px1 + inset, py1 + inset), (px2 - inset, py1 + inset)]),
                ("Низ", [(px1 + inset, py2 - inset), (px2 - inset, py2 - inset)]),
                ("Лево", [(px1 + inset, py1 + inset), (px1 + inset, py2 - inset)]),
                ("Право", [(px2 - inset, py1 + inset), (px2 - inset, py2 - inset)]),
            ):
                if side in p.edge_sides:
                    draw.line(coords, fill=0, width=ew)


def _draw_one_label_on_canvas(draw: ImageDraw.ImageDraw, img: Image.Image, rect: Tuple[int, int, int, int], sheet: SheetDTO, target: PlacedPartDTO, idx: int, cfg: dict, orientation: str = "portrait", compact: bool = False) -> None:
    x0, y0, x1, y1 = rect
    w, h = x1 - x0, y1 - y0
    pad = max(6, int(round(min(w, h) * 0.035)))
    draw.rectangle([x0 + 2, y0 + 2, x1 - 2, y1 - 2], fill=255, outline=0, width=2)
    th_text = f"{sheet.thickness} мм" if sheet.thickness != "unknown" else "-"
    edge_info = ", ".join(target.edge_sides) if target.edge_sides else "нет"
    back_tag = " | ОБОРОТ" if target.back_source else ""
    tag = " [ОСТ]" if sheet.is_remnant else ""
    if orientation == "landscape" or compact:
        map_w = int(w * (0.32 if not compact else 0.30))
        _draw_sheet_sketch(draw, (x0 + pad, y0 + pad, x0 + pad + map_w, y1 - pad), sheet, target, bool(cfg.get("show_edges", True)))
        tx, max_tw = x0 + pad * 2 + map_w, max(40, x1 - (x0 + pad * 2 + map_w) - pad)
        f_title = _load_ttf(max(16, int(h * (0.11 if not compact else 0.13))), True)
        f_size = _load_ttf(max(14, int(h * (0.085 if not compact else 0.10))), True)
        f_body = _load_ttf(max(12, int(h * (0.072 if not compact else 0.085))), False)
        ty = y0 + pad + (0 if compact else int(h * 0.04))
        for ln in _wrap_text(draw, f"#{idx} {target.label}{tag}", f_title, max_tw)[:2]:
            draw.text((tx, ty), ln, fill=0, font=f_title)
            ty += int(f_title.size * 1.18)
        draw.text((tx, ty + int(h * 0.03)), f"{int(round(target.w))} x {int(round(target.h))} мм  |  {th_text}", fill=0, font=f_size)
        ty += int(h * 0.03) + int(f_size.size * 1.35)
        draw.text((tx, ty), f"Лист: {sheet.sheet_idx}{back_tag}", fill=0, font=f_body)
        if cfg.get("show_edges", True):
            ty += int(f_body.size * 1.35)
            for ln in _wrap_text(draw, f"Кромка: {edge_info}", f_size, max_tw)[:2]:
                draw.text((tx, ty), ln, fill=0, font=f_size)
                ty += int(f_size.size * 1.18)
    else:
        sketch_h = int(h * 0.48)
        _draw_sheet_sketch(draw, (x0 + pad * 2, y0 + pad * 2, x1 - pad * 2, y0 + pad + sketch_h), sheet, target, bool(cfg.get("show_edges", True)))
        tx, ty, max_tw = x0 + pad * 2, y0 + pad * 2 + sketch_h, max(40, w - pad * 4)
        f_title, f_size, f_body = _load_ttf(max(18, int(w * 0.085)), True), _load_ttf(max(16, int(w * 0.068)), True), _load_ttf(max(14, int(w * 0.058)), False)
        for ln in _wrap_text(draw, f"#{idx} {target.label}{tag}", f_title, max_tw)[:2]:
            draw.text((tx, ty), ln, fill=0, font=f_title)
            ty += int(f_title.size * 1.18)
        ty += int(h * 0.018)
        draw.text((tx, ty), f"{int(round(target.w))} x {int(round(target.h))} мм", fill=0, font=f_size)
        ty += int(f_size.size * 1.3)
        draw.text((tx, ty), f"Толщина: {th_text}  |  Лист: {sheet.sheet_idx}{back_tag}", fill=0, font=f_body)
        if cfg.get("show_edges", True):
            ty += int(f_body.size * 1.35)
            for ln in _wrap_text(draw, f"Кромка: {edge_info}", f_size, max_tw)[:2]:
                draw.text((tx, ty), ln, fill=0, font=f_size)
                ty += int(f_size.size * 1.18)
    if cfg.get("show_logo", True):
        logo = find_logo_pil()
        if logo is not None:
            lc = logo.copy()
            lc.thumbnail((int(w * (0.24 if not compact else 0.18)), int(h * (0.12 if not compact else 0.22))))
            logo_l = lc.point(lambda px: 0 if px < 160 else 255, "L")
            img.paste(logo_l, (x1 - pad - 4 - logo_l.width, y1 - pad - 4 - logo_l.height))


def render_single_thermal_image(sheet: SheetDTO, target: PlacedPartDTO, idx: int, cfg: dict) -> Image.Image:
    dpmm = int(cfg.get("dpi", 203)) / 25.4
    w_px, h_px = max(120, int(round(float(cfg.get("label_w_mm", 75.0)) * dpmm))), max(100, int(round(float(cfg.get("label_h_mm", 120.0)) * dpmm)))
    if str(cfg.get("layout_mode", "portrait")) == "landscape":
        lw, lh = max(w_px, h_px), min(w_px, h_px)
        img = Image.new("L", (lw, lh), 255)
        _draw_one_label_on_canvas(ImageDraw.Draw(img), img, (0, 0, lw, lh), sheet, target, idx, cfg, "landscape")
        if h_px > w_px:
            img = img.rotate(90, expand=True)
    else:
        img = Image.new("L", (w_px, h_px), 255)
        _draw_one_label_on_canvas(ImageDraw.Draw(img), img, (0, 0, w_px, h_px), sheet, target, idx, cfg, "portrait")
    rot = int(cfg.get("rotate", 0)) % 360
    if rot in (90, 180, 270):
        img = img.rotate(rot, expand=True)
    return img.convert("1")


def render_two_up_thermal_image(sheet: SheetDTO, pair: List[Tuple[int, PlacedPartDTO]], cfg: dict) -> Image.Image:
    dpmm = int(cfg.get("dpi", 203)) / 25.4
    w_px, h_px = max(120, int(round(float(cfg.get("label_w_mm", 75.0)) * dpmm))), max(100, int(round(float(cfg.get("label_h_mm", 120.0)) * dpmm)))
    img = Image.new("L", (w_px, h_px), 255)
    draw = ImageDraw.Draw(img)
    half_h, gap = h_px // 2, max(4, int(round(1.0 * dpmm)))
    if len(pair) >= 1:
        _draw_one_label_on_canvas(draw, img, (0, 0, w_px, half_h - gap), sheet, pair[0][1], pair[0][0], cfg, "landscape", True)
    for x in range(0, w_px, max(6, int(round(2.0 * dpmm))) * 2):
        draw.line([(x, half_h), (min(w_px, x + max(6, int(round(2.0 * dpmm)))), half_h)], fill=0, width=1)
    if len(pair) >= 2:
        _draw_one_label_on_canvas(draw, img, (0, half_h + gap, w_px, h_px), sheet, pair[1][1], pair[1][0], cfg, "landscape", True)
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
        row_bits = bit_cnt = 0
        row_bytes = bytearray()
        for x in range(w_px):
            row_bits = (row_bits << 1) | (1 if mono.getpixel((x, y)) else 0)
            bit_cnt += 1
            if bit_cnt == 8:
                row_bytes.append(row_bits)
                row_bits = bit_cnt = 0
        if bit_cnt:
            row_bytes.append(row_bits << (8 - bit_cnt))
        raw.extend(row_bytes)
    ox = int(round(float(cfg.get("offset_x_mm", 0.0)) * (int(cfg.get("dpi", 203)) / 25.4)))
    oy = int(round(float(cfg.get("offset_y_mm", 0.0)) * (int(cfg.get("dpi", 203)) / 25.4)))
    header = f"SIZE {float(cfg.get('label_w_mm', 75.0)):.1f} mm, {float(cfg.get('label_h_mm', 120.0)):.1f} mm\r\nGAP {float(cfg.get('gap_mm', 2.0)):.1f} mm, 0 mm\r\nSPEED {max(1, min(6, int(cfg.get('speed', 4))))}\r\nDENSITY {max(0, min(15, int(cfg.get('density', 10))))}\r\nDIRECTION {1 if int(cfg.get('direction', 1)) else 0}\r\nREFERENCE {ox},{oy}\r\nCLS\r\nBITMAP 0,0,{w_bytes},{h_px},0,".encode("ascii")
    return header + bytes(raw) + f"\r\nPRINT {max(1, int(cfg.get('copies', 1)))},1\r\n".encode("ascii")


def export_labels_bw_png(job: LabelJobDTO, out_path: Path, cols: int = 3) -> None:
    parts = resolve_ordered_parts(job.sheet, [p.uid for p in job.ordered_parts], job.selected_uids)
    if not parts:
        return
    logo_img = find_logo_image() if job.config.get("show_logo", True) else None
    sw, sh = job.sheet.sheet_w, job.sheet.sheet_h
    th_text = f"{job.sheet.thickness} мм" if job.sheet.thickness != "unknown" else "-"
    cols = max(1, min(4, int(cols)))
    rows = math.ceil(len(parts) / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 3.8, rows * 4.8))
    axes_list = [axes] if (rows == 1 and cols == 1) else list(axes.flat)
    for idx, ax in enumerate(axes_list):
        if idx >= len(parts):
            ax.axis("off")
            continue
        target = parts[idx]
        ax.set_xlim(0, sw); ax.set_ylim(0, sh); ax.set_aspect("equal"); ax.set_xticks([]); ax.set_yticks([])
        ax.add_patch(Rectangle((0, 0), sw, sh, fill=True, facecolor="white", edgecolor="black", linewidth=1.2))
        for p in parts:
            if p is not target:
                ax.add_patch(Rectangle((p.x, p.y), p.w, p.h, fill=True, facecolor="white", edgecolor="#999999", linewidth=0.5, zorder=2))
        ax.add_patch(Rectangle((target.x, target.y), target.w, target.h, fill=False, edgecolor="black", linewidth=2.2, zorder=3))
        for _, pts in target.contours:
            if len(pts) >= 3:
                poly = list(pts) + [pts[0]]
                ax.plot([pt[0] for pt in poly], [pt[1] for pt in poly], linewidth=1.6, color="black", zorder=4)
        if job.config.get("show_edges", True):
            cx, cy = target.x + target.w / 2.0, target.y + target.h / 2.0
            inset = min(EDGE_MARK_INSET_MM, max(3.0, min(target.w, target.h) * 0.35))
            if "Верх" in target.edge_sides:
                ax.plot([cx - 35, cx + 35], [target.y + target.h - inset, target.y + target.h - inset], linewidth=3.5, color="black", zorder=6)
            if "Низ" in target.edge_sides:
                ax.plot([cx - 35, cx + 35], [target.y + inset, target.y + inset], linewidth=3.5, color="black", zorder=6)
            if "Лево" in target.edge_sides:
                ax.plot([target.x + inset, target.x + inset], [cy - 35, cy + 35], linewidth=3.5, color="black", zorder=6)
            if "Право" in target.edge_sides:
                ax.plot([target.x + target.w - inset, target.x + target.w - inset], [cy - 35, cy + 35], linewidth=3.5, color="black", zorder=6)
        ax.set_title(f"#{idx + 1} {target.label}{' [ОСТ]' if job.sheet.is_remnant else ''}\n{int(round(target.w))}×{int(round(target.h))} мм | Лист {job.sheet.sheet_idx} ({th_text})\nКромка: {', '.join(target.edge_sides) or 'нет'}", fontsize=7.5, fontweight="bold", pad=10, loc="left")
        if logo_img is not None:
            ax_logo = ax.inset_axes([0.60, 1.02, 0.40, 0.14])
            ax_logo.imshow(logo_img); ax_logo.axis("off")
    plt.tight_layout(); plt.savefig(str(out_path), dpi=200, bbox_inches="tight"); plt.close(fig)


def export_thermal_labels_png(job: LabelJobDTO, out_path: Path) -> None:
    parts = resolve_ordered_parts(job.sheet, [p.uid for p in job.ordered_parts], job.selected_uids)
    if not parts:
        return
    cfg = job.config
    layout_mode = str(cfg.get("layout_mode", "two_up"))
    indexed = list(enumerate(parts, start=1))
    imgs = [render_two_up_thermal_image(job.sheet, indexed[i:i + 2], cfg) for i in range(0, len(indexed), 2)] if layout_mode == "two_up" else [render_single_thermal_image(job.sheet, p, idx, cfg) for idx, p in indexed]
    canvas = Image.new("1", (max(im.width for im in imgs), sum(im.height for im in imgs) + 16 * (len(imgs) - 1)), 1)
    y = 0
    for im in imgs:
        canvas.paste(im.convert("1"), (0, y))
        y += im.height + 16
    canvas.save(str(out_path))


# ==============================================================================
# БЛОК 5. ПОТОКОБЕЗОПАСНОЕ СОСТОЯНИЕ И ХРАНИЛИЩЕ
# ==============================================================================
class AppState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sheets: List[SheetDTO] = []
        self.layers: List[str] = []
        self.saved_layers: List[str] = []
        self.new_layers: List[str] = []
        self.profiles: Dict[str, dict] = {}
        self.cutter_d: float = DEFAULT_CUTTER_D
        self.part_gap: float = DEFAULT_PART_GAP
        self.variant: int = 0

    def update_nesting(self, sheets, layers, new_layers, saved_layers, profiles, cutter_d, part_gap, variant) -> None:
        with self._lock:
            self.sheets, self.layers, self.new_layers, self.saved_layers = list(sheets), list(layers), list(new_layers), list(saved_layers)
            self.profiles, self.cutter_d, self.part_gap, self.variant = dict(profiles), cutter_d, part_gap, variant

    def set_sheets(self, sheets: Sequence[SheetDTO]) -> None:
        with self._lock:
            self.sheets = list(sheets)

    def get_sheet(self, sheet_id: Optional[str]) -> Optional[SheetDTO]:
        with self._lock:
            return next((s for s in self.sheets if s.id == sheet_id), None)

    def snapshot_dicts(self) -> List[dict]:
        with self._lock:
            return [s.to_dict() for s in self.sheets]


STATE = AppState()


def _load_json(path: Path, expected_type):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, expected_type):
                return data
        except Exception:
            pass
    return expected_type()


def _save_json(path: Path, data) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_layer_profiles() -> Dict[str, dict]:
    return {k.upper(): normalize_rule(v) for k, v in _load_json(LAYER_PROFILES_FILE, dict).items()}


def save_layer_profiles(profiles: Dict[str, dict]) -> None:
    _save_json(LAYER_PROFILES_FILE, {k.upper(): normalize_rule(v) for k, v in profiles.items()})


def load_thermal_settings() -> dict:
    return {**DEFAULT_THERMAL_SETTINGS, **_load_json(PRINTER_SETTINGS_FILE, dict)}


def save_thermal_settings(cfg: dict) -> dict:
    merged = {**DEFAULT_THERMAL_SETTINGS, **(cfg or {})}
    _save_json(PRINTER_SETTINGS_FILE, merged)
    return merged


def list_windows_printers() -> List[str]:
    if win32print is None or os.name != "nt":
        return []
    flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
    return [p[2] for p in win32print.EnumPrinters(flags)]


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


# ==============================================================================
# БЛОК 6. ИНТЕРФЕЙС (HTML / CSS / JS)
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
      <button type="button" id="scrapModeBtn" class="warn acc-btn" onclick="toggleScrapPanel()"><span id="scrapBtnText">Брак (0)</span><span id="scrapArrow">▼</span></button>
      <div id="scrapPanel" class="acc-panel">
        <input id="scrapNumberInput" type="text" placeholder="напр. 79 или 79_3#1" oninput="updateScrapDropdown()">
        <div style="display:flex; gap:4px;"><select id="scrapDropdown" style="flex:1;"></select><button style="width:auto; padding:6px 10px;" class="warn" onclick="addScrapByNumber()">+</button></div>
        <div class="scrap-cut-list" id="scrapList"></div>
        <button onclick="clearScrapQueue()">Очистить список брака</button>
      </div>
      <button type="button" id="cutModeBtn" class="cutmode acc-btn" onclick="toggleCutPanel()" style="margin-top:6px;"><span id="cutBtnText">Порезано (0)</span><span id="cutArrow">▼</span></button>
      <div id="cutPanel" class="acc-panel">
        <input id="cutNumberInput" type="text" placeholder="напр. 79 или 79_3#1" oninput="updateCutDropdown()">
        <div style="display:flex; gap:4px;"><select id="cutDropdown" style="flex:1;"></select><button style="width:auto; padding:6px 10px;" class="cutmode" onclick="addCutPartByNumber()">+</button></div>
        <div id="cutPartsList" class="scrap-cut-list"></div>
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
    <h4>Порядок контуров (FK)</h4>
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
      <strong style="font-size:12px; color:#93c5fd;">Xprinter 420B и параметры бирки</strong>
      <select id="printerSelect"></select>
      <button onclick="loadPrinters()">Обновить принтеры</button>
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
        <div><label class="hint">Скорость</label><input id="tpSpeed" type="number" min="1" max="6" value="4"></div>
        <div><label class="hint">Плотность</label><input id="tpDensity" type="number" min="0" max="15" value="10"></div>
        <div><label class="hint">Сдвиг X</label><input id="tpOffsetX" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Сдвиг Y</label><input id="tpOffsetY" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Поворот</label><select id="tpRotate"><option value="0">0°</option><option value="90">90°</option><option value="180">180°</option><option value="270">270°</option></select></div>
        <div><label class="hint">Копий</label><input id="tpCopies" type="number" min="1" value="1"></div>
      </div>
      <div class="grid2">
        <label class="checkbox-row"><input id="labelLogo" type="checkbox" checked><span>Лого</span></label>
        <label class="checkbox-row"><input id="labelEdges" type="checkbox" checked><span>Кромка</span></label>
      </div>
      <button onclick="savePrinterSettings()">Сохранить настройки Xprinter</button>
      <button class="primary" onclick="rebuildCurrentLabel()">Сформировать предпросмотр</button>
      <button class="success" onclick="printThermalDirect(false)">Печать всех бирок листа</button>
      <button class="warn" onclick="printThermalDirect(true)">Печать только выбранных</button>
      <div id="printerStatus" class="hint"></div>
      <div id="labelPartsList" class="part-pick-list"></div>
    </div>
    <h4>Файлы бирок (out_ui)</h4>
    <div id="labelsList"></div>
  </div>
  <div class="main">
    <div class="toolbar">
      <a id="downloadLabelLink" href="#" download style="display:none"><button type="button">Скачать PNG</button></a>
    </div>
    <img id="labelPreview" class="label-preview" style="display:none">
    <div id="labelEmpty" class="hint">Сформируйте бирки во вкладке «Раскрой и слои».</div>
  </div>
</div>
<div id="tab-gcode" class="tab-panel">
  <div class="file-list">
    <h4>Файлы G-кода (.nc)</h4>
    <div id="gcodeList"></div>
  </div>
  <div class="main" style="align-items:stretch; justify-content:flex-start;">
    <div class="toolbar">
      <select id="usbSelect"></select>
      <input id="usbCustomPath" type="text" placeholder="Путь к флешке (E:\\)">
      <button onclick="loadUsbDrives()">Найти флешку</button>
      <button class="success" onclick="sendToUsb(false)">Отправить на флешку</button>
      <button class="success" onclick="sendToUsb(true)">Отправить все .nc</button>
      <button onclick="openOutFolder()">Открыть out_ui</button>
      <a id="downloadNcLink" href="#" download style="display:none"><button type="button">Скачать .nc</button></a>
    </div>
    <div id="gcodeStatus" class="hint"></div>
    <textarea id="gcodeView" class="gcode-view" readonly></textarea>
  </div>
</div>
<script>
let sheets = [], allLayers = [], newLayersSet = new Set(), savedExpanded = false, sheetSettingsHidden = false, profiles = {}, currentSheet = null;
let orderMap = {}, entryMap = {}, scrapItems = [], scrapMode = false, cutMode = false, scrapPanelOpen = false, cutPanelOpen = false;
let cutSheetIds = new Set(), cutPartKeys = new Set(), currentLabelFile = '', currentGcodeFile = '', reloadTimer = null, compactVariant = 0, currentLabelMeta = null;
let selectedPartUids = new Set(), hoverNode = null, hoverNodePartUid = '', hoverPartUid = '';
const canvas = document.getElementById('c'), ctx = canvas.getContext('2d');
const escAttr = s => String(s ?? '').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');
function toggleSheetSettings(){ sheetSettingsHidden=!sheetSettingsHidden; document.getElementById('sheetSettingsBox').classList.toggle('hidden-box',sheetSettingsHidden); document.getElementById('toggleSheetBtn').textContent=sheetSettingsHidden?'Показать параметры листа':'Скрыть параметры листа'; }
function scheduleAutoReload(){ if(reloadTimer) clearTimeout(reloadTimer); reloadTimer=setTimeout(()=>reloadSheets(true,false),250); }
function syncGapWithCutter(){ const a=document.getElementById('gapAuto').checked, g=document.getElementById('partGap'); g.disabled=a; if(a) g.value=document.getElementById('cutterD').value||'4'; }
function openTab(name,btn){ document.querySelectorAll('.tab-panel').forEach(p=>p.classList.remove('active')); document.querySelectorAll('.tab-btn').forEach(b=>b.classList.remove('active')); document.getElementById('tab-'+name).classList.add('active'); btn.classList.add('active'); if(name==='labels'){loadLabelsList();loadPrinters();renderLabelPartsList();} if(name==='gcode'){loadGcodeList();loadUsbDrives();} }
function readPrinterSettingsFromUI(){ return { printer_name:document.getElementById('printerSelect').value||'', layout_mode:document.getElementById('tpLayout').value||'two_up', label_w_mm:parseFloat(document.getElementById('tpW').value)||75, label_h_mm:parseFloat(document.getElementById('tpH').value)||120, gap_mm:parseFloat(document.getElementById('tpGap').value)||2, dpi:parseInt(document.getElementById('tpDpi').value||'203',10), speed:parseInt(document.getElementById('tpSpeed').value||'4',10), density:parseInt(document.getElementById('tpDensity').value||'10',10), offset_x_mm:parseFloat(document.getElementById('tpOffsetX').value)||0, offset_y_mm:parseFloat(document.getElementById('tpOffsetY').value)||0, rotate:parseInt(document.getElementById('tpRotate').value||'0',10), direction:1, copies:parseInt(document.getElementById('tpCopies').value||'1',10), show_logo:document.getElementById('labelLogo').checked, show_edges:document.getElementById('labelEdges').checked }; }
async function loadPrinters(){ const data=await (await fetch('/api/printers')).json(), sel=document.getElementById('printerSelect'); sel.innerHTML=''; (data.printers||[]).forEach(n=>{const o=document.createElement('option');o.value=o.textContent=n;if(n===(data.settings||{}).printer_name)o.selected=true;sel.appendChild(o);}); }
async function savePrinterSettings(){ const data=await (await fetch('/api/printers/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(readPrinterSettingsFromUI())})).json(); document.getElementById('printerStatus').textContent=data.message||'Сохранено'; }
function renderLabelPartsList(){ const box=document.getElementById('labelPartsList'), parts=(currentLabelMeta&&currentLabelMeta.ordered_parts)||(currentSheet&&currentSheet.parts)||[]; box.innerHTML=parts.map((p,i)=>`<div class="part-pick-item"><label><input type="checkbox" class="label-part-cb" value="${escAttr(p.uid)}" checked><span>#${i+1} ${escAttr(p.label)}</span></label><button type="button" onclick="printSingleLabelUid('${escAttr(p.uid)}')">Печать</button></div>`).join(''); }
async function loadLabelsList(){ const files=(await (await fetch('/api/files')).json()).labels||[], box=document.getElementById('labelsList'); box.innerHTML=files.map((f,i)=>`<div class="file-item ${i===0?'active':''}" data-fname="${escAttr(f)}" onclick="selectLabel(this.dataset.fname,this)">${escAttr(f)}</div>`).join(''); if(files.length) selectLabel(files[0],box.firstChild); }
async function selectLabel(name,el){ currentLabelFile=name; document.querySelectorAll('#labelsList .file-item').forEach(x=>x.classList.remove('active')); if(el)el.classList.add('active'); const img=document.getElementById('labelPreview'); img.src=`/api/label/${encodeURIComponent(name)}?t=${Date.now()}`; img.style.display='block'; document.getElementById('labelEmpty').style.display='none'; const dl=document.getElementById('downloadLabelLink'); dl.href=`/api/label/${encodeURIComponent(name)}?download=1`; dl.style.display='inline-block'; const m=name.match(/^labels_(?:bw|thermal)_(.+)\.png$/); if(m){ const r=await fetch(`/api/labels/meta/${encodeURIComponent(m[1])}`); if(r.ok){ currentLabelMeta=await r.json(); renderLabelPartsList(); } } }
async function rebuildCurrentLabel(){ if(!currentLabelFile)return; const part_uids=Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb=>cb.value), cfg=readPrinterSettingsFromUI(); const res=await fetch('/api/labels/rebuild',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({filename:currentLabelFile,mode:'thermal',layout_mode:cfg.layout_mode,thermal_w:cfg.label_w_mm,thermal_h:cfg.label_h_mm,thermal_dpi:cfg.dpi,show_logo:cfg.show_logo,show_edges:cfg.show_edges,part_uids:part_uids.length?part_uids:null})}); const data=await res.json(); if(res.ok){ await loadLabelsList(); selectLabel(data.filename||currentLabelFile,null); } document.getElementById('printerStatus').textContent=data.message||'Готово'; }
async function printThermalDirect(selectedOnly){ const sid=(currentLabelFile.match(/^labels_(?:bw|thermal)_(.+)\.png$/)?.[1])||(currentSheet?.id||''); if(!sid)return; const part_uids=selectedOnly?Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb=>cb.value):null; const data=await (await fetch('/api/labels/print_thermal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:sid,part_uids,settings:readPrinterSettingsFromUI()})})).json(); document.getElementById('printerStatus').textContent=data.message||'Готово'; }
async function printSingleLabelUid(uid){ const sid=(currentLabelFile.match(/^labels_(?:bw|thermal)_(.+)\.png$/)?.[1])||(currentSheet?.id||''); if(!sid)return; const data=await (await fetch('/api/labels/print_thermal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:sid,part_uids:[uid],settings:readPrinterSettingsFromUI()})})).json(); document.getElementById('printerStatus').textContent=data.message||'Готово'; }
async function loadGcodeList(){ const files=(await (await fetch('/api/files')).json()).gcode||[], box=document.getElementById('gcodeList'); box.innerHTML=files.map((f,i)=>`<div class="file-item ${i===0?'active':''}" data-fname="${escAttr(f)}" onclick="selectGcode(this.dataset.fname,this)">${escAttr(f)}</div>`).join(''); if(files.length) selectGcode(files[0],box.firstChild); }
async function selectGcode(name,el){ currentGcodeFile=name; document.querySelectorAll('#gcodeList .file-item').forEach(x=>x.classList.remove('active')); if(el)el.classList.add('active'); document.getElementById('gcodeView').value=await (await fetch(`/api/gcode/${encodeURIComponent(name)}`)).text(); const dl=document.getElementById('downloadNcLink'); dl.href=`/api/gcode/${encodeURIComponent(name)}?download=1`; dl.style.display='inline-block'; }
async function loadUsbDrives(){ const drives=(await (await fetch('/api/usb')).json()).drives||[], sel=document.getElementById('usbSelect'); sel.innerHTML=''; drives.forEach(d=>{const o=document.createElement('option');o.value=o.textContent=d;sel.appendChild(o);}); }
async function sendToUsb(allFiles){ const drive=document.getElementById('usbCustomPath').value.trim()||document.getElementById('usbSelect').value; if(!drive)return; const data=await (await fetch('/api/gcode/send_usb',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_dir:drive,filename:currentGcodeFile,all_files:allFiles})})).json(); document.getElementById('gcodeStatus').textContent=data.message||'Готово'; }
async function openOutFolder(){ await fetch('/api/open_out',{method:'POST'}); }
function toggleScrapPanel(){ scrapPanelOpen=!scrapPanelOpen; scrapMode=scrapPanelOpen; if(scrapMode){cutMode=false;cutPanelOpen=false;} document.getElementById('scrapPanel').classList.toggle('open',scrapPanelOpen); document.getElementById('cutPanel').classList.toggle('open',cutPanelOpen); updateScrapDropdown(); renderScrapList(); draw(); }
function toggleCutPanel(){ cutPanelOpen=!cutPanelOpen; cutMode=cutPanelOpen; if(cutMode){scrapMode=false;scrapPanelOpen=false;} document.getElementById('cutPanel').classList.toggle('open',cutPanelOpen); document.getElementById('scrapPanel').classList.toggle('open',scrapPanelOpen); updateCutDropdown(); renderCutLists(); draw(); }
function updateScrapDropdown(){ const q=(document.getElementById('scrapNumberInput').value||'').trim().toLowerCase(), sel=document.getElementById('scrapDropdown'), m=[]; sheets.forEach(s=>(s.parts||[]).forEach(p=>{const k=`${s.id}::${p.uid}`; if(!q||p.label.toLowerCase().includes(q))m.push({k,t:`${p.label} (лист ${s.sheet_idx})`});})); sel.innerHTML=m.slice(0,80).map(x=>`<option value="${escAttr(x.k)}">${escAttr(x.t)}</option>`).join(''); }
function addScrapByNumber(){ const [sid,uid]=(document.getElementById('scrapDropdown').value||'').split('::'); const s=sheets.find(x=>x.id===sid), p=s?.parts?.find(x=>x.uid===uid); if(s&&p) toggleScrapPart(s,p); }
function updateCutDropdown(){ const q=(document.getElementById('cutNumberInput').value||'').trim().toLowerCase(), sel=document.getElementById('cutDropdown'), m=[]; sheets.forEach(s=>(s.parts||[]).forEach(p=>{const k=`${s.id}::${p.uid}`; if(!q||p.label.toLowerCase().includes(q))m.push({k,t:`${p.label} (лист ${s.sheet_idx})`});})); sel.innerHTML=m.slice(0,80).map(x=>`<option value="${escAttr(x.k)}">${escAttr(x.t)}</option>`).join(''); }
function addCutPartByNumber(){ const k=document.getElementById('cutDropdown').value; if(!k)return; cutPartKeys.has(k)?cutPartKeys.delete(k):cutPartKeys.add(k); renderCutLists(); draw(); }
function toggleScrapPart(sheet,part){ const k=`${sheet.id}::${part.uid}`, i=scrapItems.findIndex(x=>x.key===k); if(i>=0)scrapItems.splice(i,1); else scrapItems.push({...part,key:k,thickness:sheet.thickness}); fetch('/api/scrap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:scrapItems})}); renderScrapList(); draw(); }
function clearScrapQueue(){ scrapItems=[]; fetch('/api/scrap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:[]})}); renderScrapList(); draw(); }
function renderScrapList(){ document.getElementById('scrapCount').textContent=`${scrapItems.length} шт.`; document.getElementById('scrapBtnText').textContent=`Брак (${scrapItems.length})`; document.getElementById('scrapList').innerHTML=scrapItems.map((it,i)=>`<div class="scrap-item"><span>${escAttr(it.label)}</span><button style="width:auto;padding:2px 6px;" onclick="scrapItems.splice(${i},1);renderScrapList();draw();">×</button></div>`).join(''); }
function renderCutLists(){ document.getElementById('cutBtnText').textContent=`Порезано (${cutSheetIds.size+cutPartKeys.size})`; document.getElementById('cutSheetsList').innerHTML=sheets.map(s=>`<label class="scrap-cut-item"><input type="checkbox" ${cutSheetIds.has(s.id)?'checked':''} onchange="cutSheetIds[this.checked?'add':'delete']('${escAttr(s.id)}');renderCutLists();draw();"><span>Лист ${s.sheet_idx} (${s.thickness}мм)</span></label>`).join(''); }
async function repackScrapIntoOtherSheets(){ const data=await (await fetch('/api/scrap/repack',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:scrapItems,cut_sheet_ids:Array.from(cutSheetIds),cut_part_keys:Array.from(cutPartKeys),sheet_w:parseFloat(document.getElementById('sheetW').value)||1830,sheet_h:parseFloat(document.getElementById('sheetH').value)||2750,cutter_d:parseFloat(document.getElementById('cutterD').value)||4,part_gap:parseFloat(document.getElementById('partGap').value)||4,margin:parseFloat(document.getElementById('margin').value)||10,allow_rotate:!document.getElementById('grainLockY').checked,use_remnants:document.getElementById('useRemnants').checked})})).json(); document.getElementById('scrapHint').textContent=data.message||'Готово'; if(data.sheets){sheets=data.sheets;scrapItems=[];renderScrapList();renderSheetSelect(data.focus_sheet_id);draw();} }
function renderLayers(){ const newBox=document.getElementById('newLayersBox'), savedBox=document.getElementById('savedLayersBox'), card=l=>{const r=profiles[l]||{strategy:'pocket_offset',direction:'CCW',depth:12.5,pass_depth:6,feed_z:4500,feed_xy:4300,spiral_entry:false}; return `<div class="layer-card ${newLayersSet.has(l)?'new-layer':''}"><div class="layer-title"><span>${escAttr(l)}</span></div><div class="grid2"><select onchange="profiles['${escAttr(l)}'].strategy=this.value"><option value="ignore" ${r.strategy==='ignore'?'selected':''}>Игнор</option><option value="contour_out" ${r.strategy==='contour_out'?'selected':''}>Контур снаружи</option><option value="contour_in" ${r.strategy==='contour_in'?'selected':''}>Контур внутри</option><option value="pocket_offset" ${r.strategy==='pocket_offset'?'selected':''}>Карман</option><option value="drill" ${r.strategy==='drill'?'selected':''}>Сверление</option></select><select onchange="profiles['${escAttr(l)}'].direction=this.value"><option value="CCW" ${r.direction==='CCW'?'selected':''}>CCW</option><option value="CW" ${r.direction==='CW'?'selected':''}>CW</option></select><input type="number" step="0.5" value="${r.depth}" onchange="profiles['${escAttr(l)}'].depth=parseFloat(this.value)||0"><input type="number" step="0.5" value="${r.pass_depth}" onchange="profiles['${escAttr(l)}'].pass_depth=parseFloat(this.value)||1"></div></div>`;}; newBox.innerHTML=allLayers.filter(l=>newLayersSet.has(l)).map(card).join(''); savedBox.innerHTML=allLayers.filter(l=>!newLayersSet.has(l)).map(card).join(''); savedBox.classList.toggle('hidden-box',!savedExpanded); document.getElementById('toggleSavedBtn').textContent=`${savedExpanded?'Скрыть':'Показать'} сохранённые слои`; }
function toggleSavedLayers(){ savedExpanded=!savedExpanded; renderLayers(); }
async function saveLayers(){ const data=await (await fetch('/api/layers',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({profiles})})).json(); newLayersSet.clear(); renderLayers(); document.getElementById('status').textContent=data.message||'Сохранено'; }
function renderSheetSelect(focusId){ const sel=document.getElementById('sheetSelect'); sel.innerHTML=sheets.map(s=>`<option value="${escAttr(s.id)}">Лист ${s.sheet_idx} (${s.thickness}мм, ${s.fill_pct}%)</option>`).join(''); if(focusId&&sheets.some(s=>s.id===focusId))sel.value=focusId; sel.onchange=()=>{currentSheet=sheets.find(s=>s.id===sel.value)||sheets[0]||null;selectedPartUids.clear();hoverNode=null;hoverNodePartUid='';renderOrderList();draw();}; currentSheet=sheets.find(s=>s.id===sel.value)||sheets[0]||null; renderOrderList(); }
function renderOrderList(){ const ord=currentSheet?(orderMap[currentSheet.id]||[]):[]; document.getElementById('orderList').innerHTML=ord.map((u,i)=>`<div class="order-item"><span>FK#${i+1}. ${escAttr(u)}</span><button style="width:auto;padding:2px 6px;" onclick="removeOrder('${escAttr(u)}')">×</button></div>`).join(''); }
function removeOrder (u){ if(!currentSheet)return; orderMap[currentSheet.id]=(orderMap[currentSheet.id]||[]).filter(x=>x!==u); selectedPartUids.delete(u); delete entryMap[u]; if(hoverNodePartUid===u){hoverNode=null;hoverNodePartUid='';} renderOrderList(); draw(); }
function autoFillRemaining(){ if(!currentSheet)return; const ord=orderMap[currentSheet.id]||[]; (currentSheet.parts||[]).forEach(p=>{if(!ord.includes(p.uid))ord.push(p.uid);}); orderMap[currentSheet.id]=ord; renderOrderList(); draw(); }
function clearOrder(){ if(!currentSheet)return; orderMap[currentSheet.id]=[]; entryMap={}; selectedPartUids.clear(); hoverNode=null; hoverNodePartUid=''; renderOrderList(); draw(); }
async function reloadSheets(compact,stepVariant){ if(stepVariant)compactVariant=(compactVariant+1)%8; const p=new URLSearchParams({sheet_w:document.getElementById('sheetW').value||'1830',sheet_h:document.getElementById('sheetH').value||'2750',cutter_d:document.getElementById('cutterD').value||'4',part_gap:document.getElementById('partGap').value||'4',margin:document.getElementById('margin').value||'10',use_remnants:document.getElementById('useRemnants').checked?'1':'0',allow_rotate:document.getElementById('grainLockY').checked?'0':'1',compact:compact?'1':'0',variant:String(compactVariant)}); const data=await (await fetch('/api/sheets?'+p.toString())).json(); sheets=data.sheets||[]; allLayers=data.layers||[]; newLayersSet=new Set(data.new_layers||[]); profiles=data.profiles||{}; scrapItems=data.scrap||[]; document.getElementById('remnantsInfo').textContent=`Остатков в базе: ${(data.remnants||[]).length}`; renderLayers(); renderScrapList(); renderSheetSelect(currentSheet?.id); draw(); }
async function saveCurrentRemnant(){ if(!currentSheet)return; const data=await (await fetch('/api/remnants/save_from_sheet',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:currentSheet.id,margin:parseFloat(document.getElementById('margin').value)||10})})).json(); document.getElementById('remnantsInfo').textContent=data.message||'Готово'; }
async function exportNC(){ if(!currentSheet)return; const data=await (await fetch('/api/export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:currentSheet.id,order:orderMap[currentSheet.id]||[],entry_points:entryMap,cutter_d:parseFloat(document.getElementById('cutterD').value)||4,origin:document.getElementById('originSelect').value||'BL',profiles,label_cols:3,label_logo:document.getElementById('labelLogo').checked,label_edges:document.getElementById('labelEdges').checked})})).json(); document.getElementById('status').textContent=data.message||'Готово'; }

function getCanvasTransform(){
  const sw=currentSheet.sheet_w||1830, sh=currentSheet.sheet_h||2750;
  const scale=Math.min((canvas.width-72)/sw,(canvas.height-72)/sh);
  const ox=(canvas.width-sw*scale)/2, oy=(canvas.height-sh*scale)/2;
  return {sw,sh,scale,ox,oy};
}
function eventToWorld(e){
  const r=canvas.getBoundingClientRect(), {sh,scale,ox,oy}=getCanvasTransform();
  const wx=((e.clientX-r.left)*(canvas.width/Math.max(1,r.width))-ox)/scale;
  const wy=sh-((e.clientY-r.top)*(canvas.height/Math.max(1,r.height))-oy)/scale;
  return {wx,wy,scale};
}
function isFkLayerName(layer){
  const u=String(layer||'').trim().toUpperCase().replace(/^B_/,'');
  return /^FK_\d+/.test(u)||u==='CONTOUR'||u==='OUTER'||u==='CUT';
}
function collectPartNodes(part){
  const nodes=[];
  (part.contours||[]).forEach(c=>{
    const lay=String(c.layer||''), isFk=isFkLayerName(lay);
    (c.points||[]).forEach((pt,idx)=>{
      if(Array.isArray(pt)&&pt.length>=2){
        const x=Number(pt[0]), y=Number(pt[1]);
        if(Number.isFinite(x)&&Number.isFinite(y)) nodes.push({x,y,layer:lay,idx,isFk});
      }
    });
  });
  if(!nodes.length){
    const x=Number(part.x||0), y=Number(part.y||0), w=Number(part.w||0), h=Number(part.h||0);
    nodes.push(
      {x,y,layer:'FK_BOX',idx:0,isFk:true},
      {x:x+w,y,layer:'FK_BOX',idx:1,isFk:true},
      {x:x+w,y:y+h,layer:'FK_BOX',idx:2,isFk:true},
      {x,y:y+h,layer:'FK_BOX',idx:3,isFk:true}
    );
  }
  return nodes;
}
function findNearestPartNode(part,wx,wy,maxDistMm){
  const nodes=collectPartNodes(part);
  let best=null;
  for(const n of nodes){
    const d=Math.hypot(n.x-wx,n.y-wy);
    const score=d-(n.isFk?0.5:0);
    if(d<=maxDistMm&&(!best||score<best.score)) best={...n,dist:d,score};
  }
  return best;
}
function draw(){
  ctx.clearRect(0,0,canvas.width,canvas.height);
  if(!currentSheet)return;
  const {sw,sh,scale,ox,oy}=getCanvasTransform();
  ctx.fillStyle='#fff'; ctx.fillRect(ox,oy,sw*scale,sh*scale);
  ctx.strokeStyle='#111827'; ctx.lineWidth=2; ctx.strokeRect(ox,oy,sw*scale,sh*scale);

  const parts=currentSheet.parts||[];
  for(const u of Array.from(selectedPartUids)){ if(!parts.some(p=>p.uid===u)) selectedPartUids.delete(u); }
  const ord=orderMap[currentSheet.id]||[], scrapKeys=new Set(scrapItems.map(x=>x.key));
  let selectedPart=null;

  parts.forEach(p=>{
    const x=ox+p.x*scale, y=oy+(sh-p.y-p.h)*scale, w=p.w*scale, h=p.h*scale;
    const isScrap=scrapKeys.has(`${currentSheet.id}::${p.uid}`);
    const isCut=cutSheetIds.has(currentSheet.id)||cutPartKeys.has(`${currentSheet.id}::${p.uid}`);
    const isSelected=selectedPartUids.has(p.uid);
    if(isSelected) selectedPart=p;

    ctx.fillStyle=isScrap?'rgba(220,38,38,0.28)':isCut?'rgba(15,118,110,0.18)':isSelected?'rgba(37,99,235,0.22)':'rgba(37,99,235,0.08)';
    ctx.fillRect(x,y,w,h);
    ctx.strokeStyle=isScrap?'#dc2626':isSelected?'#2563eb':(p.uid===hoverPartUid?'#0284c7':'#1d4ed8');
    ctx.lineWidth=isSelected?3.5:1.5;
    ctx.strokeRect(x,y,w,h);

    (p.contours||[]).forEach(c=>{
      const pts=c.points||[]; if(pts.length<2)return;
      const isFk=isFkLayerName(c.layer);
      ctx.beginPath();
      pts.forEach((pt,i)=>{const cx=ox+pt[0]*scale,cy=oy+(sh-pt[1])*scale;i?ctx.lineTo(cx,cy):ctx.moveTo(cx,cy);});
      ctx.closePath();
      ctx.strokeStyle=isSelected?(isFk?'#1d4ed8':'#ea580c'):(isFk?'#111827':'#d97706');
      ctx.lineWidth=isSelected&&isFk?2.8:1.2;
      ctx.stroke();
    });

    const seq=ord.indexOf(p.uid);
    ctx.fillStyle=isSelected?'#1e3a8a':'#111827';
    ctx.font='bold 12px Arial';
    ctx.fillText(`${seq>=0?'FK#'+(seq+1)+' ':''}${p.label}`,x+4,y+15);

    const ep=entryMap[p.uid];
    if(ep){
      const ex=ox+ep.x*scale, ey=oy+(sh-ep.y)*scale;
      ctx.fillStyle='#dc2626'; ctx.beginPath(); ctx.arc(ex,ey,7,0,Math.PI*2); ctx.fill();
      ctx.strokeStyle='#fff'; ctx.lineWidth=1.8; ctx.stroke();
    }
  });

  
  }
}
canvas.addEventListener('mousemove',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);
  const nextHoverUid=hit?hit.uid:'';
  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

  // Без Shift ищем ближайший узел FK среди уже выделенных деталей (в приоритете та, над которой курсор)
  let nextNode=null, nextNodePartUid='';
  if(hit&&selectedPartUids.has(hit.uid)){
    const n=findNearestPartNode(hit,wx,wy,snapRadiusMm);
    if(n){nextNode=n;nextNodePartUid=hit.uid;}
  }
  if(!nextNode){
    let best=null, bestUid='';
    for(const p of parts){
      if(!selectedPartUids.has(p.uid))continue;
      const n=findNearestPartNode(p,wx,wy,snapRadiusMm);
      if(n&&(!best||n.score<best.score)){best=n;bestUid=p.uid;}
    }
    nextNode=best;
    nextNodePartUid=bestUid;
  }

  const changed=nextHoverUid!==hoverPartUid||nextNodePartUid!==hoverNodePartUid||((nextNode?.x)!==(hoverNode?.x)||(nextNode?.y)!==(hoverNode?.y));
  hoverPartUid=nextHoverUid;
  hoverNode=nextNode;
  hoverNodePartUid=nextNodePartUid;
  if(changed) draw();
});

canvas.addEventListener('mouseleave',()=>{hoverPartUid='';hoverNode=null;hoverNodePartUid='';draw();});

canvas.addEventListener('click',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);

  if(scrapMode&&hit){toggleScrapPart(currentSheet,hit);return;}
  if(cutMode&&hit){
    const k=`${currentSheet.id}::${hit.uid}`;
    cutPartKeys.has(k)?cutPartKeys.delete(k):cutPartKeys.add(k);
    renderCutLists();draw();return;
  }

  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

  // 1. Клик по подсвеченному узлу FK уже выделенной детали (без Shift) — ставит точку врезки, деталь остаётся выделенной
  if(hoverNode&&hoverNodePartUid&&selectedPartUids.has(hoverNodePartUid)){
    entryMap[hoverNodePartUid]={x:hoverNode.x,y:hoverNode.y};
    draw();return;
  }

  // 2. Клик по пустому месту — ничего не сбрасываем
  if(!hit)return;

  // 3. Повторный клик по уже выделенной детали (вне узла) — снимает выделение, убирает из FK# и удаляет точку врезки
  if(selectedPartUids.has(hit.uid)){
    selectedPartUids.delete(hit.uid);
    delete entryMap[hit.uid];
    const ord=orderMap[currentSheet.id]||[];
    const idx=ord.indexOf(hit.uid);
    if(idx!==-1){
      ord.splice(idx,1);
      orderMap[currentSheet.id]=ord;
      renderOrderList();
    }
    if(hoverNodePartUid===hit.uid){hoverNode=null;hoverNodePartUid='';}
    draw();return;
  }

  // 4. Клик по новой детали — выделяет её (оставляя прежние выделенными) и добавляет в порядок FK#
  selectedPartUids.add(hit.uid);
  const ord=orderMap[currentSheet.id]||[];
  if(!ord.includes(hit.uid)){
    ord.push(hit.uid);
    orderMap[currentSheet.id]=ord;
    renderOrderList();
  }
  const n=findNearestPartNode(hit,wx,wy,snapRadiusMm);
  hoverNode=n;
  hoverNodePartUid=n?hit.uid:'';
  draw();
});
canvas.addEventListener('mouseleave',()=>{hoverPartUid='';hoverNode=null;draw();});
canvas.addEventListener('mousemove',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);
  const nextHoverUid=hit?hit.uid:'';
  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

  // Без Shift ищем ближайший узел FK среди уже выделенных деталей (в приоритете та, над которой курсор)
  let nextNode=null, nextNodePartUid='';
  if(hit&&selectedPartUids.has(hit.uid)){
    const n=findNearestPartNode(hit,wx,wy,snapRadiusMm);
    if(n){nextNode=n;nextNodePartUid=hit.uid;}
  }
  if(!nextNode){
    let best=null, bestUid='';
    for(const p of parts){
      if(!selectedPartUids.has(p.uid))continue;
      const n=findNearestPartNode(p,wx,wy,snapRadiusMm);
      if(n&&(!best||n.score<best.score)){best=n;bestUid=p.uid;}
    }
    nextNode=best;
    nextNodePartUid=bestUid;
  }

  const changed=nextHoverUid!==hoverPartUid||nextNodePartUid!==hoverNodePartUid||((nextNode?.x)!==(hoverNode?.x)||(nextNode?.y)!==(hoverNode?.y));
  hoverPartUid=nextHoverUid;
  hoverNode=nextNode;
  hoverNodePartUid=nextNodePartUid;
  if(changed) draw();
});

canvas.addEventListener('mouseleave',()=>{hoverPartUid='';hoverNode=null;hoverNodePartUid='';draw();});

canvas.addEventListener('click',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);

  if(scrapMode&&hit){toggleScrapPart(currentSheet,hit);return;}
  if(cutMode&&hit){
    const k=`${currentSheet.id}::${hit.uid}`;
    cutPartKeys.has(k)?cutPartKeys.delete(k):cutPartKeys.add(k);
    renderCutLists();draw();return;
  }

  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

  // 1. Клик по подсвеченному узлу FK уже выделенной детали (без Shift) — ставит точку врезки, деталь остаётся выделенной
  if(hoverNode&&hoverNodePartUid&&selectedPartUids.has(hoverNodePartUid)){
    entryMap[hoverNodePartUid]={x:hoverNode.x,y:hoverNode.y};
    draw();return;
  }

  // 2. Клик по пустому месту — ничего не сбрасываем
  if(!hit)return;

  // 3. Повторный клик по уже выделенной детали (вне узла) — снимает выделение, убирает из FK# и удаляет точку врезки
  if(selectedPartUids.has(hit.uid)){
    selectedPartUids.delete(hit.uid);
    delete entryMap[hit.uid];
    const ord=orderMap[currentSheet.id]||[];
    const idx=ord.indexOf(hit.uid);
    if(idx!==-1){
      ord.splice(idx,1);
      orderMap[currentSheet.id]=ord;
      renderOrderList();
    }
    if(hoverNodePartUid===hit.uid){hoverNode=null;hoverNodePartUid='';}
    draw();return;
  }

  // 4. Клик по новой детали — выделяет её (оставляя прежние выделенными) и добавляет в порядок FK#
  selectedPartUids.add(hit.uid);
  const ord=orderMap[currentSheet.id]||[];
  if(!ord.includes(hit.uid)){
    ord.push(hit.uid);
    orderMap[currentSheet.id]=ord;
    renderOrderList();
  }
  const n=findNearestPartNode(hit,wx,wy,snapRadiusMm);
  hoverNode=n;
  hoverNodePartUid=n?hit.uid:'';
  draw();
});
syncGapWithCutter(); reloadSheets(true,false);
</script>
</body>
</html>
"""


# ==============================================================================
# БЛОК 7. ТОНКИЙ АДАПТЕР FLASK API И ЗАПУСК
# ==============================================================================
@app.get("/")
def index():
    return HTML_PAGE


@app.get("/api/sheets")
def api_sheets():
    cutter_d = float(request.args.get("cutter_d", DEFAULT_CUTTER_D))
    cfg = NestingConfigDTO(
        sheet_w=float(request.args.get("sheet_w", DEFAULT_SHEET_W)),
        sheet_h=float(request.args.get("sheet_h", DEFAULT_SHEET_H)),
        cutter_d=cutter_d,
        part_gap=float(request.args.get("part_gap", cutter_d)),
        margin=float(request.args.get("margin", DEFAULT_MARGIN)),
        allow_rotate=request.args.get("allow_rotate", "1") == "1",
        use_remnants=request.args.get("use_remnants", "1") == "1",
        compact=request.args.get("compact", "1") == "1",
        variant=int(request.args.get("variant", "0")),
    )
    remnants = _load_json(REMNANTS_FILE, list) if cfg.use_remnants else []
    sheets, all_layers, new_layers, saved_layers, profiles = build_sheets_dto(cfg, remnants, load_layer_profiles())
    STATE.update_nesting(sheets, all_layers, new_layers, saved_layers, profiles, cfg.cutter_d, cfg.part_gap, cfg.variant)
    return jsonify({"sheets": [s.to_dict() for s in sheets], "layers": all_layers, "new_layers": new_layers, "saved_layers": saved_layers, "profiles": profiles, "remnants": _load_json(REMNANTS_FILE, list), "scrap": _load_json(SCRAP_FILE, list)})


@app.post("/api/scrap")
def api_scrap_save():
    items = (request.get_json(force=True) or {}).get("items") or []
    _save_json(SCRAP_FILE, items)
    return jsonify({"ok": True, "total": len(items)})


@app.post("/api/scrap/repack")
def api_scrap_repack():
    payload = request.get_json(force=True) or {}
    items = payload.get("items") or []
    cut_sheet_ids = {str(x) for x in (payload.get("cut_sheet_ids") or [])}
    cut_part_keys = {str(x) for x in (payload.get("cut_part_keys") or [])}
    if not items and not cut_sheet_ids and not cut_part_keys:
        return jsonify({"message": "Нет выбранных деталей для перераскроя"}), 400
    cfg = NestingConfigDTO(float(payload.get("sheet_w", DEFAULT_SHEET_W)), float(payload.get("sheet_h", DEFAULT_SHEET_H)), float(payload.get("cutter_d", DEFAULT_CUTTER_D)), float(payload.get("part_gap", DEFAULT_PART_GAP)), float(payload.get("margin", DEFAULT_MARGIN)), bool(payload.get("allow_rotate", True)), bool(payload.get("use_remnants", True)), True, 0)
    all_remnants = _load_json(REMNANTS_FILE, list) if cfg.use_remnants else []
    current_dicts = STATE.snapshot_dicts()
    scrap_th = {str(it.get("thickness") or "unknown") for it in items}
    kept_sheets: List[dict] = []
    pool_by_th: Dict[str, List[dict]] = defaultdict(list)
    excluded_parts = 0
    for s in current_dicts:
        th = str(s.get("thickness") or "unknown")
        if s["id"] in cut_sheet_ids:
            kept_sheets.append({**s, "cut_done": True})
        elif th in scrap_th:
            kept_parts = []
            for p in (s.get("parts") or []):
                if f"{s['id']}::{p.get('uid')}" in cut_part_keys:
                    kept_parts.append(p)
                    excluded_parts += 1
                else:
                    pool_by_th[th].append(p)
            if kept_parts:
                kept_sheets.append({**s, "parts": kept_parts})
        else:
            kept_sheets.append(s)
    for it in items:
        if str(it.get("key") or "") not in cut_part_keys:
            pool_by_th[str(it.get("thickness") or "unknown")].append(it)
    stamp = int(time.time())
    existing_idx = defaultdict(int)
    for s in kept_sheets:
        existing_idx[str(s.get("thickness") or "unknown")] = max(existing_idx[str(s.get("thickness") or "unknown")], int(s.get("sheet_idx") or 0))
    repacked_dtos: List[SheetDTO] = []
    for th in sorted(pool_by_th.keys()):
        tpls = [part_dict_to_template(it, th) for it in pool_by_th[th]]
        packed = pack_sheets_with_remnants(tpls, cfg, [r for r in all_remnants if str(r.get("thickness", "")) == th])
        for idx, (sw, sh, is_rem, rem_id, parts) in enumerate(packed, start=1):
            num = existing_idx[th] + idx
            fill_pct = round(100.0 * sum(p.w * p.h for p in parts) / max(1.0, sw * sh), 1)
            max_y = max((p.y + p.h for p in parts), default=0.0)
            repacked_dtos.append(SheetDTO(f"{th}mm_repack_{stamp}_{num}", th, num, sw, sh, fill_pct, max(0.0, round(sh - max_y - cfg.margin, 1)), is_rem, rem_id, True, False, cfg.cutter_d, cfg.part_gap, not cfg.allow_rotate, tuple(parts)))
    final_dtos = [_dto_from_sheet_dict(s) for s in kept_sheets] + repacked_dtos
    STATE.set_sheets(final_dtos)
    _save_json(SCRAP_FILE, [])
    focus_id = repacked_dtos[0].id if repacked_dtos else (final_dtos[0].id if final_dtos else None)
    return jsonify({"message": f"Перераскрой: {len(repacked_dtos)} лист(а/ов), исключено деталей: {excluded_parts}.", "sheets": [s.to_dict() for s in final_dtos], "focus_sheet_id": focus_id})


@app.post("/api/remnants/save_from_sheet")
def api_save_remnant():
    payload = request.get_json(force=True) or {}
    sheet = STATE.get_sheet(payload.get("sheet_id"))
    if not sheet:
        return jsonify({"message": "Лист не найден"}), 404
    margin = float(payload.get("margin", DEFAULT_MARGIN))
    max_y = max((p.y + p.h for p in sheet.parts), default=0.0)
    rem_h = round(sheet.sheet_h - max_y - margin, 1)
    if rem_h < 100.0:
        return jsonify({"message": f"Свободная высота сверху всего {rem_h:.0f} мм."}), 400
    remnants = _load_json(REMNANTS_FILE, list)
    remnants.append({"id": f"rem_{sheet.thickness}mm_{int(time.time())}", "thickness": sheet.thickness, "w": round(sheet.sheet_w, 1), "h": rem_h})
    _save_json(REMNANTS_FILE, remnants)
    return jsonify({"message": f"Сохранён остаток {int(round(sheet.sheet_w))}×{int(round(rem_h))} мм", "total": len(remnants)})


@app.post("/api/layers")
def api_layers():
    profiles = load_layer_profiles()
    for k, v in ((request.get_json(force=True) or {}).get("profiles") or {}).items():
        profiles[k.upper()] = normalize_rule(v)
    save_layer_profiles(profiles)
    return jsonify({"message": f"Сохранено слоёв: {len(profiles)}"})


@app.get("/api/files")
def api_files():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    return jsonify({"labels": sorted([p.name for p in OUT_DIR.glob("labels_*.png")], reverse=True), "gcode": sorted([p.name for p in OUT_DIR.glob("*.nc")], reverse=True)})


@app.get("/api/label/<filename>")
def api_label(filename: str):
    path = (OUT_DIR / Path(filename).name).resolve()
    if not path.exists() or path.parent != OUT_DIR.resolve():
        return "Not found", 404
    return send_file(str(path), mimetype="image/png", as_attachment=(request.args.get("download") == "1"))


def _load_label_job_context(sheet_id: str, selected_uids=None) -> Optional[LabelJobDTO]:
    safe_id = Path(sheet_id).name
    meta_path = OUT_DIR / f"labels_meta_{safe_id}.json"
    sheet = STATE.get_sheet(safe_id)
    order: List[str] = []
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("sheet"):
                sheet = _dto_from_sheet_dict(meta["sheet"])
            order = [str(u) for u in (meta.get("order") or [])]
        except Exception:
            pass
    if not sheet:
        return None
    if not order and ORDER_FILE.exists():
        try:
            order = [str(u) for u in (json.loads(ORDER_FILE.read_text(encoding="utf-8")).get("order") or [])]
        except Exception:
            order = []
    ordered_parts = resolve_ordered_parts(sheet, order, None)
    return LabelJobDTO(sheet=sheet, ordered_parts=ordered_parts, config=load_thermal_settings(), selected_uids=selected_uids)


@app.get("/api/labels/meta/<sheet_id>")
def api_label_meta(sheet_id: str):
    job = _load_label_job_context(sheet_id)
    if not job:
        return jsonify({"message": "Метаданные не найдены"}), 404
    return jsonify({"sheet": job.sheet.to_dict(), "ordered_parts": [p.to_dict() for p in job.ordered_parts]})


@app.post("/api/labels/rebuild")
def api_labels_rebuild():
    payload = request.get_json(force=True) or {}
    filename = Path(payload.get("filename", "")).name
    m = re.match(r"^labels_(?:bw|thermal)_(.+)\.png$", filename)
    if not m:
        return jsonify({"message": "Некорректное имя файла бирок"}), 400
    sheet_id = m.group(1)
    job = _load_label_job_context(sheet_id, payload.get("part_uids"))
    if not job:
        return jsonify({"message": "Нет данных листа для пересборки бирок"}), 404
    cfg = {**job.config, "label_w_mm": float(payload.get("thermal_w", 75.0)), "label_h_mm": float(payload.get("thermal_h", 120.0)), "dpi": int(payload.get("thermal_dpi", 203)), "show_logo": bool(payload.get("show_logo", True)), "show_edges": bool(payload.get("show_edges", True)), "layout_mode": str(payload.get("layout_mode", "two_up")), "rotate": 0}
    job = LabelJobDTO(job.sheet, job.ordered_parts, cfg, job.selected_uids)
    if str(payload.get("mode", "thermal")) == "thermal":
        out_name = f"labels_thermal_{sheet_id}.png"
        export_thermal_labels_png(job, OUT_DIR / out_name)
    else:
        out_name = f"labels_bw_{sheet_id}.png"
        export_labels_bw_png(job, OUT_DIR / out_name, cols=int(payload.get("cols", 3)))
    return jsonify({"message": "Бирки пересобраны", "filename": out_name})


@app.get("/api/printers")
def api_printers():
    return jsonify({"printers": list_windows_printers(), "settings": load_thermal_settings()})


@app.post("/api/printers/settings")
def api_printers_save():
    cfg = save_thermal_settings(request.get_json(force=True) or {})
    return jsonify({"ok": True, "settings": cfg, "message": "Настройки Xprinter сохранены"})


@app.post("/api/labels/print_thermal")
def api_print_thermal():
    payload = request.get_json(force=True) or {}
    cfg = save_thermal_settings(payload.get("settings") or {})
    printer_name = str(cfg.get("printer_name") or "").strip()
    if not printer_name:
        return jsonify({"message": "Выберите принтер Xprinter 420B"}), 400
    job = _load_label_job_context(str(payload.get("sheet_id") or ""), payload.get("part_uids"))
    if not job:
        return jsonify({"message": "Лист не найден"}), 404
    parts = resolve_ordered_parts(job.sheet, [p.uid for p in job.ordered_parts], job.selected_uids)
    if not parts:
        return jsonify({"message": "Нет выбранных бирок"}), 400
    indexed = list(enumerate(parts, start=1))
    layout_mode = str(cfg.get("layout_mode", "two_up"))
    raw_batch = b"".join(image_to_tspl_bitmap(render_two_up_thermal_image(job.sheet, indexed[i:i + 2], cfg), cfg) for i in range(0, len(indexed), 2)) if layout_mode == "two_up" else b"".join(image_to_tspl_bitmap(render_single_thermal_image(job.sheet, p, idx, cfg), cfg) for idx, p in indexed)
    try:
        send_raw_to_windows_printer(printer_name, raw_batch)
    except Exception as exc:
        return jsonify({"message": f"Ошибка печати: {exc}"}), 500
    return jsonify({"message": f"Отправлено на {printer_name}: {len(indexed)} бирок"})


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
    dest = target / "NC_OUT"
    dest.mkdir(parents=True, exist_ok=True)
    files = sorted(OUT_DIR.glob("*.nc")) if payload.get("all_files") else ([OUT_DIR / Path(payload.get("filename", "")).name] if (OUT_DIR / Path(payload.get("filename", "")).name).exists() else [])
    if not files:
        return jsonify({"message": "Нет .nc файлов"}), 404
    copied = [shutil.copy2(str(f), str(dest / f.name)) and f.name for f in files]
    return jsonify({"message": f"Отправлено на {dest}: {', '.join(copied)}"})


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
    sheet = STATE.get_sheet(payload.get("sheet_id"))
    if not sheet:
        return jsonify({"message": "Лист не найден"}), 404
    order = [str(u) for u in (payload.get("order") or [])]
    entry_points = {str(k): (float(v["x"]), float(v["y"])) for k, v in (payload.get("entry_points") or {}).items() if isinstance(v, dict) and "x" in v and "y" in v}
    origin = str(payload.get("origin", "BL")).upper()
    if origin not in ("BL", "BR", "TL", "TR"):
        origin = "BL"
    profiles = load_layer_profiles()
    for k, v in (payload.get("profiles") or {}).items():
        profiles[k.upper()] = normalize_rule(v)
    save_layer_profiles(profiles)

    ordered_parts = resolve_ordered_parts(sheet, order, None)
    job = GCodeJobDTO(sheet, ordered_parts, tuple(order), entry_points, float(payload.get("cutter_d", DEFAULT_CUTTER_D)), origin, profiles)
    gcode_res = generate_gcode_service(job)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    _save_json(ORDER_FILE, {"sheet_id": sheet.id, "order": order, "entry_points": {k: {"x": v[0], "y": v[1]} for k, v in entry_points.items()}, "origin": origin})
    (OUT_DIR / gcode_res.filename).write_text("\n".join(gcode_res.lines) + "\n", encoding="ascii")

    doc = ezdxf.new("R2000")
    msp = doc.modelspace()
    sw, sh = sheet.sheet_w, sheet.sheet_h
    s0, s1 = apply_origin(0.0, 0.0, sw, sh, origin), apply_origin(sw, sh, sw, sh, origin)
    msp.add_lwpolyline([s0, (s1[0], s0[1]), s1, (s0[0], s1[1])], close=True, dxfattribs={"layer": "SHEET"})
    for idx, p in enumerate(ordered_parts, start=1):
        for lay, pts in p.contours:
            msp.add_lwpolyline([apply_origin(x, y, sw, sh, origin) for x, y in pts], close=True, dxfattribs={"layer": lay})
        for lay, hx, hy, hr in p.holes:
            msp.add_circle(apply_origin(hx, hy, sw, sh, origin), hr, dxfattribs={"layer": lay})
        msp.add_text(f"{idx}:{p.label}", dxfattribs={"height": 25.0, "insert": apply_origin(p.x + 15.0, p.y + 15.0, sw, sh, origin)})
    dxf_path = OUT_DIR / f"nested_{sheet.id}.dxf"
    doc.saveas(str(dxf_path))

    labels_path = OUT_DIR / f"labels_bw_{sheet.id}.png"
    _save_json(OUT_DIR / f"labels_meta_{sheet.id}.json", {"sheet": sheet.to_dict(), "ordered_parts": [p.to_dict() for p in ordered_parts], "order": order})
    label_job = LabelJobDTO(sheet, ordered_parts, {**load_thermal_settings(), "show_logo": bool(payload.get("label_logo", True)), "show_edges": bool(payload.get("label_edges", True))})
    export_labels_bw_png(label_job, labels_path, cols=int(payload.get("label_cols", 3)))

    warn_txt = f" (предупреждений: {len(gcode_res.warnings)})" if gcode_res.warnings else ""
    return jsonify({"message": f"Сохранено (ноль {origin}): {gcode_res.filename}, {dxf_path.name}, {labels_path.name}{warn_txt}"})


if __name__ == "__main__":
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=5050, debug=False, use_reloader=False), daemon=True).start()
    webview.create_window("ЧПУ Раскрой — Mach2", "http://127.0.0.1:5050", width=1360, height=900)
    webview.start()
