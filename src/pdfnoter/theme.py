"""Light / dark / system theme support for Qt 6 (PySide6)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings, QObject, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

SYSTEM = "system"
DARK = "dark"
LIGHT = "light"
MODES = (SYSTEM, DARK, LIGHT)


def _system_is_dark() -> bool:
    """Best-effort detection of the desktop preference on Linux.

    Qt 6.5+ reports the native colour scheme directly. Older Qt releases on
    GNOME are handled through ``gsettings``; GTK 3 desktop settings are used
    as a final fallback.
    """
    from PySide6.QtCore import Qt

    app = QApplication.instance()
    if app is not None:
        hints = app.styleHints()
        scheme = getattr(hints, "colorScheme", None)
        if callable(scheme):
            value = scheme()
            if value == Qt.ColorScheme.Dark:
                return True
            if value == Qt.ColorScheme.Light:
                return False

    try:
        import subprocess

        result = subprocess.run(
            [
                "gsettings",
                "get",
                "org.gnome.desktop.interface",
                "color-scheme",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0 and "dark" in result.stdout.lower():
            return True
    except (OSError, subprocess.SubprocessError):
        pass

    config = Path.home() / ".config" / "gtk-3.0" / "settings.ini"
    try:
        for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().lower().startswith("gtk-application-prefer-dark-theme"):
                return "1" in line.split("=", 1)[-1]
    except OSError:
        pass
    return False


class ThemeManager(QObject):
    """Applies a palette to the whole application and tracks changes.

    ``mode`` is one of ``system``, ``dark`` or ``light`` and is stored in
    QSettings between runs. On Linux the desktop preference comes from Qt,
    GNOME ``gsettings`` or GTK settings; Qt >= 6.5 also provides live updates
    via ``colorSchemeChanged``.
    """

    themeChanged = Signal()

    def __init__(self, app: QApplication, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._app = app
        self._settings = QSettings("PDFNoter", "PDFNoter")
        mode = self._settings.value("theme", SYSTEM, str)
        self._mode = mode if mode in MODES else SYSTEM
        self._system_dark = _system_is_dark()

        hints = app.styleHints()
        if hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(self._on_native_scheme_changed)

    # -- public API ---------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_dark(self) -> bool:
        if self._mode == DARK:
            return True
        if self._mode == LIGHT:
            return False
        return self._system_dark

    def set_mode(self, mode: str) -> None:
        if mode not in MODES or mode == self._mode:
            return
        self._mode = mode
        self._settings.setValue("theme", mode)
        self.apply()

    def apply(self) -> None:
        app = self._app
        app.setStyle("Fusion")
        palette = _dark_palette() if self.is_dark else _light_palette()
        app.setPalette(palette)

        if self.is_dark:
            stylesheet = """
            QGraphicsView { background: #1b1b1f; border: 1px solid #3a3a42; }
            QToolBar { border: 0; padding: 4px; spacing: 3px; }
            QStatusBar { border-top: 1px solid #3a3a42; }
            QDockWidget::title { background: #25252b; padding: 6px; }
            """
        else:
            stylesheet = """
            QGraphicsView { background: #e4e4e7; border: 1px solid #c9c9cf; }
            QToolBar { border: 0; padding: 4px; spacing: 3px; }
            QStatusBar { border-top: 1px solid #d0d0d6; }
            QDockWidget::title { background: #f0f0f3; padding: 6px; }
            """
        app.setStyleSheet(stylesheet)
        self.themeChanged.emit()

    # -- internal -----------------------------------------------------------
    def _on_native_scheme_changed(self, scheme) -> None:
        from PySide6.QtCore import Qt

        if scheme == Qt.ColorScheme.Dark:
            self._system_dark = True
        elif scheme == Qt.ColorScheme.Light:
            self._system_dark = False
        else:
            return
        if self._mode == SYSTEM:
            self.apply()


def _make_palette(base: dict[int, QColor]) -> QPalette:
    palette = QPalette()
    for role, color in base.items():
        palette.setColor(role, color)

    window = palette.color(QPalette.ColorRole.Window)
    text = palette.color(QPalette.ColorRole.Text)
    disabled_text = QColor(text)
    disabled_text.setAlpha(130)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_text)
    palette.setColor(
        QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_text
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_text
    )
    palette.setColor(
        QPalette.ColorRole.AlternateBase,
        QColor(window).lighter(110) if text.lightness() > 128 else QColor(window).lighter(115),
    )
    return palette


def _dark_palette() -> QPalette:
    return _make_palette(
        {
            QPalette.Window: QColor("#1f1f23"),
            QPalette.WindowText: QColor("#e8e8ec"),
            QPalette.Base: QColor("#25252b"),
            QPalette.AlternateBase: QColor("#2d2d34"),
            QPalette.ToolTipBase: QColor("#2d2d34"),
            QPalette.ToolTipText: QColor("#f0f0f4"),
            QPalette.Text: QColor("#e8e8ec"),
            QPalette.Button: QColor("#2d2d34"),
            QPalette.ButtonText: QColor("#e8e8ec"),
            QPalette.BrightText: QColor("#ffffff"),
            QPalette.Highlight: QColor("#3d7ce0"),
            QPalette.HighlightedText: QColor("#ffffff"),
            QPalette.Link: QColor("#69a8ff"),
            QPalette.LinkVisited: QColor("#b18cff"),
        }
    )


def _light_palette() -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f3f3f6"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#202027"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#202027"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#f0f0f4"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#202027"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2f6fd0"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#1c5fc4"))
    return palette
