from pathlib import Path
import shutil

APP_PATH = Path("app.py")
BACKUP_PATH = Path("app.py.bak_restore")

GOOD_REBUILD_JS = """async function rebuildCurrentLabel() {
  if (!currentLabelFile) {
    document.getElementById('printerStatus').textContent = 'Сначала выберите файл бирок слева.';
    return;
  }
  const part_uids = Array.from(document.querySelectorAll('.label-part-cb:checked')).map(cb => cb.value);
  const cfg = readPrinterSettingsFromUI();
  let mode = 'thermal';
  let layout_mode = cfg.layout_mode || 'two_up';
  if (currentLabelFile.startsWith('labels_bw_')) {
    mode = 'thermal';
    layout_mode = 'two_up';
    document.getElementById('tpLayout').value = 'two_up';
  }
  document.getElementById('printerStatus').textContent = 'Формирование предпросмотра...';
  const res = await fetch('/api/labels/rebuild', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      filename: currentLabelFile,
      mode,
      cols: 3,
      layout_mode,
      thermal_w: cfg.label_w_mm,
      thermal_h: cfg.label_h_mm,
      thermal_dpi: cfg.dpi,
      show_logo: cfg.show_logo,
      show_edges: cfg.show_edges,
      part_uids: part_uids.length ? part_uids : null
    })
  });
  const data = await res.json();
  if (res.ok) {
    const outName = data.filename || currentLabelFile;
    await loadLabelsList();
    const el = Array.from(document.querySelectorAll('#labelsList .file-item')).find(x => x.textContent === outName);
    selectLabel(outName, el || null);
    document.getElementById('printerStatus').textContent = 'Предпросмотр обновлён.';
  } else {
    document.getElementById('printerStatus').textContent = data.message || 'Ошибка';
  }
}
"""

def main() -> None:
    if not APP_PATH.exists():
        raise FileNotFoundError(f"Не найден {APP_PATH.resolve()}")

    text = APP_PATH.read_text(encoding="utf-8")
    shutil.copy2(APP_PATH, BACKUP_PATH)

    # 1. Восстанавливаем rebuildCurrentLabel перед savePrinterSettings()
    anchor = "async function savePrinterSettings()"
    if "async function rebuildCurrentLabel(" not in text:
        if anchor not in text:
            raise RuntimeError("Не найден якорь savePrinterSettings() для вставки rebuildCurrentLabel")
        text = text.replace(anchor, GOOD_REBUILD_JS + "\n" + anchor, 1)
        print("Восстановлена функция rebuildCurrentLabel().")
    else:
        print("rebuildCurrentLabel() уже присутствует.")

    # 2. Страхуем labelCols в exportNC()
    old_cols = "document.getElementById('labelCols').value"
    new_cols = "(document.getElementById('labelCols')?.value || '3')"
    n_cols = text.count(old_cols)
    if n_cols:
        text = text.replace(old_cols, new_cols)
        print(f"Исправлено обращений к labelCols: {n_cols}")

    APP_PATH.write_text(text, encoding="utf-8")
    print(f"Готово. Бэкап: {BACKUP_PATH}")

if __name__ == "__main__":
    main()