"""Image sources for Linux: files, clipboard data and SANE scanners.

Everything is converted to :class:`PySide6.QtGui.QImage` first, then into PDF
pages at a sane physical size. PyMuPDF is used for the final embedding so no
extra imaging dependency is required.

Scanners are reached through SANE (``scanimage``). This covers USB flatbeds as
well as network MFPs via the ``hpaio`` backend, e.g. HP LaserJet MFP M132fn.
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime
from pathlib import Path

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage, QImageReader

IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".webp",
}
IMAGE_FILTER = (
    "Изображения (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.gif *.webp);;"
    "Все файлы (*.*)"
)
DEFAULT_DPI = 150.0
DEFAULT_SCAN_DPI = 300
SCANIMAGE = "scanimage"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ImageSourceError(RuntimeError):
    """Raised when an image source cannot provide usable data."""


class ImageSourceCancelled(ImageSourceError):
    """Raised when the user cancels a scanner/camera dialog."""


class ScanResult(list):
    """List of scanned files plus the scanner's resolution, when known."""

    def __init__(self, paths: list[Path], dpi: float | None = None) -> None:
        super().__init__(paths)
        self.dpi = dpi


def is_image_path(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def read_images(path: str | Path) -> list[QImage]:
    """Read one or more frames (e.g. a multipage TIFF) from ``path``."""
    reader = QImageReader(str(path))
    images: list[QImage] = []
    while True:
        image = reader.read()
        if image.isNull():
            break
        images.append(image.copy())
        if not reader.jumpToNextImage():
            break
    if not images:
        raise ImageSourceError(
            f"Не удалось прочитать изображение «{Path(path).name}»: "
            f"{reader.errorString() or 'неизвестный формат'}"
        )
    return images


def image_dpi(image: QImage) -> float:
    """Use embedded DPI when present, otherwise assume 150 dpi."""
    x = image.dotsPerMeterX()
    y = image.dotsPerMeterY()
    if x <= 0 or y <= 0:
        return DEFAULT_DPI
    dpi = (x * 0.0254 + y * 0.0254) / 2.0
    return max(36.0, min(1200.0, dpi))


def qimage_to_pixmap(image: QImage) -> fitz.Pixmap:
    """Convert a Qt image to a PyMuPDF pixmap via an in-memory PNG buffer."""
    if image.isNull():
        raise ImageSourceError("Пустое изображение")
    if image.format() != QImage.Format.Format_RGB888:
        image = image.convertToFormat(QImage.Format.Format_RGB888)
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        buffer.close()
        raise ImageSourceError("Не удалось закодировать изображение в PNG")
    data = bytes(buffer.data())
    buffer.close()
    # PyMuPDF 1.28 accepts image bytes only as a positional argument.
    return fitz.Pixmap(data)


def insert_images(
    doc: fitz.Document,
    images: list[QImage],
    index: int,
    dpi: float | None = None,
) -> int:
    """Insert ``images`` starting at zero-based ``index``; return page count."""
    inserted = 0
    for offset, image in enumerate(images):
        pixmap = qimage_to_pixmap(image)
        resolution = dpi if dpi and dpi > 0 else image_dpi(image)
        width = max(1.0, pixmap.width * 72.0 / resolution)
        height = max(1.0, pixmap.height * 72.0 / resolution)
        page = doc.new_page(pno=index + offset, width=width, height=height)
        page.insert_image(page.rect, pixmap=pixmap, keep_proportion=True)
        inserted += 1
    return inserted


# -- SANE scanners ---------------------------------------------------------
_DEVICE_LINE = re.compile(r"device\s+`([^']+)'\s+is\s+(?:a|an)\s+(.+)", re.IGNORECASE)


def _friendly_label(device_id: str, description: str) -> str:
    """Turn ``hpaio:/net/HP_LaserJet_MFP_M132fn?ip=192.168.1.10`` into a name."""
    if device_id.startswith("hpaio:"):
        body = device_id.split(":", 1)[1]
        model_part, _, query = body.partition("?")
        model = model_part.rstrip("/").split("/")[-1].replace("_", " ")
        address = ""
        for part in query.split("&"):
            if part.startswith("ip="):
                address = part[3:]
                break
        return f"{model} ({address})" if address else model
    return description or device_id


def parse_scanimage_devices(output: str) -> list[dict]:
    """Parse ``scanimage -L`` output into discoverable scanner records."""
    devices: list[dict] = []
    seen: set[str] = set()
    for line in output.splitlines():
        match = _DEVICE_LINE.search(line.strip())
        if match is None:
            continue
        device_id = match.group(1).strip()
        if not device_id or device_id in seen:
            continue
        seen.add(device_id)
        description = match.group(2).strip()
        devices.append(
            {
                "id": device_id,
                "name": description,
                "label": _friendly_label(device_id, description),
            }
        )
    return devices


def list_scanners() -> list[dict]:
    """Return SANE scanners with friendly labels (network MFPs included)."""
    try:
        completed = subprocess.run(
            [SCANIMAGE, "-L"], capture_output=True, text=True, timeout=30
        )
    except FileNotFoundError as exc:
        raise ImageSourceError(
            "SANE не найден. Установите: sudo apt install sane-utils"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ImageSourceError("Поиск сканеров занял слишком много времени") from exc

    output = (completed.stdout or "") + (completed.stderr or "")
    devices = parse_scanimage_devices(output)
    if devices:
        return devices
    if completed.returncode != 0:
        detail = output.strip() or f"код ошибки {completed.returncode}"
        raise ImageSourceError(f"Ошибка при поиске сканеров: {detail}")
    return []


def split_png_streams(data: bytes) -> list[bytes]:
    """Split one or more concatenated PNG images from ``scanimage`` stdout."""
    starts = [
        index
        for index in range(len(data))
        if data.startswith(PNG_SIGNATURE, index)
    ]
    streams: list[bytes] = []
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < len(starts) else len(data)
        chunk = data[start:end]
        iend = chunk.rfind(b"IEND")
        if iend >= 0:
            chunk = chunk[: iend + 8]  # 'IEND' + 4-byte CRC
        if len(chunk) > len(PNG_SIGNATURE) + 8:
            streams.append(chunk)
    return streams


def _run_scan(args: list[str], timeout: int) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run([SCANIMAGE, *args], capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ImageSourceError(
            "SANE не найден. Установите: sudo apt install sane-utils"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ImageSourceError("Сканер не ответил вовремя") from exc


def scan_via_sane(
    output_dir: str | Path,
    device_id: str | None = None,
    dpi: int = DEFAULT_SCAN_DPI,
    timeout: int = 300,
) -> ScanResult:
    """Scan with SANE into ``output_dir`` and return the created image files."""
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    base: list[str] = []
    if device_id:
        base += ["--device-id", device_id]

    # Some devices reject --mode or --resolution. Retry with a minimal command
    # and keep the images even if we cannot honour the requested DPI.
    attempts = [
        base + ["--format", "png", "--resolution", str(int(dpi)), "--mode", "Color"],
        base + ["--format", "png", "--resolution", str(int(dpi))],
        base + ["--format", "png"],
    ]
    completed: subprocess.CompletedProcess[bytes] | None = None
    used_dpi: float | None = float(dpi)
    errors: list[str] = []
    for number, args in enumerate(attempts):
        completed = _run_scan(args, timeout)
        if completed.returncode == 0:
            if number >= 1:
                used_dpi = None
            break
        errors.append(
            completed.stderr.decode("utf-8", "replace").strip() or f"код {completed.returncode}"
        )
    else:
        raise ImageSourceError("Ошибка сканирования: " + (errors[-1] or "неизвестная"))

    streams = split_png_streams(completed.stdout or b"")
    if not streams:
        raise ImageSourceError("Сканер не вернул изображения PNG")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    paths: list[Path] = []
    for number, data in enumerate(streams):
        suffix = "" if number == 0 else f"_{number}"
        path = folder / f"scan_{stamp}{suffix}.png"
        path.write_bytes(data)
        paths.append(path)
    return ScanResult(paths, dpi=used_dpi)
