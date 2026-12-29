from pathlib import Path
import re
import shutil

app_path = Path("app.py")
src = app_path.read_text(encoding="utf-8")

# 0. Бэкап
backup_path = Path("app.py.bak")
shutil.copy2(app_path, backup_path)

# 1. В generate_gcode_service привязываем rotate_poly_to_nearest к outer_filter
old_ep = """                if ep:
                    pts_off = rotate_poly_to_nearest(pts_off, ep)"""
new_ep = """                if ep and outer_filter:
                    pts_off = rotate_poly_to_nearest(pts_off, ep)"""
if old_ep in src:
    src = src.replace(old_ep, new_ep, 1)

# 2. Заменяем draw() и обработчики canvas в HTML_PAGE
new_canvas_js = """let selectedPartUid = '';
let hoverNode = null;
let hoverPartUid = '';

function getCanvasTransform() {
  const sw = currentSheet.sheet_w || 1830;
  const sh = currentSheet.sheet_h || 2750;
  const scale = Math.min((canvas.width - 72) / sw, (canvas.height - 72) / sh);
  const ox = (canvas.width - sw * scale) / 2;
  const oy = (canvas.height - sh * scale) / 2;
  return { sw, sh, scale, ox, oy };
}

function eventToWorld(e) {
  const r = canvas.getBoundingClientRect();
  const { sh, scale, ox, oy } = getCanvasTransform();
  const mx = (e.clientX - r.left) * (canvas.width / r.width);
  const my = (e.clientY - r.top) * (canvas.height / r.height);
  return { wx: (mx - ox) / scale, wy: sh - (my - oy) / scale, scale };
}

function isFkLayerName(layer) {
  const u = String(layer || '').trim().toUpperCase().replace(/^B_/, '');
  return /^FK_\\d+/.test(u) || u === 'CONTOUR' || u === 'OUTER' || u === 'CUT';
}

function collectPartNodes(part) {
  const nodes = [];
  (part.contours || []).forEach(c => {
    const lay = String(c.layer || '');
    const isFk = isFkLayerName(lay);
    (c.points || []).forEach((pt, idx) => {
      if (Array.isArray(pt) && pt.length >= 2) {
        nodes.push({ x: Number(pt[0]), y: Number(pt[1]), layer: lay, idx, isFk });
      }
    });
  });
  if (!nodes.length) {
    nodes.push(
      { x: part.x, y: part.y, layer: 'FK_BOX', idx: 0, isFk: true },
      { x: part.x + part.w, y: part.y, layer: 'FK_BOX', idx: 1, isFk: true },
      { x: part.x + part.w, y: part.y + part.h, layer: 'FK_BOX', idx: 2, isFk: true },
      { x: part.x, y: part.y + part.h, layer: 'FK_BOX', idx: 3, isFk: true }
    );
  }
  return nodes;
}

function findNearestPartNode(part, wx, wy, maxDistMm) {
  const nodes = collectPartNodes(part);
  let best = null;
  for (const n of nodes) {
    const d = Math.hypot(n.x - wx, n.y - wy);
    const score = d - (n.isFk ? 0.5 : 0);
    if (d <= maxDistMm && (!best || score < best.score)) {
      best = { ...n, dist: d, score };
    }
  }
  return best;
}

function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!currentSheet) return;
  const { sw, sh, scale, ox, oy } = getCanvasTransform();

  ctx.fillStyle = '#fff';
  ctx.fillRect(ox, oy, sw * scale, sh * scale);
  ctx.strokeStyle = '#111827';
  ctx.lineWidth = 2;
  ctx.strokeRect(ox, oy, sw * scale, sh * scale);

  const ord = orderMap[currentSheet.id] || [];
  const scrapKeys = new Set(scrapItems.map(x => x.key));
  let selectedPart = null;

  (currentSheet.parts || []).forEach(p => {
    const x = ox + p.x * scale;
    const y = oy + (sh - p.y - p.h) * scale;
    const w = p.w * scale;
    const h = p.h * scale;
    const isScrap = scrapKeys.has(`${currentSheet.id}::${p.uid}`);
    const isCut = cutSheetIds.has(currentSheet.id) || cutPartKeys.has(`${currentSheet.id}::${p.uid}`);
    const isSelected = p.uid === selectedPartUid;
    if (isSelected) selectedPart = p;

    ctx.fillStyle = isScrap
      ? 'rgba(220,38,38,0.28)'
      : isCut
        ? 'rgba(15,118,110,0.18)'
        : isSelected
          ? 'rgba(37,99,235,0.20)'
          : 'rgba(37,99,235,0.07)';
    ctx.fillRect(x, y, w, h);

    ctx.strokeStyle = isScrap ? '#dc2626' : isSelected ? '#2563eb' : (p.uid === hoverPartUid ? '#0284c7' : '#1d4ed8');
    ctx.lineWidth = isSelected ? 3.0 : 1.5;
    ctx.strokeRect(x, y, w, h);

    (p.contours || []).forEach(c => {
      const pts = c.points || [];
      if (pts.length < 2) return;
      const isFk = isFkLayerName(c.layer);
      ctx.beginPath();
      pts.forEach((pt, i) => {
        const cx = ox + pt[0] * scale;
        const cy = oy + (sh - pt[1]) * scale;
        i ? ctx.lineTo(cx, cy) : ctx.moveTo(cx, cy);
      });
      ctx.closePath();
      ctx.strokeStyle = isSelected ? (isFk ? '#1d4ed8' : '#ea580c') : (isFk ? '#111827' : '#d97706');
      ctx.lineWidth = isSelected && isFk ? 2.6 : 1.2;
      ctx.stroke();
    });

    const seq = ord.indexOf(p.uid);
    ctx.fillStyle = isSelected ? '#1e3a8a' : '#111827';
    ctx.font = 'bold 12px Arial';
    ctx.fillText(`${seq >= 0 ? 'FK#' + (seq + 1) + ' ' : ''}${p.label}`, x + 4, y + 15);

    const ep = entryMap[p.uid];
    if (ep) {
      const ex = ox + ep.x * scale;
      const ey = oy + (sh - ep.y) * scale;
      ctx.fillStyle = '#dc2626';
      ctx.beginPath();
      ctx.arc(ex, ey, 6.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.6;
      ctx.stroke();
    }
  });

  if (selectedPart) {
    const nodes = collectPartNodes(selectedPart);
    nodes.forEach(n => {
      const nx = ox + n.x * scale;
      const ny = oy + (sh - n.y) * scale;
      const isActive = hoverNode && Math.abs(hoverNode.x - n.x) < 1e-6 && Math.abs(hoverNode.y - n.y) < 1e-6;
      ctx.fillStyle = isActive ? '#f59e0b' : (n.isFk ? '#2563eb' : '#ea580c');
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(nx, ny, isActive ? 7.5 : 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    });

    if (hoverNode) {
      const hx = ox + hoverNode.x * scale;
      const hy = oy + (sh - hoverNode.y) * scale;
      ctx.save();
      ctx.strokeStyle = '#dc2626';
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.arc(hx, hy, 12, 0, Math.PI * 2);
      ctx.stroke();

      const tag = `FK узел: X=${hoverNode.x.toFixed(1)} Y=${hoverNode.y.toFixed(1)}`;
      ctx.font = 'bold 12px Arial';
      const tw = ctx.measureText(tag).width + 12;
      const bx = Math.min(canvas.width - tw - 8, hx + 14);
      const by = Math.max(24, hy - 12);
      ctx.fillStyle = 'rgba(17,24,39,0.92)';
      ctx.fillRect(bx, by - 16, tw, 22);
      ctx.fillStyle = '#fef08a';
      ctx.fillText(tag, bx + 6, by);
      ctx.restore();
    }
  }
}

canvas.addEventListener('mousemove', e => {
  if (!currentSheet) return;
  const { wx, wy, scale } = eventToWorld(e);
  const hit = (currentSheet.parts || []).find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
  const nextHoverUid = hit ? hit.uid : '';
  const snapRadiusMm = Math.max(18, 26 / Math.max(0.05, scale));

  const targetPart = selectedPartUid
    ? (currentSheet.parts || []).find(p => p.uid === selectedPartUid)
    : hit;
  const nextNode = targetPart ? findNearestPartNode(targetPart, wx, wy, snapRadiusMm) : null;

  const changed =
    nextHoverUid !== hoverPartUid ||
    (nextNode?.x !== hoverNode?.x || nextNode?.y !== hoverNode?.y);
  hoverPartUid = nextHoverUid;
  hoverNode = nextNode;
  if (changed) draw();
});

canvas.addEventListener('mouseleave', () => {
  hoverPartUid = '';
  hoverNode = null;
  draw();
});

canvas.addEventListener('click', e => {
  if (!currentSheet) return;
  const { wx, wy, scale } = eventToWorld(e);
  const hit = (currentSheet.parts || []).find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);

  if (scrapMode && hit) { toggleScrapPart(currentSheet, hit); return; }
  if (cutMode && hit) {
    const k = `${currentSheet.id}::${hit.uid}`;
    cutPartKeys.has(k) ? cutPartKeys.delete(k) : cutPartKeys.add(k);
    renderCutLists();
    draw();
    return;
  }

  const selectedPart = (currentSheet.parts || []).find(p => p.uid === selectedPartUid);
  const snapRadiusMm = Math.max(18, 26 / Math.max(0.05, scale));
  const nearNode = selectedPart ? findNearestPartNode(selectedPart, wx, wy, snapRadiusMm) : null;

  if (selectedPart && (nearNode || (e.shiftKey && hit && hit.uid === selectedPart.uid))) {
    entryMap[selectedPart.uid] = nearNode ? { x: nearNode.x, y: nearNode.y } : { x: wx, y: wy };
    draw();
    return;
  }

  if (!hit) return;

  selectedPartUid = hit.uid;
  const ord = orderMap[currentSheet.id] || [];
  if (!ord.includes(hit.uid)) {
    ord.push(hit.uid);
    orderMap[currentSheet.id] = ord;
    renderOrderList();
  }
  hoverNode = findNearestPartNode(hit, wx, wy, snapRadiusMm);
  draw();
});"""

pattern = re.compile(
    r"function draw\(\)\{.*?\ncanvas\.addEventListener\('click'.*?\n",
    re.DOTALL,
)
if not pattern.search(src):
    raise RuntimeError("Не найден блок draw() + canvas click в app.py")

src = pattern.sub(new_canvas_js + "\n", src, count=1)
app_path.write_text(src, encoding="utf-8")
print(f"Готово. Бэкап сохранён в {backup_path}")