# -*- coding: utf-8 -*-
"""
Karşılaştırma (A/B) modu - UHF Player
-------------------------------------
İki videoyu (ör. 1 = orijinal, 2 = upscale) AYNI zamanda, AYNI karede, aynı
ekran alanında tutar. Tab ile 1 ↔ 2 geçilir; yakınlaşınca sol tık sürükleyerek kaydırılır.

Nasıl çalışır?
  - 1 numaralı video mevcut oynatıcıdır (self.player / self.video_frame).
  - 2 numaralı video için ikinci bir mpv (self.player2) kurulur ve
    video_frame2 adlı, video_frame'in TAM ÜZERİNE binen ikinci bir native
    pencereye bağlanır.
  - Hangisinin görüneceği, iki native pencerenin raise_() sırasıyla
    değiştirilir (anlık; dosya yüklemek ya da gizle/göster gerekmez).
  - 2 numaralı video HER ZAMAN 1'in ekrandaki dikdörtgenine (aynı boyut,
    aynı en-boy oranı, aynı yakınlaştırma/kaydırma) oturtulur; böylece aynı
    piksel bölgesine bakıyorsunuz. Yakınlaştırma ikisine birlikte uygulanır.
  - 1 ana saattir. 2 sessizdir ve 1'i izler: duraklatılmışken kare
    hassasiyetinde (exact seek) aynı zamana alınır, oynarken küçük sapmalar
    hız ayarıyla, büyük sapmalar atlayarak düzeltilir.

Kullanım (mod açıkken):
    Tab ............ 1 ↔ 2 geçiş
    Ctrl + tekerlek  yakınlaştır / uzaklaştır (ikisine birlikte)
    Sol tık sürükle  yakınlaşmışken görüntüyü kaydır (ikisine birlikte)
"""

import os
import sys
import time

from PyQt5.QtCore import Qt, QTimer, QPoint, QRect, pyqtSignal
from PyQt5.QtGui import QPainter, QColor, QFont, QCursor
from PyQt5.QtWidgets import QLabel, QWidget, QHBoxLayout, QFileDialog, QApplication

CMP_SCALE = "lanczos"          # iki oynatıcıya da AYNI ölçekleyici uygulanır
CMP_ZOOM_STEP = 0.5            # log2 cinsinden (0.5 -> her basışta ~1.41x)
CMP_ZOOM_MAX = 5.0             # 2**5 = 32x
CMP_POLL_MS = 15               # sol tuş sürükleme kontrolü
CMP_VIDEO_FILTER = "Video Dosyaları (*.mp4 *.mov *.mkv *.avi *.m4v *.webm)"

CMP_HINT = ("Karşılaştırma: Tab = 1 ↔ 2  ·  Ctrl + tekerlek = yakınlaştır  ·  "
            "sol tık sürükle = kaydır")


def _left_button_down():
    """Sol (mantıksal) fare tuşu şu an fiziksel olarak basılı mı?
    Windows'ta mpv'nin child penceresi fare olaylarını Qt'den saklayabildiği
    için GetAsyncKeyState kullanılır. Belirlenemezse None döner."""
    if sys.platform == "win32":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            swapped = bool(user32.GetSystemMetrics(23))  # SM_SWAPBUTTON
            vk = 0x02 if swapped else 0x01
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return None
    return None


class CompareSlot(QLabel):
    """Karşılaştırma panelindeki '1' / '2' yuvası: video sürükle-bırak ya da tıkla-seç."""
    dropped = pyqtSignal(str)
    clicked = pyqtSignal()

    def __init__(self, num, parent=None):
        super().__init__(parent)
        self.num = num
        self._path = None
        self._active = False
        self.setAcceptDrops(True)
        self.setMinimumHeight(34)
        self.setMinimumWidth(80)
        self.setCursor(Qt.PointingHandCursor)
        self._restyle()
        self._refresh_text()

    def set_path(self, path):
        self._path = path
        self.setToolTip(path or "")
        self._refresh_text()

    def set_active(self, active):
        if active != self._active:
            self._active = active
            self._restyle()

    def _restyle(self):
        # seçili yuva: çökük + beyaz; diğeri: kabartma gri
        edge = ("#808080 #ffffff #ffffff #808080" if self._active
                else "#ffffff #404040 #404040 #ffffff")
        bg = "#ffffff" if self._active else "#c0c0c0"
        self.setStyleSheet(
            "QLabel{padding:3px 8px;border-style:solid;border-width:2px;"
            f"border-color:{edge};background:{bg};color:black;}}"
        )

    def _refresh_text(self):
        if self._path:
            name = os.path.basename(self._path)
            avail = max(40, self.width() - 40)
            name = self.fontMetrics().elidedText(name, Qt.ElideMiddle, avail)
            self.setText(f"<b>{self.num}</b>&nbsp;&nbsp;{name}")
        else:
            self.setText(f"<b>{self.num}</b>&nbsp;&nbsp;<i>videoyu buraya sürükle (ya da tıkla)</i>")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_text()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        for u in event.mimeData().urls():
            p = u.toLocalFile()
            if p and os.path.isfile(p) and not p.lower().endswith(".srt"):
                event.acceptProposedAction()
                self.dropped.emit(p)
                return

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()


