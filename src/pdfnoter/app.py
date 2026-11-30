"""Application entry point."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from .main_window import MainWindow
from .theme import ThemeManager


def main() -> int:
    QApplication.setOrganizationName("PDFNoter")
    QApplication.setApplicationName("PDF Noter")
    QApplication.setApplicationVersion("0.6.0-linux")

    app = QApplication(sys.argv)
    app.setAttribute(Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)

    theme = ThemeManager(app)
    theme.apply()

    window = MainWindow(theme)
    # Every PDF named on the command line gets its own tab. Images become
    # pages of a new document (created on demand by the import logic).
    for path in sys.argv[1:]:
        if path.lower().endswith(".pdf"):
            window.open_pdf(path)
    images = [path for path in sys.argv[1:] if not path.lower().endswith(".pdf")]
    if images:
        window.import_image_paths(images)
    window.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
