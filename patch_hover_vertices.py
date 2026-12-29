from pathlib import Path
import shutil

APP = Path("app.py")
BAK = Path("app.py.bak_hover")

OLD_BLOCK = """function getCanvasTransform() {
  if (!currentSheet) return { scale: 0.25, ox: 30, oy: 30, sw: 1830, sh: 2750 };
  const sw = currentSheet.sheet_w || 1830, sh = currentSheet.sheet_h || 2750;
  const pad = 36, scale = Math.min((canvas.width - pad * 2) / sw, (canvas.height - pad * 2) / sh);
  return { scale, ox: (canvas.width - sw * scale) / 2, oy: (canvas.height - sh * scale) / 2, sw, sh };
}
function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!currentSheet) return;
  const { scale, ox, oy, sw, sh } = getCanvasTransform();
  ctx.fillStyle = '#ffffff'; ctx.fillRect(ox, oy, sw * scale, sh * scale);
  ctx.strokeStyle = '#111827'; ctx.lineWidth = 2; ctx.strokeRect(ox, oy, sw * scale, sh * scale);

  const ord = orderMap[currentSheet.id] || [];
  const scrapKeys = new Set(scrapItems.map(x => x.key));

  (currentSheet.parts || []).forEach(p => {
    const x = ox + p.x * scale, y = oy + (sh - p.y - p.h) * scale, w = p.w * scale, h = p.h * scale;
    const key = `${currentSheet.id}::${p.uid}`;
    const isScrap = scrapKeys.has(key);
    const isCut = cutSheetIds.has(currentSheet.id) || cutPartKeys.has(key);
    ctx.fillStyle = isScrap ? 'rgba(220,38,38,0.28)' : (isCut ? 'rgba(15,118,110,0.20)' : 'rgba(37,99,235,0.08)');
    ctx.fillRect(x, y, w, h);
    ctx.strokeStyle = isScrap ? '#dc2626' : (isCut ? '#0f766e' : '#1d4ed8');
    ctx.lineWidth = 1.5; ctx.strokeRect(x, y, w, h);

    (p.contours || []).forEach(c => {
      const pts = c.points || [];
      if (pts.length < 2) return;
      ctx.beginPath();
      pts.forEach((pt, i) => { const cx = ox + pt[0] * scale, cy = oy + (sh - pt[1]) * scale; if (i === 0) ctx.moveTo(cx, cy); else ctx.lineTo(cx, cy); });
      ctx.closePath();
      ctx.strokeStyle = String(c.layer || '').toUpperCase().startsWith('FK_') ? '#111827' : '#d97706';
      ctx.lineWidth = 1.2; ctx.stroke();
    });

    const seq = ord.indexOf(p.uid);
    ctx.fillStyle = '#111827'; ctx.font = 'bold 12px Arial';
    ctx.fillText(`${seq >= 0 ? '#' + (seq + 1) + ' ' : ''}${p.label}`, x + 4, y + 15);
    const ep = entryMap[p.uid];
    if (ep) {
      ctx.fillStyle = '#dc2626'; ctx.beginPath();
      ctx.arc(ox + ep.x * scale, oy + (sh - ep.y) * scale, 5, 0, Math.PI * 2); ctx.fill();
    }
  });
}

canvas.addEventListener('click', e => {
  if (!currentSheet) return;
  const rect = canvas.getBoundingClientRect();
  const mx = (e.clientX - rect.left) * (canvas.width / rect.width);
  const my = (e.clientY - rect.top) * (canvas.height / rect.height);
  const { scale, ox, oy, sh } = getCanvasTransform();
  const wx = (mx - ox) / scale, wy = sh - (my - oy) / scale;
  const hit = (currentSheet.parts || []).find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
  if (!hit) return;

  if (scrapMode) { toggleScrapPart(currentSheet, hit); return; }
  if (cutMode) {
    const key = `${currentSheet.id}::${hit.uid}`;
    if (cutPartKeys.has(key)) cutPartKeys.delete(key); else cutPartKeys.add(key);
    renderCutLists(); draw(); return;
  }
  if (e.shiftKey) {
    entryMap[hit.uid] = { x: wx, y: wy };
  } else {
    const ord = orderMap[currentSheet.id] || [];
    if (!ord.includes(hit.uid)) ord.push(hit.uid);
    orderMap[currentSheet.id] = ord;
    renderOrderList();
  }
  draw();
});"""

