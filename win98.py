"""Windows 98 görünümü: tema, başlık çubuğu ve küçük özel düğmeler.

BİLİNÇLİ OLARAK uygulama geneli setStyleSheet() YOK: Qt'nin yerleşik "Windows"
stili klasik 3B kenarları zaten çiziyor ve mpv'nin gömüldüğü native video
penceresine dokunmuyor (bkz. VideoFrame içindeki not).
"""
import sys

from PyQt5.QtCore import Qt, QRect, QRectF, QPointF, QSize, QEvent, pyqtSignal
from PyQt5.QtGui import (QPalette, QColor, QFont, QPainter, QLinearGradient,
                         QPixmap, QIcon, QPen, QPainterPath)
from PyQt5.QtWidgets import QPushButton, QWidget, QHBoxLayout, QFrame

# klasik Windows renkleri
FACE = QColor(192, 192, 192)
LIGHT = QColor(255, 255, 255)
MIDLIGHT = QColor(223, 223, 223)
SHADOW = QColor(128, 128, 128)
DARK = QColor(0, 0, 0)
NAVY = QColor(0, 0, 128)
NAVY_END = QColor(16, 132, 208)

# ortak ölçüler: tüm düğmeler aynı boyda olsun (simetri)
BTN_W = 78
BTN_H = 25
GAP = 4


def apply_theme(app):
    app.setStyle("Windows")
    f = QFont(app.font())
    if sys.platform == "win32":
        f.setFamily("Microsoft Sans Serif")
    # sabit boyut: Windows "metin boyutu" ayarı düzeni bozmasın
    f.setPointSizeF(8.5)
    app.setFont(f)

    p = QPalette()
    for role, color in (
        (QPalette.Window, FACE), (QPalette.Button, FACE),
        (QPalette.WindowText, DARK), (QPalette.ButtonText, DARK), (QPalette.Text, DARK),
        (QPalette.Base, LIGHT), (QPalette.AlternateBase, MIDLIGHT),
        (QPalette.ToolTipBase, QColor(255, 255, 225)), (QPalette.ToolTipText, DARK),
        (QPalette.Light, LIGHT), (QPalette.Midlight, MIDLIGHT),
        (QPalette.Mid, QColor(160, 160, 160)), (QPalette.Dark, SHADOW),
        (QPalette.Shadow, DARK), (QPalette.Highlight, NAVY),
        (QPalette.HighlightedText, LIGHT), (QPalette.BrightText, LIGHT),
        (QPalette.Link, QColor(0, 0, 255)),
    ):
        p.setColor(role, color)
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        p.setColor(QPalette.Disabled, role, SHADOW)
    app.setPalette(p)


def draw_bevel(painter, r, sunken=False):
    """İki piksellik klasik 3B kenar."""
    if sunken:
        colors = (SHADOW, LIGHT, DARK, MIDLIGHT)
    else:
        colors = (MIDLIGHT, DARK, LIGHT, SHADOW)
    x, y, w, h = r.x(), r.y(), r.width(), r.height()
    for i in range(2):
        top_left, bottom_right = colors[i * 2], colors[i * 2 + 1]
        painter.fillRect(x + i, y + i, w - 2 * i, 1, top_left)
        painter.fillRect(x + i, y + i, 1, h - 2 * i, top_left)
        painter.fillRect(x + i, y + h - 1 - i, w - 2 * i, 1, bottom_right)
        painter.fillRect(x + w - 1 - i, y + i, 1, h - 2 * i, bottom_right)


def button(text, tip="", width=BTN_W, checkable=False):
    b = QPushButton(text)
    b.setFixedSize(width, BTN_H)
    b.setCheckable(checkable)
    b.setFocusPolicy(Qt.NoFocus)
    if tip:
        b.setToolTip(tip)
    return b


def separator():
    line = QFrame()
    line.setFrameStyle(QFrame.VLine | QFrame.Sunken)
    line.setFixedHeight(BTN_H)
    return line


