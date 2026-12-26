"""Deterministic presentation tests. No media/processes; no foreground window."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication
from archive_page import ArchivePage, ArchiveWorker, _DisplayStage
from crispframe.stage_log import StageLog

APP = QApplication.instance() or QApplication([])


class StageTelemetry(unittest.TestCase):
    def test_single_log_record_per_boundary_and_final_on_exception(self):
        times = iter([2.0, 5.5, 7.75])
        records, changes = [], []
        with self.assertRaisesRegex(ValueError, "stop"):
            with StageLog(records.append, lambda name, t: changes.append((name, t)),
                          clock=lambda: next(times)) as stage:
                stage("A")
                stage("B")
                raise ValueError("stop")
        self.assertEqual(changes, [("A", 2.0), ("B", 5.5)])
        self.assertEqual(records, ["  阶段：A", "  阶段耗时：A 3.5s", "  阶段：B",
                                   "  阶段耗时：B 2.2s"])

    def setUp(self):
        self.page = ArchivePage()
        self.workers = []

    def tearDown(self):
        self.page._stage_timer.stop()
        self.page.worker = None
        self.page._api_workers.clear()
        self.page._display_stages.clear()
        self.page.deleteLater()
        for w in self.workers:
            w.deleteLater()
        APP.sendPostedEvents(None, QEvent.DeferredDelete)

    def worker(self):
        w = ArchiveWorker([], 30)
        self.workers.append(w)
        w.stageChanged.connect(self.page._on_stage)
        w.taskProgress.connect(self.page._on_task_progress)
        w.fpsTick.connect(self.page._on_fps)
        return w

    def test_stages_reset_previous_full_progress_and_rate(self):
        self.page.worker = w = self.worker()
        with patch("archive_page.time.perf_counter", return_value=70):
            w.stageChanged.emit("one", "encode", 60)
            w.taskProgress.emit("one", 100, 100)
            w.fpsTick.emit(34.5)
            self.assertIn("34.5", self.page.windowTitle())
            w.stageChanged.emit("one", "count packets", 62)
            self.assertEqual((self.page.bar.minimum(), self.page.bar.maximum()), (0, 0))
            self.assertIn("count packets · 0:08", self.page.windowTitle())
            self.assertNotIn("帧/s", self.page.windowTitle())
            w.stageChanged.emit("one", "decode", 67)
            w.taskProgress.emit("one", 5, 100)
            self.assertEqual((self.page.bar.value(), self.page.bar.maximum()), (5, 100))
        self.assertTrue(self.page._stage_timer.isActive())

    def test_parallel_same_basename_isolated_by_worker(self):
        p = self.page
        ws = [self.worker(), self.worker()]
        for i, w in enumerate(ws):
            src = Path(str(i)) / "same.mkv"
            p._api_workers[w] = (i + 1, src, None)
            p._api_progress_slots[w] = i
        p._api_parallel = 2
        p._sync_progress_display()
        for w in ws:
            w.stageChanged.emit("same.mkv", "encode", 0)
            w.taskProgress.emit("same.mkv", 42, 100)
            w.fpsTick.emit(18.5)
        ws[0].stageChanged.emit("same.mkv", "verify", 3)
        l0, b0 = p._api_progress_items[0]
        l1, b1 = p._api_progress_items[1]
        self.assertEqual(b0.maximum(), 0)
        self.assertEqual(b1.value(), 42)
        self.assertIn("verify", l0.text())
        self.assertNotIn("帧/s", l0.text())
        self.assertIn("18.5", l1.text())
        self.assertIn("2 个任务", p.windowTitle())

    def test_done_api_job_retains_duration_after_unmeasurable_stage(self):
        from crispframe.ffutils import VideoInfo
        p = self.page
        src = Path("source.mkv")
        w = self.worker()
        w.items = [(src, VideoInfo(src, 320, 240, 24.0, 72, 3.025))]
        jid = p.registry.create(str(src), 1, 30, "matroska")
        p.registry.mark_running(jid)
        p._api_workers[w] = (jid, src, None)
        p._api_progress_slots[w] = 0
        w.fileDone.connect(p._on_file_done)
        w.stageChanged.emit(src.name, "count packets", 3)
        self.assertEqual(p.registry.get(jid).total_s, 0)
        with patch.object(p, "_api_sync_status"), patch("archive_page.run_log"):
            w.fileDone.emit(str(src), True, "archive.mkv")
        job = p.registry.get(jid)
        self.assertEqual(job.state, "done")
        self.assertEqual((job.done_s, job.total_s, job.fps), (3.025, 3.025, 0.0))

    def test_visible_log_is_bounded_persistent_sink_not_truncated(self):
        sink = Mock()
        with patch("archive_page.run_log", return_value=sink):
            for n in range(520):
                self.page._gui_log(f"stage-line-{n}")
        self.assertEqual(self.page.log_box.document().blockCount(), 500)
        self.assertNotIn("stage-line-0\\n", self.page.log_box.toPlainText())
        self.assertIn("stage-line-519", self.page.log_box.toPlainText())
        self.assertEqual(sink.info.call_count, 520)

    def test_manual_and_api_share_a_real_probe_limit_and_drain(self):
        import threading
        import time
        from archive_page import _ApiGroup, _MAX_ACTIVE_PROBES
        gate = threading.Event()
        lock = threading.Lock()
        active = peak = calls = 0

        def probe(path, *, timeout):
            nonlocal active, peak, calls
            with lock:
                active += 1
                peak = max(active, peak)
                calls += 1
            gate.wait(2)
            with lock:
                active -= 1
            raise ValueError("synthetic probe")

        group = _ApiGroup(1, 30, "matroska", [], probing=6)
        with patch("archive_page.probe", side_effect=probe), patch("archive_page.run_log"):
            try:
                for i in range(6):
                    self.page.set_files([Path(f"manual-{i}.mp4")])
                    self.page._api_probe(group, i + 1, Path(f"api-{i}.mp4"))
                self.assertEqual(self.page._active_probes, _MAX_ACTIVE_PROBES)
                self.assertEqual(len(self.page._probe_backlog), 12 - _MAX_ACTIVE_PROBES)
            finally:
                gate.set()
                deadline = time.monotonic() + 6
                while self.page._probe_workers and time.monotonic() < deadline:
                    APP.processEvents()
                    time.sleep(.002)
        self.assertEqual(calls, 12)
        self.assertLessEqual(peak, _MAX_ACTIVE_PROBES)
        self.assertEqual(self.page._active_probes, 0)
        self.assertFalse(self.page.is_draining())
        self.assertFalse(self.page._probing)
        self.assertEqual(group.probing, 0)

    def test_exit_does_not_start_the_probe_backlog(self):
        import threading
        import time
        from archive_page import _MAX_ACTIVE_PROBES
        gate = threading.Event()
        calls = []

        def blocked(path, *, timeout):
            calls.append(path)
            gate.wait(3)
            raise ValueError("fixture")

        with patch("archive_page.probe", side_effect=blocked), patch("archive_page.run_log"):
            try:
                self.page.set_files([Path(f"queued-{i}.mp4") for i in range(8)])
                self.assertTrue(self.page.is_draining())
                self.page.prepare_exit()
            finally:
                gate.set()
                deadline = time.monotonic() + 6
                while self.page._probe_workers and time.monotonic() < deadline:
                    APP.processEvents()
                    time.sleep(.002)
        self.assertEqual(len(calls), _MAX_ACTIVE_PROBES)
        self.assertFalse(self.page.is_draining())
        self.assertFalse(self.page._probe_backlog)

    def test_long_stage_can_display_hours_without_wrap(self):
        self.assertEqual(_DisplayStage("one", "verify", 100).render(3761), "verify · 1:01:01")


if __name__ == "__main__":
    unittest.main(verbosity=2)
