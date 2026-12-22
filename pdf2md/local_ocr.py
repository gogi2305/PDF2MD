"""Локальное распознавание — без интернета и API-ключей, документы не покидают компьютер.

Два движка с тем же интерфейсом, что у облачных клиентов (parse_pdf / parse_image):
  * RapidOCR (PP-OCRv5, модель для кириллицы) — точнее, ~20–40 с на страницу на обычном ноутбуке;
    ставится из requirements-local-ocr.txt, модели (~20 МБ) скачиваются при первом запуске;
  * встроенный OCR Windows 10/11 (Windows.Media.Ocr) — быстрее (~2 с), но слабее на
    плохих копиях и таблицах; ничего не ставится, нужен языковой пакет Windows.

PDF распознаётся постранично (страницы рендерятся в картинки), поэтому каждая
страница получает метку <!-- page N --> и сверка страниц в отчёте точная.
"""

import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from .messages import tr
from .pages import page_marker

RENDER_DPI = 300           # 200–300 dpi — оптимум для обоих движков
WINDOWS_BATCH_PAGES = 20   # страниц на один запуск PowerShell (между пачками проверяется отмена)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Язык документов → модель распознавания RapidOCR
_RAPID_LANG = {"ru": "cyrillic", "uk": "cyrillic", "en": "en", "de": "latin", "fr": "latin", "es": "latin"}


def group_lines(items):
    """Собирает фрагменты текста (x0, y0, x1, y1, text) в строки страницы.

    Движки возвращают фрагменты, а не строки: ячейки одной строки таблицы приходят
    отдельно. Фрагменты, чьи центры по вертикали ближе ~0.6 высоты строки, — одна
    строка; внутри строки порядок слева направо.
    """
    rows = []
    for x0, y0, x1, y1, text in sorted(items, key=lambda i: (i[1] + i[3]) / 2):
        text = (text or "").strip()
        if not text:
            continue
        y, h = (y0 + y1) / 2, max(1.0, y1 - y0)
        if rows and abs(y - rows[-1]["y"]) <= 0.6 * max(h, rows[-1]["h"]):
            rows[-1]["cells"].append((x0, text))
        else:
            rows.append({"y": y, "h": h, "cells": [(x0, text)]})
    return "\n".join(" ".join(t for _, t in sorted(r["cells"])) for r in rows)


MAX_RENDER_SIDE = 3508     # длинная сторона A4 при 300 dpi
MIN_RENDER_DPI = 150       # мельче — буквы распадаются у обоих движков


def page_render_dpi(page, dpi=RENDER_DPI):
    """dpi для рендера страницы. Не больше A4@300 dpi по длинной стороне
    (нестандартно большая страница иначе раздувается в десятки мегапикселей),
    а если страница — один скан, не растягиваем его сильно больше собственного
    разрешения: увеличенная размытая картинка распознаётся хуже исходной."""
    longest_pt = max(page.rect.width, page.rect.height) or 1
    dpi = min(dpi, MAX_RENDER_SIDE * 72 / longest_pt)
    images = page.get_images(full=True)
    if len(images) == 1:
        xref, img_w = images[0][0], images[0][2]
        rects = page.get_image_rects(xref)
        if rects and rects[0].width > 0:
            native = img_w / rects[0].width * 72
            dpi = min(dpi, max(MIN_RENDER_DPI, native))
    return round(max(dpi, 72))   # PyMuPDF принимает только целое


def render_pdf_pages(pdf_path, dest_dir, dpi=RENDER_DPI):
    """По одной отдаёт PNG страниц PDF (в оттенках серого), не держа все в памяти."""
    import fitz
    with fitz.open(str(pdf_path)) as doc:
        for i in range(doc.page_count):
            out = Path(dest_dir) / f"p{i + 1:05d}.png"
            page = doc[i]
            page.get_pixmap(dpi=page_render_dpi(page, dpi), colorspace=fitz.csGRAY).save(str(out))
            yield out


def _check_cancel(cancel_event):
    if cancel_event and cancel_event.is_set():
        raise RuntimeError(tr("cancelled"))


class RapidOcrClient:
    """RapidOCR на onnxruntime. Модель загружается один раз на процесс и на язык."""

    _engines = {}
    _lock = threading.Lock()

    def __init__(self, language="ru"):
        self.lang = _RAPID_LANG.get(language, "cyrillic")
        self.engine = self._get_engine(self.lang)

    @classmethod
    def _get_engine(cls, lang):
        with cls._lock:
            if lang not in cls._engines:
                try:
                    from rapidocr import RapidOCR
                    from rapidocr.utils.typings import LangRec, ModelType, OCRVersion
                except ImportError:
                    raise RuntimeError(tr("local_rapid_missing"))
                # RapidOCR пишет в консоль каждый шаг загрузки моделей — оставляем только предупреждения
                import logging
                logging.getLogger("RapidOCR").setLevel(logging.WARNING)
                # Кириллические модели есть у PP-OCRv5 только в варианте mobile
                cls._engines[lang] = RapidOCR(params={
                    "Rec.lang_type": LangRec(lang),
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.model_type": ModelType.MOBILE,
                })
            return cls._engines[lang]

    def _ocr_image(self, path) -> str:
        with self._lock:   # конвейер RapidOCR не гарантирует потокобезопасность
            res = self.engine(str(path))
        if res is None or res.boxes is None:
            return ""
        items = []
        for box, text in zip(res.boxes, res.txts):
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            items.append((min(xs), min(ys), max(xs), max(ys), text))
        return group_lines(items)

    def parse_pdf(self, pdf_path, cancel_event=None):
        parts = []
        with tempfile.TemporaryDirectory() as d:
            for n, png in enumerate(render_pdf_pages(pdf_path, d), 1):
                _check_cancel(cancel_event)
                parts.append(f"{page_marker(n)}\n\n{self._ocr_image(png)}".rstrip())
                png.unlink()
        return "\n\n".join(parts)

    def parse_image(self, image_path, cancel_event=None):
        _check_cancel(cancel_event)
        return self._ocr_image(image_path)


