# -*- coding: utf-8 -*-
"""
Video Stüdyo & Oynatıcı (v1 - mpv motoru, UHF-Player + FFmpeg Video Studio birleşimi)
---------------------------------------------------------------------------------------
Bu dosya iki ayrı projeyi TEK bir uygulamada, TEK bir video motoru (mpv) üzerinde
birleştirir:

  - UHF-Player (main.py)          -> oynatma motoru, altyazı, ses kanalı, ekran
                                       görüntüsü, tam ekran, klavye/fare kısayolları
  - FFmpeg Video Studio (video_studio.py) -> döndürme + kırpma + ffmpeg ile dışa aktarma

Neden mpv?
----------
İki kaynak dosya iki farklı motor kullanıyordu: video_studio.py Qt Multimedia
(QMediaPlayer + QGraphicsVideoItem), main.py ise libmpv. Aynı anda iki motoru
aynı video alanına bağlamak mümkün olmadığından, mpv motoru seçildi ve
döndürme/kırpma özellikleri mpv'nin üzerine yeniden inşa edildi:

  - Döndürme artık mpv'nin GERÇEK "video-rotate" özelliğiyle yapılıyor
    (eskisi gibi sadece Qt view'ini döndüren bir numara değil).
  - Kırpma kutusu artık bir QGraphicsScene üzerinde değil, mpv'nin video
    widget'ının TAM ÜZERİNE bindirilmiş şeffaf bir katman (CropOverlay) olarak
    çiziliyor. Dışa aktarımda bu katmandaki (0..1 oranlı) kırpma alanı,
    o anki döndürme durumuna göre ORİJİNAL (döndürülmemiş) video piksel
    uzayına geri çevrilip ffmpeg'e crop+transpose filtre zinciri olarak
    veriliyor - video_studio.py'deki export mantığıyla birebir aynı sonucu
    üretir.

Gereksinimler:
    pip install PyQt5 mpv

    Sistemde **libmpv** kütüphanesi kurulu olmalı (Windows: libmpv-2.dll bu
    dosyayla / .exe ile aynı klasörde ya da PATH'te).
    Dışa aktarma (döndür/kırp) özelliği için ffmpeg ve ffprobe PATH'te ya da
    bu dosyayla aynı klasörde olmalı; ffmpeg yoksa oynatıcı yine çalışır,
    sadece "Dışa Aktar" devre dışı kalır.

NOT: Bu dosya bir GUI (PyQt5 + libmpv) uygulamasıdır; ekransız/headless bir
ortamda (ör. bu kodun üretildiği sanal ortam) çalıştırılıp görsel olarak
test edilememiştir. Gerçek bir video dosyasıyla kendi makinenizde deneyin.
"""

import os
import sys
import subprocess
import math
import functools
import time
import asyncio
import wave
import re
import tempfile
from datetime import datetime

# NOT: numpy ve shazamio AĞIR modüllerdir; açılışı yavaşlatmasınlar diye
# sadece şarkı tanıma (MusicIDWorker) içinde, ihtiyaç anında import edilir.


def _prepare_libmpv_search_path():
    """Windows'ta libmpv-2.dll'i bulabilmek için olası TÜM klasörleri PATH'e
    ekliyoruz. mpv modülünü import etmeden ÖNCE çağrılmalı.

    PyInstaller sürümüne göre dll'in beklenen konumu değişiyor:
      - PyInstaller 6+ onedir: dist/AppName/_internal/   (sys._MEIPASS)
      - PyInstaller 5 ve öncesi onedir: dist/AppName/     (sys._MEIPASS == exe klasörü)
      - onefile: geçici açılma klasörü                    (sys._MEIPASS)
      - .exe'nin kendisiyle aynı klasör                    (dirname(sys.executable))
      - script olarak çalıştırılıyorsa: .py dosyasının klasörü
    Hangi düzeni kullandığından emin olmamak için hepsini ekliyoruz; DLL
    bunlardan HANGİSİNDE olursa olsun bulunur.
    """
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(meipass)
    if getattr(sys, "frozen", False):
        candidates.append(os.path.dirname(os.path.abspath(sys.executable)))
    candidates.append(os.path.dirname(os.path.abspath(__file__)))

    existing = os.environ.get("PATH", "")
    for d in candidates:
        if d and d not in existing:
            existing = d + os.pathsep + existing
    os.environ["PATH"] = existing


if sys.platform == "win32":
    _prepare_libmpv_search_path()

import mpv  # noqa: E402  (PATH ayarından sonra import edilmeli)

from PyQt5.QtCore import (  # noqa: E402
    Qt, QTimer, QStandardPaths, pyqtSignal, QRect, QThread,
)
from PyQt5.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PyQt5.QtGui import (  # noqa: E402
    QPainter, QColor, QPen, QRegion, QCursor, QIcon, QPixmap, QKeySequence,
)
from PyQt5.QtWidgets import (QDoubleSpinBox,   # noqa: E402
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QFrame, QPushButton, QSlider, QLabel, QComboBox, QSizePolicy, QDialog,
    QDialogButtonBox, QStyle, QStyleOptionSlider, QCheckBox, QRadioButton,
    QButtonGroup, QFileDialog, QMessageBox, QProgressDialog, QMenu, QMenuBar, QAction,
)


# --------------------------------------------------------------------------- #
#  ffmpeg / ffprobe yardımcıları (video_studio.py'den; sadece dışa aktarımda
#  kullanılıyor - oynatma tamamen mpv üzerinden yapılıyor)
# --------------------------------------------------------------------------- #
def _binary_path(name: str) -> str:
    exe_name = name + (".exe" if os.name == "nt" else "")
    bases = []
    # PyInstaller 6+ onedir: dist/App/_internal (sys._MEIPASS); onefile: geçici klasör
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(meipass)
    # exe'nin yanı / script klasörü
    bases.append(os.path.dirname(
        sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    ))
    for base in bases:
        candidate = os.path.join(base, exe_name)
        if os.path.isfile(candidate):
            return candidate
    return name  # PATH üzerinden çözülsün


def resource_path(name: str) -> str:
    """PyInstaller ile paketlenmiş dosyaların (ör. icon.ico) yolunu çözer.
    Paketlenmişken sys._MEIPASS, script olarak çalışırken .py'nin klasörü."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


FFMPEG = _binary_path("ffmpeg")
FFPROBE = _binary_path("ffprobe")
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# --------------------------------------------------------------------------- #
#  Şarkı tanıma (music_renamer.py'den; Shazam ile tanıyıp dosyayı yeniden
#  adlandırma) - PotPlayer izleme kısmı ATILDI çünkü artık zaten oynatılan
#  dosyanın yolunu (self.current_path) doğrudan biliyoruz. Ses okuma için
#  ayrıca bir ffmpeg aramaya da gerek yok; oynatıcının kendi FFMPEG'i
#  kullanılıyor.
# --------------------------------------------------------------------------- #
MUSIC_ID_SAMPLE_RATE = 44100
MUSIC_ID_READ_SECONDS = 10
MUSIC_ID_SILENCE_THRESH = 0.01

# Sesten altyazı (Whisper) + canlı Türkçe çeviri (Ollama/TranslateGemma) ve
# Araçlar > Model ayarları penceresi: live_subtitle.py. Dosya yoksa/yüklenemezse özellik
# sessizce devre dışı kalır, oynatıcı çalışır.
import shutil  # noqa: E402
from PyQt5.QtWidgets import (QTableWidget, QTableWidgetItem, QHeaderView,  # noqa: E402
                             QAbstractItemView, QRadioButton, QApplication)
try:
    import live_subtitle as LIVE  # noqa: E402
except Exception as _live_err:  # pragma: no cover
    LIVE = None
    print("live_subtitle yüklenemedi:", _live_err)
# 🔄 Altyazı senkronlama (kullanıcının altyazısını Whisper referansına göre hizalar)
try:
    import subtitle_sync as SYNC  # noqa: E402
    if not hasattr(SYNC, "SyncWorker"):      # Qt yoksa işçi tanımlanmaz
        raise ImportError("SyncWorker yok")
except Exception as _sync_err:  # pragma: no cover
    SYNC = None
    print("subtitle_sync yüklenemedi:", _sync_err)
# 🎚 Ses senkronlama (bozuk senkronlu dublajı uyumlu altyazıya göre hizalar)
try:
    import audio_sync as ASYNC  # noqa: E402
except Exception as _async_err:  # pragma: no cover
    ASYNC = None
    print("audio_sync yüklenemedi:", _async_err)

# ⇄ Karşılaştırma (A/B) modu: iki videoyu aynı karede, sol tık basılı = 2. video
from compare_mode import CompareModeMixin  # noqa: E402
import win98  # noqa: E402  (Windows 98 görünümü)
from lossless import Cancelled, LosslessCut  # noqa: E402
# 🔗 canlı yayın (m3u8) açma + ● kayıt
from live_stream import LiveStreamMixin  # noqa: E402

# Windows dosya ilişkilendirmesiyle (bir video dosyasına çift tıklama) her
# seferinde YENİ bir işlem başlar. Tek pencere kalması için bu isimde bir
# yerel sunucu (Windows'ta named pipe, Linux/Mac'te unix socket) kuruyoruz;
# ikinci bir örnek bu isme bağlanabiliyorsa demek ki uygulama zaten açık.
SINGLE_INSTANCE_KEY = "UHFVideoStudioPlayer_v1_SingleInstance"


def check_ffmpeg() -> bool:
    try:
        subprocess.run([FFMPEG, "-version"], capture_output=True, check=True,
                        creationflags=NO_WINDOW)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


@functools.lru_cache(maxsize=1)
def detect_hw_encoder():
    """Bu ffmpeg derlemesinin desteklediği donanım video kodlayıcılardan
    ilk uygun olanı döndürür (NVIDIA > Intel > AMD sırasıyla), hiçbiri
    yoksa None döndürür. Sonuç önbelleğe alınır (bu subprocess çağrısı
    her export'ta değil, uygulama başına sadece BİR KEZ çalışır).
    NOT: Bir kodlayıcının burada listelenmesi, o donanımın bu bilgisayarda
    GERÇEKTEN var olduğu anlamına gelmez (sürücü kurulu olmayabilir) - bu
    yüzden do_export() içinde gerçek kullanım başarısız olursa otomatik
    olarak CPU'ya (libx264) geri dönülüyor."""
    if not check_ffmpeg():
        return None
    try:
        out = subprocess.run(
            [FFMPEG, "-hide_banner", "-encoders"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=5,
        ).stdout
    except Exception:
        return None
    for name in ("h264_nvenc", "h264_qsv", "h264_amf"):
        if name in out:
            return name
    return None


def fmt_time(seconds) -> str:
    if not seconds or seconds < 0:
        seconds = 0
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    return f"{m:02d}:{s:02d}"


def fmt_time_hms(seconds) -> str:
    """Uzun videolarda (ör. 2 saatlik bir film) kesme başlangıç/bitiş
    zamanını netlik için SAAT:DAKİKA:SANİYE olarak gösterir."""
    if not seconds or seconds < 0:
        seconds = 0
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def aspect_ratio_str(w: int, h: int) -> str:
    if w <= 0 or h <= 0:
        return ""
    g = math.gcd(w, h)
    return f"{w // g}:{h // g}"


# --------------------------------------------------------------------------- #
#  Tıklanan konuma doğrudan atlayan slider (main.py)
# --------------------------------------------------------------------------- #
class ClickableSlider(QSlider):
    # GOM Player gibi esnek davranış: çubuğun HERHANGİ bir yerine tıklayınca
    # tutamaç oraya atlar ve aynı tıklamayla sürüklemeye devam edilebilir.
    # Eskiden tıklama Qt'nin varsayılan işlemine bırakılıyordu; tıklama
    # tutamacın tam üstüne denk gelmezse "sürükleme başladı" (sliderPressed)
    # sinyali hiç gönderilmiyor, dolayısıyla atlama uygulanmıyor ve zamanlayıcı
    # çubuğu eski yerine geri çekiyordu. Artık sürükleme durumunu kendimiz
    # yönetiyoruz, tıklamanın nereye denk geldiği fark etmiyor.
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)  # sliderPressed sinyalini yayar
            self.setSliderPosition(self._value_from_pos(event.pos()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self.setSliderPosition(self._value_from_pos(event.pos()))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.isSliderDown():
            self.setSliderPosition(self._value_from_pos(event.pos()))
            self.setSliderDown(False)  # sliderReleased sinyalini yayar
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _value_from_pos(self, pos):
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)

        if self.orientation() == Qt.Horizontal:
            length = handle.width()
            smin = groove.x()
            smax = groove.right() - length + 1
            p = pos.x() - length // 2  # tutamacı tıklanan noktaya ORTALA
        else:
            length = handle.height()
            smin = groove.y()
            smax = groove.bottom() - length + 1
            p = pos.y() - length // 2

        return QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), p - smin, smax - smin, opt.upsideDown
        )


# --------------------------------------------------------------------------- #
#  mpv'nin gömüldüğü video alanı (main.py)
# --------------------------------------------------------------------------- #
class VideoFrame(QFrame):
    resized = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.NoFocus)
        # mpv'nin winId() ile gömülebilmesi için gerçek bir native pencere
        # olmasını zorluyoruz.
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        # KRİTİK: Qt, bu widget'ın arka planını KENDİSİ tekrar tekrar boyamaya
        # çalışmasın diye bu üç bayrağı da eklemek şart. Aksi halde mpv
        # görüntüyü doğru şekilde bu pencereye çizse bile (ki log dosyasına
        # göre çiziyordu), Qt'nin kendi arka plan boyaması bunun üzerine
        # siyah olarak "geri çizilip" görüntüyü kapatıyor. Ayrıca bu widget'a
        # ASLA setStyleSheet ile arka plan rengi verilmemeli - stylesheet
        # verilmesi Qt'yi bu widget'ı kendi boyamasına zorluyor.
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_PaintOnScreen, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAutoFillBackground(False)
        # Açık (explicit) ok imleci: aksi halde CentralWidget'ın kenar
        # şeridinde ayarladığı yeniden boyutlandırma imleci bu native
        # pencereye miras kalıp takılı kalıyor.
        self.setCursor(Qt.ArrowCursor)

    def mousePressEvent(self, event):
        self.window().setFocus()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.window().toggle_fullscreen()
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        steps = event.angleDelta().y() / 120
        win = self.window()
        if (event.modifiers() & Qt.ControlModifier) and getattr(win, "_cmp_active", False):
            win._cmp_zoom_step(1 if steps > 0 else -1)
            event.accept()
            return
        if win.chk_trim.isChecked():
            # Kesme modu: tekerlek 5'er saniye sarar (aşağı = ileri)
            win.seek_exact(-steps * 5)
        else:
            win.adjust_volume(int(steps) * 5)
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()


# --------------------------------------------------------------------------- #
#  Merkezi widget: pencere kenarlarından tutup yeniden boyutlandırabilmek için
#  ince bir boşluk (BORDER piksel) bırakır. Bu boşluk video_frame'in NATIVE
#  penceresinin DIŞINDA kaldığı için fare olaylarını normal şekilde alır -
#  video alanı native pencere olduğundan tam üzerinde bu iş yapılamaz.
#  startSystemResize() de Qt 5.15+ ile gelir, işletim sistemine devreder.
# --------------------------------------------------------------------------- #
class CentralWidget(QWidget):
    BORDER = 4

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self._window = window
        self.setMouseTracking(True)

    def _edge_at(self, pos):
        b = self.BORDER
        w, h = self.width(), self.height()
        left = pos.x() < b
        right = pos.x() > w - b
        top = pos.y() < b
        bottom = pos.y() > h - b
        edges = Qt.Edges()
        if top:
            edges |= Qt.TopEdge
        if bottom:
            edges |= Qt.BottomEdge
        if left:
            edges |= Qt.LeftEdge
        if right:
            edges |= Qt.RightEdge
        return edges if edges else None

    _CURSOR_MAP = {
        Qt.TopEdge: Qt.SizeVerCursor,
        Qt.BottomEdge: Qt.SizeVerCursor,
        Qt.LeftEdge: Qt.SizeHorCursor,
        Qt.RightEdge: Qt.SizeHorCursor,
        Qt.TopEdge | Qt.LeftEdge: Qt.SizeFDiagCursor,
        Qt.BottomEdge | Qt.RightEdge: Qt.SizeFDiagCursor,
        Qt.TopEdge | Qt.RightEdge: Qt.SizeBDiagCursor,
        Qt.BottomEdge | Qt.LeftEdge: Qt.SizeBDiagCursor,
    }

    def paintEvent(self, event):
        # pencerenin klasik kabartmalı dış çerçevesi
        if not (self._window.isMaximized() or self._window.isFullScreen()):
            p = QPainter(self)
            win98.draw_bevel(p, self.rect())
            p.end()

    def mouseMoveEvent(self, event):
        if self._window.isMaximized() or self._window.isFullScreen():
            self.unsetCursor()
        else:
            edge = self._edge_at(event.pos())
            cursor = self._CURSOR_MAP.get(edge) if edge else None
            if cursor is not None:
                self.setCursor(cursor)
            else:
                self.unsetCursor()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        # Fare kenar şeridinden hızlıca bir native çocuk pencereye (video,
        # üst çubuk vb.) geçerse buraya mouseMove gelmez; imleç takılı
        # kalmasın diye çıkışta açıkça sıfırlıyoruz.
        self.unsetCursor()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if (
            event.button() == Qt.LeftButton
            and not self._window.isMaximized()
            and not self._window.isFullScreen()
        ):
            edge = self._edge_at(event.pos())
            if edge:
                handle = self._window.windowHandle()
                if handle is not None:
                    handle.startSystemResize(edge)
                    event.accept()
                    return
        super().mousePressEvent(event)


# --------------------------------------------------------------------------- #
#  Altyazı boyutu / konumu CANLI ayar penceresi (main.py)
# --------------------------------------------------------------------------- #
class SubtitleSettingsDialog(QDialog):
    def __init__(self, parent, scale, pos, on_change):
        super().__init__(parent)
        self.setWindowTitle("Altyazı Ayarları")
        self.on_change = on_change
        self._orig_scale = scale
        self._orig_pos = pos

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Altyazı Boyutu (%)"))
        self.scale_slider = QSlider(Qt.Horizontal)
        self.scale_slider.setRange(50, 300)
        self.scale_slider.setValue(scale)
        self.scale_slider.setFocusPolicy(Qt.NoFocus)
        self.scale_value_label = QLabel(str(scale))
        row1 = QHBoxLayout()
        row1.addWidget(self.scale_slider)
        row1.addWidget(self.scale_value_label)
        layout.addLayout(row1)

        layout.addWidget(QLabel("Altyazı Konumu (0 = üst, 100 = ekranın alt kenarı)"))
        self.pos_slider = QSlider(Qt.Horizontal)
        self.pos_slider.setRange(0, 100)
        self.pos_slider.setValue(pos)
        self.pos_slider.setFocusPolicy(Qt.NoFocus)
        self.pos_value_label = QLabel(str(pos))
        row2 = QHBoxLayout()
        row2.addWidget(self.pos_slider)
        row2.addWidget(self.pos_value_label)
        layout.addLayout(row2)

        self.scale_slider.valueChanged.connect(self._on_slider_changed)
        self.pos_slider.valueChanged.connect(self._on_slider_changed)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Tamam")
        buttons.button(QDialogButtonBox.Cancel).setText("İptal (eski haline dön)")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_slider_changed(self, _value):
        scale = self.scale_slider.value()
        pos = self.pos_slider.value()
        self.scale_value_label.setText(str(scale))
        self.pos_value_label.setText(str(pos))
        self.on_change(scale, pos)

    def reject(self):
        self.on_change(self._orig_scale, self._orig_pos)
        super().reject()

    def values(self):
        return self.scale_slider.value(), self.pos_slider.value()


class TargetLangDialog(QDialog):
    """Translate: kaynak ve hedef dil seçimi. Kaynak dil Whisper'ın algıladığı dille
    gelir; yanlışsa buradan düzeltilir (dosya adı da düzeltilir). Üstte favori diller
    (varsayılan Türkçe/İngilizce), altta tüm diller. Kaynakla aynı dil hedef olamaz.
    Sonuç: `chosen` (hedef), `chosen_src` (kaynak)."""

    def __init__(self, parent, src_lang, last=None):
        super().__init__(parent)
        self.setWindowTitle("Çeviri")
        self.setMinimumWidth(400)
        self.chosen = None
        self.detected = (src_lang or "").lower()
        self.chosen_src = self.detected
        self._last = last
        self._favs = [c for c in LIVE.load_config().get("favorite_langs", []) if c in LIVE.LANG_NAMES]
        langs = LIVE.translate_langs()

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Kaynak dil (algılanan, yanlışsa değiştirin)"))
        self.src_combo = QComboBox()
        for c, n in langs:
            self.src_combo.addItem(n, c)
        i = self.src_combo.findData(self.detected)
        if i < 0:                                   # bilinmeyen kod: listeye ekle
            self.src_combo.addItem(LIVE.lang_label(self.detected), self.detected)
            i = self.src_combo.count() - 1
        self.src_combo.setCurrentIndex(i)
        layout.addWidget(self.src_combo)

        layout.addWidget(QLabel("Favori diller"))
        self.fav_row = QHBoxLayout()
        layout.addLayout(self.fav_row)

        layout.addWidget(QLabel("Tüm diller"))
        self.combo = QComboBox()
        layout.addWidget(self.combo)

        hint = QLabel("Çeviri TranslateGemma ile yapılır; dosya videonun yanına\n"
                      "film.ai.<dil>.srt olarak kaydedilir.")
        hint.setStyleSheet("color:#404040;")
        layout.addWidget(hint)

        box = QDialogButtonBox()
        ok = box.addButton("Çevir", QDialogButtonBox.AcceptRole)
        box.addButton("İptal", QDialogButtonBox.RejectRole)
        ok.setDefault(True)
        ok.clicked.connect(lambda: self._pick(self.combo.currentData()))
        box.rejected.connect(self.reject)
        layout.addWidget(box)

        self.src_combo.currentIndexChanged.connect(self._rebuild)
        self._rebuild()

    def _rebuild(self):
        """Kaynak değişince favori düğmeleri ve hedef listesi yeniden kurulur."""
        self.chosen_src = self.src_combo.currentData() or self.detected
        while self.fav_row.count():
            it = self.fav_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        favs = [c for c in self._favs if c != self.chosen_src]
        for code in favs:
            b = QPushButton(LIVE.lang_label(code))
            b.setMinimumHeight(34)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, c=code: self._pick(c))
            self.fav_row.addWidget(b)
        if not favs:
            self.fav_row.addWidget(QLabel("—"))
        cur = self.combo.currentData() or self._last
        self.combo.clear()
        for c, n in LIVE.translate_langs():
            if c != self.chosen_src:
                self.combo.addItem(n, c)
        i = self.combo.findData(cur)
        if i >= 0:
            self.combo.setCurrentIndex(i)

    def _pick(self, code):
        if not code or code == self.chosen_src:
            return
        self.chosen = code
        self.accept()