def _play_icon(paused):
    """paused=True -> 'oynat' üçgeni, False -> 'duraklat' çubukları."""
    pm = QPixmap(12, 12)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setPen(Qt.NoPen)
    p.setBrush(DARK)
    if paused:
        for i in range(6):
            p.fillRect(3 + i, i, 1, 11 - 2 * i, DARK)
    else:
        p.fillRect(2, 1, 3, 10, DARK)
        p.fillRect(7, 1, 3, 10, DARK)
    p.end()
    return QIcon(pm)


def _icon(draw, w=18, h=18):
    """4 kat büyük çizilip küçültülen (yumuşak kenarlı) ikon; yazı tipine bağlı değil."""
    pm = QPixmap(w * 4, h * 4)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(4, 4)
    draw(p)
    p.end()
    return QIcon(pm.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))


def clef_icon():
    """Sol anahtarı (şarkı tanıma)."""
    def draw(p):
        path = QPainterPath(QPointF(9.4, 11.2))
        path.cubicTo(7.8, 10.6, 8.1, 8.4, 10.0, 8.4)
        path.cubicTo(12.6, 8.4, 13.3, 12.0, 11.0, 13.2)
        path.cubicTo(8.2, 14.7, 4.9, 12.8, 5.2, 9.8)
        path.cubicTo(5.5, 6.9, 11.4, 5.4, 11.3, 2.6)
        path.cubicTo(11.2, 0.2, 8.6, 1.0, 8.5, 4.2)
        path.cubicTo(8.5, 6.6, 10.4, 13.0, 10.6, 15.2)
        path.cubicTo(10.8, 17.3, 8.6, 17.6, 7.5, 16.5)
        p.setPen(QPen(DARK, 1.35, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(path)
        p.setPen(Qt.NoPen)
        p.setBrush(DARK)
        p.drawEllipse(QPointF(7.8, 15.9), 1.25, 1.25)
    return _icon(draw)


def compare_icon():
    """İkiye bölünmüş kare: solda açık, sağda lacivert, ortada ayırıcı (A/B)."""
    def draw(p):
        p.fillRect(QRectF(1, 3, 10, 12), LIGHT)
        p.fillRect(QRectF(11, 3, 10, 12), NAVY)
        p.setPen(QPen(DARK, 1))
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(1, 3, 20, 12))
        p.fillRect(QRectF(10.25, 0.5, 1.5, 17), DARK)
        p.setPen(Qt.NoPen)
        p.setBrush(DARK)
        p.drawPolygon(QPointF(3.5, 9), QPointF(7.5, 6), QPointF(7.5, 12))
        p.setBrush(LIGHT)
        p.drawPolygon(QPointF(18.5, 9), QPointF(14.5, 6), QPointF(14.5, 12))
    return _icon(draw, 22, 18)


def camera_icon():
    """Fotoğraf makinesi (ekran görüntüsü al)."""
    def draw(p):
        p.setPen(QPen(DARK, 1))
        p.setBrush(DARK)
        p.drawRect(QRectF(7.5, 2.5, 7, 3))            # vizör çıkıntısı
        p.setBrush(SHADOW)
        p.drawRect(QRectF(2.5, 5.5, 17, 11))          # gövde
        p.setBrush(LIGHT)
        p.drawEllipse(QPointF(11, 11), 4.2, 4.2)      # mercek dış halka
        p.setBrush(NAVY)
        p.drawEllipse(QPointF(11, 11), 2.4, 2.4)      # mercek
        p.setPen(Qt.NoPen)
        p.setBrush(LIGHT)
        p.drawRect(QRectF(16.2, 7, 2, 1.4))           # flaş
    return _icon(draw, 22, 18)


def icon_button(icon, tip, checkable=False):
    b = button("", tip, checkable=checkable)
    b.setIcon(icon)
    b.setIconSize(QSize(22, 18))
    return b


class PlayButton(QPushButton):
    """setText("▶" / "⏸") çağrılarını çizilmiş ikona çevirir (emoji görünmesin)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paused = None
        self.setFixedSize(BTN_W, BTN_H)
        self.setIconSize(QSize(12, 12))
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip("Oynat / Duraklat (Boşluk)")
        self.setText("▶")

    def setText(self, text):
        paused = text == "▶"
        if paused != self._paused:
            self._paused = paused
            self.setIcon(_play_icon(paused))


class CaptionButton(QPushButton):
    """Başlık çubuğundaki küçük küçült / büyüt / kapat düğmeleri."""

    def __init__(self, kind, tip):
        super().__init__()
        self._kind = kind
        self.setFixedSize(20, 18)
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip(tip)

    def set_kind(self, kind):
        self._kind = kind
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        down = self.isDown()
        p.fillRect(self.rect(), FACE)
        draw_bevel(p, self.rect(), down)
        d = 1 if down else 0
        p.translate((self.width() - 10) // 2 + d, (self.height() - 10) // 2 + d)

        def box(x, y, w, h):
            p.fillRect(x, y, w, 2, DARK)
            p.fillRect(x, y, 1, h, DARK)
            p.fillRect(x + w - 1, y, 1, h, DARK)
            p.fillRect(x, y + h - 1, w, 1, DARK)

        if self._kind == "min":
            p.fillRect(1, 8, 6, 2, DARK)
        elif self._kind == "max":
            box(0, 0, 10, 10)
        elif self._kind == "restore":
            box(3, 0, 7, 7)
            p.fillRect(0, 3, 7, 7, FACE)
            box(0, 3, 7, 7)
        else:  # close
            for i in range(8):
                p.fillRect(1 + i, 1 + i, 2, 1, DARK)
                p.fillRect(8 - i, 1 + i, 2, 1, DARK)
        p.end()


class TitleBar(QWidget):
    """Lacivert-mavi geçişli başlık çubuğu. Sürükleyince pencere taşınır,
    çift tıklayınca büyür/eski haline döner."""
    doubleClicked = pyqtSignal()

    def __init__(self, window):
        super().__init__()
        self._window = window
        self.setCursor(Qt.ArrowCursor)
        self.setFixedHeight(22)
        self.btn_min = CaptionButton("min", "Küçült")
        self.btn_max = CaptionButton("max", "Büyüt")
        self.btn_close = CaptionButton("close", "Kapat")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 2, 2)
        lay.setSpacing(0)
        lay.addStretch(1)
        lay.addWidget(self.btn_min)
        lay.addWidget(self.btn_max)
        lay.addSpacing(2)
        lay.addWidget(self.btn_close)
        window.windowTitleChanged.connect(lambda _: self.update())
        window.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.ActivationChange:
            self.update()
        return False

    def paintEvent(self, event):
        p = QPainter(self)
        active = self._window.isActiveWindow()
        grad = QLinearGradient(0, 0, self.width(), 0)
        grad.setColorAt(0, NAVY if active else SHADOW)
        grad.setColorAt(1, NAVY_END if active else QColor(181, 181, 181))
        p.fillRect(self.rect(), grad)
        self._window.windowIcon().paint(p, QRect(3, 3, 16, 16))
        f = QFont(self.font())
        f.setBold(True)
        p.setFont(f)
        p.setPen(LIGHT if active else FACE)
        area = QRect(23, 0, max(0, self.width() - 23 - 70), self.height())
        title = p.fontMetrics().elidedText(
            self._window.windowTitle(), Qt.ElideRight, area.width())
        p.drawText(area, Qt.AlignVCenter | Qt.AlignLeft, title)
        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            handle = self.window().windowHandle()
            if handle is not None:
                handle.startSystemMove()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.doubleClicked.emit()
        super().mouseDoubleClickEvent(event)
