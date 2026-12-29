from pathlib import Path
import re
import shutil

TARGET = Path("app.py")
BACKUP = Path("app_2.py.bak_clean")


def main() -> None:
    if not TARGET.exists():
        raise FileNotFoundError(f"Не найден {TARGET.resolve()}")

    text = TARGET.read_text(encoding="utf-8")
    shutil.copy2(TARGET, BACKUP)

    # 1. Удаляем первый (старый) дубликат rebuildCurrentLabel с labelMode / toggleThermalControls
    old_rebuild_re = re.compile(
        r"async function rebuildCurrentLabel\(\)\s*\{.*?document\.getElementById\('labelMode'\).*?\n\}\n?",
        re.DOTALL,
    )
    text, n_rebuild_removed = old_rebuild_re.subn("", text, count=1)

    # 2. Защищаем обращение к labelCols в exportNC()
    old_cols = "label_cols: parseInt(document.getElementById('labelCols').value || '3', 10),"
    new_cols = "label_cols: parseInt(document.getElementById('labelCols')?.value || '3', 10),"
    n_cols_fixed = text.count(old_cols)
    text = text.replace(old_cols, new_cols)

    # 3. Убираем оставшиеся обращения к несуществующим элементам термо-блока
    text = re.sub(r"document\.getElementById\('labelMode'\)\.value\s*=\s*'thermal';\s*", "", text)
    text = re.sub(r"\s*toggleThermalControls\(\);\s*", "\n", text)

    # 4. Проверяем, что остался ровно один rebuildCurrentLabel
    remaining = len(re.findall(r"async function rebuildCurrentLabel\(", text))

    TARGET.write_text(text, encoding="utf-8")
    print(f"Бэкап: {BACKUP}")
    print(f"Удалено старых rebuildCurrentLabel: {n_rebuild_removed}")
    print(f"Исправлено обращений к labelCols: {n_cols_fixed}")
    print(f"Осталось rebuildCurrentLabel: {remaining}")


if __name__ == "__main__":
    main()