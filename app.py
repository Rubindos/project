# ==============================================================================
# БЛОК 0. КОНТРАКТЫ ДАННЫХ (DTO) — ЕДИНЫЙ ЯЗЫК МЕЖДУ МОДУЛЯМИ
# ==============================================================================
from __future__ import annotations

import ctypes
import json
import math
import os
import random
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
LABELS_DIR = OUT_DIR / "labels"
GCODE_DIR = OUT_DIR / "gcode"
ORDER_FILE = OUT_DIR / "cut_order.json"
LAYER_PROFILES_FILE = OUT_DIR / "layer_profiles.json"
REMNANTS_FILE = OUT_DIR / "remnants.json"
SCRAP_FILE = OUT_DIR / "scrap_queue.json"
PRINTER_SETTINGS_FILE = OUT_DIR / "printer_settings.json"
DXF_FOLDER_FILE = OUT_DIR / "dxf_folder.json"
DXF_FILES_FILE = OUT_DIR / "dxf_files.json"


def safe_layout_name(sheet_id: str) -> str:
    name = re.sub(r"[^0-9A-Za-zА-Яа-я_.-]+", "_", str(sheet_id), flags=re.UNICODE).strip("._")
    return name or "layout"


def get_layout_output_dir(sheet_id: str) -> Path:
    layout_dir = OUT_DIR / safe_layout_name(sheet_id)
    (layout_dir / "Бирки").mkdir(parents=True, exist_ok=True)
    (layout_dir / "G-код").mkdir(parents=True, exist_ok=True)
    return layout_dir


def load_dxf_folder() -> Path:
    global DXF_IN_DIR
    data = _load_json(DXF_FOLDER_FILE, dict)
    folder = Path(str(data.get("folder", ""))).expanduser()
    if folder.is_absolute() and folder.is_dir():
        DXF_IN_DIR = folder
    elif DXF_IN_DIR.exists():
        DXF_IN_DIR.mkdir(parents=True, exist_ok=True)
    else:
        DXF_IN_DIR.mkdir(parents=True, exist_ok=True)
    return DXF_IN_DIR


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
        strategy = "contour_in" if u_clean.startswith("Z_") else "pocket_offset"
        return {**DEFAULT_LAYER_RULE, "strategy": strategy, "depth": depth, "pass_depth": min(3.0, depth) if depth > 0 else 3.0}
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
            elif is_groove_layer(u_layer) or (not is_contour_layer(u_layer) and not is_edge_layer(u_layer)):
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
    return f"{th}_{tag}{sheet.sheet_idx}.cnc"


class MaxRectsSheet:
    def __init__(self, width: float, height: float, gap: float, heuristic: str = "STRIP_Y", is_remnant: bool = False, remnant_id: str = "", orig_w: float = 0.0, orig_h: float = 0.0):
        self.width, self.height, self.gap, self.heuristic = width, height, gap, heuristic
        self.is_remnant, self.remnant_id, self.orig_w, self.orig_h = is_remnant, remnant_id, orig_w, orig_h
        self.free_rects: List[Tuple[float, float, float, float]] = [(0.0, 0.0, width, height)]
        self.placed: List[Tuple[PartTemplate, str, int, float, float, float, float]] = []
        self.used_right = 0.0

    def _current_max_x(self) -> float:
        return self.used_right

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
                    if self.heuristic == "STRIP_Y":
                        score = (new_right, fx, fy, sh_s)
                    elif self.heuristic == "LEFT_BL":
                        score = (fx, fy, sh_s, lo_s)
                    elif self.heuristic == "BSSF_X":
                        score = (sh_s, lo_s, area_fit, fx, fy)
                    else:
                        score = (area_fit, sh_s, lo_s, fx, fy)
                    if best_score is None or score < best_score:
                        best_score, best_rect, best_angle = score, (fx, fy, rw, rh), angle
                        best_w, best_h = (tpl.width, tpl.height) if angle == 0 else (tpl.height, tpl.width)
        if best_rect is None:
            return False
        px, py, pw, ph = best_rect
        self._split_free_rects(px, py, pw, ph)
        self._prune_free_rects()
        self.placed.append((tpl, label, best_angle, px, py, best_w, best_h))
        self.used_right = max(self.used_right, px + best_w + self.gap)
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
    instance_orders = [sorted(base_instances, key=key_fn, reverse=True) for key_fn in sort_keys]
    if cfg.compact and cfg.variant > 0 and base_instances:
        rng = random.Random(cfg.variant)
        for _ in range(2):
            randomized = list(base_instances)
            rng.shuffle(randomized)
            instance_orders.append(randomized)
    for ordered in instance_orders:
        for h_name in heuristics:
            packed, unplaced = _run_maxrects_packing(ordered, cfg, h_name, remnants_for_th, allow_new_sheets=allow_new_sheets)
            used_bounds = []
            for sheet_w, sheet_h, _, _, parts in packed:
                used_w = max((p.x + p.w for p in parts), default=cfg.margin) - cfg.margin + max(0.0, cfg.part_gap)
                used_h = max((p.y + p.h for p in parts), default=cfg.margin) - cfg.margin + max(0.0, cfg.part_gap)
                used_bounds.append((max(0.0, used_w), max(0.0, used_h), sheet_w, sheet_h))
            used_bbox_area = sum(min(w, sw) * min(h, sh) for w, h, sw, sh in used_bounds)
            max_used_width = max((w / max(1.0, sw) for w, _, sw, _ in used_bounds), default=0.0)
            max_used_height = max((h / max(1.0, sh) for _, h, _, sh in used_bounds), default=0.0)
            total_used_width = sum(w / max(1.0, sw) for w, _, sw, _ in used_bounds)
            candidates.append(((unplaced, len(packed), max_used_width, total_used_width, used_bbox_area, max_used_height), packed))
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


def prepare_nesting_sources(saved_profiles: Dict[str, dict]):
    folder = load_dxf_folder()
    selected = _load_json(DXF_FILES_FILE, list)
    if isinstance(selected, dict):
        selected_names = {str(name) for name in selected.get("files", [])}
        selection_configured = True
    else:
        selected_names = {str(name) for name in selected} if isinstance(selected, list) and selected else set()
        selection_configured = bool(selected_names)
    all_files = sorted(folder.rglob("*.dxf"), key=lambda p: p.name.lower())
    files = [p for p in all_files if not selection_configured or p.name in selected_names]
    raw_templates = [load_part(f) for f in files]
    templates = attach_back_sides(raw_templates)
    all_layers = sorted({lay for t in raw_templates for lay in t.layers})
    new_layers = [lay for lay in all_layers if lay not in saved_profiles]
    profiles = {**{lay: default_rule_for_layer(lay) for lay in new_layers}, **saved_profiles}
    by_th: Dict[str, List[PartTemplate]] = defaultdict(list)
    for t in templates:
        by_th[t.thickness].append(t)
    return by_th, all_layers, new_layers, sorted(saved_profiles.keys()), profiles


def build_sheets_dto(cfg: NestingConfigDTO, remnants: List[dict], saved_profiles: Dict[str, dict], prepared=None):
    if prepared is None:
        prepared = prepare_nesting_sources(saved_profiles)
    by_th, all_layers, new_layers, saved_layers, profiles = prepared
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


def emit_drill(lines: List[str], hx: float, hy: float, depth: float, fz: float) -> None:
    lines.extend([f"G0 X{hx:.3f} Y{hy:.3f} Z10.000", "G0 Z2.000"])
    lines.append(f"G1 Z{-abs(depth):.3f} F{fz:.0f}")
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
    prev_z = 0.0
    for z_val in z_passes(depth, pass_depth):
        if not spiral_entry:
            lines.append(f"G1 Z{z_val:.3f} F{fz:.0f}")
        for idx, rad in enumerate(radii):
            if idx > 0:
                lines.append(f"G1 X{hx + rad:.3f} Y{hy:.3f} F{fxy:.0f}")
            for k in range(1, segs + 1):
                ang = sign_dir * 2.0 * math.pi * k / segs
                if spiral_entry and idx == 0:
                    z = prev_z + (z_val - prev_z) * (k / segs)
                    lines.append(f"G1 X{hx + rad * math.cos(ang):.3f} Y{hy + rad * math.sin(ang):.3f} Z{z:.3f} F{fxy:.0f}")
                else:
                    lines.append(f"G1 X{hx + rad * math.cos(ang):.3f} Y{hy + rad * math.sin(ang):.3f} F{fxy:.0f}")
        prev_z = z_val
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
    prev_z = 0.0
    for z in z_passes(depth, pass_depth):
        if not spiral_entry:
            lines.append(f"G1 Z{z:.3f} F{fz:.0f}")
        for loop_idx, loop in enumerate(loops):
            if spiral_entry and loop_idx == 0:
                loop_points = loop[1:] + [loop[0]]
                for point_idx, (x, y) in enumerate(loop_points, start=1):
                    ramp_z = prev_z + (z - prev_z) * (point_idx / len(loop_points))
                    lines.append(f"G1 X{x:.3f} Y{y:.3f} Z{ramp_z:.3f} F{fxy:.0f}")
                continue
            lines.append(f"G1 X{loop[0][0]:.3f} Y{loop[0][1]:.3f} F{fxy:.0f}")
            lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{fxy:.0f}" for x, y in loop[1:])
            lines.append(f"G1 X{loop[0][0]:.3f} Y{loop[0][1]:.3f} F{fxy:.0f}")
        prev_z = z
    lines.append("G0 Z10.000")


