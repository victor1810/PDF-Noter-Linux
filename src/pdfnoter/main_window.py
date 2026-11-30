"""Main window: menus, toolbar, file handling and theme switching."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QUndoCommand,
    QUndoGroup,
    QUndoStack,
)
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QSpinBox,
    QStackedWidget,
    QStatusBar,
    QTabBar,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from . import annotations as ann
from . import document_ops as doc_ops
from . import image_import
from . import ocr as ocr_module
from .camera_dialog import CameraDialog
from .dialogs import AnnotationPropertiesDialog, CropDialog, PropertiesDialog
from .panels import BookmarkPanel, CommentsPanel, SearchPanel, ThumbnailPanel
from .theme import DARK, LIGHT, SYSTEM, ThemeManager
from .viewer import LayoutMode, PdfViewer, Tool

UNDO_LIMIT = 20


@dataclass
class TabState:
    """Everything that belongs to one open document/tab."""

    doc: fitz.Document
    viewer: PdfViewer
    undo_stack: QUndoStack
    path: str | None = None
    title: str = ""
    password: str = ""
    pending_snapshot: bytes | None = None
    pending_page: int | None = None
    modified: bool = False


def _history_icon(symbol: str, color: str) -> QIcon:
    """Small toolbar icon drawn locally (no external theme dependency)."""
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor(color))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, symbol)
    painter.end()
    return QIcon(pixmap)


class DocumentSnapshotCommand(QUndoCommand):
    """Undo/redo a document edit by restoring whole-PDF snapshots.

    Annotations, page operations and OCR all change the PDF in ways that are
    awkward to invert individually. Snapshots are simple and reliable; the
    stack is capped by ``UNDO_LIMIT`` to keep memory usage predictable.
    """

    def __init__(
        self,
        window: "MainWindow",
        label: str,
        before: bytes,
        after: bytes,
        page_before: int | None = None,
        page_after: int | None = None,
    ) -> None:
        super().__init__(label)
        self._window = window
        self._before = before
        self._after = after
        self._page_before = page_before
        self._page_after = page_after
        self._first_redo = True

    def undo(self) -> None:
        self._window._restore_snapshot(self._before, self._page_before)

    def redo(self) -> None:
        # QUndoStack.redo() is called by push(); the change is already applied.
        if self._first_redo:
            self._first_redo = False
            return
        self._window._restore_snapshot(self._after, self._page_after)


class MainWindow(QMainWindow):
    def __init__(self, theme: ThemeManager) -> None:
        super().__init__()
        self._theme = theme
        self._settings = QSettings("PDFNoter", "PDFNoter")
        self._states: list[TabState] = []
        self._active_index = -1
        self._untitled_counter = 0
        self._tool = Tool.HIGHLIGHT
        self._color = QColor("#ffd633")
        self._ocr_language = self._settings.value(
            "ocrLanguage", ocr_module.DEFAULT_LANGUAGE, str
        )
        self._updating_page_spin = False

        # One undo stack per tab; QUndoGroup gives us a single pair of
        # Undo/Redo actions that follows the active document.
        self._undo_group = QUndoGroup(self)
        self._empty_stack = QUndoStack(self)
        self._empty_stack.setUndoLimit(UNDO_LIMIT)
        self._undo_group.addStack(self._empty_stack)
        self._undo_group.setActiveStack(self._empty_stack)
        self._empty_stack.cleanChanged.connect(self._on_clean_changed)

        self.setWindowTitle("PDF Noter")
        self.resize(1100, 780)

        self._empty_viewer = PdfViewer(self)
        self.tab_bar = QTabBar(self)
        self.tab_bar.setTabsClosable(True)
        self.tab_bar.setMovable(True)
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setVisible(False)
        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        self.tab_bar.tabCloseRequested.connect(self.close_tab)
        self.tab_bar.tabMoved.connect(self._on_tab_moved)

        self.view_stack = QStackedWidget(self)
        self.view_stack.addWidget(self._empty_viewer)
        holder = QWidget(self)
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.tab_bar)
        layout.addWidget(self.view_stack)
        self.setCentralWidget(holder)

        self.thumb_panel = ThumbnailPanel(self.viewer, self)
        self.bookmark_panel = BookmarkPanel(self.viewer, self)
        self.search_panel = SearchPanel(self.viewer, self)
        self.comments_panel = CommentsPanel(self.viewer, self)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.thumb_panel)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.bookmark_panel)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.search_panel)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.comments_panel)

        self._create_actions()
        self.act_undo.triggered.connect(
            lambda: self.statusBar().showMessage("Действие отменено", 2000)
        )
        self.act_redo.triggered.connect(
            lambda: self.statusBar().showMessage("Действие повторено", 2000)
        )
        self._create_menus()
        self._create_toolbar()
        self._create_status_bar()
        self._rebuild_recent_menu()

        self.setAcceptDrops(True)
        self._connect_viewer(self.viewer)
        self.comments_panel.propertiesRequested.connect(self.show_annotation_properties)
        self.comments_panel.replyRequested.connect(self.reply_to_annotation)
        self.comments_panel.deleteRequested.connect(self._delete_selected_annotation)
        theme.themeChanged.connect(self._refresh_color_icon)

        self._set_tool(Tool.HIGHLIGHT)
        self.viewer.set_color(self._color)
        self._update_actions()

    # -- active-tab state ----------------------------------------------------
    @property
    def _active(self) -> TabState | None:
        if 0 <= self._active_index < len(self._states):
            return self._states[self._active_index]
        return None

    @property
    def viewer(self) -> PdfViewer:
        state = self._active
        return state.viewer if state is not None else self._empty_viewer

    @property
    def _doc(self) -> fitz.Document | None:
        state = self._active
        return state.doc if state is not None else None

    @_doc.setter
    def _doc(self, value: fitz.Document | None) -> None:
        state = self._active
        if state is not None:
            state.doc = value  # type: ignore[assignment]

    @property
    def _path(self) -> str | None:
        state = self._active
        return state.path if state is not None else None

    @_path.setter
    def _path(self, value: str | None) -> None:
        state = self._active
        if state is not None:
            state.path = value

    @property
    def _password(self) -> str:
        state = self._active
        return state.password if state is not None else ""

    @_password.setter
    def _password(self, value: str) -> None:
        state = self._active
        if state is not None:
            state.password = value

    @property
    def _pending_snapshot(self) -> bytes | None:
        state = self._active
        return state.pending_snapshot if state is not None else None

    @_pending_snapshot.setter
    def _pending_snapshot(self, value: bytes | None) -> None:
        state = self._active
        if state is not None:
            state.pending_snapshot = value

    @property
    def _pending_page(self) -> int | None:
        state = self._active
        return state.pending_page if state is not None else None

    @_pending_page.setter
    def _pending_page(self, value: int | None) -> None:
        state = self._active
        if state is not None:
            state.pending_page = value

    @property
    def _modified(self) -> bool:
        state = self._active
        return state.modified if state is not None else False

    @_modified.setter
    def _modified(self, value: bool) -> None:
        state = self._active
        if state is not None:
            state.modified = value

    @property
    def _undo_stack(self) -> QUndoStack:
        return self._undo_group.activeStack() or self._empty_stack

    def _connect_viewer(self, viewer: PdfViewer) -> None:
        viewer.annotationAdded.connect(self._on_modified)
        viewer.annotationDeleted.connect(self._on_modified)
        viewer.documentChanged.connect(self._on_modified)
        viewer.operationStarted.connect(self._on_operation_started)
        viewer.operationFinished.connect(self._on_operation_finished)
        viewer.pageChanged.connect(self._on_page_changed)
        viewer.zoomChanged.connect(self._on_zoom_changed)
        viewer.statusMessage.connect(self.statusBar().showMessage)
        viewer.documentChanged.connect(self._refresh_panels)
        viewer.annotationAdded.connect(self._refresh_comments_panel)
        viewer.annotationDeleted.connect(self._refresh_comments_panel)
        viewer.annotationSelected.connect(self._update_actions)

    def _disconnect_viewer(self, viewer: PdfViewer) -> None:
        for signal, slot in (
            (viewer.annotationAdded, self._on_modified),
            (viewer.annotationDeleted, self._on_modified),
            (viewer.documentChanged, self._on_modified),
            (viewer.operationStarted, self._on_operation_started),
            (viewer.operationFinished, self._on_operation_finished),
            (viewer.pageChanged, self._on_page_changed),
            (viewer.zoomChanged, self._on_zoom_changed),
            (viewer.statusMessage, self.statusBar().showMessage),
            (viewer.documentChanged, self._refresh_panels),
            (viewer.annotationAdded, self._refresh_comments_panel),
            (viewer.annotationDeleted, self._refresh_comments_panel),
            (viewer.annotationSelected, self._update_actions),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):  # pragma: no cover - already gone
                pass

    def _tab_title(self, state: TabState) -> str:
        name = state.title or (Path(state.path).name if state.path else "Без имени")
        return f"{name} *" if state.modified else name

    def _refresh_tab_title(self, state: TabState) -> None:
        if state in self._states:
            self.tab_bar.setTabText(self._states.index(state), self._tab_title(state))

    def _create_tab(
        self,
        doc: fitz.Document,
        path: str | None,
        password: str = "",
        title: str = "",
    ) -> TabState:
        viewer = PdfViewer(self)
        undo_stack = QUndoStack(self)
        undo_stack.setUndoLimit(UNDO_LIMIT)
        undo_stack.setClean()
        state = TabState(
            doc=doc,
            viewer=viewer,
            undo_stack=undo_stack,
            path=path,
            title=title,
            password=password,
        )
        undo_stack.cleanChanged.connect(
            lambda clean, item=state: self._on_tab_clean_changed(item, clean)
        )
        self._undo_group.addStack(undo_stack)

        self._states.append(state)
        widget_index = self.view_stack.addWidget(viewer)
        tab_index = self.tab_bar.insertTab(widget_index, self._tab_title(state))
        self.tab_bar.setTabData(tab_index, len(self._states) - 1)
        self._connect_viewer(viewer)
        viewer.set_color(self._color)
        viewer.set_tool(self._tool)
        viewer.open_document(doc)

        self.tab_bar.setCurrentIndex(tab_index)
        self._activate_tab(tab_index)
        return state

    def _activate_tab(self, index: int) -> None:
        if not (0 <= index < len(self._states)):
            return
        self.tab_bar.blockSignals(True)
        self.tab_bar.setCurrentIndex(index)
        self.tab_bar.blockSignals(False)
        self._on_tab_changed(index)

    def _on_tab_changed(self, index: int) -> None:
        if not (0 <= index < len(self._states)):
            return
        self._active_index = index
        state = self._states[index]
        self._undo_group.setActiveStack(state.undo_stack)
        self.view_stack.setCurrentWidget(state.viewer)
        for panel in (
            self.thumb_panel,
            self.bookmark_panel,
            self.search_panel,
            self.comments_panel,
        ):
            panel.set_viewer(state.viewer)
        state.viewer.set_color(self._color)
        state.viewer.set_tool(self._tool)

        self.tab_bar.setVisible(len(self._states) > 1)
        self._update_title()
        self._file_label.setText(
            Path(state.path).name if state.path else (state.title or "Файл не открыт")
        )
        self._update_actions()
        for mode, action in self._layout_actions.items():
            action.setChecked(mode == state.viewer.layout_mode)
        self._on_page_changed(state.viewer.page_index, state.viewer.page_count())
        self._on_zoom_changed(state.viewer.zoom)
        self._refresh_panels()

    def _on_tab_moved(self, _from: int, _to: int) -> None:
        # The tab bar order is authoritative; keep our state list in sync.
        indexes = [int(self.tab_bar.tabData(i)) for i in range(self.tab_bar.count())]
        if len(indexes) != len(self._states) or sorted(indexes) != list(range(len(self._states))):
            return
        self._states = [self._states[i] for i in indexes]
        for i in range(self.tab_bar.count()):
            self.tab_bar.setTabData(i, i)
        self._active_index = self.tab_bar.currentIndex()

    def _on_tab_clean_changed(self, state: TabState, clean: bool) -> None:
        state.modified = not clean
        self._refresh_tab_title(state)
        if state is self._active:
            self._update_title()

    def close_tab(self, index: int) -> None:
        if not (0 <= index < len(self._states)):
            return
        self._activate_tab(index)
        self.close_document()

    def _set_tool(self, tool: Tool) -> None:
        self._tool = tool
        self.viewer.set_tool(tool)
        action = self._tool_actions.get(tool)
        if action is not None and not action.isChecked():
            action.setChecked(True)

    def _delete_selected_annotation(self) -> None:
        self.viewer.delete_selected()

    # -- UI construction ----------------------------------------------------
    def _action(
        self,
        text: str,
        slot,
        shortcut: str | None = None,
        icon: QIcon | None = None,
        checkable: bool = False,
    ) -> QAction:
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if icon is not None:
            action.setIcon(icon)
        action.setCheckable(checkable)
        action.triggered.connect(slot)
        return action

    def _create_actions(self) -> None:
        self.act_new = self._action("Новый документ", self.new_document, "Ctrl+N")
        self.act_open = self._action("Открыть...", self.open_dialog, "Ctrl+O")
        self.act_save = self._action("Сохранить", self.save, "Ctrl+S")
        self.act_save_as = self._action("Сохранить как...", self.save_as, "Ctrl+Shift+S")
        self.act_undo = self._undo_group.createUndoAction(self, "Отменить")
        self.act_undo.setShortcut(QKeySequence.Undo)
        self.act_undo.setIcon(_history_icon("↶", "#69b7ff"))
        self.act_redo = self._undo_group.createRedoAction(self, "Повторить")
        self.act_redo.setShortcuts(
            [QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")]
        )
        self.act_redo.setIcon(_history_icon("↷", "#ffb26b"))
        self.act_close = self._action("Закрыть вкладку", self.close_document, "Ctrl+W")
        self.act_next_tab = self._action("Следующая вкладка", self.next_tab, "Ctrl+Tab")
        self.act_prev_tab = self._action(
            "Предыдущая вкладка", self.previous_tab, "Ctrl+Shift+Tab"
        )
        self.act_quit = self._action("Выход", self.close, "Alt+F4")

        self.act_zoom_in = self._action("Увеличить", lambda: self.viewer.zoom_in(), "Ctrl++")
        self.act_zoom_out = self._action("Уменьшить", lambda: self.viewer.zoom_out(), "Ctrl+-")
        self.act_fit_page = self._action("По странице", lambda: self.viewer.fit_page(), "Ctrl+0")
        self.act_fit_width = self._action("По ширине", lambda: self.viewer.fit_width(), "Ctrl+1")
        self.act_next_page = self._action(
            "Следующая страница", lambda: self.viewer.next_page(), "PgDown"
        )
        self.act_prev_page = self._action(
            "Предыдущая страница", lambda: self.viewer.previous_page(), "PgUp"
        )
        self.act_goto_page = self._action("Перейти на страницу...", self.goto_page_dialog, "Ctrl+G")
        self.act_first_page = self._action(
            "Первая страница", lambda: self.viewer.goto_page(0), "Home"
        )
        self.act_last_page = self._action(
            "Последняя страница",
            lambda: self.viewer.goto_page(max(0, self.viewer.page_count() - 1)),
            "End",
        )
        self.act_copy = self._action(
            "Копировать выделенный текст", lambda: self.viewer.copy_selection(), "Ctrl+C"
        )
        self.act_print = self._action("Печать...", self.print_document, "Ctrl+P")
        self.act_properties = self._action("Свойства документа...", self.show_properties)
        self.act_fullscreen = self._action("Полноэкранный режим", self.toggle_fullscreen, "F11")

        self.act_delete = self._action(
            "Удалить аннотацию", self._delete_selected_annotation, "Del"
        )
        self.act_annotation_properties = self._action(
            "Свойства аннотации...", self.show_annotation_properties, "Ctrl+Enter"
        )
        self.act_reply = self._action("Ответить на комментарий...", self.reply_to_annotation)
        self.act_comments_summary = self._action(
            "Сводка комментариев", self.show_comments_summary, "Ctrl+Shift+K"
        )
        self.act_color = self._action("Цвет аннотаций...", self.choose_color)
        self._refresh_color_icon()

        self.act_select = self._action("Выбор", lambda: self._set_tool(Tool.SELECT), "Esc")
        self.act_snapshot = self._action(
            "Снимок", lambda: self._set_tool(Tool.SNAPSHOT), "F9"
        )
        self.act_highlight = self._action(
            "Выделение", lambda: self._set_tool(Tool.HIGHLIGHT)
        )
        self.act_underline = self._action(
            "Подчёркивание", lambda: self._set_tool(Tool.UNDERLINE)
        )
        self.act_strikeout = self._action(
            "Зачёркивание", lambda: self._set_tool(Tool.STRIKEOUT)
        )
        self.act_note = self._action("Заметка", lambda: self._set_tool(Tool.NOTE))
        self.act_freetext = self._action("Текст", lambda: self._set_tool(Tool.FREETEXT))
        self.act_ink = self._action("Карандаш", lambda: self._set_tool(Tool.INK))
        self.act_arrow = self._action("Стрелка", lambda: self._set_tool(Tool.ARROW))
        self.act_line = self._action("Линия", lambda: self._set_tool(Tool.LINE))
        self.act_rect = self._action(
            "Прямоугольник", lambda: self._set_tool(Tool.RECT)
        )
        self.act_oval = self._action("Овал", lambda: self._set_tool(Tool.OVAL))
        self.act_cloud = self._action("Облако", lambda: self._set_tool(Tool.CLOUD))
        self.act_polyline = self._action(
            "Ломаная", lambda: self._set_tool(Tool.POLYLINE)
        )
        self.act_polygon = self._action(
            "Многоугольник", lambda: self._set_tool(Tool.POLYGON)
        )
        self.act_stamp = self._action("Штамп...", self.choose_stamp)
        self.act_eraser = self._action("Ластик", lambda: self._set_tool(Tool.ERASER))

        self._tool_actions = {
            Tool.SELECT: self.act_select,
            Tool.SNAPSHOT: self.act_snapshot,
            Tool.HIGHLIGHT: self.act_highlight,
            Tool.UNDERLINE: self.act_underline,
            Tool.STRIKEOUT: self.act_strikeout,
            Tool.NOTE: self.act_note,
            Tool.FREETEXT: self.act_freetext,
            Tool.INK: self.act_ink,
            Tool.ARROW: self.act_arrow,
            Tool.LINE: self.act_line,
            Tool.RECT: self.act_rect,
            Tool.OVAL: self.act_oval,
            Tool.CLOUD: self.act_cloud,
            Tool.POLYLINE: self.act_polyline,
            Tool.POLYGON: self.act_polygon,
            Tool.STAMP: self.act_stamp,
            Tool.ERASER: self.act_eraser,
        }
        self._tool_group = QActionGroup(self)
        for action in self._tool_actions.values():
            action.setCheckable(True)
            self._tool_group.addAction(action)
        self.act_highlight.setChecked(True)

        self.act_system_theme = self._action("Системная", lambda: self._set_theme(SYSTEM), checkable=True)
        self.act_dark_theme = self._action("Тёмная", lambda: self._set_theme(DARK), checkable=True)
        self.act_light_theme = self._action("Светлая", lambda: self._set_theme(LIGHT), checkable=True)
        self._theme_group = QActionGroup(self)
        for action in (self.act_system_theme, self.act_dark_theme, self.act_light_theme):
            self._theme_group.addAction(action)
        getattr(self, f"act_{self._theme.mode}_theme").setChecked(True)

        self.act_insert_page = self._action(
            "Вставить страницу после текущей", self.insert_page, "Ctrl+Shift+Return"
        )
        self.act_append_page = self._action(
            "Добавить страницу в конец", self.append_page
        )
        self.act_delete_page = self._action(
            "Удалить текущую страницу", self.delete_page, "Ctrl+Del"
        )
        self.act_rotate_left = self._action(
            "Повернуть страницу на 90° против часовой", lambda: self.rotate_pages(-90)
        )
        self.act_rotate_right = self._action(
            "Повернуть страницу на 90° по часовой", lambda: self.rotate_pages(90)
        )
        self.act_rotate_all_left = self._action(
            "Повернуть все страницы на 90° против часовой", lambda: self.rotate_pages(-90, True)
        )
        self.act_rotate_all_right = self._action(
            "Повернуть все страницы на 90° по часовой", lambda: self.rotate_pages(90, True)
        )
        self.act_crop = self._action("Обрезка страниц...", self.crop_pages)
        self.act_extract_page = self._action(
            "Извлечь текущую страницу...", self.extract_current_page
        )
        self.act_move_page_prev = self._action(
            "Переместить на одну позицию раньше",
            lambda: self.move_current_page("previous"),
            "Ctrl+Shift+Up",
        )
        self.act_move_page_next = self._action(
            "Переместить на одну позицию позже",
            lambda: self.move_current_page("next"),
            "Ctrl+Shift+Down",
        )
        self.act_move_page_first = self._action(
            "Переместить в начало документа",
            lambda: self.move_current_page("first"),
            "Ctrl+Shift+Home",
        )
        self.act_move_page_last = self._action(
            "Переместить в конец документа",
            lambda: self.move_current_page("last"),
            "Ctrl+Shift+End",
        )
        self.act_move_page_steps = self._action(
            "Переместить пошагово на N позиций...", self.move_page_by_steps
        )

        self.act_layout_single = self._action(
            "Одна страница", lambda: self.set_layout(LayoutMode.SINGLE), checkable=True
        )
        self.act_layout_continuous = self._action(
            "Непрерывно", lambda: self.set_layout(LayoutMode.CONTINUOUS), checkable=True
        )
        self.act_layout_two = self._action(
            "Две страницы", lambda: self.set_layout(LayoutMode.TWO), checkable=True
        )
        self.act_layout_two_continuous = self._action(
            "Непрерывно по две страницы",
            lambda: self.set_layout(LayoutMode.TWO_CONTINUOUS),
            checkable=True,
        )
        self._layout_actions = {
            LayoutMode.SINGLE: self.act_layout_single,
            LayoutMode.CONTINUOUS: self.act_layout_continuous,
            LayoutMode.TWO: self.act_layout_two,
            LayoutMode.TWO_CONTINUOUS: self.act_layout_two_continuous,
        }
        self._layout_group = QActionGroup(self)
        for action in self._layout_actions.values():
            self._layout_group.addAction(action)
        self.act_layout_continuous.setChecked(True)

        self.act_import_images = self._action(
            "Изображения из файлов...", self.import_images_from_files, "Ctrl+I"
        )
        self.act_import_clipboard = self._action(
            "Изображение из буфера обмена", self.import_image_from_clipboard, "Ctrl+Shift+V"
        )
        self.act_import_scan = self._action(
            "Сканировать через SANE...", self.import_images_from_scanner, "Ctrl+Shift+I"
        )
        self.act_scan_dpi = self._action(
            "Разрешение сканирования...", self.choose_scan_dpi
        )
        self.act_import_camera = self._action(
            "Снимок с камеры...", self.import_image_from_camera, "Ctrl+Shift+C"
        )

        self.act_ocr_page = self._action(
            "Распознать текущую страницу (OCR)", lambda: self.run_ocr(False), "Ctrl+Shift+R"
        )
        self.act_ocr_all = self._action(
            "Распознать весь документ (OCR)", lambda: self.run_ocr(True)
        )
        self.act_ocr_language = self._action("Язык OCR...", self.choose_ocr_language)

        self.act_about = self._action("О программе", self.show_about)

    def _create_menus(self) -> None:
        file_menu = self.menuBar().addMenu("Файл")
        file_menu.addAction(self.act_new)
        file_menu.addAction(self.act_open)
        self._recent_menu = file_menu.addMenu("Последние файлы")
        file_menu.addSeparator()
        file_menu.addAction(self.act_save)
        file_menu.addAction(self.act_save_as)
        file_menu.addAction(self.act_print)
        file_menu.addSeparator()
        file_menu.addAction(self.act_properties)
        tabs_menu = file_menu.addMenu("Вкладки")
        tabs_menu.addAction(self.act_next_tab)
        tabs_menu.addAction(self.act_prev_tab)
        tabs_menu.addAction(self.act_close)
        file_menu.addSeparator()
        file_menu.addAction(self.act_quit)

        edit_menu = self.menuBar().addMenu("Правка")
        edit_menu.addAction(self.act_undo)
        edit_menu.addAction(self.act_redo)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_copy)
        edit_menu.addAction(self.act_delete)

        view_menu = self.menuBar().addMenu("Вид")
        layout_menu = view_menu.addMenu("Компоновка страниц")
        for action in self._layout_actions.values():
            layout_menu.addAction(action)
        view_menu.addSeparator()
        view_menu.addAction(self.act_zoom_in)
        view_menu.addAction(self.act_zoom_out)
        view_menu.addAction(self.act_fit_page)
        view_menu.addAction(self.act_fit_width)
        view_menu.addSeparator()
        view_menu.addAction(self.act_first_page)
        view_menu.addAction(self.act_prev_page)
        view_menu.addAction(self.act_next_page)
        view_menu.addAction(self.act_last_page)
        view_menu.addAction(self.act_goto_page)
        view_menu.addSeparator()
        view_menu.addAction(self.act_fullscreen)
        view_menu.addSeparator()
        panels_menu = view_menu.addMenu("Панели")
        for panel in (
            self.thumb_panel,
            self.bookmark_panel,
            self.search_panel,
            self.comments_panel,
        ):
            panels_menu.addAction(panel.toggleViewAction())

        pages_menu = self.menuBar().addMenu("Страницы")
        pages_menu.addAction(self.act_insert_page)
        pages_menu.addAction(self.act_append_page)
        pages_menu.addAction(self.act_delete_page)
        move_menu = pages_menu.addMenu("Переместить текущую страницу")
        for action in (
            self.act_move_page_prev,
            self.act_move_page_next,
            self.act_move_page_first,
            self.act_move_page_last,
            self.act_move_page_steps,
        ):
            move_menu.addAction(action)
        pages_menu.addSeparator()
        pages_menu.addAction(self.act_rotate_left)
        pages_menu.addAction(self.act_rotate_right)
        pages_menu.addAction(self.act_rotate_all_left)
        pages_menu.addAction(self.act_rotate_all_right)
        pages_menu.addAction(self.act_crop)
        pages_menu.addAction(self.act_extract_page)

        images_menu = self.menuBar().addMenu("Изображения")
        images_menu.addAction(self.act_import_images)
        images_menu.addAction(self.act_import_clipboard)
        images_menu.addSeparator()
        images_menu.addAction(self.act_import_scan)
        images_menu.addAction(self.act_scan_dpi)
        images_menu.addAction(self.act_import_camera)

        annot_menu = self.menuBar().addMenu("Аннотации")
        for tool in (
            Tool.SELECT,
            Tool.SNAPSHOT,
            Tool.HIGHLIGHT,
            Tool.UNDERLINE,
            Tool.STRIKEOUT,
            Tool.NOTE,
            Tool.FREETEXT,
            Tool.INK,
        ):
            annot_menu.addAction(self._tool_actions[tool])
        shapes_menu = annot_menu.addMenu("Фигуры, штампы и ластик")
        for tool in (
            Tool.ARROW,
            Tool.LINE,
            Tool.RECT,
            Tool.OVAL,
            Tool.CLOUD,
            Tool.POLYLINE,
            Tool.POLYGON,
            Tool.STAMP,
            Tool.ERASER,
        ):
            shapes_menu.addAction(self._tool_actions[tool])
        annot_menu.addSeparator()
        annot_menu.addAction(self.act_color)
        annot_menu.addAction(self.act_annotation_properties)
        annot_menu.addAction(self.act_reply)
        annot_menu.addAction(self.act_comments_summary)
        annot_menu.addAction(self.act_delete)
        annot_menu.addSeparator()
        annot_menu.addAction(self.act_ocr_page)
        annot_menu.addAction(self.act_ocr_all)
        annot_menu.addAction(self.act_ocr_language)

        theme_menu = self.menuBar().addMenu("Тема")
        theme_menu.addAction(self.act_system_theme)
        theme_menu.addAction(self.act_dark_theme)
        theme_menu.addAction(self.act_light_theme)

        help_menu = self.menuBar().addMenu("Справка")
        help_menu.addAction(self.act_about)

    def _create_toolbar(self) -> None:
        toolbar = QToolBar("Панель инструментов", self)
        toolbar.setMovable(False)
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(toolbar)

        toolbar.addAction(self.act_open)
        toolbar.addAction(self.act_save)
        toolbar.addSeparator()
        toolbar.addAction(self.act_undo)
        toolbar.addAction(self.act_redo)
        toolbar.addSeparator()
        for tool in (
            Tool.SELECT,
            Tool.SNAPSHOT,
            Tool.HIGHLIGHT,
            Tool.UNDERLINE,
            Tool.STRIKEOUT,
            Tool.NOTE,
            Tool.FREETEXT,
            Tool.INK,
        ):
            action = self._tool_actions[tool]
            action.setText(self._tool_label(tool))
            toolbar.addAction(action)
        toolbar.addSeparator()
        toolbar.addAction(self.act_color)
        toolbar.addAction(self.act_annotation_properties)
        toolbar.addAction(self.act_delete)
        toolbar.addSeparator()
        toolbar.addAction(self.act_zoom_out)
        toolbar.addAction(self.act_zoom_in)
        toolbar.addAction(self.act_fit_page)
        self.zoom_combo = QComboBox(self)
        self.zoom_combo.setEditable(True)
        self.zoom_combo.addItems(
            ["8.33%", "12.5%", "25%", "50%", "75%", "100%", "150%", "200%", "400%", "800%"]
        )
        self.zoom_combo.setCurrentText("100%")
        self.zoom_combo.setFixedWidth(90)
        self.zoom_combo.activated.connect(self._on_zoom_combo)
        self.zoom_combo.lineEdit().returnPressed.connect(self._on_zoom_combo)
        toolbar.addWidget(self.zoom_combo)
        toolbar.addSeparator()

        self.page_spin = QSpinBox(self)
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_spin.setToolTip("Номер страницы")
        self.page_spin.valueChanged.connect(self._on_spin_page)
        toolbar.addWidget(self.page_spin)
        toolbar.addAction(self.act_insert_page)
        toolbar.addAction(self.act_delete_page)
        toolbar.addAction(self.act_move_page_prev)
        toolbar.addAction(self.act_move_page_next)
        toolbar.addAction(self.act_import_images)
        toolbar.addSeparator()
        toolbar.addAction(self.act_ocr_page)

        shape_toolbar = QToolBar("Фигуры", self)
        shape_toolbar.setMovable(False)
        shape_toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(shape_toolbar)
        for tool in (
            Tool.ARROW,
            Tool.LINE,
            Tool.RECT,
            Tool.OVAL,
            Tool.CLOUD,
            Tool.POLYLINE,
            Tool.POLYGON,
            Tool.STAMP,
            Tool.ERASER,
        ):
            action = self._tool_actions[tool]
            action.setText(self._tool_label(tool))
            shape_toolbar.addAction(action)

    def _on_spin_page(self, value: int) -> None:
        if not self._updating_page_spin:
            self.viewer.goto_page(value - 1)

    def _on_zoom_combo(self) -> None:
        text = self.zoom_combo.currentText().replace("%", "").replace(",", ".").strip()
        try:
            zoom = float(text) / 100
        except ValueError:
            self.zoom_combo.setCurrentText(f"{self.viewer.zoom * 100:.0f}%")
            return
        self.viewer.set_zoom(zoom)

    @staticmethod
    def _tool_label(tool: Tool) -> str:
        return {
            Tool.SELECT: "▣ Выбор",
            Tool.SNAPSHOT: "▧ Снимок",
            Tool.HIGHLIGHT: "▨ Выделение",
            Tool.UNDERLINE: "▂ Подчёркивание",
            Tool.STRIKEOUT: "▿ Зачёркивание",
            Tool.NOTE: "● Заметка",
            Tool.FREETEXT: "T Текст",
            Tool.INK: "✎ Карандаш",
            Tool.ARROW: "↗ Стрелка",
            Tool.LINE: "╱ Линия",
            Tool.RECT: "▭ Прямоуг.",
            Tool.OVAL: "◯ Овал",
            Tool.CLOUD: "☁ Облако",
            Tool.POLYLINE: "⌁ Ломаная",
            Tool.POLYGON: "⬡ Многоуг.",
            Tool.STAMP: "◎ Штамп",
            Tool.ERASER: "⌫ Ластик",
        }[tool]

    def _create_status_bar(self) -> None:
        status = QStatusBar(self)
        self.setStatusBar(status)
        self._page_label = QLabel("Страница: —")
        self._zoom_label = QLabel("Масштаб: —")
        self._file_label = QLabel("Файл не открыт")
        status.addPermanentWidget(self._page_label)
        status.addPermanentWidget(self._zoom_label)
        status.addPermanentWidget(self._file_label, 1)
        status.showMessage("Откройте PDF-файл (Ctrl+O) или перетащите его в окно")

    # -- file handling ------------------------------------------------------
    def _rebuild_recent_menu(self) -> None:
        self._recent_menu.clear()
        recent = self._settings.value("recentFiles", []) or []
        if isinstance(recent, str):
            recent = [recent]
        for path in recent[:10]:
            action = self._recent_menu.addAction(Path(path).name)
            action.setData(path)
            action.setToolTip(str(path))
            action.triggered.connect(lambda _checked=False, p=path: self.open_pdf(p))
        self._recent_menu.setEnabled(bool(recent))

    def _remember_file(self, path: str) -> None:
        recent = self._settings.value("recentFiles", []) or []
        if isinstance(recent, str):
            recent = [recent]
        recent = [item for item in recent if item != path]
        recent.insert(0, path)
        self._settings.setValue("recentFiles", recent[:10])
        self._rebuild_recent_menu()

    def new_document(self) -> TabState:
        """Create an empty untitled document in a new tab."""
        self._untitled_counter += 1
        doc = fitz.open()
        state = self._create_tab(
            doc, None, title=f"Без имени {self._untitled_counter}"
        )
        self.statusBar().showMessage("Создан новый документ — добавьте изображения", 4000)
        return state

    def open_dialog(self) -> None:
        start = self._settings.value("lastDir", str(Path.home()), str)
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Открыть PDF", start, "PDF-файлы (*.pdf);;Все файлы (*.*)"
        )
        for path in paths:
            self.open_pdf(path)

    def open_pdf(self, path: str) -> bool:
        """Open a PDF in its own tab; an already open file is simply activated."""
        try:
            resolved = Path(path).resolve()
        except OSError:  # pragma: no cover - unusual path
            resolved = Path(path)
        for index, state in enumerate(self._states):
            if state.path:
                try:
                    if Path(state.path).resolve() == resolved:
                        self._activate_tab(index)
                        return True
                except OSError:  # pragma: no cover
                    pass

        password = ""
        try:
            doc = fitz.open(path)
            if doc.needs_pass:
                entered, ok = QInputDialog.getText(
                    self,
                    "Пароль",
                    "PDF защищён паролем:",
                    QLineEdit.EchoMode.Password,
                )
                if not ok or not doc.authenticate(entered):
                    doc.close()
                    QMessageBox.warning(
                        self, "Ошибка", "Неверный пароль или файл не удалось открыть."
                    )
                    return False
                password = entered
            if len(doc) == 0:
                try:
                    doc.repair()
                except Exception:
                    pass
            if len(doc) == 0:
                doc.close()
                message = (
                    f"Файл «{Path(path).name}» не содержит страниц или повреждён.\n\n"
                    "PyMuPDF не смог восстановить структуру PDF (отсутствует "
                    "каталог страниц). Попробуйте открыть другую копию файла "
                    "или скачать документ заново."
                )
                QMessageBox.warning(self, "Файл не открыт", message)
                self.statusBar().showMessage("Не удалось открыть файл: повреждённый PDF", 8000)
                return False
        except Exception as exc:
            QMessageBox.critical(
                self, "Ошибка", f"Не удалось открыть файл «{Path(path).name}»:\n{exc}"
            )
            self.statusBar().showMessage("Не удалось открыть файл", 8000)
            return False

        self._create_tab(doc, path, password)
        self._settings.setValue("lastDir", str(Path(path).parent))
        self._remember_file(path)
        self.statusBar().showMessage(f"Открыт файл: {Path(path).name}", 4000)
        return True

    def close_document(self) -> bool:
        """Close the active tab. Returns False if the user cancelled."""
        state = self._active
        if state is None:
            return True
        if state.modified:
            self._activate_tab(self._states.index(state))
            answer = QMessageBox.question(
                self,
                "Несохранённые изменения",
                f"Сохранить изменения в «{self._tab_title(state).rstrip(' *')}»?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Save:
                if not self.save():
                    return False
            elif answer != QMessageBox.StandardButton.Discard:
                return False

        index = self._states.index(state)
        self._disconnect_viewer(state.viewer)
        state.viewer.close_document()
        state.doc.close()
        self.view_stack.removeWidget(state.viewer)
        state.viewer.deleteLater()
        self.tab_bar.removeTab(index)
        self._undo_group.removeStack(state.undo_stack)
        state.undo_stack.deleteLater()
        self._states.pop(index)

        if self._states:
            self._activate_tab(min(index, len(self._states) - 1))
        else:
            self._active_index = -1
            self._undo_group.setActiveStack(self._empty_stack)
            for panel in (
                self.thumb_panel,
                self.bookmark_panel,
                self.search_panel,
                self.comments_panel,
            ):
                panel.set_viewer(self._empty_viewer)
            self.view_stack.setCurrentWidget(self._empty_viewer)
            self.tab_bar.setVisible(False)
            self._page_label.setText("Страница: —")
            self._zoom_label.setText("Масштаб: —")
            self._file_label.setText("Файл не открыт")
            self._update_title()
            self._update_actions()
            self._refresh_panels()
        return True

    def next_tab(self) -> None:
        if len(self._states) > 1:
            self._activate_tab((self._active_index + 1) % len(self._states))

    def previous_tab(self) -> None:
        if len(self._states) > 1:
            self._activate_tab((self._active_index - 1) % len(self._states))

    def save(self) -> bool:
        if self._doc is None:
            return False
        if len(self._doc) == 0:
            QMessageBox.warning(self, "Ошибка сохранения", "Документ не содержит страниц.")
            return False
        if self._path is None:
            return self.save_as()
        try:
            ann.save_document(self._doc)
        except Exception:
            return self.save_as()
        self._mark_clean()
        self.statusBar().showMessage("Файл сохранён", 3000)
        return True

    def save_as(self) -> bool:
        if self._doc is None:
            return False
        default = self._path or str(Path.home() / "document.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, "Сохранить PDF как", default, "PDF-файлы (*.pdf)"
        )
        if not path:
            return False
        try:
            ann.save_document(self._doc, path)
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить файл:\n{exc}")
            return False
        self._path = path
        self._mark_clean()
        self._update_title()
        self._file_label.setText(Path(path).name)
        self.statusBar().showMessage("Файл сохранён", 3000)
        return True

    def _mark_clean(self) -> None:
        self._undo_stack.setClean()
        self._modified = False
        self._update_title()

    def _confirm_discard(self) -> bool:
        state = self._active
        if state is None or not state.modified:
            return True
        self._activate_tab(self._states.index(state))
        answer = QMessageBox.question(
            self,
            "Несохранённые изменения",
            f"Сохранить изменения в «{self._tab_title(state).rstrip(' *')}»?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save()
        return answer == QMessageBox.StandardButton.Discard

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        # Every open tab must be saved or discarded before the window closes.
        for index in reversed(range(len(self._states))):
            self._activate_tab(index)
            if not self._confirm_discard():
                event.ignore()
                return
        event.accept()

    def _update_title(self) -> None:
        active = self._active
        name = (
            (Path(active.path).name if active.path else active.title or "без файла")
            if active is not None
            else "без файла"
        )
        mark = " *" if active is not None and active.modified else ""
        self.setWindowTitle(f"PDF Noter — {name}{mark}")
        for state in self._states:
            self._refresh_tab_title(state)

    def _on_modified(self, *_args) -> None:
        self._modified = True
        self._update_title()

    def _on_clean_changed(self, clean: bool) -> None:
        self._modified = not clean
        self._update_title()

    def _on_operation_started(self, label: str) -> None:
        if self._doc is None:
            self._pending_snapshot = None
            self._pending_page = None
            return
        self._pending_page = self.viewer.page_index
        try:
            self._pending_snapshot = self._doc.tobytes()
        except ValueError:
            # A brand-new document has no pages yet and cannot be serialised.
            # An empty byte string is our snapshot of that initial state.
            self._pending_snapshot = b"" if len(self._doc) == 0 else None
        except Exception:
            self._pending_snapshot = None

    def _on_operation_finished(self, label: str) -> None:
        before = self._pending_snapshot
        page_before = self._pending_page
        self._pending_snapshot = None
        self._pending_page = None
        if before is None or self._doc is None:
            return
        try:
            after = self._doc.tobytes()
        except Exception:
            return
        if before == after:
            return
        self._undo_stack.push(
            DocumentSnapshotCommand(
                self,
                label,
                before,
                after,
                page_before,
                self.viewer.page_index,
            )
        )

    def _restore_snapshot(self, data: bytes, page_index: int | None = None) -> None:
        old = self._doc
        try:
            if data == b"":  # undo back to a brand-new empty document
                doc = fitz.open()
            else:
                doc = fitz.open(stream=data, filetype="pdf")
                if doc.needs_pass and self._password:
                    doc.authenticate(self._password)
        except Exception as exc:
            QMessageBox.warning(self, "Отмена", f"Не удалось восстановить документ:\n{exc}")
            return
        self._pending_snapshot = None
        self.viewer.replace_document(doc)
        self._doc = doc
        if page_index is not None:
            self.viewer.goto_page(page_index)
        if old is not None:
            old.close()
        self._update_actions()

    def _on_page_changed(self, index: int, count: int) -> None:
        self._updating_page_spin = True
        self.page_spin.setMaximum(max(1, count))
        self.page_spin.setValue(index + 1)
        self._updating_page_spin = False
        self._page_label.setText(f"Страница: {index + 1} / {count}" if count else "Страница: —")
        self.thumb_panel.highlight_page(index)
        self._update_actions()

    def _on_zoom_changed(self, zoom: float) -> None:
        self._zoom_label.setText(f"Масштаб: {zoom * 100:.0f}%")
        text = f"{zoom * 100:.0f}%"
        if self.zoom_combo.currentText() != text:
            self.zoom_combo.setCurrentText(text)

    def _refresh_panels(self) -> None:
        self.thumb_panel.refresh()
        self.bookmark_panel.refresh()
        self.comments_panel.refresh()
        self.search_panel.search()

    def _refresh_comments_panel(self, *_args) -> None:
        self.comments_panel.refresh()

    def _update_actions(self) -> None:
        enabled = self._doc is not None
        for action in (
            self.act_save,
            self.act_save_as,
            self.act_print,
            self.act_properties,
            self.act_close,
            self.act_copy,
            self.act_goto_page,
            self.act_first_page,
            self.act_last_page,
            self.act_rotate_left,
            self.act_rotate_right,
            self.act_rotate_all_left,
            self.act_rotate_all_right,
            self.act_crop,
            self.act_extract_page,
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_fit_page,
            self.act_fit_width,
            self.act_next_page,
            self.act_prev_page,
            self.act_insert_page,
            self.act_append_page,
            self.act_delete_page,
            self.act_ocr_page,
            self.act_ocr_all,
            self.act_color,
            self.act_delete,
            self.act_comments_summary,
        ):
            action.setEnabled(enabled)

        # Image sources work even with no document: they create a new one.
        for action in (
            self.act_import_images,
            self.act_import_clipboard,
            self.act_import_scan,
            self.act_import_camera,
        ):
            action.setEnabled(True)

        self.act_close.setEnabled(bool(self._states))
        self.act_next_tab.setEnabled(len(self._states) > 1)
        self.act_prev_tab.setEnabled(len(self._states) > 1)

        page_index = self.viewer.page_index
        page_count = self.viewer.page_count()
        movable = enabled and page_count > 1
        for action in (
            self.act_move_page_prev,
            self.act_move_page_next,
            self.act_move_page_first,
            self.act_move_page_last,
            self.act_move_page_steps,
        ):
            action.setEnabled(movable)
        self.act_move_page_prev.setEnabled(movable and page_index > 0)
        self.act_move_page_first.setEnabled(movable and page_index > 0)
        self.act_move_page_next.setEnabled(movable and page_index < page_count - 1)
        self.act_move_page_last.setEnabled(movable and page_index < page_count - 1)

        has_annotation = self.viewer.selected_annotation() is not None
        self.act_annotation_properties.setEnabled(enabled and has_annotation)
        self.act_reply.setEnabled(enabled and has_annotation)
        self.page_spin.setEnabled(enabled)

    # -- pages --------------------------------------------------------------
    def insert_page(self) -> None:
        self.viewer.insert_page(after_current=True)

    def append_page(self) -> None:
        self.viewer.insert_page(after_current=False)

    def delete_page(self) -> None:
        if self._doc is None:
            return
        if len(self._doc) <= 1:
            self.statusBar().showMessage(
                "В документе должна остаться хотя бы одна страница", 3000
            )
            return
        answer = QMessageBox.question(
            self,
            "Удаление страницы",
            f"Удалить страницу {self.viewer.page_index + 1}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.viewer.delete_current_page()

    def move_current_page(self, destination: str | int) -> None:
        self.viewer.move_current_page(destination)

    def move_page_by_steps(self) -> None:
        """Move the page by a signed offset: negative to first, positive to last."""
        if self._doc is None or len(self._doc) < 2:
            return
        limit = len(self._doc) - 1
        steps, ok = QInputDialog.getInt(
            self,
            "Перемещение страницы",
            "Сдвиг (− — к первой странице, + — к последней):",
            1,
            -limit,
            limit,
            1,
        )
        if ok:
            self.viewer.move_current_page(steps)

    def goto_page_dialog(self) -> None:
        if self._doc is None:
            return
        number, ok = QInputDialog.getInt(
            self,
            "Переход на страницу",
            f"Номер страницы (1–{len(self._doc)}):",
            self.viewer.page_index + 1,
            1,
            len(self._doc),
        )
        if ok:
            self.viewer.goto_page(number - 1)

    def set_layout(self, mode: LayoutMode) -> None:
        self.viewer.set_layout_mode(mode)
        self._layout_actions[mode].setChecked(True)

    def rotate_pages(self, degrees: int, all_pages: bool = False) -> None:
        self.viewer.rotate_pages(degrees, all_pages=all_pages)
        self.thumb_panel.refresh()

    def crop_pages(self) -> None:
        page = self.viewer._page()
        if self._doc is None or page is None:
            return
        dialog = CropDialog(page, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        left, top, right, bottom = dialog.margins()
        box = doc_ops.crop_box(page, left, top, right, bottom)
        self.viewer.crop_pages(box, all_pages=dialog.apply_to_all())

    def extract_current_page(self) -> None:
        """Save the current page as a separate PDF file."""
        if self._doc is None:
            return
        default = (self._path or "page.pdf")
        default = str(Path(default).with_name(f"{Path(default).stem}_page.pdf"))
        target, _ = QFileDialog.getSaveFileName(
            self, "Извлечь страницу", default, "PDF-файлы (*.pdf)"
        )
        if not target:
            return
        try:
            output = fitz.open()
            output.insert_pdf(self._doc, from_page=self.viewer.page_index, to_page=self.viewer.page_index)
            output.save(target)
            output.close()
            self.statusBar().showMessage("Страница сохранена в отдельный файл", 3000)
        except Exception as exc:
            QMessageBox.warning(self, "Извлечение страницы", str(exc))

    def print_document(self) -> None:
        if self._doc is None:
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            painter = QPainter(printer)
            rect = printer.pageRect(QPrinter.Unit.DevicePixel)
            for index in range(len(self._doc)):
                page = self._doc.load_page(index)
                scale = min(rect.width() / page.rect.width, rect.height() / page.rect.height)
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                image = QImage(
                    pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888
                )
                target_x = (rect.width() - pix.width) / 2
                target_y = (rect.height() - pix.height) / 2
                painter.drawImage(int(target_x), int(target_y), image)
                if index < len(self._doc) - 1:
                    printer.newPage()
            painter.end()
            self.statusBar().showMessage("Документ отправлен на печать", 3000)
        except Exception as exc:
            QMessageBox.warning(self, "Печать", f"Не удалось напечатать документ:\n{exc}")

    def show_properties(self) -> None:
        if self._doc is None:
            return
        PropertiesDialog(self._doc, self._path, self).exec()

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    # -- annotation properties ---------------------------------------------
    def choose_stamp(self) -> None:
        labels = [
            "Утверждено",
            "Черновик",
            "Конфиденциально",
            "Проверено",
            "Совершенно секретно",
        ]
        choice, ok = QInputDialog.getItem(
            self, "Штамп", "Тип штампа:", labels, self.viewer.stamp_index, False
        )
        if not ok:
            self._set_tool(Tool.SELECT)
            return
        self.viewer.set_stamp_index(labels.index(choice))
        self._set_tool(Tool.STAMP)

    def show_annotation_properties(self) -> None:
        annot = self.viewer.selected_annotation()
        if annot is None:
            self.statusBar().showMessage("Сначала выберите аннотацию", 3000)
            return
        dialog = AnnotationPropertiesDialog(annot, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.viewer.apply_annotation_properties(*dialog.values())

    def reply_to_annotation(self) -> None:
        if self.viewer.selected_annotation() is None:
            self.statusBar().showMessage("Сначала выберите комментарий", 3000)
            return
        text, ok = QInputDialog.getMultiLineText(
            self, "Ответ на комментарий", "Текст ответа:"
        )
        if ok and text.strip():
            self.viewer.reply_to_selected_annotation(text.strip())

    def show_comments_summary(self) -> None:
        if self._doc is None:
            return
        QMessageBox.information(
            self, "Сводка комментариев", doc_ops.comments_text(self._doc)
        )

    # -- images -------------------------------------------------------------
    def import_images_from_files(self) -> None:
        start = self._settings.value("lastDir", str(Path.home()), str)
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Добавить изображения", start, image_import.IMAGE_FILTER
        )
        self.import_image_paths(paths)

    def import_image_paths(
        self, paths: list[str] | list[Path], dpi: float | None = None
    ) -> None:
        """Load images from disk and insert them as pages after the current one.

        With no file open, the images become the first pages of a new document.
        """
        if not paths:
            return
        images: list[QImage] = []
        for path in paths:
            if not image_import.is_image_path(path):
                continue
            try:
                images.extend(image_import.read_images(path))
            except Exception as exc:
                QMessageBox.warning(self, "Изображение", str(exc))
        if not images:
            self.statusBar().showMessage("Изображения не выбраны", 3000)
            return
        self._ensure_document()
        self.viewer.insert_images(images, dpi=dpi)

    def _ensure_document(self) -> None:
        """Image sources must work even when the program starts with no file."""
        if self._doc is None:
            self.new_document()

    def import_image_from_clipboard(self) -> None:
        image = QApplication.clipboard().image()
        if image.isNull():
            QMessageBox.information(
                self, "Буфер обмена", "В буфере обмена нет изображения."
            )
            return
        self._ensure_document()
        self.viewer.insert_images([image])

    def choose_scan_dpi(self) -> None:
        current = self._settings.value("scanDpi", 300, int)
        try:
            current = max(72, min(1200, int(current)))
        except (TypeError, ValueError):
            current = 300
        dpi, ok = QInputDialog.getInt(
            self,
            "Разрешение сканирования",
            "DPI (72–1200, обычно 300):",
            current,
            72,
            1200,
            1,
        )
        if ok:
            self._settings.setValue("scanDpi", dpi)
            self.statusBar().showMessage(f"DPI сканирования: {dpi}", 3000)

    def import_images_from_scanner(self) -> None:
        try:
            scanners = image_import.list_scanners()
        except image_import.ImageSourceError as exc:
            QMessageBox.warning(self, "Сканер", str(exc))
            return
        if not scanners:
            QMessageBox.warning(
                self,
                "Сканер",
                "Сканеры не найдены. Установите SANE и драйвер МФУ "
                "(sudo apt install sane-utils), затем проверьте `scanimage -L` "
                "или добавьте готовые изображения через «Изображения из файлов».",
            )
            return

        device_id = scanners[0].get("id")
        if len(scanners) > 1:
            labels = [
                scanner.get("label") or scanner.get("name") or "Сканер"
                for scanner in scanners
            ]
            choice, ok = QInputDialog.getItem(
                self, "Выбор сканера", "Сканировать с устройства:", labels, 0, False
            )
            if not ok:
                return
            device_id = scanners[labels.index(choice)].get("id")

        try:
            dpi = int(self._settings.value("scanDpi", 300, int))
        except (TypeError, ValueError):
            dpi = 300
        dpi = max(72, min(1200, dpi))
        output = Path(tempfile.mkdtemp(prefix="pdfnoter_scan_"))
        try:
            try:
                paths = image_import.scan_via_sane(
                    output, device_id=device_id, dpi=dpi
                )
            except image_import.ImageSourceCancelled:
                self.statusBar().showMessage("Сканирование отменено", 3000)
                return
            except image_import.ImageSourceError as exc:
                QMessageBox.warning(
                    self,
                    "Сканер",
                    f"{exc}\n\nЕсли сканера нет, добавьте готовые изображения "
                    "через «Изображения из файлов».",
                )
                return
            self.import_image_paths(paths, dpi=getattr(paths, "dpi", None))
        finally:
            shutil.rmtree(output, ignore_errors=True)

    def import_image_from_camera(self) -> None:
        dialog = CameraDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        image = dialog.image()
        if image is None or image.isNull():
            QMessageBox.warning(self, "Камера", "Кадр не получен.")
            return
        self._ensure_document()
        self.viewer.insert_images([image])

    # -- OCR ----------------------------------------------------------------
    def run_ocr(self, all_pages: bool) -> None:
        if self._doc is None:
            return
        try:
            ocr_module.check_language(self._ocr_language)
        except ocr_module.OcrUnavailable as exc:
            QMessageBox.warning(self, "OCR недоступен", str(exc))
            return

        total = len(self._doc) if all_pages else 1
        progress = QProgressDialog("Распознавание страниц...", "Отмена", 0, total, self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(500)
        progress.setValue(0)

        def on_progress(done: int, _total: int) -> None:
            progress.setValue(done)
            self.application_process_events()

        def cancelled() -> bool:
            self.application_process_events()
            return progress.wasCanceled()

        try:
            pages, words = self.viewer.run_ocr(
                self._ocr_language, all_pages=all_pages, progress=on_progress, cancelled=cancelled
            )
        finally:
            progress.setValue(total)
        if progress.wasCanceled():
            self.statusBar().showMessage("OCR прерван", 3000)
        elif pages:
            self.statusBar().showMessage(
                f"OCR: распознано страниц: {pages}, слов добавлено: {words}", 5000
            )
        else:
            self.statusBar().showMessage(
                "OCR: на выбранных страницах уже есть распознанный текст", 5000
            )

    @staticmethod
    def application_process_events() -> None:
        QApplication.processEvents()

    def choose_ocr_language(self) -> None:
        text, ok = QInputDialog.getText(
            self,
            "Язык OCR",
            "Коды языков Tesseract (например, rus+eng):",
            text=self._ocr_language,
        )
        if not ok:
            return
        language = text.strip() or "eng"
        try:
            ocr_module.check_language(language)
        except ocr_module.OcrUnavailable as exc:
            QMessageBox.warning(self, "Язык OCR недоступен", str(exc))
            return
        self._ocr_language = language
        self._settings.setValue("ocrLanguage", language)
        installed = ocr_module.available_languages()
        self.statusBar().showMessage(
            f"Язык OCR: {language} (установлены: {', '.join(installed) or 'нет'})", 5000
        )

    # -- theme / color ------------------------------------------------------
    def _set_theme(self, mode: str) -> None:
        self._theme.set_mode(mode)
        getattr(self, f"act_{mode}_theme").setChecked(True)
        for viewer in [self._empty_viewer] + [s.viewer for s in self._states]:
            viewer.render()
        self.statusBar().showMessage("Тема изменена", 2000)

    def choose_color(self) -> None:
        color = QColorDialog.getColor(self.viewer.color(), self, "Цвет аннотаций")
        if color.isValid():
            self._color = color
            self._empty_viewer.set_color(color)
            for state in self._states:
                state.viewer.set_color(color)
            self._refresh_color_icon()

    def _refresh_color_icon(self) -> None:
        pixmap = QPixmap(20, 20)
        pixmap.fill(self.viewer.color() if hasattr(self, "viewer") else QColor("#ffd633"))
        self.act_color.setIcon(QIcon(pixmap))

    def show_about(self) -> None:
        QMessageBox.about(
            self,
            "О программе",
            "<b>PDF Noter Linux 0.6.0</b> — свободный просмотрщик PDF с аннотациями.<br><br>"
            "Возможности: несколько документов в вкладках, режимы компоновки и "
            "непрерывная прокрутка страниц, панели миниатюр/закладок/поиска/"
            "комментариев, поиск и копирование текста, снимок области, печать, "
            "аннотации и фигуры, штампы, ластик, свойства и ответы на комментарии, "
            "отмена/повтор действий, перемещение и другие операции со страницами, "
            "импорт изображений из файлов, буфера обмена, сканера SANE и камеры "
            "(работает даже без открытого документа), OCR через Tesseract, "
            "сохранение в PDF.<br><br>"
            "Независимая версия для Debian/Ubuntu; сканирование через SANE.<br>"
            "Основан на PySide6 (LGPL v3), PyMuPDF (AGPL v3) и Tesseract OCR (Apache 2.0).<br>"
            "Исходный код распространяется по лицензии AGPL-3.0-or-later.<br><br>"
            "Это независимая разработка, не связанная с PDF-XChange.",
        )

    # -- drag and drop ------------------------------------------------------
    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                path = url.toLocalFile().lower()
                if path.endswith(".pdf") or image_import.is_image_path(path):
                    event.acceptProposedAction()
                    return

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        pdfs = [path for path in paths if Path(path).suffix.lower() == ".pdf"]
        images = [path for path in paths if image_import.is_image_path(path)]
        for path in pdfs:
            self.open_pdf(path)
        if images:
            self.import_image_paths(images)
        event.acceptProposedAction()
