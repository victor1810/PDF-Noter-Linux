"""Qt widget: continuous PDF scrolling, annotation tools, page/OCR actions."""

from __future__ import annotations

import math
from enum import Enum

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QInputDialog,
    QMessageBox,
)

from . import annotations as ann
from . import document_ops as doc_ops
from . import image_import
from . import ocr as ocr_module


class Tool(str, Enum):
    SELECT = "select"
    SNAPSHOT = "snapshot"
    HIGHLIGHT = "highlight"
    UNDERLINE = "underline"
    STRIKEOUT = "strikeout"
    NOTE = "note"
    FREETEXT = "freetext"
    INK = "ink"
    ARROW = "arrow"
    LINE = "line"
    RECT = "rect"
    OVAL = "oval"
    CLOUD = "cloud"
    POLYLINE = "polyline"
    POLYGON = "polygon"
    STAMP = "stamp"
    ERASER = "eraser"


class LayoutMode(str, Enum):
    """Page arrangement, matching the classic viewer layout choices."""

    SINGLE = "single"
    CONTINUOUS = "continuous"
    TWO = "two"
    TWO_CONTINUOUS = "two_continuous"


RECT_TOOLS = {
    Tool.HIGHLIGHT,
    Tool.UNDERLINE,
    Tool.STRIKEOUT,
    Tool.FREETEXT,
    Tool.SNAPSHOT,
    Tool.ARROW,
    Tool.LINE,
    Tool.RECT,
    Tool.OVAL,
    Tool.CLOUD,
    Tool.STAMP,
}
SHAPE_TOOLS = {
    Tool.ARROW: "arrow",
    Tool.LINE: "line",
    Tool.RECT: "rect",
    Tool.OVAL: "oval",
    Tool.CLOUD: "cloud",
}
MARKUP_TOOLS = {
    Tool.HIGHLIGHT: "highlight",
    Tool.UNDERLINE: "underline",
    Tool.STRIKEOUT: "strikeout",
}

PAGE_SPACING = 16
RENDER_BUFFER = 1


