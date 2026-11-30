"""Dock panels that reproduce the classic PDF viewer navigation workflow."""

from __future__ import annotations

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDockWidget,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import document_ops as doc_ops
from .viewer import PdfViewer


class _Panel(QDockWidget):
    """Base class with a consistent title and focus policy."""

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(title, parent)
        self.setObjectName(title)
        self._viewer: PdfViewer | None = None
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
        )

    def set_viewer(self, viewer: PdfViewer) -> None:
        """Point the panel at the viewer of the newly activated tab."""
        self._viewer = viewer


class ThumbnailPanel(_Panel):
    """Clickable page thumbnails."""

    def __init__(self, viewer: PdfViewer, parent=None) -> None:
        super().__init__("Миниатюры страниц", parent)
        self._viewer = viewer
        self._list = QListWidget(self)
        self._list.setViewMode(QListWidget.ViewMode.IconMode)
        self._list.setIconSize(QSize(112, 150))
        self._list.setSpacing(10)
        self._list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.itemActivated.connect(self._on_activated)
        self._list.itemClicked.connect(self._on_activated)
        self.setWidget(self._list)

    def _on_activated(self, item: QListWidgetItem) -> None:
        self._viewer.goto_page(self._list.row(item))

    def refresh(self) -> None:
        self._list.clear()
        doc = self._viewer.document
        if doc is None:
            return
        for index in range(len(doc)):
            try:
                page = doc.load_page(index)
                scale = min(120 / max(1, page.rect.width), 170 / max(1, page.rect.height))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                image = QImage(
                    pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
                ).copy()
                icon = QIcon(QPixmap.fromImage(image))
            except Exception:
                icon = QIcon()
            item = QListWidgetItem(icon, str(index + 1))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self._list.addItem(item)
        self.highlight_page(self._viewer.page_index)

    def highlight_page(self, index: int) -> None:
        if 0 <= index < self._list.count():
            self._list.blockSignals(True)
            self._list.setCurrentRow(index)
            self._list.blockSignals(False)


class BookmarkPanel(_Panel):
    """PDF outline tree with add/delete actions."""

    def __init__(self, viewer: PdfViewer, parent=None) -> None:
        super().__init__("Закладки", parent)
        self._viewer = viewer
        self._tree = QTreeWidget(self)
        self._tree.setHeaderLabels(["Закладка", "Страница"])
        self._tree.itemActivated.connect(self._on_activated)

        self._add_button = QPushButton("Добавить текущую страницу", self)
        self._add_button.clicked.connect(self._add)
        self._delete_button = QPushButton("Удалить", self)
        self._delete_button.clicked.connect(self._delete)

        buttons = QHBoxLayout()
        buttons.addWidget(self._add_button)
        buttons.addWidget(self._delete_button)

        holder = QWidget(self)
        layout = QVBoxLayout(holder)
        layout.addWidget(self._tree)
        layout.addLayout(buttons)
        self.setWidget(holder)

    def _on_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        page = int(item.data(1, Qt.ItemDataRole.UserRole) or item.text(1)) - 1
        self._viewer.goto_page(page)

    def _add(self) -> None:
        title, ok = QInputDialog.getText(
            self, "Новая закладка", "Название:", text=f"Страница {self._viewer.page_index + 1}"
        )
        if not ok:
            return
        self._viewer.add_bookmark(title)
        self.refresh()

    def _delete(self) -> None:
        item = self._tree.currentItem()
        if item is None:
            return
        self._viewer.delete_bookmark(self._tree.indexOfTopLevelItem(item))
        self.refresh()

    def refresh(self) -> None:
        self._tree.clear()
        doc = self._viewer.document
        if doc is None:
            return
        for entry in doc_ops.bookmarks(doc):
            item = QTreeWidgetItem([entry.title, str(entry.page + 1)])
            item.setData(1, Qt.ItemDataRole.UserRole, entry.page + 1)
            self._tree.addTopLevelItem(item)


