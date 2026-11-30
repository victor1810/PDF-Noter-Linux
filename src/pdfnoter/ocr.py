"""Tesseract-backed OCR helpers built on PyMuPDF.

PyMuPDF calls Tesseract internally (via ``Pixmap.pdfocr_tobytes``), so no
extra Python package is required — only the Tesseract binaries and its
``tessdata`` language files. Recognised words are written back into the PDF
as an *invisible* text layer, which makes scanned pages searchable and
allows text annotations to snap to words.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz


DEFAULT_LANGUAGE = "rus+eng"


class OcrUnavailable(RuntimeError):
    """Raised when Tesseract or its language data cannot be found."""


def _bundled_tessdata() -> Path:
    """Folder shipped next to the app (also works inside PyInstaller)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path.cwd())) / "tessdata"
    return Path(__file__).resolve().parents[2] / "tessdata"


def _ascii_path(folder: Path) -> str:
    """Tesseract's C core cannot always open paths with non-ASCII characters.

    System folders on Debian/Ubuntu are ASCII, but a source checkout may live
    under a user name with Cyrillic letters. In that case we mirror the data
    into a short, writable cache directory.
    """
    try:
        str(folder).encode("ascii")
        return str(folder)
    except UnicodeEncodeError:
        pass

    for cache in (
        Path("/tmp/pdf-noter-tessdata"),
        Path("C:/ProgramData/PDFNoter/tessdata"),
    ):
        try:
            cache.mkdir(parents=True, exist_ok=True)
            for source in folder.glob("*.traineddata"):
                target = cache / source.name
                if not target.exists() or target.stat().st_size != source.stat().st_size:
                    shutil.copy2(source, target)
            return str(cache)
        except OSError:
            continue
    return str(folder)


def _has_languages(folder: Path, required: set[str] | None) -> bool:
    if not folder.is_dir() or not any(folder.glob("*.traineddata")):
        return False
    if not required:
        return True
    installed = {path.stem for path in folder.glob("*.traineddata")}
    return required.issubset(installed)


def find_tessdata(
    explicit: str | None = None, required: set[str] | None = None
) -> str | None:
    """Locate a folder containing ``*.traineddata`` files.

    When ``required`` language codes are given, prefer a folder that has all
    of them (e.g. a system package with Russian data over a bare English one).
    """
    candidates: list[str | Path] = []
    if explicit:
        candidates.append(explicit)

    env = os.environ.get("TESSDATA_PREFIX")
    if env:
        candidates += [env, Path(env) / "tessdata"]

    try:  # PyMuPDF's own lookup (honours TESSDATA_PREFIX / registry)
        found = fitz.get_tessdata()
        if found:
            candidates.append(found)
    except Exception:
        pass

    # Standard locations of the Debian/Ubuntu Tesseract packages.
    candidates += [
        Path("/usr/share/tesseract-ocr/5/tessdata"),
        Path("/usr/share/tesseract-ocr/4.00/tessdata"),
        Path("/usr/share/tesseract-ocr/tessdata"),
        Path("/usr/share/tessdata"),
        Path("/usr/local/share/tessdata"),
        Path.home() / ".local" / "share" / "tessdata",
    ]

    executable = shutil.which("tesseract")
    if executable:
        binary = Path(executable).resolve()
        candidates.append(binary.parent / "tessdata")
        candidates.append(binary.parent.parent / "share" / "tessdata")

    # Last resort: data shipped with the .deb or the source checkout.
    candidates.append(_bundled_tessdata())

    for candidate in candidates:
        folder = Path(candidate)
        if _has_languages(folder, required):
            return _ascii_path(folder)
    return None


def available_languages(tessdata: str | None = None) -> list[str]:
    """Return language codes installed in ``tessdata``."""
    folder = find_tessdata(tessdata)
    if folder is None:
        return []
    return sorted(path.stem for path in Path(folder).glob("*.traineddata"))


def check_language(language: str, tessdata: str | None = None) -> str:
    """Verify requested languages and return the tessdata folder to use."""
    requested = {code for code in language.split("+") if code}
    folder = find_tessdata(tessdata, required=requested)
    if folder is not None:
        return folder

    any_folder = find_tessdata(tessdata)
    if any_folder is None:
        raise OcrUnavailable(
            "Tesseract/tessdata не найден. Установите пакеты Debian/Ubuntu:\n"
            "sudo apt install tesseract-ocr tesseract-ocr-rus"
        )
    installed = set(available_languages(any_folder))
    missing = sorted(requested - installed)
    raise OcrUnavailable(
        "Не найдены языковые данные: " + ", ".join(missing) + f"\nПапка: {any_folder}"
    )


def _unicode_font() -> str | None:
    """A Linux font with Cyrillic glyphs (DejaVu covers Russian out of the box)."""
    font_dirs = [
        Path("/usr/share/fonts/truetype/dejavu"),
        Path("/usr/share/fonts/truetype/liberation2"),
        Path("/usr/share/fonts/truetype/freefont"),
        Path(os.environ.get("FONT_DIR", "/usr/share/fonts/truetype")),
    ]
    names = ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "FreeSans.ttf")
    for folder in font_dirs:
        for name in names:
            path = folder / name
            if path.is_file():
                return str(path)
    return None


def add_text_layer(page: fitz.Page, words, fontfile: str | None = None) -> int:
    """Insert invisible text at recognised word boxes. Returns word count.

    ``render_mode=3`` is PDF's "neither fill nor stroke" mode: the text is
    present for search/copy but not drawn, so the scan looks unchanged.
    """
    if not words:
        return 0

    fontfile = fontfile or _unicode_font()
    try:
        measuring_font = fitz.Font(fontfile=fontfile) if fontfile else fitz.Font(fontname="helv")
    except Exception:
        measuring_font = fitz.Font(fontname="helv")

    inserted = 0
    for item in words:
        x0, y0, x1, y1, text = item[:5]
        text = str(text).strip()
        width = float(x1) - float(x0)
        if not text or width <= 0:
            continue

        base_size = 11.0
        measured = measuring_font.text_length(text, fontsize=base_size)
        fontsize = base_size * width / max(measured, 0.1)
        fontsize = max(3.0, min(72.0, fontsize))
        baseline = float(y1) - 0.12 * (float(y1) - float(y0))

        try:
            kwargs = dict(
                fontsize=fontsize,
                fontname="ocrcyr" if fontfile else "helv",
                render_mode=3,
                overlay=True,
            )
            if fontfile:
                kwargs["fontfile"] = fontfile
            page.insert_text((float(x0), baseline), text, **kwargs)
            inserted += 1
        except Exception:
            # One bad glyph must not abort the whole page.
            continue
    return inserted


def ocr_page(
    page: fitz.Page,
    language: str = DEFAULT_LANGUAGE,
    tessdata: str | None = None,
    dpi: int = 300,
    force: bool = False,
) -> int:
    """OCR one page and add an invisible text layer. Returns inserted words.

    Pages that already contain legible digital text are skipped unless
    ``force=True`` (avoids duplicating the existing text layer).
    """
    if not force and page.get_text().strip():
        return 0

    folder = check_language(language, tessdata)
    textpage = page.get_textpage_ocr(
        language=language,
        tessdata=folder,
        dpi=dpi,
        full=True,
    )
    return add_text_layer(page, textpage.extractWORDS())
