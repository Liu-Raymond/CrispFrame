"""CrispFrame's desktop surfaces. All drawing is local and resolution-independent."""
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (QColor, QFont, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap, QRadialGradient)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QPushButton, QStyle,
                               QStyledItemDelegate, QWidget)


def gradient(rect, *colors):
    g = QLinearGradient(rect.topLeft(), rect.bottomRight())
    for i, c in enumerate(colors):
        g.setColorAt(i / (len(colors) - 1), QColor(c))
    return g


def rounded(p, rect, radius, fill, edge=None, weight=1):
    p.setPen(QPen(QColor(edge), weight) if edge else Qt.NoPen)
    p.setBrush(fill)
    p.drawRoundedRect(rect, radius, radius)


def film(p, rect):
    """Layered video frames, each with a polished edge; used at all scales."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(rect.center())
    p.scale(rect.width() / 144, rect.height() / 144)
    for angle, x, y, c1, c2 in (
            (-18, -8, -10, "#91ecff", "#2383f6"),
            (14, 9, -5, "#bfacff", "#7551db"),
            (0, 0, 9, "#e063ccff", "#ed2744cc")):
        p.save()
        p.translate(x, y)
        p.rotate(angle)
        r = QRectF(-52, -36, 104, 72)
        for i in range(8, 0, -1):
            rounded(p, r.adjusted(-i, -i, i, i).translated(0, 5), 17+i,
                    QColor(30, 40, 115, 3))
        rounded(p, r, 17, gradient(r, c1, c2), "#bbffffff", 1.65)
        if not angle:
            sheen = QPainterPath()
            sheen.moveTo(-50, -4)
            sheen.lineTo(-50, -18)
            sheen.quadTo(-50, -34, -34, -34)
            sheen.lineTo(34, -34)
            sheen.quadTo(50, -34, 50, -18)
            sheen.cubicTo(22, -19, -16, 14, -50, -4)
            p.fillPath(sheen, QColor("#21ffffff"))
            play = QPainterPath()
            play.moveTo(-11, -14)
            play.quadTo(-11, -21, -5, -17)
            play.lineTo(18, -3)
            play.quadTo(23, 0, 18, 3)
            play.lineTo(-5, 17)
            play.quadTo(-11, 21, -11, 14)
            play.closeSubpath()
            p.fillPath(play, QColor("white"))
        p.restore()
    p.restore()


class Canvas(QWidget):
    dark = False
    _scene = None

    def paintEvent(self, event):
        # Cache at device resolution; updating progress never redraws the scenery.
        dpr = self.devicePixelRatioF()
        key = self.width(), self.height(), dpr, self.dark
        if key != getattr(self, "_scene_key", None):
            self._scene_key = key
            pix = QPixmap(self.size() * dpr)
            pix.setDevicePixelRatio(dpr)
            self._scene = pix
            p = QPainter(pix)
            p.setRenderHint(QPainter.Antialiasing)
            p.scale(self.width()/1100, self.height()/720)
            rect = QRectF(0, 0, 1100, 720)
            dark = self.dark
            sky = QLinearGradient(80, 0, 150, 710)
            for pos, light, night in (
                (0, "#e1edff", "#10192d"), (.43, "#f2f6ff", "#1b2b4a"),
                (.76, "#ffe5dd", "#534673"), (1, "#d1dcfd", "#232b50")):
                sky.setColorAt(pos, QColor(night if dark else light))
            p.fillRect(rect, sky)
            for x, y, radius, color in (
                (910, 181, 560, "#6956b8" if dark else "#a8baff"),
                (80, 335, 400, "#206497" if dark else "#87dbff"),
                (570, 540, 328, "#ca7893" if dark else "#ffb399")):
                glow = QRadialGradient(x, y, radius)
                c = QColor(color)
                c.setAlpha(104)
                glow.setColorAt(0, c)
                c.setAlpha(0)
                glow.setColorAt(1, c)
                p.fillRect(rect, glow)
            # A distant luminous horizon and layered, gently curved silhouettes.
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#66fff8e8" if dark else "#acfffbee"))
            p.drawEllipse(QPointF(542, 491), 29, 29)
            for y, segments, colors in (
                (440, [(148, 407, 260, 533, 425, 520), (535, 510, 640, 448, 720, 454),
                       (866, 468, 970, 283, 1110, 352)], ("#accbe8", "#c3b7ea", "#364675", "#5c5384")),
                (418, [(139, 438, 275, 572, 467, 557), (689, 531, 686, 465, 856, 445),
                       (958, 431, 978, 525, 1110, 421)], ("#81b7dd", "#8e93dd", "#214265", "#444582")),
                (499, [(120, 455, 270, 585, 495, 590), (695, 595, 878, 414, 1110, 488)],
                 ("#578bcf", "#686cc0", "#172d55", "#353663")),
                (555, [(160, 480, 320, 644, 540, 638), (780, 628, 904, 545, 1110, 587)],
                 ("#416fb8", "#5950a9", "#0d1c39", "#23214b"))):
                path = QPainterPath(QPointF(0, y))
                for points in segments:
                    path.cubicTo(*points)
                path.lineTo(1110, 730)
                path.lineTo(0, 730)
                path.closeSubpath()
                g = QLinearGradient(0, y, 920, 705)
                g.setColorAt(0, QColor(colors[2 if dark else 0]))
                g.setColorAt(1, QColor(colors[3 if dark else 1]))
                p.fillPath(path, g)
            p.end()
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._scene)


class Glass(QWidget):
    """Frosted control layer, with a more opaque surface for queued content."""
    def __init__(self, root, role="panel"):
        super().__init__(root)
        self.root, self.role = root, role
        self.solid = False

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        dark = self.root.dark
        r = QRectF(self.rect()).adjusted(3.5, 3.5, -3.5, -3.5)
        radius = 22
        soft = self.role == "queue" and not self.solid
        if soft:
            return
        for i in range(1, 4):
            rounded(p, r.adjusted(-i, -i, i, i), radius+i, QColor(15, 30, 60, 6))
        colors = ("#ed253149", "#db1d2841") if dark else ("#edffffff", "#d2f4f7ff")
        if self.solid:
            colors = ("#fa202c42", "#f31b263b") if dark else ("#fbffffff", "#f1f6f9ff")
        rounded(p, r, radius, gradient(r, *colors), "#41ffffff" if dark else "#f8ffffff", 1.25)


class ArchiveCombo(QComboBox):
    """Always-visible disclosure mark, including editable template comboboxes."""
    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pen = QPen(self.palette().windowText().color(), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        x, y = self.width()-16, self.height()/2
        p.drawLine(QPointF(x-4, y-2), QPointF(x, y+2))
        p.drawLine(QPointF(x, y+2), QPointF(x+4, y-2))


class Switch(QCheckBox):
    """Paint the switch but retain checkbox semantics, focus and space activation."""
    def __init__(self, text):
        super().__init__(text)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(31)
        self.setSizePolicy(self.sizePolicy().Policy.Fixed, self.sizePolicy().Policy.Fixed)

    def sizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance(self.text())+59, 32)

    def hitButton(self, point):
        return self.rect().contains(point)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        track = QRectF(3, (self.height()-20)/2, 35, 20)
        if self.hasFocus():
            rounded(p, track.adjusted(-2, -2, 2, 2), 12, Qt.NoBrush, "#4a92ff", 1.5)
        rounded(p, track, 10, QColor("#1864d8" if self.isChecked() else "#8998af"))
        p.setBrush(QColor("white"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(28 if self.isChecked() else 13, track.center().y()), 8, 8)
        p.setPen(self.palette().windowText().color())
        p.drawText(self.rect().adjusted(46, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, self.text())


class DropButton(QPushButton):
    def __init__(self, root):
        super().__init__(root)
        self.root = root
        self.setObjectName("dropZone")
        self.setAccessibleName("选择视频，也可直接拖入视频文件")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(130)
        self.setSizePolicy(self.sizePolicy().Policy.Expanding, self.sizePolicy().Policy.Expanding)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        dark = self.root.dark
        active = self.hasFocus() or self.underMouse() or getattr(self.root, "dragging", False)
        if active:
            rounded(p, r, 21, QColor("#11147aff"), "#71acff" if dark else "#347fed", 1.6)
        w, h = r.width(), r.height()
        large = h >= 245
        size = min(151, max(56, h*.31))
        cy = h*.38 if h < 236 else h*.42
        if large:
            cy -= 16
        film(p, QRectF(r.center().x()-size/2, cy-size*.62-(3 if active else 0), size, size))
        font = self.font()
        font.setWeight(QFont.DemiBold)
        font.setPixelSize(23 if large else 18)
        p.setFont(font)
        p.setPen(QColor("#f6f9ff" if dark else "#162b50"))
        y = cy+size*.43
        p.drawText(QRectF(0, y, w, 34), Qt.AlignCenter, "拖入视频，开始归档")
        if h >= 210:
            font.setPixelSize(13)
            font.setWeight(QFont.Normal)
            p.setFont(font)
            p.setPen(QColor("#d6e6ff" if dark else "#405675"))
            p.drawText(QRectF(0, y+36, w, 22), Qt.AlignCenter, "点击选择文件，支持一次添加多个视频")


class QueueDelegate(QStyledItemDelegate):
    def __init__(self, root):
        super().__init__(root)
        self.root = root

    def sizeHint(self, option, index):
        return QSize(120, 68)

    def paint(self, p, option, index):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(option.rect).adjusted(2, 2, -2, -2)
        dark = self.root.dark
        selected = option.state & QStyle.State_Selected
        hover = option.state & QStyle.State_MouseOver
        if selected or hover:
            color = "#45418fff" if selected else "#15418fff"
            rounded(p, r, 12, QColor(color), "#4888ed" if selected else None)
        raw = index.data(Qt.UserRole) or ""
        src = Path(raw)
        text = (index.data() or "").partition("\n")[2]
        warn = text.startswith("⚠")
        rect = QRectF(r.x()+9, r.y()+12, 46, 40)
        rounded(p, rect, 11, gradient(rect, "#698eff", "#5255d8"))
        f = QFont(option.font)
        f.setWeight(QFont.DemiBold)
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor("white"))
        p.drawText(rect, Qt.AlignCenter, src.suffix[1:].upper()[:5] or "AV")
        for i, line in enumerate((src.name, text or raw)):
            f.setWeight(QFont.Normal if i else QFont.DemiBold)
            f.setPixelSize(12 if i else 14)
            p.setFont(f)
            color = ("#c2cfe6" if dark else "#566680") if i else ("#f6f8ff" if dark else "#14213b")
            if i and warn:
                color = "#ffc485" if dark else "#9f3e00"
            p.setPen(QColor(color))
            box = r.adjusted(68, 9+i*23, -10, 0)
            box.setHeight(23)
            p.drawText(box, Qt.AlignLeft | Qt.AlignVCenter,
                       p.fontMetrics().elidedText(line, Qt.ElideMiddle, max(1, int(box.width()))))
        p.restore()


_PATHS = {
    "plus": "M5 12H19 M12 5V19",
    "log": "M4 5H20V19H4Z M8 10L10 12L8 14 M13 14H16",
    "cpu": "M5 5H19V19H5Z M9 9H15V15H9Z M9 2V5 M15 2V5 M9 19V22 M15 19V22 M2 9H5 M2 15H5 M19 9H22 M19 15H22",
    "api": "M8 7L3 12L8 17 M16 7L21 12L16 17 M14 4L10 20",
    "theme": "M12 3A9 9 0 1 0 12 21A9 9 0 1 0 12 3 M12 3V21 M15 4V20 M18 6V18",
    "folder": "M3 7Q3 5 5 5H10L12 7H19Q21 7 21 9V17Q21 19 19 19H5Q3 19 3 17Z M3 10H21",
    "remove": "M5 12H19",
    "reset": "M4 4V10H10 M4 10A8 8 0 1 1 5 17",
    "play": "M7 5L19 12L7 19Z",
}


def icon(name, color):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path stroke="{color}" fill="none" stroke-width="1.85" stroke-linejoin="round" '
           f'stroke-linecap="round" d="{_PATHS[name]}"/></svg>')
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    QSvgRenderer(svg.encode()).render(p)
    p.end()
    return QIcon(pix)

def stylesheet(dark):
    ink, secondary, accent = (("#f2f6ff", "#c2cee3", "#91bdff") if dark
                               else ("#162442", "#4b5d79", "#125dc5"))
    field, hover, rim = (("rgba(11,21,40,146)", "rgba(85,112,158,140)", "rgba(191,213,255,50)")
                         if dark else ("rgba(255,255,255,182)", "#ffffff", "rgba(60,89,137,50)"))
    surface = "#1d283d" if dark else "#f5f8fe"
    muted = "#8394ad" if dark else "#64738a"
    return f"""
    QWidget {{ color:{ink}; font: 14px "Microsoft YaHei UI"; }}
    QLineEdit {{ placeholder-text-color:{secondary}; }}
    QDialog, QMenu, QComboBox QAbstractItemView, QToolTip {{
        background:{surface}; color:{ink}; selection-background-color:#256ada;
        selection-color:white; }}
    QMenu, QToolTip {{ padding:6px; border:1px solid {rim}; }}
    QMenu::item {{ padding:7px 15px; }}
    QMenu::item:selected {{ background:#2269d6; color:white; border-radius:6px; }}
    QLabel, QCheckBox, QSlider, QScrollArea, QScrollArea > QWidget > QWidget,
    QListWidget, QTextEdit, QWidget#details {{ background:transparent; border:none; }}
    QLabel#brand {{ font:700 23px "Segoe UI"; }}
    QLabel#heading {{ font-size:18px; font-weight:600; }}
    QLabel#caption, QLabel#status {{ color:{secondary}; font-size:13px; }}
    QLabel#subtitle {{ font-size:13px; font-weight:600; }}
    QLabel#tag {{ font:600 12px "Segoe UI"; color:{accent}; }}
    QLabel#value {{ font:700 16px "Segoe UI"; color:{accent}; }}
    QLabel#warning {{ color:{'#ffcd8f' if dark else '#913b00'}; font-size:13px; }}
    QWidget#divider {{ background:{rim}; }}
    QPushButton, QComboBox, QSpinBox, QLineEdit {{
        background:{field}; border:1px solid {rim}; border-radius:10px;
        padding:5px 10px; min-height:22px;
        selection-background-color:#2166df; selection-color:white; }}
    QComboBox QLineEdit {{ background:transparent; padding:0; border:none; }}
    QComboBox::down-arrow {{ image:none; }}
    QComboBox::drop-down {{ width:24px; border:none; background:transparent; }}
    QCheckBox::indicator {{ width:16px; height:16px; border-radius:5px; border:1px solid {muted}; background:{field}; }}
    QCheckBox::indicator:checked {{ background:#2667d9; border:2px solid #82b9ff; }}
    QComboBox QAbstractItemView::item {{ min-height:28px; }}
    QPushButton {{ font-size:13px; font-weight:500; border-radius:16px; padding:5px 13px; }}
    QPushButton:hover, QComboBox:hover, QLineEdit:hover {{ background:{hover}; }}
    QPushButton:pressed, QPushButton:checked {{ background:#2767d2; color:white; }}
    QPushButton:disabled, QSpinBox:disabled {{ color:{muted}; background:transparent; }}
    QPushButton#add {{ color:{accent}; font-weight:600; }}
    QPushButton#small {{ min-width:22px; padding:5px; }}
    QPushButton#startBtn {{
        background:qlineargradient(x1:0,y1:0,x2:0.7,y2:1, stop:0 #247cf3,stop:1 #204bc6);
        border:1px solid #518dff; color:white; border-radius:20px;
        padding:9px 20px; min-width:98px; font-weight:600; font-size:15px; }}
    QPushButton#startBtn:hover {{ background:#286fe8; }}
    QPushButton#startBtn:pressed {{ background:#173ea6; }}
    QPushButton#startBtn:disabled {{
        color:{'#becce2' if dark else '#425c89'}; background:{'#344765' if dark else '#cedcf6'};
        border-color:{rim}; }}
    QPushButton#stopBtn {{background:#b82e41; color:white;}}
    QPushButton#stopBtn:hover {{background:#a52336;}}
    QPushButton:focus, QComboBox:focus, QLineEdit:focus, QSpinBox:focus,
    QCheckBox:focus, QListWidget:focus, QSlider:focus, QTextEdit:focus {{
        border:1px solid {accent}; }}
    QPushButton#startBtn:focus {{ border:2px solid {ink}; padding:8px 19px; }}
    QGroupBox {{ border:1px solid {rim}; padding:14px 4px 4px; margin-top:12px; border-radius:12px; }}
    QGroupBox::title {{ subcontrol-origin:margin; left:12px; }}
    QCheckBox {{ spacing:7px; font-size:13px; padding:3px; }}
    QProgressBar {{ background:{field}; border:1px solid {rim}; min-height:18px;
        max-height:20px; text-align:center; border-radius:9px; color:{ink}; font-size:12px; }}
    QProgressBar::chunk {{ background:{'#375dc4' if dark else '#96bdff'}; border-radius:8px; }}
    QSlider::groove:horizontal {{ height:6px; background:{rim}; border-radius:3px; }}
    QSlider::sub-page:horizontal {{ background:#367bee; border-radius:3px; }}
    QSlider::handle:horizontal {{ background:white; border:1px solid #94add6;
        width:20px; margin:-8px 0; border-radius:11px; }}
    QScrollBar:vertical {{ width:8px; background:transparent; }}
    QScrollBar::handle:vertical {{ background:{rim}; min-height:28px; border-radius:4px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background:none;}}
    """