# PowerShell 5.1 есть в любой Windows 10/11 и даёт доступ к Windows.Media.Ocr без
# сторонних пакетов. Скрипт получает список картинок и для каждой пишет файл
# «x0<TAB>y0<TAB>x1<TAB>y1<TAB>текст» — строки собирает group_lines, как у RapidOCR.
_WINDOWS_OCR_PS = r"""
param([string]$ListFile, [string]$OutDir, [string]$Lang)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(); $task.Result }
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new($Lang))
if ($null -eq $engine) {
    $have = ([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) -join ', '
    [Console]::Error.WriteLine("NO_LANG:" + $have); exit 3
}
$utf8 = New-Object System.Text.UTF8Encoding($false)
$i = 0
foreach ($path in [System.IO.File]::ReadAllLines($ListFile, $utf8)) {
    $i++
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $rows = foreach ($line in $result.Lines) {
        $r = $line.Words | ForEach-Object { $_.BoundingRect }
        $x0 = ($r | Measure-Object -Property X -Minimum).Minimum
        $y0 = ($r | Measure-Object -Property Y -Minimum).Minimum
        $x1 = ($r | ForEach-Object { $_.X + $_.Width } | Measure-Object -Maximum).Maximum
        $y1 = ($r | ForEach-Object { $_.Y + $_.Height } | Measure-Object -Maximum).Maximum
        "{0}`t{1}`t{2}`t{3}`t{4}" -f $x0, $y0, $x1, $y1, $line.Text
    }
    [System.IO.File]::WriteAllLines((Join-Path $OutDir "$i.tsv"), [string[]]@($rows), $utf8)
    $stream.Dispose()
}
"""


class WindowsOcrClient:
    """Встроенный OCR Windows через PowerShell — без установки пакетов."""

    def __init__(self, language="ru"):
        if sys.platform != "win32":
            raise RuntimeError(tr("local_win_only"))
        self.lang = language or "ru"

    def _ocr_images(self, images):
        """Распознаёт список картинок одним запуском PowerShell, возвращает тексты."""
        if not images:
            return []
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            script, listing = d / "ocr.ps1", d / "list.txt"
            script.write_text(_WINDOWS_OCR_PS, encoding="utf-8-sig")  # BOM: PowerShell 5.1 читает как UTF-8
            listing.write_text("\n".join(str(Path(p).resolve()) for p in images), encoding="utf-8")
            try:
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                     "-File", str(script), "-ListFile", str(listing), "-OutDir", str(d), "-Lang", self.lang],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    stdin=subprocess.DEVNULL, timeout=60 + 15 * len(images), creationflags=_NO_WINDOW)
            except FileNotFoundError:
                raise RuntimeError(tr("local_win_only"))
            except subprocess.TimeoutExpired:
                raise RuntimeError(tr("local_win_failed", details="timeout"))
            if r.returncode == 3 and "NO_LANG:" in r.stderr:
                have = r.stderr.split("NO_LANG:", 1)[1].strip().splitlines()[0]
                raise RuntimeError(tr("local_win_no_lang", lang=self.lang, available=have or "—"))
            if r.returncode != 0:
                lines = [l for l in (r.stderr or r.stdout).splitlines() if l.strip()]
                raise RuntimeError(tr("local_win_failed", details=" | ".join(lines[:2])[:300]))
            texts = []
            for i in range(1, len(images) + 1):
                out = d / f"{i}.tsv"
                items = []
                if out.exists():
                    for line in out.read_text(encoding="utf-8").splitlines():
                        parts = line.split("\t", 4)
                        if len(parts) == 5:
                            x0, y0, x1, y1 = (float(v.replace(",", ".")) for v in parts[:4])
                            items.append((x0, y0, x1, y1, parts[4]))
                texts.append(group_lines(items))
            return texts

    def parse_pdf(self, pdf_path, cancel_event=None):
        parts, batch, n = [], [], 0
        with tempfile.TemporaryDirectory() as d:
            def flush():
                for i, text in enumerate(self._ocr_images(batch)):
                    parts.append(f"{page_marker(n - len(batch) + i + 1)}\n\n{text}".rstrip())
                for p in batch:
                    p.unlink()
                batch.clear()
            for png in render_pdf_pages(pdf_path, d):
                _check_cancel(cancel_event)
                n += 1
                batch.append(png)
                if len(batch) >= WINDOWS_BATCH_PAGES:
                    flush()
            flush()
        return "\n\n".join(parts)

    def parse_image(self, image_path, cancel_event=None):
        _check_cancel(cancel_event)
        return self._ocr_images([image_path])[0]