class CompareBadge(QWidget):
    """Video üzerinde köşede duran küçük '1' / '2' göstergesi. mpv native pencerelerinin
    üstünde görünebilmesi için (IdleSignalWidget gibi) NATIVE bir pencere."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFixedSize(46, 34)
        self._which = 1

    def set_which(self, which):
        if which != self._which:
            self._which = which
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1084d0") if self._which == 2 else QColor("#000080"))
        p.setPen(QColor("#ffffff"))
        f = QFont(self.font())
        f.setBold(True)
        f.setPointSize(14)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, str(self._which))


class CompareModeMixin:
    """VideoStudioPlayer'a karıştırılır. Beklenen öznitelikler: player, video_frame,
    crop_overlay, idle_logo, btn_cmp, btn_ar_43, btn_ar_169, status_label,
    current_path."""

    # ------------------------------------------------------------ kurulum
    def _cmp_init_state(self):
        self._cmp_active = False
        self.player2 = None
        self._cmp_path1 = None
        self._cmp_path2 = None
        self._cmp_latched = 1         # kalıcı seçili video (1 ya da 2)
        self._cmp_offset = 0.0        # 2'nin 1'e göre zaman ofseti (sn)
        self._cmp_zoom = 0.0          # log2
        self._cmp_pan = [0.0, 0.0]
        self._cmp_pending = False     # 2 yüklendi, hazır olması bekleniyor
        self._cmp_pending_t0 = 0.0
        self._cmp_guard_until = 0.0   # kare adımı/seek sonrası kısa süre sapma düzeltme yok
        self._cmp_last_speed = 1.0
        self._cmp_timer = QTimer(self)
        self._cmp_timer.setInterval(100)
        self._cmp_timer.timeout.connect(self._cmp_tick)
        self._cmp_drag_timer = QTimer(self)
        self._cmp_drag_timer.setInterval(CMP_POLL_MS)
        self._cmp_drag_timer.timeout.connect(self._cmp_drag_poll)
        self._cmp_dragging = False
        self._cmp_prev_down = False
        self._cmp_drag_last = None

    def _cmp_build_ui(self, video_container, main_layout):
        """video_container oluşturulduktan hemen sonra, kontrol paneli eklenmeden ÖNCE çağrılır."""
        self.video_container = video_container
        self.cmp_badge = CompareBadge(video_container)
        self.cmp_badge.move(10, 10)
        self.cmp_badge.hide()

        panel = QWidget()
        lay = QHBoxLayout(panel)
        lay.setContentsMargins(6, 0, 6, 0)
        lay.setSpacing(6)
        self.cmp_slot1 = CompareSlot(1)
        self.cmp_slot2 = CompareSlot(2)
        self.lbl_cmp_info = QLabel("")
        self.lbl_cmp_info.setToolTip(CMP_HINT)
        self.lbl_cmp_info.setStyleSheet("color:#404040;padding:0 6px;")
        lay.addWidget(self.cmp_slot1, 1)
        lay.addWidget(self.cmp_slot2, 1)
        lay.addWidget(self.lbl_cmp_info)
        panel.setCursor(Qt.ArrowCursor)
        panel.hide()
        self.cmp_panel = panel
        main_layout.addWidget(panel)

        self.cmp_slot1.dropped.connect(lambda p: self._cmp_set_slot(1, p))
        self.cmp_slot2.dropped.connect(lambda p: self._cmp_set_slot(2, p))
        self.cmp_slot1.clicked.connect(lambda: self._cmp_pick(1))
        self.cmp_slot2.clicked.connect(lambda: self._cmp_pick(2))

    # ------------------------------------------------------------ mod aç/kapa
    def _set_compare(self, on):
        on = bool(on)
        if on == self._cmp_active:
            return
        self._cmp_active = on
        quick = getattr(self, "btn_compare", None)      # oynat'ın yanındaki düğme
        if quick is not None:
            quick.setChecked(on)
        if self.btn_cmp.isChecked() != on:
            self.btn_cmp.blockSignals(True)
            self.btn_cmp.setChecked(on)
            self.btn_cmp.blockSignals(False)

        if on:
            self._cmp_path1 = self.current_path
            self._cmp_latched = 1
            self.cmp_slot1.set_path(self._cmp_path1)
            self.cmp_slot2.set_path(self._cmp_path2)
            self.cmp_panel.setVisible(not self.isFullScreen())
            self.video_frame2.show()
            self.cmp_badge.show()
            self._cmp_apply_visible()
            self.status_label.setText(CMP_HINT)
            if self.player2 is None:
                QTimer.singleShot(80, self._cmp_init_player2)
            else:
                self._cmp_set_scaler(self.player2, True)
                self._cmp_load2()
            self._cmp_set_scaler(self.player, True)
            self._cmp_update_info()
            self._cmp_timer.start()
            self._cmp_dragging = False
            self._cmp_prev_down = True   # modu açarken basılı olan tık sürükleme başlatmasın
            self._cmp_drag_timer.start()
        else:
            self._cmp_timer.stop()
            self._cmp_drag_timer.stop()
            self._cmp_dragging = False
            self.video_frame.raise_()
            self.video_frame2.hide()
            self.cmp_badge.hide()
            self.cmp_panel.hide()
            self.status_label.setText("")
            self._cmp_zoom = 0.0
            self._cmp_pan = [0.0, 0.0]
            self._cmp_apply_view()
            self._cmp_set_scaler(self.player, False)
            if self.player2 is not None:
                try:
                    self.player2.pause = True
                    self.player2.command("stop")
                except Exception:
                    pass
            self._cmp_pending = False
            for w in (self.crop_overlay, self.idle_logo):
                if w.isVisible():
                    w.raise_()
            self._update_video_rect()

    def _cmp_init_player2(self):
        if self.player2 is not None or not self._cmp_active:
            return
        import mpv
        try:
            wid = str(int(self.video_frame2.winId()))
            self.player2 = mpv.MPV(
                wid=wid,
                input_default_bindings=False,
                input_vo_keyboard=False,
                osc=False,
                keep_open=True,
                hwdec="no",
                vo="gpu",
                d3d11_flip="no",   # bkz. _init_player'daki açıklama (gömülü pencerede gerekli)
                ao="null",         # 2 numaralı video sessizdir
                mute=True,
            )
        except Exception as e:
            print("2. oynatıcı kurulamadı:", e)
            self.status_label.setText("2. oynatıcı kurulamadı: " + str(e))
            return
        self._cmp_set_scaler(self.player2, True)
        self._cmp_load2()

    @staticmethod
    def _cmp_set_scaler(player, on):
        if player is None:
            return
        try:
            player["scale"] = CMP_SCALE if on else "bilinear"
        except Exception:
            pass

    # ------------------------------------------------------------ yuvalar
    def _cmp_pick(self, n):
        path, _ = QFileDialog.getOpenFileName(self, f"{n} numaralı videoyu seç", "", CMP_VIDEO_FILTER)
        if path:
            self._cmp_set_slot(n, path)

    def _cmp_set_slot(self, n, path):
        if not path or not os.path.isfile(path):
            return
        if n == 1:
            self.open_file(path)          # open_file -> _cmp_on_main_opened
        else:
            self._cmp_path2 = path
            self.cmp_slot2.set_path(path)
            self._cmp_offset = 0.0
            self._cmp_load2()
            self._cmp_update_info()

    def _cmp_on_main_opened(self, path):
        """open_file() sonunda çağrılır: 1 numaralı video değişti."""
        self._cmp_path1 = path
        if not self._cmp_active:
            return
        self.cmp_slot1.set_path(path)
        self._cmp_load2()                 # ikisi de baştan, birlikte başlasın

    def _cmp_load2(self):
        p2 = self.player2
        if p2 is None or not self._cmp_path2 or not os.path.isfile(self._cmp_path2):
            return
        try:
            p2.command("loadfile", self._cmp_path2, "replace")
            p2.pause = True
            self._cmp_pending = True
            self._cmp_pending_t0 = time.monotonic()
        except Exception as e:
            print("2. video yüklenemedi:", e)
        self._cmp_apply_visible()

    # ------------------------------------------------------------ hangisi görünür
    def _cmp_video_global_rect(self):
        fr = self.video_frame
        return QRect(fr.mapToGlobal(QPoint(0, 0)), fr.size())

    def _cmp_display_size(self):
        """1'in ekranda görünen (letterbox hariç) boyutu, yakınlaştırma ÖNCESİ."""
        try:
            r = self._compute_display_rect()
            if r.width() > 0 and r.height() > 0:
                return r.width(), r.height()
        except Exception:
            pass
        return max(1, self.video_frame.width()), max(1, self.video_frame.height())

    def _cmp_drag_poll(self):
        """Sol tıkla sürükleyerek kaydırma. Fare durumu mpv'den değil doğrudan
        işletim sisteminden okunur (mpv penceresi fare olaylarını Qt'ye vermiyor)."""
        down = _left_button_down()
        if down is None:
            down = bool(QApplication.mouseButtons() & Qt.LeftButton)
        pos = QCursor.pos()
        if down:
            if not self._cmp_dragging:
                if (not self._cmp_prev_down and self._cmp_zoom > 0
                        and self._cmp_video_global_rect().contains(pos)):
                    self._cmp_dragging = True
                    self._cmp_drag_last = pos
            else:
                dx = pos.x() - self._cmp_drag_last.x()
                dy = pos.y() - self._cmp_drag_last.y()
                self._cmp_drag_last = pos
                if dx or dy:
                    w, h = self._cmp_display_size()
                    scale = 2.0 ** self._cmp_zoom
                    # Görüntü fareyle birlikte hareket eder
                    self._cmp_pan[0] += dx / (w * scale)
                    self._cmp_pan[1] += dy / (h * scale)
                    self._cmp_apply_view()
        else:
            self._cmp_dragging = False
        self._cmp_prev_down = down

    def _cmp_showing(self):
        show2 = self._cmp_latched == 2
        if self.player2 is None or not self._cmp_path2:
            show2 = False
        return 2 if show2 else 1

    def _cmp_apply_visible(self):
        which = self._cmp_showing()
        (self.video_frame2 if which == 2 else self.video_frame).raise_()
        for w in (self.crop_overlay, self.idle_logo):
            if w.isVisible():
                w.raise_()
        self.cmp_badge.set_which(which)
        self.cmp_badge.raise_()
        self.cmp_slot1.set_active(which == 1)
        self.cmp_slot2.set_active(which == 2)

    def _cmp_after_fullscreen(self):
        self.cmp_panel.setVisible(self._cmp_active and not self.isFullScreen())
        if self._cmp_active:
            self._cmp_apply_visible()

    # ------------------------------------------------------------ senkron
    def _cmp_frame_dur(self):
        for p in (self.player2, self.player):
            try:
                fps = p["container-fps"]
                if fps and fps > 1:
                    return 1.0 / float(fps)
            except Exception:
                pass
        return 0.04

    def _cmp_seek2(self):
        p1, p2 = self.player, self.player2
        try:
            t = p1.time_pos
        except Exception:
            t = None
        target = max(0.0, (t or 0.0) + self._cmp_offset)
        try:
            p2.command("seek", target, "absolute+exact")
        except Exception:
            pass

    def _cmp_mirror_pause(self):
        p1, p2 = self.player, self.player2
        if p1 is None or p2 is None or not self._cmp_active:
            return
        try:
            paused = bool(p1.pause) or not self.current_path
            if bool(p2.pause) != paused:
                p2.pause = paused
        except Exception:
            pass

    def _cmp_tick(self):
        if not self._cmp_active:
            return
        p1, p2 = self.player, self.player2
        if p1 is None or p2 is None or not self._cmp_path2:
            return
        now = time.monotonic()

        if self._cmp_pending:
            try:
                ready = p2.duration is not None
            except Exception:
                ready = False
            if ready:
                self._cmp_pending = False
                self._cmp_sync_view()
                self._cmp_seek2()
                self._cmp_guard_until = now + 0.4
                self._cmp_mirror_pause()
                self._cmp_apply_visible()
            elif now - self._cmp_pending_t0 > 10:
                self._cmp_pending = False
            return

        self._cmp_mirror_pause()
        if now < self._cmp_guard_until:
            return
        try:
            paused = bool(p1.pause)
            t1, t2 = p1.time_pos, p2.time_pos
        except Exception:
            return
        if t1 is None or t2 is None:
            return

        drift = t2 - (t1 + self._cmp_offset)
        fd = self._cmp_frame_dur()
        if paused or not self.current_path:
            self._cmp_set_speed(1.0)
            if abs(drift) > max(0.01, fd * 0.6):
                self._cmp_seek2()
                self._cmp_guard_until = now + 0.25
            return

        ad = abs(drift)
        if ad > 0.30:
            self._cmp_set_speed(1.0)
            self._cmp_seek2()
            self._cmp_guard_until = now + 0.5
        elif ad > 0.015:
            # 2 öndeyse yavaşlat, gerideyse hızlandır (en fazla %10)
            self._cmp_set_speed(max(0.9, min(1.1, 1.0 - drift * 0.5)))
        else:
            self._cmp_set_speed(1.0)

    def _cmp_set_speed(self, speed):
        if abs(speed - self._cmp_last_speed) < 0.001:
            return
        self._cmp_last_speed = speed
        try:
            self.player2.speed = speed
        except Exception:
            pass

    def _cmp_sync_view(self):
        """2'yi, 1'in ekrandaki dikdörtgenine (boyut + en-boy oranı + döndürme) eşler."""
        p1, p2 = self.player, self.player2
        if p1 is None or p2 is None:
            return
        try:
            p2["video-rotate"] = p1["video-rotate"]
        except Exception:
            pass
        value = None
        if self.btn_ar_43.isChecked():
            value = "4:3"
        elif self.btn_ar_169.isChecked():
            value = "16:9"
        else:
            try:
                params = p1["video-params"] or {}
                a = params.get("aspect")
                if a:
                    value = f"{float(a):.6f}"
            except Exception:
                pass
        try:
            p2["video-aspect-override"] = value or "-1"
        except Exception:
            pass
        self._cmp_apply_view()

    # ------------------------------------------------------------ yakınlaştırma / kaydırma
    def _cmp_pan_limit(self):
        return (1.0 - 1.0 / (2.0 ** self._cmp_zoom)) / 2.0

    def _cmp_apply_view(self):
        lim = self._cmp_pan_limit()
        self._cmp_pan = [max(-lim, min(lim, v)) for v in self._cmp_pan]
        for p in (self.player, self.player2):
            if p is None:
                continue
            try:
                p["video-zoom"] = self._cmp_zoom
                p["video-pan-x"] = self._cmp_pan[0]
                p["video-pan-y"] = self._cmp_pan[1]
            except Exception:
                pass
        self._cmp_update_info()

    def _cmp_zoom_step(self, direction):
        z = self._cmp_zoom + direction * CMP_ZOOM_STEP
        self._cmp_zoom = round(max(0.0, min(CMP_ZOOM_MAX, z)), 2)
        if self._cmp_zoom == 0.0:
            self._cmp_pan = [0.0, 0.0]
        self._cmp_apply_view()

    def _cmp_update_info(self):
        if not hasattr(self, "lbl_cmp_info"):
            return
        zoom = 2.0 ** self._cmp_zoom
        self.lbl_cmp_info.setText(f"Zoom {zoom:.3g}×")

    # ------------------------------------------------------------ klavye / sürükle-bırak
    def _cmp_key(self, event):
        """Karşılaştırma kısayolu: yalnızca Tab. İşlendiyse True döner."""
        if self._cmp_active and event.key() == Qt.Key_Tab:
            self._cmp_latched = 2 if self._cmp_latched == 1 else 1
            self._cmp_apply_visible()
            return True
        return False

    def _cmp_handle_drop(self, paths):
        """Pencereye bırakılan video(lar). Modda değilse False döner (normal açma)."""
        if not self._cmp_active:
            return False
        paths = [p for p in paths if p and os.path.isfile(p)]
        if not paths:
            return True
        if len(paths) >= 2:
            self._cmp_set_slot(1, paths[0])
            self._cmp_set_slot(2, paths[1])
        else:
            self._cmp_set_slot(1 if not self.current_path else 2, paths[0])
        return True

    def _cmp_shutdown(self):
        try:
            self._cmp_timer.stop()
            self._cmp_drag_timer.stop()
        except Exception:
            pass
        if self.player2 is not None:
            try:
                self.player2.terminate()
            except Exception:
                pass
            self.player2 = None
