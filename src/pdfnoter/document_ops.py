"""Pure PDF helpers shared by the viewer and the dock panels.

No Qt imports here: these functions are easy to unit-test and keep the GUI
layer focused on presentation. Coordinates are PDF page coordinates in points,
with the origin in the top-left corner, matching :mod:`pdfnoter.annotations`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from .annotations import Rect


@dataclass(frozen=True)
class SearchMatch:
    """One text occurrence found on a page."""

    page: int
    rect: fitz.Rect

    @property
    def key(self) -> tuple[int, float, float]:
        return (self.page, round(self.rect.y0, 2), round(self.rect.x0, 2))


def page_text(page: fitz.Page) -> str:
    """Return all extractable text of a page."""
    return page.get_text("text")


def text_in_rect(page: fitz.Page, rect: Rect) -> str:
    """Text of words whose boxes are contained in ``rect``.

    Using whole words avoids cutting glyphs in half when the user drags a
    selection rectangle roughly around a line of text.
    """
    box = rect.to_fitz()
    words = [
        word[4]
        for word in page.get_text("words")
        if fitz.Rect(word[:4]).intersects(box)
    ]
    return " ".join(words)


def search_document(
    doc: fitz.Document,
    term: str,
    case_sensitive: bool = False,
    whole_words: bool = False,
    page_indices: list[int] | None = None,
) -> list[SearchMatch]:
    """Search text across pages, optionally with case/whole-word options."""
    needle = term.strip()
    if not needle:
        return []
    pattern = re.escape(needle)
    if whole_words:
        pattern = rf"\b{pattern}\b"
    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(pattern, flags)

    indices = page_indices
    if indices is None:
        indices = list(range(len(doc)))

    found: list[SearchMatch] = []
    for index in indices:
        if not (0 <= index < len(doc)):
            continue
        page = doc.load_page(index)

        if not case_sensitive and not whole_words:
            for rect in page.search_for(needle):
                found.append(SearchMatch(index, rect))
            continue

        # PyMuPDF's built-in search is case-insensitive. For strict modes we
        # match words on each text line and keep their bounding boxes.
        lines: dict[tuple[int, int, int], list[tuple[str, fitz.Rect]]] = {}
        for word in page.get_text("words"):
            key = (word[5], word[6], round(word[1], 1))
            lines.setdefault(key, []).append((word[4], fitz.Rect(word[:4])))

        for entries in lines.values():
            entries.sort(key=lambda item: item[1].x0)
            chunks: list[str] = []
            spans: list[tuple[int, int, fitz.Rect]] = []
            cursor = 0
            for text, rect in entries:
                chunks.append(text)
                spans.append((cursor, cursor + len(text), rect))
                cursor += len(text) + 1
            line = " ".join(chunks)
            for match in regex.finditer(line):
                boxes = [
                    rect
                    for start, end, rect in spans
                    if start < match.end() and end > match.start()
                ]
                if not boxes:
                    continue
                box = fitz.Rect(boxes[0])
                for extra in boxes[1:]:
                    box |= extra
                found.append(SearchMatch(index, box))
    return found


def rotate_pages(doc: fitz.Document, indices: list[int], degrees: int) -> int:
    """Rotate selected pages by ``degrees`` (multiple of 90). Returns count."""
    if degrees % 90:
        raise ValueError("угол поворота должен быть кратным 90°")
    count = 0
    for index in indices:
        if not (0 <= index < len(doc)):
            continue
        page = doc.load_page(index)
        page.set_rotation((page.rotation + degrees) % 360)
        count += 1
    return count


def move_page(
    doc: fitz.Document, index: int, destination: int | str
) -> int:
    """Move page ``index`` to ``destination`` and return its new index.

    ``destination`` may be an absolute target index or one of the strings
    ``previous``, ``next``, ``first`` and ``last``. The moved page keeps its
    identity, so annotations and text travel with it.
    """
    count = len(doc)
    if not 0 <= index < count:
        return index
    if isinstance(destination, str):
        targets = {
            "previous": index - 1,
            "next": index + 1,
            "first": 0,
            "last": count - 1,
        }
        if destination not in targets:  # pragma: no cover - guarded by callers
            raise ValueError(f"неизвестное направление перемещения: {destination}")
        target = targets[destination]
    else:
        target = destination
    target = max(0, min(count - 1, int(target)))
    if target == index:
        return index
    # PyMuPDF's ``to`` is "put before this page" in the original document;
    # -1 means "after the last page". Convert our desired final index to it.
    before = target if target < index else (target + 1 if target < count - 1 else -1)
    doc.move_page(index, before)
    return target


def crop_box(
    page: fitz.Page,
    left: float = 0,
    top: float = 0,
    right: float = 0,
    bottom: float = 0,
) -> fitz.Rect:
    """Build a crop rectangle by trimming ``left``/``top``/... points."""
    box = fitz.Rect(page.rect)
    box.x0 = min(box.x1 - 1, box.x0 + max(0, left))
    box.y0 = min(box.y1 - 1, box.y0 + max(0, top))
    box.x1 = max(box.x0 + 1, box.x1 - max(0, right))
    box.y1 = max(box.y0 + 1, box.y1 - max(0, bottom))
    return box


def crop_pages(doc: fitz.Document, indices: list[int], box: fitz.Rect) -> int:
    """Set the crop box of selected pages. Returns number of changed pages."""
    count = 0
    for index in indices:
        if not (0 <= index < len(doc)):
            continue
        page = doc.load_page(index)
        page.set_cropbox(fitz.Rect(box))
        count += 1
    return count


@dataclass(frozen=True)
class Bookmark:
    level: int
    title: str
    page: int

    def as_row(self) -> list[object]:
        return [self.title, self.page + 1]


def bookmarks(doc: fitz.Document) -> list[Bookmark]:
    """Read the PDF outline as a flat list."""
    entries: list[Bookmark] = []
    for level, title, page in doc.get_toc() or []:
        entries.append(Bookmark(int(level), str(title), max(0, int(page) - 1)))
    return entries


def set_bookmarks(doc: fitz.Document, entries: list[Bookmark]) -> None:
    doc.set_toc([[entry.level, entry.title, entry.page + 1] for entry in entries])


def add_bookmark(doc: fitz.Document, title: str, page_index: int) -> list[Bookmark]:
    """Append a top-level outline entry and return the new outline."""
    entries = bookmarks(doc)
    entries.append(Bookmark(1, title.strip() or f"Страница {page_index + 1}", page_index))
    set_bookmarks(doc, entries)
    return entries


def delete_bookmark(doc: fitz.Document, index: int) -> list[Bookmark]:
    entries = bookmarks(doc)
    if not (0 <= index < len(entries)):
        return entries
    del entries[index]
    set_bookmarks(doc, entries)
    return entries


@dataclass(frozen=True)
class Comment:
    page: int
    annot_index: int
    kind: str
    content: str
    author: str
    rect: fitz.Rect


def comments(doc: fitz.Document) -> list[Comment]:
    """Collect annotations from all pages for a comments panel."""
    result: list[Comment] = []
    for page_index in range(len(doc)):
        page = doc.load_page(page_index)
        for annot_index, annot in enumerate(page.annots() or ()):
            info = annot.info or {}
            result.append(
                Comment(
                    page=page_index,
                    annot_index=annot_index,
                    kind=str(annot.type[1] if annot.type else "Annotation"),
                    content=str(info.get("content", "")),
                    author=str(info.get("title", "")),
                    rect=fitz.Rect(annot.rect),
                )
            )
    return result


def comments_text(doc: fitz.Document) -> str:
    """Build a readable text summary of all comments."""
    lines = ["Сводка комментариев", ""]
    entries = comments(doc)
    if not entries:
        lines.append("Комментариев нет.")
    for comment in entries:
        lines.append(
            f"Страница {comment.page + 1} | {comment.kind} | {comment.author or 'без автора'}"
        )
        lines.append(comment.content or "(без текста)")
        lines.append("")
    return "\n".join(lines)


def export_page_png(page: fitz.Page, dpi: int = 150) -> bytes:
    """Render a page to PNG bytes at the requested DPI."""
    scale = dpi / 72
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    return pix.tobytes("png")
