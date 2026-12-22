"""Локальное распознавание (pdf2md/local_ocr.py): RapidOCR и Windows OCR.

Большая часть тестов — на заглушках движков, без сети и тяжёлых пакетов.
Два последних запускают настоящие движки и пропускаются, если их нет
(RapidOCR не установлен / не Windows / нет русского языкового пакета).
"""
import queue
import re
import shutil
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

TEXT_ROWS = ["Договор поставки № 47/2026", "ИНН 6671048293 КПП 667101001", "Ёлкина Анастасия Фёдоровна"]


@pytest.fixture()
def tmp(tmp_path):
    yield tmp_path
    shutil.rmtree(tmp_path, ignore_errors=True)


def _make_pdf(path, n_pages, size=(595, 842)):
    import fitz
    doc = fitz.open()
    for i in range(n_pages):
        doc.new_page(width=size[0], height=size[1]).insert_text((72, 72), f"PAGE {i + 1}")
    doc.save(str(path))
    doc.close()


class _FakeResult:
    def __init__(self, items):
        self.boxes = [[(x0, y0), (x1, y0), (x1, y1), (x0, y1)] for x0, y0, x1, y1, _ in items] or None
        self.txts = [t for *_, t in items]


@pytest.fixture()
def fake_rapid(monkeypatch):
    """RapidOcrClient с заглушкой вместо модели: на каждой странице — строка таблицы
    из двух ячеек, пришедших в обратном порядке, и строка ниже."""
    from pdf2md import local_ocr
    calls = []

    def engine(path):
        calls.append(Path(path).name)
        return _FakeResult([(300, 100, 400, 120, "412,50"), (10, 102, 200, 121, "Подшипник 6205"),
                            (10, 200, 300, 220, f"стр {len(calls)}")])

    monkeypatch.setattr(local_ocr.RapidOcrClient, "_get_engine", classmethod(lambda cls, lang: engine))
    return calls


# ---------- сборка строк и рендер ----------

def test_group_lines_merges_cells_left_to_right():
    from pdf2md.local_ocr import group_lines

    items = [(500, 10, 600, 30, "144 375,00"), (0, 12, 200, 31, "Подшипник"), (250, 9, 300, 29, "350"),
             (0, 60, 300, 80, "следующая строка"), (0, 0, 0, 0, "  ")]
    assert group_lines(items) == "Подшипник 350 144 375,00\nследующая строка"


def test_render_dpi_caps_oversized_page_and_upscaled_scan(tmp):
    import fitz
    from PIL import Image
    from pdf2md.local_ocr import MAX_RENDER_SIDE, MIN_RENDER_DPI, page_render_dpi

    doc = fitz.open()
    big = doc.new_page(width=2000, height=3000)                       # огромная страница
    assert max(big.get_pixmap(dpi=page_render_dpi(big)).width,
               big.get_pixmap(dpi=page_render_dpi(big)).height) <= MAX_RENDER_SIDE + 2
    img = tmp / "scan.png"
    Image.new("L", (620, 877), 255).save(img)                          # скан ~75 dpi на A4
    scan = doc.new_page(width=595, height=842)
    scan.insert_image(scan.rect, filename=str(img))
    assert page_render_dpi(scan) == MIN_RENDER_DPI                     # не раздуваем до 300
    plain = doc.new_page(width=595, height=842)
    assert page_render_dpi(plain) == 300


# ---------- RapidOCR ----------

def test_rapid_pdf_gets_page_markers_and_rows(tmp, fake_rapid):
    from pdf2md.ocr_clients import make_client
    from pdf2md.pages import check_pages

    pdf = tmp / "a.pdf"
    _make_pdf(pdf, 3)
    md = make_client("local_rapid", "", "ru", True).parse_pdf(pdf)
    assert check_pages(md, 3)["status"] == "ok"
    assert re.findall(r"page (\d+)", md) == ["1", "2", "3"]
    assert "Подшипник 6205 412,50\nстр 3" in md
    assert fake_rapid == ["p00001.png", "p00002.png", "p00003.png"]


def test_rapid_cancel_stops_between_pages(tmp, fake_rapid):
    from pdf2md.local_ocr import RapidOcrClient

    pdf = tmp / "a.pdf"
    _make_pdf(pdf, 3)
    ev = threading.Event()
    ev.set()
    with pytest.raises(RuntimeError):
        RapidOcrClient("ru").parse_pdf(pdf, cancel_event=ev)
    assert fake_rapid == []


def test_rapid_missing_gives_install_hint(monkeypatch):
    from pdf2md import local_ocr

    monkeypatch.setattr(local_ocr.RapidOcrClient, "_engines", {})
    monkeypatch.setitem(sys.modules, "rapidocr", None)      # import rapidocr → ImportError
    with pytest.raises(RuntimeError, match="requirements-local-ocr.txt"):
        local_ocr.RapidOcrClient("ru")


def test_rapid_language_picks_model(fake_rapid):
    from pdf2md.local_ocr import RapidOcrClient

    assert RapidOcrClient("ru").lang == "cyrillic"
    assert RapidOcrClient("en").lang == "en"
    assert RapidOcrClient("de").lang == "latin"


# ---------- Windows OCR (через заглушку PowerShell) ----------

def _fake_powershell(runs, rows=None, returncode=0, stderr=""):
    def run(cmd, **kw):
        args = dict(zip(cmd[::1], cmd[1:]))
        listing, out_dir = Path(args["-ListFile"]), Path(args["-OutDir"])
        images = listing.read_text(encoding="utf-8").splitlines()
        runs.append(len(images))
        if returncode == 0:
            for i in range(1, len(images) + 1):
                (out_dir / f"{i}.tsv").write_text(
                    "\n".join(rows or ["300\t100\t400\t120\t412,50", "10,5\t102\t200\t121\tПодшипник"]),
                    encoding="utf-8")
        return types.SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)
    return run