def generate_gcode_service(job: GCodeJobDTO) -> GCodeResultDTO:
    sheet, sw, sh = job.sheet, job.sheet.sheet_w, job.sheet.sheet_h
    cutter_r, origin = job.cutter_d / 2.0, job.origin
    warnings: List[str] = []
    lines = ["%", "G90", "G49", f"(SHEET {sheet.id} {sw:.1f}x{sh:.1f} ORIGIN {origin} CUTTER D={job.cutter_d:.2f})", "M3 S18000", "G0 Z10.000"]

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
                emit_drill(lines, hx, hy, rule["depth"], rule["feed_z"])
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
                    emit_drill(lines, hx, hy, rule["depth"], rule["feed_z"])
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
                prev_z = 0.0
                for z in z_passes(rule["depth"], rule["pass_depth"]):
                    if rule["spiral_entry"]:
                        contour_points = pts_final[1:] + [pts_final[0]]
                        for point_idx, (x, y) in enumerate(contour_points, start=1):
                            ramp_z = prev_z + (z - prev_z) * (point_idx / len(contour_points))
                            lines.append(f"G1 X{x:.3f} Y{y:.3f} Z{ramp_z:.3f} F{rule['feed_xy']:.0f}")
                    else:
                        lines.append(f"G1 Z{z:.3f} F{rule['feed_z']:.0f}")
                        lines.extend(f"G1 X{x:.3f} Y{y:.3f} F{rule['feed_xy']:.0f}" for x, y in pts_final[1:])
                        lines.append(f"G1 X{sx:.3f} Y{sy:.3f} F{rule['feed_xy']:.0f}")
                    prev_z = z
                lines.append("G0 Z10.000")

    _emit_contours(False)
    _emit_contours(True)
    lines.extend(["G0 Z10.000", "G0 X0.000 Y0.000", "M05", "M02", "%"])
    numbered_lines = ("%",) + tuple(f"N{number} {line}" for number, line in enumerate(lines[1:-1])) + ("%",)
    return GCodeResultDTO(make_short_nc_name(sheet), numbered_lines, tuple(warnings))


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
        sketch_scale = max(0.5, min(1.8, float(cfg.get("sketch_scale", 1.0))))
        map_w = int(w * max(0.18, min(0.58, (0.32 if not compact else 0.30) * sketch_scale)))
        _draw_sheet_sketch(draw, (x0 + pad, y0 + pad, x0 + pad + map_w, y1 - pad), sheet, target, bool(cfg.get("show_edges", True)))
        tx, max_tw = x0 + pad * 2 + map_w, max(40, x1 - (x0 + pad * 2 + map_w) - pad)
        text_scale = max(0.6, min(1.8, float(cfg.get("text_scale", 1.0))))
        f_title = _load_ttf(max(8, int(max(16, int(h * (0.11 if not compact else 0.13))) * text_scale)), True)
        f_size = _load_ttf(max(8, int(max(14, int(h * (0.085 if not compact else 0.10))) * text_scale)), True)
        f_body = _load_ttf(max(8, int(max(12, int(h * (0.072 if not compact else 0.085))) * text_scale)), False)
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
        sketch_scale = max(0.5, min(1.8, float(cfg.get("sketch_scale", 1.0))))
        sketch_h = int(h * max(0.25, min(0.68, 0.48 * sketch_scale)))
        _draw_sheet_sketch(draw, (x0 + pad * 2, y0 + pad * 2, x1 - pad * 2, y0 + pad + sketch_h), sheet, target, bool(cfg.get("show_edges", True)))
        tx, ty, max_tw = x0 + pad * 2, y0 + pad * 2 + sketch_h, max(40, w - pad * 4)
        text_scale = max(0.6, min(1.8, float(cfg.get("text_scale", 1.0))))
        f_title, f_size, f_body = _load_ttf(max(8, int(max(18, int(w * 0.085)) * text_scale)), True), _load_ttf(max(8, int(max(16, int(w * 0.068)) * text_scale)), True), _load_ttf(max(8, int(max(14, int(w * 0.058)) * text_scale)), False)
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
            logo_scale = max(0.4, min(2.0, float(cfg.get("logo_scale", 1.0))))
            lc.thumbnail((int(w * (0.24 if not compact else 0.18) * logo_scale), int(h * (0.12 if not compact else 0.22) * logo_scale)))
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
    half_h = h_px // 2
    gap = max(2, min(h_px // 2 - 4, int(round(float(cfg.get("gap_mm", 2.0)) * dpmm))))
    if len(pair) >= 1:
        _draw_one_label_on_canvas(draw, img, (0, 0, w_px, half_h - gap // 2), sheet, pair[0][1], pair[0][0], cfg, "landscape", True)
    for x in range(0, w_px, max(6, int(round(2.0 * dpmm))) * 2):
        draw.line([(x, half_h), (min(w_px, x + max(6, int(round(2.0 * dpmm)))), half_h)], fill=0, width=1)
    if len(pair) >= 2:
        _draw_one_label_on_canvas(draw, img, (0, half_h + (gap + 1) // 2, w_px, h_px), sheet, pair[1][1], pair[1][0], cfg, "landscape", True)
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
    canvas = render_thermal_labels_image(job)
    if canvas is not None:
        canvas.save(str(out_path))


def render_thermal_labels_image(job: LabelJobDTO) -> Optional[Image.Image]:
    parts = resolve_ordered_parts(job.sheet, [p.uid for p in job.ordered_parts], job.selected_uids)
    if not parts:
        return None
    cfg = job.config
    layout_mode = str(cfg.get("layout_mode", "two_up"))
    indexed = list(enumerate(parts, start=1))
    imgs = [render_two_up_thermal_image(job.sheet, indexed[i:i + 2], cfg) for i in range(0, len(indexed), 2)] if layout_mode == "two_up" else [render_single_thermal_image(job.sheet, p, idx, cfg) for idx, p in indexed]
    canvas = Image.new("1", (max(im.width for im in imgs), sum(im.height for im in imgs) + 16 * (len(imgs) - 1)), 1)
    y = 0
    for im in imgs:
        canvas.paste(im.convert("1"), (0, y))
        y += im.height + 16
    return canvas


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
NESTING_OPTIMIZER_LOCK = threading.Lock()
NESTING_OPTIMIZER = {
    "generation": 0,
    "running": False,
    "stop_requested": False,
    "iteration": 0,
    "best_iteration": 0,
    "best_score": None,
    "best": None,
    "config": None,
    "error": "",
}


def _nesting_quality(sheets: Sequence[SheetDTO], margin: float, part_gap: float) -> Tuple[float, ...]:
    widths, bbox_area = [], 0.0
    for sheet in sheets:
        used_w = max((part.x + part.w for part in sheet.parts), default=margin) - margin + max(0.0, part_gap)
        used_h = max((part.y + part.h for part in sheet.parts), default=margin) - margin + max(0.0, part_gap)
        width_ratio = max(0.0, used_w) / max(1.0, sheet.sheet_w)
        widths.append(width_ratio)
        bbox_area += max(0.0, used_w) * max(0.0, used_h)
    return (len(sheets), max(widths, default=0.0), sum(widths), bbox_area)


def _nesting_optimizer_worker(cfg: NestingConfigDTO, generation: int, remnants: List[dict]) -> None:
    try:
        saved_profiles = load_layer_profiles()
        prepared = prepare_nesting_sources(saved_profiles)
        iteration = 0
        while True:
            with NESTING_OPTIMIZER_LOCK:
                if NESTING_OPTIMIZER["generation"] != generation or NESTING_OPTIMIZER["stop_requested"]:
                    break
            iteration += 1
            run_cfg = NestingConfigDTO(
                cfg.sheet_w, cfg.sheet_h, cfg.cutter_d, cfg.part_gap, cfg.margin,
                cfg.allow_rotate, cfg.use_remnants, True, iteration,
            )
            result = build_sheets_dto(run_cfg, remnants, saved_profiles, prepared)
            sheets, all_layers, new_layers, saved_layers, profiles = result
            if not sheets:
                raise RuntimeError("Нет деталей для раскладки. Проверьте выбранные DXF-файлы.")
            score = _nesting_quality(sheets, run_cfg.margin, run_cfg.part_gap)
            with NESTING_OPTIMIZER_LOCK:
                if NESTING_OPTIMIZER["generation"] != generation or NESTING_OPTIMIZER["stop_requested"]:
                    break
                NESTING_OPTIMIZER["iteration"] = iteration
                if NESTING_OPTIMIZER["best_score"] is None or score < NESTING_OPTIMIZER["best_score"]:
                    NESTING_OPTIMIZER["best_score"] = score
                    NESTING_OPTIMIZER["best_iteration"] = iteration
                    NESTING_OPTIMIZER["best"] = result
            time.sleep(0.03)
    except Exception as exc:
        with NESTING_OPTIMIZER_LOCK:
            if NESTING_OPTIMIZER["generation"] == generation:
                NESTING_OPTIMIZER["error"] = str(exc)
    finally:
        with NESTING_OPTIMIZER_LOCK:
            if NESTING_OPTIMIZER["generation"] == generation:
                NESTING_OPTIMIZER["running"] = False


def _request_nesting_stop() -> None:
    with NESTING_OPTIMIZER_LOCK:
        if NESTING_OPTIMIZER["running"]:
            NESTING_OPTIMIZER["stop_requested"] = True


def _cancel_nesting_for_layout_refresh() -> None:
    with NESTING_OPTIMIZER_LOCK:
        NESTING_OPTIMIZER["stop_requested"] = True
        NESTING_OPTIMIZER["best"] = None
        NESTING_OPTIMIZER["best_score"] = None
        NESTING_OPTIMIZER["best_iteration"] = 0
        NESTING_OPTIMIZER["config"] = None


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
  .sheet-overview { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; margin: 6px 0; }
  .sheet-preview-card { min-width: 0; padding: 5px; background: #141922; border: 1px solid #343e50; border-radius: 5px; cursor: pointer; }
  .sheet-preview-card.active { border-color: #3b82f6; background: #1e3a5f; }
  .sheet-preview-card svg { display: block; width: 100%; height: 84px; background: #fff; border-radius: 3px; }
  .sheet-preview-label { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; font-size: 10px; margin-top: 3px; }
</style>
</head>
<body>
<div class="tabs">
  <button class="tab-btn active" onclick="openTab('nest', this)">Раскрой и слои</button>
  <button class="tab-btn" onclick="openTab('labels', this)">Бирка</button>
  <button class="tab-btn" onclick="openTab('gcode', this)">G-код (.cnc)</button>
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
    <h3>Папка DXF и файлы</h3>
    <div class="grid2">
      <button class="primary" onclick="chooseDxfFolder()">Выбрать папку DXF</button>
      <button onclick="refreshDxfFiles()">Обновить файлы</button>
    </div>
    <button onclick="openFolder('dxf')">Открыть выбранную папку DXF</button>
    <div id="dxfFolderPath" class="hint"></div>
    <div id="dxfFilesList" class="scrap-cut-list"></div>
    <div class="grid2">
      <button onclick="selectAllDxfFiles(true)">Выбрать все</button>
      <button onclick="selectAllDxfFiles(false)">Снять все</button>
    </div>
    <div class="grid2">
      <button class="primary" onclick="reloadSheets(false, false)">Обновить DXF</button>
      <button class="success" onclick="reloadSheets(true, true)">Другой вариант раскладки</button>
    </div>
    <h3>Непрерывная оптимизация</h3>
    <div class="grid2">
      <button id="nestingStartBtn" class="success" onclick="startNestingOptimization()">Старт</button>
      <button id="nestingStopBtn" class="danger" onclick="stopNestingOptimization()" disabled>Стоп</button>
    </div>
    <div id="nestingStatus" class="hint">Оптимизация выключена</div>
    <label class="hint">Текущий лист / остаток / дорезка</label>
    <select id="sheetSelect"></select>
    <div id="sheetOverview" class="sheet-overview"></div>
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
        <button onclick="clearCutQueue()">Очистить список порезанного</button>
        <div id="cutSheetsList" class="scrap-cut-list"></div>
      </div>
      <button class="success" style="margin-top:8px;" onclick="repackScrapIntoOtherSheets()">Перераскладка</button>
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
      <select id="tpLayout" onchange="scheduleLabelPreview()">
        <option value="portrait">Книжный (75×120 мм)</option>
        <option value="landscape">Альбомный (поворот на 90°)</option>
        <option value="two_up" selected>2 бирки на этикетке 75×120 мм</option>
      </select>
      <div class="grid2">
        <div><label class="hint">Ширина этикетки (мм)</label><input id="tpW" type="number" min="20" step="0.5" value="75" oninput="scheduleLabelPreview()"></div>
        <div><label class="hint">Высота этикетки (мм)</label><input id="tpH" type="number" min="20" step="0.5" value="120" oninput="scheduleLabelPreview()"></div>
        <div><label class="hint">Зазор GAP (мм)</label><input id="tpGap" type="number" step="0.5" value="2" oninput="scheduleLabelPreview()"></div>
        <div><label class="hint">DPI</label><select id="tpDpi" onchange="scheduleLabelPreview()"><option value="203" selected>203</option><option value="300">300</option></select></div>
        <div><label class="hint">Скорость</label><input id="tpSpeed" type="number" min="1" max="6" value="4"></div>
        <div><label class="hint">Плотность</label><input id="tpDensity" type="number" min="0" max="15" value="10"></div>
        <div><label class="hint">Сдвиг X</label><input id="tpOffsetX" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Сдвиг Y</label><input id="tpOffsetY" type="number" step="0.5" value="0"></div>
        <div><label class="hint">Поворот</label><select id="tpRotate" onchange="scheduleLabelPreview()"><option value="0">0°</option><option value="90">90°</option><option value="180">180°</option><option value="270">270°</option></select></div>
        <div><label class="hint">Копий</label><input id="tpCopies" type="number" min="1" value="1"></div>
      </div>
      <div><label class="hint">Размер текста: <span id="tpTextScaleValue">100%</span></label><input id="tpTextScale" type="range" min="70" max="150" step="5" value="100" oninput="updateLabelScaleValue('tpTextScale','tpTextScaleValue');scheduleLabelPreview()"></div>
      <div><label class="hint">Размер эскиза: <span id="tpSketchScaleValue">100%</span></label><input id="tpSketchScale" type="range" min="60" max="160" step="5" value="100" oninput="updateLabelScaleValue('tpSketchScale','tpSketchScaleValue');scheduleLabelPreview()"></div>
      <div><label class="hint">Размер логотипа: <span id="tpLogoScaleValue">100%</span></label><input id="tpLogoScale" type="range" min="50" max="180" step="5" value="100" oninput="updateLabelScaleValue('tpLogoScale','tpLogoScaleValue');scheduleLabelPreview()"></div>
      <div class="grid2">
        <label class="checkbox-row"><input id="labelLogo" type="checkbox" checked onchange="scheduleLabelPreview()"><span>Лого</span></label>
        <label class="checkbox-row"><input id="labelEdges" type="checkbox" checked onchange="scheduleLabelPreview()"><span>Кромка</span></label>
      </div>
      <button onclick="savePrinterSettings()">Сохранить настройки Xprinter</button>
      <button class="primary" onclick="previewThermalLabels()">Обновить предпросмотр</button>
      <button class="success" onclick="printThermalDirect(true)">Печать бирок из предпросмотра</button>
      <button onclick="openFolder('labels')">Открыть папку бирок</button>
      <div id="printerStatus" class="hint"></div>
      <div id="labelPartsList" class="part-pick-list"></div>
    </div>
    <h4>Файлы бирок (out_ui)</h4>
    <div id="labelsList"></div>
  </div>
  <div class="main">
    <div class="toolbar">
      <a id="downloadLabelLink" href="#" download style="display:none"><button type="button">Скачать PNG</button></a>
      <span id="labelPreviewSize" class="hint"></span>
    </div>
    <img id="labelPreview" class="label-preview" style="display:none">
    <div id="labelEmpty" class="hint">Выберите лист во вкладке «Раскрой и слои», затем настройте и просмотрите макет бирки.</div>
  </div>
</div>
<div id="tab-gcode" class="tab-panel">
  <div class="file-list">
    <h4>Файлы G-кода (.cnc)</h4>
    <div id="gcodeList"></div>
  </div>
  <div class="main" style="align-items:stretch; justify-content:flex-start;">
    <div class="toolbar">
      <select id="usbSelect"></select>
      <input id="usbCustomPath" type="text" placeholder="Путь к флешке (E:\\)">
      <button onclick="loadUsbDrives()">Найти флешку</button>
      <button class="success" onclick="sendToUsb(false)">Отправить на флешку</button>
      <button class="success" onclick="sendToUsb(true)">Отправить все G-коды</button>
      <button onclick="openOutFolder()">Открыть out_ui</button>
      <button onclick="openFolder('gcode')">Открыть папку G-кода</button>
      <a id="downloadNcLink" href="#" download style="display:none"><button type="button">Скачать .cnc</button></a>
    </div>
    <div id="gcodeStatus" class="hint"></div>
    <textarea id="gcodeView" class="gcode-view" readonly></textarea>
  </div>
</div>
<script>
let sheets = [], allLayers = [], newLayersSet = new Set(), savedExpanded = false, sheetSettingsHidden = false, profiles = {}, currentSheet = null;
let orderMap = {}, entryMap = {}, scrapItems = [], cutItems = [], scrapMode = false, cutMode = false, scrapPanelOpen = false, cutPanelOpen = false;
let cutSheetIds = new Set(), cutPartKeys = new Set(), currentLabelFile = '', currentGcodeFile = '', reloadTimer = null, compactVariant = 0, currentLabelMeta = null, nestingPollTimer = null, nestingBestIteration = 0, nestingPollEpoch = 0;
let selectedPartUids = new Set(), hoverNode = null, hoverNodePartUid = '', hoverPartUid = '';
const canvas = document.getElementById('c'), ctx = canvas.getContext('2d');
const escAttr = s => String(s ?? '').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;');
function toggleSheetSettings(){ sheetSettingsHidden=!sheetSettingsHidden; document.getElementById('sheetSettingsBox').classList.toggle('hidden-box',sheetSettingsHidden); document.getElementById('toggleSheetBtn').textContent=sheetSettingsHidden?'Показать параметры листа':'Скрыть параметры листа'; }
function scheduleAutoReload(){ if(reloadTimer) clearTimeout(reloadTimer); reloadTimer=setTimeout(()=>reloadSheets(true,false),250); }
function syncGapWithCutter(){ const a=document.getElementById('gapAuto').checked, g=document.getElementById('partGap'); g.disabled=a; if(a) g.value=document.getElementById('cutterD').value||'4'; }
function openTab(name,btn){ document.querySelectorAll('.tab-panel').forEach(p=>p.classList.remove('active')); document.querySelectorAll('.tab-btn').forEach(b=>b.classList.remove('active')); document.getElementById('tab-'+name).classList.add('active'); btn.classList.add('active'); if(name==='labels'){currentLabelMeta=null;renderLabelPartsList();loadLabelsList();loadPrinters();} if(name==='gcode'){loadGcodeList();loadUsbDrives();} }
function updateLabelScaleValue(inputId,labelId){ document.getElementById(labelId).textContent=`${document.getElementById(inputId).value}%`; }
let labelPreviewTimer=null, labelPreviewRequest=0;
function scheduleLabelPreview(delay=350){ if(labelPreviewTimer)clearTimeout(labelPreviewTimer); labelPreviewTimer=setTimeout(previewThermalLabels,delay); }
function readPrinterSettingsFromUI(){ return { printer_name:document.getElementById('printerSelect').value||'', layout_mode:document.getElementById('tpLayout').value||'two_up', label_w_mm:parseFloat(document.getElementById('tpW').value)||75, label_h_mm:parseFloat(document.getElementById('tpH').value)||120, gap_mm:parseFloat(document.getElementById('tpGap').value)||2, dpi:parseInt(document.getElementById('tpDpi').value||'203',10), speed:parseInt(document.getElementById('tpSpeed').value||'4',10), density:parseInt(document.getElementById('tpDensity').value||'10',10), offset_x_mm:parseFloat(document.getElementById('tpOffsetX').value)||0, offset_y_mm:parseFloat(document.getElementById('tpOffsetY').value)||0, rotate:parseInt(document.getElementById('tpRotate').value||'0',10), direction:1, copies:parseInt(document.getElementById('tpCopies').value||'1',10), show_logo:document.getElementById('labelLogo').checked, show_edges:document.getElementById('labelEdges').checked, text_scale:(parseFloat(document.getElementById('tpTextScale').value)||100)/100, sketch_scale:(parseFloat(document.getElementById('tpSketchScale').value)||100)/100, logo_scale:(parseFloat(document.getElementById('tpLogoScale').value)||100)/100 }; }
async function loadPrinters(){ const data=await (await fetch('/api/printers')).json(), sel=document.getElementById('printerSelect'), cfg=data.settings||{}; sel.innerHTML=''; (data.printers||[]).forEach(n=>{const o=document.createElement('option');o.value=o.textContent=n;if(n===cfg.printer_name)o.selected=true;sel.appendChild(o);}); for(const [id,key] of [['tpLayout','layout_mode'],['tpW','label_w_mm'],['tpH','label_h_mm'],['tpGap','gap_mm'],['tpDpi','dpi'],['tpSpeed','speed'],['tpDensity','density'],['tpOffsetX','offset_x_mm'],['tpOffsetY','offset_y_mm'],['tpRotate','rotate'],['tpCopies','copies'],['tpTextScale','text_scale'],['tpSketchScale','sketch_scale'],['tpLogoScale','logo_scale']])if(cfg[key]!=null)document.getElementById(id).value=id.endsWith('Scale')?Math.round(Number(cfg[key])*100):cfg[key]; if(cfg.show_logo!=null)document.getElementById('labelLogo').checked=!!cfg.show_logo;if(cfg.show_edges!=null)document.getElementById('labelEdges').checked=!!cfg.show_edges;updateLabelScaleValue('tpTextScale','tpTextScaleValue');updateLabelScaleValue('tpSketchScale','tpSketchScaleValue');updateLabelScaleValue('tpLogoScale','tpLogoScaleValue');scheduleLabelPreview(0); }
async function savePrinterSettings(){ const data=await (await fetch('/api/printers/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(readPrinterSettingsFromUI())})).json(); document.getElementById('printerStatus').textContent=data.message||'Сохранено'; }
function renderLabelPartsList(){ const box=document.getElementById('labelPartsList'), parts=(currentSheet&&currentSheet.parts)||[]; box.innerHTML=parts.map((p,i)=>`<div class="part-pick-item"><label><input type="checkbox" class="label-part-cb" value="${escAttr(p.uid)}" checked onchange="scheduleLabelPreview()"><span>#${i+1} ${escAttr(p.label)}</span></label></div>`).join(''); }
async function loadLabelsList(){ const files=(await (await fetch('/api/files')).json()).labels||[], box=document.getElementById('labelsList'); box.innerHTML=files.map(f=>`<div class="file-item" data-fname="${escAttr(f)}"><span onclick="selectLabel(this.parentElement.dataset.fname,this.parentElement)">${escAttr(f)}</span><button type="button" class="danger" style="width:auto;margin-left:6px;padding:2px 7px" onclick="deleteLabel(this.parentElement.dataset.fname)">Удалить</button></div>`).join(''); }
async function deleteLabel(name){ if(!confirm('Удалить сформированную бирку?'))return; const res=await fetch(`/api/label/${encodeURIComponent(name).replace(/%2F/g,'/')}`,{method:'DELETE'}); if(res.ok){ if(currentLabelFile===name){currentLabelFile='';document.getElementById('labelPreview').style.display='none';document.getElementById('labelEmpty').style.display='block';} await loadLabelsList(); } }
async function selectLabel(name,el){ currentLabelFile=name; document.querySelectorAll('#labelsList .file-item').forEach(x=>x.classList.remove('active')); if(el)el.classList.add('active'); const img=document.getElementById('labelPreview'); img.src=`/api/label/${encodeURIComponent(name).replace(/%2F/g,'/') }?t=${Date.now()}`; img.style.display='block'; document.getElementById('labelEmpty').style.display='none'; const dl=document.getElementById('downloadLabelLink'); dl.href=`/api/label/${encodeURIComponent(name).replace(/%2F/g,'/') }?download=1`; dl.style.display='inline-block'; const base=name.split('/').pop(); const m=base.match(/^labels_(?:bw|thermal)_(.+)\.png$/)||base.match(/^labels_thermal_preview_(.+)\.png$/); if(m){ const r=await fetch(`/api/labels/meta/${encodeURIComponent(m[1])}`); if(r.ok){ currentLabelMeta=await r.json(); renderLabelPartsList(); } } }
async function previewThermalLabels(){
  const status=document.getElementById('printerStatus'),sid=currentSheet?.id;
  if(!sid){status.textContent='Сначала выберите лист во вкладке раскроя';return false;}
  const part_uids=Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb=>cb.value);
  if(!part_uids.length){status.textContent='Отметьте хотя бы одну деталь для предпросмотра';return false;}
  const requestId=++labelPreviewRequest;
  status.textContent='Обновляю предпросмотр…';
  const res=await fetch('/api/labels/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:sid,part_uids,settings:readPrinterSettingsFromUI()})});
  if(requestId!==labelPreviewRequest)return false;
  if(!res.ok){const data=await res.json();status.textContent=data.message||'Не удалось сформировать предпросмотр';return false;}
  const data=await res.json();
  currentLabelFile=data.filename;
  const img=document.getElementById('labelPreview');
  img.src=`/api/label/${encodeURIComponent(data.filename)}?t=${Date.now()}`;
  img.style.display='block';
  document.getElementById('labelEmpty').style.display='none';
  const dl=document.getElementById('downloadLabelLink');
  dl.href=`/api/label/${encodeURIComponent(data.filename)}?download=1`;
  dl.style.display='inline-block';
  const cfg=readPrinterSettingsFromUI();
  document.getElementById('labelPreviewSize').textContent=`Этикетка ${cfg.label_w_mm}×${cfg.label_h_mm} мм · ${cfg.layout_mode==='two_up'?'2 бирки на этикетке':''} · ${cfg.dpi} DPI`;
  status.textContent='Предпросмотр обновлён — на печать пойдут отмеченные бирки.';
  return true;
}
async function printThermalDirect(){
  if(!await previewThermalLabels())return;
  const sid=currentSheet.id;
  const part_uids=Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb=>cb.value);
  const data=await(await fetch('/api/labels/print_thermal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:sid,part_uids,settings:readPrinterSettingsFromUI()})})).json();
  document.getElementById('printerStatus').textContent=data.message||'Готово';
}
async function printSingleLabelUid(uid){ const sid=(currentLabelFile.match(/^labels_(?:bw|thermal)_(.+)\.png$/)?.[1])||(currentSheet?.id||''); if(!sid)return; const data=await (await fetch('/api/labels/print_thermal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sheet_id:sid,part_uids:[uid],settings:readPrinterSettingsFromUI()})})).json(); document.getElementById('printerStatus').textContent=data.message||'Готово'; }
async function loadGcodeList(){ const files=(await (await fetch('/api/files')).json()).gcode||[], box=document.getElementById('gcodeList'); box.innerHTML=files.map((f,i)=>`<div class="file-item ${i===0?'active':''}" data-fname="${escAttr(f)}" onclick="selectGcode(this.dataset.fname,this)">${escAttr(f)}</div>`).join(''); if(files.length) selectGcode(files[0],box.firstChild); }
async function selectGcode(name,el){ currentGcodeFile=name; document.querySelectorAll('#gcodeList .file-item').forEach(x=>x.classList.remove('active')); if(el)el.classList.add('active'); document.getElementById('gcodeView').value=await (await fetch(`/api/gcode/${encodeURIComponent(name)}`)).text(); const dl=document.getElementById('downloadNcLink'); dl.href=`/api/gcode/${encodeURIComponent(name)}?download=1`; dl.style.display='inline-block'; }
async function loadUsbDrives(){ const drives=(await (await fetch('/api/usb')).json()).drives||[], sel=document.getElementById('usbSelect'); sel.innerHTML=''; drives.forEach(d=>{const o=document.createElement('option');o.value=o.textContent=d;sel.appendChild(o);}); }
async function sendToUsb(allFiles){ const drive=document.getElementById('usbCustomPath').value.trim()||document.getElementById('usbSelect').value; if(!drive)return; const data=await (await fetch('/api/gcode/send_usb',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_dir:drive,filename:currentGcodeFile,all_files:allFiles})})).json(); document.getElementById('gcodeStatus').textContent=data.message||'Готово'; }
async function openOutFolder(){ await fetch('/api/open_out',{method:'POST'}); }
async function openFolder(kind){ await fetch('/api/open_folder',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind,sheet_id:currentSheet?.id||''})}); }
function toggleScrapPanel(){ scrapPanelOpen=!scrapPanelOpen; scrapMode=scrapPanelOpen; if(scrapMode){cutMode=false;cutPanelOpen=false;} document.getElementById('scrapModeBtn').classList.toggle('active',scrapMode); document.getElementById('cutModeBtn').classList.toggle('active',cutMode); document.getElementById('scrapPanel').classList.toggle('open',scrapPanelOpen); document.getElementById('cutPanel').classList.toggle('open',cutPanelOpen); updateScrapDropdown(); renderScrapList(); draw(); }
function toggleCutPanel(){ cutPanelOpen=!cutPanelOpen; cutMode=cutPanelOpen; if(cutMode){scrapMode=false;scrapPanelOpen=false;} document.getElementById('scrapModeBtn').classList.toggle('active',scrapMode); document.getElementById('cutModeBtn').classList.toggle('active',cutMode); document.getElementById('scrapPanel').classList.toggle('open',scrapPanelOpen); document.getElementById('cutPanel').classList.toggle('open',cutPanelOpen); updateCutDropdown(); renderCutLists(); draw(); }
function updateScrapDropdown(){ const q=(document.getElementById('scrapNumberInput').value||'').trim().toLowerCase(), sel=document.getElementById('scrapDropdown'), m=[]; sheets.forEach(s=>(s.parts||[]).forEach(p=>{const k=`${s.id}::${p.uid}`; if(!q||p.label.toLowerCase().includes(q)||p.uid.toLowerCase().includes(q))m.push({k,t:`${p.label} (лист ${s.sheet_idx})`});})); sel.innerHTML=m.slice(0,80).map(x=>`<option value="${escAttr(x.k)}">${escAttr(x.t)}</option>`).join(''); }
function addScrapByNumber(){ const [sid,uid]=(document.getElementById('scrapDropdown').value||'').split('::'); const s=sheets.find(x=>x.id===sid), p=s?.parts?.find(x=>x.uid===uid); if(s&&p) toggleScrapPart(s,p); }
function updateCutDropdown(){ const q=(document.getElementById('cutNumberInput').value||'').trim().toLowerCase(), sel=document.getElementById('cutDropdown'), m=[]; sheets.forEach(s=>(s.parts||[]).forEach(p=>{const k=`${s.id}::${p.uid}`; if(!q||p.label.toLowerCase().includes(q)||p.uid.toLowerCase().includes(q))m.push({k,t:`${p.label} (лист ${s.sheet_idx})`});})); sel.innerHTML=m.slice(0,80).map(x=>`<option value="${escAttr(x.k)}">${escAttr(x.t)}</option>`).join(''); }
function addCutPartByNumber(){ const [sid,uid]=(document.getElementById('cutDropdown').value||'').split('::'); const s=sheets.find(x=>x.id===sid), p=s?.parts?.find(x=>x.uid===uid); if(s&&p) toggleCutPart(s,p); }
function toggleCutPart(sheet,part){
  const k=`${sheet.id}::${part.uid}`;
  const idx=cutItems.findIndex(x=>x.key===k);
  if(idx>=0){ cutItems.splice(idx,1); cutPartKeys.delete(k); }
  else { cutItems.push({...part,key:k,sheet_id:sheet.id,thickness:sheet.thickness}); cutPartKeys.add(k); }
  renderCutLists(); draw();
}
function clearCutQueue(){ cutItems=[]; cutPartKeys.clear(); renderCutLists(); draw(); }
function toggleScrapPart(sheet,part){ const k=`${sheet.id}::${part.uid}`, i=scrapItems.findIndex(x=>x.key===k); if(i>=0)scrapItems.splice(i,1); else scrapItems.push({...part,key:k,sheet_id:sheet.id,thickness:sheet.thickness}); fetch('/api/scrap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:scrapItems})}); renderScrapList(); draw(); }
function clearScrapQueue(){ scrapItems=[]; fetch('/api/scrap',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:[]})}); renderScrapList(); draw(); }
function renderScrapList(){ document.getElementById('scrapCount').textContent=`${scrapItems.length} шт.`; document.getElementById('scrapBtnText').textContent=`Брак (${scrapItems.length})`; document.getElementById('scrapList').innerHTML=scrapItems.map((it,i)=>`<div class="scrap-item"><span>${escAttr(it.label)}</span><button style="width:auto;padding:2px 6px;" onclick="scrapItems.splice(${i},1);renderScrapList();draw();">×</button></div>`).join(''); }
function renderCutLists(){
  const activeMap=new Map();
  sheets.forEach(s=>(s.parts||[]).forEach(pt=>{
    const k=`${s.id}::${pt.uid}`;
    if(cutPartKeys.has(k)||cutItems.some(x=>x.key===k)){
      activeMap.set(k,{...pt,key:k,sheet_id:s.id,sheet_idx:s.sheet_idx,thickness:s.thickness});
    }
  }));
  cutItems=Array.from(activeMap.values());
  cutPartKeys=new Set(activeMap.keys());
  document.getElementById('cutBtnText').textContent=`Порезано (${cutSheetIds.size+cutPartKeys.size})`;
  document.getElementById('cutPartsList').innerHTML=cutItems.map(it=>`<div class="scrap-item"><span>${escAttr(it.label)} (лист ${it.sheet_idx||''})</span><button type="button" style="width:auto;padding:2px 6px;" onclick="cutPartKeys.delete('${escAttr(it.key)}');cutItems=cutItems.filter(x=>x.key!=='${escAttr(it.key)}');renderCutLists();draw();">×</button></div>`).join('')||'<div class="hint">Детали не выбраны</div>';
  document.getElementById('cutSheetsList').innerHTML=sheets.map(s=>`<label class="scrap-cut-item"><input type="checkbox" ${cutSheetIds.has(s.id)?'checked':''} onchange="cutSheetIds[this.checked?'add':'delete']('${escAttr(s.id)}');renderCutLists();draw();"><span>Лист ${s.sheet_idx} (${s.thickness}мм)</span></label>`).join('');
}
async function repackScrapIntoOtherSheets(){
  const data=await (await fetch('/api/scrap/repack',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:scrapItems,cut_items:cutItems,cut_sheet_ids:Array.from(cutSheetIds),cut_part_keys:Array.from(cutPartKeys),sheet_w:parseFloat(document.getElementById('sheetW').value)||1830,sheet_h:parseFloat(document.getElementById('sheetH').value)||2750,cutter_d:parseFloat(document.getElementById('cutterD').value)||4,part_gap:parseFloat(document.getElementById('partGap').value)||4,margin:parseFloat(document.getElementById('margin').value)||10,allow_rotate:!document.getElementById('grainLockY').checked,use_remnants:document.getElementById('useRemnants').checked})})).json();
  document.getElementById('scrapHint').textContent=data.message||'Готово';
  if(data.sheets){
    const excluded=new Set(data.excluded_uids||[]);
    sheets=data.sheets;
    scrapItems=[];
    cutItems=cutItems.filter(it=>!excluded.has(it.uid)&&!cutSheetIds.has(it.sheet_id));
    cutPartKeys=new Set(cutItems.map(it=>it.key));
    excluded.forEach(u=>{selectedPartUids.delete(u);delete entryMap[u];});
    Object.keys(orderMap).forEach(sid=>{orderMap[sid]=(orderMap[sid]||[]).filter(u=>!excluded.has(u));});
    renderScrapList();
    renderCutLists();
    renderSheetSelect(data.focus_sheet_id);
    draw();
  }
}
function setLayerStrategy(layer,strategy){
  if(strategy==='contour'){
    if(!['contour_out','contour_in'].includes(profiles[layer].strategy))profiles[layer].strategy='contour_out';
  }else profiles[layer].strategy=strategy;
  renderLayers();
}
function setContourSide(layer,side){profiles[layer].strategy=side==='inside'?'contour_in':'contour_out';}
function renderLayers(){
  const newBox=document.getElementById('newLayersBox'), savedBox=document.getElementById('savedLayersBox');
  const card=l=>{
    const r=profiles[l]||{strategy:'pocket_offset',direction:'CCW',depth:12.5,pass_depth:6,feed_z:4500,feed_xy:4300,stepover_pct:50,allowance:0,spiral_entry:false};
    const strategy=['contour_out','contour_in'].includes(r.strategy)?'contour':r.strategy;
    const isContour=strategy==='contour', isPocket=strategy==='pocket_offset', isDrill=strategy==='drill', isIgnore=strategy==='ignore';
    const layer=escAttr(l);
    return `<div class="layer-card ${newLayersSet.has(l)?'new-layer':''}">
      <div class="layer-title"><span>${layer}</span></div>
      <div class="grid2">
        <div><label class="hint">Стратегия</label><select onchange="setLayerStrategy('${layer}',this.value)">
          <option value="" ${isIgnore?'selected':''} disabled>Не выбрано</option>
          <option value="contour" ${isContour?'selected':''}>Контур</option>
          <option value="pocket_offset" ${isPocket?'selected':''}>Выборка</option>
          <option value="drill" ${isDrill?'selected':''}>Сверление</option>
        </select></div>
        <div style="${isContour?'':'display:none;'}"><label class="hint">Сторона контура</label><select onchange="setContourSide('${layer}',this.value)">
          <option value="outside" ${r.strategy==='contour_out'?'selected':''}>Внешний</option>
          <option value="inside" ${r.strategy==='contour_in'?'selected':''}>Внутренний</option>
        </select></div>
        <div style="${isIgnore?'display:none;':''}"><label class="hint">Глубина (мм)</label><input type="number" min="0.1" step="0.1" value="${r.depth}" onchange="profiles['${layer}'].depth=parseFloat(this.value)||0"></div>
        <div style="${isDrill||isIgnore?'display:none;':''}"><label class="hint">Глубина за проход (мм)</label><input type="number" min="0.1" step="0.1" value="${r.pass_depth}" onchange="profiles['${layer}'].pass_depth=parseFloat(this.value)||1"></div>
        <div style="${isContour||isPocket?'':'display:none;'}"><label class="hint">Припуск (мм)</label><input type="number" min="0" step="0.1" value="${r.allowance}" onchange="profiles['${layer}'].allowance=parseFloat(this.value)||0"></div>
        <div style="${isPocket?'':'display:none;'}"><label class="hint">Шаг выборки (% Ø фрезы)</label><input type="number" min="5" max="99" step="1" value="${r.stepover_pct}" onchange="profiles['${layer}'].stepover_pct=parseFloat(this.value)||50"></div>
        <div style="${isDrill||isIgnore?'display:none;':''}"><label class="hint">Направление фрезы</label><select onchange="profiles['${layer}'].direction=this.value">
          <option value="CCW" ${r.direction==='CCW'?'selected':''}>CCW</option><option value="CW" ${r.direction==='CW'?'selected':''}>CW</option>
        </select></div>
        <label class="checkbox-row" style="${isDrill||isIgnore?'display:none;':''}"><input type="checkbox" ${r.spiral_entry?'checked':''} onchange="profiles['${layer}'].spiral_entry=this.checked"><span>Спиральное врезание</span></label>
      </div>
    </div>`;
  };
  newBox.innerHTML=allLayers.filter(l=>newLayersSet.has(l)).map(card).join('');
  savedBox.innerHTML=allLayers.filter(l=>!newLayersSet.has(l)).map(card).join('');
  savedBox.classList.toggle('hidden-box',!savedExpanded);
  document.getElementById('toggleSavedBtn').textContent=`${savedExpanded?'Скрыть':'Показать'} сохранённые слои`;
}
function toggleSavedLayers(){ savedExpanded=!savedExpanded; renderLayers(); }
async function saveLayers(){ const data=await (await fetch('/api/layers',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({profiles})})).json(); newLayersSet.clear(); savedExpanded=false; renderLayers(); document.getElementById('status').textContent=data.message||'Настройки слоёв сохранены; сохранённые слои свернуты'; }
function renderSheetSelect(focusId){ const sel=document.getElementById('sheetSelect'); sel.innerHTML=sheets.map(s=>`<option value="${escAttr(s.id)}">Лист ${s.sheet_idx} (${s.thickness}мм, ${s.fill_pct}%)</option>`).join(''); if(focusId&&sheets.some(s=>s.id===focusId))sel.value=focusId; sel.onchange=()=>{currentSheet=sheets.find(s=>s.id===sel.value)||sheets[0]||null;selectedPartUids.clear();hoverNode=null;hoverNodePartUid='';renderOrderList();draw();renderSheetOverview();updateScrapDropdown();updateCutDropdown();}; currentSheet=sheets.find(s=>s.id===sel.value)||sheets[0]||null; renderOrderList(); renderSheetOverview(); updateScrapDropdown(); updateCutDropdown(); renderCutLists(); }
function renderSheetOverview(){ const box=document.getElementById('sheetOverview'); box.replaceChildren(); const ns='http://www.w3.org/2000/svg'; sheets.forEach(s=>{const sw=Number(s.sheet_w)||1,sh=Number(s.sheet_h)||1,card=document.createElement('div');card.className=`sheet-preview-card ${currentSheet?.id===s.id?'active':''}`;card.onclick=()=>selectSheet(s.id);const svg=document.createElementNS(ns,'svg');svg.setAttribute('viewBox',`0 0 ${sw} ${sh}`);svg.setAttribute('preserveAspectRatio','xMidYMid meet');const board=document.createElementNS(ns,'rect');board.setAttribute('width',sw);board.setAttribute('height',sh);board.setAttribute('fill','#f8fafc');board.setAttribute('stroke','#334155');board.setAttribute('stroke-width',Math.max(sw,sh)/250);svg.append(board);let usedW=0;(s.parts||[]).forEach(p=>{const x=Number(p.x)||0,y=Number(p.y)||0,w=Number(p.w)||0,h=Number(p.h)||0;usedW=Math.max(usedW,x+w);const isCut=cutSheetIds.has(s.id)||cutPartKeys.has(`${s.id}::${p.uid}`);const rect=document.createElementNS(ns,'rect');rect.setAttribute('x',x);rect.setAttribute('y',sh-y-h);rect.setAttribute('width',w);rect.setAttribute('height',h);rect.setAttribute('fill',isCut?'#5eead4':'#93c5fd');rect.setAttribute('stroke',isCut?'#0f766e':'#1d4ed8');rect.setAttribute('stroke-width',Math.max(sw,sh)/500);const title=document.createElementNS(ns,'title');title.textContent=p.uid||p.name||'Деталь';rect.append(title);svg.append(rect);});const label=document.createElement('div');label.className='sheet-preview-label';label.textContent=`Лист ${s.sheet_idx}: ${s.parts?.length||0} деталей, занято X ${Math.round(usedW*10)/10} мм`;card.append(svg,label);box.append(card);}); }
function selectSheet(id){ const sel=document.getElementById('sheetSelect'); sel.value=id; sel.dispatchEvent(new Event('change')); }
function renderOrderList(){ const ord=currentSheet?(orderMap[currentSheet.id]||[]):[]; document.getElementById('orderList').innerHTML=ord.map((u,i)=>`<div class="order-item"><span>FK#${i+1}. ${escAttr(u)}</span><button style="width:auto;padding:2px 6px;" onclick="removeOrder('${escAttr(u)}')">×</button></div>`).join(''); }
function removeOrder (u){ if(!currentSheet)return; orderMap[currentSheet.id]=(orderMap[currentSheet.id]||[]).filter(x=>x!==u); selectedPartUids.delete(u); delete entryMap[u]; if(hoverNodePartUid===u){hoverNode=null;hoverNodePartUid='';} renderOrderList(); draw(); }
function autoFillRemaining(){ if(!currentSheet)return; const ord=orderMap[currentSheet.id]||[]; (currentSheet.parts||[]).forEach(p=>{if(!ord.includes(p.uid))ord.push(p.uid);}); orderMap[currentSheet.id]=ord; renderOrderList(); draw(); }
function clearOrder(){ if(!currentSheet)return; orderMap[currentSheet.id]=[]; entryMap={}; selectedPartUids.clear(); hoverNode=null; hoverNodePartUid=''; renderOrderList(); draw(); }
async function reloadSheets(compact,stepVariant){nestingPollEpoch++;if(nestingPollTimer){clearTimeout(nestingPollTimer);nestingPollTimer=null;}const running=(await (await fetch('/api/nesting/status')).json()).running;if(running){await fetch('/api/nesting/stop',{method:'POST'});let state;do{await new Promise(resolve=>setTimeout(resolve,100));state=await (await fetch('/api/nesting/status')).json();}while(state.running);}nestingBestIteration=0;if(stepVariant)compactVariant=(compactVariant+1)%12; const p=new URLSearchParams({sheet_w:document.getElementById('sheetW').value||'1830',sheet_h:document.getElementById('sheetH').value||'2750',cutter_d:document.getElementById('cutterD').value||'4',part_gap:document.getElementById('partGap').value||'4',margin:document.getElementById('margin').value||'10',use_remnants:document.getElementById('useRemnants').checked?'1':'0',allow_rotate:document.getElementById('grainLockY').checked?'0':'1',compact:compact?'1':'0',variant:String(compactVariant)}); const response=await fetch('/api/sheets?'+p.toString()); const data=await response.json(); applyNestingSheets(data); }
function applyNestingSheets(data){ sheets=data.sheets||[]; allLayers=data.layers||[]; newLayersSet=new Set(data.new_layers||[]); profiles=data.profiles||{}; scrapItems=data.scrap||[]; document.getElementById('remnantsInfo').textContent=`Остатков в базе: ${(data.remnants||[]).length}`; renderLayers(); renderScrapList(); renderSheetSelect(currentSheet?.id); draw(); }
function nestingConfig(){return {sheet_w:parseFloat(document.getElementById('sheetW').value)||1830,sheet_h:parseFloat(document.getElementById('sheetH').value)||2750,cutter_d:parseFloat(document.getElementById('cutterD').value)||4,part_gap:parseFloat(document.getElementById('partGap').value)||4,margin:parseFloat(document.getElementById('margin').value)||10,use_remnants:document.getElementById('useRemnants').checked,allow_rotate:!document.getElementById('grainLockY').checked};}
async function startNestingOptimization(){ if(reloadTimer)clearTimeout(reloadTimer); const status=document.getElementById('nestingStatus'); try{const response=await fetch('/api/nesting/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(nestingConfig())}),data=await response.json();if(!response.ok)throw new Error(data.error||'Не удалось запустить оптимизацию');nestingBestIteration=0;nestingPollEpoch++;document.getElementById('nestingStartBtn').disabled=true;document.getElementById('nestingStopBtn').disabled=false;status.textContent='Поиск лучшей раскладки…';pollNestingStatus();}catch(e){status.textContent=`Ошибка: ${e.message}`;}}
async function stopNestingOptimization(){ try{await fetch('/api/nesting/stop',{method:'POST'});document.getElementById('nestingStatus').textContent='Останавливаю поиск и сохраняю лучший вариант…';}catch(e){document.getElementById('nestingStatus').textContent=`Ошибка остановки: ${e.message}`;}}
async function pollNestingStatus(){if(nestingPollTimer)clearTimeout(nestingPollTimer);const epoch=nestingPollEpoch;try{const response=await fetch('/api/nesting/status'),data=await response.json();if(epoch!==nestingPollEpoch)return;if(data.has_best&&data.best_iteration!==nestingBestIteration){const appliedResponse=await fetch('/api/nesting/apply-best',{method:'POST'}),applied=await appliedResponse.json();if(epoch!==nestingPollEpoch)return;if(!appliedResponse.ok)throw new Error(applied.error||'Не удалось применить найденную раскладку');nestingBestIteration=applied.best_iteration;applyNestingSheets(applied.best);document.getElementById('nestingStatus').textContent=`Лучший вариант: ${applied.best_score?.[0]??sheets.length} листов; максимальная занятая ширина ${Math.round((applied.best_score?.[1]||0)*100)}%; итерация ${applied.best_iteration} (проверено ${data.iteration})`;}else if(data.iteration){document.getElementById('nestingStatus').textContent=`Проверено вариантов: ${data.iteration}; лучший найден на итерации ${data.best_iteration}`;}if(data.error)document.getElementById('nestingStatus').textContent=`Ошибка: ${data.error}`;document.getElementById('nestingStartBtn').disabled=data.running;document.getElementById('nestingStopBtn').disabled=!data.running;if(data.running&&epoch===nestingPollEpoch)nestingPollTimer=setTimeout(pollNestingStatus,500);else if(!data.error){document.getElementById('nestingStatus').textContent=`Остановлено. Лучший вариант сохранён: ${data.best_score?.[0]??sheets.length} листов.`;}}catch(e){if(epoch!==nestingPollEpoch)return;document.getElementById('nestingStatus').textContent=`Ошибка: ${e.message}`;nestingPollTimer=setTimeout(pollNestingStatus,1000);}}
async function chooseDxfFolder(){ const data=await (await fetch('/api/dxf/choose-folder',{method:'POST'})).json(); if(data.folder){ await refreshDxfFiles(); await reloadSheets(false,false); } document.getElementById('dxfFolderPath').textContent=data.folder||data.message||''; }
async function refreshDxfFiles(){ const data=await (await fetch('/api/dxf/files')).json(); document.getElementById('dxfFolderPath').textContent=data.folder||''; const box=document.getElementById('dxfFilesList'); box.innerHTML=(data.files||[]).map(f=>`<label class="scrap-cut-item"><input type="checkbox" value="${escAttr(f.name)}" ${f.selected?'checked':''} onchange="saveSelectedDxfFiles()"><span>${escAttr(f.relative)}</span></label>`).join('')||(data.folder?'<div class="hint">DXF-файлы не найдены</div>':''); }
async function saveSelectedDxfFiles(){ const names=Array.from(document.querySelectorAll('#dxfFilesList input:checked')).map(x=>x.value); await fetch('/api/dxf/files',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({files:names})}); await reloadSheets(false,false); }
function selectAllDxfFiles(on){ document.querySelectorAll('#dxfFilesList input').forEach(x=>x.checked=on); saveSelectedDxfFiles(); }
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
function isZLayerName(layer){
  const u=String(layer||'').trim().toUpperCase().replace(/^B_/,'');
  return /^(?:Z|NZ|N2|VO)(?:_|$)/.test(u);
}

function draw(){
  ctx.clearRect(0,0,canvas.width,canvas.height);
  if(!currentSheet)return;
  const {sw,sh,scale,ox,oy}=getCanvasTransform();
  ctx.fillStyle='#fff';
  ctx.fillRect(ox,oy,sw*scale,sh*scale);
  ctx.strokeStyle='#111827';
  ctx.lineWidth=2;
  ctx.strokeRect(ox,oy,sw*scale,sh*scale);

  const parts=currentSheet.parts||[];
  for(const u of Array.from(selectedPartUids)){
    if(!parts.some(p=>p.uid===u)) selectedPartUids.delete(u);
  }
  const ord=orderMap[currentSheet.id]||[], scrapKeys=new Set(scrapItems.map(x=>x.key));

  parts.forEach(p=>{
    const x=ox+p.x*scale, y=oy+(sh-p.y-p.h)*scale, w=p.w*scale, h=p.h*scale;
    const isScrap=scrapKeys.has(`${currentSheet.id}::${p.uid}`);
    const isCut=cutSheetIds.has(currentSheet.id)||cutPartKeys.has(`${currentSheet.id}::${p.uid}`);
    const isSelected=selectedPartUids.has(p.uid);

    // 1. Заливка и рамка детали
    ctx.fillStyle=isScrap?'rgba(220,38,38,0.28)':isCut?'rgba(15,118,110,0.18)':isSelected?'rgba(37,99,235,0.22)':'rgba(37,99,235,0.08)';
    ctx.fillRect(x,y,w,h);
    ctx.save();
    if(isCut&&!isScrap)ctx.setLineDash([7,4]);
    ctx.strokeStyle=isScrap?'#dc2626':isCut?'#0f766e':isSelected?'#2563eb':(p.uid===hoverPartUid?'#0284c7':'#1d4ed8');
    ctx.lineWidth=isCut?3:isSelected?3.5:1.5;
    ctx.strokeRect(x,y,w,h);
    ctx.restore();
    if(isCut){
      ctx.fillStyle='#0f766e';
      ctx.fillRect(x+4,y+20,76,16);
      ctx.fillStyle='#fff';
      ctx.font='bold 10px Arial';
      ctx.fillText('ПОРЕЗАНО',x+8,y+32);
    }

    // 2. Контуры: сначала слои Z / пазы (чтобы не терялись), потом FK / IK
    const contours=p.contours||[];
    contours.forEach(c=>{
      const pts=c.points||[];
      if(pts.length<2)return;
      const isFk=isFkLayerName(c.layer);
      const isZ=isZLayerName(c.layer);
      ctx.beginPath();
      pts.forEach((pt,i)=>{
        const cx=ox+pt[0]*scale, cy=oy+(sh-pt[1])*scale;
        i?ctx.lineTo(cx,cy):ctx.moveTo(cx,cy);
      });
      ctx.closePath();
      if(isZ){
        ctx.fillStyle='rgba(245,158,11,0.18)';
        ctx.fill();
        ctx.strokeStyle=isSelected?'#b45309':'#d97706';
        ctx.lineWidth=isSelected?2.2:1.5;
      } else {
        ctx.strokeStyle=isSelected?(isFk?'#1d4ed8':'#ea580c'):(isFk?'#111827':'#7c3aed');
        ctx.lineWidth=isSelected&&isFk?2.8:1.2;
      }
      ctx.stroke();
    });

    // 3. Присадки / отверстия (p.holes) — рисуются отдельным слоем поверх детали
    (p.holes||[]).forEach(hl=>{
      const hx=ox+hl.x*scale, hy=oy+(sh-hl.y)*scale;
      const hr=Math.max(2.5, (Number(hl.r)||2.5)*scale);
      const isZ=isZLayerName(hl.layer);
      ctx.beginPath();
      ctx.arc(hx,hy,hr,0,Math.PI*2);
      ctx.fillStyle=isZ?'rgba(245,158,11,0.55)':'rgba(16,185,129,0.55)';
      ctx.fill();
      ctx.strokeStyle=isZ?'#b45309':'#047857';
      ctx.lineWidth=1.2;
      ctx.stroke();
    });

    // 4. Подпись детали
    const seq=ord.indexOf(p.uid);
    ctx.fillStyle=isSelected?'#1e3a8a':'#111827';
    ctx.font='bold 12px Arial';
    ctx.fillText(`${seq>=0?'FK#'+(seq+1)+' ':''}${p.label}`,x+4,y+15);
  });

  // 5. Узлы FK для всех выделенных деталей (под точкой врезки, чтобы не перекрывать её)
  parts.filter(p=>selectedPartUids.has(p.uid)).forEach(sp=>{
    const nodes=collectPartNodes(sp);
    nodes.forEach(n=>{
      const nx=ox+n.x*scale, ny=oy+(sh-n.y)*scale;
      const isActive=hoverNode&&hoverNodePartUid===sp.uid&&Math.abs(hoverNode.x-n.x)<1e-3&&Math.abs(hoverNode.y-n.y)<1e-3;
      ctx.fillStyle=isActive?'#f59e0b':(n.isFk?'#2563eb':'#ea580c');
      ctx.strokeStyle='#fff';
      ctx.lineWidth=1.6;
      ctx.beginPath();
      ctx.arc(nx,ny,isActive?8:5,0,Math.PI*2);
      ctx.fill();
      ctx.stroke();
    });
  });

  // 6. Выбранные точки врезки (поверх всех узлов — всегда остаются ярко выделенными)
  parts.forEach(p=>{
    const ep=entryMap[p.uid];
    if(!ep)return;
    const ex=ox+ep.x*scale, ey=oy+(sh-ep.y)*scale;
    ctx.save();
    ctx.strokeStyle='#dc2626';
    ctx.lineWidth=2.6;
    ctx.beginPath();
    ctx.arc(ex,ey,11,0,Math.PI*2);
    ctx.stroke();
    ctx.fillStyle='#dc2626';
    ctx.beginPath();
    ctx.arc(ex,ey,6.5,0,Math.PI*2);
    ctx.fill();
    ctx.strokeStyle='#fff';
    ctx.lineWidth=1.8;
    ctx.stroke();
    ctx.restore();
  });

  // 7. Подсказка при наведении на узел FK
  if(hoverNode){
    const hx=ox+hoverNode.x*scale, hy=oy+(sh-hoverNode.y)*scale;
    ctx.save();
    ctx.strokeStyle='#f59e0b';
    ctx.lineWidth=2.5;
    ctx.beginPath();
    ctx.arc(hx,hy,13,0,Math.PI*2);
    ctx.stroke();
    const tag=`Узел FK: X=${hoverNode.x.toFixed(1)} Y=${hoverNode.y.toFixed(1)}`;
    ctx.font='bold 12px Arial';
    const tw=ctx.measureText(tag).width+12;
    const bx=Math.min(canvas.width-tw-8,hx+14), by=Math.max(24,hy-12);
    ctx.fillStyle='rgba(17,24,39,0.92)';
    ctx.fillRect(bx,by-16,tw,22);
    ctx.fillStyle='#fef08a';
    ctx.fillText(tag,bx+6,by);
    ctx.restore();
  }
}

canvas.addEventListener('mousemove',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);
  const nextHoverUid=hit?hit.uid:'';
  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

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

canvas.addEventListener('mouseleave',()=>{
  hoverPartUid='';
  hoverNode=null;
  hoverNodePartUid='';
  draw();
});

canvas.addEventListener('click',e=>{
  if(!currentSheet)return;
  const {wx,wy,scale}=eventToWorld(e);
  const parts=currentSheet.parts||[];
  const hit=parts.find(p=>wx>=p.x&&wx<=p.x+p.w&&wy>=p.y&&wy<=p.y+p.h);

  if(scrapMode&&hit){toggleScrapPart(currentSheet,hit);return;}
  if(cutMode&&hit){toggleCutPart(currentSheet,hit);return;}

  const snapRadiusMm=Math.max(22,30/Math.max(0.05,scale));

  if(hit&&selectedPartUids.has(hit.uid)){
    const node=hoverNodePartUid===hit.uid?hoverNode:null;
    const existingEntry=entryMap[hit.uid];
    const clickedExistingEntry=node&&existingEntry&&
      Math.abs(existingEntry.x-node.x)<1e-3&&Math.abs(existingEntry.y-node.y)<1e-3;
    if(node&&!clickedExistingEntry){
      entryMap[hit.uid]={x:node.x,y:node.y};
      draw();return;
    }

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

  if(hoverNode&&hoverNodePartUid&&selectedPartUids.has(hoverNodePartUid)){
    entryMap[hoverNodePartUid]={x:hoverNode.x,y:hoverNode.y};
    draw();return;
  }

  if(!hit)return;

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
syncGapWithCutter(); refreshDxfFiles(); reloadSheets(true,false);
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


@app.post("/api/dxf/choose-folder")
def api_choose_dxf_folder():
    payload = request.get_json(silent=True) or {}
    folder = str(payload.get("folder", "")).strip()
    if not folder:
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.update_idletasks()
            folder = filedialog.askdirectory(title="Выберите папку с DXF-файлами")
            root.destroy()
        except Exception as exc:
            return jsonify({"message": f"Не удалось открыть диалог папки: {exc}"}), 400
    if not folder:
        return jsonify({"message": "Папка не выбрана"}), 400
    path = Path(folder).expanduser()
    if not path.is_dir():
        return jsonify({"message": "Папка не найдена"}), 400
    _save_json(DXF_FOLDER_FILE, {"folder": str(path.resolve())})
    return jsonify({"folder": str(path.resolve())})


@app.get("/api/dxf/files")
def api_dxf_files():
    folder = load_dxf_folder()
    saved = _load_json(DXF_FILES_FILE, list)
    if isinstance(saved, dict):
        selected = set(str(v) for v in saved.get("files", []))
        selection_configured = True
    else:
        selected = set(str(v) for v in saved) if isinstance(saved, list) else set()
        selection_configured = bool(selected)
    files = sorted(folder.rglob("*.dxf"), key=lambda p: p.name.lower())
    return jsonify({
        "folder": str(folder.resolve()),
        "files": [{"name": p.name, "relative": str(p.relative_to(folder)), "selected": not selection_configured or p.name in selected} for p in files],
    })


@app.post("/api/dxf/files")
def api_dxf_save_files():
    names = [str(v) for v in ((request.get_json(force=True) or {}).get("files") or [])]
    _save_json(DXF_FILES_FILE, {"files": names})
    return jsonify({"ok": True, "count": len(names)})


@app.post("/api/nesting/start")
def api_nesting_start():
    payload = request.get_json(force=True) or {}
    try:
        cutter_d = float(payload.get("cutter_d", DEFAULT_CUTTER_D))
        cfg = NestingConfigDTO(
            sheet_w=float(payload.get("sheet_w", DEFAULT_SHEET_W)),
            sheet_h=float(payload.get("sheet_h", DEFAULT_SHEET_H)),
            cutter_d=cutter_d,
            part_gap=float(payload.get("part_gap", cutter_d)),
            margin=float(payload.get("margin", DEFAULT_MARGIN)),
            allow_rotate=bool(payload.get("allow_rotate", True)),
            use_remnants=bool(payload.get("use_remnants", True)),
            compact=True,
            variant=0,
        )
    except (TypeError, ValueError) as exc:
        return jsonify({"error": f"Некорректные параметры раскроя: {exc}"}), 400
    remnants = _load_json(REMNANTS_FILE, list) if cfg.use_remnants else []
    with NESTING_OPTIMIZER_LOCK:
        if NESTING_OPTIMIZER["running"]:
            return jsonify({"error": "Оптимизация уже запущена"}), 409
        NESTING_OPTIMIZER.update({
            "generation": NESTING_OPTIMIZER["generation"] + 1,
            "running": True,
            "stop_requested": False,
            "iteration": 0,
            "best_iteration": 0,
            "best_score": None,
            "best": None,
            "config": cfg,
            "error": "",
        })
        generation = NESTING_OPTIMIZER["generation"]
    threading.Thread(target=_nesting_optimizer_worker, args=(cfg, generation, remnants), daemon=True).start()
    return jsonify({"ok": True, "running": True})


@app.post("/api/nesting/stop")
def api_nesting_stop():
    _request_nesting_stop()
    return jsonify({"ok": True})


@app.post("/api/nesting/apply-best")
def api_nesting_apply_best():
    with NESTING_OPTIMIZER_LOCK:
        result = NESTING_OPTIMIZER["best"]
        cfg = NESTING_OPTIMIZER["config"]
        if result is None or cfg is None:
            return jsonify({"error": "Оптимальная раскладка ещё не найдена"}), 409
        sheets, layers, new_layers, saved_layers, profiles = result
        best_iteration = NESTING_OPTIMIZER["best_iteration"]
        best_score = NESTING_OPTIMIZER["best_score"]
        STATE.update_nesting(sheets, layers, new_layers, saved_layers, profiles, cfg.cutter_d, cfg.part_gap, best_iteration)
        response = {
            "best_iteration": best_iteration,
            "best_score": best_score,
            "best": {
                "sheets": [sheet.to_dict() for sheet in sheets],
                "layers": layers,
                "new_layers": new_layers,
                "saved_layers": saved_layers,
                "profiles": profiles,
                "remnants": _load_json(REMNANTS_FILE, list),
                "scrap": _load_json(SCRAP_FILE, list),
            },
        }
    return jsonify(response)


@app.get("/api/nesting/status")
def api_nesting_status():
    with NESTING_OPTIMIZER_LOCK:
        return jsonify({
            "running": NESTING_OPTIMIZER["running"],
            "iteration": NESTING_OPTIMIZER["iteration"],
            "best_iteration": NESTING_OPTIMIZER["best_iteration"],
            "best_score": NESTING_OPTIMIZER["best_score"],
            "has_best": NESTING_OPTIMIZER["best"] is not None,
            "error": NESTING_OPTIMIZER["error"],
        })


@app.get("/api/sheets")
def api_sheets():
    _cancel_nesting_for_layout_refresh()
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
    cut_items = payload.get("cut_items") or []
    cut_sheet_ids = {str(x) for x in (payload.get("cut_sheet_ids") or [])}
    cut_part_keys = {str(x) for x in (payload.get("cut_part_keys") or [])}
    cut_uids = {str(it.get("uid") or "") for it in cut_items if it.get("uid")}
    for k in cut_part_keys:
        if "::" in k:
            cut_uids.add(k.split("::", 1)[1])

    if not items and not cut_sheet_ids and not cut_part_keys and not cut_items:
        return jsonify({"message": "Нет выбранных деталей для перераскроя"}), 400

    cfg = NestingConfigDTO(
        float(payload.get("sheet_w", DEFAULT_SHEET_W)),
        float(payload.get("sheet_h", DEFAULT_SHEET_H)),
        float(payload.get("cutter_d", DEFAULT_CUTTER_D)),
        float(payload.get("part_gap", DEFAULT_PART_GAP)),
        float(payload.get("margin", DEFAULT_MARGIN)),
        bool(payload.get("allow_rotate", True)),
        bool(payload.get("use_remnants", True)),
        True,
        0,
    )
    all_remnants = _load_json(REMNANTS_FILE, list) if cfg.use_remnants else []
    current_dicts = STATE.snapshot_dicts()

    scrap_th = {str(it.get("thickness") or "unknown") for it in items}
    cut_th = set()
    for s in current_dicts:
        sid = str(s.get("id") or "")
        for pt in (s.get("parts") or []):
            uid = str(pt.get("uid") or "")
            if f"{sid}::{uid}" in cut_part_keys or uid in cut_uids:
                cut_th.add(str(s.get("thickness") or "unknown"))
    affected_th = scrap_th | cut_th

    kept_sheets: List[dict] = []
    pool_by_th: Dict[str, List[dict]] = defaultdict(list)
    excluded_parts = 0
    excluded_uids: List[str] = []

    for s in current_dicts:
        sid = str(s.get("id") or "")
        th = str(s.get("thickness") or "unknown")
        if sid in cut_sheet_ids:
            kept_sheets.append({**s, "cut_done": True})
        elif th in affected_th:
            remaining_parts = []
            for pt in (s.get("parts") or []):
                uid = str(pt.get("uid") or "")
                is_cut_part = (f"{sid}::{uid}" in cut_part_keys) or (uid in cut_uids)
                if is_cut_part:
                    excluded_parts += 1
                    if uid:
                        excluded_uids.append(uid)
                else:
                    remaining_parts.append(pt)
                    pool_by_th[th].append(pt)
            if remaining_parts:
                kept_sheets.append({**s, "parts": remaining_parts})
        else:
            kept_sheets.append(s)

    for it in items:
        key = str(it.get("key") or "")
        uid = str(it.get("uid") or "")
        if key in cut_part_keys or (uid and uid in cut_uids):
            excluded_parts += 1
            if uid:
                excluded_uids.append(uid)
        else:
            pool_by_th[str(it.get("thickness") or "unknown")].append(it)

    stamp = int(time.time())
    existing_idx = defaultdict(int)
    for s in kept_sheets:
        th_k = str(s.get("thickness") or "unknown")
        existing_idx[th_k] = max(existing_idx[th_k], int(s.get("sheet_idx") or 0))

    repacked_dtos: List[SheetDTO] = []
    for th in sorted(pool_by_th.keys()):
        tpls = [part_dict_to_template(it, th) for it in pool_by_th[th]]
        if not tpls:
            continue
        packed = pack_sheets_with_remnants(tpls, cfg, [r for r in all_remnants if str(r.get("thickness", "")) == th])
        for idx, (sw, sh, is_rem, rem_id, parts) in enumerate(packed, start=1):
            num = existing_idx[th] + idx
            fill_pct = round(100.0 * sum(p.w * p.h for p in parts) / max(1.0, sw * sh), 1)
            max_y = max((p.y + p.h for p in parts), default=0.0)
            repacked_dtos.append(
                SheetDTO(
                    f"{th}mm_repack_{stamp}_{num}",
                    th,
                    num,
                    sw,
                    sh,
                    fill_pct,
                    max(0.0, round(sh - max_y - cfg.margin, 1)),
                    is_rem,
                    rem_id,
                    True,
                    False,
                    cfg.cutter_d,
                    cfg.part_gap,
                    not cfg.allow_rotate,
                    tuple(parts),
                )
            )

    final_dtos = [_dto_from_sheet_dict(s) for s in kept_sheets] + repacked_dtos
    STATE.set_sheets(final_dtos)
    _save_json(SCRAP_FILE, [])
    focus_id = repacked_dtos[0].id if repacked_dtos else (final_dtos[0].id if final_dtos else None)
    return jsonify({
        "message": f"Перераскладка: {len(repacked_dtos)} лист(а/ов), исключено порезанных деталей: {excluded_parts}.",
        "sheets": [s.to_dict() for s in final_dtos],
        "focus_sheet_id": focus_id,
        "excluded_uids": sorted(set(excluded_uids)),
    })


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
    gcode_files = sorted([*OUT_DIR.rglob("*.cnc"), *OUT_DIR.rglob("*.nc")], key=lambda p: str(p).lower(), reverse=True)
    label_files = sorted([*OUT_DIR.rglob("labels_*.png")], key=lambda p: str(p).lower(), reverse=True)
    def relative_name(p: Path) -> str:
        try:
            return str(p.relative_to(OUT_DIR)).replace("\\", "/")
        except ValueError:
            return p.name
    return jsonify({
        "labels": [relative_name(p) for p in label_files],
        "gcode": [relative_name(p) for p in gcode_files],
    })


@app.get("/api/label/<path:filename>")
def api_label(filename: str):
    path = (OUT_DIR / filename).resolve()
    if not path.exists() or OUT_DIR.resolve() not in path.parents:
        return "Not found", 404
    return send_file(str(path), mimetype="image/png", as_attachment=(request.args.get("download") == "1"))


@app.delete("/api/label/<path:filename>")
def api_delete_label(filename: str):
    path = (OUT_DIR / filename).resolve()
    if not path.exists() or OUT_DIR.resolve() not in path.parents or path.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        return jsonify({"message": "Файл бирки не найден"}), 404
    path.unlink()
    return jsonify({"ok": True, "filename": filename})


def _load_label_job_context(sheet_id: str, selected_uids=None) -> Optional[LabelJobDTO]:
    safe_id = Path(sheet_id).name
    layout_dir = get_layout_output_dir(safe_id)
    meta_path = layout_dir / f"labels_meta_{safe_id}.json"
    if not meta_path.exists():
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


@app.post("/api/labels/preview")
def api_labels_preview():
    payload = request.get_json(force=True) or {}
    sheet_id = str(payload.get("sheet_id") or "")
    job = _load_label_job_context(sheet_id, payload.get("part_uids"))
    if not job:
        return jsonify({"message": "Лист не найден"}), 404
    settings = payload.get("settings") or {}
    cfg = {**job.config, **settings}
    preview_job = LabelJobDTO(job.sheet, job.ordered_parts, cfg, job.selected_uids)
    image = render_thermal_labels_image(preview_job)
    if image is None:
        return jsonify({"message": "Нет выбранных бирок"}), 400
    layout_dir = get_layout_output_dir(sheet_id)
    filename = f"labels_thermal_preview_{Path(sheet_id).name}.png"
    out_path = layout_dir / "Бирки" / filename
    image.save(str(out_path))
    return jsonify({"filename": str(out_path.relative_to(OUT_DIR)).replace("\\", "/")})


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
    cfg = {**job.config, "label_w_mm": float(payload.get("thermal_w", 75.0)), "label_h_mm": float(payload.get("thermal_h", 120.0)), "dpi": int(payload.get("thermal_dpi", 203)), "show_logo": bool(payload.get("show_logo", True)), "show_edges": bool(payload.get("show_edges", True)), "layout_mode": str(payload.get("layout_mode", "two_up")), "text_scale": float(payload.get("text_scale", 1.0)), "sketch_scale": float(payload.get("sketch_scale", 1.0)), "logo_scale": float(payload.get("logo_scale", 1.0)), "rotate": int(payload.get("rotate", 0))}
    job = LabelJobDTO(job.sheet, job.ordered_parts, cfg, job.selected_uids)
    layout_dir = get_layout_output_dir(sheet_id)
    if str(payload.get("mode", "thermal")) == "thermal":
        out_name = f"labels_thermal_{sheet_id}.png"
        export_thermal_labels_png(job, layout_dir / "Бирки" / out_name)
    else:
        out_name = f"labels_bw_{sheet_id}.png"
        export_labels_bw_png(job, layout_dir / "Бирки" / out_name, cols=int(payload.get("cols", 3)))
    return jsonify({"message": "Бирки пересобраны", "filename": str((layout_dir / "Бирки" / out_name).relative_to(OUT_DIR)).replace("\\", "/")})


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


@app.get("/api/gcode/<path:filename>")
def api_gcode(filename: str):
    path = (OUT_DIR / filename).resolve()
    if not path.exists() or OUT_DIR.resolve() not in path.parents:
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
    gcode_files = [*OUT_DIR.rglob("*.cnc"), *OUT_DIR.rglob("*.nc")]
    filename = str(payload.get("filename", "")).replace("\\", "/")
    direct = (OUT_DIR / filename).resolve()
    files = sorted(gcode_files) if payload.get("all_files") else ([direct] if direct.exists() and OUT_DIR.resolve() in direct.parents else [])
    if not files:
        return jsonify({"message": "Нет файлов G-кода"}), 404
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


@app.post("/api/open_folder")
def api_open_folder():
    payload = request.get_json(silent=True) or {}
    kind = str(payload.get("kind", "root"))
    if kind == "dxf":
        path = load_dxf_folder()
    elif kind == "labels":
        sheet_id = str(payload.get("sheet_id", "")).strip()
        path = get_layout_output_dir(sheet_id) / "Бирки" if sheet_id else OUT_DIR
    elif kind == "gcode":
        sheet_id = str(payload.get("sheet_id", "")).strip()
        path = get_layout_output_dir(sheet_id) / "G-код" if sheet_id else OUT_DIR
    elif kind == "layout":
        current_sheet_id = str(payload.get("sheet_id", "")).strip()
        if not current_sheet_id:
            path = OUT_DIR
        else:
            path = get_layout_output_dir(current_sheet_id)
    else:
        path = OUT_DIR
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path.resolve()))
    else:
        subprocess.Popen(["xdg-open", str(path.resolve())])
    return jsonify({"ok": True, "folder": str(path.resolve())})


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
    layout_dir = get_layout_output_dir(sheet.id)
    _save_json(layout_dir / "cut_order.json", {"sheet_id": sheet.id, "order": order, "entry_points": {k: {"x": v[0], "y": v[1]} for k, v in entry_points.items()}, "origin": origin})
    (layout_dir / "G-код" / gcode_res.filename).write_bytes(("\r\n".join(gcode_res.lines) + "\r\n").encode("ascii"))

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
    dxf_path = layout_dir / f"nested_{sheet.id}.dxf"
    doc.saveas(str(dxf_path))

    labels_path = layout_dir / "Бирки" / f"labels_bw_{sheet.id}.png"
    _save_json(layout_dir / f"labels_meta_{sheet.id}.json", {"sheet": sheet.to_dict(), "ordered_parts": [p.to_dict() for p in ordered_parts], "order": order})
    label_job = LabelJobDTO(sheet, ordered_parts, {**load_thermal_settings(), "show_logo": bool(payload.get("label_logo", True)), "show_edges": bool(payload.get("label_edges", True))})
    export_labels_bw_png(label_job, labels_path, cols=int(payload.get("label_cols", 3)))

    warn_txt = f" (предупреждений: {len(gcode_res.warnings)})" if gcode_res.warnings else ""
    return jsonify({"message": f"Сохранено (ноль {origin}): {gcode_res.filename}, {dxf_path.name}, {labels_path.name}{warn_txt}"})


if __name__ == "__main__":
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=5050, debug=False, use_reloader=False), daemon=True).start()
    webview.create_window("ЧПУ Раскрой — Mach2", "http://127.0.0.1:5050", width=1360, height=900)
    webview.start()