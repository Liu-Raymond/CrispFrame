"""Deterministic offscreen tests for QThread lifetime, without encoding or network."""
import gc
import os
import sys
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from archive_page import ArchivePage, ArchiveWorker, _ApiGroup
from gui import TrayMainWindow

APP = QApplication.instance() or QApplication([])


def pump(until):
    deadline = time.monotonic() + 5
    while not until():
        APP.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        time.sleep(.002)
        if time.monotonic() > deadline:
            raise AssertionError("Qt event timeout")


class Lifetime(unittest.TestCase):
    def setUp(self):
        self.page = ArchivePage()
        self.win = TrayMainWindow(self.page)
        self.gate = threading.Event()

    def tearDown(self):
        self.gate.set()
        pump(lambda: not self.page._probe_workers and not self.page._retiring
             and self.page.worker is None)
        self.win.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_tray_waits_even_after_all_done(self):
        start = threading.Event()
        gate = self.gate

        def run(worker):
            start.wait(3)
            worker.allDone.emit(False, "stopped")
            gate.wait(5)

        with patch.object(ArchiveWorker, "run", run), patch.object(
                QApplication, "quit") as quit_app, patch.object(
                QMessageBox, "question", return_value=QMessageBox.Yes):
            self.page._api_begin_worker([], 30, "matroska")
            try:
                self.win._tray_quit()
                event = QCloseEvent()
                self.win.closeEvent(event)
                self.assertFalse(event.isAccepted())
            finally:
                start.set()
            pump(lambda: bool(self.page._retiring))
            self.assertTrue(self.page._retiring[0].isRunning())
            quit_app.assert_not_called()
            self.gate.set()
            pump(lambda: quit_app.called)
            quit_app.assert_called_once()
            self.assertFalse(self.page._retiring)

    def test_close_after_all_done(self):
        gate = self.gate

        def run(worker):
            worker.allDone.emit(True, "ok")
            gate.wait(5)

        with patch.object(ArchiveWorker, "run", run), patch.object(QApplication, "quit") as quit_app:
            self.page._api_begin_worker([], 30, "matroska")
            pump(lambda: bool(self.page._retiring))
            self.assertFalse(self.page.is_busy())
            event = QCloseEvent()
            self.win.closeEvent(event)
            self.assertFalse(event.isAccepted())
            quit_app.assert_not_called()
            self.gate.set()
            pump(lambda: quit_app.called)
            self.assertFalse(self.page._retiring)

    def test_close_during_probe(self):
        def probe(path, *, timeout):
            self.gate.wait(5)
            raise ValueError("test")

        with patch("archive_page.probe", probe), patch.object(QApplication, "quit") as quit_app:
            self.page.set_files([Path("test.mp4")])
            event = QCloseEvent()
            self.win.closeEvent(event)
            self.assertFalse(event.isAccepted())
            quit_app.assert_not_called()
            self.gate.set()
            pump(lambda: quit_app.called)
            self.assertFalse(self.page._probe_workers)

    def test_manual_and_api_probes_released(self):
        group = _ApiGroup(1, 30, "matroska", [], probing=20)
        with patch("archive_page.probe", side_effect=ValueError("fixture")):
            for i in range(20):
                self.page.set_files([Path(f"manual-{i}.mp4")])
                self.page._api_probe(group, i + 1, Path(f"api-{i}.mp4"))
            refs = [weakref.ref(w) for w in self.page._probe_workers]
            self.assertEqual(len(refs), 40)
            pump(lambda: not self.page._probe_workers)
            self.assertEqual(group.probing, 0)
            self.assertFalse(self.page._probing)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        gc.collect()
        self.assertEqual(sum(ref() is not None for ref in refs), 0)


if __name__ == "__main__":
    unittest.main()
