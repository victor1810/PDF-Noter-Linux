"""Tests for Viewer-parity batches: panels, layout, search, annotations, page tools."""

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

from pdfnoter import annotations as ann  # noqa: E402
from pdfnoter import document_ops as doc_ops  # noqa: E402
from pdfnoter.dialogs import (  # noqa: E402
    AnnotationPropertiesDialog,
    CropDialog,
    PropertiesDialog,
)
from pdfnoter.main_window import MainWindow  # noqa: E402
from pdfnoter.theme import ThemeManager  # noqa: E402
from pdfnoter.viewer import LayoutMode, Tool  # noqa: E402


def _document(pages: int = 1) -> fitz.Document:
    doc = fitz.open()
    for number in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100 + number * 10), f"Alpha beta {number}", fontsize=14)
    return doc


class DocumentOpsTest(unittest.TestCase):
    def test_search_options_and_text_selection(self) -> None:
        doc = _document(2)
        self.addCleanup(doc.close)

        matches = doc_ops.search_document(doc, "alpha")
        self.assertEqual(len(matches), 2)

        strict = doc_ops.search_document(doc, "Alpha", case_sensitive=True)
        self.assertEqual(len(strict), 2)
        self.assertEqual(doc_ops.search_document(doc, "alpha", case_sensitive=True), [])

        whole = doc_ops.search_document(doc, "beta", whole_words=True)
        self.assertEqual(len(whole), 2)

        text = doc_ops.text_in_rect(doc.load_page(0), ann.Rect(60, 80, 200, 120))
        self.assertIn("Alpha", text)
        self.assertIn("beta", text)

    def test_rotation_crop_and_outline(self) -> None:
        doc = _document(2)
        self.addCleanup(doc.close)

        self.assertEqual(doc_ops.rotate_pages(doc, [0], 90), 1)
        self.assertEqual(doc.load_page(0).rotation, 90)

        box = doc_ops.crop_box(doc.load_page(1), left=10, top=20, right=30, bottom=40)
        self.assertAlmostEqual(box.x0, 10)
        self.assertAlmostEqual(box.y0, 20)
        self.assertEqual(doc_ops.crop_pages(doc, [1], box), 1)

        entries = doc_ops.add_bookmark(doc, "Глава 1", 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].page, 1)
        entries = doc_ops.delete_bookmark(doc, 0)
        self.assertEqual(entries, [])

    def test_comments_are_collected(self) -> None:
        doc = _document()
        self.addCleanup(doc.close)
        page = doc.load_page(0)
        note = page.add_text_annot(fitz.Point(100, 100), "Проверка")
        note.set_info(title="Tester", content="Проверка")
        note.update()

        comments = doc_ops.comments(doc)
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0].content, "Проверка")
        self.assertEqual(comments[0].author, "Tester")

    def test_shapes_polygons_and_stamps(self) -> None:
        doc = _document()
        self.addCleanup(doc.close)
        page = doc.load_page(0)
        box = ann.Rect(80, 200, 220, 300)

        for kind in ("line", "arrow", "rect", "oval", "cloud"):
            self.assertIsNotNone(ann.add_shape(page, kind, box))
        self.assertIsNotNone(
            ann.add_polygon(
                page,
                [ann.Point(80, 320), ann.Point(200, 320), ann.Point(140, 400)],
                closed=True,
            )
        )
        self.assertIsNotNone(
            ann.add_polygon(
                page,
                [ann.Point(220, 320), ann.Point(300, 400)],
                closed=False,
            )
        )
        stamp = ann.add_stamp(page, ann.Rect(320, 200, 480, 280), index=2)
        self.assertIsNotNone(stamp)

        comments = doc_ops.comments(doc)
        self.assertEqual(len(comments), 8)
        summary = doc_ops.comments_text(doc)
        self.assertIn("Сводка комментариев", summary)
        self.assertIn("Страница 1", summary)

    def test_annotation_properties_and_replies(self) -> None:
        doc = _document()
        self.addCleanup(doc.close)
        page = doc.load_page(0)
        annot = ann.add_note(page, ann.Point(100, 100), "Исходный текст")

        ann.update_annotation(
            annot,
            author="Tester",
            subject="Проверка",
            content="Новый текст",
            opacity=0.5,
            border_width=3.0,
        )
        info = annot.info or {}
        self.assertEqual(info["title"], "Tester")
        self.assertEqual(info["subject"], "Проверка")
        self.assertEqual(info["content"], "Новый текст")
        self.assertAlmostEqual(float(annot.opacity), 0.5, places=2)

        ann.reply_to_annotation(annot, "Ответ")
        self.assertIn("Ответ", str(annot.info.get("content", "")))


class ViewerParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _window(self, pages: int = 3) -> MainWindow:
        handle, path = tempfile.mkstemp(suffix=".pdf")
        os.close(handle)
        doc = _document(pages)
        doc.save(path)
        doc.close()

        window = MainWindow(ThemeManager(self.app))
        self.assertTrue(window.open_pdf(path))

        def cleanup() -> None:
            window._mark_clean()
            window.close()
            try:
                os.remove(path)
            except OSError:
                pass

        self.addCleanup(cleanup)
        return window

    def test_layout_modes_change_visible_pages(self) -> None:
        window = self._window(4)
        viewer = window.viewer

        self.assertEqual(viewer.layout_mode, LayoutMode.CONTINUOUS)
        self.assertEqual(sum(item.isVisible() for item in viewer._page_items), 4)
        self.assertLess(viewer._page_tops[0], viewer._page_tops[1])

        viewer.set_layout_mode(LayoutMode.TWO_CONTINUOUS)
        self.assertEqual(sum(item.isVisible() for item in viewer._page_items), 4)
        self.assertNotEqual(viewer._page_lefts[0], viewer._page_lefts[1])

        viewer.set_layout_mode(LayoutMode.SINGLE)
        self.assertEqual(sum(item.isVisible() for item in viewer._page_items), 1)

        viewer.set_layout_mode(LayoutMode.TWO)
        self.assertEqual(sum(item.isVisible() for item in viewer._page_items), 2)

    def test_panels_refresh_from_document(self) -> None:
        window = self._window(2)
        viewer = window.viewer

        viewer.add_bookmark("Глава")
        page = viewer._page()
        assert page is not None
        note = page.add_text_annot(fitz.Point(90, 90), "Замечание")
        note.set_info(title="Tester", content="Замечание")
        note.update()
        window._refresh_panels()

        self.assertEqual(window.bookmark_panel._tree.topLevelItemCount(), 1)
        self.assertEqual(window.comments_panel._tree.topLevelItemCount(), 1)
        self.assertEqual(window.thumb_panel._list.count(), 2)

        window.search_panel._query.setText("Alpha")
        window.search_panel.search()
        self.assertEqual(window.search_panel._results.count(), 2)
        viewer.select_search_match(1)
        self.assertEqual(viewer.page_index, 1)

    def test_copy_selection_and_snapshot_use_clipboard(self) -> None:
        window = self._window()
        viewer = window.viewer
        page = viewer._page()
        assert page is not None

        viewer._selected_text = doc_ops.text_in_rect(
            page, ann.Rect(60, 80, 200, 120)
        )
        self.assertTrue(viewer.copy_selection())
        self.assertIn("Alpha", QApplication.clipboard().text())

        image = QImage(40, 40, QImage.Format.Format_RGB888)
        image.fill("#ff0000")
        QApplication.clipboard().setImage(image)
        self.assertTrue(viewer.take_snapshot(ann.Rect(60, 80, 160, 160), 0))
        self.assertFalse(QApplication.clipboard().image().isNull())

    def test_properties_and_crop_dialogs_can_be_created(self) -> None:
        window = self._window()
        properties = PropertiesDialog(window._doc, window._path, window)
        properties.close()
        crop = CropDialog(window.viewer._page(), window)
        crop.close()
        self.assertEqual(crop.margins(), (0.0, 0.0, 0.0, 0.0))

    def test_shape_tools_and_annotation_actions_exist(self) -> None:
        window = self._window()
        viewer = window.viewer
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
            self.assertIn(tool, window._tool_actions)
            viewer.set_tool(tool)

        viewer.set_stamp_index(2)
        self.assertEqual(viewer.stamp_index, 2)
        self.assertIsNotNone(window.act_annotation_properties)
        self.assertIsNotNone(window.act_reply)
        self.assertIsNotNone(window.act_comments_summary)

    def test_viewer_updates_replies_and_erases_annotations(self) -> None:
        window = self._window()
        viewer = window.viewer
        page = viewer._page()
        assert page is not None
        annot = ann.add_note(page, ann.Point(120, 120), "Заметка")

        viewer.select_annotation(0, 0)
        self.assertIsNotNone(viewer.selected_annotation())
        self.assertTrue(
            viewer.apply_annotation_properties(
                "Tester", "Тема", "Обновлено", 0.75, 2.5
            )
        )
        self.assertEqual(str((annot.info or {}).get("content", "")), "Обновлено")

        viewer.select_annotation(0, 0)
        self.assertTrue(viewer.reply_to_selected_annotation("Ответ"))
        self.assertIn("Ответ", str((annot.info or {}).get("content", "")))

        self.assertEqual(viewer.erase_annotations([ann.Point(120, 120)], 0), 1)
        self.assertEqual(sum(1 for _ in viewer._page().annots() or ()), 0)

    def test_annotation_properties_dialog_can_be_created(self) -> None:
        window = self._window()
        page = window.viewer._page()
        assert page is not None
        annot = ann.add_note(page, ann.Point(100, 100), "Текст")
        dialog = AnnotationPropertiesDialog(annot, window)
        dialog.close()
        author, subject, content, opacity, border = dialog.values()
        self.assertEqual(content, "Текст")
        self.assertGreaterEqual(opacity, 0.05)
        self.assertGreaterEqual(border, 0.0)
        self.assertIsInstance(author, str)
        self.assertIsInstance(subject, str)


if __name__ == "__main__":
    unittest.main()
