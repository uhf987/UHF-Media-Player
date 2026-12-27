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
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from urllib.parse import urlparse, urljoin

from PyQt5.QtCore import (Qt, QTimer, QProcess, QSettings, QStandardPaths, QUrl,
                          QObject, pyqtSignal, QRegExp)
from PyQt5.QtGui import QDesktopServices, QRegExpValidator, QColor, QPalette
from PyQt5.QtWidgets import (
    QFrame, QApplication, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QLineEdit, QPushButton, QMenu, QFileDialog, QMessageBox, QActionGroup,
    QWidget, QComboBox, QCheckBox,
)
try:
    from link_download import (QUALITIES as DL_QUALITIES, DEFAULT_QUALITY as DL_DEFAULT_Q,
                               LinkDownloadMixin)
except Exception as _dl_err:  # pragma: no cover  (indirme özelliği olmadan da çalışsın)
    DL_QUALITIES, DL_DEFAULT_Q = (), ""
    print("link_download yüklenemedi:", _dl_err)

    class LinkDownloadMixin:          # yedek: indirme yok, geri kalan her şey çalışır
        def _dl_init_state(self): pass
        def _dl_busy(self): return False
        def _dl_cancel(self): pass
        def _dl_confirm_close(self): return True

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

    def __init__(self, parent, url="", referer="", ua="", dl=None):
        """dl: {"quality","subs","dir"} verilirse "⬇ İndir ve aç" bölümü gösterilir."""
        super().__init__(parent)
        self.setWindowTitle("Link aç / indir")
        self.setMinimumWidth(580)
        self.mode = "play"
        self._dl = dl

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Linki yapıştır (YouTube, m3u8, mp4 ...):"))

        row = QHBoxLayout()
        self.url_edit = QLineEdit(url)
        self.url_edit.setPlaceholderText("https://youtube.com/watch?v=...  veya  https://.../playlist.m3u8")
        self.url_edit.setClearButtonEnabled(True)
        row.addWidget(self.url_edit, 1)
        btn_paste = QPushButton("Yapıştır")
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

        if dl is not None:
            box = QFrame()
            box.setFrameStyle(QFrame.StyledPanel | QFrame.Sunken)
            g = QGridLayout(box)
            title = QLabel("İndirip aç (✂ kesme, 💾 dışa aktarma, 🎙 altyazı, 🌐 çeviri çalışsın diye):")
            g.addWidget(title, 0, 0, 1, 3)
            g.addWidget(QLabel("Kalite:"), 1, 0)
            self.q_combo = QComboBox()
            self.q_combo.addItems(list(DL_QUALITIES))
            i = self.q_combo.findText(dl.get("quality") or DL_DEFAULT_Q)
            self.q_combo.setCurrentIndex(max(0, i))
            g.addWidget(self.q_combo, 1, 1)
            self.subs_chk = QCheckBox("Varsa YouTube'un İngilizce altyazısını da indir")
            self.subs_chk.setChecked(bool(dl.get("subs", True)))
            g.addWidget(self.subs_chk, 2, 0, 1, 3)
            g.addWidget(QLabel("Klasör:"), 3, 0)
            self.dir_edit = QLineEdit(dl.get("dir", ""))
            g.addWidget(self.dir_edit, 3, 1)
            btn_dir = QPushButton("…")
            btn_dir.setFixedWidth(30)
            btn_dir.clicked.connect(self._pick_dir)
            g.addWidget(btn_dir, 3, 2)
            lay.addWidget(box)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("İptal")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        if dl is not None:
            dbtn = QPushButton("⬇ İndir ve aç")
            dbtn.clicked.connect(self._accept_download)
            btns.addWidget(dbtn)
        ok = QPushButton("▶ Oynat")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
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

    def _pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "İndirme klasörü", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def _accept_download(self):
        if not self.url_edit.text().strip():
            return
        self.mode = "download"
        self.accept()

    def dl_values(self):
        """(kalite, altyazı_indir, klasör)"""
        return (self.q_combo.currentText(), self.subs_chk.isChecked(),
                self.dir_edit.text().strip())

    def values(self):
        return (self.url_edit.text().strip(), self.ref_edit.text().strip(),
                self.ua_edit.text().strip())



# ----------------------------------------------------------------------------
#  Yerleşik HLS kayıt indirici
#  ffmpeg bir segment 404 verince kaydı bitiriyordu. Bu indirici aynı segmenti
#  playlist penceresinden düşene kadar (en fazla SEG_RETRY_SECONDS) tekrar dener;
#  yine de gelmezse o segment "eksik" sayılır ve kayıt YENİ PARÇAYA geçer
#  (kopukluk noktası dosya sınırı olur). Segmentler olduğu gibi (.ts) yazılır,
#  yeniden kodlama yoktur. En yüksek bant genişlikli variant seçilir (1440p).
# ----------------------------------------------------------------------------
NO_DATA_LIMIT = 120.0      # bu kadar sn hiç segment alınamazsa "yayın kesildi"
SEG_RETRY_SECONDS = 30.0   # tek bir segment için en fazla bu kadar sn tekrar dene


