# -*- coding: utf-8 -*-
"""
Canlı yayın (m3u8) açma + kayıt - UHF Player
--------------------------------------------
  🔗  : Link giriş penceresini açar. Linki yapıştır (panodaki http linki hazır
        gelir), isteğe bağlı Referer / User-Agent yaz, Oynat'a bas. Yayın
        doğrudan mpv'de oynar.
  ●   : Kırmızı kayıt düğmesi. Basınca O ANKİ yayın ffmpeg ile (-c copy,
        yeniden kodlama YOK, kalite kaybı yok) diske kaydedilmeye başlar.
        Tekrar basınca kayıt düzgünce kapatılır. Kayıt sırasında yayını
        izlemeye devam edersin; başka bir videoya geçsen bile kayıt sürer.
  Sağ tık (●): kayıt klasörünü seç/aç, biçim seç (ts / mkv / mp4).

Kayıt, oynatıcıdan bağımsız bir ffmpeg işlemidir (yayına ikinci bir bağlantı
açar). Oynatıcıyı kapatırsan önce kaydı durdurup durdurmayacağını sorar.
"""

import os
import time
from datetime import datetime
from urllib.parse import urlparse

from PyQt5.QtCore import Qt, QTimer, QProcess, QSettings, QStandardPaths, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QLineEdit, QPushButton, QMenu, QFileDialog, QMessageBox, QActionGroup,
    QWidget,
)

