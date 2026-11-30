"""Tests for the Linux-specific pieces: SANE discovery, PNG streams and theme."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pdfnoter import image_import  # noqa: E402
from pdfnoter import theme  # noqa: E402


class SaneParsingTest(unittest.TestCase):
    SAMPLE = """
    device `hpaio:/net/HP_LaserJet_MFP_M132fn?ip=192.168.1.10' is a \\
    Hewlett-Packard HP_LaserJet_MFP_M132fn all-in-one
    device `genesys:libusb:001:004' is a Canon CanoScan flatbed scanner
    some unrelated line
    """

    def test_device_discovery_and_friendly_labels(self) -> None:
        devices = image_import.parse_scanimage_devices(self.SAMPLE)
        self.assertEqual(len(devices), 2)
        self.assertEqual(
            devices[0]["id"], "hpaio:/net/HP_LaserJet_MFP_M132fn?ip=192.168.1.10"
        )
        self.assertEqual(
            devices[0]["label"], "HP LaserJet MFP M132fn (192.168.1.10)"
        )
        self.assertEqual(devices[1]["id"], "genesys:libusb:001:004")
        self.assertEqual(devices[1]["label"], "Canon CanoScan flatbed scanner")

    def test_duplicate_devices_are_ignored(self) -> None:
        line = "device `test:scanner' is a Test Scanner"
        devices = image_import.parse_scanimage_devices(line + "\n" + line)
        self.assertEqual(len(devices), 1)

    def test_split_png_streams(self) -> None:
        images: list[bytes] = []
        for color in ("#ff0000", "#00ff00"):
            image = QImage(12, 8, QImage.Format.Format_RGB888)
            image.fill(color)
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            self.assertTrue(image.save(buffer, "PNG"))
            images.append(bytes(buffer.data()))
            buffer.close()
        streams = image_import.split_png_streams(b"".join(images))
        self.assertEqual(len(streams), 2)
        for data in streams:
            self.assertTrue(data.startswith(image_import.PNG_SIGNATURE))
            self.assertFalse(QImage.fromData(data).isNull())


class LinuxThemeTest(unittest.TestCase):
    def test_gnome_dark_preference_is_detected(self) -> None:
        class Result:
            returncode = 0
            stdout = " 'dark'\n"
            stderr = ""

        with patch("pdfnoter.theme.QApplication.instance", return_value=None), patch(
            "subprocess.run", return_value=Result()
        ):
            self.assertTrue(theme._system_is_dark())

    def test_light_preference_is_detected(self) -> None:
        class Result:
            returncode = 0
            stdout = " 'default'\n"
            stderr = ""

        with patch("pdfnoter.theme.QApplication.instance", return_value=None), patch(
            "subprocess.run", return_value=Result()
        ):
            self.assertFalse(theme._system_is_dark())


if __name__ == "__main__":
    unittest.main()