def test_windows_batches_pages_and_marks_them(tmp, monkeypatch):
    from pdf2md import local_ocr
    from pdf2md.pages import check_pages

    monkeypatch.setattr(local_ocr.sys, "platform", "win32")
    monkeypatch.setattr(local_ocr, "WINDOWS_BATCH_PAGES", 2)
    runs = []
    monkeypatch.setattr(local_ocr.subprocess, "run", _fake_powershell(runs))
    pdf = tmp / "a.pdf"
    _make_pdf(pdf, 3)
    md = local_ocr.WindowsOcrClient("ru").parse_pdf(pdf)
    assert runs == [2, 1]                                   # пачки по 2 страницы
    assert check_pages(md, 3)["status"] == "ok"
    assert md.count("Подшипник 412,50") == 3                # ячейки собраны в строку


def test_windows_missing_language_is_explained(tmp, monkeypatch):
    from pdf2md import local_ocr

    monkeypatch.setattr(local_ocr.sys, "platform", "win32")
    monkeypatch.setattr(local_ocr.subprocess, "run",
                        _fake_powershell([], returncode=3, stderr="NO_LANG:en-US, de-DE"))
    img = tmp / "a.png"
    img.write_bytes(b"png")
    with pytest.raises(RuntimeError, match="en-US, de-DE"):
        local_ocr.WindowsOcrClient("ru").parse_image(img)


def test_windows_client_refuses_other_os(monkeypatch):
    from pdf2md import local_ocr

    monkeypatch.setattr(local_ocr.sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="Windows"):
        local_ocr.WindowsOcrClient("ru")


# ---------- интеграция с программой ----------

def test_local_services_need_no_key():
    from pdf2md.constants import LOCAL_SERVICES, SERVICES, service_needs_key

    assert set(LOCAL_SERVICES) <= set(SERVICES)
    assert not service_needs_key("local_rapid") and not service_needs_key("local_windows")
    assert service_needs_key("gemini")


def test_convert_with_local_ocr_needs_no_key_and_uses_one_worker(tmp, fake_rapid):
    import json
    from pdf2md import workers

    src = tmp / "src"
    src.mkdir()
    for name in ("a.pdf", "b.pdf"):
        _make_pdf(src / name, 2)
    q = queue.Queue()
    workers.ConvertWorker([src], tmp / "out", "local_rapid", "", {
        "auto_route": False, "make_chunks": False, "assess_quality": True,
        "use_ocr_cache": False, "workers": 4}, q, threading.Event())._run()
    msgs = list(q.queue)
    assert not [m for m in msgs if m[0] == "error"]
    assert any("1" in m[1] and ("поток" in m[1] or "worker" in m[1]) for m in msgs if m[0] == "log"
               and ("Локальный OCR" in m[1] or "Local OCR" in m[1]))
    done = [m[1] for m in msgs if m[0] == "done"][0]
    assert done["processed"] == 2 and done["pages"]["ok"] == 2
    report = json.loads((tmp / "out" / "report.json").read_text(encoding="utf-8"))
    assert {r["pages"]["status"] for r in report} == {"ok"}


# ---------- настоящие движки (пропускаются, если недоступны) ----------

def _russian_page(tmp):
    from PIL import Image, ImageDraw, ImageFont
    font_path = next((p for p in (r"C:\Windows\Fonts\times.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
                                  "/Library/Fonts/Times New Roman.ttf") if Path(p).exists()), None)
    if not font_path:
        pytest.skip("нет шрифта с кириллицей")
    img = Image.new("L", (1700, 700), 255)
    d = ImageDraw.Draw(img)
    for i, row in enumerate(TEXT_ROWS):
        d.text((100, 100 + i * 150), row, font=ImageFont.truetype(font_path, 56), fill=0)
    path = tmp / "page.png"
    img.save(path)
    return path


def _similar(text):
    import difflib
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    return difflib.SequenceMatcher(None, norm(" ".join(TEXT_ROWS)), norm(text)).ratio()


def _numbers_exact(text):
    # Главное для документов — номера и реквизиты, они должны совпасть посимвольно
    return all(n in text for n in ("47/2026", "6671048293", "667101001"))


def test_real_rapidocr_reads_russian(tmp):
    pytest.importorskip("rapidocr")
    from pdf2md.local_ocr import RapidOcrClient
    try:
        text = RapidOcrClient("ru").parse_image(_russian_page(tmp))
    except Exception as e:                    # модели не скачались (нет сети) и т.п.
        pytest.skip(f"RapidOCR недоступен: {e}")
    assert _numbers_exact(text), text
    assert _similar(text) > 0.9, text


@pytest.mark.skipif(sys.platform != "win32", reason="только Windows")
def test_real_windows_ocr_reads_russian(tmp):
    from pdf2md.local_ocr import WindowsOcrClient
    try:
        text = WindowsOcrClient("ru").parse_image(_russian_page(tmp))
    except RuntimeError as e:
        if "ru" in str(e) and ("язык" in str(e) or "language" in str(e)):
            pytest.skip("нет русского языкового пакета OCR в Windows")
        raise
    assert _numbers_exact(text), text
    # Windows OCR слабее: путает «№»→«N2», «Ё»→«Е», регистр аббревиатур — порог ниже
    assert _similar(text) > 0.85, text