class SearchPanel(_Panel):
    """Text search with result navigation."""

    def __init__(self, viewer: PdfViewer, parent=None) -> None:
        super().__init__("Поиск", parent)
        self._viewer = viewer
        self._viewer.pageChanged.connect(self._on_page_changed)

        self._query = QLineEdit(self)
        self._query.setPlaceholderText("Найти текст...")
        self._query.returnPressed.connect(self.next_result)
        self._case = QCheckBox("Учитывать регистр", self)
        self._whole = QCheckBox("Только слова целиком", self)
        self._find_button = QPushButton("Найти", self)
        self._find_button.clicked.connect(self.search)
        self._prev_button = QPushButton("← Предыдущее", self)
        self._prev_button.clicked.connect(self.previous_result)
        self._next_button = QPushButton("Следующее →", self)
        self._next_button.clicked.connect(self.next_result)

        self._results = QListWidget(self)
        self._results.currentRowChanged.connect(self._on_row_changed)
        self._summary = QLabel("Введите текст и нажмите «Найти»", self)

        options = QHBoxLayout()
        options.addWidget(self._case)
        options.addWidget(self._whole)
        navigation = QHBoxLayout()
        navigation.addWidget(self._prev_button)
        navigation.addWidget(self._next_button)

        holder = QWidget(self)
        layout = QVBoxLayout(holder)
        layout.addWidget(self._query)
        layout.addLayout(options)
        layout.addWidget(self._find_button)
        layout.addWidget(self._results)
        layout.addWidget(self._summary)
        layout.addLayout(navigation)
        self.setWidget(holder)

    def set_viewer(self, viewer: PdfViewer) -> None:
        if self._viewer is not None:
            try:
                self._viewer.pageChanged.disconnect(self._on_page_changed)
            except (RuntimeError, TypeError):  # pragma: no cover
                pass
        super().set_viewer(viewer)
        viewer.pageChanged.connect(self._on_page_changed)

    def search(self) -> None:
        doc = self._viewer.document
        if doc is None:
            return
        matches = doc_ops.search_document(
            doc,
            self._query.text(),
            case_sensitive=self._case.isChecked(),
            whole_words=self._whole.isChecked(),
        )
        self._viewer.set_search_results(matches)
        self._results.blockSignals(True)
        self._results.clear()
        for match in matches:
            self._results.addItem(f"Страница {match.page + 1}")
        self._results.blockSignals(False)
        self._summary.setText(f"Найдено совпадений: {len(matches)}")
        if matches:
            self._results.setCurrentRow(0)

    def next_result(self) -> None:
        count = self._results.count()
        if count:
            self._results.setCurrentRow((self._results.currentRow() + 1) % count)

    def previous_result(self) -> None:
        count = self._results.count()
        if count:
            self._results.setCurrentRow((self._results.currentRow() - 1) % count)

    def _on_row_changed(self, row: int) -> None:
        self._viewer.select_search_match(row)

    def _on_page_changed(self, _index: int, _count: int) -> None:
        # Keep the result list in sync when the user navigates manually.
        for row in range(self._results.count()):
            item = self._results.item(row)
            if item is None:
                continue
            page = int(item.text().split()[1]) - 1
            if page == self._viewer.page_index:
                self._results.blockSignals(True)
                self._results.setCurrentRow(row)
                self._results.blockSignals(False)
                return


class CommentsPanel(_Panel):
    """List of annotations grouped by page."""

    propertiesRequested = Signal()
    replyRequested = Signal()
    deleteRequested = Signal()

    def __init__(self, viewer: PdfViewer, parent=None) -> None:
        super().__init__("Комментарии", parent)
        self._viewer = viewer
        self._tree = QTreeWidget(self)
        self._tree.setHeaderLabels(["Тип", "Текст", "Автор", "Страница"])
        self._tree.itemActivated.connect(self._on_activated)

        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        for title, signal in (
            ("Свойства...", self.propertiesRequested),
            ("Ответить...", self.replyRequested),
            ("Удалить", self.deleteRequested),
        ):
            action = QAction(title, self._tree)
            action.triggered.connect(
                lambda _checked=False, sig=signal: self._emit_for_current(sig)
            )
            self._tree.addAction(action)

        self._summary_button = QPushButton("Сводка комментариев", self)
        self._summary_button.clicked.connect(self._show_summary)

        holder = QWidget(self)
        layout = QVBoxLayout(holder)
        layout.addWidget(self._tree)
        layout.addWidget(self._summary_button)
        self.setWidget(holder)

    def _emit_for_current(self, signal: Signal) -> None:
        item = self._tree.currentItem()
        if item is None:
            return
        self._on_activated(item, 0)
        signal.emit()

    def _show_summary(self) -> None:
        doc = self._viewer.document
        if doc is not None:
            QMessageBox.information(self, "Сводка комментариев", doc_ops.comments_text(doc))

    def _on_activated(self, item: QTreeWidgetItem, _column: int) -> None:
        page = int(item.data(3, Qt.ItemDataRole.UserRole) or item.text(3)) - 1
        annot = int(item.data(4, Qt.ItemDataRole.UserRole) or 0)
        self._viewer.select_annotation(page, annot)

    def refresh(self) -> None:
        self._tree.clear()
        doc = self._viewer.document
        if doc is None:
            return
        for comment in doc_ops.comments(doc):
            item = QTreeWidgetItem(
                [
                    comment.kind,
                    comment.content.replace("\n", " ")[:120],
                    comment.author,
                    str(comment.page + 1),
                ]
            )
            item.setData(3, Qt.ItemDataRole.UserRole, comment.page + 1)
            item.setData(4, Qt.ItemDataRole.UserRole, comment.annot_index)
            self._tree.addTopLevelItem(item)