LS_FORMATS = ("ts", "mkv", "mp4")
_BROWSER_HINT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _fmt_hms(sec):
    sec = int(max(0, sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


class StreamUrlDialog(QDialog):
    """Link (ve gerekirse Referer / User-Agent) giriş penceresi."""

    def __init__(self, parent, url="", referer="", ua=""):
        super().__init__(parent)
        self.setWindowTitle("Canlı Yayın Linki")
        self.setMinimumWidth(580)

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("m3u8 linkini yapıştır:"))

        row = QHBoxLayout()
        self.url_edit = QLineEdit(url)
        self.url_edit.setPlaceholderText("https://.../playlist.m3u8")
        self.url_edit.setClearButtonEnabled(True)
        row.addWidget(self.url_edit, 1)
        btn_paste = QPushButton("📋 Yapıştır")
        btn_paste.clicked.connect(self._paste)
        row.addWidget(btn_paste)
        lay.addLayout(row)

        self.adv_btn = QPushButton("Gelişmiş ▸  (link 403 hatası verirse)")
        self.adv_btn.setCheckable(True)
        self.adv_btn.setFlat(True)
        self.adv_btn.setStyleSheet("text-align:left;")
        self.adv_btn.toggled.connect(self._toggle_adv)
        lay.addWidget(self.adv_btn)

        self.adv = QWidget()
        grid = QGridLayout(self.adv)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.addWidget(QLabel("Referer:"), 0, 0)
        self.ref_edit = QLineEdit(referer)
        self.ref_edit.setPlaceholderText("https://yayinin-bulundugu-site.com/")
        grid.addWidget(self.ref_edit, 0, 1)
        grid.addWidget(QLabel("User-Agent:"), 1, 0)
        self.ua_edit = QLineEdit(ua)
        self.ua_edit.setPlaceholderText(_BROWSER_HINT_UA + " ...")
        grid.addWidget(self.ua_edit, 1, 1)
        lay.addWidget(self.adv)
        self.adv.setVisible(bool(referer or ua))
        self.adv_btn.setChecked(bool(referer or ua))

        btns = QHBoxLayout()
        btns.addStretch(1)
        ok = QPushButton("▶ Oynat")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        cancel = QPushButton("İptal")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

        self.url_edit.setFocus()
        self.url_edit.selectAll()

    def _toggle_adv(self, on):
        self.adv.setVisible(on)
        self.adv_btn.setText("Gelişmiş ▾  (link 403 hatası verirse)" if on
                             else "Gelişmiş ▸  (link 403 hatası verirse)")
        self.adjustSize()

    def _paste(self):
        txt = QApplication.clipboard().text().strip()
        if txt:
            self.url_edit.setText(txt.splitlines()[0].strip())

    def values(self):
        return (self.url_edit.text().strip(), self.ref_edit.text().strip(),
                self.ua_edit.text().strip())


class LiveStreamMixin:
    LS_FFMPEG = "ffmpeg"     # ana dosya gerçek yolu atar

    # ------------------------------------------------------------ durum
    def _ls_init_state(self):
        self._stream_url = None
        self._stream_referer = ""
        self._stream_ua = ""
        self._ls_default_ua = None
        self._ls_ua_changed = False
        self._rec_proc = None
        self._rec_path = None
        self._rec_started = 0.0
        self._rec_log = ""
        self._rec_stopping = False
        self._rec_quiet = False
        self._rec_blink = False
        self._rec_url = None
        # canlı yayın izleme: kopma/yeniden bağlanma takibi
        self._ls_reloads = 0
        self._ls_ok_since = None
        self._ls_last_reload = 0.0
        self._ls_last_msg = None
        self._rec_timer = QTimer(self)
        self._rec_timer.setInterval(1000)
        self._rec_timer.timeout.connect(self._ls_rec_tick)

    def _ls_settings(self):
        return QSettings("UHF", "UHF")

    # ------------------------------------------------------------ arayüz
    def _ls_build_top_buttons(self, top_bar):
        self.btn_url = QPushButton("🔗")
        self.btn_url.setFixedWidth(40)
        self.btn_url.setToolTip("Canlı yayın linki aç (m3u8)")

        self.btn_rec = QPushButton("●")
        self.btn_rec.setToolTip(
            "Kayıt (canlı yayını olduğu gibi, yeniden kodlamadan kaydeder)\n"
            "Basınca başlar, tekrar basınca durur.\n"
            "Sağ tık: kayıt klasörü ve biçim")
        self.btn_rec.setContextMenuPolicy(Qt.CustomContextMenu)

        self.lbl_rec = QLabel("")
        self.lbl_rec.setStyleSheet("color:#ff5a50;font-weight:bold;padding-left:8px;")

        top_bar.addWidget(self.btn_url)
        top_bar.addWidget(self.btn_rec)
        top_bar.addWidget(self.lbl_rec)
        self._ls_style_rec(False)
        for w in (self.btn_url, self.btn_rec):
            w.setFocusPolicy(Qt.NoFocus)

    def _ls_connect_signals(self):
        self.btn_url.clicked.connect(self.open_stream_dialog)
        self.btn_rec.clicked.connect(self.toggle_record)
        self.btn_rec.customContextMenuRequested.connect(self._ls_rec_menu)

    def _ls_style_rec(self, recording, blink=False):
        if not recording:
            self.btn_rec.setText("●")
            self.btn_rec.setFixedWidth(40)
            self.btn_rec.setStyleSheet(
                "QPushButton{color:#ff3b30;font-size:16px;font-weight:bold;}"
                "QPushButton:hover{background:#4a4a4a;}")
        else:
            self.btn_rec.setText("■ KAYIT")
            self.btn_rec.setMinimumWidth(84)
            self.btn_rec.setMaximumWidth(16777215)
            bg = "#ff3b30" if blink else "#b3261e"
            self.btn_rec.setStyleSheet(
                f"QPushButton{{background:{bg};color:white;font-weight:bold;"
                "border:none;border-radius:4px;padding:4px 10px;}")

    # ------------------------------------------------------------ yayın aç
    def open_stream_dialog(self):
        s = self._ls_settings()
        last_url = s.value("stream/url", "", type=str)
        referer = s.value("stream/referer", "", type=str)
        ua = s.value("stream/ua", "", type=str)
        clip = QApplication.clipboard().text().strip()
        clip = clip.splitlines()[0].strip() if clip else ""
        url = clip if clip.lower().startswith(("http://", "https://")) else last_url

        dlg = StreamUrlDialog(self, url, referer, ua)
        if dlg.exec_() != QDialog.Accepted:
            return
        url, referer, ua = dlg.values()
        if not url:
            return
        s.setValue("stream/url", url)
        s.setValue("stream/referer", referer)
        s.setValue("stream/ua", ua)
        self.open_stream(url, referer, ua)

    def open_stream(self, url, referer="", ua=""):
        if self.player is None:
            QMessageBox.information(self, "Hazır değil",
                                    "Oynatıcı henüz hazır değil, bir saniye sonra tekrar dene.")
            return
        self._cancel_live_workers()
        self._dropped_srt = None
        self._sync_after_asr = False
        self.current_path = None
        self._stream_url, self._stream_referer, self._stream_ua = url, referer, ua
        self.idle_logo.hide()
        self.native_w = self.native_h = None
        self.lbl_dim.hide()
        self._cancel_thumb_workers()
        self._thumb_cache.clear()
        self.chk_trim.setChecked(False)
        self.trim_bar.hide()
        self.trim_bar.reset()
        self.btn_mono_l.setChecked(False)
        self.btn_mono_r.setChecked(False)
        self._apply_audio_pan(None)
        self.btn_ar_43.setChecked(False)
        self.btn_ar_169.setChecked(False)

        # Referer / User-Agent'ı mpv'ye ver (ffmpeg kaydı da aynısını kullanır)
        try:
            if self._ls_default_ua is None:
                try:
                    self._ls_default_ua = self.player["user-agent"] or ""
                except Exception:
                    self._ls_default_ua = ""
            try:
                self.player["referrer"] = referer or ""
            except Exception:
                self.player["referer"] = referer or ""
            if ua:
                self.player["user-agent"] = ua
                self._ls_ua_changed = True
            elif self._ls_ua_changed:
                self.player["user-agent"] = self._ls_default_ua or "libmpv"
                self._ls_ua_changed = False
        except Exception as e:
            print("Referer/User-Agent ayarlanamadı:", e)

        self._ls_reloads = 0
        self._ls_ok_since = None
        self._ls_last_reload = 0.0
        try:
            # Tampon boşalıp dolarken sürekli dur-kalk yapmasın: dolunca 3 sn bekleyip devam et
            self.player["cache-pause-wait"] = 3
        except Exception:
            pass
        try:
            self.player.command("loadfile", url, "replace")
            self.player.pause = False
            self.player.sid = False
        except Exception as e:
            self.status_label.setText(f"Yayın açılamadı: {e}")
            return

        host = urlparse(url).netloc or url
        self.play_btn.setText("⏸")
        self.setWindowTitle(f"UHF - 🔴 CANLI  {host}")
        self._refresh_live_buttons()
        self._apply_subtitle_live(self.sub_scale, self.sub_pos)
        self._apply_rotation_to_player()
        QTimer.singleShot(1500, self._on_video_ready)
        self.status_label.setText(
            "Yayın açılıyor… Kaydetmek için kırmızı ● düğmesine bas.")
        self.setFocus()

    # ------------------------------------------------------------ canlı yayın izleme
    def _ls_set_msg(self, text):
        if self._ls_last_msg != text:
            self._ls_last_msg = text
            self.status_label.setText(text)

    def _ls_clear_msg(self):
        if self._ls_last_msg is not None:
            if self.status_label.text() == self._ls_last_msg:
                self.status_label.setText("")
            self._ls_last_msg = None

    def _ls_stream_tick(self):
        """_update_ui'den 200 ms'de bir çağrılır.

        Canlı yayın açıkken True döner; bu durumda dosyalara özgü
        "bitince başa sar ve DURAKLAT" mantığı uygulanmaz. (Canlı yayında
        mpv sunucudan gelen liste bir an gecikince 'dosya sonu'na düşebilir;
        eskiden bu, oynatıcıyı kendiliğinden duraklatıyordu.) Bunun yerine
        yayına otomatik olarak yeniden bağlanılır.
        """
        if not self._stream_url:
            return False
        now = time.monotonic()
        try:
            eof = bool(self.player.eof_reached)
            buffering = bool(self.player.paused_for_cache)
        except Exception:
            return True

        if eof:
            self._ls_ok_since = None
            if now - self._ls_last_reload < 3:
                return True
            if self._ls_reloads >= 5:
                # Art arda 5 denemede de oynamadı: yayın bitmiş ya da erişilemiyor
                try:
                    if not self.player.pause:
                        self.player.pause = True
                except Exception:
                    pass
                self._ls_set_msg("Yayın sona erdi ya da bağlantı kurulamıyor. "
                                 "Tekrar denemek için 🔗 ile linki yeniden aç.")
                return True
            self._ls_reloads += 1
            self._ls_last_reload = now
            self._ls_set_msg(f"Yayın kesildi, yeniden bağlanılıyor… ({self._ls_reloads}/5)")
            try:
                self.player.command("loadfile", self._stream_url, "replace")
                self.player.pause = False
            except Exception:
                pass
            return True

        # Yayın akıyor
        if self._ls_ok_since is None:
            self._ls_ok_since = now
        elif now - self._ls_ok_since > 15:
            self._ls_reloads = 0
        if buffering:
            self._ls_set_msg("Tampon dolduruluyor…")
        else:
            self._ls_clear_msg()
        return True

    def _ls_clear_stream(self):
        """Yerel bir dosya açılınca ● artık o eski yayını kaydetmesin."""
        self._stream_url = None

    # ------------------------------------------------------------ kayıt
    def _ls_rec_dir(self):
        d = self._ls_settings().value("rec/dir", "", type=str)
        if not d:
            d = (QStandardPaths.writableLocation(QStandardPaths.MoviesLocation)
                 or os.path.expanduser("~"))
        return d

    def _ls_rec_fmt(self):
        f = self._ls_settings().value("rec/fmt", "ts", type=str)
        return f if f in LS_FORMATS else "ts"

    def toggle_record(self):
        if self._rec_proc is not None:
            self.stop_record()
            return
        if not self._stream_url:
            self.status_label.setText(
                "Önce 🔗 düğmesiyle bir canlı yayın linki aç, sonra ● ile kaydet.")
            return
        self.start_record()

    def start_record(self, keep_restarts=False):
        if not keep_restarts:
            self._rec_restarts = 0
        url = self._stream_url
        out_dir = self._ls_rec_dir()
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, "Klasör hatası", str(e))
            return

        path = os.path.join(out_dir, f"canli_{datetime.now():%Y%m%d_%H%M%S}.{self._ls_rec_fmt()}")
        args = ["-hide_banner", "-loglevel", "info", "-nostats", "-y",
                "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if self._stream_ua:
            args += ["-user_agent", self._stream_ua]
        if self._stream_referer:
            args += ["-referer", self._stream_referer]
        # HLS (m3u8) için dayanıklılık: tek bir segment hatası ya da kısa süreli
        # liste yenileme sorunu kaydı bitirmesin.
        args += ["-max_reload", "100", "-seg_max_retry", "10",
                 "-reconnect_on_network_error", "1",
                 "-reconnect_on_http_error", "4xx,5xx",
                 "-fflags", "+genpts+discardcorrupt"]
        args += ["-i", url, "-c", "copy", path]

        proc = QProcess()
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyRead.connect(self._ls_rec_read)
        proc.finished.connect(self._ls_rec_finished)
        proc.start(self.LS_FFMPEG, args)
        if not proc.waitForStarted(4000):
            QMessageBox.critical(
                self, "ffmpeg bulunamadı",
                "ffmpeg başlatılamadı.\n\nKurulum: komut satırına  winget install ffmpeg  yaz "
                "ya da ffmpeg.exe'yi bu programın yanına koy.")
            return

        self._rec_proc = proc
        self._rec_path = path
        self._rec_url = url
        self._rec_started = time.monotonic()
        self._rec_log = ""
        self._rec_stopping = False
        self._rec_quiet = False
        self._rec_blink = True
        self._ls_style_rec(True, True)
        self.lbl_rec.setText("00:00:00 · 0 B")
        self._rec_timer.start()
        self.status_label.setText(f"Kayıt başladı: {path}")

    def _ls_resume_record(self):
        if self._rec_proc is None and self._stream_url and not self._rec_stopping:
            self.start_record(keep_restarts=True)

    def stop_record(self):
        proc = self._rec_proc
        if proc is None or self._rec_stopping:
            return
        self._rec_stopping = True
        self.lbl_rec.setText("Kayıt kapatılıyor…")
        try:
            proc.write(b"q")
            proc.closeWriteChannel()
        except Exception:
            pass

        def _force(p=proc):
            try:
                if p.state() != QProcess.NotRunning:
                    p.kill()
            except RuntimeError:
                pass
        QTimer.singleShot(12000, _force)

    def _ls_rec_read(self):
        proc = self._rec_proc
        if proc is None:
            return
        data = bytes(proc.readAll()).decode("utf-8", errors="replace")
        self._rec_log = (self._rec_log + data)[-4000:]

    def _ls_rec_tick(self):
        if self._rec_proc is None or self._rec_stopping:
            return
        size = 0
        try:
            size = os.path.getsize(self._rec_path)
        except OSError:
            pass
        elapsed = time.monotonic() - self._rec_started
        self.lbl_rec.setText(f"{_fmt_hms(elapsed)} · {_fmt_size(size)}")
        self._rec_blink = not self._rec_blink
        self._ls_style_rec(True, self._rec_blink)

    def _ls_rec_finished(self, code, status):
        path = self._rec_path
        elapsed = time.monotonic() - self._rec_started
        self._rec_proc = None
        self._rec_timer.stop()
        self._ls_style_rec(False)
        self.lbl_rec.setText("")
        quiet = self._rec_quiet
        stopped_by_user = self._rec_stopping
        self._rec_stopping = False

        size = 0
        try:
            size = os.path.getsize(path)
        except OSError:
            pass

        if size == 0:
            try:
                os.remove(path)
            except OSError:
                pass
            self.status_label.setText("Kayıt başarısız (hiç veri alınamadı).")
            if quiet:
                return
            log = self._rec_log
            hint = ""
            if "403" in log or "401" in log:
                hint = ("\n\nİpucu: 🔗 penceresinde 'Gelişmiş' bölümüne Referer "
                        "(yayının bulunduğu site adresi) ve User-Agent yaz.")
            elif "404" in log:
                hint = "\n\nİpucu: Link süresi dolmuş olabilir, taze bir link al."
            QMessageBox.warning(self, "Kayıt başarısız",
                                "Hiç veri kaydedilemedi.\n\n" + (log.strip()[-600:] or "(ffmpeg mesajı yok)") + hint)
            return

        note = "" if stopped_by_user else "  (yayın kesilmiş olabilir)"
        if not stopped_by_user and not quiet:
            print("[kayıt] ffmpeg beklenmedik bitti, çıkış kodu:", code, "|", self._rec_log[-1500:])
            if getattr(self, "_rec_restarts", 0) < 20:
                self._rec_restarts = getattr(self, "_rec_restarts", 0) + 1
                note += f"  → yeni parça başlatılıyor ({self._rec_restarts})"
                QTimer.singleShot(2000, self._ls_resume_record)
        self.status_label.setText(
            f"✓ Kayıt kaydedildi: {path}  [{_fmt_hms(elapsed)} · {_fmt_size(size)}]{note}")

    # ------------------------------------------------------------ sağ tık menüsü
    def _ls_rec_menu(self, pos):
        s = self._ls_settings()
        m = QMenu(self)
        info = m.addAction(self._ls_rec_dir())
        info.setEnabled(False)
        a_pick = m.addAction("📁 Kayıt klasörünü seç…")
        a_open = m.addAction("📂 Kayıt klasörünü aç")
        m.addSeparator()
        fm = m.addMenu("Kayıt biçimi")
        grp = QActionGroup(m)
        cur = self._ls_rec_fmt()
        fmt_actions = {}
        for f in LS_FORMATS:
            a = fm.addAction(f".{f}")
            a.setCheckable(True)
            a.setChecked(f == cur)
            grp.addAction(a)
            fmt_actions[a] = f

        chosen = m.exec_(self.btn_rec.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is a_pick:
            d = QFileDialog.getExistingDirectory(self, "Kayıt klasörü", self._ls_rec_dir())
            if d:
                s.setValue("rec/dir", d)
        elif chosen is a_open:
            d = self._ls_rec_dir()
            os.makedirs(d, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(d))
        elif chosen in fmt_actions:
            s.setValue("rec/fmt", fmt_actions[chosen])

    # ------------------------------------------------------------ kapanış
    def _ls_confirm_close(self):
        if self._rec_proc is None:
            return True
        r = QMessageBox.question(
            self, "Kayıt sürüyor", "Kayıt devam ediyor. Durdurup çıkılsın mı?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return False
        self._ls_shutdown()
        return True

    def _ls_shutdown(self):
        proc = self._rec_proc
        if proc is None:
            return
        self._rec_quiet = True
        self._rec_timer.stop()
        try:
            proc.write(b"q")
            proc.closeWriteChannel()
        except Exception:
            pass
        if not proc.waitForFinished(8000):
            proc.kill()
            proc.waitForFinished(2000)
