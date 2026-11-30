"""Tests for multi-document tabs, page moving and source acquisition."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # noqa: E402
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pdfnoter import document_ops as doc_ops  # noqa: E402
from pdfnoter.main_window import MainWindow  # noqa: E402
from pdfnoter.theme import ThemeManager  # noqa: E402


def _marked_document(pages: int = 3) -> fitz.Document:
    doc = fitz.open()
    for number in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f" PAGE{number + 1} ", fontsize=18)
    return doc


def _page_order(doc: fitz.Document) -> list[str]:
    return [
        doc.load_page(index).get_text().strip()
        for index in range(len(doc))
    ]


def _saved_pdf(pages: int) -> str:
    handle, path = tempfile.mkstemp(suffix=".pdf")
    os.close(handle)
    doc = _marked_document(pages)
    doc.save(path)
    doc.close()
    return path


class PageMoveTest(unittest.TestCase):
    def test_move_page_directions(self) -> None:
        doc = _marked_document(4)
        self.addCleanup(doc.close)
        expected = ["PAGE1", "PAGE2", "PAGE3", "PAGE4"]
        self.assertEqual(_page_order(doc), expected)

        self.assertEqual(doc_ops.move_page(doc, 0, "next"), 1)
        self.assertEqual(_page_order(doc), ["PAGE2", "PAGE1", "PAGE3", "PAGE4"])

        self.assertEqual(doc_ops.move_page(doc, 3, "previous"), 2)
        self.assertEqual(_page_order(doc), ["PAGE2", "PAGE1", "PAGE4", "PAGE3"])

        self.assertEqual(doc_ops.move_page(doc, 2, "first"), 0)
        self.assertEqual(_page_order(doc), ["PAGE4", "PAGE2", "PAGE1", "PAGE3"])

        self.assertEqual(doc_ops.move_page(doc, 0, "last"), 3)
        self.assertEqual(_page_order(doc), ["PAGE2", "PAGE1", "PAGE3", "PAGE4"])

        self.assertEqual(doc_ops.move_page(doc, 1, -1), 0)
        self.assertEqual(_page_order(doc), ["PAGE1", "PAGE2", "PAGE3", "PAGE4"])
        self.assertEqual(doc_ops.move_page(doc, 0, 0), 0)


class TabsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _window(self) -> MainWindow:
        window = MainWindow(ThemeManager(self.app))

        def cleanup() -> None:
            for state in list(window._states):
                state.undo_stack.setClean()
            while window._states:
                window.close_document()
            window.close()

        self.addCleanup(cleanup)
        return window

    def test_opening_two_files_creates_independent_tabs(self) -> None:
        first = _saved_pdf(2)
        second = _saved_pdf(4)
        self.addCleanup(lambda: os.path.exists(first) and os.remove(first))
        self.addCleanup(lambda: os.path.exists(second) and os.remove(second))

        window = self._window()
        self.assertTrue(window.open_pdf(first))
        self.assertEqual(len(window._states), 1)
        self.assertEqual(window.tab_bar.count(), 1)

        self.assertTrue(window.open_pdf(second))
        self.assertEqual(len(window._states), 2)
        self.assertEqual(window.tab_bar.count(), 2)
        self.assertEqual(window.viewer.page_count(), 4)
        self.assertEqual(Path(window._path).name, Path(second).name)

        window.previous_tab()
        self.assertEqual(window.viewer.page_count(), 2)
        self.assertEqual(Path(window._path).name, Path(first).name)

        window.next_tab()
        self.assertEqual(window.viewer.page_count(), 4)

        # Opening the same file again focuses its tab instead of duplicating it.
        self.assertTrue(window.open_pdf(first))
        self.assertEqual(len(window._states), 2)
        self.assertEqual(window.viewer.page_count(), 2)

    def test_closing_tab_keeps_the_other_document(self) -> None:
        first = _saved_pdf(2)
        second = _saved_pdf(3)
        self.addCleanup(lambda: os.path.exists(first) and os.remove(first))
        self.addCleanup(lambda: os.path.exists(second) and os.remove(second))

        window = self._window()
        window.open_pdf(first)
        window.open_pdf(second)
        self.assertTrue(window.close_document())

        self.assertEqual(len(window._states), 1)
        self.assertEqual(window.viewer.page_count(), 2)
        self.assertEqual(Path(window._path).name, Path(first).name)
        self.assertEqual(window.tab_bar.count(), 1)

        self.assertTrue(window.close_document())
        self.assertEqual(len(window._states), 0)
        self.assertIsNone(window._doc)
        self.assertEqual(window.windowTitle(), "PDF Noter — без файла")

    def test_reordering_tabs_keeps_documents_attached(self) -> None:
        first = _saved_pdf(2)
        second = _saved_pdf(3)
        self.addCleanup(lambda: os.path.exists(first) and os.remove(first))
        self.addCleanup(lambda: os.path.exists(second) and os.remove(second))

        window = self._window()
        window.open_pdf(first)
        window.open_pdf(second)
        window.tab_bar.moveTab(0, 1)

        self.assertEqual(
            [Path(state.path).name for state in window._states],
            [Path(second).name, Path(first).name],
        )
        self.assertEqual(
            [window.tab_bar.tabData(i) for i in range(window.tab_bar.count())],
            [0, 1],
        )
        window._activate_tab(0)
        self.assertEqual(window.viewer.page_count(), 3)
        window._activate_tab(1)
        self.assertEqual(window.viewer.page_count(), 2)

    def test_undo_history_belongs_to_a_tab(self) -> None:
        first = _saved_pdf(2)
        second = _saved_pdf(3)
        self.addCleanup(lambda: os.path.exists(first) and os.remove(first))
        self.addCleanup(lambda: os.path.exists(second) and os.remove(second))

        window = self._window()
        window.open_pdf(first)
        window.viewer.insert_page(after_current=True)
        self.assertEqual(window.viewer.page_count(), 3)
        self.assertTrue(window._undo_stack.canUndo())

        window.open_pdf(second)
        self.assertFalse(window._undo_stack.canUndo())
        window.previous_tab()
        self.assertTrue(window._undo_stack.canUndo())
        window._undo_stack.undo()
        self.assertEqual(window.viewer.page_count(), 2)

    def test_move_page_actions_and_undo(self) -> None:
        path = _saved_pdf(4)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        window = self._window()
        window.open_pdf(path)

        window.move_current_page("last")
        self.assertEqual(window.viewer.page_index, 3)
        self.assertEqual(_page_order(window._doc), ["PAGE2", "PAGE3", "PAGE4", "PAGE1"])

        window.move_current_page("first")
        self.assertEqual(window.viewer.page_index, 0)
        self.assertEqual(_page_order(window._doc), ["PAGE1", "PAGE2", "PAGE3", "PAGE4"])

        window.move_current_page(2)
        self.assertEqual(window.viewer.page_index, 2)
        self.assertEqual(_page_order(window._doc), ["PAGE2", "PAGE3", "PAGE1", "PAGE4"])

        window._undo_stack.undo()
        self.assertEqual(_page_order(window._doc), ["PAGE1", "PAGE2", "PAGE3", "PAGE4"])
        self.assertEqual(window.viewer.page_index, 0)

    def test_image_source_without_open_file_creates_document(self) -> None:
        window = self._window()
        self.assertIsNone(window._doc)
        self.assertTrue(window.act_import_clipboard.isEnabled())

        image = QImage(60, 80, QImage.Format.Format_RGB888)
        image.fill("#336699")
        QApplication.clipboard().setImage(image)

        window.import_image_from_clipboard()
        self.assertIsNotNone(window._doc)
        self.assertEqual(len(window._states), 1)
        self.assertEqual(window.viewer.page_count(), 1)
        self.assertEqual(len(window._doc.load_page(0).get_images()), 1)
        self.assertTrue(window.act_save.isEnabled())
        self.assertEqual(window.tab_bar.count(), 1)


if __name__ == "__main__":
    unittest.main()