class _HlsDead(Exception):
    pass


class _HlsUnsupported(Exception):
    pass


class HlsRecorder(QObject):
    part_started = pyqtSignal(str)       # yeni parça dosyası açıldı
    gap = pyqtSignal(int)                # alınamayan segment numarası
    done = pyqtSignal(str, str)          # (neden, ayrıntı)

    def __init__(self, url, out_dir, base, ua="", referer="", parent=None):
        super().__init__(parent)
        self.url = url
        self.out_dir = out_dir
        self.base = base
        self.headers = {"User-Agent": ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        if referer:
            self.headers["Referer"] = referer
        self.total_bytes = 0
        self.parts = []          # [[yol, bayt], ...]
        self.gaps = []           # [(segment_no, kayıtın_kaçıncı_sn'si), ...]
        self._stop = threading.Event()
        self._fh = None
        self._cur = None
        self._t0 = time.monotonic()
        self._last_ok = time.monotonic()
        self._last_err = ""
        self._thread = threading.Thread(target=self._run, daemon=True)

    # ---- dış arayüz
    def start(self):
        self._t0 = self._last_ok = time.monotonic()
        self._thread.start()

    def stop(self):
        self._stop.set()

    def join(self, timeout=None):
        self._thread.join(timeout)

    # ---- ağ
    def _get(self, url, timeout=15.0, abortable=False):
        req = urllib.request.Request(url, headers=self.headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            buf = bytearray()
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                buf += chunk
                if abortable and self._stop.is_set():
                    return None
            return bytes(buf)

    def _resolve(self):
        """Master playlist ise en yüksek BANDWIDTH'li variant'ın linkini döndürür."""
        deadline = time.monotonic() + 60
        while True:
            try:
                text = self._get(self.url, 10).decode("utf-8", "replace")
                break
            except Exception as e:
                self._last_err = str(e)
                if self._stop.is_set() or time.monotonic() > deadline:
                    raise _HlsDead(self._last_err)
                self._stop.wait(2.0)
        if "#EXT-X-STREAM-INF" not in text:
            return self.url
        lines = [l.strip() for l in text.splitlines()]
        best_bw, best_uri = -1, None
        for i, ln in enumerate(lines):
            if not ln.startswith("#EXT-X-STREAM-INF:"):
                continue
            m = re.search(r"[:,]BANDWIDTH=(\d+)", ln)
            bw = int(m.group(1)) if m else 0
            uri = None
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith("#"):
                    uri = nxt
                    break
            if uri and bw > best_bw:
                best_bw, best_uri = bw, uri
        return urljoin(self.url, best_uri) if best_uri else self.url

    def _playlist(self, media_url):
        """(segmentler, bitti_mi, hedef_süre) ya da hata olursa None."""
        try:
            text = self._get(media_url, 10).decode("utf-8", "replace")
        except Exception as e:
            self._last_err = str(e)
            return None
        if not text.lstrip().startswith("#EXTM3U"):
            self._last_err = "geçersiz playlist"
            return None
        segs, seq, target, ended = [], 0, 6.0, False
        for raw in text.splitlines():
            ln = raw.strip()
            if not ln:
                continue
            if ln.startswith("#"):
                if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                    try:
                        seq = int(ln.split(":", 1)[1])
                    except ValueError:
                        pass
                elif ln.startswith("#EXT-X-TARGETDURATION:"):
                    try:
                        target = float(ln.split(":", 1)[1])
                    except ValueError:
                        pass
                elif ln.startswith("#EXT-X-ENDLIST"):
                    ended = True
                elif ln.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in ln.upper():
                    raise _HlsUnsupported("Yayın şifreli (#EXT-X-KEY).")
                elif ln.startswith("#EXT-X-MAP:"):
                    raise _HlsUnsupported("Yayın fMP4 segmentli (yalnız .ts destekleniyor).")
                continue
            segs.append((seq, urljoin(media_url, ln)))
            seq += 1
        return segs, ended, target

    def _download(self, seq, uri, media_url):
        """Segment baytları; vazgeçilirse (pencereden düştü / süre doldu) None."""
        t_start = time.monotonic()
        while not self._stop.is_set():
            try:
                data = self._get(uri, 15.0, abortable=True)
                if data is None:
                    return None            # kullanıcı durdurdu
                if data:
                    return data
                self._last_err = "boş segment"
            except Exception as e:
                self._last_err = str(e)
            now = time.monotonic()
            if now - self._last_ok > NO_DATA_LIMIT:
                raise _HlsDead(self._last_err)
            if now - t_start > SEG_RETRY_SECONDS:
                return None
            self._stop.wait(1.5)
            pl = self._playlist(media_url)
            if pl and pl[0] and seq < pl[0][0][0]:
                return None                # segment playlist penceresinden düştü
        return None

    # ---- dosya
    def _write(self, data):
        if self._fh is None:
            n = len(self.parts) + 1
            path = os.path.join(self.out_dir, f"{self.base}_p{n:03d}.ts")
            try:
                self._fh = open(path, "wb")
            except OSError as e:
                raise RuntimeError(f"Dosya açılamadı: {e}")
            self._cur = [path, 0]
            self.parts.append(self._cur)
            self.part_started.emit(path)
        try:
            self._fh.write(data)
            self._fh.flush()
        except OSError as e:
            raise RuntimeError(f"Dosya yazılamadı: {e}")
        self._cur[1] += len(data)
        self.total_bytes += len(data)

    def _close_part(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def _mark_gap(self, seq):
        self.gaps.append((seq, time.monotonic() - self._t0))
        self._close_part()                 # sonraki veri YENİ parçaya yazılır
        self.gap.emit(seq)

    # ---- ana döngü
    def _loop(self, media_url):
        next_seq = None
        while not self._stop.is_set():
            pl = self._playlist(media_url)
            if pl is None:
                if time.monotonic() - self._last_ok > NO_DATA_LIMIT:
                    raise _HlsDead(self._last_err)
                self._stop.wait(2.0)
                continue
            segs, ended, target = pl
            if not segs:
                self._stop.wait(2.0)
                continue
            first, last = segs[0][0], segs[-1][0]
            if next_seq is None:
                next_seq = max(first, last - 2)     # canlı uçtan ~3 segment geriden başla
            if next_seq < first:                    # pencere ilerledi: aradakiler kayıp
                for sq in range(next_seq, first):
                    self._mark_gap(sq)
                next_seq = first
            todo = [x for x in segs if x[0] >= next_seq]
            if not todo:
                if ended:
                    return
                if time.monotonic() - self._last_ok > NO_DATA_LIMIT:
                    raise _HlsDead("Yeni segment gelmiyor.")
                self._stop.wait(max(1.0, target / 2))
                continue
            for seq, uri in todo:
                if self._stop.is_set():
                    break
                data = self._download(seq, uri, media_url)
                if data is None:
                    if self._stop.is_set():
                        break
                    self._mark_gap(seq)
                else:
                    self._write(data)
                    self._last_ok = time.monotonic()
                next_seq = seq + 1

    def _run(self):
        reason, detail = "durduruldu", ""
        try:
            media_url = self._resolve()
            self._loop(media_url)
            if not self._stop.is_set():
                reason = "bitti"
        except _HlsDead as e:
            reason, detail = "kesildi", str(e)
        except _HlsUnsupported as e:
            reason, detail = "desteklenmiyor", str(e)
        except Exception as e:
            reason, detail = "hata", str(e) or repr(e)
        self._close_part()
        self.done.emit(reason, detail)


class LiveStreamMixin(LinkDownloadMixin):
    LS_FFMPEG = "ffmpeg"     # ana dosya gerçek yolu atar

    # ------------------------------------------------------------ durum
    def _ls_init_state(self):
        self._dl_init_state()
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
        self._rec_fh = None
        self._rec_t0 = 0.0
        self._rec_dl = None            # yerleşik HLS indirici (HlsRecorder)
        self._rec_prev_bytes = 0
        self._rec_restarts = 0
        # canlı yayın izleme: kopma/yeniden bağlanma takibi
        self._ls_reloads = 0
        self._ls_ok_since = None
        self._ls_last_reload = 0.0
        self._ls_last_msg = None
        self._rec_timer = QTimer(self)
        self._rec_timer.setInterval(1000)
        self._rec_timer.timeout.connect(self._ls_rec_tick)
        # zamanlı kayıt (saat girilip ● basılınca): hedef an, Windows saatine göre
        self._sched_target = None
        self._sched_timer = QTimer(self)
        self._sched_timer.setInterval(500)
        self._sched_timer.timeout.connect(self._ls_sched_tick)

    def _ls_settings(self):
        return QSettings("UHF", "UHF")

    # ------------------------------------------------------------ arayüz
    def _ls_build_top_buttons(self, top_bar):
        self.btn_url = QPushButton("Link")
        self.btn_url.setFixedSize(52, 25)
        self.btn_url.setToolTip("Link aç (YouTube / m3u8) ya da indirip aç\n"
                                "İndirme sürerken basarsan iptal sorar")

        self.btn_rec = QPushButton("● Kayıt")
        self.btn_rec.setFixedSize(78, 25)
        self.btn_rec.setToolTip(
            "Kayıt (canlı yayını olduğu gibi, yeniden kodlamadan kaydeder)\n"
            "Basınca başlar, tekrar basınca durur.\n"
            "Sağ tık: kayıt klasörü ve biçim")
        self.btn_rec.setContextMenuPolicy(Qt.CustomContextMenu)

        # Başlangıç saati (isteğe bağlı). Boşsa ● hemen kaydeder. Hiçbir yere
        # kaydedilmez: program her açıldığında boş gelir.
        self.edt_rec_time = QLineEdit("")
        self.edt_rec_time.setFixedSize(60, 23)
        self.edt_rec_time.setMaxLength(8)
        self.edt_rec_time.setAlignment(Qt.AlignCenter)
        self.edt_rec_time.setPlaceholderText("SS:DD")
        self.edt_rec_time.setValidator(
            QRegExpValidator(QRegExp(r"^\d{0,2}([:.]\d{0,2}([:.]\d{0,2})?)?$"), self))
        self.edt_rec_time.setToolTip(
            "Kayıt başlangıç saati (Windows saatine göre), örn. 21:30 veya 21:30:15\n"
            "Doluysa ● düğmesine basınca kayıt o saatte otomatik başlar.\n"
            "Boşsa ● basınca kayıt hemen başlar.")

        self.lbl_rec = QLabel("")
        self.lbl_rec.setFrameStyle(QFrame.Panel | QFrame.Sunken)
        self.lbl_rec.setMargin(2)
        self.lbl_rec.setStyleSheet("color:#a00000;font-weight:bold;")
        self.lbl_rec.hide()          # yalnızca yazı varken görünür

        top_bar.addWidget(self.btn_url)
        top_bar.addWidget(self.btn_rec)
        top_bar.addWidget(self.edt_rec_time)
        self._ls_style_rec(False)
        for w in (self.btn_url, self.btn_rec):
            w.setFocusPolicy(Qt.NoFocus)
        self.edt_rec_time.setFocusPolicy(Qt.ClickFocus)   # kısayol tuşlarını yutmasın

    def _ls_connect_signals(self):
        self.btn_url.clicked.connect(self.open_stream_dialog)
        self.btn_rec.clicked.connect(self.toggle_record)
        self.edt_rec_time.returnPressed.connect(self.toggle_record)
        self.btn_rec.customContextMenuRequested.connect(self._ls_rec_menu)

    def _ls_rec_look(self, text, color):
        """Kayıt düğmesinin yazısı ve rengi (boyu hiç değişmez)."""
        self.btn_rec.setText(text)
        pal = QApplication.palette()
        pal.setColor(QPalette.ButtonText, QColor(color))
        self.btn_rec.setPalette(pal)

    def _ls_set_rec_info(self, text):
        self.lbl_rec.setText(text)
        self.lbl_rec.setVisible(bool(text))

    def _ls_style_sched(self):
        self._ls_rec_look("Bekliyor", "#8a4b00")
        self.btn_rec.setDown(False)
        self.edt_rec_time.setEnabled(False)

    def _ls_style_rec(self, recording, blink=False):
        self.edt_rec_time.setEnabled(not recording)
        if not recording:
            self._ls_rec_look("● Kayıt", "#a00000")
        else:
            self._ls_rec_look("■ KAYIT", "#ff0000" if blink else "#600000")

    # ------------------------------------------------------------ yayın aç
    def open_stream_dialog(self):
        if self._dl_busy():
            r = QMessageBox.question(self, "İndirme sürüyor", "İndirme iptal edilsin mi?")
            if r == QMessageBox.Yes:
                self._dl_cancel()
            return
        s = self._ls_settings()
        last_url = s.value("stream/url", "", type=str)
        referer = s.value("stream/referer", "", type=str)
        ua = s.value("stream/ua", "", type=str)
        clip = QApplication.clipboard().text().strip()
        clip = clip.splitlines()[0].strip() if clip else ""
        url = clip if clip.lower().startswith(("http://", "https://")) else last_url

        dl_opts = None
        if DL_QUALITIES:
            dl_dir = s.value("dl/dir", "", type=str) or self._ls_rec_dir()
            dl_opts = {"quality": s.value("dl/quality", DL_DEFAULT_Q, type=str),
                       "subs": s.value("dl/subs", True, type=bool),
                       "dir": dl_dir}
        dlg = StreamUrlDialog(self, url, referer, ua, dl_opts)
        if dlg.exec_() != QDialog.Accepted:
            return
        url, referer, ua = dlg.values()
        if not url:
            return
        s.setValue("stream/url", url)
        s.setValue("stream/referer", referer)
        s.setValue("stream/ua", ua)
        if dlg.mode == "download" and dl_opts is not None:
            quality, subs, outdir = dlg.dl_values()
            outdir = outdir or self._ls_rec_dir()
            s.setValue("dl/quality", quality)
            s.setValue("dl/subs", subs)
            s.setValue("dl/dir", outdir)
            self.start_link_download(url, referer, ua, quality, subs, outdir)
            return
        self.open_stream(url, referer, ua)

    def open_stream(self, url, referer="", ua=""):
        # Kayıt sürerken yeni yayın bu pencereyi ELE GEÇİRMESİN: ayrı pencerede aç.
        if self._ls_divert_to_new_window(
                ["--stream", url] + (["--referer", referer] if referer else [])
                + (["--ua", ua] if ua else []), "Yeni yayın"):
            return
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
        self._reset_scenes()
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
        self.setWindowTitle(f"UHF - CANLI  {host}")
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
                                 "Tekrar denemek için Link ile linki yeniden aç.")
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

    def _ls_rec_append(self):
        """True: kesilince aynı .ts dosyasına ekle. False (varsayılan): yeni parça aç."""
        return self._ls_settings().value("rec/append", False, type=bool)

    def _ls_rec_engine_dl(self):
        """True (varsayılan): yerleşik indirici. False: ffmpeg. Yalnız .ts için geçerli."""
        return self._ls_settings().value("rec/dl", True, type=bool)

    def _ls_recording(self):
        return self._rec_proc is not None or self._rec_dl is not None

    def _ls_busy(self):
        """Kayıt sürüyor VEYA zamanlı kayıt bekliyor."""
        return self._ls_recording() or self._sched_target is not None

    def toggle_record(self):
        if self._sched_target is not None:      # bekleyen zamanlı kaydı iptal et
            self._ls_cancel_schedule()
            return
        if self._ls_recording():
            self.stop_record()
            return
        if not self._stream_url:
            self.status_label.setText(
                "Önce Link düğmesiyle bir canlı yayın linki aç, sonra Kayıt ile kaydet.")
            return
        txt = self.edt_rec_time.text().strip()
        if txt:
            self._ls_schedule_record(txt)
            return
        self.start_record()

    # ------------------------------------------------------------ zamanlı kayıt
    @staticmethod
    def _ls_parse_clock(txt):
        """'21:30', '21.30', '21:30:15' -> (s, d, sn) ya da None."""
        m = re.fullmatch(r"(\d{1,2})[:.](\d{1,2})(?:[:.](\d{1,2}))?", txt.strip())
        if not m:
            return None
        h, mi, se = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        if h > 23 or mi > 59 or se > 59:
            return None
        return h, mi, se

    def _ls_schedule_record(self, txt):
        t = self._ls_parse_clock(txt)
        if t is None:
            QMessageBox.warning(
                self, "Geçersiz saat",
                "Saati SS:DD (örn. 21:30) ya da SS:DD:SN (örn. 21:30:15) biçiminde gir.\n"
                "Hemen kaydetmek için kutuyu boş bırak.")
            return
        now = datetime.now()                       # Windows (yerel) saati
        target = now.replace(hour=t[0], minute=t[1], second=t[2], microsecond=0)
        if target <= now:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle("Saat geçti")
            box.setText(f"{target:%H:%M:%S} bugün için geçti (şu an {now:%H:%M:%S}).")
            b_now = box.addButton("Hemen başlat", QMessageBox.AcceptRole)
            b_tom = box.addButton("Yarın başlat", QMessageBox.AcceptRole)
            box.addButton("Vazgeç", QMessageBox.RejectRole)
            box.exec_()
            clicked = box.clickedButton()
            if clicked is b_now:
                self.edt_rec_time.clear()
                self.start_record()
                return
            if clicked is not b_tom:
                return
            target += timedelta(days=1)
        self._sched_target = target
        self._ls_style_sched()
        self.btn_rec.setToolTip("Zamanlı kayıt bekliyor — iptal etmek için tıkla")
        self._sched_timer.start()
        self._ls_sched_tick()

    def _ls_cancel_schedule(self, msg=True):
        self._sched_timer.stop()
        self._sched_target = None
        self._ls_style_rec(False)
        self.btn_rec.setToolTip(
            "Kayıt (canlı yayını olduğu gibi, yeniden kodlamadan kaydeder)\n"
            "Basınca başlar, tekrar basınca durur.\n"
            "Yanındaki kutuya saat yazarsan o saatte otomatik başlar.\n"
            "Sağ tık: kayıt klasörü ve biçim")
        self._ls_set_rec_info("")
        if msg:
            self.status_label.setText("Zamanlı kayıt iptal edildi.")

    def _ls_sched_tick(self):
        target = self._sched_target
        if target is None:
            self._sched_timer.stop()
            return
        remaining = (target - datetime.now()).total_seconds()
        if remaining > 0:
            day = "" if target.date() == datetime.now().date() else " (yarın)"
            self._ls_set_rec_info(f"{target:%H:%M:%S}{day} · kalan {_fmt_hms(remaining)}")
            return
        # zaman geldi
        self._ls_cancel_schedule(msg=False)
        self.edt_rec_time.clear()
        if not self._stream_url:
            self.status_label.setText("Zamanlı kayıt başlatılamadı: açık bir canlı yayın yok.")
            return
        self.status_label.setText("Zamanlı kayıt başlıyor…")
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

        fmt = self._ls_rec_fmt()
        if fmt == "ts" and self._ls_rec_engine_dl():
            self._start_record_dl(out_dir, keep_restarts)
            return
        # .ts biçiminde kesilme olursa AYNI dosyaya eklenir (tek parça). Diğer
        # biçimlerde (mkv/mp4) dosyaya eklenemediği için yeni parça açılır.
        use_pipe = (fmt == "ts" and self._ls_rec_append())
        append = bool(keep_restarts and use_pipe and getattr(self, "_rec_path", None)
                      and self._rec_path.endswith(".ts") and os.path.exists(self._rec_path))
        if append:
            path = self._rec_path
        else:
            path = os.path.join(out_dir, f"canli_{datetime.now():%Y%m%d_%H%M%S}.{fmt}")
            if not keep_restarts:
                self._rec_t0 = time.monotonic()
        args = ["-hide_banner", "-loglevel", "warning", "-nostats", "-y",
                "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if self._stream_ua:
            args += ["-user_agent", self._stream_ua]
        if self._stream_referer:
            args += ["-referer", self._stream_referer]
        # HLS (m3u8) için dayanıklılık: tek bir segment hatası ya da kısa süreli
        # liste yenileme sorunu kaydı bitirmesin.
        args += ["-max_reload", "1000", "-m3u8_hold_counters", "1000",
                 "-seg_max_retry", "30", "-http_persistent", "0",
                 "-rw_timeout", "20000000",
                 "-reconnect_on_network_error", "1",
                 "-reconnect_on_http_error", "4xx,5xx",
                 "-reconnect_at_eof", "1",
                 "-fflags", "+genpts+discardcorrupt"]
        if use_pipe:
            # Çıktıyı stdout'a ver, dosyaya biz yazalım (kesilince eklemek için).
            # -copyts: yayının kendi zaman damgaları korunur, parçalar kesintisiz birleşir.
            args += ["-i", url, "-c", "copy", "-copyts", "-f", "mpegts", "pipe:1"]
            try:
                self._rec_fh = open(path, "ab" if append else "wb", buffering=0)
            except OSError as e:
                QMessageBox.warning(self, "Dosya hatası", str(e))
                return
        else:
            args += ["-i", url, "-c", "copy", path]
            self._rec_fh = None

        proc = QProcess()
        proc.setProcessChannelMode(QProcess.SeparateChannels)
        proc.readyReadStandardError.connect(self._ls_rec_read)
        proc.readyReadStandardOutput.connect(self._ls_rec_out)
        proc.finished.connect(self._ls_rec_finished)
        proc.start(self.LS_FFMPEG, args)
        if not proc.waitForStarted(4000):
            if self._rec_fh:
                self._rec_fh.close(); self._rec_fh = None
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
        self._ls_set_rec_info("00:00:00 · 0 B")
        self._rec_timer.start()
        self.status_label.setText(f"Kayıt başladı: {path}")

    def _ls_resume_record(self):
        if not self._ls_recording() and self._stream_url and not self._rec_stopping:
            self.start_record(keep_restarts=True)

    # ---- yerleşik indirici ile kayıt
    def _start_record_dl(self, out_dir, keep_restarts=False):
        base = f"canli_{datetime.now():%Y%m%d_%H%M%S}"
        rec = HlsRecorder(self._stream_url, out_dir, base,
                          self._stream_ua, self._stream_referer, self)
        rec.part_started.connect(self._ls_dl_part)
        rec.gap.connect(self._ls_dl_gap)
        rec.done.connect(self._ls_dl_done)
        self._rec_dl = rec
        self._rec_path = None
        self._rec_url = self._stream_url
        self._rec_started = time.monotonic()
        if not keep_restarts:
            self._rec_t0 = self._rec_started
            self._rec_prev_bytes = 0
        self._rec_stopping = False
        self._rec_quiet = False
        self._rec_blink = True
        self._ls_style_rec(True, True)
        self._ls_set_rec_info("00:00:00 · 0 B")
        self._rec_timer.start()
        self.status_label.setText("Kayıt başladı (yerleşik indirici, en yüksek kalite)…")
        rec.start()

    def _ls_dl_part(self, path):
        self._rec_path = path
        self.status_label.setText(f"Kayıt: {path}")

    def _ls_dl_gap(self, seq):
        print(f"[kayıt] segment {seq} alınamadı -> yeni parça")
        self.status_label.setText(f"⚠ Segment {seq} alınamadı, yeni parçaya geçiliyor…")

    def _ls_dl_done(self, reason, detail):
        rec = self._rec_dl
        if rec is None:
            return
        self._rec_dl = None
        self._rec_timer.stop()
        self._ls_style_rec(False)
        self._ls_set_rec_info("")
        quiet = self._rec_quiet
        stopped_by_user = self._rec_stopping
        self._rec_stopping = False
        elapsed = time.monotonic() - self._rec_t0
        total = self._rec_prev_bytes + rec.total_bytes
        self._rec_prev_bytes = total

        if rec.total_bytes == 0:
            # Bu oturumda hiç veri gelmedi. Kesinti sonrası devam denemesiyse sessizce tekrar dene.
            if (reason == "kesildi" and not stopped_by_user and not quiet
                    and self._rec_restarts > 0 and self._rec_restarts < 20):
                self._rec_restarts += 1
                self.status_label.setText(f"Yayın bekleniyor… ({self._rec_restarts})")
                QTimer.singleShot(2000, self._ls_resume_record)
                return
            if total == 0:
                self.status_label.setText("Kayıt başarısız (hiç veri alınamadı).")
                if quiet:
                    return
                hint = ""
                if "403" in detail or "401" in detail:
                    hint = ("\n\nİpucu: Link penceresinde 'Gelişmiş' bölümüne Referer "
                            "(yayının bulunduğu site adresi) ve User-Agent yaz.")
                elif reason == "desteklenmiyor":
                    hint = ("\n\nİpucu: Sağ tık menüsünden 'Yerleşik indirici' seçeneğini "
                            "kapatıp ffmpeg yöntemini kullan.")
                QMessageBox.warning(self, "Kayıt başarısız",
                                    "Hiç veri kaydedilemedi.\n\n" + (detail or reason) + hint)
                return

        n_parts = len(rec.parts)
        note = f"  · {n_parts} parça, {len(rec.gaps)} eksik segment"
        if reason == "kesildi" and not stopped_by_user and not quiet:
            note += "  (yayın kesildi)"
            if self._rec_restarts < 20:
                self._rec_restarts += 1
                note += f" → yayın bekleniyor ({self._rec_restarts})"
                QTimer.singleShot(2000, self._ls_resume_record)
        elif reason in ("hata", "desteklenmiyor") and detail:
            note += f"  [{detail}]"
        elif reason == "bitti":
            note += "  (yayın sona erdi)"
        last = rec.parts[-1][0] if rec.parts else ""
        self.status_label.setText(
            f"✓ Kayıt kaydedildi: {last}  [{_fmt_hms(elapsed)} · {_fmt_size(total)}]{note}")

    def stop_record(self):
        if self._rec_dl is not None:
            if self._rec_stopping:
                return
            self._rec_stopping = True
            self._ls_set_rec_info("Kayıt kapatılıyor…")
            self._rec_dl.stop()
            return
        proc = self._rec_proc
        if proc is None or self._rec_stopping:
            return
        self._rec_stopping = True
        self._ls_set_rec_info("Kayıt kapatılıyor…")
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
        data = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace")
        self._rec_log = (self._rec_log + data)[-4000:]


    def _ls_rec_out(self):
        proc = self._rec_proc
        if proc is None:
            return
        chunk = bytes(proc.readAllStandardOutput())
        fh = getattr(self, "_rec_fh", None)
        if fh and chunk:
            try:
                fh.write(chunk)
            except OSError:
                pass

    def _ls_rec_tick(self):
        if (self._rec_proc is None and self._rec_dl is None) or self._rec_stopping:
            return
        size = 0
        if self._rec_dl is not None:
            size = self._rec_prev_bytes + self._rec_dl.total_bytes
        else:
            try:
                size = os.path.getsize(self._rec_path)
            except OSError:
                pass
        elapsed = time.monotonic() - getattr(self, "_rec_t0", self._rec_started)
        self._ls_set_rec_info(f"{_fmt_hms(elapsed)} · {_fmt_size(size)}")
        self._rec_blink = not self._rec_blink
        self._ls_style_rec(True, self._rec_blink)

    def _ls_rec_finished(self, code, status):
        path = self._rec_path
        elapsed = time.monotonic() - getattr(self, "_rec_t0", self._rec_started)
        try:
            self._ls_rec_out()
        except Exception:
            pass
        fh = getattr(self, "_rec_fh", None)
        if fh:
            try:
                fh.close()
            except OSError:
                pass
            self._rec_fh = None
        self._rec_proc = None
        self._rec_timer.stop()
        self._ls_style_rec(False)
        self._ls_set_rec_info("")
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
                hint = ("\n\nİpucu: Link penceresinde 'Gelişmiş' bölümüne Referer "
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
                last = [l for l in self._rec_log.strip().splitlines() if l.strip()]
                reason = last[-1][:120] if last else "mesaj yok"
                mode_txt = ("aynı dosyaya devam" if (self._ls_rec_append() and self._ls_rec_fmt() == "ts")
                            else "yeni parça")
                note += f"  [kod {code}: {reason}]  → {mode_txt} ({self._rec_restarts})"
                QTimer.singleShot(2000, self._ls_resume_record)
        self.status_label.setText(
            f"✓ Kayıt kaydedildi: {path}  [{_fmt_hms(elapsed)} · {_fmt_size(size)}]{note}")

    # ------------------------------------------------------------ sağ tık menüsü
    def _ls_rec_menu(self, pos):
        s = self._ls_settings()
        m = QMenu(self)
        info = m.addAction(self._ls_rec_dir())
        info.setEnabled(False)
        a_pick = m.addAction("Kayıt klasörünü seç…")
        a_open = m.addAction("Kayıt klasörünü aç")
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

        m.addSeparator()
        a_dl = m.addAction("Yerleşik indirici (eksik segmenti tekrar dener, yalnız .ts)")
        a_dl.setCheckable(True)
        a_dl.setChecked(self._ls_rec_engine_dl())
        a_app = m.addAction("[ffmpeg yöntemi] Kesilince aynı .ts dosyasına ekle")
        a_app.setCheckable(True)
        a_app.setChecked(self._ls_rec_append())
        a_app.setToolTip("Kapalı: kesilince yeni dosya açılır, kesilme yeri belli olur.")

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
        elif chosen is a_dl:
            s.setValue("rec/dl", a_dl.isChecked())
        elif chosen is a_app:
            s.setValue("rec/append", a_app.isChecked())
        elif chosen in fmt_actions:
            s.setValue("rec/fmt", fmt_actions[chosen])

    # ------------------------------------------------------------ ayrı pencere
    def _ls_spawn_window(self, args):
        """Programın bağımsız YENİ bir penceresini (ayrı işlem) başlatır.

        --new-window: tek-örnek kontrolünü atlar, böylece yeni video bu pencereye
        yönlendirilmez ve kayıt yapan pencere olduğu gibi kalır.
        Başarılıysa Popen, değilse None döner. Çıktısı %TEMP%\\uhf_yeni_pencere.log'a yazılır.
        """
        main_mod = sys.modules.get("__main__")
        compiled = bool(getattr(sys, "frozen", False)) or hasattr(main_mod, "__compiled__")
        if compiled:
            # PyInstaller / Nuitka: programın kendisi (exe) doğrudan çalıştırılır
            prog = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(sys.argv[0])
            cmd = [prog]
            workdir = os.path.dirname(prog)
        else:
            script = os.path.abspath(getattr(main_mod, "__file__", None) or sys.argv[0])
            exe = sys.executable
            if sys.platform == "win32" and exe.lower().endswith("pythonw.exe"):
                pass
            cmd = [exe, script]
            workdir = os.path.dirname(script)
        cmd += ["--new-window"] + [str(a) for a in args]
        try:
            import subprocess, tempfile
            logp = os.path.join(tempfile.gettempdir(), "uhf_yeni_pencere.log")
            self._ls_child_log = logp
            lf = open(logp, "wb")
            kw = {}
            if sys.platform == "win32":
                kw["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            child = subprocess.Popen(cmd, cwd=workdir, stdin=subprocess.DEVNULL,
                                     stdout=lf, stderr=lf, close_fds=True, **kw)
            lf.close()
            print("[pencere] başlatıldı:", cmd)
            return child
        except Exception as e:
            print("[pencere] yeni pencere açılamadı:", e, "|", cmd)
            self._ls_child_err = str(e)
            return None

    def _ls_divert_to_new_window(self, args, what="Yeni video"):
        """Kayıt sürüyorsa isteği yeni pencerede açar ve True döner (bu pencere
        dokunulmaz: canlı yayın oynamaya, kayıt sürmeye devam eder)."""
        if not self._ls_busy():
            return False
        self._ls_child_err = ""
        child = self._ls_spawn_window(args)
        if child is None:
            self.status_label.setText(
                f"{what} ayrı pencerede açılamadı ({self._ls_child_err}). "
                "Kayıt/zamanlı kayıt için bu pencere değiştirilmedi.")
            return True
        self.status_label.setText(
            f"{what} ayrı pencerede açılıyor… (bu pencerede kayıt/zamanlı kayıt sürüyor)")

        def _check(c=child):
            if c.poll() is None:
                self.status_label.setText(
                    f"{what} ayrı pencerede açıldı — bu pencerede kayıt/zamanlı kayıt sürüyor.")
                return
            tail = ""
            try:
                with open(self._ls_child_log, "rb") as f:
                    tail = f.read()[-1200:].decode("utf-8", "replace").strip()
            except Exception:
                pass
            self.status_label.setText(f"{what} ayrı pencerede açılamadı (işlem hemen kapandı).")
            QMessageBox.warning(
                self, "Yeni pencere açılamadı",
                "Yeni pencere başlatıldı ama hemen kapandı. Kayıt etkilenmedi.\n\n"
                + (tail or "(hata mesajı yok)")
                + f"\n\nKayıt dosyası: {self._ls_child_log}")
        QTimer.singleShot(2500, _check)
        return True

    # ------------------------------------------------------------ kapanış
    def _ls_confirm_close(self):
        """Kayıt sürerken pencere KAPATILAMAZ; önce ■ ile kaydı durdurmak gerekir."""
        if not self._ls_busy():
            return self._dl_confirm_close()      # indirme sürüyorsa sor
        if self._ls_recording():
            QMessageBox.warning(
                self, "Kayıt sürüyor",
                "Kayıt devam ediyor, bu yüzden program kapatılamaz.\n\n"
                "Kapatmak için önce ■ KAYIT düğmesine basıp kaydı durdur.")
        else:
            QMessageBox.warning(
                self, "Zamanlı kayıt bekliyor",
                "Zamanlı kayıt bekliyor, program kapatılırsa kayıt başlamaz.\n\n"
                "Kapatmak için önce Bekliyor düğmesine basıp zamanlı kaydı iptal et.")
        return False

    def _ls_shutdown(self):
        self._sched_timer.stop()
        self._sched_target = None
        dl = self._rec_dl
        if dl is not None:
            self._rec_quiet = True
            self._rec_timer.stop()
            dl.stop()
            dl.join(10)
            self._rec_dl = None
            return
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
        try:
            self._ls_rec_out()
            if getattr(self, "_rec_fh", None):
                self._rec_fh.close()
                self._rec_fh = None
        except Exception:
            pass
