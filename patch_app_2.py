from pathlib import Path
import sys

target = Path(sys.argv[1] if len(sys.argv) > 1 else "app_2.py")
if not target.exists():
    print(f"Файл не найден: {target}")
    sys.exit(1)

text = target.read_text(encoding="utf-8")

old_block = """        if bl < 1e-6:
            out.append((p1[0] + n1x * offset, p1[1] + n1y * offset))
        else:
            sc = min(abs(offset) * 2.0 / bl, abs(offset) * 2.5)
            if offset < 0:
                sc = -sc
            out.append((p1[0] + bx * sc, p1[1] + by * sc))"""

new_block = """        bl_sq = bx * bx + by * by
        if bl_sq < 1e-6:
            out.append((p1[0] + n1x * offset, p1[1] + n1y * offset))
        else:
            sc = (2.0 * offset) / bl_sq
            max_sc = abs(offset) * 3.0
            if abs(sc) > max_sc:
                sc = math.copysign(max_sc, sc)
            out.append((p1[0] + bx * sc, p1[1] + by * sc))"""

if old_block not in text:
    print("Не найден старый блок offset_poly_outward в", target)
    sys.exit(1)

# Also replace `bl = math.hypot(bx, by)` right before the block
old_prefix = "        bx, by = n1x + n2x, n1y + n2y\n        bl = math.hypot(bx, by)\n" + old_block
new_prefix = "        bx, by = n1x + n2x, n1y + n2y\n" + new_block

if old_prefix in text:
    patched = text.replace(old_prefix, new_prefix, 1)
else:
    patched = text.replace(old_block, new_block, 1)

backup = target.with_suffix(".py.bak")
backup.write_text(text, encoding="utf-8")
target.write_text(patched, encoding="utf-8")
print(f"Готово! Бэкап: {backup}, обновлён: {target}")
