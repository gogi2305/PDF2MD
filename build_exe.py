"""Сборка Windows-версии в один файл dist/PDF2MD.exe (PyInstaller).

    pip install -r requirements.txt -r requirements-optional.txt -r requirements-local-ocr.txt pyinstaller
    python build_exe.py [папка_сборки]

Перед сборкой скачиваются модели локального OCR (RapidOCR) для всех языков
документов — они упаковываются в .exe, и он распознаёт без интернета.

По умолчанию сборка идёт в build/ и dist/ рядом со скриптом. Если проект
лежит в OneDrive/Dropbox, укажите папку вне них — иначе облако начнёт
синхронизировать тысячи промежуточных файлов. После сборки запускает самопроверку собранного .exe (--selftest): если в
сборку не попал PyMuPDF, MarkItDown или Tkinter, скрипт завершится ошибкой.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

ARGS = [
    str(ROOT / "app.py"),
    "--name", "PDF2MD",
    "--onefile",
    "--windowed",                      # без консольного окна
    "--noconfirm", "--clean",
    # PyMuPDF и pymupdf4llm: данные и подмодули, которые не находятся автоматически
    "--collect-all", "pymupdf4llm",
    "--collect-all", "pymupdf",
    # MarkItDown (офисные форматы) и его модель определения типа файла
    "--collect-all", "markitdown",
    "--collect-data", "magika",
    "--hidden-import", "socks",        # PySocks — для работы через SOCKS-прокси/VPN
    # Локальный OCR: код, конфиги и заранее скачанные модели (см. _fetch_ocr_models)
    "--collect-all", "rapidocr",
    # Тяжёлое и ненужное в рантайме
    "--exclude-module", "pytest",
    "--exclude-module", "matplotlib",
    # Попадали в сборку только через необязательные/служебные модули зависимостей
    # (pymupdf/layout/presidio, onnxruntime/transformers, тесты shapely) и раздували
    # .exe с ~150 до ~310 МБ; программе не нужны. pandas не исключаем: им MarkItDown читает Excel.
    "--exclude-module", "sklearn",
    "--exclude-module", "scipy",
    "--exclude-module", "onnxruntime.transformers",
]


def _fetch_ocr_models():
    """Скачивает модели RapidOCR для всех языков документов в папку пакета,
    чтобы --collect-all упаковал их в .exe (иначе .exe качал бы их при каждом запуске)."""
    sys.path.insert(0, str(ROOT))
    from pdf2md.constants import DOC_LANGUAGES
    from pdf2md.local_ocr import RapidOcrClient
    for lang in DOC_LANGUAGES:
        RapidOcrClient(lang)


def main() -> int:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT
    paths = ["--distpath", str(out / "dist"), "--workpath", str(out / "build"), "--specpath", str(out)]
    _fetch_ocr_models()
    subprocess.run([sys.executable, "-m", "PyInstaller", *ARGS, *paths], cwd=ROOT, check=True)
    exe = out / "dist" / ("PDF2MD.exe" if sys.platform == "win32" else "PDF2MD")
    report = Path(tempfile.gettempdir()) / "pdf2md_selftest.json"
    report.unlink(missing_ok=True)
    rc = subprocess.run([str(exe), "--selftest", str(report)], timeout=300).returncode
    result = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {"ok": False}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    # В .exe локальный OCR обязан работать, «skipped» допустим только из исходников
    ok = rc == 0 and result.get("ok") and result.get("checks", {}).get("local_rapid") == "ok"
    size_mb = exe.stat().st_size / 1024 / 1024
    print(f"{exe} — {size_mb:.0f} МБ, самопроверка: {'OK' if ok else 'ОШИБКА'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
