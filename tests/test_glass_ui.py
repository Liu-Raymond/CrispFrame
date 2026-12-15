"""Real bundled Qt UI smoke. Runs only temporary, generated media, no live API."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if not sys.flags.isolated or not (Path(sys.executable).parent / "app" / "gui.py").is_file():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from archive_page import ArchivePage
from crispframe.ffutils import ffmpeg
from gui import TrayMainWindow


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    if app.platformName() == "offscreen" and os.name == "nt":
        for name in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "segoeuib.ttf"):
            QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / name))
    page = ArchivePage()
    window = TrayMainWindow(page)
    window.resize(1120, 760)
    window.show()
    app.processEvents()
    print("path:", sys.modules["archive_page"].__file__, "DPR:", window.devicePixelRatio())

    def shot(name):
        app.processEvents()
        pixmap = window.grab()
        folder = os.environ.get("CF_TEST_PREVIEWS")
        if folder:
            assert pixmap.save(str(Path(folder) / ("CrispFrame-"+name+".png")))

    def wait_for(predicate):
        stop = time.monotonic() + 80
        while not predicate():
            assert time.monotonic() < stop, "Qt action timed out"
            QTest.qWait(20)
        app.processEvents()

    assert page.drop.isVisible() and not page.start_btn.isEnabled()
    assert not page.api_cb.isChecked() and page.api_port.isEnabled()
    assert not page.shutdown_cb.isChecked()
    assert not page.log_box.isVisible()
    for mode in (False, True):
        page.dark = mode
        page._apply_theme()
        shot("dark" if mode else "light")
    page.crf_slider.setFocus()
    QTest.keyClick(page.crf_slider, Qt.Key_Left)
    assert page.crf_slider.value() == 29 and page.crf_lab.text() == "CRF 29"
    page.container_box.setCurrentIndex(1)
    page.flush_output_preview()
    assert page.out_preview.fullText().endswith(".mp4")
    page._reset_settings()
    assert page.crf_slider.value() == 30 and page.out_preview.fullText().endswith(".mkv")
    page.api_button.click()
    app.processEvents()
    assert page.api_dialog.isVisible()
    page.api_parallel.button(2).click()
    assert page._api_parallel == 2
    page.api_parallel.button(1).click()
    page.api_dialog.close()
    window.activateWindow()
    app.processEvents()
    QTest.keyClick(page, Qt.Key_L, Qt.ControlModifier)
    app.processEvents()
    assert page.log_box.isVisible()
    page.log_btn.click()
    assert not page.log_box.isVisible()
    with tempfile.TemporaryDirectory(prefix="cf-glass-") as d:
        test = Path(d)
        names = ["海边的清晨", "夏日漫游", "城市微光"]
        clips = [test / (name + ".mp4") for name in names]
        subprocess.run([ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=2",
                        "-c:v", "libx264", "-preset", "ultrafast", str(clips[0])], check=True)
        for clip in clips[1:]:
            clip.write_bytes(clips[0].read_bytes())
        page.set_files(clips)
        wait_for(lambda: not page._probe_workers and not page._probing)
        assert page.start_btn.isEnabled() and page.file_list.count() == 3
        assert not page.drop.isVisible()
        window.resize(860, 550)
        page.file_list.setCurrentRow(1)
        page.file_list.setFocus()
        app.processEvents()
        assert page._list_btns[1].isEnabled()
        assert page.start_btn.geometry().right() <= page.dock.width()
        QTest.keyClick(page.file_list, Qt.Key_Delete)
        assert page.file_list.count() == 2 and all(clip.exists() for clip in clips)
        page.name_box.setEditText("{invalid}")
        page.flush_output_preview()
        assert page.out_preview.objectName() == "warning"
        page._reset_settings()
        assert page.out_preview.objectName() == "caption"
        page.start_btn.click()
        app.processEvents()
        assert page.pause_btn.isVisible() and page.progress.isVisible()
        assert not page.start_btn.isVisible() and not page._list_btns[0].isEnabled()
        page.log_btn.click()
        shot("small-busy")
        wait_for(lambda: not page.is_busy())
        assert len(list(test.glob("*.mkv"))) == 2
        assert page.drop.isVisible() and not page.progress.isVisible()
        assert all(clip.exists() for clip in clips)
    window.close()
    print("PASS: theme, controls, shortcuts, compact layout, FFmpeg, archive, reset")


if __name__ == "__main__":
    main()