class PdfViewer(QGraphicsView):
    """All pages stacked vertically; only pages near the viewport are rasterised."""

    annotationAdded = Signal(object)
    annotationDeleted = Signal()
    annotationSelected = Signal()
    documentChanged = Signal()
    pageChanged = Signal(int, int)  # page index (0-based), total pages
    zoomChanged = Signal(float)
    statusMessage = Signal(str)
    modifiedChanged = Signal(bool)
    operationStarted = Signal(str)
    operationFinished = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._doc: fitz.Document | None = None
        self._current_page = 0
        self._zoom = 1.0
        self._tool = Tool.SELECT
        self._color: tuple[float, float, float] = (1.0, 0.85, 0.2)
        self._auto_fit = True
        self._updating_scroll = False
        self._layout_mode = LayoutMode.CONTINUOUS

        # Per-page scene items and layout.
        self._page_items: list[QGraphicsPixmapItem] = []
        self._page_tops: list[float] = []
        self._page_lefts: list[float] = []
        self._page_sizes: list[tuple[int, int]] = []
        self._rendered: set[int] = set()

        # Text selection, search highlights and the screenshot tool.
        self._selected_text = ""
        self._search_matches: list[doc_ops.SearchMatch] = []
        self._search_items: list[QGraphicsRectItem] = []
        self._search_index = -1

        # Keep the page alive while an annotation from it is selected:
        # PyMuPDF invalidates annotations when their page is garbage-collected.
        self._selected: tuple[int, fitz.Page, fitz.Annot] | None = None
        self._dragging = False
        self._drag_page: int | None = None
        self._start_scene = QPointF()
        self._start_pdf = ann.Point(0, 0)
        self._ink_points: list[ann.Point] = []
        self._shape_points: list[ann.Point] = []
        self._shape_page: int | None = None
        self._stamp_index = 0

        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)

        self._rubber = QGraphicsRectItem()
        self._rubber.setPen(QPen(QColor("#4da3ff"), 1.5, Qt.PenStyle.DashLine))
        self._rubber.setBrush(QBrush(QColor(77, 163, 255, 30)))
        self._rubber.hide()
        self._scene.addItem(self._rubber)

        self._ink_path_item = QGraphicsPathItem()
        self._ink_path_item.hide()
        self._scene.addItem(self._ink_path_item)

        self._shape_path_item = QGraphicsPathItem()
        self._shape_path_item.hide()
        self._scene.addItem(self._shape_path_item)

        self._selection_item = QGraphicsRectItem()
        self._selection_item.setPen(QPen(QColor("#4da3ff"), 1.5, Qt.PenStyle.DashLine))
        self._selection_item.setBrush(QBrush(QColor(77, 163, 255, 20)))
        self._selection_item.hide()
        self._scene.addItem(self._selection_item)

        self.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setMouseTracking(True)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        self.verticalScrollBar().valueChanged.connect(self._on_scroll)

    def _clear_selection(self) -> None:
        had_selection = self._selected is not None
        self._selected = None
        self._selection_item.hide()
        if had_selection:
            self.annotationSelected.emit()

    # -- document / layout --------------------------------------------------
    def open_document(self, doc: fitz.Document) -> None:
        self._doc = doc
        self._current_page = 0
        self._auto_fit = True
        self._clear_selection()
        self._selection_item.hide()
        self.refresh()

    def close_document(self) -> None:
        self._doc = None
        self._clear_page_items()
        self._scene.setSceneRect(QRectF())
        self._clear_selection()
        self._rubber.hide()
        self._ink_path_item.hide()
        self._selection_item.hide()
        self._emit_page()

    def replace_document(self, doc: fitz.Document) -> None:
        """Swap in a new document object (used by undo/redo snapshots).

        The old object is deliberately *not* closed here: the caller owns it
        and must close it after this widget stops referencing it.
        """
        self._clear_selection()
        self._selection_item.hide()
        self._doc = doc
        self.refresh()

    def _clear_page_items(self) -> None:
        for item in self._page_items:
            self._scene.removeItem(item)
        for item in self._search_items:
            self._scene.removeItem(item)
        self._page_items.clear()
        self._page_tops.clear()
        self._page_lefts.clear()
        self._page_sizes.clear()
        self._rendered.clear()
        self._search_items.clear()

    def _placeholder(self, width: int, height: int) -> QPixmap:
        pixmap = QPixmap(max(1, width), max(1, height))
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        pixmap.fill(QColor("#2a2a30") if dark else QColor("#d9d9df"))
        return pixmap

    def rebuild_layout(self, preserve_page: bool = True) -> None:
        """Rebuild the page layout for the current zoom and layout mode."""
        if self._doc is None:
            self._clear_page_items()
            self._scene.setSceneRect(QRectF())
            return

        self._clear_page_items()
        columns = 2 if self._layout_mode in (LayoutMode.TWO, LayoutMode.TWO_CONTINUOUS) else 1
        continuous = self._layout_mode in (LayoutMode.CONTINUOUS, LayoutMode.TWO_CONTINUOUS)

        sizes: list[tuple[int, int]] = []
        for idx in range(len(self._doc)):
            page = self._doc.load_page(idx)
            sizes.append(
                (
                    max(1, math.ceil(page.rect.width * self._zoom)),
                    max(1, math.ceil(page.rect.height * self._zoom)),
                )
            )

        col_widths = [
            max((sizes[i][0] for i in range(col, len(sizes), columns)), default=1)
            for col in range(columns)
        ]
        offsets: list[float] = []
        offset = 0.0
        for width in col_widths:
            offsets.append(offset)
            offset += width + PAGE_SPACING
        total_width = max(0.0, offset - PAGE_SPACING)

        if continuous:
            visible = set(range(len(sizes)))
            group_start = 0
        else:
            group_start = self._current_page - (self._current_page % columns)
            visible = set(range(group_start, min(len(sizes), group_start + columns)))

        y = 0.0
        row_height = 0
        for idx, (width, height) in enumerate(sizes):
            if continuous:
                column = idx % columns
                if column == 0 and idx > 0:
                    y += row_height + PAGE_SPACING
                    row_height = 0
                pos_x = offsets[column] + (col_widths[column] - width) / 2
                pos_y = y
                row_height = max(row_height, height)
            else:
                column = idx - group_start
                pos_x = offsets[column] + (col_widths[column] - width) / 2 if idx in visible else 0.0
                pos_y = 0.0

            item = QGraphicsPixmapItem(self._placeholder(width, height))
            item.setPos(pos_x, pos_y)
            item.setData(0, idx)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            item.setVisible(idx in visible)
            self._scene.addItem(item)
            self._page_items.append(item)
            self._page_tops.append(pos_y)
            self._page_lefts.append(pos_x)
            self._page_sizes.append((width, height))

        if continuous:
            total_height = y + row_height
        else:
            total_height = max((sizes[i][1] for i in visible), default=0)

        self._scene.setSceneRect(0, 0, total_width, total_height)
        self._clear_selection()
        self._selection_item.hide()
        self.update_visible_pages()
        if preserve_page:
            self._scroll_to_page(self._current_page)

    def refresh(self) -> None:
        self.rebuild_layout(preserve_page=True)

    # Kept as a convenient alias used by the theme switch.
    def render(self) -> None:
        self.refresh()

    def update_visible_pages(self) -> None:
        """Rasterise visible pages plus a small buffer, leave the rest as placeholders."""
        if not self._page_items:
            return
        bar = self.verticalScrollBar()
        top = bar.value() - self.viewport().height() * RENDER_BUFFER
        bottom = bar.value() + self.viewport().height() * (1 + RENDER_BUFFER)
        for idx, (page_top, (_, height)) in enumerate(
            zip(self._page_tops, self._page_sizes)
        ):
            if not self._page_items[idx].isVisible():
                continue
            if page_top < bottom and page_top + height > top:
                for neighbour in range(idx - RENDER_BUFFER, idx + RENDER_BUFFER + 1):
                    if (
                        0 <= neighbour < len(self._page_items)
                        and neighbour not in self._rendered
                        and self._page_items[neighbour].isVisible()
                    ):
                        self._render_page(neighbour)

    def _render_page(self, idx: int) -> None:
        assert self._doc is not None
        # A fresh Page object from the document already sees annotations and
        # OCR text added through other Page objects; reload_page() would fail
        # when several Python references to the page are alive.
        page = self._doc.load_page(idx)
        pix = page.get_pixmap(
            matrix=fitz.Matrix(self._zoom, self._zoom),
            colorspace=fitz.csRGB,
            alpha=False,
        )
        image = QImage(
            pix.samples,
            pix.width,
            pix.height,
            pix.stride,
            QImage.Format.Format_RGB888,
        ).copy()
        self._page_items[idx].setPixmap(QPixmap.fromImage(image))
        self._rendered.add(idx)

    def _scroll_to_page(self, idx: int) -> None:
        if not self._page_tops:
            return
        idx = max(0, min(len(self._page_tops) - 1, idx))
        self._current_page = idx
        bar = self.verticalScrollBar()
        self._updating_scroll = True
        if self._layout_mode in (LayoutMode.CONTINUOUS, LayoutMode.TWO_CONTINUOUS):
            bar.setValue(max(0, int(self._page_tops[idx] - 8)))
        else:
            bar.setValue(0)
        self._updating_scroll = False
        self._emit_page()
        self.update_visible_pages()

    def _on_scroll(self, *_args) -> None:
        if (
            self._updating_scroll
            or not self._page_tops
            or self._layout_mode in (LayoutMode.SINGLE, LayoutMode.TWO)
        ):
            return
        top = self.verticalScrollBar().value() + 12
        idx = 0
        for number, page_top in enumerate(self._page_tops):
            if page_top <= top:
                idx = number
            else:
                break
        if idx != self._current_page:
            self._current_page = idx
            self._emit_page()
        self.update_visible_pages()

    # -- properties / navigation -------------------------------------------
    @property
    def document(self) -> fitz.Document | None:
        return self._doc

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def page_index(self) -> int:
        return self._current_page

    @property
    def tool(self) -> Tool:
        return self._tool

    @property
    def layout_mode(self) -> LayoutMode:
        return self._layout_mode

    def set_layout_mode(self, mode: LayoutMode) -> None:
        if mode == self._layout_mode:
            return
        self._layout_mode = mode
        self.refresh()

    def page_count(self) -> int:
        return len(self._doc) if self._doc is not None else 0

    def _page(self, idx: int | None = None) -> fitz.Page | None:
        if self._doc is None or not self._page_items:
            return None
        idx = self._current_page if idx is None else idx
        if not (0 <= idx < len(self._doc)):
            return None
        return self._doc.load_page(idx)

    def set_zoom(self, zoom: float) -> None:
        zoom = max(0.2, min(8.0, zoom))
        if abs(zoom - self._zoom) < 1e-4:
            return
        self._zoom = zoom
        self._auto_fit = False
        self.refresh()
        self.zoomChanged.emit(self._zoom)

    def zoom_in(self) -> None:
        self.set_zoom(self._zoom * 1.2)

    def zoom_out(self) -> None:
        self.set_zoom(self._zoom / 1.2)

    def fit_page(self) -> None:
        page = self._page()
        if page is None:
            return
        width = self.viewport().width() - 24
        height = self.viewport().height() - 24
        if width <= 0 or height <= 0:
            return
        self._auto_fit = False
        self.set_zoom(min(width / page.rect.width, height / page.rect.height))

    def fit_width(self) -> None:
        page = self._page()
        if page is None:
            return
        width = self.viewport().width() - 24
        if width <= 0:
            return
        self._auto_fit = False
        self.set_zoom(width / page.rect.width)

    def goto_page(self, index: int) -> None:
        if self._doc is None or not self._page_items:
            return
        index = max(0, min(len(self._page_items) - 1, index))
        if self._layout_mode in (LayoutMode.SINGLE, LayoutMode.TWO):
            self._current_page = index
            self.refresh()
        else:
            self._scroll_to_page(index)

    def next_page(self) -> None:
        self.goto_page(self._current_page + 1)

    def previous_page(self) -> None:
        self.goto_page(self._current_page - 1)

    def _emit_page(self) -> None:
        self.pageChanged.emit(self._current_page, self.page_count())
        self.zoomChanged.emit(self._zoom)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if self._auto_fit and self._doc is not None:
            self.fit_page()
        else:
            self.update_visible_pages()

    # -- page operations ----------------------------------------------------
    def insert_page(self, after_current: bool = True) -> int | None:
        if self._doc is None:
            return None
        reference = self._page()
        width = reference.rect.width if reference is not None else 595.0
        height = reference.rect.height if reference is not None else 842.0
        index = min(len(self._doc), self._current_page + 1) if after_current else len(self._doc)
        label = "Вставка страницы" if after_current else "Добавление страницы"
        self.operationStarted.emit(label)
        try:
            self._doc.new_page(pno=index, width=width, height=height)
            self._current_page = index
            self.refresh()
            self.documentChanged.emit()
            self.statusMessage.emit(f"Добавлена страница {index + 1}")
        finally:
            self.operationFinished.emit(label)
        return index

    def insert_images(
        self,
        images: list[QImage],
        after_current: bool = True,
        dpi: float | None = None,
    ) -> list[int]:
        """Turn Qt images into PDF pages and insert them after the current page."""
        if self._doc is None or not images:
            return []
        index = (
            min(len(self._doc), self._current_page + 1)
            if after_current
            else len(self._doc)
        )
        label = "Добавление изображений"
        self.operationStarted.emit(label)
        try:
            count = image_import.insert_images(self._doc, images, index, dpi)
            self._current_page = index
            self.refresh()
            self.documentChanged.emit()
            self.statusMessage.emit(f"Добавлено страниц из изображений: {count}")
        finally:
            self.operationFinished.emit(label)
        return list(range(index, index + count))

    def delete_current_page(self) -> bool:
        if self._doc is None or len(self._doc) <= 1:
            self.statusMessage.emit("В документе должна остаться хотя бы одна страница")
            return False
        index = self._current_page
        label = "Удаление страницы"
        self.operationStarted.emit(label)
        try:
            self._doc.delete_page(index)
            self._current_page = max(0, min(index, len(self._doc) - 1))
            self.refresh()
            self.documentChanged.emit()
            self.statusMessage.emit("Страница удалена")
        finally:
            self.operationFinished.emit(label)
        return True

    def move_current_page(self, destination: int | str) -> bool:
        """Move the current page one step or directly to the first/last page."""
        if self._doc is None or len(self._doc) < 2:
            self.statusMessage.emit("Перемещать можно только документ из нескольких страниц")
            return False
        index = self._current_page
        label = "Перемещение страницы"
        self.operationStarted.emit(label)
        try:
            target = doc_ops.move_page(self._doc, index, destination)
            if target == index:
                self.statusMessage.emit("Страница уже занимает это место")
                return False
            self._current_page = target
            self.refresh()
            self.documentChanged.emit()
            self.statusMessage.emit(
                f"Страница {index + 1} перемещена на позицию {target + 1}"
            )
            return True
        finally:
            self.operationFinished.emit(label)

    def rotate_pages(self, degrees: int, all_pages: bool = False) -> int:
        """Rotate the current page or the whole document."""
        if self._doc is None:
            return 0
        indices = list(range(len(self._doc))) if all_pages else [self._current_page]
        label = "Поворот страниц"
        self.operationStarted.emit(label)
        try:
            count = doc_ops.rotate_pages(self._doc, indices, degrees)
            if count:
                self._rendered.clear()
                self.refresh()
                self.documentChanged.emit()
                self.statusMessage.emit(f"Повёрнуто страниц: {count}")
            return count
        finally:
            self.operationFinished.emit(label)

    def crop_pages(self, box: fitz.Rect, all_pages: bool = False) -> int:
        """Apply a crop box to the current page or the whole document."""
        if self._doc is None:
            return 0
        indices = list(range(len(self._doc))) if all_pages else [self._current_page]
        label = "Обрезка страниц"
        self.operationStarted.emit(label)
        try:
            count = doc_ops.crop_pages(self._doc, indices, box)
            if count:
                self._rendered.clear()
                self.refresh()
                self.documentChanged.emit()
                self.statusMessage.emit(f"Обрезано страниц: {count}")
            return count
        finally:
            self.operationFinished.emit(label)

    # -- outline ------------------------------------------------------------
    def add_bookmark(self, title: str) -> list[doc_ops.Bookmark]:
        if self._doc is None:
            return []
        label = "Добавление закладки"
        self.operationStarted.emit(label)
        try:
            entries = doc_ops.add_bookmark(self._doc, title, self._current_page)
            self.documentChanged.emit()
            self.statusMessage.emit("Закладка добавлена")
            return entries
        finally:
            self.operationFinished.emit(label)

    def delete_bookmark(self, index: int) -> list[doc_ops.Bookmark]:
        if self._doc is None:
            return []
        label = "Удаление закладки"
        self.operationStarted.emit(label)
        try:
            entries = doc_ops.delete_bookmark(self._doc, index)
            self.documentChanged.emit()
            self.statusMessage.emit("Закладка удалена")
            return entries
        finally:
            self.operationFinished.emit(label)

    # -- search -------------------------------------------------------------
    def set_search_results(self, matches: list[doc_ops.SearchMatch]) -> None:
        for item in self._search_items:
            self._scene.removeItem(item)
        self._search_items.clear()
        self._search_matches = list(matches)
        self._search_index = -1

        for match in self._search_matches:
            item = QGraphicsRectItem()
            item.setPen(QPen(QColor("#e6b800"), 1.2))
            item.setBrush(QBrush(QColor(230, 184, 0, 45)))
            item.setRect(self._match_scene_rect(match))
            self._scene.addItem(item)
            self._search_items.append(item)

    def select_search_match(self, index: int) -> None:
        if not (0 <= index < len(self._search_matches)):
            return
        if 0 <= self._search_index < len(self._search_items):
            match = self._search_matches[self._search_index]
            self._search_items[self._search_index].setPen(QPen(QColor("#e6b800"), 1.2))
            self._search_items[self._search_index].setBrush(QBrush(QColor(230, 184, 0, 45)))
            self._search_items[self._search_index].setRect(self._match_scene_rect(match))
        self._search_index = index
        self._search_items[index].setPen(QPen(QColor("#ff7043"), 2.5))
        self._search_items[index].setBrush(QBrush(QColor(255, 112, 67, 70)))
        self._search_items[index].setRect(self._match_scene_rect(self._search_matches[index]))
        self.goto_page(self._search_matches[index].page)

    def _match_scene_rect(self, match: doc_ops.SearchMatch) -> QRectF:
        top_left = self._to_scene(match.page, ann.Point(match.rect.x0, match.rect.y0))
        bottom_right = self._to_scene(match.page, ann.Point(match.rect.x1, match.rect.y1))
        return QRectF(top_left, bottom_right).normalized()

    def clear_search(self) -> None:
        self.set_search_results([])

    def select_annotation(self, page_index: int, annot_index: int) -> None:
        if self._doc is None:
            return
        page = self._doc.load_page(page_index)
        annotations = list(page.annots() or ())
        if not (0 <= annot_index < len(annotations)):
            return
        self.goto_page(page_index)
        self._selected = (page_index, page, annotations[annot_index])
        self._refresh_selection_overlay()
        self.annotationSelected.emit()
        self.statusMessage.emit("Комментарий выбран")

    def selected_annotation(self) -> fitz.Annot | None:
        return self._selected[2] if self._selected is not None else None

    def apply_annotation_properties(
        self,
        author: str,
        subject: str,
        content: str,
        opacity: float,
        border_width: float,
    ) -> bool:
        annot = self.selected_annotation()
        if annot is None:
            return False
        label = "Свойства аннотации"
        self.operationStarted.emit(label)
        try:
            ann.update_annotation(
                annot,
                author=author,
                subject=subject,
                content=content,
                opacity=opacity,
                border_width=border_width,
            )
            if self._selected is not None:
                self._rendered.discard(self._selected[0])
            self.refresh()
            self.annotationAdded.emit(annot)
            self.statusMessage.emit("Свойства аннотации обновлены")
            return True
        finally:
            self.operationFinished.emit(label)

    def reply_to_selected_annotation(self, text: str) -> bool:
        annot = self.selected_annotation()
        if annot is None or not text.strip():
            return False
        label = "Ответ на комментарий"
        self.operationStarted.emit(label)
        try:
            ann.reply_to_annotation(annot, text)
            if self._selected is not None:
                self._rendered.discard(self._selected[0])
            self.refresh()
            self.annotationAdded.emit(annot)
            self.statusMessage.emit("Ответ добавлен")
            return True
        finally:
            self.operationFinished.emit(label)

    def erase_annotations(self, points: list[ann.Point], page_index: int) -> int:
        """Delete annotations touched by any point of an eraser stroke."""
        page = self._page(page_index)
        if page is None or not points:
            return 0
        targets: list[fitz.Annot] = []
        for point in points:
            for annot in ann.annotations_at(page, point):
                if annot not in targets:
                    targets.append(annot)
        if not targets:
            return 0
        label = "Удаление аннотации ластиком"
        self.operationStarted.emit(label)
        try:
            count = 0
            for annot in targets:
                try:
                    ann.delete_annotation(page, annot)
                    count += 1
                except Exception:  # pragma: no cover - PDF internals
                    continue
            if count:
                self._clear_selection()
                self._selection_item.hide()
                self._rendered.discard(page_index)
                self.refresh()
                self.annotationDeleted.emit()
                self.statusMessage.emit(f"Удалено аннотаций: {count}")
            return count
        finally:
            self.operationFinished.emit(label)

    # -- clipboard ----------------------------------------------------------
    @property
    def selected_text(self) -> str:
        return self._selected_text

    def copy_selection(self) -> bool:
        if not self._selected_text:
            self.statusMessage.emit("Текст не выделен")
            return False
        QApplication.clipboard().setText(self._selected_text)
        self.statusMessage.emit("Текст скопирован")
        return True

    def take_snapshot(self, rect: ann.Rect, page_index: int) -> bool:
        """Copy the selected page region to the clipboard as an image."""
        page = self._page(page_index)
        if page is None or not ann.is_usable_rect(rect, minimum=1.0):
            return False
        try:
            pix = page.get_pixmap(
                matrix=fitz.Matrix(2, 2), clip=rect.to_fitz(), alpha=False
            )
            image = QImage(
                pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
            ).copy()
            QApplication.clipboard().setImage(image)
            self.statusMessage.emit("Снимок скопирован в буфер обмена")
            return True
        except Exception as exc:  # pragma: no cover - PDF internals
            QMessageBox.warning(self, "Снимок", f"Не удалось создать снимок:\n{exc}")
            return False

    # -- OCR ----------------------------------------------------------------
    def run_ocr(
        self,
        language: str,
        all_pages: bool = False,
        force: bool = False,
        progress=None,
        cancelled=None,
    ) -> tuple[int, int]:
        """Return (number of processed pages, number of inserted words)."""
        if self._doc is None:
            return 0, 0
        indices = list(range(len(self._doc))) if all_pages else [self._current_page]
        pages_done = 0
        words_done = 0
        label = "OCR"
        self.operationStarted.emit(label)
        try:
            for done, idx in enumerate(indices, start=1):
                if cancelled is not None and cancelled():
                    break
                page = self._doc.load_page(idx)
                count = ocr_module.ocr_page(page, language=language, force=force)
                if count:
                    pages_done += 1
                    words_done += count
                    self._rendered.discard(idx)
                if progress is not None:
                    progress(done, len(indices))
            if pages_done:
                self.refresh()
                self.documentChanged.emit()
        finally:
            self.operationFinished.emit(label)
        return pages_done, words_done

    # -- tools --------------------------------------------------------------
    def set_tool(self, tool: Tool) -> None:
        self._tool = tool
        self._clear_preview()
        self._shape_points = []
        self._shape_page = None
        if tool != Tool.SELECT:
            self._clear_selection()
            self._selection_item.hide()
        hints = {
            Tool.SELECT: "Выбор: щелчок — аннотация, протяжка — текст (Ctrl+C)",
            Tool.SNAPSHOT: "Снимок: протяните рамку по области страницы",
            Tool.HIGHLIGHT: "Выделение: протяните рамку по тексту",
            Tool.UNDERLINE: "Подчёркивание: протяните рамку по тексту",
            Tool.STRIKEOUT: "Зачёркивание: протяните рамку по тексту",
            Tool.NOTE: "Заметка: щёлкните в месте размещения",
            Tool.FREETEXT: "Текстовое поле: протяните рамку",
            Tool.INK: "Карандаш: рисуйте мышью",
            Tool.ARROW: "Стрелка: протяните линию",
            Tool.LINE: "Линия: протяните линию",
            Tool.RECT: "Прямоугольник: протяните рамку",
            Tool.OVAL: "Овал: протяните рамку",
            Tool.CLOUD: "Облако: протяните рамку",
            Tool.POLYLINE: "Ломаная: щелкайте по точкам, двойной щелчок — завершить",
            Tool.POLYGON: "Многоугольник: щелкайте по точкам, двойной щелчок — завершить",
            Tool.STAMP: "Штамп: протяните рамку",
            Tool.ERASER: "Ластик: протяните по аннотациям, чтобы удалить их",
        }
        self.statusMessage.emit(hints.get(tool, ""))

    def set_color(self, color: QColor) -> None:
        self._color = (color.redF(), color.greenF(), color.blueF())

    def color(self) -> QColor:
        r, g, b = self._color
        return QColor.fromRgbF(r, g, b)

    @property
    def stamp_index(self) -> int:
        return self._stamp_index

    def set_stamp_index(self, index: int) -> None:
        self._stamp_index = max(0, min(len(ann.STAMPS) - 1, int(index)))

    def _update_shape_preview(self, cursor_scene: QPointF | None = None) -> None:
        if self._shape_page is None or not self._shape_points:
            return
        path = QPainterPath()
        first = self._to_scene(self._shape_page, self._shape_points[0])
        path.moveTo(first)
        for point in self._shape_points[1:]:
            path.lineTo(self._to_scene(self._shape_page, point))
        if cursor_scene is not None:
            path.lineTo(cursor_scene)
        if self._tool is Tool.POLYGON and len(self._shape_points) >= 2:
            path.closeSubpath()
        self._shape_path_item.setPath(path)
        self._shape_path_item.setPen(QPen(self.color(), 1.8, Qt.PenStyle.DashLine))
        self._shape_path_item.show()

    def delete_selected(self) -> None:
        if self._selected is None:
            self.statusMessage.emit("Аннотация не выбрана")
            return
        idx, page, annot = self._selected
        label = "Удаление аннотации"
        self.operationStarted.emit(label)
        try:
            try:
                ann.delete_annotation(page, annot)
            except Exception as exc:  # pragma: no cover - PDF internals
                QMessageBox.warning(self, "Ошибка", f"Не удалось удалить аннотацию:\n{exc}")
                return
            self._clear_selection()
            self._selection_item.hide()
            self._rendered.discard(idx)
            self.refresh()
            self.annotationDeleted.emit()
        finally:
            self.operationFinished.emit(label)

    # -- mouse handling -----------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._page() is None:
            return super().mousePressEvent(event)

        if event.button() == Qt.MouseButton.MiddleButton:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            return super().mousePressEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)

        scene_pos = self.mapToScene(event.position().toPoint())
        idx = self._page_at(scene_pos)
        if idx is None:
            return super().mousePressEvent(event)

        self._start_scene = scene_pos
        self._start_pdf = self._to_pdf(scene_pos, idx)
        self._drag_page = idx
        self._dragging = True
        self._ink_points = []

        if self._tool in (Tool.POLYLINE, Tool.POLYGON):
            if self._shape_page != idx:
                self._shape_points = []
                self._shape_page = idx
            self._shape_points.append(self._start_pdf)
            self._update_shape_preview(scene_pos)
        elif self._tool is Tool.ERASER:
            self._ink_points = [self._start_pdf]
            path = QPainterPath()
            path.moveTo(scene_pos)
            self._ink_path_item.setPath(path)
            self._ink_path_item.setPen(QPen(QColor("#ff7043"), 6))
            self._ink_path_item.show()
        elif self._tool in RECT_TOOLS:
            self._rubber.setRect(QRectF(scene_pos, scene_pos))
            self._rubber.show()
        elif self._tool is Tool.INK:
            self._ink_points.append(self._start_pdf)
            path = QPainterPath()
            path.moveTo(scene_pos)
            self._ink_path_item.setPath(path)
            self._ink_path_item.setPen(
                QPen(self.color(), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            self._ink_path_item.show()
        elif self._tool is Tool.SELECT:
            self._select_at(idx, self._start_pdf)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._dragging or self._page() is None:
            return super().mouseMoveEvent(event)
        current_scene = self.mapToScene(event.position().toPoint())
        if self._tool in (Tool.POLYLINE, Tool.POLYGON):
            self._update_shape_preview(current_scene)
        elif self._tool is Tool.ERASER:
            self._ink_points.append(self._to_pdf(current_scene, self._drag_page))
            path = self._ink_path_item.path()
            path.lineTo(current_scene)
            self._ink_path_item.setPath(path)
        elif self._tool in RECT_TOOLS:
            self._rubber.setRect(QRectF(self._start_scene, current_scene).normalized())
        elif self._tool is Tool.INK:
            self._ink_points.append(self._to_pdf(current_scene, self._drag_page))
            path = self._ink_path_item.path()
            path.lineTo(current_scene)
            self._ink_path_item.setPath(path)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.dragMode() == QGraphicsView.DragMode.ScrollHandDrag:
            super().mouseReleaseEvent(event)
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            return
        if not self._dragging or self._page() is None or self._drag_page is None:
            return super().mouseReleaseEvent(event)

        self._dragging = False
        idx = self._drag_page
        current_scene = self.mapToScene(event.position().toPoint())
        current_pdf = self._to_pdf(current_scene, idx)
        page = self._doc.load_page(idx)
        drag_rect = ann.rect_between(self._start_pdf, current_pdf)
        annot_obj = None
        release_tools = {
            Tool.HIGHLIGHT,
            Tool.UNDERLINE,
            Tool.STRIKEOUT,
            Tool.FREETEXT,
            Tool.NOTE,
            Tool.INK,
            Tool.STAMP,
            *SHAPE_TOOLS.keys(),
        }
        label = f"Аннотация: {self._tool.value}" if self._tool in release_tools else None

        if self._tool is Tool.ERASER:
            self.erase_annotations(self._ink_points, idx)
            self._clear_preview()
            return
        if self._tool in (Tool.POLYLINE, Tool.POLYGON):
            self._clear_preview()
            return

        if self._tool is Tool.SELECT and ann.is_usable_rect(drag_rect):
            self._selected_text = doc_ops.text_in_rect(page, drag_rect)
            self._clear_preview()
            self.statusMessage.emit(
                f"Выделено символов: {len(self._selected_text)} (Ctrl+C)"
                if self._selected_text
                else "В выделенной области текста нет"
            )
            return
        if self._tool is Tool.SNAPSHOT:
            self.take_snapshot(drag_rect, idx)
            self._clear_preview()
            return

        if label is not None:
            self.operationStarted.emit(label)
        try:
            try:
                if self._tool in MARKUP_TOOLS:
                    rect = drag_rect
                    if ann.is_usable_rect(rect):
                        annot_obj = ann.add_markup(
                            page, rect, MARKUP_TOOLS[self._tool], self._color
                        )
                elif self._tool is Tool.FREETEXT:
                    rect = ann.rect_between(self._start_pdf, current_pdf)
                    if ann.is_usable_rect(rect):
                        text, ok = QInputDialog.getMultiLineText(
                            self, "Текстовое поле", "Введите текст:"
                        )
                        if ok and text.strip():
                            annot_obj = ann.add_freetext(page, rect, text.strip())
                elif self._tool is Tool.NOTE:
                    text, ok = QInputDialog.getMultiLineText(
                        self, "Заметка", "Введите текст заметки:"
                    )
                    if ok:
                        annot_obj = ann.add_note(page, current_pdf, text.strip(), self._color)
                elif self._tool in SHAPE_TOOLS:
                    rect = ann.rect_between(self._start_pdf, current_pdf)
                    if ann.is_usable_rect(rect, minimum=1.0):
                        annot_obj = ann.add_shape(
                            page, SHAPE_TOOLS[self._tool], rect, self._color
                        )
                elif self._tool is Tool.STAMP:
                    rect = ann.rect_between(self._start_pdf, current_pdf)
                    if ann.is_usable_rect(rect, minimum=1.0):
                        annot_obj = ann.add_stamp(page, rect, self._stamp_index)
                elif self._tool is Tool.INK and len(self._ink_points) >= 2:
                    annot_obj = ann.add_ink(page, self._ink_points, self._color)
            except Exception as exc:
                QMessageBox.warning(self, "Ошибка", f"Не удалось добавить аннотацию:\n{exc}")
            finally:
                self._clear_preview()

            if annot_obj is not None:
                self._rendered.discard(idx)
                self.refresh()
                self.annotationAdded.emit(annot_obj)
                self.statusMessage.emit("Аннотация добавлена. Ctrl+S — сохранить.")
        finally:
            if label is not None:
                self.operationFinished.emit(label)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt API
        """Finish a polyline/polygon when the user double-clicks."""
        if (
            self._tool not in (Tool.POLYLINE, Tool.POLYGON)
            or self._shape_page is None
            or len(self._shape_points) < 2
        ):
            super().mouseDoubleClickEvent(event)
            return

        idx = self._shape_page
        page = self._page(idx)
        if page is None:
            super().mouseDoubleClickEvent(event)
            return

        # The second click of a double-click is usually already in the list;
        # drop consecutive duplicates so we do not create zero-length edges.
        points: list[ann.Point] = []
        for point in self._shape_points:
            if points and abs(point.x - points[-1].x) < 1 and abs(point.y - points[-1].y) < 1:
                continue
            points.append(point)

        label = f"Аннотация: {self._tool.value}"
        self.operationStarted.emit(label)
        annot_obj = None
        try:
            if len(points) >= 2:
                annot_obj = ann.add_polygon(
                    page, points, self._color, closed=self._tool is Tool.POLYGON
                )
        except Exception as exc:  # pragma: no cover - PDF internals
            QMessageBox.warning(self, "Ошибка", f"Не удалось добавить фигуру:\n{exc}")
        finally:
            self._shape_points = []
            self._shape_page = None
            self._dragging = False
            self._clear_preview()
            self.operationFinished.emit(label)

        if annot_obj is not None:
            self._rendered.discard(idx)
            self.refresh()
            self.annotationAdded.emit(annot_obj)
            self.statusMessage.emit("Фигура добавлена. Ctrl+S — сохранить.")

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            factor = 1.12 if event.angleDelta().y() > 0 else 1 / 1.12
            self.set_zoom(self._zoom * factor)
            event.accept()
        else:
            super().wheelEvent(event)

    # -- coordinate helpers -------------------------------------------------
    def _page_at(self, scene_pos: QPointF) -> int | None:
        for idx, item in enumerate(self._page_items):
            if item.isVisible() and item.sceneBoundingRect().contains(scene_pos):
                return idx
        return None

    def _to_pdf(self, scene_pos: QPointF, idx: int) -> ann.Point:
        page = self._page(idx)
        assert page is not None
        item = self._page_items[idx]
        local_x = scene_pos.x() - item.pos().x()
        local_y = scene_pos.y() - item.pos().y()
        return ann.screen_to_page(page, ann.Point(local_x, local_y), self._zoom)

    def _to_scene(self, idx: int, point: ann.Point) -> QPointF:
        page = self._page(idx)
        assert page is not None
        screen = ann.page_to_screen(page, point, self._zoom)
        offset = self._page_items[idx].pos()
        return QPointF(screen.x + offset.x(), screen.y + offset.y())

    def _select_at(self, idx: int, point: ann.Point) -> None:
        page = self._page(idx)
        assert page is not None
        hits = ann.annotations_at(page, point)
        if hits:
            self._selected = (idx, page, hits[-1])
            self._refresh_selection_overlay()
            self.annotationSelected.emit()
            content = hits[-1].info.get("content", "")
            self.statusMessage.emit(f"Аннотация выбрана: {content[:60] or 'без текста'}")
        else:
            self._clear_selection()

    def _refresh_selection_overlay(self) -> None:
        if self._selected is None:
            self._selection_item.hide()
            return
        idx, _page, annot = self._selected
        rect = annot.rect
        top_left = self._to_scene(idx, ann.Point(rect.x0, rect.y0))
        bottom_right = self._to_scene(idx, ann.Point(rect.x1, rect.y1))
        self._selection_item.setRect(
            QRectF(
                QPointF(min(top_left.x(), bottom_right.x()), min(top_left.y(), bottom_right.y())),
                QPointF(max(top_left.x(), bottom_right.x()), max(top_left.y(), bottom_right.y())),
            )
        )
        self._selection_item.show()

    def _clear_preview(self) -> None:
        self._dragging = False
        self._drag_page = None
        self._rubber.hide()
        self._ink_path_item.hide()
        self._ink_points = []
        self._shape_path_item.hide()