class ModelSettingsDialog(QDialog):
    """Araçlar > Model ayarları: Whisper (sesi yazıya çevirme) modellerini listeler - buradan
    indirilir/silinir/seçilir - ve TranslateGemma (çeviri) boyutunu (4B/12B/27B) seçtirir.
    TranslateGemma'yı bu pencere İNDİRMEZ; yüklü değilse Ollama komutunu gösterir.
    Seçimler anında kaydedilir. İndirme sürerken pencere kapanırsa indirme durur
    (yarım dosya silinmez, sonra kaldığı yerden devam eder)."""

    _keep = []      # kapanırken hâlâ biten indirme işçilerini GC'den korur

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Model Ayarları")
        self.setMinimumWidth(640)
        self._cfg = LIVE.load_config()
        self._dl = None
        self._dl_status = None
        self._rec = "large-v3" if LIVE.cuda_available() else "small"

        layout = QVBoxLayout(self)

        head = QHBoxLayout()
        head.addWidget(QLabel("Sesi yazıya çevirme (Whisper)"))
        head.addStretch(1)
        self.btn_add_dir = QPushButton("＋ Klasörden model ekle…")
        self.btn_add_dir.setToolTip("İçinde model.bin olan bir faster-whisper klasörü "
                                    "(ör. Subtitle Edit'teki faster-whisper-large-v3).")
        self.btn_add_dir.setFocusPolicy(Qt.NoFocus)
        self.btn_add_dir.clicked.connect(self._add_dir)
        head.addWidget(self.btn_add_dir)
        layout.addLayout(head)
        self.w_table = self._new_table()
        layout.addWidget(self.w_table)
        self.w_hint = QLabel(
            "★ önerilen: ekran kartı varsa large-v3 (ya da daha hızlı large-v3-turbo), yoksa small / medium.\n"
            "İndirme sürerken pencereyi kapatırsanız durur, sonra kaldığı yerden devam eder.")
        self._style_hint(self.w_hint, 2)
        layout.addWidget(self.w_hint)

        head2 = QHBoxLayout()
        head2.addWidget(QLabel("Çeviri (TranslateGemma · Ollama)"))
        head2.addStretch(1)
        self.btn_refresh = QPushButton("↻ Yenile")
        self.btn_refresh.setToolTip("Ollama'daki yüklü modelleri yeniden kontrol et")
        self.btn_refresh.setFocusPolicy(Qt.NoFocus)
        self.btn_refresh.clicked.connect(self._rebuild)
        head2.addWidget(self.btn_refresh)
        layout.addLayout(head2)
        self.t_table = self._new_table()
        layout.addWidget(self.t_table)
        self.t_hint = QLabel("")
        self._style_hint(self.t_hint, 2)
        layout.addWidget(self.t_hint)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("Kapat")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._rebuild()

    # ---------------------------------------------------------- yardımcılar
    def _style_hint(self, lbl, lines):
        """Satır kaydıran etiketler kutu düzeninde sıkışıp tabloların üstüne binmesin diye
        yüksekliği baştan ayrılır."""
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color:#404040;")
        lbl.setMinimumHeight(self.fontMetrics().lineSpacing() * lines + 6)

    def _new_table(self):
        t = QTableWidget(0, 5)
        t.setHorizontalHeaderLabels(["Kullan", "Model", "Boyut", "Durum", ""])
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionMode(QAbstractItemView.NoSelection)
        t.setFocusPolicy(Qt.NoFocus)
        t.setShowGrid(False)
        h = t.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(1, QHeaderView.Stretch)
        h.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        return t

    def _radio_cell(self, table, row, group, enabled, checked, on_select):
        radio = QRadioButton()
        radio.setFocusPolicy(Qt.NoFocus)
        group.addButton(radio)
        radio.setEnabled(enabled)
        radio.setChecked(checked)
        radio.toggled.connect(lambda on: on and on_select())
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.addWidget(radio)
        table.setCellWidget(row, 0, box)
        return radio

    def _button_cell(self, table, row, text, slot, tip=""):
        b = QPushButton(text)
        b.setFocusPolicy(Qt.NoFocus)
        if tip:
            b.setToolTip(tip)
        b.clicked.connect(slot)
        table.setCellWidget(row, 4, b)
        return b

    def _status_cell(self, table, row, text):
        lbl = QLabel(text)
        lbl.setContentsMargins(6, 0, 6, 0)
        table.setCellWidget(row, 3, lbl)
        return lbl

    def _fit_height(self, table):
        rows = table.rowCount()
        table.setFixedHeight(table.horizontalHeader().height() + rows * 27 + 4)
        for r in range(rows):
            table.setRowHeight(r, 27)

    def _save(self):
        LIVE.save_config(self._cfg)

    # -------------------------------------------------------------- liste
    def _rebuild(self):
        if self._dl is not None:          # indirme sürerken liste yeniden kurulmaz
            return
        self._build_whisper()
        self._build_translate()

    def _build_whisper(self):
        t = self.w_table
        entries = LIVE.whisper_entries(self._cfg)
        sel = LIVE.selected_whisper_id(self._cfg)
        t.setRowCount(len(entries))
        self._w_group = QButtonGroup(self)
        self._w_buttons = []
        for r, e in enumerate(entries):
            mid = e["id"]
            self._radio_cell(t, r, self._w_group, e["downloaded"], e["downloaded"] and mid == sel,
                             lambda mid=mid: self._select_whisper(mid))
            name = e["label"] + ("  ★" if mid == self._rec else "")
            item = QTableWidgetItem(name)
            item.setToolTip(e["note"])
            t.setItem(r, 1, item)
            mb = e["mb"]
            size = "—" if mb is None else (f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB")
            t.setItem(r, 2, QTableWidgetItem(size))
            lbl = self._status_cell(t, r, "İndirildi ✓" if e["downloaded"] else "İndirilmedi")
            if e["kind"] == "catalog":
                if e["downloaded"]:
                    b = self._button_cell(t, r, "Sil", lambda _=False, mid=mid: self._delete(mid))
                else:
                    b = self._button_cell(t, r, "İndir",
                                          lambda _=False, mid=mid, lbl=lbl, r=r: self._download(mid, lbl, r))
                self._w_buttons.append(b)
            elif e["kind"] == "custom":
                self._button_cell(t, r, "Kaldır", lambda _=False, p=e["path"]: self._remove_dir(p),
                                  "Listeden kaldırır, klasöre dokunmaz")
        self._fit_height(t)

    def _build_translate(self):
        t = self.t_table
        state, installed = LIVE.ollama_models()
        sel = LIVE.selected_translate_model(self._cfg)
        t.setRowCount(len(LIVE.TRANSLATE_MODELS))
        self._t_group = QButtonGroup(self)
        for r, (name, size_label, gb, note) in enumerate(LIVE.TRANSLATE_MODELS):
            ok = state == "ok" and LIVE.model_installed(name, installed)
            self._radio_cell(t, r, self._t_group, ok, name == sel,
                             lambda name=name: self._select_translate(name))
            item = QTableWidgetItem(f"TranslateGemma {size_label}")
            item.setToolTip(note)
            t.setItem(r, 1, item)
            t.setItem(r, 2, QTableWidgetItem(f"~{gb:g} GB"))
            self._status_cell(t, r, "Yüklü ✓" if ok else ("Ollama kapalı" if state == "down" else "Yüklü değil"))
            if state == "ok" and not ok:
                self._button_cell(t, r, "Komutu kopyala",
                                  lambda _=False, n=name: self._copy_cmd(n),
                                  f"ollama pull {name}")
        self._fit_height(t)
        if state == "down":
            self.t_hint.setText("Ollama çalışmıyor. Ollama'yı açıp ↻ Yenile'ye basın.")
        else:
            self.t_hint.setText("Yüklü olmayan boyut için örneğin 'ollama pull translategemma:12b' "
                                "çalıştırın, sonra ↻ Yenile'ye basın.\n"
                                "12B / 27B daha doğrudur ama daha çok ekran kartı belleği ister.")

    # ------------------------------------------------------------ eylemler
    def _select_whisper(self, mid):
        self._cfg["whisper_model"] = mid
        self._save()

    def _select_translate(self, name):
        self._cfg["translate_model"] = name
        self._save()

    def _copy_cmd(self, name):
        QApplication.clipboard().setText(f"ollama pull {name}")
        self.t_hint.setText(f"Kopyalandı: ollama pull {name}   - komut satırına yapıştırıp çalıştırın, "
                            "bitince ↻ düğmesine basın.")

    def _download(self, mid, status_lbl, row):
        if self._dl is not None:
            return
        w = LIVE.WhisperDownloadWorker(mid)
        self._dl, self._dl_status = w, status_lbl
        w.progress.connect(lambda pct, txt: status_lbl.setText(f"%{pct}   {txt}"))
        w.finished_ok.connect(lambda m: self._dl_end(select=m))
        w.failed.connect(lambda msg: self._dl_end(error=msg))
        w.cancelled.connect(lambda: self._dl_end())
        for b in self._w_buttons:
            b.setEnabled(False)
        cancel = self.w_table.cellWidget(row, 4)          # indiren satırın düğmesi: İptal
        cancel.setText("İptal")
        cancel.setEnabled(True)
        cancel.clicked.disconnect()
        cancel.clicked.connect(w.cancel)
        status_lbl.setText("başlıyor…")
        w.start()

    def _dl_end(self, select=None, error=None):
        w = self._dl
        self._dl = None
        if w is not None:
            w.wait(2000)
        if select and not self._cfg.get("whisper_model"):
            self._cfg["whisper_model"] = select           # ilk indirilen model otomatik seçilsin
            self._save()
        self._rebuild()
        if error:
            QMessageBox.warning(self, "Model indirilemedi", error)

    def _delete(self, mid):
        ans = QMessageBox.question(self, "Modeli sil",
                                   f"'{mid}' modeli diskten silinsin mi?\n(İstediğiniz zaman yeniden indirebilirsiniz.)",
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        shutil.rmtree(LIVE.whisper_model_dir(mid), ignore_errors=True)
        if self._cfg.get("whisper_model") == mid:
            self._cfg["whisper_model"] = None
            self._save()
        self._rebuild()

    def _add_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Model klasörünü seçin (içinde model.bin olmalı)")
        if not d:
            return
        if not LIVE.is_ct2_dir(d):
            QMessageBox.warning(self, "Uygun model değil",
                                "Bu klasörde faster-whisper (CTranslate2) modeli yok: model.bin ve "
                                "config.json bulunmalı.\n\nSubtitle Edit'teki whisper.cpp (.bin dosyası) "
                                "modelleri uyumlu DEĞİLDİR; 'faster-whisper-large-v3' gibi adlı bir "
                                "klasör seçin.")
            return
        dirs = self._cfg.setdefault("custom_whisper_dirs", [])
        if d not in dirs:
            dirs.append(d)
        self._cfg["whisper_model"] = "dir:" + d
        self._save()
        self._rebuild()

    def _remove_dir(self, path):
        self._cfg["custom_whisper_dirs"] = [p for p in self._cfg.get("custom_whisper_dirs", []) if p != path]
        if self._cfg.get("whisper_model") == "dir:" + path:
            self._cfg["whisper_model"] = None
        self._save()
        self._rebuild()

    def done(self, result):
        if self._dl is not None:
            w, self._dl = self._dl, None
            w.cancel()
            if not w.wait(3000):
                ModelSettingsDialog._keep.append(w)
        super().done(result)


# --------------------------------------------------------------------------- #
#  Kırpma katmanı: mpv'nin video alanının TAM ÜZERİNE bindirilen şeffaf widget.
#  Koordinatlar bu widget'ın kendi piksel uzayında (video_frame ile birebir
#  aynı boyutta) tutulur. crop_ratio() ile 0..1 aralığında, "video_rect" (yani
#  harita/letterbox dışındaki gerçek video alanı) baz alınarak döndürülür.
# --------------------------------------------------------------------------- #
# 5x7'lik piksel-yazı tipi (retro/bit-map font) - sadece "UHF" için gereken
# harfler tanımlı. '1' = dolu piksel, '0' = boş.
_PIXEL_FONT_5X7 = {
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
}


def _draw_pixel_text(painter, text, x, y, pixel_size, color, letter_gap_cells=1):
    """Verilen metni gerçek bir yazı tipi yerine kare piksellerden oluşan
    bir bit-map font gibi çizer - referans görseldeki köşeli/retro "UHF"
    görünümünü taklit eder. Sonraki çizim için kullanılabilecek x
    konumunu (metnin bittiği yer) döndürür."""
    painter.setPen(Qt.NoPen)
    painter.setBrush(color)
    cursor_x = x
    for ch in text:
        pattern = _PIXEL_FONT_5X7.get(ch.upper())
        if pattern:
            for row_idx, row in enumerate(pattern):
                for col_idx, bit in enumerate(row):
                    if bit == "1":
                        painter.drawRect(
                            cursor_x + col_idx * pixel_size,
                            y + row_idx * pixel_size,
                            pixel_size, pixel_size,
                        )
        cursor_x += (5 + letter_gap_cells) * pixel_size
    return cursor_x


class IdleSignalWidget(QWidget):
    """Eski TV'lerin UHF kanal arama ekranını taklit eden açılış logosu:
    piksel-yazı tipiyle kırmızı "UHF" yazısı + altında sarı bir "ayar
    çubuğu" satırı. Bu satır önce birkaç KALIN çubuktan oluşur ("IIIIIIII"
    gibi), ortadan sonra küçük NOKTALARA dönüşür ("............"); çubuk
    segmentinin SON çubuğu, sinyal aranıyor hissi vermesi için yanıp
    söner."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # video_frame gibi bu da NATIVE bir pencere olmalı, yoksa video_frame'in
        # (mpv'nin gömülü olduğu) native yüzeyinin ARKASINDA kalıp hiç görünmez.
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setCursor(Qt.ArrowCursor)

        self._bar_visible = True
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(500)
        self._blink_timer.timeout.connect(self._toggle_bar)
        self._blink_timer.start()

    def _toggle_bar(self):
        self._bar_visible = not self._bar_visible
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0))

        logo_w, logo_h = 460, 180
        ox = (self.width() - logo_w) // 2
        oy = (self.height() - logo_h) // 2

        # "UHF" - piksel yazı tipiyle
        pixel_size = 10
        _draw_pixel_text(painter, "UHF", ox + (logo_w - 17 * pixel_size) // 2, oy, pixel_size, QColor(232, 20, 10))
        text_height = 7 * pixel_size

        # Ayar çubuğu satırı: solda KALIN çubuklar ("I I I I I I I I"),
        # ortadan itibaren küçük NOKTALAR ("."). Çubuk segmentinin SON
        # çubuğu yanıp sönüyor.
        row_top = oy + text_height + 26
        bar_count = 8
        bar_h = 34
        segment_w = logo_w / 2
        bar_pitch = segment_w / bar_count
        bar_w = max(4.0, bar_pitch * 0.4)

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 221, 0))
        for i in range(bar_count):
            if i == bar_count - 1 and not self._bar_visible:
                continue  # son çubuk: yanıp sönme efekti
            bx = ox + i * bar_pitch
            painter.drawRect(int(bx), int(row_top), int(bar_w), int(bar_h))

        # Noktalar: segmentin ortasından logonun sonuna kadar küçük daireler,
        # çubuklarla aynı taban çizgisine hizalı.
        dot_d = 8
        dot_pitch = 16
        dot_y = row_top + bar_h - dot_d
        x = ox + segment_w + dot_pitch / 2
        while x + dot_d <= ox + logo_w:
            painter.drawEllipse(int(x), int(dot_y), dot_d, dot_d)
            x += dot_pitch


class CropOverlay(QWidget):
    HANDLE = 12
    changed = pyqtSignal()

    _CURSORS = {
        "topleft": Qt.SizeFDiagCursor, "bottomright": Qt.SizeFDiagCursor,
        "topright": Qt.SizeBDiagCursor, "bottomleft": Qt.SizeBDiagCursor,
        "top": Qt.SizeVerCursor, "bottom": Qt.SizeVerCursor,
        "left": Qt.SizeHorCursor, "right": Qt.SizeHorCursor,
        "move": Qt.SizeAllCursor,
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        # ÖNEMLİ: WA_TranslucentBackground KASITLI OLARAK kullanılmıyor.
        # Windows'ta bu, widget'ı "katmanlı" (layered) bir native pencereye
        # çeviriyor ve mpv'nin D3D ile çizdiği görüntüyle birlikte doğru
        # alfa karıştırma yapmıyor - sonuç şeffaf olması gereken yerler de
        # dahil TÜM widget'ın opak siyah görünmesiydi. Onun yerine: widget'ı
        # gerçek bir native pencere yapıp (video_frame ile aynı teknik),
        # setMask() ile pencerenin GERÇEK ŞEKLİNİ kırpma kutusunun ETRAFI
        # olacak şekilde kesiyoruz (Windows'ta SetWindowRgn). Böylece kırpma
        # kutusunun içi bu pencerenin bir PARÇASI bile değil - altındaki
        # video hiçbir alfa karıştırmaya gerek kalmadan doğrudan görünür.
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)
        self.setCursor(Qt.ArrowCursor)
        self._active = False
        self._video_rect = QRect()
        self._crop = QRect()
        self._mode = None
        self._start_mouse_pos = None
        self._start_crop = None

    # ---- dışarıdan çağrılan API ----
    def set_active(self, active: bool):
        self._active = active
        self.setAttribute(Qt.WA_TransparentForMouseEvents, not active)
        self.setCursor(Qt.ArrowCursor)
        self.setVisible(active)
        if active:
            self._update_mask()
        self.update()

    def set_video_rect(self, rect: QRect):
        changed_geo = rect != self._video_rect
        self._video_rect = QRect(rect)
        if changed_geo or not self._crop.isValid() or not self._video_rect.contains(self._crop):
            self._reset_default_crop()
        if self._active:
            self._update_mask()
        self.update()

    def _update_mask(self):
        """Pencerenin gerçek şeklini kırpma kutusunun ETRAFI olacak şekilde
        keser; kutunun içi bu pencereden tamamen çıkarılır (gerçek bir delik),
        böylece altındaki video hiçbir alfa karıştırma olmadan görünür.
        Tutamaçlar (köşe/kenar/taşı) genel kenar payından BAĞIMSIZ olarak
        ayrıca maskeye geri ekleniyor - bu sayede genel kenar payını
        minimuma indirip ince bir çerçeve elde edebiliyoruz, tutamaçlar
        yine de tam çalışıyor."""
        if not self._crop.isValid():
            self.clearMask()
            return
        # Çerçevenin görsel kalınlığını belirleyen tek şey bu - ince bir
        # çerçeve için minimumda tutuyoruz.
        inset = 1
        hole = self._crop.adjusted(inset, inset, -inset, -inset)
        region = QRegion(self.rect())
        if hole.isValid() and hole.width() > 0 and hole.height() > 0:
            region = region.subtracted(QRegion(hole))
        # Tüm tutamaçları (köşe/kenar/taşı) - genel kenar payından bağımsız
        # olarak - her zaman pencerenin bir parçası (tıklanabilir/görünür)
        # olarak geri ekle.
        for hr in self._handles().values():
            region = region.united(QRegion(hr))
        self.setMask(region)

    def crop_ratio(self):
        """Kırpma kutusunu video_rect'e göre 0..1 aralığında (rx, ry, rw, rh) döndürür."""
        vr = self._video_rect
        if vr.width() <= 0 or vr.height() <= 0 or not self._crop.isValid():
            return None
        rx = (self._crop.left() - vr.left()) / vr.width()
        ry = (self._crop.top() - vr.top()) / vr.height()
        rw = self._crop.width() / vr.width()
        rh = self._crop.height() / vr.height()
        return rx, ry, rw, rh

    # ---- iç yardımcılar ----
    def _reset_default_crop(self):
        vr = self._video_rect
        if vr.width() <= 0 or vr.height() <= 0:
            self._crop = QRect()
            return
        cw, ch = int(vr.width() * 0.7), int(vr.height() * 0.7)
        cx = vr.left() + (vr.width() - cw) // 2
        cy = vr.top() + (vr.height() - ch) // 2
        self._crop = QRect(cx, cy, cw, ch)

    MOVEGRIP = 28

    def _handles(self):
        r, h = self._crop, self.HANDLE
        g = self.MOVEGRIP
        return {
            "topleft": QRect(r.left() - h // 2, r.top() - h // 2, h, h),
            "topright": QRect(r.right() - h // 2, r.top() - h // 2, h, h),
            "bottomleft": QRect(r.left() - h // 2, r.bottom() - h // 2, h, h),
            "bottomright": QRect(r.right() - h // 2, r.bottom() - h // 2, h, h),
            "top": QRect(r.center().x() - h // 2, r.top() - h // 2, h, h),
            "bottom": QRect(r.center().x() - h // 2, r.bottom() - h // 2, h, h),
            "left": QRect(r.left() - h // 2, r.center().y() - h // 2, h, h),
            "right": QRect(r.right() - h // 2, r.center().y() - h // 2, h, h),
            # Kutunun içi artık gerçek bir "delik" (pencerenin parçası değil),
            # bu yüzden içeriye tıklayıp sürükleyerek taşıma çalışmaz. Bunun
            # yerine ortada, delik AÇILMAYAN küçük bir "taşı" tutamacı var.
            "move": QRect(r.center().x() - g // 2, r.center().y() - g // 2, g, g),
        }

    def _handle_at(self, pos):
        for name, hr in self._handles().items():
            if hr.contains(pos):
                return name
        return None

    # ---- çizim ----
    def paintEvent(self, event):
        if not self._active or not self._crop.isValid():
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        # setMask() sayesinde kırpma kutusunun İÇİ zaten bu pencerenin bir
        # parçası değil (gerçek bir "delik"); burada sadece dışarıda kalan
        # (maskelenmiş) alanı düz, opak koyu bir renkle dolduruyoruz.
        painter.fillRect(self.rect(), QColor(15, 15, 15, 235))

        painter.setPen(QPen(QColor(255, 255, 255), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(self._crop)

        painter.setPen(QPen(QColor(30, 30, 30), 1))
        painter.setBrush(QColor(255, 255, 255))
        for hr in self._handles().values():
            painter.drawRect(hr)

    # ---- fare olayları ----
    def wheelEvent(self, event):
        # Kırpma katmanı açıkken de tekerlek video alanındaki gibi çalışsın
        self.window().video_frame.wheelEvent(event)

    def mousePressEvent(self, event):
        if not self._active:
            return
        handle = self._handle_at(event.pos())
        self._mode = handle if handle else ("move" if self._crop.contains(event.pos()) else None)
        self._start_mouse_pos = event.pos()
        self._start_crop = QRect(self._crop)

    def mouseMoveEvent(self, event):
        if not self._active:
            return
        if self._mode is None:
            handle = self._handle_at(event.pos())
            if handle:
                self.setCursor(self._CURSORS[handle])
            elif self._crop.contains(event.pos()):
                self.setCursor(Qt.SizeAllCursor)
            else:
                self.setCursor(Qt.ArrowCursor)
            return

        delta = event.pos() - self._start_mouse_pos
        vr = self._video_rect
        min_size = 20
        r = QRect(self._start_crop)

        if self._mode == "move":
            r.translate(delta.x(), delta.y())
            if r.left() < vr.left():
                r.moveLeft(vr.left())
            if r.top() < vr.top():
                r.moveTop(vr.top())
            if r.right() > vr.right():
                r.moveRight(vr.right())
            if r.bottom() > vr.bottom():
                r.moveBottom(vr.bottom())
        else:
            if "left" in self._mode:
                r.setLeft(max(min(r.left() + delta.x(), r.right() - min_size), vr.left()))
            if "right" in self._mode:
                r.setRight(min(max(r.right() + delta.x(), r.left() + min_size), vr.right()))
            if "top" in self._mode:
                r.setTop(max(min(r.top() + delta.y(), r.bottom() - min_size), vr.top()))
            if "bottom" in self._mode:
                r.setBottom(min(max(r.bottom() + delta.y(), r.top() + min_size), vr.bottom()))

        self._crop = r
        self._update_mask()
        self.update()
        self.changed.emit()

    def mouseReleaseEvent(self, event):
        self._mode = None


# --------------------------------------------------------------------------- #
#  KESME (trim) çubuğu - zaman çizgisinin altında görünen, başlangıç/bitiş
#  tutamaçlarıyla sürüklenerek ayarlanan aralık seçici. Sadece 0..1 arası
#  ORAN tutar; saniyeye çevirmek için süreyi (set_duration) bilmesi gerekir.
# --------------------------------------------------------------------------- #
class CutBar(QWidget):
    """Kesme modunun zaman çizgisi: kırmızı zemin, seçilen parçalar yeşil,
    bekleyen makas işareti sarı. Tıklayıp sürükleyerek video sarılır."""
    seek_moved = pyqtSignal(float)     # 0..1 oran (sürüklerken)
    seek_released = pyqtSignal(float)  # 0..1 oran (bırakınca)
    MIN_LEN = 0.1                      # en kısa parça (saniye)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(20)
        self.setCursor(Qt.PointingHandCursor)
        self._duration = 0.0
        self._position = 0.0
        self._pressed = False
        self.mark = None      # ilk makas basışı (saniye)
        self.segments = []    # [(başlangıç, bitiş)], eklenme sırasıyla
        self.scenes = []      # küp şeridinde seçilen sahneler

    def set_duration(self, seconds):
        self._duration = float(seconds) if seconds else 0.0
        self.update()

    def set_position(self, seconds):
        self._position = float(seconds or 0.0)
        self.update()

    def reset(self):
        self.mark = None
        self.segments = []
        self.scenes = []
        self._position = 0.0
        self.update()

    def press_scissors(self, seconds, frame):
        """İlk basışta işaret koyar, ikincide parçayı ekler. Gösterilen son
        kare de parçaya girsin diye bitişe bir kare eklenir. Parça çok kısaysa
        False döner (işaret yerinde kalır)."""
        if self.mark is None:
            self.mark = seconds
        else:
            if abs(seconds - self.mark) < self.MIN_LEN:
                return False
            a, b = sorted((self.mark, seconds))
            b += frame
            if self._duration > 0:
                b = min(b, self._duration)
            # Üst üste binen parçalar birleşir (aynı sahne iki kez çıkmasın)
            keep = []
            for x, y in self.segments:
                if x <= b and y >= a:
                    a, b = min(a, x), max(b, y)
                else:
                    keep.append((x, y))
            self.segments = keep + [(a, b)]
            self.mark = None
        self.update()
        return True

    def delete_at(self, seconds):
        """Önce bekleyen işareti, yoksa bulunulan yerdeki parçayı, o da yoksa
        en son eklenen parçayı siler."""
        if self.mark is not None:
            self.mark = None
        elif self.segments:
            for i, (a, b) in enumerate(self.segments):
                if a <= seconds <= b:
                    del self.segments[i]
                    break
            else:
                self.segments.pop()
        self.update()

    def sorted_segments(self):
        return sorted(self.segments)

    def _ratio(self, x):
        return max(0.0, min(1.0, x / max(1, self.width() - 1)))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.seek_moved.emit(self._ratio(event.pos().x()))

    def mouseMoveEvent(self, event):
        if self._pressed:
            self.seek_moved.emit(self._ratio(event.pos().x()))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._pressed:
            self._pressed = False
            self.seek_released.emit(self._ratio(event.pos().x()))

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), win98.FACE)
        track = QRect(0, h // 2 - 5, w, 10)
        painter.fillRect(track, QColor(200, 32, 32))
        if self._duration > 0:
            def px(t):
                return int(max(0.0, min(1.0, t / self._duration)) * (w - 1))
            for a, b in self.segments + self.scenes:
                painter.fillRect(QRect(px(a), track.y(), max(2, px(b) - px(a)),
                                       track.height()), QColor(30, 170, 60))
        win98.draw_bevel(painter, track, sunken=True)
        if self._duration > 0:
            if self.mark is not None:
                painter.fillRect(QRect(px(self.mark) - 1, 0, 3, h), QColor(255, 220, 0))
            head = QRect(px(self._position) - 4, 1, 9, h - 2)
            painter.fillRect(head, win98.FACE)
            win98.draw_bevel(painter, head)
        painter.end()


def _merge_segments(segments):
    """Üst üste binen ya da uç uca değen parçaları birleştirir (sıralı)."""
    out = []
    for a, b in sorted(segments):
        if out and a <= out[-1][1] + 0.001:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


class SceneLane(QWidget):
    """Algılanan sahneler renkli küpler olarak. Tıkla: seç/bırak. Sağ tık:
    sadece o sahneye git. Küpler arasındaki çizgiyi sürükle: sınırı ayarla.
    Tekerlek: yakınlaştır/uzaklaştır."""
    selection_changed = pyqtSignal()
    jump = pyqtSignal(float)       # saniye
    dragging = pyqtSignal(float)   # sınır sürüklenirken (saniye)
    drag_done = pyqtSignal(float)
    GRAB = 4                       # çizgiyi tutma payı (piksel)
    MIN_LEN = 0.04                 # en kısa sahne (saniye)
    COLORS = [QColor(70, 110, 190), QColor(200, 130, 40), QColor(140, 80, 170),
              QColor(40, 140, 150), QColor(180, 70, 100)]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(30)
        self.setMouseTracking(True)
        self.setToolTip("Tıkla: sahneyi seç/bırak  |  Sağ tık: sahneye git\n"
                        "Çizgiyi sürükle: sınırı ayarla  |  Tekerlek: yakınlaştır")
        self.reset()

    def reset(self):
        self.edges = []        # [0, sınır1, ..., süre]
        self.selected = set()  # seçili sahne numaraları
        self._view = (0.0, 1.0)
        self._position = 0.0
        self._drag = None
        self.update()

    def set_scenes(self, boundaries, duration):
        self.reset()
        edges = [0.0]
        for t in sorted(boundaries):
            if t - edges[-1] >= self.MIN_LEN and duration - t >= self.MIN_LEN:
                edges.append(t)
        self.edges = edges + [duration]
        # Küpler tıklanabilecek genişlikte olsun diye gerekirse yakın başla
        fit = max(1, self.width() // 40)
        self._set_view(0.0, duration * min(1.0, fit / self.count()))

    def count(self):
        return max(0, len(self.edges) - 1)

    def selected_segments(self):
        return [(self.edges[i], self.edges[i + 1]) for i in sorted(self.selected)]

    def scene_at(self, t):
        for i in range(self.count()):
            if self.edges[i] <= t < self.edges[i + 1]:
                return i
        return None

    def set_position(self, t):
        t = float(t or 0.0)
        moved = abs(t - self._position) > 0.001
        self._position = t
        a, b = self._view
        # Konum görünen pencereden çıkarsa pencere onu izler
        if moved and self._drag is None and self.edges and not a <= t <= b:
            self._set_view(t - (b - a) * 0.1, b - a)
        self.update()

    def _set_view(self, start, length):
        duration = self.edges[-1]
        length = max(min(duration, 2.0), min(duration, length))
        start = max(0.0, min(duration - length, start))
        self._view = (start, start + length)
        self.update()

    def _x(self, t):
        a, b = self._view
        return int(round((t - a) / (b - a) * (self.width() - 1)))

    def _t(self, x):
        a, b = self._view
        return a + max(0.0, min(1.0, x / max(1, self.width() - 1))) * (b - a)

    def _edge_near(self, x):
        near = [(abs(self._x(self.edges[i]) - x), i) for i in range(1, self.count())]
        near = [n for n in near if n[0] <= self.GRAB]
        return min(near)[1] if near else None

    def wheelEvent(self, event):
        if not self.edges:
            return
        a, b = self._view
        anchor = self._t(event.pos().x())
        factor = 0.8 ** (event.angleDelta().y() / 120)
        self._set_view(anchor - (anchor - a) * factor, (b - a) * factor)
        event.accept()

    def mousePressEvent(self, event):
        if not self.edges:
            return
        x = event.pos().x()
        if event.button() == Qt.LeftButton:
            self._drag = self._edge_near(x)
            if self._drag is not None:
                return
        i = self.scene_at(self._t(x))
        if i is None:
            return
        if event.button() == Qt.LeftButton:
            self.selected ^= {i}
            self.selection_changed.emit()
        self.jump.emit(self.edges[i])
        self.update()

    def mouseMoveEvent(self, event):
        x = event.pos().x()
        if self._drag is None:
            near = self.edges and self._edge_near(x) is not None
            self.setCursor(Qt.SplitHCursor if near else Qt.PointingHandCursor)
            return
        i = self._drag
        self.edges[i] = max(self.edges[i - 1] + self.MIN_LEN,
                            min(self.edges[i + 1] - self.MIN_LEN, self._t(x)))
        self.update()
        self.selection_changed.emit()
        self.dragging.emit(self.edges[i])

    def mouseReleaseEvent(self, event):
        if self._drag is not None:
            t = self.edges[self._drag]
            self._drag = None
            self.drag_done.emit(t)

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(24, 24, 24))
        a, b = self._view
        for i in range(self.count()):
            left, right = self.edges[i], self.edges[i + 1]
            if right < a or left > b:
                continue
            x0, x1 = self._x(left), self._x(right)
            rect = QRect(x0 + 1, 2, max(1, x1 - x0 - 1), h - 4)
            chosen = i in self.selected
            painter.fillRect(rect, QColor(30, 190, 60) if chosen
                             else self.COLORS[i % len(self.COLORS)])
            painter.setPen(QColor(255, 255, 255))
            if chosen:
                painter.drawRect(rect.adjusted(0, 0, -1, -1))
            if rect.width() >= 24:
                painter.drawText(rect, Qt.AlignCenter,
                                 ("✓" if chosen else "") + str(i + 1))
        if self.edges and a <= self._position <= b:
            painter.fillRect(QRect(self._x(self._position) - 1, 0, 2, h),
                             QColor(255, 255, 255))
        painter.end()


class SceneWorker(QThread):
    """ffmpeg'in 'scene' puanıyla sahne geçişlerini bulur."""
    progress = pyqtSignal(float)   # işlenen saniye
    done = pyqtSignal(list)        # geçiş zamanları (saniye)
    failed = pyqtSignal(str)

    def __init__(self, path, video_map, sensitivity):
        super().__init__()
        self.path = path
        self.video_map = video_map
        self.sensitivity = sensitivity
        self.proc = None
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()

    def run(self):
        # İkinci (boş) çıktı yalnızca ilerleme bilgisinin düzenli akması için
        graph = (f"[{self.video_map}]split[x][y];"
                 f"[x]scale=320:-2,select='gt(scene,{self.sensitivity:.2f})',showinfo[s];"
                 "[y]scale=32:-2[p]")
        cmd = [FFMPEG, "-hide_banner", "-nostats", "-progress", "pipe:1",
               "-i", self.path, "-filter_complex", graph,
               "-map", "[s]", "-fps_mode", "passthrough", "-f", "null", "-",
               "-map", "[p]", "-f", "null", "-"]
        times, tail = [], []
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace")
            if self.cancelled:
                self.proc.terminate()
            for line in self.proc.stdout:
                found = re.search(r"Parsed_showinfo.*pts_time:\s*([0-9.]+)", line)
                if found:
                    times.append(float(found.group(1)))
                elif line.startswith("out_time_us="):
                    value = line.split("=", 1)[1].strip()
                    if value.isdigit():
                        self.progress.emit(int(value) / 1e6)
                tail = (tail + [line])[-15:]
            self.proc.wait()
        except Exception as e:
            self.failed.emit(str(e))
            return
        if self.cancelled:
            return
        if self.proc.returncode == 0:
            self.done.emit(times)
        else:
            self.failed.emit("".join(tail))


def _scissors_icon():
    pm = QPixmap(22, 18)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setPen(QPen(QColor(0, 0, 0), 2))
    p.drawLine(7, 6, 20, 14)
    p.drawLine(7, 12, 20, 4)
    p.drawEllipse(1, 1, 6, 6)
    p.drawEllipse(1, 11, 6, 6)
    p.end()
    return QIcon(pm)


def _fmt_precise(seconds):
    seconds = max(0.0, float(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:05.2f}"


class FilmStrip(QWidget):
    CELLS = 7
    HALF = 3
    LABEL_H = 16

    wheel_moved = pyqtSignal(int)    # +1 = ileri, -1 = geri
    zoom_changed = pyqtSignal(int)   # +1 = daha ince adım, -1 = daha kaba
    time_picked = pyqtSignal(float)  # tıklanan karenin zamanı (saniye)

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._title = title
        self._center = 0.0
        self._step = 1.0
        self._duration = 0.0
        self.cache = {}  # ana pencerenin paylaşılan önbelleği: key -> QPixmap
        self.setFixedHeight(84)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(
            "Fare tekerleği: videoyu adım kadar ileri/geri oynat\n"
            "Ctrl + tekerlek: adım boyutunu değiştir\n"
            "Bir kareye tıkla: o ana git"
        )

    @staticmethod
    def key(t):
        return int(round(t * 1000))

    def set_view(self, center, step, duration):
        self._center, self._step, self._duration = center, step, duration
        self.update()

    def cell_times(self):
        return [self._center + (i - self.HALF) * self._step for i in range(self.CELLS)]

    def _valid(self, t):
        return 0.0 <= t <= self._duration + 1e-6

    def ordered_valid_times(self):
        """Ortadan dışarıya doğru, sadece videonun içinde kalan zamanlar."""
        times = self.cell_times()
        order = sorted(range(self.CELLS), key=lambda i: abs(i - self.HALF))
        return [times[i] for i in order if self._valid(times[i])]

    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if dy == 0:
            return
        if event.modifiers() & Qt.ControlModifier:
            self.zoom_changed.emit(1 if dy > 0 else -1)
        else:
            self.wheel_moved.emit(-1 if dy > 0 else 1)  # tekerlek aşağı = ileri
        event.accept()

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton or self.width() <= 0:
            return
        idx = int(event.pos().x() / (self.width() / self.CELLS))
        idx = max(0, min(self.CELLS - 1, idx))
        t = self.cell_times()[idx]
        if self._valid(t):
            self.time_picked.emit(t)

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(24, 24, 24))
        cell_w = w / self.CELLS
        img_h = h - self.LABEL_H
        times = self.cell_times()
        for i, t in enumerate(times):
            x = int(i * cell_w)
            rect = QRect(x + 1, 1, int(cell_w) - 2, img_h - 2)
            if self._valid(t):
                pm = self.cache.get(self.key(t))
                painter.fillRect(rect, QColor(38, 38, 38))
                if pm is not None and not pm.isNull():
                    scaled = pm.scaled(rect.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    painter.drawPixmap(
                        rect.x() + (rect.width() - scaled.width()) // 2,
                        rect.y() + (rect.height() - scaled.height()) // 2,
                        scaled,
                    )
                else:
                    painter.setPen(QColor(110, 110, 110))
                    painter.drawText(rect, Qt.AlignCenter, "…")
                painter.setPen(QColor(255, 255, 255) if i == self.HALF else QColor(160, 160, 160))
                label = _fmt_precise(t) if self._step < 1 else fmt_time_hms(t)
                painter.drawText(QRect(x, img_h, int(cell_w), self.LABEL_H),
                                 Qt.AlignCenter, label)
            else:
                painter.fillRect(rect, QColor(16, 16, 16))

        # merkez (tutamacın bulunduğu) kareyi vurgula
        cx = int(self.HALF * cell_w)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(win98.NAVY_END, 2))
        painter.drawRect(QRect(cx + 1, 1, int(cell_w) - 2, img_h - 2))

        # başlık (sol üst)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 170))
        painter.drawRect(QRect(2, 2, 74, 16))
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(QRect(2, 2, 74, 16), Qt.AlignCenter, self._title)
        painter.end()


class ThumbWorker(QThread):
    """Verilen anların küçük resimlerini ffmpeg ile tek tek çıkarır. Her küçük
    resim için '-ss' girdiden ÖNCE verilir (anahtar kareye hızlı atlama), bu
    yüzden uzun filmlerde de hızlıdır. Yeni istek gelince iptal edilir."""
    thumb_ready = pyqtSignal(int, float, bytes)  # strip_id, time, jpeg bytes

    def __init__(self, path, jobs, max_t):
        super().__init__()
        self.path = path
        self.jobs = jobs          # [(strip_id, time_seconds), ...]
        self.max_t = max_t
        self._cancelled = False
        self.proc = None

    def cancel(self):
        self._cancelled = True
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def run(self):
        for strip_id, t in self.jobs:
            if self._cancelled:
                return
            req = max(0.0, min(t, self.max_t))
            cmd = [
                FFMPEG, "-v", "error", "-ss", f"{req:.3f}", "-i", self.path,
                "-frames:v", "1", "-an", "-sn",
                "-vf", "scale=192:-2,format=yuvj420p",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "-",
            ]
            try:
                self.proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                )
                data, _ = self.proc.communicate(timeout=20)
            except Exception:
                try:
                    if self.proc:
                        self.proc.kill()
                except Exception:
                    pass
                continue
            if self._cancelled:
                return
            if data:
                self.thumb_ready.emit(strip_id, t, data)


# --------------------------------------------------------------------------- #
#  Arka planda ffmpeg çalıştıran thread (video_studio.py)
# --------------------------------------------------------------------------- #
class FullscreenControls(QWidget):
    """Tam ekranda fare ekranın alt kenarına gelince beliren, uzaklaşınca
    kaybolan kontrol çubuğu (oynat/duraklat + ilerletme çubuğu + zaman).

    NEDEN ayrı bir üst düzey pencere? mpv, video_frame'in NATIVE penceresine
    çizim yapıyor; sıradan bir child widget bunun ÜZERİNDE görünemez. Bu
    yüzden bağımsız, çerçevesiz, her zaman üstte duran bir 'Tool' penceresi
    kullanıyoruz ve ekranın altına kendimiz konumlandırıyoruz."""

    HEIGHT = 64

    def __init__(self, owner, seek_range):
        super().__init__(owner, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self._owner = owner
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.ArrowCursor)
        self.setAutoFillBackground(True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(12)

        self.play_btn = win98.PlayButton()
        layout.addWidget(self.play_btn)

        self.seek_slider = ClickableSlider(Qt.Horizontal)
        self.seek_slider.setRange(0, seek_range)
        self.seek_slider.setMinimumHeight(22)
        self.seek_slider.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(self.seek_slider, 1)

        self.time_label = QLabel("00:00 / 00:00")
        layout.addWidget(self.time_label)

    def update_state(self, slider_value, time_text, paused):
        self.seek_slider.blockSignals(True)
        self.seek_slider.setValue(slider_value)
        self.seek_slider.blockSignals(False)
        self.time_label.setText(time_text)
        self.play_btn.setText("▶" if paused else "⏸")

    def show_at_bottom(self, screen_rect):
        self.setGeometry(screen_rect.x(), screen_rect.bottom() - self.HEIGHT + 1,
                         screen_rect.width(), self.HEIGHT)
        if not self.isVisible():
            self.show()
            self.raise_()

    def keyPressEvent(self, event):
        # Bu pencereye tıklanınca klavye odağı buraya geçebilir; ileri/geri
        # sarma, boşluk, Esc gibi tuşlar yine ana pencerede çalışsın.
        self._owner.keyPressEvent(event)


BITMAP_SUBS = ("hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub",
               "dvb_subtitle", "dvbsub", "xsub")


def _ass_seconds(text):
    h, m, sec = text.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


def _ass_time(seconds):
    cs = int(round(seconds * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _prepare_burn_ass(source, stream, folder, segments, delay, scale, pos, aspect):
    """Altyazıyı videoya gömülecek "burn.ass" dosyasına çevirir: gecikme,
    boyut ve konum ayarı uygulanır, zamanlar kesilen parçalara göre kaydırılır.
    stream None ise source harici altyazı dosyasıdır. Gömülecek satır
    kalmazsa False döner."""
    plain = False  # SRT/VTT gibi stilsiz kaynak mı?
    if stream is None:
        plain = not source.lower().endswith((".ass", ".ssa"))
        with open(source, "rb") as f:
            raw = f.read()
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1254", errors="replace")  # Türkçe Windows
        source = os.path.join(folder, "input" + os.path.splitext(source)[1])
        with open(source, "w", encoding="utf-8") as f:
            f.write(text)
        maps = []
    else:
        maps = ["-map", f"0:{stream[0]}"]
        plain = stream[1] not in ("ass", "ssa")
    converted = os.path.join(folder, "full.ass")
    result = subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-i", source, *maps, converted],
        capture_output=True, creationflags=NO_WINDOW)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-800:])

    # Her parçanın çıktıdaki başlangıcı: kendisinden öncekilerin toplamı
    parts, offset = [], 0.0
    for start, end in segments or [(0.0, float("inf"))]:
        parts.append((start, end, offset))
        offset += end - start

    factor = scale / 100.0
    if plain:
        factor *= min(1.0, aspect / (16 / 9)) ** 0.5  # dikey videoda taşmasın
    lines, events, height = [], 0, 288.0
    with open(converted, encoding="utf-8-sig") as f:
        for line in f.read().splitlines():
            if line.startswith("PlayResX:") and plain:
                line = f"PlayResX: {max(1, round(288 * aspect))}"
            elif line.startswith("PlayResY:"):
                height = float(line.split(":")[1])
            elif line.startswith("Style:"):
                fields = line.split(",")
                fields[2] = f"{float(fields[2]) * factor:.1f}"
                if pos != 100:
                    fields[-2] = str(int(int(fields[-2]) + (100 - pos) / 100 * height))
                line = ",".join(fields)
            elif line.startswith("Dialogue:"):
                layer, begin, finish, rest = line.split(",", 3)
                begin, finish = _ass_seconds(begin) + delay, _ass_seconds(finish) + delay
                for start, end, offset in parts:
                    a, b = max(begin, start), min(finish, end)
                    if b - a >= 0.01:
                        lines.append(f"{layer},{_ass_time(offset + a - start)},"
                                     f"{_ass_time(offset + b - start)},{rest}")
                        events += 1
                continue
            lines.append(line)
    with open(os.path.join(folder, "burn.ass"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return events > 0


def _numbered_path(stem, ext):
    """stem-1.ext, stem-2.ext... içinden ilk boş olanı (üstüne yazılmasın)."""
    n = 1
    while os.path.exists(f"{stem}-{n}{ext}"):
        n += 1
    return f"{stem}-{n}{ext}"


class LosslessWorker(QThread):
    progress = pyqtSignal(int)
    finished_ok = pyqtSignal(bool, float, bool)  # kare hassas, fazla sn, hatasız
    finished_err = pyqtSignal(str)

    def __init__(self, *args):
        super().__init__()
        self.job = LosslessCut(*args, progress=self.progress.emit)

    def run(self):
        try:
            self.finished_ok.emit(*self.job.run())
        except Cancelled:
            pass
        except Exception as e:
            self.finished_err.emit(str(e))

    def cancel(self):
        self.job.cancel()


class ExportWorker(QThread):
    finished_ok = pyqtSignal(str)
    finished_err = pyqtSignal(str)

    def __init__(self, cmd, output_path, cwd=None):
        super().__init__()
        self.cmd = cmd
        self.cwd = cwd  # gömülecek altyazı bu klasörden okunur
        self.output_path = output_path
        self.process = None

    def run(self):
        try:
            self.process = subprocess.Popen(
                self.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=self.cwd,
                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
            )
            out, _ = self.process.communicate()
            if self.process.returncode == 0:
                self.finished_ok.emit(self.output_path)
            else:
                self.finished_err.emit(out[-2000:] if out else "Bilinmeyen ffmpeg hatası")
        except FileNotFoundError:
            self.finished_err.emit(
                "ffmpeg bulunamadı. ffmpeg.exe / ffprobe.exe programı, bu uygulamayla "
                "aynı klasörde olmalı ya da sistem PATH'inde tanımlı olmalı."
            )
        except Exception as e:
            self.finished_err.emit(str(e))

    def cancel(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()


# --------------------------------------------------------------------------- #
#  Arka planda Shazam ile şarkı tanıyıp dosyayı yeniden adlandıran thread
#  (music_renamer.py'nin tanıma/adlandırma çekirdeği). UI donmasın diye
#  QThread üzerinde çalışır. Tanınamazsa ya da bir hata oluşursa dosyaya
#  KESİNLİKLE dokunmaz.
# --------------------------------------------------------------------------- #
class MusicIDWorker(QThread):
    finished_ok = pyqtSignal(str, str, str)     # new_path, artist, title
    finished_not_found = pyqtSignal()
    finished_err = pyqtSignal(str)

    def __init__(self, path, seek_to, seconds=MUSIC_ID_READ_SECONDS, do_rename=False):
        super().__init__()
        self.path = path
        self.seek_to = seek_to
        self.seconds = seconds
        self.do_rename = do_rename

    def run(self):
        wav_path = None
        try:
            import numpy as np  # lazy import (açılışı yavaşlatmasın)
            audio = self._extract_audio(self.path, self.seek_to, self.seconds)

            vol = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
            if vol < MUSIC_ID_SILENCE_THRESH:
                self.finished_not_found.emit()
                return

            wav_path = os.path.join(tempfile.gettempdir(), "_uhf_musicid.wav")
            self._save_wav(audio, wav_path)

            result = asyncio.run(self._shazam_recognize(wav_path))
            if not result:
                self.finished_not_found.emit()
                return

            artist, title = result["artist"], result["title"]
            if self.do_rename:
                new_path = self._rename_file(self.path, artist, title)
            else:
                new_path = self.path
            self.finished_ok.emit(new_path, artist, title)

        except Exception as e:
            # Herhangi bir hata (ffmpeg okuyamadı, Shazam'a ulaşılamadı,
            # dosya yeniden adlandırılamadı - ör. başka bir program dosyayı
            # kilitliyor - vb.) durumunda dosya olduğu gibi bırakılır.
            self.finished_err.emit(str(e))
        finally:
            if wav_path and os.path.exists(wav_path):
                try:
                    os.remove(wav_path)
                except Exception:
                    pass

    @staticmethod
    def _extract_audio(path, seek_to, seconds):
        import numpy as np  # lazy import
        cmd = [
            FFMPEG, "-v", "quiet",
            "-ss", str(seek_to), "-t", str(seconds),
            "-i", path,
            "-ac", "2", "-ar", str(MUSIC_ID_SAMPLE_RATE),
            "-f", "f32le", "-",
        ]
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NO_WINDOW,
        )
        if not result.stdout:
            raise RuntimeError(
                "Ses okunamadı: " + result.stderr.decode(errors="replace")[:200]
            )
        audio = np.frombuffer(result.stdout, dtype="float32")
        if len(audio) % 2 != 0:
            audio = audio[:-1]
        return audio.reshape(-1, 2)

    @staticmethod
    def _save_wav(audio, path):
        import numpy as np  # lazy import
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).flatten()
        with wave.open(path, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(MUSIC_ID_SAMPLE_RATE)
            wf.writeframes(pcm.tobytes())

    @staticmethod
    async def _shazam_recognize(wav_path):
        from shazamio import Shazam  # lazy import (ağır bağımlılıklar)
        shazam = Shazam()
        result = await shazam.recognize(wav_path)
        track = result.get("track")
        if track:
            return {
                "title": track.get("title", "Unknown"),
                "artist": track.get("subtitle", "Unknown Artist"),
            }
        return None

    @staticmethod
    def _rename_file(old_path, artist, title):
        directory, base = os.path.split(old_path)
        ext = os.path.splitext(base)[1]
        safe = re.sub(r'[\\/*?:"<>|]', "", f"{artist} - {title}").strip()
        new_path = os.path.join(directory, safe + ext)
        if os.path.abspath(new_path) == os.path.abspath(old_path):
            return old_path
        counter = 1
        while os.path.exists(new_path):
            new_path = os.path.join(directory, f"{safe} ({counter}){ext}")
            counter += 1
        os.rename(old_path, new_path)
        return new_path


# --------------------------------------------------------------------------- #
#  Ana pencere: UHF-Player oynatma özellikleri + döndür/kırp/dışa aktar
# --------------------------------------------------------------------------- #
class VideoStudioPlayer(LiveStreamMixin, CompareModeMixin, QMainWindow):
    fullscreen_toggle_requested = pyqtSignal()
    LS_FFMPEG = FFMPEG        # ● kayıt için ffmpeg yolu (live_stream.py)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("UHF")
        # Native (Windows'un kendi) başlık çubuğunu tamamen kaldırıyoruz;
        # pencereyi taşıma/yeniden boyutlandırma artık nativeEvent() içinde
        # ELLE yönetiliyor (bkz. aşağıdaki nativeEvent metodu).
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowMinimizeButtonHint)
        self.setWindowIcon(QIcon(resource_path("icon.ico")))
        self.resize(1100, 780)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self._audio_sync_win = None
        self.current_path = None
        self.native_w = None
        self.native_h = None
        self._last_tracks = []
        self.is_seeking = False
        self.sub_scale = 100
        self.sub_pos = 100
        self.worker = None
        self.progress = None
        self._pending_open_path = None
        self._export_filters = None
        self._export_output_path = None
        self._export_used_hw = False
        self._export_cancelled = False
        self._export_preserve_interlace = False
        self._export_field_order = None
        self._music_id_worker = None
        self._asr_worker = None      # 🎙 sesten altyazı işçisi
        self._tr_worker = None       # 🌐 canlı çeviri işçisi
        self._sync_worker = None     # 🔄 altyazı senkron işçisi
        self._forced_worker = None   # ⚑ normal altyazıdan forced üretme işçisi
        self._dropped_srt = None     # son sürüklenip bırakılan (kullanıcının) altyazı dosyası
        self._sync_after_asr = False # referans yoksa: Whisper bitince senkronu başlat
        self._live_zombies = []      # bitmesi beklenen eski işçiler (GC'den korumak için)
        self._live_sub_loaded = False
        self._tr_model_label = ""

        # Trim film şeridi: küçük resim önbelleği + arka plan işçileri
        self._thumb_cache = {}
        self._thumb_workers = []
        self._film_step_idx = 0  # FILM_STEPS içindeki varsayılan: 1 kare
        self._film_timer = QTimer(self)
        self._film_timer.setSingleShot(True)
        self._film_timer.setInterval(150)
        self._film_timer.timeout.connect(self._refresh_filmstrips)

        # Tam ekranda hareketsiz kalan fare imlecini gizleme (bkz.
        # _update_cursor_autohide / _cursor_autohide_tick).
        self._cursor_hidden = False
        self._cursor_idle_ticks = 0
        self._cursor_last_pos = None
        self._cursor_idle_timer = QTimer(self)
        self._cursor_idle_timer.setInterval(100)
        self._cursor_idle_timer.timeout.connect(self._cursor_autohide_tick)

        self._ls_init_state()
        self._cmp_init_state()
        self._build_ui()
        self.fs_controls = FullscreenControls(self, self.SEEK_RANGE)
        self._connect_signals()
        self._disable_child_focus()
        self._fit_buttons()

        self.player = None
        self.timer = None
        # mpv'yi HEMEN burada değil, pencere gerçekten ekrana çıktıktan
        # (show() çağrıldıktan) SONRA kuruyoruz. Aksi halde video_frame'in
        # winId()'si henüz "gerçek" hale gelmeden yakalanmış olur; Qt
        # pencereyi ilk gösterirken native pencereyi yeniden oluşturabilir
        # ve mpv geçersiz kalmış eski bir HWND'ye render etmeye çalışır -
        # bunun sonucu tam olarak "ses var, görüntü simsiyah" hatasıdır.
        QTimer.singleShot(50, self._init_player)

    def _init_player(self):
        wid = str(int(self.video_frame.winId()))
        self.player = mpv.MPV(
            wid=wid,
            input_default_bindings=False,
            input_vo_keyboard=False,
            osc=False,
            keep_open=True,
            hwdec="no",
            vo="gpu",
            # KRİTİK (Windows): mpv varsayılan olarak D3D11'de "flip-model"
            # sunum kullanıyor. Bu üst düzey pencerelerde sorunsuz çalışır
            # ama bir Qt widget'ının İÇİNE gömülü (child HWND) bir pencerede
            # DWM çoğu zaman görüntüyü doğru bileştiremiyor - mpv'nin kendi
            # logu "başarıyla çizdim" dese bile ekranda hiçbir şey görünmez.
            # Klasik "blt-model" sunuma zorlamak bunu çözer.
            d3d11_flip="no",
        )
        self.player.volume = self.volume_slider.value()

        self.fullscreen_toggle_requested.connect(self.toggle_fullscreen)
        self.player.on_key_press("MBTN_LEFT_DBL")(self.fullscreen_toggle_requested.emit)

        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._update_ui)
        self.timer.start()

        self.crop_overlay.set_active(False)
        self.setFocus()

        # Eğer kullanıcı mpv hazır olmadan bir dosya seçtiyse (çok kısa bir
        # pencere), bekleyen açma isteğini şimdi işleme al.
        if getattr(self, "_pending_open_path", None):
            path, self._pending_open_path = self._pending_open_path, None
            self.open_file(path)

    # ------------------------------------------------------------------ UI
    def _build_menu(self):
        """Seyrek kullanılan her şey menüde; araç çubuğunda yalnızca sık işler."""
        bar = QMenuBar()
        bar.setNativeMenuBar(False)
        bar.setFocusPolicy(Qt.NoFocus)

        def act(menu, text, tip="", shortcut=None, checkable=False):
            # menu=None: menüde görünmez ama eylem (kısayol/durum) çalışmaya devam eder
            a = QAction(text, self)
            a.setCheckable(checkable)
            a.setToolTip(tip or text)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
                self.addAction(a)   # menü gizliyken (tam ekran) de çalışsın
            if menu is not None:
                menu.addAction(a)
            return a

        m_file = bar.addMenu("&Dosya")
        m_view = bar.addMenu("&Görünüm")
        m_tools = bar.addMenu("&Araçlar")
        for m in (m_file, m_view, m_tools):
            m.setToolTipsVisible(True)

        self.act_open = act(m_file, "Video aç…", shortcut="Ctrl+O")
        # Menüden kaldırıldı (arayüzde düğmesi var); Ctrl+L / Ctrl+S kısayolları çalışır
        self.act_url = act(None, "Canlı yayın linki aç…", shortcut="Ctrl+L")
        self.screenshot_btn = act(None, "Ekran görüntüsü al",
                                  "Masaüstüne kaydedilir", shortcut="Ctrl+S")
        m_file.addSeparator()
        self.act_quit = act(m_file, "Çıkış")

        self.btn_ar_43 = act(m_view, "4:3 oranı",
                             "Videoyu 4:3 yap (tekrar seçince orijinale döner)", checkable=True)
        self.btn_ar_169 = act(m_view, "16:9 oranı",
                              "Videoyu 16:9 yap (tekrar seçince orijinale döner)", checkable=True)
        m_view.addSeparator()
        # Menüden kaldırıldı: arayüzdeki karşılaştırma düğmesi bu eylemle senkron çalışır
        self.btn_cmp = act(None, "Karşılaştırma modu",
                           "İki videoyu aynı karede karşılaştır; Tab ile 1 ↔ 2 geçiş",
                           checkable=True)
        self.btn_pin = act(m_view, "Her zaman üstte", checkable=True)
        # Tam ekran menüden kaldırıldı: videoya çift tık / Esc ile çalışmaya devam eder
        self.act_fullscreen = act(None, "Tam ekran (videoya çift tık)")

        # Menüden kaldırıldı: arayüzde kendi düğmeleri var
        self.music_id_btn = act(None, "Şarkıyı tanı (Shazam)",
                                "Tanınamazsa dosyaya hiç dokunulmaz.")
        self.chk_auto_rename = act(
            m_tools, "Tanınınca dosyayı yeniden adlandır",
            "İşaretli değilse sadece sonucu gösterir, dosyaya dokunmaz", checkable=True)
        m_tools.addSeparator()
        self.act_forced = act(
            m_tools, "Altyazıyı forced yap…",
            "Normal (tam) bir altyazıdan, filmde dublajsız kalan yabancı dil konuşmalarına ait\n"
            "satırları ayıklar -> <altyazı>.forced.srt. Altyazı filmle senkron olmalıdır.")
        self.act_audio_sync = act(
            None, "Sesi altyazıya göre hizala…",
            "Senkronu bozuk ses dosyasını, uyumlu altyazıyı ölçü alarak videoya oturtur")
        self.model_btn = act(
            m_tools, "Model ayarları…",
            "Whisper modellerini indir/seç, TranslateGemma boyutunu (4B/12B/27B) seç")
        return bar

    @staticmethod
    def _symmetric_row(left, center, right):
        """Üç bölmeli satır: yan bölmeler eşit genişlikte, orta bölme tam ortada."""
        boxes = []
        for items, align in ((left, "left"), (right, "right")):
            box = QWidget()
            lay = QHBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(win98.GAP)
            if align == "right":
                lay.addStretch(1)
            for w in items:
                lay.addWidget(w)
            if align == "left":
                lay.addStretch(1)
            boxes.append(box)
        side = max(b.sizeHint().width() for b in boxes)
        for b in boxes:
            b.setMinimumWidth(side)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(win98.GAP)
        row.addWidget(boxes[0], 1)
        for w in center:
            row.addWidget(w)
        row.addWidget(boxes[1], 1)
        return row

    def _build_ui(self):
        self.central_widget = CentralWidget(self)
        self.setCentralWidget(self.central_widget)
        main_layout = QVBoxLayout(self.central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(2)
        self.main_layout = main_layout

        # ---- başlık çubuğu + menü ----
        self.top_bar_widget = win98.TitleBar(self)
        self.btn_min = self.top_bar_widget.btn_min
        self.btn_max = self.top_bar_widget.btn_max
        self.btn_close = self.top_bar_widget.btn_close
        self.top_bar_widget.doubleClicked.connect(self._toggle_maximize)
        main_layout.addWidget(self.top_bar_widget)
        self.menu_bar = self._build_menu()
        main_layout.addWidget(self.menu_bar)

        # ---- video alanı: mpv + kırpma katmanı aynı hücrede üst üste ----
        self.video_frame = VideoFrame()
        # NOT: bu widget'a KASITLI olarak stylesheet/arka plan rengi VERİLMİYOR.
        # Nedeni VideoFrame.__init__ içindeki yorumda açıklanıyor.
        self.video_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # ⇄ Karşılaştırma modundaki 2. video için ikinci mpv penceresi: video_frame'in
        # TAM ÜZERİNE biner, mod kapalıyken gizlidir.
        self.video_frame2 = VideoFrame()
        self.video_frame2.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video_frame2.hide()

        self.crop_overlay = CropOverlay()

        # ---- "sinyal yok" logosu: video açılana kadar ortada duran, eski
        # televizyonların UHF kanal arama ekranını andıran kırmızı piksel
        # yazı. video_frame NATIVE bir pencere olduğu için (mpv buraya
        # gömülüyor), sıradan bir QLabel bunun ÜZERİNDE hiç görünmez -
        # CropOverlay'de olduğu gibi bunu da native yapıp raise_() ile üste
        # çıkarmamız gerekiyor.
        self.idle_logo = IdleSignalWidget()

        video_area = QGridLayout()
        video_area.setContentsMargins(0, 0, 0, 0)
        video_area.addWidget(self.video_frame, 0, 0)
        video_area.addWidget(self.video_frame2, 0, 0)
        video_area.addWidget(self.crop_overlay, 0, 0)
        video_area.addWidget(self.idle_logo, 0, 0)
        video_container = QWidget()
        video_container.setLayout(video_area)
        # çökük (sunken) video çerçevesi
        self.video_border = QFrame()
        self.video_border.setFrameStyle(QFrame.Panel | QFrame.Sunken)
        self.video_border.setLineWidth(2)
        border_layout = QVBoxLayout(self.video_border)
        border_layout.setContentsMargins(0, 0, 0, 0)
        border_layout.addWidget(video_container)
        main_layout.addWidget(self.video_border, 1)
        self._cmp_build_ui(video_container, main_layout)   # ⇄ 1 | 2 yuva paneli
        video_container.setCursor(Qt.ArrowCursor)
        self.idle_logo.raise_()

        self.lbl_dim = QLabel(video_container)
        self.lbl_dim.setStyleSheet(
            "background: #ffffe1; color: black; padding: 3px 6px;"
            "border: 1px solid black;"
        )
        self.lbl_dim.move(10, 10)
        self.lbl_dim.hide()

        # ---- oynatma kontrolleri (tam ekranda gizlenir) ----
        self.controls_panel = QWidget()
        controls_panel_layout = QVBoxLayout(self.controls_panel)
        controls_panel_layout.setContentsMargins(6, 4, 6, 2)
        controls_panel_layout.setSpacing(6)

        seek_layout = QHBoxLayout()
        self.seek_slider = ClickableSlider(Qt.Horizontal)
        self.seek_slider.setRange(0, self.SEEK_RANGE)
        self.seek_slider.setMinimumHeight(22)  # tıklaması/tutması daha kolay
        self.lbl_pos = QLabel("00:00")
        self.time_label = QLabel("00:00")     # sağ: toplam süre / kesme bitişi
        for lbl in (self.lbl_pos, self.time_label):
            lbl.setFrameStyle(QFrame.Panel | QFrame.Sunken)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setFixedSize(60, 20)

        # ---- kesme (trim) çubuğu: kesme modunda zaman çizgisinin
        # YERİNE görünür (aynı hücrede) - kırmızı zemin, yeşil parçalar;
        # tıklayıp sürüklerken video o
        # ana canlı olarak atlar (seek_moved sinyali).
        self.trim_bar = CutBar()
        self.trim_bar.hide()
        seek_stack = QGridLayout()
        seek_stack.setContentsMargins(0, 0, 0, 0)
        seek_stack.addWidget(self.seek_slider, 0, 0)
        seek_stack.addWidget(self.trim_bar, 0, 0)
        seek_stack_widget = QWidget()
        seek_stack_widget.setLayout(seek_stack)

        seek_layout.addWidget(self.lbl_pos)
        seek_layout.addWidget(seek_stack_widget, 1)
        seek_layout.addWidget(self.time_label)
        controls_panel_layout.addLayout(seek_layout)

        # ---- sahne küpleri: zaman çizgisinin hemen altında ----
        self.scene_lane = SceneLane()
        scene_layout = QHBoxLayout()
        scene_layout.setContentsMargins(0, 0, 0, 0)
        scene_layout.setSpacing(seek_layout.spacing())
        scene_layout.addSpacing(self.lbl_pos.width())
        scene_layout.addWidget(self.scene_lane, 1)
        scene_layout.addSpacing(self.time_label.width())
        self.scene_row = QWidget()
        self.scene_row.setLayout(scene_layout)
        self.scene_row.hide()
        controls_panel_layout.addWidget(self.scene_row)

        # ---- kesme modu düğmeleri: makas + sil ----
        self.btn_cut = win98.icon_button(
            _scissors_icon(), "Makas: ilk basışta işaret koyar, ikincide parçayı seçer")
        self.btn_cut.setFixedWidth(52)
        self.btn_cut_delete = win98.button(
            "Sil", "Bekleyen işareti, yoksa bulunduğun yerdeki (ya da son) parçayı siler",
            width=52)
        self.btn_scenes = win98.button(
            "Sahne analizi", "Sahne geçişlerini otomatik bul", width=100)
        self.spin_scene = QDoubleSpinBox()
        self.spin_scene.setRange(0.01, 1.00)
        self.spin_scene.setSingleStep(0.01)
        self.spin_scene.setValue(0.10)
        self.spin_scene.setFixedWidth(58)
        self.spin_scene.setFocusPolicy(Qt.NoFocus)
        self.spin_scene.lineEdit().setFocusPolicy(Qt.NoFocus)
        self.spin_scene.setToolTip(
            "Hassasiyet: küçük değer daha çok sahne, büyük değer daha az sahne bulur")
        self.lbl_cut_info = QLabel("")
        cut_controls = QHBoxLayout()
        cut_controls.setContentsMargins(0, 0, 0, 0)
        cut_controls.addStretch(1)
        cut_controls.addWidget(self.btn_cut)
        cut_controls.addWidget(self.btn_cut_delete)
        cut_controls.addSpacing(12)
        cut_controls.addWidget(self.btn_scenes)
        cut_controls.addWidget(self.spin_scene)
        cut_controls.addSpacing(12)
        cut_controls.addWidget(self.lbl_cut_info)
        cut_controls.addStretch(1)
        self.trim_controls_row = QWidget()
        self.trim_controls_row.setLayout(cut_controls)
        self.trim_controls_row.hide()
        controls_panel_layout.addWidget(self.trim_controls_row)

        # ---- film şeridi: oynatma konumunun çevresindeki kareler ----
        self.filmstrip_row = FilmStrip("1 kare")
        self.filmstrip_row.CELLS, self.filmstrip_row.HALF = 9, 4
        self.filmstrip_row.cache = self._thumb_cache
        self.filmstrip_row.hide()
        controls_panel_layout.addWidget(self.filmstrip_row)

        # ---- 1. satır: [aç/kayıt]   [geri  oynat  ileri]   [ses, düzenle] ----
        self.btn_screenshot = win98.icon_button(
            win98.camera_icon(), "Ekran görüntüsü al (Ctrl+S)\nMasaüstüne kaydedilir")
        self.btn_screenshot.setFixedWidth(52)
        left_box = QHBoxLayout()
        self._ls_build_top_buttons(left_box)   # Link + Kayıt + saat kutusu
        left_items = [w for w in (self.btn_screenshot, self.btn_url, self.btn_dl,
                                  self.btn_rec, self.edt_rec_time) if w is not None]

        self.btn_shazam = win98.icon_button(
            win98.clef_icon(), "Şarkıyı tanı (Shazam)\nOynatılan andaki müziği tanır.")
        self.play_btn = win98.PlayButton()
        self.btn_compare = win98.icon_button(
            win98.compare_icon(),
            "Karşılaştırma modu\nİki videoyu aynı karede karşılaştır; Tab ile 1 ↔ 2 geçiş",
            checkable=True)

        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.setFixedWidth(96)
        self.volume_slider.setToolTip("Ses (fare tekerleği)")

        self.btn_mono_l = win98.button("L", width=25, checkable=True)
        self.btn_mono_r = win98.button("R", width=25, checkable=True)
        self.btn_mono_l.setToolTip(
            "Sol Kanalı Mono Yap\n"
            "Sağ kanalda sorun varsa (parazit/sessiz), her iki hoparlörden "
            "de SOL kanalın sesini dinlemenizi sağlar."
        )
        self.btn_mono_r.setToolTip(
            "Sağ Kanalı Mono Yap\n"
            "Sol kanalda sorun varsa (parazit/sessiz), her iki hoparlörden "
            "de SAĞ kanalın sesini dinlemenizi sağlar."
        )
        self.btn_edit = win98.button(
            "Düzenle", "Döndür / kırp / kes / dışa aktar araçlarını göster", checkable=True)

        controls_panel_layout.addLayout(self._symmetric_row(
            left_items,
            [self.btn_shazam, self.play_btn, self.btn_compare],
            [self.btn_mono_l, self.btn_mono_r, self.volume_slider, self.btn_edit]))

        # ---- 2. satır: [ses izi | altyazı izi | ayar] ‖ [Altyazı | Çevir | Senkron (üst üste)] ----
        tracks_layout = QHBoxLayout()
        tracks_layout.setSpacing(win98.GAP)
        halves = []
        for _ in range(2):
            box = QWidget()
            lay = QHBoxLayout(box)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(win98.GAP)
            box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            box.setMinimumWidth(330)
            halves.append((box, lay))
        self.audio_combo = QComboBox()
        self.audio_combo.setPlaceholderText("Ses")
        self.audio_combo.setToolTip("Ses Kanalı")
        self.subtitle_combo = QComboBox()
        self.subtitle_combo.setPlaceholderText("Altyazı yok")
        self.subtitle_combo.setToolTip("Altyazı")
        for combo in (self.audio_combo, self.subtitle_combo):
            combo.setFixedHeight(win98.BTN_H - 2)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            halves[0][1].addWidget(combo, 1)
        self.subtitle_settings_btn = win98.button("Ayar", "Altyazı Ayarları", width=52)
        halves[0][1].addWidget(self.subtitle_settings_btn)

        # Etkinken basılı görünür ve ilerlemeyi gösterir; tekrar basmak iptal eder.
        self.asr_btn = QPushButton(self.LIVE_IDLE_ASR)
        self.asr_btn.setToolTip(
            "Sesi altyazıya çevir (Whisper)\n"
            "Önce konuşulan dili seçersiniz; yalnızca o dil yazılır, diğer kısımlar boş kalır.\n"
            "Film.ai.<dil>.srt olarak videonun yanına kaydedilir.\n"
            "Dosya zaten varsa yeniden üretilmez, sadece yüklenir.\n"
            "Çalışırken tekrar basarsanız İPTAL eder."
        )
        self.tr_btn = QPushButton(self.LIVE_IDLE_TR)
        self.tr_btn.setToolTip(
            "Altyazıyı seçtiğiniz dile çevir (Ollama + TranslateGemma)\n"
            "Kaynak dil kendiliğinden bulunur; favori dillerden (Türkçe/İngilizce) ya da tüm diller listesinden seçersiniz.\n"
            "Model boyutu (4B/12B/27B) Araçlar > Model ayarları penceresinden seçilir. Ollama açık olmalı.\n"
            "Tüm altyazı çevrilir, bitince film.ai.<dil>.srt olarak kaydedilip yüklenir.\n"
            "Çalışırken tekrar basarsanız İPTAL eder."
        )
        self.sync_btn = QPushButton(self.LIVE_IDLE_SYNC)
        self.sync_btn.setToolTip(
            "Sürüklediğiniz altyazıyı filme göre senkronla\n"
            "Filmin sesinden çıkarılan altyazı (Whisper) referans alınır; sizin altyazınızın\n"
            "metni korunur, yalnızca zamanları filme uydurulur (kayma, kare hızı farkı,\n"
            "kesinti/ek sahne). Referans yoksa önce filmin sesinden üretilir.\n"
            "Sonuç <altyazı>.synced.srt olarak kaydedilir; orijinal dosyaya dokunulmaz.\n"
            "Çalışırken tekrar basarsanız İPTAL eder."
        )
        self.audio_sync_btn = QPushButton(self.IDLE_AUDIO_SYNC)
        self.audio_sync_btn.setToolTip(
            "Sesi altyazıya göre hizala\n"
            "Senkronu bozuk ses (dublaj) dosyasını, uyumlu altyazıyı ölçü alarak videoya oturtur."
        )
        for b in (self.asr_btn, self.tr_btn):
            b.setCheckable(True)
            b.setFixedHeight(win98.BTN_H)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            halves[1][1].addWidget(b, 1)
        # iki senkron düğmesi üst üste: üstte altyazı, altta ses
        self.sync_btn.setCheckable(True)
        sync_column = QVBoxLayout()
        sync_column.setContentsMargins(0, 0, 0, 0)
        sync_column.setSpacing(2)
        for b in (self.sync_btn, self.audio_sync_btn):
            b.setFixedHeight(win98.BTN_H - 3)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            sync_column.addWidget(b)
        halves[1][1].addLayout(sync_column, 1)
        tracks_layout.addWidget(halves[0][0], 1)
        tracks_layout.addWidget(win98.separator())
        tracks_layout.addWidget(halves[1][0], 1)
        controls_panel_layout.addLayout(tracks_layout)
        controls_panel_layout.addSpacing(2)

        main_layout.addWidget(self.controls_panel)

        # ---- düzenleme paneli (Düzenle düğmesiyle açılır): ortalanmış tek satır ----
        self.chk_rotate = QCheckBox("Döndür:")
        self.chk_rotate.setToolTip("Videoyu Döndür")
        self.radio_cw = QRadioButton("90° sağa")
        self.radio_cw.setToolTip("Saat Yönünde 90°")
        self.radio_ccw = QRadioButton("90° sola")
        self.radio_ccw.setToolTip("Saat Yönü Tersine 90°")
        self.radio_180 = QRadioButton("180°")
        self.radio_180.setToolTip("180° (Tepetaklak)")
        self.radio_cw.setChecked(True)
        self.rotate_group = QButtonGroup(self)
        self.rotate_group.addButton(self.radio_cw)
        self.rotate_group.addButton(self.radio_ccw)
        self.rotate_group.addButton(self.radio_180)

        self.chk_crop = QCheckBox("Kırp")
        self.chk_crop.setToolTip("Kırpmayı Uygula")

        self.chk_trim = QCheckBox("Kes")
        self.chk_trim.setToolTip(
            "Kesme modu - makasla istediğin parçaları seç, "
            "dışa aktarınca tek videoda birleşsinler."
        )

        self.btn_export = win98.button("Dışa aktar", "Dışa Aktar")
        self.chk_burn = QCheckBox("Altyazıyı göm")
        self.chk_burn.setToolTip(
            "Seçili altyazıyı görüntünün üstüne kalıcı olarak yaz (Dışa aktar)")

        self.btn_lossless = win98.button(
            "Kayıpsız", "Seçili parçaları görüntüyü yeniden kodlamadan dışa aktar")
        export_buttons = QWidget()
        export_column = QVBoxLayout(export_buttons)
        export_column.setContentsMargins(0, 0, 0, 0)
        export_column.setSpacing(2)
        export_column.addWidget(self.btn_export)
        export_column.addWidget(self.btn_lossless)

        self.edit_panel = QFrame()
        self.edit_panel.setFrameStyle(QFrame.StyledPanel | QFrame.Sunken)
        edit_row = QHBoxLayout(self.edit_panel)
        edit_row.setContentsMargins(8, 4, 8, 4)
        edit_row.setSpacing(10)
        edit_row.addStretch(1)
        for w in (self.chk_rotate, self.radio_cw, self.radio_ccw, self.radio_180,
                  win98.separator(), self.chk_crop, self.chk_trim,
                  self.chk_burn,
                  win98.separator(), export_buttons):
            edit_row.addWidget(w)
        edit_row.addStretch(1)
        self.edit_panel.hide()
        edit_wrap = QVBoxLayout()
        self.edit_wrap = edit_wrap
        edit_wrap.setContentsMargins(6, 0, 6, 2)
        edit_wrap.addWidget(self.edit_panel)
        main_layout.addLayout(edit_wrap)

        # durum çubuğu: solda mesaj, sağda (yalnız kayıt sırasında) kayıt bilgisi
        self.status_bar = QWidget()
        status_row = QHBoxLayout(self.status_bar)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(2)
        self.status_label = QLabel("")
        self.status_label.setFrameStyle(QFrame.Panel | QFrame.Sunken)
        self.status_label.setMargin(2)
        self.status_label.setMinimumHeight(20)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label.setWordWrap(True)
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.lbl_rec)
        main_layout.addWidget(self.status_bar)

        # Kenar şeridindeki yeniden boyutlandırma imleci bu bölümlere miras
        # kalmasın diye hepsine açık ok imleci veriyoruz (çocuk widget'lar
        # - slider, düğme vb. - bunu miras alır; kendi imleci olanlar, ör.
        # TrimBar, kendi imlecini korur).
        for w in (self.menu_bar, self.controls_panel,
                  self.edit_panel, self.status_bar):
            w.setCursor(Qt.ArrowCursor)

        self._apply_content_margins()

    def _connect_signals(self):
        self.btn_screenshot.clicked.connect(self.take_screenshot)
        self.act_open.triggered.connect(self.open_dialog)
        self.act_url.triggered.connect(self.open_stream_dialog)
        self.act_quit.triggered.connect(self.close)
        self.act_fullscreen.triggered.connect(self.toggle_fullscreen)
        self.btn_shazam.clicked.connect(self.identify_and_rename_track)
        self.btn_compare.clicked.connect(self.btn_cmp.setChecked)
        self.btn_cmp.toggled.connect(self.btn_compare.setChecked)
        self.audio_sync_btn.clicked.connect(self.open_audio_sync)
        self.btn_edit.toggled.connect(self._on_edit_toggled)
        self._ls_connect_signals()
        self.btn_pin.toggled.connect(self._toggle_always_on_top)
        self.btn_cmp.toggled.connect(self._set_compare)
        self.btn_ar_43.toggled.connect(self._on_ar_43_toggled)
        self.btn_ar_169.toggled.connect(self._on_ar_169_toggled)
        self.btn_min.clicked.connect(self.showMinimized)
        self.btn_max.clicked.connect(self._toggle_maximize)
        self.btn_close.clicked.connect(self.close)
        self.play_btn.clicked.connect(self.toggle_play)
        self.screenshot_btn.triggered.connect(self.take_screenshot)
        self.music_id_btn.triggered.connect(self.identify_and_rename_track)
        self.btn_mono_l.toggled.connect(self._on_mono_l_toggled)
        self.btn_mono_r.toggled.connect(self._on_mono_r_toggled)
        self.volume_slider.valueChanged.connect(self.set_volume)
        self.seek_slider.sliderPressed.connect(self._seek_start)
        self.seek_slider.sliderMoved.connect(self._seek_moved)

        # Tam ekran alt kontrol çubuğu: aynı ilerletme işleyicilerini kullanır
        fsc = self.fs_controls
        fsc.play_btn.clicked.connect(self.toggle_play)
        fsc.play_btn.clicked.connect(self._sync_fs_controls)
        fsc.seek_slider.sliderPressed.connect(self._seek_start)
        fsc.seek_slider.sliderMoved.connect(self._seek_moved)
        fsc.seek_slider.sliderReleased.connect(self._seek_end)
        self.seek_slider.sliderReleased.connect(self._seek_end)
        self.audio_combo.currentIndexChanged.connect(self._on_audio_changed)
        self.subtitle_combo.currentIndexChanged.connect(self._on_subtitle_changed)
        self.subtitle_settings_btn.clicked.connect(self.open_subtitle_settings)
        self.asr_btn.clicked.connect(self.on_asr_clicked)
        self.tr_btn.clicked.connect(self.on_translate_clicked)
        self.sync_btn.clicked.connect(self.on_sync_clicked)
        self.model_btn.triggered.connect(self.open_model_settings)
        self.act_audio_sync.triggered.connect(self.open_audio_sync)
        self.act_forced.triggered.connect(self.on_forced_clicked)

        self.chk_rotate.stateChanged.connect(self._on_rotate_settings_changed)
        self.radio_cw.toggled.connect(self._on_rotate_settings_changed)
        self.radio_ccw.toggled.connect(self._on_rotate_settings_changed)
        self.radio_180.toggled.connect(self._on_rotate_settings_changed)
        self.chk_crop.stateChanged.connect(self._on_crop_toggle)
        self.chk_trim.stateChanged.connect(self._on_trim_toggle)
        self.trim_bar.seek_moved.connect(self._cut_seek_moved)
        self.trim_bar.seek_released.connect(self._cut_seek_released)
        self.btn_cut.clicked.connect(self._on_cut_clicked)
        self.btn_cut_delete.clicked.connect(self._on_cut_delete)
        self.btn_scenes.clicked.connect(self._on_scene_analyze)
        self.scene_lane.selection_changed.connect(self._on_scene_selection)
        self.scene_lane.jump.connect(self._scene_jump)
        self.scene_lane.dragging.connect(self._scene_dragging)
        self.scene_lane.drag_done.connect(self._scene_jump)
        self.filmstrip_row.wheel_moved.connect(self._film_wheel)
        self.filmstrip_row.zoom_changed.connect(self._film_zoom)
        self.filmstrip_row.time_picked.connect(self._film_pick)
        self.btn_export.clicked.connect(self.do_export)
        self.btn_lossless.clicked.connect(self.do_lossless_export)

        self.video_frame.resized.connect(self._update_video_rect)
        self.crop_overlay.changed.connect(self._update_dim_label)

    def _fit_buttons(self):
        """Sabit genişlikli düğmelerde yazı sığmazsa genişlet."""
        for b in (self.btn_screenshot, self.btn_url, self.btn_rec,
                  *([self.btn_dl] if self.btn_dl else []),
                  self.btn_edit, self.subtitle_settings_btn, self.btn_export,
                  self.btn_lossless):
            need = b.fontMetrics().horizontalAdvance(b.text()) + 14
            if need > b.width() or need > b.minimumWidth():
                b.setFixedWidth(max(b.minimumWidth(), need))

    def _disable_child_focus(self):
        """Ok tuşlarının HER ZAMAN pencereye (ileri/geri sarma) gitmesi için
        tüm kontrol widget'larının klavye odağını kapatıyoruz."""
        for w in (
            self.btn_screenshot, self.btn_min, self.btn_max, self.btn_close,
            self.btn_shazam, self.play_btn, self.btn_compare, self.btn_edit,
            self.btn_mono_l, self.btn_mono_r, self.volume_slider,
            self.seek_slider, self.audio_combo, self.subtitle_combo,
            self.subtitle_settings_btn, self.asr_btn, self.tr_btn, self.sync_btn,
            self.audio_sync_btn,
            self.chk_rotate, self.radio_cw,
            self.radio_ccw, self.radio_180, self.chk_crop, self.chk_trim,
            self.trim_bar, self.btn_cut, self.btn_cut_delete, self.btn_scenes,
            self.scene_lane, self.chk_burn, self.btn_export, self.btn_lossless,
        ):
            w.setFocusPolicy(Qt.NoFocus)

    def _on_edit_toggled(self, on):
        """Panel kapanınca gizli kalan döndür/kırp/kes ayarı da kapanır."""
        if not on:
            for chk in (self.chk_rotate, self.chk_crop, self.chk_trim):
                chk.setChecked(False)
        self.edit_panel.setVisible(on and not self.isFullScreen())

    # ------------------------------------------------------------- video açma
    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Video Seç", "", "Video Dosyaları (*.mp4 *.mov *.mkv *.avi *.m4v *.webm)"
        )
        if path:
            self.open_file(path)

    # ------------------------------------------------------------- tek örnek
    def activate_and_focus(self):
        """İkinci bir örnek (ör. dosya ilişkilendirmesiyle çift tıklanan
        yeni bir video) algılandığında çağrılır: pencere simge durumunda
        veya arka plandaysa geri getirip öne alır."""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def open_file(self, path):
        if not os.path.isfile(path):
            return
        # Canlı yayın kaydedilirken video bu pencereyi ELE GEÇİRMESİN:
        # ayrı bir pencerede aç, burada yayın ve kayıt olduğu gibi sürsün.
        if self._ls_divert_to_new_window([path], "Video"):
            return
        if self.player is None:
            # mpv henüz kurulmadı (çok nadir bir zamanlama durumu) - dosyayı
            # kaydedip mpv hazır olur olmaz otomatik açacağız.
            self._pending_open_path = path
            return
        self._cancel_live_workers()   # önceki filmin altyazı/çeviri işleri bitsin
        self._dropped_srt = None
        self._sync_after_asr = False
        self.current_path = path
        self._ls_clear_stream()   # ● artık eski canlı yayını kaydetmesin
        self.idle_logo.hide()
        self.native_w = self.native_h = None
        self.status_label.setText("")
        self.lbl_dim.hide()
        self._cancel_thumb_workers()
        self._thumb_cache.clear()
        self.chk_trim.setChecked(False)
        self.trim_bar.hide()
        self.trim_bar.reset()
        self._reset_scenes()
        self._update_cut_info()
        self.btn_mono_l.setChecked(False)
        self.btn_mono_r.setChecked(False)
        self._apply_audio_pan(None)
        self.btn_ar_43.setChecked(False)
        self.btn_ar_169.setChecked(False)

        try:
            self.player.command("loadfile", path, "replace")
            self.player.pause = False
            self.player.sid = False  # altyazı her açılışta varsayılan olarak KAPALI
        except Exception as e:
            print("Video açılamadı:", e)
            return

        # Taramalı (interlaced) kaynaklarda OYNATMA sırasında hareketli
        # alanlarda (ör. kayan yazı, kamera hareketi) "tarak/çizgi çizgi"
        # (combing) görüntüsü oluşur, çünkü mpv varsayılan olarak
        # deinterlace yapmıyor (hwdec="no" + vo="gpu" ile otomatik
        # devreye girmiyor). mpv'nin kendi deinterlace desteğini SADECE
        # kaynak gerçekten taramalıysa açıyoruz; progressive kaynaklarda
        # dokunulmuyor. Bu sadece OYNATMAYI etkiler - dışa aktarılan
        # dosya do_export()'ta kaynağın tarama tipini zaten kendi başına
        # koruyor/yönetiyor.
        try:
            self.player.deinterlace = self._get_source_field_order(path) is not None
        except Exception:
            pass

        self.play_btn.setText("⏸")
        self.setWindowTitle(f"UHF - {os.path.basename(path)}")
        self._refresh_live_buttons()

        self._apply_subtitle_live(self.sub_scale, self.sub_pos)
        self._apply_rotation_to_player()

        QTimer.singleShot(700, self._on_video_ready)
        self._cmp_on_main_opened(path)
        self.setFocus()

    def _on_video_ready(self):
        try:
            w, h = self.player.width, self.player.height
        except Exception:
            w = h = None
        if w and h:
            self.native_w, self.native_h = w, h
        self.populate_tracks()
        self._update_video_rect()
        self._cmp_sync_view()

    # ------------------------------------------------------------- sürükle bırak
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not urls:
            return
        path = urls[0].toLocalFile()
        if not path:
            return
        if path.lower().endswith(".srt"):
            if self.current_path:
                self.load_external_subtitle(path)
        elif self._cmp_handle_drop([u.toLocalFile() for u in urls
                                    if not u.toLocalFile().lower().endswith(".srt")]):
            pass
        else:
            self.open_file(path)

    def load_external_subtitle(self, path):
        try:
            self.player.sub_add(path, flags="select")
        except Exception as e:
            print("Altyazı eklenemedi:", e)
        self._dropped_srt = path          # 🔄 Senkronla bu dosyayı kullanır
        if SYNC is not None:
            self.status_label.setText(
                "Altyazı yüklendi. Filmle uyumsuzsa 'Senkronla' düğmesine basın.")
        QTimer.singleShot(500, self.populate_tracks)

    # ------------------------------------------------------------ oynatma
    def toggle_play(self):
        try:
            self.player.pause = not self.player.pause
            self.play_btn.setText("▶" if self.player.pause else "⏸")
        except Exception:
            pass
        self._cmp_mirror_pause()

    def take_screenshot(self):
        if not self.current_path:
            return
        desktop_dir = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
        if not desktop_dir:
            desktop_dir = os.path.expanduser("~")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = os.path.join(desktop_dir, f"ekran_goruntusu_{timestamp}.png")
        try:
            self.player.screenshot_to_file(filename, includes="subtitles")
        except Exception as e:
            print("Ekran görüntüsü alınamadı:", e)

    # ------------------------------------------------------- şarkı tanıma
    def identify_and_rename_track(self):
        """Şu an TIMELINE'DA NEREDEYSE (oynatma konumundan) ~10 saniyelik
        ses alıp Shazam ile tanımaya çalışır. "Otomatik yeniden adlandır"
        işaretliyse ve tanırsa dosyayı "Sanatçı - Şarkı" olarak yeniden
        adlandırır; işaretli değilse sadece sonucu gösterir, dosyaya
        dokunmaz. Tanıyamazsa veya bir hata olursa dosyaya HİÇ dokunmaz."""
        if not self.current_path:
            self.status_label.setText("Önce bir dosya açın.")
            return
        if self._music_id_worker is not None:
            return  # zaten devam eden bir tanıma var

        try:
            seek_to = self.player.time_pos or 0.0
        except Exception:
            seek_to = 0.0

        self.music_id_btn.setEnabled(False)
        self.btn_shazam.setEnabled(False)
        self.status_label.setText("Şarkı tanınıyor…")

        do_rename = self.chk_auto_rename.isChecked()
        self._music_id_worker = MusicIDWorker(self.current_path, seek_to, do_rename=do_rename)
        self._music_id_worker.finished_ok.connect(self._on_music_id_ok)
        self._music_id_worker.finished_not_found.connect(self._on_music_id_not_found)
        self._music_id_worker.finished_err.connect(self._on_music_id_err)
        self._music_id_worker.start()

    def _music_id_cleanup(self):
        self.music_id_btn.setEnabled(True)
        self.btn_shazam.setEnabled(True)
        self._music_id_worker = None

    def _on_music_id_ok(self, new_path, artist, title):
        # Dosya yeniden adlandırıldıysa (auto-rename işaretliyse); mpv aynı
        # dosya tanıtıcısını (handle) kullanmaya devam ettiği için oynatma
        # kesintiye uğramaz - sadece kendi takip ettiğimiz yolu ve pencere
        # başlığını güncelliyoruz. İşaretli değilse new_path == eski yol
        # olur, bu satırlar zararsız birer no-op olur.
        renamed = new_path != self.current_path
        # "Sanatçı - Şarkı" panoya kopyalanır: doğrudan Google'a yapıştırılabilir
        try:
            QApplication.clipboard().setText(f"{artist} - {title}")
        except Exception:
            pass
        self.current_path = new_path
        self.setWindowTitle(f"UHF - {os.path.basename(new_path)}")
        if renamed:
            self.status_label.setText(f"✓ Tanındı ve yeniden adlandırıldı: {artist} - {title} (kopyalandı)")
        else:
            self.status_label.setText(f"✓ Tanındı: {artist} - {title} (kopyalandı)")
        self._music_id_cleanup()

    def _on_music_id_not_found(self):
        self.status_label.setText("Şarkı tanınamadı. Dosyaya dokunulmadı.")
        self._music_id_cleanup()

    def _on_music_id_err(self, message):
        self.status_label.setText("Tanıma başarısız oldu. Dosyaya dokunulmadı.")
        print("Şarkı tanıma hatası:", message)
        self._music_id_cleanup()

    # ------------------------------------------- sesten altyazı / canlı çeviri
    # Yan yana düğmeler:  🎙 Altyazı = sesi Whisper ile altyazıya çevirir
    # (film.ai.<dil>.srt);  🌐 Translate = o altyazıyı Ollama + TranslateGemma ile seçilen dile
    # çevirir (film.ai.<dil>.srt);  📦 = model ayarları (Whisper indir/seç,
    # TranslateGemma 4B/12B/27B seç). Etkinken tekrar basmak İPTAL eder.
    # Mantık live_subtitle.py içinde; burada sadece düğme/bağlantı işleri var.
    LIVE_IDLE_ASR = "Altyazı üret"
    LIVE_IDLE_TR = "Çevir"
    LIVE_SUB_TITLE = "Canlı Türkçe"
    LIVE_IDLE_SYNC = "⇄ Altyazı senk."
    IDLE_AUDIO_SYNC = "♪ Ses senk."

    def _retire_worker(self, worker):
        """Çalışmaya devam eden bir QThread'in nesnesi çöp toplayıcıya gidip
        'Destroyed while thread is still running' çökmesine yol açmasın."""
        if worker is None:
            return
        self._live_zombies.append(worker)

        def _drop():
            try:
                self._live_zombies.remove(worker)
            except ValueError:
                pass
        worker.finished.connect(_drop)

    def _refresh_live_buttons(self):
        asr_on = self._asr_worker is not None
        tr_on = self._tr_worker is not None
        has_src = has_tr = False
        if self.current_path and LIVE is not None:
            has_src = bool(LIVE.find_sources(self.current_path))
            has_tr = len(LIVE.find_sources(self.current_path)) >= 2     # kaynak + en az bir çeviri
        if not asr_on:
            self.asr_btn.setChecked(False)
            self.asr_btn.setText(self.LIVE_IDLE_ASR + (" ✓" if has_src else ""))
        if not tr_on:
            self.tr_btn.setChecked(False)
            self.tr_btn.setText(self.LIVE_IDLE_TR + (" ✓" if has_tr else ""))
        if self._sync_worker is None and not self._sync_after_asr:
            self.sync_btn.setChecked(False)
            self.sync_btn.setText(self.LIVE_IDLE_SYNC)

    def _selected_audio_ff_index(self):
        """Seçili ses izinin ffmpeg akış numarası (ffmpeg -map 0:<n>)."""
        for t in self._last_tracks or []:
            if t.get("type") == "audio" and t.get("selected"):
                return t.get("ff-index")
        return None

    def _find_sub_track_id(self, title):
        try:
            for t in self.player.track_list:
                if t.get("type") == "sub" and t.get("title") == title:
                    return t.get("id")
        except Exception:
            pass
        return None

    def _add_live_subtitle(self, path, title, lang):
        """Altyazıyı mpv'ye ekleyip seçer; sonra altyazı listesini tazeler."""
        try:
            self.player.command("sub-add", path, "select", title, lang)
        except Exception as e:
            print("Altyazı eklenemedi:", e)
            return
        QTimer.singleShot(400, self.populate_tracks)

    def _cancel_live_workers(self, wait_ms=0):
        for w in (self._asr_worker, self._tr_worker, self._sync_worker, self._forced_worker):
            if w is not None:
                w.cancel()
                self._retire_worker(w)
        self._asr_worker = self._tr_worker = self._sync_worker = self._forced_worker = None
        self._live_sub_loaded = False
        if wait_ms:
            for w in list(self._live_zombies):
                if not w.wait(wait_ms):
                    w.terminate()
                    w.wait(500)

    def open_audio_sync(self):
        if ASYNC is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "audio_sync.py bulunamadı (oynatıcıyla aynı klasörde olmalı) "
                                "ya da numpy yüklü değil.")
            return
        if self._audio_sync_win is None or not self._audio_sync_win.isVisible():
            video = self.current_path if self.current_path and os.path.isfile(self.current_path) else ""
            srt = getattr(self, "_dropped_srt", None) or ""
            audio = [t for t in (self._last_tracks or []) if t.get("type") == "audio" and not t.get("external")]
            track = next((k for k, t in enumerate(audio) if t.get("selected")), 0) if video else 0
            self._audio_sync_win = ASYNC.make_window(self, video, srt, track)
        self._audio_sync_win.show()           # pencere açıkken oynatıcı kullanılabilir
        self._audio_sync_win.raise_()

    def open_model_settings(self):
        if LIVE is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "live_subtitle.py bulunamadı (oynatıcıyla aynı klasörde olmalı).")
            return
        dlg = ModelSettingsDialog(self)
        dlg.exec_()
        self.setFocus()

    # ---- 🎙 sesten altyazı ----
    def _pick_asr_language(self):
        """Altyazı düğmesine basınca konuşulan dili seçtirir. Seçilen dil dışındaki
        konuşma parçaları altyazıda boş bırakılır. -> dil kodu | "" (otomatik) | None (iptal)"""
        cfg = LIVE.load_config()
        favs = [c for c in cfg.get("favorite_langs", []) if c in LIVE.LANG_NAMES] or ["tr", "en"]
        menu = QMenu(self)
        head = menu.addAction("Sadece şu dili yaz (diğer diller boş kalır):")
        head.setEnabled(False)
        chosen = {}
        for c in favs:
            a = menu.addAction(f"{LIVE.lang_label(c)}")
            chosen[a] = c
        more = menu.addMenu("Diğer diller")
        for c, name in LIVE.translate_langs():
            if c not in favs:
                chosen[more.addAction(name)] = c
        menu.addSeparator()
        auto = menu.addAction("Otomatik (her parçanın dilini ayrı algıla)")
        pos = self.asr_btn.mapToGlobal(self.asr_btn.rect().bottomLeft())
        act = menu.exec_(pos)
        if act is None or act is head:
            return None
        if act is auto:
            return ""
        return chosen.get(act)

    def on_asr_clicked(self):
        if LIVE is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "live_subtitle.py bulunamadı (oynatıcıyla aynı klasörde olmalı).")
            self.asr_btn.setChecked(False)
            return
        if self._asr_worker is not None:                  # çalışıyor -> İPTAL
            self._asr_worker.cancel()
            self.asr_btn.setText("iptal…")
            self.status_label.setText("İptal ediliyor…")
            return
        if not self.current_path:
            self.status_label.setText("Önce bir dosya açın.")
            self.asr_btn.setChecked(False)
            return

        asr_lang = self._pick_asr_language()              # "" = otomatik, None = vazgeçildi
        if asr_lang is None:
            self.asr_btn.setChecked(False)
            return

        existing = LIVE.find_sources(self.current_path)   # zaten var -> tekrar üretme
        if asr_lang:
            existing = [(l, p) for l, p in existing if l == asr_lang]
        if existing:
            lang, path = existing[0]
            self._add_live_subtitle(path, f"Whisper ({lang})", lang)
            self.status_label.setText(
                f"✓ Altyazı zaten var, yeniden üretilmedi: {os.path.basename(path)}")
            self.asr_btn.setChecked(False)
            return

        fw_err = LIVE.fw_import_error()
        if fw_err and not LIVE.find_xxl_exe():    # ne Python içi ne Subtitle Edit motoru var
            QMessageBox.warning(self, "Ses tanıma bileşeni yüklenemedi",
                                LIVE.fw_missing_message(fw_err))
            self.asr_btn.setChecked(False)
            return

        mid = LIVE.selected_whisper_id()
        model_path = LIVE.resolve_whisper(mid)
        if model_path is None:                            # seçili model indirilmemiş
            ans = QMessageBox.question(
                self, "Whisper modeli yok",
                f"Seçili Whisper modeli ({LIVE.whisper_label(mid)}) indirilmemiş.\n\n"
                "Model Ayarları penceresi açılsın mı?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            self.asr_btn.setChecked(False)
            if ans == QMessageBox.Yes:
                self.open_model_settings()
            return

        w = LIVE.TranscribeWorker(self.current_path, self._selected_audio_ff_index(),
                                  model_path=model_path, model_label=LIVE.whisper_label(mid),
                                  ffmpeg=FFMPEG, no_window=NO_WINDOW, language=asr_lang or None)
        w.progress.connect(self._asr_progress)
        w.finished_ok.connect(self._asr_done)
        w.failed.connect(self._asr_failed)
        w.cancelled.connect(self._asr_cancelled)
        self._asr_worker = w
        self.asr_btn.setChecked(True)
        self.asr_btn.setText("… ✕")
        self.status_label.setText("Altyazı üretimi başlıyor…")
        w.start()

    def _asr_progress(self, pct, text):
        self.asr_btn.setText(f"%{pct} ✕" if pct >= 0 else "… ✕")
        if self._sync_after_asr:
            self.sync_btn.setText("referans…")
        self.status_label.setText("" + text + (f"  %{pct}" if pct >= 0 else ""))

    def _asr_cleanup(self):
        self._retire_worker(self._asr_worker)
        self._asr_worker = None
        self._refresh_live_buttons()

    def _asr_done(self, path, lang):
        self._asr_cleanup()
        chained = self._sync_after_asr
        if not chained:      # senkron zincirinde Whisper altyazısını seçme: kullanıcınınki kalsın
            self._add_live_subtitle(path, f"Whisper ({lang})", lang)
        extra = "  (konuşma zaten Türkçe, çeviriye gerek yok)" if lang == "tr" else ""
        self.status_label.setText(f"✓ Altyazı hazır [{lang}]: {os.path.basename(path)}{extra}")
        if chained:
            self._sync_after_asr = False
            self._start_sync(path)

    def _asr_failed(self, msg):
        self._asr_cleanup()
        self._sync_after_asr = False
        self._refresh_live_buttons()
        self.status_label.setText("Altyazı üretilemedi.")
        QMessageBox.warning(self, "Altyazı üretilemedi", msg)

    def _asr_cancelled(self):
        self._asr_cleanup()
        self._sync_after_asr = False
        self._refresh_live_buttons()
        self.status_label.setText("Altyazı üretimi iptal edildi.")

    # ---- 🔄 Senkronla (kullanıcının altyazısı -> Whisper referansına göre hizalanır) ----
    def _sync_reference(self):
        """Videonun yanındaki en eski film.ai.<dil>.srt (Whisper çıktısı) -> yol | None"""
        if LIVE is None or not self.current_path:
            return None
        src = LIVE.pick_source(self.current_path, "")
        return src[1] if src else None

    def on_sync_clicked(self):
        if SYNC is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "subtitle_sync.py bulunamadı (oynatıcıyla aynı klasörde olmalı) "
                                "ya da numpy yüklü değil (pip install numpy).")
            self.sync_btn.setChecked(False)
            return
        if self._sync_worker is not None:                 # çalışıyor -> İPTAL
            self._sync_worker.cancel()
            self.sync_btn.setText("iptal…")
            self.status_label.setText("İptal ediliyor…")
            return
        if self._sync_after_asr:                          # referans üretiliyor -> İPTAL
            self._sync_after_asr = False
            if self._asr_worker is not None:
                self._asr_worker.cancel()
            self.sync_btn.setChecked(False)
            return
        if not self.current_path or LIVE is None:
            self.status_label.setText("Önce bir film açın.")
            self.sync_btn.setChecked(False)
            return

        user_srt = self._dropped_srt
        if not user_srt or not os.path.isfile(user_srt):  # sürüklenmemişse dosya seçtir
            user_srt, _ = QFileDialog.getOpenFileName(
                self, "Senkronlanacak altyazıyı seçin (ya da pencereye sürükleyip bırakın)",
                os.path.dirname(self.current_path), "Altyazı (*.srt)")
            if not user_srt:
                self.sync_btn.setChecked(False)
                return
            self._dropped_srt = user_srt

        ref = self._sync_reference()
        if ref is None:                                   # referans yok -> önce Whisper ile üret
            ans = QMessageBox.question(
                self, "Referans altyazı yok",
                "Senkron için filmin sesinden bir referans altyazı gerekir. Önce 'Altyazı üret' ile "
                "üretilecek (film uzunluğuna ve donanıma göre dakikalar sürebilir), bitince "
                "senkron otomatik başlayacak.\n\nDevam edilsin mi?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans != QMessageBox.Yes:
                self.sync_btn.setChecked(False)
                return
            self._sync_after_asr = True
            self.sync_btn.setChecked(True)
            self.sync_btn.setText("referans…")
            self.on_asr_clicked()                         # dil seçtirir, üretir; _asr_done sürdürür
            if self._asr_worker is None and self._sync_after_asr:
                # üretim başlamadı: dil seçimi iptal / model yok / referans aradan belirdi
                self._sync_after_asr = False
                ref = self._sync_reference()
                if ref is None:
                    self.sync_btn.setChecked(False)
                    self._refresh_live_buttons()
                    return
                self._start_sync(ref)
            return
        self._start_sync(ref)

    def _start_sync(self, ref_srt):
        user_srt = self._dropped_srt
        if not user_srt or not os.path.isfile(user_srt):
            self.sync_btn.setChecked(False)
            self._refresh_live_buttons()
            return
        if os.path.abspath(user_srt) == os.path.abspath(ref_srt):
            self.status_label.setText("Bu dosya zaten referans altyazı; kendisiyle senkronlanamaz.")
            self.sync_btn.setChecked(False)
            self._refresh_live_buttons()
            return
        stem = user_srt[:-4] if user_srt.lower().endswith(".srt") else user_srt
        if stem.endswith(".synced"):
            stem = stem[:-len(".synced")]
        out = stem + ".synced.srt"
        fill = True
        try:
            fill = bool(LIVE.load_config().get("sync_fill_missing", True))
        except Exception:
            pass
        w = SYNC.SyncWorker(user_srt, ref_srt, out, fill_missing=fill)
        w.progress.connect(self._sync_progress)
        w.finished_ok.connect(self._sync_done)
        w.failed.connect(self._sync_failed)
        w.cancelled.connect(self._sync_cancelled)
        self._sync_worker = w
        self.sync_btn.setChecked(True)
        self.sync_btn.setText("… ✕")
        self.status_label.setText("Senkron başlıyor…")
        w.start()

    def _sync_progress(self, pct, text):
        self.sync_btn.setText(f"%{pct} ✕" if pct >= 0 else "… ✕")
        self.status_label.setText("" + text)

    def _sync_cleanup(self):
        self._retire_worker(self._sync_worker)
        self._sync_worker = None
        self._refresh_live_buttons()

    def _sync_done(self, path, rep):
        self._sync_cleanup()
        try:
            self.player.command("sub-add", path, "select", "Senkronlanmış")
        except Exception as e:
            print("Altyazı eklenemedi:", e)
        QTimer.singleShot(400, self.populate_tracks)
        self.status_label.setText("✓ " + SYNC.describe(rep) + f"  → {os.path.basename(path)}")

    def _sync_failed(self, msg):
        self._sync_cleanup()
        self.status_label.setText("Senkron başarısız.")
        QMessageBox.warning(self, "Senkronlanamadı", msg)

    def _sync_cancelled(self):
        self._sync_cleanup()
        self.status_label.setText("Senkron iptal edildi.")

    # ---- ⚑ Altyazıyı forced yap (normal altyazı -> yalnızca dublajsız yabancı konuşmalar) ----
    def on_forced_clicked(self):
        if LIVE is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "live_subtitle.py bulunamadı (oynatıcıyla aynı klasörde olmalı).")
            return
        if self._forced_worker is not None:               # çalışıyor -> İPTAL
            self._forced_worker.cancel()
            self.status_label.setText("Forced üretimi iptal ediliyor…")
            return
        if not self.current_path or not os.path.isfile(self.current_path):
            self.status_label.setText("Önce bir film açın.")
            return
        user_srt = self._dropped_srt
        if not user_srt or not os.path.isfile(user_srt):  # sürüklenmemişse dosya seçtir
            user_srt, _ = QFileDialog.getOpenFileName(
                self, "Forced yapılacak (normal) altyazıyı seçin",
                os.path.dirname(self.current_path), "Altyazı (*.srt)")
            if not user_srt:
                return
            self._dropped_srt = user_srt
        fw_err = LIVE.fw_import_error()
        if fw_err:
            QMessageBox.warning(self, "Ses tanıma bileşeni yüklenemedi", LIVE.fw_missing_message(fw_err))
            return
        mid = LIVE.selected_whisper_id()
        model_path = LIVE.resolve_whisper(mid)
        if model_path is None:
            ans = QMessageBox.question(
                self, "Whisper modeli yok",
                f"Seçili Whisper modeli ({LIVE.whisper_label(mid)}) indirilmemiş.\n\n"
                "Model Ayarları penceresi açılsın mı?\n(Dil tespiti için 'small' yeterlidir.)",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans == QMessageBox.Yes:
                self.open_model_settings()
            return
        out = LIVE.forced_path(user_srt)
        if os.path.abspath(out) == os.path.abspath(user_srt):
            self.status_label.setText("Bu dosya zaten forced altyazı.")
            return
        main, frac, sup, dm = None, 0.25, 0.0, 0.5
        try:
            cfg = LIVE.load_config()
            main = cfg.get("forced_main_lang") or None
            frac = float(cfg.get("forced_min_foreign", 0.25))
            sup = float(cfg.get("forced_min_support", 0.0))
            dm = float(cfg.get("forced_drop_main", 0.5))
        except Exception:
            pass
        w = LIVE.ForcedWorker(self.current_path, user_srt, out, self._selected_audio_ff_index(),
                              model_path=model_path, model_label=LIVE.whisper_label(mid),
                              ffmpeg=FFMPEG, no_window=NO_WINDOW, main_lang=main, min_foreign=frac, min_support=sup, drop_main=dm)
        w.progress.connect(self._forced_progress)
        w.finished_ok.connect(self._forced_done)
        w.failed.connect(self._forced_failed)
        w.cancelled.connect(self._forced_cancelled)
        self._forced_worker = w
        self.status_label.setText("Forced üretimi başlıyor… (tekrar seçerseniz iptal eder)")
        w.start()

    def _forced_progress(self, pct, text):
        self.status_label.setText(text + (f"  %{pct}" if pct >= 0 else ""))

    def _forced_cleanup(self):
        self._retire_worker(self._forced_worker)
        self._forced_worker = None

    def _forced_done(self, path, rep):
        self._forced_cleanup()
        try:
            self.player.command("sub-add", path, "select", "Forced", rep.get("main") or "")
        except Exception as e:
            print("Altyazı eklenemedi:", e)
        QTimer.singleShot(400, self.populate_tracks)
        langs = ", ".join(LIVE.lang_label(l) for l in rep.get("foreign_langs", [])) or "-"
        self.status_label.setText(
            f"✓ Forced hazır: {rep['kept']}/{rep['total']} satır "
            f"(konuşması tespit edilemeyen {rep.get('unknown', 0)} satırdan "
            f"{rep.get('unknown_kept', 0)}'i tutuldu)  "
            f"(ana dil: {LIVE.lang_label(rep.get('main'))}, yabancı: {langs}, "
            f"{rep['foreign_secs']:.0f} sn)  → {os.path.basename(path)}")

    def _forced_failed(self, msg):
        self._forced_cleanup()
        self.status_label.setText("Forced üretilemedi.")
        QMessageBox.warning(self, "Forced üretilemedi", msg)

    def _forced_cancelled(self):
        self._forced_cleanup()
        self.status_label.setText("Forced üretimi iptal edildi.")

    # ---- 🌐 Translate (hedef dil seçilir, tüm altyazı çevrilir) ----
    def on_translate_clicked(self):
        if LIVE is None:
            QMessageBox.warning(self, "Eksik dosya",
                                "live_subtitle.py bulunamadı (oynatıcıyla aynı klasörde olmalı).")
            self.tr_btn.setChecked(False)
            return
        if self._tr_worker is not None:                   # çeviri sürüyor -> İPTAL
            self._tr_worker.cancel()
            self.tr_btn.setText("iptal…")
            self.status_label.setText("İptal ediliyor…")
            return
        if not self.current_path:
            self.status_label.setText("Önce bir dosya açın.")
            self.tr_btn.setChecked(False)
            return

        all_src = LIVE.find_sources(self.current_path)
        if not all_src:
            msg = ("Önce 'Altyazı üret' düğmesiyle sesten altyazı oluşturulmalı."
                   if self._asr_worker is None else
                   "Altyazı üretimi henüz bitmedi. Bitince 'Çevir' düğmesine tekrar basın.")
            QMessageBox.information(self, "Kaynak altyazı yok", msg)
            self.tr_btn.setChecked(False)
            return

        # Kaynak dil kendiliğinden bilinir: en eski film.ai.<dil>.srt (Whisper çıktısı)
        src_lang, _src_path = LIVE.pick_source(self.current_path, "") or all_src[0]
        cfg = LIVE.load_config()
        dlg = TargetLangDialog(self, src_lang, cfg.get("last_target"))
        if dlg.exec_() != QDialog.Accepted or not dlg.chosen:
            self.tr_btn.setChecked(False)
            return
        dst = dlg.chosen
        if dlg.chosen_src and dlg.chosen_src != src_lang:
            # Kullanıcı kaynak dili düzeltti: kaynak dosyanın adını da düzelt (film.ai.<yeni>.srt)
            fixed = LIVE.final_path(self.current_path, dlg.chosen_src)
            if os.path.exists(fixed):
                QMessageBox.warning(self, "Dosya zaten var",
                                    f"{os.path.basename(fixed)} zaten var; kaynak dili bu şekilde "
                                    "değiştiremem. Dosyalardan birini yeniden adlandırın.")
                self.tr_btn.setChecked(False)
                return
            try:
                os.replace(_src_path, fixed)
            except OSError as e:
                QMessageBox.warning(self, "Dosya adı değişmedi", str(e))
                self.tr_btn.setChecked(False)
                return
            src_lang, _src_path = dlg.chosen_src, fixed
            self.status_label.setText(f"Kaynak dil {LIVE.lang_label(src_lang)} olarak düzeltildi: "
                                      f"{os.path.basename(fixed)}")
        cfg["last_target"] = dst
        try:
            LIVE.save_config(cfg)
        except Exception:
            pass

        final = LIVE.final_path(self.current_path, dst)
        if os.path.exists(final):                         # bu dile zaten çevrilmiş
            self._add_live_subtitle(final, f"{LIVE.lang_label(dst)} (AI)", dst)
            self.status_label.setText(
                f"✓ {LIVE.lang_label(dst)} altyazı zaten var, yeniden çevrilmedi: {os.path.basename(final)}")
            self.tr_btn.setChecked(False)
            return
        source = LIVE.pick_source(self.current_path, dst)
        if source is None:
            self.tr_btn.setChecked(False)
            return

        model = LIVE.selected_translate_model()
        status = LIVE.ollama_status(model=model)
        if status == "down":
            QMessageBox.warning(self, "Ollama kapalı",
                                "Çeviri için Ollama çalışıyor olmalı.\n\n"
                                "Lütfen Ollama'yı açın, sonra 'Çevir' düğmesine tekrar basın.")
            self.tr_btn.setChecked(False)
            return
        if status == "no_model":                          # sadece uyarı: indirmeyi kullanıcı yapar
            QMessageBox.warning(self, "Çeviri modeli yüklü değil",
                                f"'{model}' Ollama'da yüklü değil.\n\n"
                                f"Komut satırında şunu çalıştırın:\n\n    ollama pull {model}\n\n"
                                "Bitince 'Çevir' düğmesine tekrar basın.\n"
                                "(Yüklü olan başka bir boyutu Araçlar > Model ayarları penceresinden seçebilirsiniz.)")
            self.tr_btn.setChecked(False)
            return
        self._start_translate(source, model, dst)

    def _start_translate(self, source, model, dst):
        lang, path = source
        out = LIVE.final_path(self.current_path, dst)
        w = LIVE.TranslateWorker(path, lang, out, None, model=model, dst_lang=dst, live=False)
        self._tr_model_label = model.split(":")[-1].upper()
        self._tr_dst = dst
        w.progress.connect(self._tr_progress)
        w.finished_ok.connect(self._tr_done)
        w.failed.connect(self._tr_failed)
        w.cancelled.connect(self._tr_cancelled)
        self._tr_worker = w
        self.tr_btn.setChecked(True)
        self.tr_btn.setText("… ✕")
        self.status_label.setText(
            f"Çeviri başlıyor: {LIVE.lang_label(lang)} → {LIVE.lang_label(dst)} "
            f"(TranslateGemma {self._tr_model_label})…")
        w.start()

    def _tr_progress(self, done, total):
        pct = int(100 * done / total) if total else 0
        self.tr_btn.setText(f"%{pct} ✕")
        self.status_label.setText(
            f"{LIVE.lang_label(getattr(self, '_tr_dst', ''))} çeviri [{self._tr_model_label}]: {done}/{total} satır  (%{pct})")

    def _tr_live(self, path):
        """Yeni çevrilmiş satırlar geldi: altyazı izini ekle (ilk seferde) ya da yenile."""
        tid = self._find_sub_track_id(self.LIVE_SUB_TITLE)
        if tid is None:
            if not self._live_sub_loaded:
                self._live_sub_loaded = True
                self._add_live_subtitle(path, self.LIVE_SUB_TITLE, "tr")
            return                      # iz listede görünene kadar bir sonraki güncellemeyi bekle
        try:
            self.player.command("sub-reload", tid)
        except Exception as e:
            print("Altyazı yenilenemedi:", e)

    def _tr_cleanup(self):
        self._retire_worker(self._tr_worker)
        self._tr_worker = None
        self._refresh_live_buttons()

    def _tr_done(self, final):
        self._tr_cleanup()
        dst = getattr(self, "_tr_dst", LIVE.TARGET_LANG)
        self._add_live_subtitle(final, f"{LIVE.lang_label(dst)} (AI)", dst)
        self.status_label.setText(f"✓ Çeviri bitti, altyazı yüklendi: {os.path.basename(final)}")

    def _tr_failed(self, msg):
        self._tr_cleanup()
        self.status_label.setText("Çeviri durdu.")
        if "Ollama" in msg:
            QMessageBox.warning(self, "Ollama kapalı",
                                msg + "\n\nOllama'yı açıp 'Çevir' düğmesine tekrar basın.")
        else:
            QMessageBox.warning(self, "Çeviri hatası", msg)

    def _tr_cancelled(self):
        self._tr_cleanup()
        self.status_label.setText("Çeviri iptal edildi.")

    def seek_relative(self, seconds):
        try:
            self.player.seek(seconds, reference="relative")
        except Exception:
            pass

    SEEK_RANGE = 10000  # çubuk çözünürlüğü (eskiden 1000'di: 2 saatlik filmde ~7 sn/adım)

    def _seek_start(self):
        self.is_seeking = True
        self._last_live_seek = 0.0

    def _seek_moved(self, value):
        """Sürüklerken: hedef zamanı etikette göster ve videoyu canlı olarak
        o ana (hızlı, anahtar kare hassasiyetinde) atlat - GOM Player gibi."""
        try:
            duration = self.player.duration
        except Exception:
            duration = None
        if not duration:
            return
        target = (value / self.SEEK_RANGE) * duration
        text = f"{fmt_time(target)} / {fmt_time(duration)}"
        self.lbl_pos.setText(fmt_time(target))
        self.time_label.setText(fmt_time(duration))
        self.fs_controls.time_label.setText(text)
        now = time.monotonic()
        if now - getattr(self, "_last_live_seek", 0.0) >= 0.08:
            self._last_live_seek = now
            try:
                self.player.command("seek", target, "absolute+keyframes")
            except Exception:
                pass

    def _seek_end(self):
        try:
            duration = self.player.duration
        except Exception:
            duration = None
        # Hangi çubuktan (ana ya da tam ekran) bırakıldıysa onun değerini kullan
        sender = self.sender()
        slider = sender if isinstance(sender, QSlider) else self.seek_slider
        if slider is not self.seek_slider:
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(slider.value())
            self.seek_slider.blockSignals(False)
        if duration:
            new_time = (slider.value() / self.SEEK_RANGE) * duration
            try:
                # Bırakınca tam (kare hassasiyetli) atlama
                self.player.command("seek", new_time, "absolute")
            except Exception:
                pass
        self.is_seeking = False
        # mpv seek'i asenkron: hemen ardından time_pos hâlâ ESKİ konumu
        # bildirebilir ve zamanlayıcı çubuğu bir an geri çekerdi.
        self._seek_hold_until = time.monotonic() + 0.4

    def _update_ui(self):
        if self.is_seeking:
            return
        try:
            duration = self.player.duration
            current = self.player.time_pos
        except Exception:
            duration, current = None, None

        # Video sona erdiğinde (keep_open nedeniyle mpv orada duraklıyor)
        # son karede takılı kalmak yerine başa sar ve duraklat.
        try:
            if self._ls_stream_tick():
                pass    # canlı yayın: kendi mantığı (yeniden bağlan), başa sarıp duraklatma YOK
            elif self.player.eof_reached:
                self.player.command("seek", 0, "absolute")
                self.player.pause = True
        except Exception:
            pass

        if (duration and current is not None
                and time.monotonic() >= getattr(self, "_seek_hold_until", 0.0)):
            pos = int((current / duration) * self.SEEK_RANGE)
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(max(0, min(self.SEEK_RANGE, pos)))
            self.seek_slider.blockSignals(False)

        self.lbl_pos.setText(fmt_time(current))
        self.time_label.setText(fmt_time(duration))
        if (self.chk_trim.isChecked() and duration and current is not None
                and time.monotonic() >= getattr(self, "_seek_hold_until", 0.0)):
            self.trim_bar.set_duration(duration)
            self.trim_bar.set_position(current)
            self.scene_lane.set_position(current)
            # Kareler yalnızca video dururken yenilenir (oynarken çok ağır)
            try:
                paused = bool(self.player.pause)
            except Exception:
                paused = False
            if (paused and abs(current - self.filmstrip_row._center) > 0.002
                    and not self._film_timer.isActive()):
                self._film_timer.start()

        try:
            self.play_btn.setText("▶" if self.player.pause else "⏸")
        except Exception:
            pass

        self._sync_fs_controls()

    def _sync_fs_controls(self):
        """Tam ekran alt çubuğunu oynatıcının güncel durumuyla eşitler."""
        fsc = self.fs_controls
        if not fsc.isVisible() or fsc.seek_slider.isSliderDown():
            return
        try:
            duration = self.player.duration
            current = self.player.time_pos
            paused = bool(self.player.pause)
        except Exception:
            return
        fsc.update_state(
            self.seek_slider.value(),
            f"{fmt_time(current)} / {fmt_time(duration)}",
            paused,
        )

    # Tam ekranda fare ekranın alt kenarından bu kadar piksel içeri girince
    # kontrol çubuğu görünür.
    FS_ZONE = 120

    def _update_fs_controls(self, pos):
        fsc = self.fs_controls
        if not self.isFullScreen():
            fsc.hide()
            return
        # Başka bir programa geçildiyse (Alt+Tab vb.) çubuk ekranda kalmasın.
        active = QApplication.activeWindow()
        if active is not self and active is not fsc:
            fsc.hide()
            return
        screen = QApplication.desktop().screenGeometry(self)
        in_zone = screen.contains(pos) and pos.y() >= screen.bottom() - self.FS_ZONE
        if in_zone or fsc.seek_slider.isSliderDown():
            fsc.show_at_bottom(screen)
            self._sync_fs_controls()
        else:
            fsc.hide()

    # ------------------------------------------------------------- klavye
    def keyPressEvent(self, event):
        if self._cmp_key(event):
            event.accept()
            return
        if event.key() == Qt.Key_Right:
            self.seek_relative(3)
        elif event.key() == Qt.Key_Left:
            self.seek_relative(-3)
        elif event.key() == Qt.Key_Space:
            self.toggle_play()
        elif event.key() == Qt.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen()
        else:
            super().keyPressEvent(event)

    def _fullscreen_gaps(self, on):
        """Tam ekranda videonun çevresinde boşluk bırakabilecek aralık ve kenar
        boşluklarını kapatır (çıkınca eski değerlerine döner)."""
        self.main_layout.setSpacing(0 if on else 2)
        if on:
            self.edit_wrap.setContentsMargins(0, 0, 0, 0)
        else:
            self.edit_wrap.setContentsMargins(6, 0, 6, 2)

    def _fullscreen_align(self):
        """Tam ekranda video alanının alt kenarını pencerenin alt kenarına oturtur.
        Pencere yerleşimi bazen 1 piksel kısa kalıp alttan pencere zemini (gri)
        gösterir; ölçüp farkı kapatıyoruz."""
        if not self.isFullScreen():
            return
        cw = self.central_widget
        if cw.size() != self.size():
            cw.setGeometry(0, 0, self.width(), self.height())
        vb = self.video_border
        gap = cw.height() - (vb.y() + vb.height())
        if 0 < gap <= 4:
            vb.setGeometry(vb.x(), vb.y(), vb.width(), vb.height() + gap)

    def _fit_fullscreen_to_monitor(self):
        """Windows: tam ekran penceresini bulunduğu ekrana fiziksel piksel
        olarak birebir oturtur ve görev çubuğunun üstüne alır. Ölçekleme (TV,
        %150/%300 vb.) yüzünden Qt'nin boyutu ekrandan 1-2 piksel farklı
        kalırsa Windows pencereyi tam ekran saymayıp görev çubuğunu gösterir."""
        if sys.platform != "win32" or not self.isFullScreen() or not self.isActiveWindow():
            return
        try:
            import ctypes
            from ctypes import wintypes

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

            user32 = ctypes.WinDLL("user32")
            user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.MonitorFromWindow.restype = wintypes.HANDLE
            user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]

            hwnd = int(self.winId())
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(info)
            monitor = user32.MonitorFromWindow(hwnd, 2)          # MONITOR_DEFAULTTONEAREST
            if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return
            r = info.rcMonitor
            user32.SetWindowPos(hwnd, -1,                        # HWND_TOPMOST
                                r.left, r.top, r.right - r.left, r.bottom - r.top,
                                0x0010)                          # SWP_NOACTIVATE
        except Exception:
            pass

    def _clear_topmost(self):
        """Tam ekrandan çıkınca "en üstte" durumunu geri alır (Qt bu durumu
        bilmediği için kendisi kaldırmaz). "Her zaman üstte" seçiliyse dokunmaz."""
        if sys.platform != "win32" or self.windowFlags() & Qt.WindowStaysOnTopHint:
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32")
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
            user32.SetWindowPos(int(self.winId()), -2,           # HWND_NOTOPMOST
                                0, 0, 0, 0, 0x0013)              # NOSIZE|NOMOVE|NOACTIVATE
        except Exception:
            pass

    def _release_topmost(self):
        """Tam ekrandayken başka programa geçilirse (Alt+Tab) pencereyi o
        programın arkasına alır; "her zaman üstte" seçiliyse dokunmaz."""
        if sys.platform != "win32" or not self.isFullScreen():
            return
        if QApplication.activeWindow() is not None:              # kendi penceremiz
            return
        if self.windowFlags() & Qt.WindowStaysOnTopHint:
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32")
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
            other = user32.GetForegroundWindow()
            if other:                                            # NOSIZE|NOMOVE|NOACTIVATE
                user32.SetWindowPos(int(self.winId()), other, 0, 0, 0, 0, 0x0013)
        except Exception:
            pass

    def _schedule_fullscreen_fix(self):
        for ms in (100, 400, 1000):                    # pencere yerleşimi oturunca hizala
            QTimer.singleShot(ms, self._fit_fullscreen_to_monitor)
            QTimer.singleShot(ms + 50, self._fullscreen_align)

    def toggle_fullscreen(self):
        chrome_widgets = (
            self.top_bar_widget, self.menu_bar, self.controls_panel,
            self.status_bar,
        )
        if self.isFullScreen():
            self._fullscreen_gaps(False)
            self.showNormal()
            if getattr(self, "_max_before_fs", False):
                self.showMaximized()
            self._clear_topmost()
            for w in chrome_widgets:
                w.setVisible(True)
            self.edit_panel.setVisible(self.btn_edit.isChecked())
        else:
            for w in chrome_widgets + (self.edit_panel,):
                w.setVisible(False)
            self._fullscreen_gaps(True)
            # Çerçevesiz pencere büyütülmüş haldeyken doğrudan tam ekrana
            # geçerse görev çubuğu görünür kalabiliyor: önce normale dön.
            self._max_before_fs = self.isMaximized()
            if self._max_before_fs:
                self.showNormal()
            self.showFullScreen()
            self._schedule_fullscreen_fix()
        self._cmp_after_fullscreen()
        self._apply_content_margins()
        self._update_cursor_autohide()
        self.setFocus()

    # Tam ekranda imleç bu kadar süre (100 ms'lik tik) hareketsiz kalırsa
    # gizlenir; fare oynayınca hemen geri gelir. 20 tik = 2 saniye.
    CURSOR_HIDE_TICKS = 20

    def _update_cursor_autohide(self):
        """Tam ekrana girince imleç gizlemeyi başlatır, çıkınca durdurur ve
        imleci eski haline getirir. İki katmanlı çalışır: mpv'nin kendi
        'cursor-autohide' seçeneği (mpv penceresi imleci kendi yönettiği
        için) + Qt tarafında zamanlayıcıyla video alanının imleci."""
        fs = self.isFullScreen()
        try:
            if self.player is not None:
                self.player["cursor-autohide"] = 2000 if fs else "no"
        except Exception:
            pass

        self._cursor_idle_ticks = 0
        self._cursor_last_pos = QCursor.pos()
        if fs:
            self._cursor_idle_timer.start()
        else:
            self._cursor_idle_timer.stop()
            self._show_cursor()
            self.fs_controls.hide()

    def _hide_cursor(self):
        if not self._cursor_hidden:
            self._cursor_hidden = True
            self.video_frame.setCursor(Qt.BlankCursor)

    def _show_cursor(self):
        if self._cursor_hidden:
            self._cursor_hidden = False
            self.video_frame.setCursor(Qt.ArrowCursor)

    def _cursor_autohide_tick(self):
        pos = QCursor.pos()
        self._update_fs_controls(pos)
        if pos != self._cursor_last_pos:
            self._cursor_last_pos = pos
            self._cursor_idle_ticks = 0
            self._show_cursor()
            return
        self._cursor_idle_ticks += 1
        if self._cursor_idle_ticks >= self.CURSOR_HIDE_TICKS:
            self._hide_cursor()

    def _apply_content_margins(self):
        """Pencere normal (ne büyütülmüş ne tam ekran) haldeyken kenarlarda
        ince bir boşluk bırakır - buradan tutup yeniden boyutlandırılabilir
        (bkz. CentralWidget). Büyütülmüş/tam ekranken boşluğa gerek yok,
        video kenara kadar dolsun diye 0'a çekiyoruz."""
        self.video_border.setLineWidth(0 if self.isFullScreen() else 2)
        self.video_border.setFrameStyle(
            QFrame.NoFrame if self.isFullScreen() else QFrame.Panel | QFrame.Sunken)
        self.central_widget.update()
        if self.isMaximized() or self.isFullScreen():
            self.main_layout.setContentsMargins(0, 0, 0, 0)
        else:
            b = CentralWidget.BORDER
            self.main_layout.setContentsMargins(b, b, b, b)

    def _toggle_maximize(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _toggle_always_on_top(self, checked):
        # setWindowFlags() pencereyi native olarak yeniden oluşturur ve bu
        # sırada GİZLER; bu yüzden mevcut durumu (büyütülmüş/tam ekran)
        # hatırlayıp değişiklikten sonra aynı durumda tekrar göstermemiz
        # gerekiyor, yoksa pencere normale dönmüş/kaybolmuş gibi görünür.
        was_fullscreen = self.isFullScreen()
        was_maximized = self.isMaximized()
        flags = self.windowFlags()
        if checked:
            flags |= Qt.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        if was_fullscreen:
            self.showFullScreen()
            self._schedule_fullscreen_fix()
        elif was_maximized:
            self.showMaximized()
        else:
            self.show()
        self.setFocus()

    def changeEvent(self, event):
        if event.type() == event.WindowStateChange and hasattr(self, "btn_max"):
            if self.isMaximized():
                self.btn_max.set_kind("restore")
                self.btn_max.setToolTip("Eski Boyuta Getir")
            else:
                self.btn_max.set_kind("max")
                self.btn_max.setToolTip("Büyüt")
        if hasattr(self, "central_widget"):
            self._apply_content_margins()
        if event.type() == event.ActivationChange and self.isFullScreen():
            if self.isActiveWindow():
                QTimer.singleShot(0, self._fit_fullscreen_to_monitor)
            else:
                QTimer.singleShot(100, self._release_topmost)
        super().changeEvent(event)

    # ------------------------------------------------- ses / altyazı track
    def populate_tracks(self):
        try:
            tracks = self.player.track_list
        except Exception:
            tracks = []

        # Dışa aktarımda (özellikle çoklu ses izli MKV'lerde) tam olarak
        # HANGİ kanalın seçili olduğunu bilebilmek için ham track listesini
        # saklıyoruz - "ff-index" alanı mpv'nin bu iz için bildirdiği,
        # ffmpeg'in de "-map 0:<ff-index>" ile doğrudan anlayacağı ham akış
        # numarasıdır.
        self._last_tracks = tracks

        self.audio_combo.blockSignals(True)
        self.audio_combo.clear()
        audio_current_index = -1
        for t in tracks:
            if t.get("type") == "audio":
                label = t.get("title") or t.get("lang") or f"Track {t.get('id')}"
                self.audio_combo.addItem(label, t.get("id"))
                if t.get("selected"):
                    audio_current_index = self.audio_combo.count() - 1
        if audio_current_index == -1 and self.audio_combo.count() > 0:
            audio_current_index = 0
        self.audio_combo.setCurrentIndex(audio_current_index)
        self.audio_combo.blockSignals(False)

        self.subtitle_combo.blockSignals(True)
        self.subtitle_combo.clear()
        self.subtitle_combo.addItem("Kapalı", -1)
        subtitle_current_index = 0
        for t in tracks:
            if t.get("type") == "sub":
                label = t.get("title") or t.get("lang") or f"Track {t.get('id')}"
                self.subtitle_combo.addItem(label, t.get("id"))
                if t.get("selected"):
                    subtitle_current_index = self.subtitle_combo.count() - 1
        self.subtitle_combo.setCurrentIndex(subtitle_current_index)
        self.subtitle_combo.blockSignals(False)

    def _on_audio_changed(self, index):
        if index < 0:
            return
        track_id = self.audio_combo.itemData(index)
        if track_id is not None:
            try:
                self.player.aid = track_id
            except Exception:
                pass
        self.setFocus()

    def _on_subtitle_changed(self, index):
        if index < 0:
            return
        track_id = self.subtitle_combo.itemData(index)
        try:
            self.player.sid = False if track_id == -1 else track_id
        except Exception:
            pass
        self.setFocus()

    def open_subtitle_settings(self):
        dlg = SubtitleSettingsDialog(self, self.sub_scale, self.sub_pos, self._apply_subtitle_live)
        result = dlg.exec_()
        if result == QDialog.Accepted:
            self.sub_scale, self.sub_pos = dlg.values()
        self.setFocus()

    def _apply_subtitle_live(self, scale_percent, pos_value):
        try:
            self.player.sub_scale = scale_percent / 100.0
            self.player.sub_pos = pos_value
        except Exception:
            pass

    # --------------------------------------------------------------- ses
    def set_volume(self, value):
        try:
            self.player.volume = value
        except Exception:
            pass

    def adjust_volume(self, delta):
        new_value = max(0, min(100, self.volume_slider.value() + delta))
        self.volume_slider.setValue(new_value)

    # ------------------------------------------------------------------ #
    #  SOL/SAĞ KANAL MONO - bir kanalda sorun olduğunda (parazit/sessiz),
    #  sağlam kanalı HER İKİ hoparlörden birden dinlemeyi sağlar. mpv'nin
    #  "af" (audio filter) özelliğine ffmpeg'in "pan" filtresini vererek
    #  yapılıyor. Tek bir "M" düğmesi değil iki ayrı düğme (L/R) olmasının
    #  sebebi: hangi kanalın bozuk olduğunu önceden bilemiyoruz, kullanıcı
    #  kulağıyla karar verip ilgili düğmeye basıyor.
    # ------------------------------------------------------------------ #
    def _on_mono_l_toggled(self, checked):
        if checked:
            self.btn_mono_r.setChecked(False)
            self._apply_audio_pan("left")
        elif not self.btn_mono_r.isChecked():
            self._apply_audio_pan(None)

    def _on_mono_r_toggled(self, checked):
        if checked:
            self.btn_mono_l.setChecked(False)
            self._apply_audio_pan("right")
        elif not self.btn_mono_l.isChecked():
            self._apply_audio_pan(None)

    def _apply_audio_pan(self, mode):
        # mpv'nin kendi yerleşik filtre listesinde "pan" YOK - bu bir
        # ffmpeg/libavfilter filtresi. mpv'de libavfilter filtrelerini
        # kullanmak için "lavfi=[...]" sarmalayıcısı ŞART; bare "pan=..."
        # mpv tarafından tanınmayan bir filtre adı olarak reddediliyordu
        # (ve hatayı sessizce yutuyorduk, bu yüzden fark edilmemişti).
        try:
            if mode == "left":
                self.player.af = "lavfi=[pan=stereo|c0=c0|c1=c0]"
            elif mode == "right":
                self.player.af = "lavfi=[pan=stereo|c0=c1|c1=c1]"
            else:
                self.player.af = ""
        except Exception as e:
            print("Mono ses filtresi uygulanamadı:", e)

    # ------------------------------------------------------------------ #
    #  EN-BOY ORANI (4:3 / 16:9) - mpv "video-aspect-override" ile. Sadece
    #  OYNATMA görüntüsünü etkiler. İkisi de işaretsizse -1 (orijinal).
    # ------------------------------------------------------------------ #
    def _on_ar_43_toggled(self, checked):
        if checked:
            self.btn_ar_169.setChecked(False)
        self._apply_aspect_override()

    def _on_ar_169_toggled(self, checked):
        if checked:
            self.btn_ar_43.setChecked(False)
        self._apply_aspect_override()

    def _aspect_override_ratio(self):
        """Aktif oran (float) ya da orijinal için None."""
        if self.btn_ar_43.isChecked():
            return 4 / 3
        if self.btn_ar_169.isChecked():
            return 16 / 9
        return None

    def _apply_aspect_override(self):
        ratio = self._aspect_override_ratio()
        value = "4:3" if self.btn_ar_43.isChecked() else (
            "16:9" if self.btn_ar_169.isChecked() else "-1")
        try:
            if self.player is not None:
                self.player["video-aspect-override"] = value
        except Exception as e:
            print("En-boy oranı uygulanamadı:", e)
        self._cmp_sync_view()
        self._update_video_rect()

    # ------------------------------------------------------------------ #
    #  DÖNDÜRME (gerçek zamanlı, mpv "video-rotate" ile)
    # ------------------------------------------------------------------ #
    def _on_rotate_settings_changed(self, *_):
        self._apply_rotation_to_player()
        self._update_video_rect()

    def _rotation_mode(self):
        """'none' | 'cw' | 'ccw' | '180' döndürür."""
        if not self.chk_rotate.isChecked():
            return "none"
        if self.radio_cw.isChecked():
            return "cw"
        if self.radio_ccw.isChecked():
            return "ccw"
        return "180"

    def _apply_rotation_to_player(self):
        angle = {"none": 0, "cw": 90, "ccw": 270, "180": 180}[self._rotation_mode()]
        try:
            self.player["video-rotate"] = angle
        except Exception:
            pass
        self._cmp_sync_view()

    # ------------------------------------------------------------------ #
    #  KIRPMA - görüntülenen (letterbox dışı) video alanını hesaplayıp
    #  CropOverlay'e bildirir
    # ------------------------------------------------------------------ #
    def _on_crop_toggle(self, *_):
        self.crop_overlay.set_active(self.chk_crop.isChecked())
        self._update_video_rect()

    # ------------------------------------------------------------------ #
    #  KESME (trim) - zaman çizgisinin altında bir aralık çubuğu gösterip
    #  saklar; dışa aktarımda -ss/-t olarak ffmpeg'e verilir.
    # ------------------------------------------------------------------ #
    def _on_trim_toggle(self, *_):
        checked = self.chk_trim.isChecked()
        self.trim_bar.setVisible(checked)
        # Kırmızı çizgi normal çubuğun yerini alır
        self.seek_slider.setVisible(not checked)
        self.trim_controls_row.setVisible(checked)
        self.filmstrip_row.setVisible(checked)
        self.scene_row.setVisible(checked and self.scene_lane.count() > 0)
        if checked:
            self._film_step_idx = 0  # her açılışta 1 kare
            try:
                self.trim_bar.set_duration(self.player.duration)
                self.trim_bar.set_position(self.player.time_pos)
            except Exception:
                pass
            self._update_cut_info()
            self._schedule_film_refresh()
        else:
            self._cancel_thumb_workers()

    def _current_time(self):
        try:
            return self.player.time_pos
        except Exception:
            return None

    def _frame_seconds(self):
        try:
            fps = float(self.player.container_fps or 0)
        except Exception:
            fps = 0.0
        if fps < 1 or fps > 240:
            fps = 25.0
        return 1.0 / fps

    def seek_exact(self, amount, mode="relative"):
        try:
            self.player.command("seek", amount, mode + "+exact")
        except Exception:
            pass

    def _cut_seek_moved(self, ratio):
        self.is_seeking = True
        duration = self.trim_bar._duration
        if not duration:
            return
        self.trim_bar.set_position(ratio * duration)
        self.lbl_pos.setText(fmt_time(ratio * duration))
        now = time.monotonic()
        if now - getattr(self, "_last_live_seek", 0.0) >= 0.08:
            self._last_live_seek = now
            try:
                self.player.command("seek", ratio * duration, "absolute+keyframes")
            except Exception:
                pass

    def _cut_seek_released(self, ratio):
        duration = self.trim_bar._duration
        if duration:
            self.trim_bar.set_position(ratio * duration)
            self.seek_exact(ratio * duration, "absolute")
        self.is_seeking = False
        self._seek_hold_until = time.monotonic() + 0.4

    def _on_cut_clicked(self):
        current = self._current_time()
        if current is None:
            return
        ok = self.trim_bar.press_scissors(current, self._frame_seconds())
        self._update_cut_info()
        if not ok:
            self.lbl_cut_info.setText("Bitiş, işaretten biraz uzakta olmalı")

    def _on_cut_delete(self):
        current = self._current_time()
        t = current if current is not None else -1.0
        bar, lane = self.trim_bar, self.scene_lane
        i = lane.scene_at(t)
        in_manual = any(a <= t <= b for a, b in bar.segments)
        if bar.mark is None and not in_manual and i in lane.selected:
            lane.selected.discard(i)
            lane.update()
            self._on_scene_selection()
            return
        bar.delete_at(t)
        self._update_cut_info()

    def _cut_segments(self):
        """Makasla seçilenler + seçili sahneler, videodaki sırayla."""
        return _merge_segments(self.trim_bar.segments + self.trim_bar.scenes)

    # ---- sahne analizi
    def _on_scene_analyze(self):
        if not self.current_path or getattr(self, "_scene_worker", None):
            return
        duration = self.trim_bar._duration
        if not duration or not check_ffmpeg():
            self.lbl_cut_info.setText("Video ya da ffmpeg hazır değil")
            return
        try:
            self.player.pause = True
        except Exception:
            pass
        video_map = self._get_export_stream_maps()[1]
        worker = SceneWorker(self.current_path, video_map, self.spin_scene.value())
        dialog = QProgressDialog("Sahneler analiz ediliyor...", "İptal", 0, 100, self)
        dialog.setWindowTitle("Sahne analizi")
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        worker.progress.connect(
            lambda t: dialog.setValue(max(0, min(99, int(t / duration * 100)))))
        worker.done.connect(lambda times: self._scenes_ready(worker, times, duration))
        worker.failed.connect(lambda msg: QMessageBox.critical(
            self, "Hata", f"Sahne analizi başarısız oldu:\n\n{msg}"))
        worker.finished.connect(lambda: self._scene_finished(worker, dialog))
        dialog.canceled.connect(worker.cancel)
        self._scene_worker = worker
        dialog.setValue(0)
        dialog.show()
        worker.start()

    def _scenes_ready(self, worker, times, duration):
        if worker.cancelled or worker.path != self.current_path:
            return
        self.scene_row.setVisible(self.chk_trim.isChecked())
        self.scene_row.layout().activate()
        self.scene_lane.set_scenes(times, duration)
        self.scene_lane.set_position(self._current_time())
        self._on_scene_selection()

    def _scene_finished(self, worker, dialog):
        if getattr(self, "_scene_worker", None) is worker:
            self._scene_worker = None
        dialog.blockSignals(True)
        dialog.close()
        dialog.deleteLater()

    def _reset_scenes(self):
        worker = getattr(self, "_scene_worker", None)
        if worker:
            worker.cancel()
            worker.wait(3000)
            self._scene_worker = None
        self.scene_lane.reset()
        self.scene_row.hide()

    def _on_scene_selection(self):
        self.trim_bar.scenes = self.scene_lane.selected_segments()
        self.trim_bar.update()
        self._update_cut_info()

    def _scene_jump(self, t):
        try:
            self.player.pause = True
        except Exception:
            pass
        self.seek_exact(t, "absolute")

    def _scene_dragging(self, t):
        now = time.monotonic()
        if now - getattr(self, "_last_live_seek", 0.0) >= 0.1:
            self._last_live_seek = now
            self._scene_jump(t)

    def _update_cut_info(self):
        segments = self._cut_segments()
        total = sum(b - a for a, b in segments)
        parts = []
        if segments:
            parts.append(f"{len(segments)} parça, toplam {fmt_time_hms(total)}")
        if self.trim_bar.mark is not None:
            parts.append(f"İşaret: {fmt_time_hms(self.trim_bar.mark)}")
        if not parts and self.scene_lane.count():
            parts.append(f"{self.scene_lane.count()} sahne bulundu")
        self.lbl_cut_info.setText("  |  ".join(parts) or "Parça seçilmedi")

    # ------------------------------------------------------------------ #
    #  FİLM ŞERİDİ mantığı
    # ------------------------------------------------------------------ #
    # Adım boyutları (saniye); 0 = tam 1 kare (videonun kare hızından).
    FILM_STEPS = [0, 0.5, 1.0, 5.0, 30.0, 120.0]

    def _film_step_seconds(self):
        return self.FILM_STEPS[self._film_step_idx] or self._frame_seconds()

    def _film_step_text(self):
        s = self.FILM_STEPS[self._film_step_idx]
        return "1 kare" if s == 0 else f"{s:g} sn"

    def _film_wheel(self, direction):
        try:
            self.player.pause = True
        except Exception:
            pass
        self.seek_exact(self._film_step_seconds() * direction)

    def _film_pick(self, t):
        try:
            self.player.pause = True
        except Exception:
            pass
        self.seek_exact(t, "absolute")

    def _film_zoom(self, direction):
        # direction +1 = daha ince adım (liste başına doğru)
        self._film_step_idx = max(0, min(len(self.FILM_STEPS) - 1,
                                         self._film_step_idx - direction))
        self._refresh_filmstrips()

    def _schedule_film_refresh(self, *_):
        if self.chk_trim.isChecked():
            self._film_timer.start()  # tekerlek hızlı dönerken sadece sonuncuya göre çalış

    def _cancel_thumb_workers(self):
        self._film_timer.stop()
        for w in list(self._thumb_workers):
            w.cancel()

    def _refresh_filmstrips(self):
        if not self.chk_trim.isChecked() or not self.current_path or self.player is None:
            return
        try:
            duration = float(self.player.duration or 0)
        except Exception:
            duration = 0.0
        if duration <= 0:
            return
        strip = self.filmstrip_row
        strip._title = self._film_step_text()
        strip.set_view(self._current_time() or 0.0, self._film_step_seconds(), duration)

        if len(self._thumb_cache) > 600:
            self._thumb_cache.clear()

        jobs, seen = [], set()
        for t in strip.ordered_valid_times():
            k = FilmStrip.key(t)
            if k not in self._thumb_cache and k not in seen:
                seen.add(k)
                jobs.append((0, t))

        for w in list(self._thumb_workers):
            w.cancel()
        if not jobs:
            return
        worker = ThumbWorker(self.current_path, jobs, max(0.0, duration - 0.12))
        worker.thumb_ready.connect(self._on_thumb_ready)
        worker.finished.connect(lambda w=worker: self._thumb_worker_done(w))
        self._thumb_workers.append(worker)
        worker.start()

    def _thumb_worker_done(self, worker):
        if worker in self._thumb_workers:
            self._thumb_workers.remove(worker)

    def _on_thumb_ready(self, _strip_id, t, data):
        pm = QPixmap()
        if pm.loadFromData(data):
            self._thumb_cache[FilmStrip.key(t)] = pm
            self.filmstrip_row.update()

    def closeEvent(self, event):
        if not self._ls_confirm_close():      # kayıt sürüyorsa kapatmaya izin verme
            event.ignore()
            return
        self._reset_scenes()
        self._cleanup_burn()
        running = getattr(self, "_lossless_thread", None)
        if running and running.isRunning():
            running.cancel()
            running.wait(5000)
        self._cmp_shutdown()
        if self._audio_sync_win is not None:
            self._audio_sync_win.shutdown()
        self._cancel_live_workers(wait_ms=3000)
        self._cancel_thumb_workers()
        for w in list(self._thumb_workers):
            w.wait(1500)
        super().closeEvent(event)

    def _compute_display_rect(self) -> QRect:
        if not self.native_w or not self.native_h:
            return QRect()
        # En-boy oranı override'ı aktifse görüntülenen boyut (döndürmeden
        # önce) yükseklik sabit, genişlik = yükseklik * oran olur.
        base_w, base_h = self.native_w, self.native_h
        ar = self._aspect_override_ratio()
        if ar:
            base_w = base_h * ar
        # 90°/270° boyutları YER DEĞİŞTİRİR (genişlik<->yükseklik);
        # 0° ve 180° boyutları AYNI kalır (sadece görüntü çevrilir).
        if self._rotation_mode() in ("cw", "ccw"):
            disp_w, disp_h = base_h, base_w
        else:
            disp_w, disp_h = base_w, base_h
        ww, wh = self.video_frame.width(), self.video_frame.height()
        if ww <= 0 or wh <= 0 or disp_w <= 0 or disp_h <= 0:
            return QRect()
        scale = min(ww / disp_w, wh / disp_h)
        show_w, show_h = disp_w * scale, disp_h * scale
        x = (ww - show_w) / 2
        y = (wh - show_h) / 2
        return QRect(int(x), int(y), int(show_w), int(show_h))

    def _update_video_rect(self):
        self.crop_overlay.set_video_rect(self._compute_display_rect())
        self._update_dim_label()

    def _compute_crop_rect(self):
        """Kırpma dikdörtgenini ORİJİNAL (döndürülmemiş) video piksel
        uzayında (x, y, w, h) olarak döndürür - ffmpeg crop filtresi bu
        uzayda çalışır, transpose/180° filtresi zincirde SONRA uygulanır."""
        if not self.native_w or not self.native_h:
            return None
        ratio = self.crop_overlay.crop_ratio()
        if ratio is None:
            return None
        rx_r, ry_r, rw_r, rh_r = ratio

        mode = self._rotation_mode()
        if mode in ("cw", "ccw"):
            disp_w, disp_h = self.native_h, self.native_w
        else:
            disp_w, disp_h = self.native_w, self.native_h
        rx, ry = rx_r * disp_w, ry_r * disp_h
        rw, rh = rw_r * disp_w, rh_r * disp_h

        w0, h0 = self.native_w, self.native_h

        if mode == "none":
            x, y, w, h = rx, ry, rw, rh
        elif mode == "cw":
            # 90° saat yönü: orijinal -> ekran dönüşümünün tersi
            x = ry
            y = h0 - rx - rw
            w = rh
            h = rw
        elif mode == "ccw":
            # 90° saat yönü tersi (270°)
            x = w0 - ry - rh
            y = rx
            w = rh
            h = rw
        else:
            # 180° (tepetaklak): her iki eksen de ters çevrilir, boyutlar
            # AYNI kalır (genişlik<->yükseklik yer değiştirmez).
            x = w0 - rx - rw
            y = h0 - ry - rh
            w = rw
            h = rh

        x, y = max(0, int(x)), max(0, int(y))
        w, h = int(w), int(h)
        w -= w % 2
        h -= h % 2
        if x + w > w0:
            x -= (x + w - w0)
        if y + h > h0:
            y -= (y + h - h0)
        x, y = max(0, x), max(0, y)
        return x, y, w, h

    def _update_dim_label(self):
        if not self.chk_crop.isChecked():
            self.lbl_dim.hide()
            return
        dims = self._compute_crop_rect()
        if not dims:
            self.lbl_dim.hide()
            return
        _, _, w, h = dims
        out_w, out_h = (h, w) if self._rotation_mode() in ("cw", "ccw") else (w, h)
        ratio = aspect_ratio_str(out_w, out_h)
        self.lbl_dim.setText(f"{out_w} x {out_h}  ({ratio})")
        self.lbl_dim.adjustSize()
        self.lbl_dim.show()
        self.lbl_dim.raise_()

    # ------------------------------------------------------------------ #
    #  Bitrate okuma (ffprobe) - video_studio.py
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    #  Dışa aktarımda SADECE seçili video + seçili ses izini eşliyoruz.
    #  Neden: -map hiç belirtilmezse ffmpeg kendi "en iyi" akışı seçme
    #  sezgisiyle bir iz seçer - çoklu ses izli (İngilizce stereo + 5.1 +
    #  Atmos/TrueHD gibi) MKV dosyalarında bu çoğunlukla oynatıcıda dinlemek
    #  istediğiniz iz DEĞİL, en çok kanala sahip iz (ör. Atmos) olur; bu izin
    #  "-c:a copy" ile kopyalanması bazı durumlarda ffmpeg'i başarısız
    #  ediyor. Kullanıcının player'da seçtiği ses izini mpv'nin bildirdiği
    #  "ff-index" (ffmpeg'in "-map 0:<N>" ile anladığı ham akış numarası)
    #  üzerinden doğrudan eşleyerek bunu garanti altına alıyoruz.
    # ------------------------------------------------------------------ #
    def _get_export_stream_maps(self):
        tracks = self._last_tracks or []
        video_ff = None
        for t in tracks:
            if t.get("type") == "video" and t.get("selected"):
                video_ff = t.get("ff-index")
                break

        selected_audio_id = self.audio_combo.currentData()
        audio_ff = None
        for t in tracks:
            if t.get("type") == "audio" and t.get("id") == selected_audio_id:
                audio_ff = t.get("ff-index")
                break

        maps = [
            "-map", f"0:{video_ff}" if video_ff is not None else "0:v:0",
            "-map", f"0:{audio_ff}" if audio_ff is not None else "0:a:0?",
            # Altyazılar varsa oldukları gibi (kopyalanarak) taşınır; -map
            # hiç belirtilmediğinde ffmpeg zaten benzer şekilde davranıyordu,
            # bu davranışı koruyoruz. "?" işareti, hiç altyazı yoksa
            # ffmpeg'in hata vermeden devam etmesini sağlar.
            "-map", "0:s?", "-c:s", "copy",
        ]
        if getattr(self, "_burn_dir", None):
            del maps[4:]
        return maps

    def _joined_maps(self, count, video_filters):
        """Parçaları uç uca ekleyen filtre grafiği. Altyazı akışları bu
        yolda taşınamaz."""
        maps = self._get_export_stream_maps()
        video = maps[1]
        has_audio = any(t.get("type") == "audio" for t in self._last_tracks or [])
        audio = maps[3].rstrip("?") if has_audio else None
        graph, pads = [], ""
        for i in range(count):
            graph.append(f"[{i}:{video.split(':', 1)[1]}]setpts=PTS-STARTPTS[v{i}]")
            pads += f"[v{i}]"
            if audio:
                graph.append(f"[{i}:{audio.split(':', 1)[1]}]asetpts=PTS-STARTPTS[a{i}]")
                pads += f"[a{i}]"
        graph.append(f"{pads}concat=n={count}:v=1:a={1 if audio else 0}[vc]"
                     + ("[ac]" if audio else ""))
        graph.append(f"[vc]{','.join(video_filters) or 'null'}[vout]")
        out = ["-filter_complex", ";".join(graph), "-map", "[vout]"]
        if audio:
            out += ["-map", "[ac]"]
        return out

    def _get_source_bitrate(self, path):
        def probe(entries):
            try:
                out = subprocess.check_output(
                    [FFPROBE, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", entries, "-of", "default=noprint_wrappers=1:nokey=1", path],
                    creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
                ).strip().splitlines()
                for v in out:
                    if v.isdigit():
                        return int(v)
            except Exception:
                return None
            return None

        rate = probe("stream=bit_rate")
        if not rate:
            try:
                out = subprocess.check_output(
                    [FFPROBE, "-v", "error", "-show_entries", "format=bit_rate",
                     "-of", "default=noprint_wrappers=1:nokey=1", path],
                    creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
                ).strip()
                if out.isdigit():
                    rate = int(out)
            except Exception:
                rate = None
        return rate

    # ------------------------------------------------------------------ #
    #  Tarama tipi (interlaced/progressive) okuma (ffprobe)
    # ------------------------------------------------------------------ #
    def _get_source_field_order(self, path):
        """Kaynağın alan sırasını döndürür: 'tff' (üstten taramalı),
        'bff' (alttan taramalı) ya da progressive/bilinmiyor ise None.
        ffprobe 'field_order' alanı tipik olarak "tt"/"tb" (top field
        first) ya da "bb"/"bt" (bottom field first) ya da "progressive"
        değerlerinden birini döndürür."""
        try:
            out = subprocess.check_output(
                [FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=field_order",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
            ).strip().lower()
        except Exception:
            return None
        if out.startswith("t"):
            return "tff"
        if out.startswith("b"):
            return "bff"
        return None  # "progressive", "unknown" ya da boş çıktı

    def _get_source_fps(self, path):
        """Kaynağın kare hızını ffmpeg'in anlayacağı kesirli metin olarak
        döndürür (ör. '25/1', '30000/1001'), ya da okunamıyorsa None.
        Kesirli haliyle kullanmak, ondalık yuvarlamadan (ör. 29.97'yi
        29.970000 gibi yazıp uzun videolarda ses/görüntü kaymasına yol
        açmaktan) kaçınır. Taramayı korurken bunu ffmpeg'e AÇIKÇA
        bildirmek gerekiyor: aksi halde x264 MBAFF (interlaced) modunda
        çıktıya net bir sabit kare hızı (CFR) damgalanmıyor, bu yüzden
        MediaInfo gibi araçlar "Frame rate mode: Variable" gösterip
        somut bir fps değeri vermiyor - içerik aslında sabit hızda olsa
        bile."""
        try:
            out = subprocess.check_output(
                [FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=r_frame_rate",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
            ).strip()
        except Exception:
            return None
        if not out or out in ("0/0", "N/A"):
            return None
        return out

    def _get_source_bit_depth(self, path):
        """Kaynağın piksel derinliğini (8, 10, 12...) döndürür, okunamazsa
        8 varsayar. H.264 donanım kodlayıcılar (nvenc/qsv/amf) çoğu sürücüde
        10-bit+ girdiyi (çoğu HDR HEVC/AV1 içeriğin formatı) DESTEKLEMEZ -
        H.264 standardının "High 10" profili donanımda neredeyse hiç
        bulunmaz. Bu yüzden 10-bit+ kaynaklarda GPU'yu hiç DENEMEDEN
        doğrudan CPU'ya (libx264) gidiyoruz - aksi halde önce başarısız
        olması beklenen bir GPU denemesi için boşuna zaman kaybedilir,
        sonra zaten CPU ile baştan başlanır (net sonuç: iki kat bekleme)."""
        try:
            out = subprocess.check_output(
                [FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=bits_per_raw_sample,pix_fmt",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                creationflags=NO_WINDOW, text=True, encoding="utf-8", errors="replace",
            ).strip().splitlines()
        except Exception:
            return 8
        for line in out:
            line = line.strip()
            if line.isdigit() and int(line) > 0:
                return int(line)
        # bits_per_raw_sample boş dönmüş olabilir (bazı konteynerlerde
        # yazılmaz) - piksel formatı adından tahmin et (ör. "yuv420p10le").
        for line in out:
            if "10le" in line or "10be" in line:
                return 10
            if "12le" in line or "12be" in line:
                return 12
        return 8

    # ------------------------------------------------------------------ #
    #  DIŞA AKTARMA (tek ffmpeg çağrısında kırpma + döndürme) - video_studio.py
    # ------------------------------------------------------------------ #
    def do_lossless_export(self):
        if not self.current_path or not self.native_w:
            return
        if getattr(self, "_lossless_worker", None):
            return
        segments = self._cut_segments() if self.chk_trim.isChecked() else []
        problem = None
        if self.chk_burn.isChecked():
            problem = ("Altyazı gömmek görüntüyü yeniden kodlamayı gerektirir. "
                       "\"Altyazıyı göm\" işaretini kaldır ya da \"Dışa aktar\"ı kullan.")
        elif self.chk_rotate.isChecked() or self.chk_crop.isChecked():
            problem = ("Döndürme ve kırpma görüntüyü yeniden kodlamayı gerektirir. "
                       "Kayıpsız için bu ikisinin işaretini kaldır ya da "
                       "\"Dışa aktar\"ı kullan.")
        elif not segments:
            problem = "Önce Kes modunda en az bir parça seç."
        elif not check_ffmpeg():
            problem = "ffmpeg bulunamadı."
        if problem:
            QMessageBox.information(self, "Kayıpsız", problem)
            return
        try:
            self.player.pause = True
        except Exception:
            pass

        maps = self._get_export_stream_maps()
        has_audio = any(t.get("type") == "audio" for t in self._last_tracks or [])
        video = maps[1].split(":", 1)[1]
        audio = maps[3].rstrip("?").split(":", 1)[1] if has_audio else None
        base, ext = os.path.splitext(self.current_path)
        output = _numbered_path(base + "_kayipsiz", ext or ".mp4")

        worker = LosslessWorker(FFMPEG, FFPROBE, self.current_path, output,
                                segments, video, audio)
        dialog = QProgressDialog("Kayıpsız dışa aktarılıyor...", "İptal", 0, 100, self)
        dialog.setWindowTitle("Kayıpsız")
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        worker.progress.connect(lambda v: dialog.setValue(min(99, v)))
        dialog.canceled.connect(worker.cancel)

        def finished():
            self._lossless_worker = None
            dialog.blockSignals(True)
            dialog.close()
            dialog.deleteLater()

        def succeeded(exact, extra, clean):
            text = f"Kaydedildi:\n{output}\n\n"
            if exact:
                text += "Seçtiğin karelerden tam olarak kesildi."
            else:
                text += ("Bu videoda kareye tam kesim yapılamadı; parçalar en yakın "
                         f"anahtar kareden başlatıldı (toplam {extra:.1f} sn fazla).")
            if not clean:
                text += ("\n\nBirleşim yerlerinde görüntü bozulabilir. Kontrol et, "
                         "sorun varsa \"Dışa aktar\"ı kullan.")
            finished()
            QMessageBox.information(self, "Kayıpsız", text)

        def failed(message):
            finished()
            QMessageBox.critical(self, "Hata",
                                 f"Kayıpsız dışa aktarma başarısız oldu:\n\n{message}")

        worker.finished_ok.connect(succeeded)
        worker.finished_err.connect(failed)
        worker.finished.connect(
            lambda: worker.job.cancelled and finished())
        self._lossless_worker = worker
        self._lossless_thread = worker  # thread bitene kadar referans kalsın
        dialog.setValue(0)
        dialog.show()
        worker.start()

    def _setup_burn(self, segments, aspect):
        """Seçili altyazıyı gömmeye hazırlar; olmazsa uyarıp False döner."""
        sid = self.subtitle_combo.currentData()
        try:
            track = next((t for t in self.player.track_list
                          if t.get("type") == "sub" and t.get("id") == sid), None)
        except Exception:
            track = None
        if track is None:
            QMessageBox.information(self, "Altyazıyı göm",
                                    "Önce altyazı listesinden bir altyazı seç.")
            return False
        if (track.get("codec") or "") in BITMAP_SUBS:
            QMessageBox.information(
                self, "Altyazıyı göm",
                "Seçili altyazı resim tabanlı (PGS/VobSub); şimdilik yalnızca "
                "metin altyazılar (SRT, ASS vb.) gömülebiliyor.")
            return False
        if track.get("external"):
            source, stream = track.get("external-filename"), None
        else:
            source = os.path.abspath(self.current_path)
            stream = (track.get("ff-index"), track.get("codec"))
        try:
            delay = float(self.player.sub_delay or 0)
        except Exception:
            delay = 0.0
        self._burn_dir = tempfile.mkdtemp(prefix="uhf_altyazi_")
        try:
            found = _prepare_burn_ass(source, stream, self._burn_dir, segments, delay,
                                      self.sub_scale, self.sub_pos, aspect)
        except Exception as e:
            QMessageBox.critical(self, "Hata", f"Altyazı hazırlanamadı:\n\n{e}")
            return False
        if not found:
            QMessageBox.information(self, "Altyazıyı göm",
                                    "Seçtiğin bölümlerde altyazı satırı yok.")
        return found

    def _cleanup_burn(self):
        folder = getattr(self, "_burn_dir", None)
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
            self._burn_dir = None

    def do_export(self):
        if not self.current_path or not self.native_w:
            return
        try:
            self.player.pause = True
        except Exception:
            pass

        do_rotate = self.chk_rotate.isChecked()
        do_crop = self.chk_crop.isChecked() and self.crop_overlay.crop_ratio() is not None
        segments = self._cut_segments() if self.chk_trim.isChecked() else []
        do_trim = bool(segments)

        do_burn = self.chk_burn.isChecked()
        self._cleanup_burn()

        if not do_rotate and not do_crop and not do_trim and not do_burn:
            QMessageBox.information(self, "Bilgi",
                                     "Döndürme, kırpma, kesme ya da altyazı gömme "
                                     "seçili değil. Uygulanacak bir işlem yok.")
            return

        if not check_ffmpeg():
            QMessageBox.critical(
                self, "ffmpeg bulunamadı",
                "Dışa aktarım için ffmpeg gereklidir (PATH'te ya da bu dosyayla "
                "aynı klasörde bulunmalı)."
            )
            return

        # Kaynak taramalı (interlaced) mı? Döndürme YOKSA tarama tipini
        # (alan sırasını) doğrudan koruyoruz. HERHANGİ bir döndürmede
        # (90°/180°/270° fark etmez) artık "bob" deinterlace uyguluyoruz:
        # her alan kendi başına tam bir progressive kareye çevrilir (kare
        # hızı 2 katına çıkar) - weave'in aksine taraklanma (combing)
        # OLUŞMAZ. (Not: 180° için önce "tff/bff bayrağını ters çevirerek
        # taramalı kalsın" diye bir yol denendi; teoride doğru görünse de
        # pratikte decoder'larda "field order" hatasına - hareketin
        # sekmesine/atlamasına - yol açtığı görüldüğü için kaldırıldı.
        # Bob deinterlace daha az kod, daha güvenilir sonuç veriyor.)
        rotate_mode = self._rotation_mode() if do_rotate else None
        field_order = self._get_source_field_order(self.current_path)
        is_interlaced_source = field_order in ("tff", "bff")

        preserve_interlace = is_interlaced_source and not do_rotate
        bob_deinterlace = is_interlaced_source and do_rotate

        filters = []
        if bob_deinterlace:
            # yadif'i EN BAŞA koyuyoruz: transpose/crop'tan önce alanları
            # tam progressive karelere ayırıyor, böylece sonraki crop/
            # rotate filtreleri sıradan progressive görüntü üzerinde
            # çalışıyor - alan hizası (field parity) derdi kalmıyor.
            # deint=interlaced -> sadece gerçekten taramalı işaretli
            # kareleri işler, progressive kareye dokunmaz.
            filters.append("yadif=mode=send_field:parity=auto:deint=interlaced")
            self.status_label.setText(
                "Not: Döndürme + taramalı kaynak -> bob deinterlace "
                "uygulanıyor, çıktı progressive olacak ve kare hızı 2 katına çıkacak."
            )

        if do_crop:
            dims = self._compute_crop_rect()
            if not dims:
                return
            x, y, w, h = dims
            if preserve_interlace:
                if y % 2 != 0:
                    # Alan (field) hizasını bozmamak için üst kırpma
                    # sınırını çift satıra yuvarla (aksi halde tepe/alt
                    # alan sırası (tff/bff) değişebilir).
                    y -= 1
                if h % 4 != 0:
                    # libx264 taramalı (MBAFF/interlaced) kodlamada
                    # yüksekliğin 4'e bölünebilir olmasını zorunlu tutuyor
                    # ("height not divisible by 4" hatası); aksi halde
                    # kodlayıcı hiç açılamıyor ve export tamamen
                    # başarısız oluyor.
                    h -= h % 4
            if w < 2 or h < 2:
                QMessageBox.warning(self, "Hata", "Kırpma alanı çok küçük.")
                return
            filters.append(f"crop={w}:{h}:{x}:{y}")
        if do_rotate:
            mode = rotate_mode
            if mode == "cw":
                filters.append("transpose=1")
            elif mode == "ccw":
                filters.append("transpose=2")
            elif mode == "180":
                # ffmpeg'de tek adımlık "180°" filtresi yok; yatay+dikey
                # ayna (hflip+vflip) matematiksel olarak 180° döndürmenin
                # tam karşılığıdır ve boyutu değiştirmez.
                filters.append("hflip")
                filters.append("vflip")

        if do_burn:
            # Döndürme/kırpmadan SONRA eklenir: yazı düz ve kadrajın içinde kalır
            aspect = self.native_w / self.native_h
            if do_crop:
                aspect = w / h
            if rotate_mode in ("cw", "ccw"):
                aspect = 1 / aspect
            if not self._setup_burn(segments, aspect):
                return
            filters.append("ass=burn.ass")

        base, ext = os.path.splitext(os.path.abspath(self.current_path))
        ext = ext if ext else ".mp4"
        suffix = (
            ("_cropped" if do_crop else "")
            + ("_rotated" if do_rotate else "")
            + ("_kesildi" if do_trim else "")
            + ("_altyazili" if do_burn else "")
        )
        output_path = _numbered_path(base + suffix, ext)

        # Sonraki export'ta (ya da donanım kodlayıcı başarısız olup CPU'ya
        # düşerken) tekrar kullanmak için sakla.
        self._export_filters = filters
        self._export_output_path = output_path
        self._export_preserve_interlace = preserve_interlace
        self._export_field_order = field_order if preserve_interlace else None
        self._export_segments = segments

        # Donanım kodlayıcılarda (nvenc/qsv/amf) taramalı (interlaced)
        # kodlama VE 10-bit+ (çoğu HDR HEVC/AV1 kaynağı) girdi desteği
        # güvenilir/tutarlı değil; bu durumlarda GPU'yu hiç denemeden
        # doğrudan libx264 (CPU) yoluna gidiyoruz - aksi halde önce
        # başarısız olması beklenen bir GPU denemesi için boşuna
        # beklenir, sonra zaten CPU ile baştan başlanır.
        bit_depth = self._get_source_bit_depth(self.current_path)
        hw_encoder = detect_hw_encoder()
        use_hw = bool(hw_encoder) and not preserve_interlace and bit_depth <= 8
        self._start_export(filters, output_path, use_hw=use_hw)

    def _build_export_cmd(self, filters, output_path, use_hw: bool):
        """ffmpeg komutunu oluşturur. use_hw=True ve bir donanım kodlayıcı
        tespit edildiyse GPU kodlama dener; aksi halde (ya da GPU kodlama
        çalışma anında başarısız olup CPU'ya düşüldüyse) yazılımsal
        libx264 kullanılır. Donanım yolu yalnızca kaynak bitrate'i
        bilindiğinde kullanılır - kalite (crf) modu yalnızca libx264'te
        güvenilir şekilde çalışır."""
        bitrate = self._get_source_bitrate(self.current_path)
        hw_encoder = detect_hw_encoder() if use_hw else None

        # KESME (trim): İKİ AŞAMALI seek kullanıyoruz.
        #   1) "-ss" -i'DEN ÖNCE (girdi/input seek) -> ffmpeg en yakın
        #      anahtar kareye HIZLICA atlar, dosyanın başından o ana kadar
        #      TÜM kareleri çözümlemek ZORUNDA KALMAZ. Uzun bir filmde
        #      geç bir dakikadan kesim yaparken bekleme süresini saniyelere
        #      indiren asıl kısım burası.
        #   2) İkinci küçük "-ss" -i'DEN SONRA (çıktı/output seek) -> 1.
        #      adımdaki anahtar kareyle gerçek hedef an arasındaki birkaç
        #      saniyelik farkı KARE HASSASİYETİYLE kapatır. Zaten yeniden
        #      kodladığımız için bu küçük parçayı çözmek neredeyse anlık.
        segments = getattr(self, "_export_segments", [])
        joined = len(segments) > 1
        cmd = [FFMPEG, "-y"]
        if segments:
            # NOT: Daha önce burada "-ss BÜYÜK -i dosya -ss KÜÇÜK" şeklinde
            # iki aşamalı bir seek vardı ("hızlı kabaca atla + ince ayarla"
            # tekniği). Bu, video AKIŞINI OLDUĞU GİBİ KOPYALAYARAK (-c copy)
            # kesen durumlar için gereklidir - ama biz zaten HER ZAMAN
            # görüntüyü yeniden kodluyoruz (crop/rotate filtreleri var).
            # Yeniden kodlarken ffmpeg'in TEK bir "-ss" (girdi tarafında)
            # kullanımı da hem HIZLIDIR (en yakın anahtar kareye dosyanın
            # başından hiç okumadan atlar) HEM DE KARE HASSASİYETİNDEDİR
            # (o anahtar kareden hedef ana kadar kareleri çözüp atar).
            # İki aşamalı yöntem, kaynağa/konteynere göre birkaç saniye
            # ERKEN başlama hatasına yol açabiliyordu - tek aşamalı seek
            # bunu ortadan kaldırır.
            # Her parça, aynı dosyanın ayrı bir girdisi olarak açılır
            for start, end in segments:
                # 2 ms pay: yuvarlama yüzünden sahnenin ilk karesi düşmesin
                cmd += ["-ss", f"{max(0.0, start - 0.002):.3f}", "-t", f"{end - start:.3f}",
                        "-i", self.current_path]
        else:
            cmd += ["-i", self.current_path]

        video_filters = list(filters)
        if hw_encoder and bitrate:
            # Güvenlik önlemi: bit derinliği tespiti yanlış çıksa bile
            # (ör. beklenmedik bir konteyner/etiketleme durumunda),
            # donanım kodlayıcıya giden görüntüyü filtre zincirinde
            # AÇIKÇA 8-bit'e çeviriyoruz. Sondaki "-pix_fmt" çıktı
            # seçeneğine güvenmek yerine bunu filtergraph içinde yapmak,
            # donanım kodlayıcılarla ilgili format uyumsuzluğu
            # hatalarını daha güvenilir şekilde önlüyor.
            video_filters.append("format=yuv420p")
        if joined:
            cmd += self._joined_maps(len(segments), video_filters)
        else:
            if video_filters:
                cmd += ["-filter:v", ",".join(video_filters)]
            cmd += self._get_export_stream_maps()

        if hw_encoder and bitrate:
            bufsize = bitrate * 2
            cmd += ["-c:v", hw_encoder, "-b:v", str(bitrate),
                    "-maxrate", str(bitrate), "-bufsize", str(bufsize)]
            if hw_encoder == "h264_nvenc":
                cmd += ["-rc:v", "vbr", "-preset", "p4"]
        elif bitrate:
            bufsize = bitrate * 2
            cmd += ["-c:v", "libx264", "-b:v", str(bitrate), "-minrate", str(bitrate),
                    "-maxrate", str(bitrate), "-bufsize", str(bufsize), "-preset", "medium"]
        else:
            cmd += ["-c:v", "libx264", "-crf", "16", "-preset", "slow"]

        # Tarama tipini (interlaced) koruma: sadece libx264 yolunda (donanım
        # kodlayıcılarda güvenilir değil, do_export() zaten bu durumda
        # use_hw=False gönderiyor). "-flags +ildct+ilme" x264'e alan bazlı
        # (field-based) DCT/hareket kestirimi yaptırır, "-x264opts tff/bff"
        # ise çıktı bitakışına doğru alan sırasını (SEI/VUI) yazar; aksi
        # halde x264 varsayılan olarak progressive kodlar.
        field_order = getattr(self, "_export_field_order", None)
        if self._export_preserve_interlace and field_order in ("tff", "bff") and not (hw_encoder and bitrate):
            cmd += ["-flags:v", "+ildct+ilme",
                    "-x264opts", "tff=1" if field_order == "tff" else "bff=1"]
            # x264 MBAFF (interlaced) modunda kare hızını açıkça
            # belirtmezsek, çıktıya net bir CFR (sabit kare hızı) bilgisi
            # yazılmıyor ve MediaInfo gibi araçlar "Frame rate mode:
            # Variable" gösterip somut bir fps değeri veremiyor. Kaynağın
            # kare hızını okuyup hem -r ile hem de -fps_mode cfr ile
            # zorluyoruz ki çıktıda net ve doğru fps bilgisi olsun.
            source_fps = self._get_source_fps(self.current_path)
            if source_fps:
                cmd += ["-r", source_fps]
            cmd += ["-fps_mode", "cfr"]

        # Birleştirilen ses yeniden kodlanmak zorunda, tek parçada kopyalanır
        audio = ["-c:a", "aac", "-b:a", "256k"] if joined else ["-c:a", "copy"]
        cmd += ["-pix_fmt", "yuv420p", *audio, "-map_metadata", "0"]
        if segments:
            cmd += ["-map_chapters", "-1"]
        cmd.append(output_path)
        return cmd, bool(hw_encoder and bitrate)

    def _start_export(self, filters, output_path, use_hw: bool):
        cmd, used_hw = self._build_export_cmd(filters, output_path, use_hw)
        self._export_used_hw = used_hw
        self._export_cancelled = False

        self.progress = QProgressDialog("Video işleniyor, lütfen bekleyin...", "İptal", 0, 0, self)
        self.progress.setWindowTitle("Dışa Aktar")
        self.progress.setWindowModality(Qt.WindowModal)
        self.progress.setMinimumDuration(0)
        self.progress.canceled.connect(self._cancel_export)

        self.worker = ExportWorker(cmd, output_path, getattr(self, "_burn_dir", None))
        self.worker.finished_ok.connect(self._export_done)
        self.worker.finished_err.connect(self._export_failed)
        self.worker.start()
        self.progress.show()

    def _cancel_export(self):
        # Kullanıcı BİLEREK iptal etti - bu bir hata değil. İşaretliyoruz
        # ki hem yanlış "başarısız oldu" mesajı çıkmasın, hem de GPU->CPU
        # otomatik tekrar deneme mekanizması burada YANLIŞLIKLA devreye
        # girip export'u istemeden CPU ile baştan başlatmasın.
        self._export_cancelled = True
        if self.worker:
            self.worker.cancel()

    def _export_done(self, output_path):
        self._cleanup_burn()
        if self.progress:
            # close() "canceled" sinyali de yollar; iptal sanılmasın
            self.progress.blockSignals(True)
            self.progress.close()
        QMessageBox.information(self, "Tamamlandı", f"Video başarıyla kaydedildi:\n{output_path}")

    def _export_failed(self, message):
        if self.progress:
            # close() "canceled" sinyali de yollar; iptal sanılmasın
            self.progress.blockSignals(True)
            self.progress.close()
        if getattr(self, "_export_cancelled", False):
            self.status_label.setText("Dışa aktarma iptal edildi.")
            return
        # GPU kodlama listede görünse bile o bilgisayarda gerçekten
        # çalışacağının garantisi yok (sürücü sorunu vb.) - başarısız
        # olduysa kullanıcıyı hiç rahatsız etmeden CPU ile sessizce
        # tekrar deniyoruz.
        if getattr(self, "_export_used_hw", False):
            self.status_label.setText("GPU ile kodlama başarısız oldu, CPU ile tekrar deneniyor…")
            self._start_export(self._export_filters, self._export_output_path, use_hw=False)
            return
        QMessageBox.critical(self, "Hata", f"İşlem başarısız oldu:\n\n{message}")



def main():
    # "--selftest [rapor.txt]": pencere açmadan paketin eksiksiz olduğunu sınar (derle.py kullanır)
    if "--selftest" in sys.argv:
        import engine_check
        rest = sys.argv[sys.argv.index("--selftest") + 1:]
        sys.exit(engine_check.run(rest[0] if rest else None, LIVE, FFMPEG, FFPROBE))

    # Windows görev çubuğunda uygulamanın KENDİ simgesiyle ve ayrı bir
    # uygulama olarak görünmesi için (aksi halde python/genel grup altında
    # toplanıp simge kaybolabiliyor). QApplication'dan ÖNCE çağrılmalı.
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "UHF.VideoStudioPlayer.1"
            )
        except Exception:
            pass

    # Windows ekran ölçeklendirmesi (%125/%150...) ile yazıların/ikonların büyüyüp düğmelerin
    # sabit piksel genişliğinde kesilmesini önler: Qt5'te varsayılan olarak yazı tipleri sistem
    # DPI'sına göre büyür ama setFixedWidth(...) gibi piksel değerleri büyümez. Yüksek-DPI
    # ölçekleme açılınca HER ŞEY aynı oranda ölçeklenir. QApplication'dan ÖNCE çağrılmalı.
    try:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        if hasattr(QApplication, "setHighDpiScaleFactorRoundingPolicy"):     # Qt >= 5.14
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)             # 125%/150% olduğu gibi
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(resource_path("icon.ico")))
    win98.apply_theme(app)

    # Komut satırı: [video] [--new-window] [--stream URL [--referer R] [--ua UA]]
    # --new-window: tek-örnek kontrolünü atlar (kayıt sürerken açılan ayrı pencere).
    candidate = None
    standalone = False
    s_url = s_ref = s_ua = ""
    _argv = sys.argv[1:]
    _i = 0
    while _i < len(_argv):
        _a = _argv[_i]
        if _a == "--new-window":
            standalone = True
        elif _a in ("--stream", "--referer", "--ua") and _i + 1 < len(_argv):
            _i += 1
            if _a == "--stream":
                s_url = _argv[_i]
            elif _a == "--referer":
                s_ref = _argv[_i]
            else:
                s_ua = _argv[_i]
        elif candidate is None and os.path.isfile(_a):
            candidate = _a
        _i += 1

    # --- Tek örnek (single instance) kontrolü ---------------------------
    # Video dosyaları bu uygulamayla ilişkilendirildiğinde, kullanıcı her
    # video dosyasına çift tıkladığında işletim sistemi YENİ bir işlem
    # başlatır. Zaten çalışan bir örnek varsa bu yeni işlem, dosya yolunu
    # ona bir yerel soket üzerinden iletip HEMEN kendi kapanır; böylece
    # hep TEK pencere kalır ve yeni video o pencerenin ÜZERİNE açılır.
    probe_sock = QLocalSocket()
    if not standalone:
        probe_sock.connectToServer(SINGLE_INSTANCE_KEY)
    if not standalone and probe_sock.waitForConnected(200):
        payload = candidate if candidate else "__FOCUS__"
        probe_sock.write(payload.encode("utf-8"))
        probe_sock.flush()
        probe_sock.waitForBytesWritten(500)
        probe_sock.disconnectFromServer()
        return  # bu işlem burada sonlanır; yeni pencere AÇILMAZ
    probe_sock.abort()

    # NOT: Açılışta check_ffmpeg() ÇAĞRILMIYOR (subprocess başlatıp açılışı
    # yavaşlatıyordu). ffmpeg kontrolü zaten do_export() içinde yapılıyor.

    win = VideoStudioPlayer()
    win.show()
    win.setFocus()

    # Bu örnek "birincil" örnek oldu: gelecekteki dosya açma isteklerini
    # (yeni video çift tıklamalarını) dinlemek için yerel sunucuyu kur.
    # removeServer(): önceki bir çökme yüzünden isim kalıntısı kalmışsa
    # temizler; aksi halde listen() sessizce başarısız olabilir.
    # (Ayrı pencere --new-window ile açıldıysa sunucu KURULMAZ: aksi halde
    # kayıt yapan asıl pencerenin yerel soketini çalardı.)
    server = QLocalServer()
    if not standalone:
        QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
        server.listen(SINGLE_INSTANCE_KEY)

    def _handle_new_connection():
        client = server.nextPendingConnection()
        if not client:
            return
        if client.bytesAvailable() == 0:
            client.waitForReadyRead(300)
        data = bytes(client.readAll()).decode("utf-8", errors="ignore").strip()
        client.disconnectFromServer()
        win.activate_and_focus()
        if data and data != "__FOCUS__" and os.path.isfile(data):
            win.open_file(data)

    server.newConnection.connect(_handle_new_connection)
    # Referansları canlı tut (yerel değişkenler fonksiyon bitince silinip
    # çöp toplanmasın diye pencereye iliştiriyoruz).
    win._single_instance_server = server

    # Windows dosya ilişkilendirmesi (bir video dosyasına çift tıklayınca)
    # uygulamayı "UHF.exe C:\...\video.mp4" şeklinde, dosya yolunu
    # komut satırı argümanı olarak vererek çalıştırır. Bunu okuyup otomatik
    # açmazsak pencere açılır ama hiçbir video yüklenmez.
    if candidate:
        win.open_file(candidate)

    if s_url:
        # mpv biraz geç kurulabilir: hazır olunca yayını aç.
        _tries = [0]

        def _open_stream_when_ready():
            if win.player is None and _tries[0] < 50:
                _tries[0] += 1
                QTimer.singleShot(200, _open_stream_when_ready)
            else:
                win.open_stream(s_url, s_ref, s_ua)
        QTimer.singleShot(200, _open_stream_when_ready)

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
