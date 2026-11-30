"""Small Qt dialogs used by the main window.

All widgets are generic Qt controls; no assets from other PDF applications
are used.
"""

from __future__ import annotations

try:  # PyMuPDF >= 1.24 exposes the canonical module name
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older releases
    import fitz

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)


class CropDialog(QDialog):
    """Ask for margins to trim from a page, in PDF points."""

    def __init__(self, page: fitz.Page, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Обрезка страниц")
        self.setMinimumWidth(320)

        maximum = max(page.rect.width, page.rect.height)
        self.left = QDoubleSpinBox(self)
        self.top = QDoubleSpinBox(self)
        self.right = QDoubleSpinBox(self)
        self.bottom = QDoubleSpinBox(self)
        for spin in (self.left, self.top, self.right, self.bottom):
            spin.setRange(0.0, maximum)
            spin.setDecimals(1)
            spin.setSuffix(" pt")

        self.all_pages = QCheckBox("Применить ко всем страницам", self)

        form = QFormLayout()
        form.addRow("Слева:", self.left)
        form.addRow("Сверху:", self.top)
        form.addRow("Справа:", self.right)
        form.addRow("Снизу:", self.bottom)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.all_pages)
        layout.addWidget(buttons)

    def margins(self) -> tuple[float, float, float, float]:
        return (
            self.left.value(),
            self.top.value(),
            self.right.value(),
            self.bottom.value(),
        )

    def apply_to_all(self) -> bool:
        return self.all_pages.isChecked()


class PropertiesDialog(QDialog):
    """Read-only document properties in the spirit of classic PDF viewers."""

    def __init__(self, doc: fitz.Document, path: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Свойства документа")
        self.setMinimumWidth(420)

        metadata = doc.metadata or {}
        pdf_version = getattr(doc, "pdf_version", lambda: None)()
        rows = [
            ("Файл:", path or "без файла"),
            ("Страниц:", str(len(doc))),
            ("Формат PDF:", f"{pdf_version / 10:.1f}" if pdf_version else "—"),
            ("Шифрование:", "да" if doc.is_encrypted else "нет"),
            ("Заголовок:", metadata.get("title", "") or "—"),
            ("Автор:", metadata.get("author", "") or "—"),
            ("Тема:", metadata.get("subject", "") or "—"),
            ("Ключевые слова:", metadata.get("keywords", "") or "—"),
            ("Создатель:", metadata.get("creator", "") or "—"),
            ("Производитель:", metadata.get("producer", "") or "—"),
            ("Дата создания:", metadata.get("creationDate", "") or "—"),
            ("Дата изменения:", metadata.get("modDate", "") or "—"),
        ]

        form = QFormLayout()
        for label, value in rows:
            widget = QLabel(value)
            widget.setWordWrap(True)
            widget.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            form.addRow(label, widget)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Close, parent=self
        )
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)


class AnnotationPropertiesDialog(QDialog):
    """Editable author, subject, text, opacity and border width."""

    def __init__(self, annot: fitz.Annot, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Свойства аннотации")
        self.setMinimumWidth(420)

        info = dict(annot.info or {})
        self.author = QLineEdit(str(info.get("title", "")), self)
        self.subject = QLineEdit(str(info.get("subject", "")), self)
        self.content = QPlainTextEdit(str(info.get("content", "")), self)
        self.opacity = QDoubleSpinBox(self)
        self.opacity.setRange(0.05, 1.0)
        self.opacity.setSingleStep(0.05)
        self.opacity.setDecimals(2)
        try:
            self.opacity.setValue(float(annot.opacity))
        except Exception:
            self.opacity.setValue(1.0)
        self.border = QDoubleSpinBox(self)
        self.border.setRange(0.0, 20.0)
        self.border.setDecimals(1)
        self.border.setValue(float((annot.border or {}).get("width", 1.0)))

        form = QFormLayout()
        form.addRow("Автор:", self.author)
        form.addRow("Тема:", self.subject)
        form.addRow("Текст:", self.content)
        form.addRow("Непрозрачность:", self.opacity)
        form.addRow("Толщина границы:", self.border)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, str, str, float, float]:
        return (
            self.author.text(),
            self.subject.text(),
            self.content.toPlainText(),
            self.opacity.value(),
            self.border.value(),
        )