NEW_BLOCK = """let selectedPartUid = '';
let hoverState = { shift: false, partUid: '', vertex: null, worldX: 0, worldY: 0 };

function getCanvasTransform() {
  if (!currentSheet) return { scale: 0.25, ox: 30, oy: 30, sw: 1830, sh: 2750 };
  const sw = currentSheet.sheet_w || 1830, sh = currentSheet.sheet_h || 2750;
  const pad = 36, scale = Math.min((canvas.width - pad * 2) / sw, (canvas.height - pad * 2) / sh);
  return { scale, ox: (canvas.width - sw * scale) / 2, oy: (canvas.height - sh * scale) / 2, sw, sh };
}

function eventToWorld(e) {
  const rect = canvas.getBoundingClientRect();
  const mx = (e.clientX - rect.left) * (canvas.width / rect.width);
  const my = (e.clientY - rect.top) * (canvas.height / rect.height);
  const { scale, ox, oy, sh } = getCanvasTransform();
  return { mx, my, wx: (mx - ox) / scale, wy: sh - (my - oy) / scale, scale, ox, oy, sh };
}

function collectPartVertices(part) {
  const verts = [];
  (part.contours || []).forEach(c => {
    (c.points || []).forEach(pt => {
      if (Array.isArray(pt) && pt.length >= 2) verts.push({ x: Number(pt[0]), y: Number(pt[1]), layer: c.layer || '' });
    });
  });
  if (!verts.length) {
    verts.push(
      { x: part.x, y: part.y, layer: 'BOX' },
      { x: part.x + part.w, y: part.y, layer: 'BOX' },
      { x: part.x + part.w, y: part.y + part.h, layer: 'BOX' },
      { x: part.x, y: part.y + part.h, layer: 'BOX' }
    );
  }
  return verts;
}

function findNearestVertex(part, wx, wy, maxDistMm = 45) {
  const verts = collectPartVertices(part);
  let best = null;
  let bestDist = Infinity;
  for (const v of verts) {
    const d = Math.hypot(v.x - wx, v.y - wy);
    if (d < bestDist) { bestDist = d; best = v; }
  }
  if (best && bestDist <= maxDistMm) return { ...best, dist: bestDist };
  return null;
}

function draw() {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!currentSheet) return;
  const { scale, ox, oy, sw, sh } = getCanvasTransform();
  ctx.fillStyle = '#ffffff'; ctx.fillRect(ox, oy, sw * scale, sh * scale);
  ctx.strokeStyle = '#111827'; ctx.lineWidth = 2; ctx.strokeRect(ox, oy, sw * scale, sh * scale);

  const ord = orderMap[currentSheet.id] || [];
  const scrapKeys = new Set(scrapItems.map(x => x.key));

  (currentSheet.parts || []).forEach(p => {
    const x = ox + p.x * scale, y = oy + (sh - p.y - p.h) * scale, w = p.w * scale, h = p.h * scale;
    const key = `${currentSheet.id}::${p.uid}`;
    const isScrap = scrapKeys.has(key);
    const isCut = cutSheetIds.has(currentSheet.id) || cutPartKeys.has(key);
    const isSelected = p.uid === selectedPartUid;
    const isHover = p.uid === hoverState.partUid;

    if (isScrap) ctx.fillStyle = 'rgba(220,38,38,0.28)';
    else if (isCut) ctx.fillStyle = 'rgba(15,118,110,0.20)';
    else if (isSelected) ctx.fillStyle = 'rgba(37,99,235,0.22)';
    else if (isHover) ctx.fillStyle = 'rgba(59,130,246,0.14)';
    else ctx.fillStyle = 'rgba(37,99,235,0.08)';
    ctx.fillRect(x, y, w, h);

    ctx.strokeStyle = isScrap ? '#dc2626' : (isCut ? '#0f766e' : (isSelected ? '#2563eb' : (isHover ? '#0284c7' : '#1d4ed8')));
    ctx.lineWidth = isSelected ? 3.0 : (isHover ? 2.2 : 1.5);
    ctx.strokeRect(x, y, w, h);

    (p.contours || []).forEach(c => {
      const pts = c.points || [];
      if (pts.length < 2) return;
      ctx.beginPath();
      pts.forEach((pt, i) => { const cx = ox + pt[0] * scale, cy = oy + (sh - pt[1]) * scale; if (i === 0) ctx.moveTo(cx, cy); else ctx.lineTo(cx, cy); });
      ctx.closePath();
      const isOuter = String(c.layer || '').toUpperCase().startsWith('FK_');
      ctx.strokeStyle = isSelected ? (isOuter ? '#1d4ed8' : '#ea580c') : (isOuter ? '#111827' : '#d97706');
      ctx.lineWidth = isSelected ? 2.2 : 1.2;
      ctx.stroke();
    });

    if (isSelected || (hoverState.shift && isHover)) {
      const verts = collectPartVertices(p);
      verts.forEach(v => {
        const vx = ox + v.x * scale, vy = oy + (sh - v.y) * scale;
        ctx.fillStyle = '#ffffff';
        ctx.strokeStyle = '#1d4ed8';
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.arc(vx, vy, 4.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      });
    }

    const seq = ord.indexOf(p.uid);
    ctx.fillStyle = isSelected ? '#1e3a8a' : '#111827';
    ctx.font = 'bold 12px Arial';
    ctx.fillText(`${seq >= 0 ? '#' + (seq + 1) + ' ' : ''}${p.label}`, x + 4, y + 15);

    const ep = entryMap[p.uid];
    if (ep) {
      const ex = ox + ep.x * scale, ey = oy + (sh - ep.y) * scale;
      ctx.fillStyle = '#dc2626';
      ctx.beginPath();
      ctx.arc(ex, ey, 6, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  });

  if (hoverState.shift && hoverState.vertex) {
    const v = hoverState.vertex;
    const vx = ox + v.x * scale, vy = oy + (sh - v.y) * scale;
    ctx.save();
    ctx.strokeStyle = '#dc2626';
    ctx.lineWidth = 2.4;
    ctx.beginPath();
    ctx.arc(vx, vy, 9, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = '#f59e0b';
    ctx.beginPath();
    ctx.arc(vx, vy, 5, 0, Math.PI * 2);
    ctx.fill();

    const label = `Врезка: X=${v.x.toFixed(1)} Y=${v.y.toFixed(1)}`;
    ctx.font = 'bold 12px Arial';
    const tw = ctx.measureText(label).width + 12;
    const bx = Math.min(canvas.width - tw - 8, vx + 12);
    const by = Math.max(24, vy - 12);
    ctx.fillStyle = 'rgba(17,24,39,0.92)';
    ctx.fillRect(bx, by - 16, tw, 22);
    ctx.fillStyle = '#fef08a';
    ctx.fillText(label, bx + 6, by);
    ctx.restore();
  }
}

canvas.addEventListener('mousemove', e => {
  if (!currentSheet) return;
  const { wx, wy, scale } = eventToWorld(e);
  const hit = (currentSheet.parts || []).find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
  const partUid = hit ? hit.uid : '';
  const snapRadiusMm = Math.max(18, 22 / Math.max(0.05, scale));
  const vertex = (e.shiftKey && hit) ? findNearestVertex(hit, wx, wy, snapRadiusMm) : null;
  const prev = hoverState;
  hoverState = { shift: Boolean(e.shiftKey), partUid, vertex, worldX: wx, worldY: wy };
  if (
    prev.shift !== hoverState.shift ||
    prev.partUid !== hoverState.partUid ||
    (prev.vertex?.x !== vertex?.x || prev.vertex?.y !== vertex?.y)
  ) {
    draw();
  }
});

canvas.addEventListener('mouseleave', () => {
  hoverState = { shift: false, partUid: '', vertex: null, worldX: 0, worldY: 0 };
  draw();
});

canvas.addEventListener('click', e => {
  if (!currentSheet) return;
  const { wx, wy, scale } = eventToWorld(e);
  const hit = (currentSheet.parts || []).find(p => wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h);
  if (!hit) return;

  selectedPartUid = hit.uid;

  if (scrapMode) { toggleScrapPart(currentSheet, hit); return; }
  if (cutMode) {
    const key = `${currentSheet.id}::${hit.uid}`;
    if (cutPartKeys.has(key)) cutPartKeys.delete(key); else cutPartKeys.add(key);
    renderCutLists(); draw(); return;
  }
  if (e.shiftKey) {
    const snapRadiusMm = Math.max(24, 30 / Math.max(0.05, scale));
    const v = findNearestVertex(hit, wx, wy, snapRadiusMm);
    entryMap[hit.uid] = v ? { x: v.x, y: v.y } : { x: wx, y: wy };
  } else {
    const ord = orderMap[currentSheet.id] || [];
    if (!ord.includes(hit.uid)) ord.push(hit.uid);
    orderMap[currentSheet.id] = ord;
    renderOrderList();
  }
  draw();
});"""

def main():
    if not APP.exists():
        raise FileNotFoundError(f"Не найден {APP.resolve()}")
    text = APP.read_text(encoding="utf-8")
    if OLD_BLOCK not in text:
        raise RuntimeError("Не найден целевой блок draw()/click в app.py")
    shutil.copy2(APP, BAK)
    text = text.replace(OLD_BLOCK, NEW_BLOCK, 1)
    APP.write_text(text, encoding="utf-8")
    print(f"Готово. Бэкап: {BAK}")

if __name__ == "__main__":
    main()