r"""Render matching multi-resolution Windows shell + Qt icons from the GUI artwork.

Run from the project root with .venv\Scripts\python.exe launcher/make_icon.py
"""
import os
import struct
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter

from crispframe.glass import film


def make_ico():
    app = QGuiApplication.instance() or QGuiApplication([])
    sizes = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
    header = bytearray(struct.pack("<HHH", 0, 1, len(sizes)))
    images = bytearray()
    for size in sizes:
        canvas = QImage(size*4, size*4, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        painter = QPainter(canvas)
        film(painter, QRectF(canvas.rect()))
        painter.end()
        buf = QByteArray()
        stream = QBuffer(buf)
        stream.open(QIODevice.WriteOnly)
        if not canvas.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation).save(stream, "PNG"):
            raise RuntimeError("Cannot encode icon")
        stream.close()
        header.extend(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32,
                                  len(buf), 6+16*len(sizes)+len(images)))
        images.extend(bytes(buf))
    return header + images


if __name__ == "__main__":
    data = make_ico()
    for path in (ROOT/"launcher"/"crispframe.ico", ROOT/"crispframe"/"appicon.ico"):
        path.write_bytes(data)
        print(path, len(data))
