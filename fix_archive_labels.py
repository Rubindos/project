from pathlib import Path
import shutil

APP_PATH = Path("app.py")
BACKUP_PATH = Path("app.py.bak_archive")

META_ROUTE = '''@app.get("/api/labels/meta/<sheet_id>")
def api_label_meta(sheet_id: str):
    safe_id = Path(sheet_id).name
    meta_path = OUT_DIR / f"labels_meta_{safe_id}.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sheet = meta.get("sheet") or {}
            ordered_parts = meta.get("ordered_parts") or []
            if sheet and not sheet.get("parts") and ordered_parts:
                sheet = {**sheet, "parts": ordered_parts}
            return jsonify({"sheet": sheet, "ordered_parts": ordered_parts})
        except Exception as exc:
            return jsonify({"message": f"Ошибка чтения метаданных: {exc}"}), 500
    sheet = next((s for s in CACHE.get("sheets", []) if s.get("id") == safe_id), None)
    if sheet:
        return jsonify({"sheet": sheet, "ordered_parts": sheet.get("parts") or []})
    return jsonify({"message": "Метаданные не найдены"}), 404


'''

OLD_SELECT_BRANCH = '''    } else {
      const box = document.getElementById('labelPartsList');
      if (box) box.innerHTML = `<div class="hint">Выбран архивный файл «${escAttr(sheetId)}» — кнопка «Сформировать бирки» возьмёт детали из его сохранённого файла.</div>`;
    }'''

NEW_SELECT_BRANCH = '''    } else {
      const box = document.getElementById('labelPartsList');
      if (box) box.innerHTML = `<div class="hint">Загрузка деталей архивного файла «${escAttr(sheetId)}»...</div>`;
      fetch(`/api/labels/meta/${encodeURIComponent(sheetId)}`)
        .then(r => r.ok ? r.json() : null)
        .then(meta => {
          if (!meta || !meta.sheet) {
            if (box) box.innerHTML = `<div class="hint">Нет метаданных для «${escAttr(sheetId)}». Сформируйте бирки заново во вкладке «Раскрой и слои».</div>`;
            return;
          }
          currentSheet = {
            ...meta.sheet,
            id: meta.sheet.id || sheetId,
            parts: (meta.ordered_parts && meta.ordered_parts.length) ? meta.ordered_parts : (meta.sheet.parts || [])
          };
          renderLabelPartsList();
        })
        .catch(() => {
          if (box) box.innerHTML = `<div class="hint">Не удалось загрузить детали для «${escAttr(sheetId)}».</div>`;
        });
    }'''

def main():
    text = APP_PATH.read_text(encoding="utf-8")
    shutil.copy2(APP_PATH, BACKUP_PATH)

    anchor = '@app.post("/api/labels/rebuild")'
    if anchor not in text:
        raise RuntimeError("Не найден якорь /api/labels/rebuild")
    if '/api/labels/meta/<sheet_id>' not in text:
        text = text.replace(anchor, META_ROUTE + anchor, 1)

    if OLD_SELECT_BRANCH in text:
        text = text.replace(OLD_SELECT_BRANCH, NEW_SELECT_BRANCH, 1)
    else:
        raise RuntimeError("Не найдена ветка архивного файла в selectLabel")

    APP_PATH.write_text(text, encoding="utf-8")
    print(f"Готово. Бэкап: {BACKUP_PATH}")

if __name__ == "__main__":
    main()