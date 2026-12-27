# -*- coding: utf-8 -*-
"""
İndirme penceresi - UHF Player
------------------------------
Üst çubuktaki "İndir" düğmesiyle açılır; video izlemeyi engellemez.

  * Kalite: En iyi (varsayılan) · linkte bulunan çözünürlükler · en altta yalnızca ses
  * Hız   : Normal / 8 parça / 16 parça + aria2c
  * AUTO  : açıkken panoya kopyalanan her link kendiliğinden kuyruğa girer
  * Kuyruk: sırayla indirir; iptal, yeniden dene, kaldır, klasörü aç, oynat

İndirme motoru link_download.py içindedir.
"""

import os
import subprocess
import sys

from PyQt5.QtCore import Qt, QObject, QTimer, QSettings, QStandardPaths, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QPushButton, QComboBox, QCheckBox, QFileDialog, QMessageBox, QTableWidget,
    QTableWidgetItem, QProgressBar, QHeaderView, QAbstractItemView,
)

import link_download as L

ST_WAIT = "bekliyor"
ST_RUN = "indiriliyor"
ST_DONE = "tamamlandı"
ST_ERR = "hata"
ST_CANCEL = "iptal"
ACTIVE = (ST_WAIT, ST_RUN)
FINISHED = (ST_DONE, ST_ERR, ST_CANCEL)


class DownloadQueue(QObject):
    """İşleri sırayla çalıştırır. Pencere kapalıyken de çalışmaya devam eder."""
    changed = pyqtSignal(object)        # güncellenen iş (ya da None: liste değişti)
    finished = pyqtSignal(object)

    def __init__(self, ffmpeg_hint=None, parent=None):
        super().__init__(parent)
        self.ffmpeg_hint = ffmpeg_hint
        self.jobs = []
        self._worker = None
        self._job = None
        self._next_id = 0

    def busy(self):
        return any(j["status"] in ACTIVE for j in self.jobs)

    def add(self, url, **opts):
        """Aynı link zaten kuyruktaysa None. Ayarlar eklendiği andaki değerlerle saklanır."""
        if any(j["url"] == url and j["status"] in ACTIVE for j in self.jobs):
            return None
        self._next_id += 1
        job = dict(id=self._next_id, url=url, title=url, status=ST_WAIT, note="",
                   percent=0.0, speed_txt="", eta="", path="", msg="", **opts)
        self.jobs.append(job)
        self.changed.emit(None)
        self._pump()
        return job

    def retry(self, job):
        if job["status"] in (ST_ERR, ST_CANCEL):
            job.update(status=ST_WAIT, note="", percent=0.0, speed_txt="", eta="", msg="")
            self.changed.emit(job)
            self._pump()

    def cancel(self, job):
        if job["status"] == ST_WAIT:
            job["status"] = ST_CANCEL
            self.changed.emit(job)
        elif job["status"] == ST_RUN and job is self._job:
            job["note"] = "iptal ediliyor"
            self.changed.emit(job)
            self._worker.cancel()

    def remove(self, job):
        if job["status"] == ST_RUN:
            self.cancel(job)            # durunca tekrar "Kaldır" denir
            return
        if job in self.jobs:
            self.jobs.remove(job)
            self.changed.emit(None)

    def _pump(self):
        if self._worker is not None:
            return
        job = next((j for j in self.jobs if j["status"] == ST_WAIT), None)
        if job is None:
            return
        w = L.LinkDownloadWorker(
            job["url"], job["outdir"], job["quality"], job["speed"], job["subs"],
            job["headers"], job["cookies"], ffmpeg_hint=self.ffmpeg_hint, parent=self)
        job["status"] = ST_RUN
        self._worker, self._job = w, job
        w.note.connect(self._on_note)
        w.title.connect(self._on_title)
        w.progress.connect(self._on_progress)
        w.done_ok.connect(self._on_ok)
        w.done_err.connect(self._on_err)
        w.finished.connect(self._on_finished)
        self.changed.emit(job)
        w.start()

    def _on_note(self, text):
        self._job["note"] = text
        self.changed.emit(self._job)

    def _on_title(self, text):
        self._job["title"] = text
        self.changed.emit(self._job)

    def _on_progress(self, pct, speed, eta):
        self._job.update(percent=pct, speed_txt=speed, eta=eta)
        self.changed.emit(self._job)

    def _on_ok(self, path, info):
        self._job.update(status=ST_DONE, path=path, title=os.path.basename(path),
                         percent=100.0, msg=info)

    def _on_err(self, msg):
        self._job.update(status=ST_ERR, msg=msg)

    def _on_finished(self):
        job, w = self._job, self._worker
        if job["status"] == ST_RUN:             # sonuç sinyali yok: iptal edildi
            job["status"] = ST_CANCEL
        job.update(note="", speed_txt="", eta="")
        self._worker = self._job = None
        w.deleteLater()
        self.changed.emit(job)
        self.finished.emit(job)
        self._pump()

    def shutdown(self):
        for j in self.jobs:
            if j["status"] == ST_WAIT:
                j["status"] = ST_CANCEL
        w = self._worker
        if w is not None:
            w.cancel()
            if not w.wait(5000):
                w.terminate()
                w.wait(1000)


class DownloadWindow(QDialog):
    def __init__(self, player, queue_):
        super().__init__(player)
        self.player_win = player
        self.q = queue_
        self.setWindowFlags(Qt.Window | Qt.WindowCloseButtonHint | Qt.WindowMinimizeButtonHint)
        self.setWindowTitle("İndirme")
        self.resize(720, 500)

        self._headers = {}          # panodan gelen başlıklar (yalnızca o link için)
        self._headers_url = ""
        self._probes = set()
        self._probed_url = ""
        self._seen_clip = ""
        self._rows = []             # satır sırasındaki iş kimlikleri

        self._build()
        self._load_settings()

        self._probe_timer = QTimer(self)        # yazarken her harfte sorgu açılmasın
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(700)
        self._probe_timer.timeout.connect(self._probe)
        self._clip_timer = QTimer(self)         # AUTO; pencere gizliyken de çalışır
        self._clip_timer.setInterval(600)
        self._clip_timer.timeout.connect(self._poll_clipboard)

        self.q.changed.connect(self._on_changed)

    # ------------------------------------------------------------ arayüz
    @staticmethod
    def _button(text, slot, tip=""):
        b = QPushButton(text)
        b.setAutoDefault(False)     # Enter yanlış düğmeye basmasın
        b.clicked.connect(slot)
        if tip:
            b.setToolTip(tip)
        return b

    def _build(self):
        lay = QVBoxLayout(self)
        g = QGridLayout()
        lay.addLayout(g)

        g.addWidget(QLabel("Link:"), 0, 0)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("YouTube, m3u8, mp4 ... linkini yapıştır")
        self.url_edit.setClearButtonEnabled(True)
        self.url_edit.textChanged.connect(self._url_changed)
        self.url_edit.returnPressed.connect(self.start_current)
        g.addWidget(self.url_edit, 0, 1)
        g.addWidget(self._button("Yapıştır", self._paste), 0, 2)

        g.addWidget(QLabel("Kalite:"), 1, 0)
        row = QHBoxLayout()
        self.quality_combo = QComboBox()
        self.quality_combo.setMinimumWidth(170)
        self._fill_quality([])
        row.addWidget(self.quality_combo)
        row.addSpacing(10)
        row.addWidget(QLabel("Hız:"))
        self.speed_combo = QComboBox()
        for key, (name, _n, _a) in L.SPEED_MODES.items():
            self.speed_combo.addItem(name, key)
        row.addWidget(self.speed_combo)
        row.addStretch(1)
        self.btn_auto = self._button(
            "⚡ AUTO", lambda: None,
            "Açıkken kopyaladığın her link kendiliğinden indirilir\n"
            "(pencereyi kapatsan da çalışır)")
        self.btn_auto.setCheckable(True)
        self.btn_auto.toggled.connect(self._toggle_auto)
        row.addWidget(self.btn_auto)
        g.addLayout(row, 1, 1, 1, 2)

        g.addWidget(QLabel("Klasör:"), 2, 0)
        self.dir_edit = QLineEdit()
        g.addWidget(self.dir_edit, 2, 1)
        g.addWidget(self._button("Seç…", self._pick_dir), 2, 2)

        self.adv_btn = self._button("Gelişmiş ▸  (403 hatası / giriş isteyen siteler)",
                                    lambda: None)
        self.adv_btn.setCheckable(True)
        self.adv_btn.setFlat(True)
        self.adv_btn.setStyleSheet("text-align:left;")
        self.adv_btn.toggled.connect(self._toggle_adv)
        g.addWidget(self.adv_btn, 3, 0, 1, 3)

        self.adv_widgets = []
        for i, (label, attr, hint) in enumerate((
                ("Referer:", "ref_edit", "https://videonun-bulundugu-site.com/"),
                ("User-Agent:", "ua_edit", ""),
                ("cookies.txt:", "cookie_edit", "Boşsa Firefox çerezleri kullanılır"))):
            lbl, edit = QLabel(label), QLineEdit()
            edit.setPlaceholderText(hint)
            setattr(self, attr, edit)
            g.addWidget(lbl, 4 + i, 0)
            g.addWidget(edit, 4 + i, 1)
            self.adv_widgets += [lbl, edit]
        pick = self._button("Seç…", self._pick_cookies)
        g.addWidget(pick, 6, 2)
        self.adv_widgets.append(pick)
        for w in self.adv_widgets:
            w.hide()

        row = QHBoxLayout()
        self.subs_chk = QCheckBox("İngilizce altyazı varsa indir")
        self.open_chk = QCheckBox("Bitince oynatıcıda aç")
        self.open_chk.setToolTip("AUTO ile yakalananlar açılmaz (izlediğin video bölünmesin)")
        row.addWidget(self.subs_chk)
        row.addWidget(self.open_chk)
        row.addStretch(1)
        self.btn_start = self._button("⬇ İndir", self.start_current)
        self.btn_start.setMinimumWidth(120)
        row.addWidget(self.btn_start)
        lay.addLayout(row)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Dosya", "Durum", "İlerleme", "Hız", "Kalan"])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for col, width in ((1, 120), (2, 130), (3, 85), (4, 60)):
            self.table.setColumnWidth(col, width)
        self.table.cellDoubleClicked.connect(lambda *_: self._play_selected())
        lay.addWidget(self.table, 1)

        row = QHBoxLayout()
        for text, slot in (("▶ Oynat", self._play_selected),
                           ("İptal et", lambda: self._each(self.q.cancel)),
                           ("Yeniden dene", lambda: self._each(self.q.retry)),
                           ("Kaldır", lambda: self._each(self.q.remove)),
                           ("Bitenleri temizle", self._clear_finished),
                           ("Klasörü aç", self._open_folder)):
            row.addWidget(self._button(text, slot))
        row.addStretch(1)
        lay.addLayout(row)

        self.status = QLabel("Hazır")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)

    def _toggle_adv(self, on):
        for w in self.adv_widgets:
            w.setVisible(on)
        self.adv_btn.setText(("Gelişmiş ▾" if on else "Gelişmiş ▸")
                             + "  (403 hatası / giriş isteyen siteler)")

    # ------------------------------------------------------------ ayarlar
    def _load_settings(self):
        s = QSettings("UHF", "UHF")
        default_dir = (s.value("rec/dir", "", type=str)
                       or QStandardPaths.writableLocation(QStandardPaths.MoviesLocation))
        self.dir_edit.setText(s.value("dl/dir", "", type=str) or default_dir)
        i = self.speed_combo.findData(s.value("dl/speed", L.SPEED_DEFAULT, type=str))
        self.speed_combo.setCurrentIndex(max(0, i))
        self.subs_chk.setChecked(s.value("dl/subs", True, type=bool))
        self.open_chk.setChecked(s.value("dl/open", True, type=bool))
        self.cookie_edit.setText(s.value("dl/cookies", "", type=str))

    def _save_settings(self):
        s = QSettings("UHF", "UHF")
        s.setValue("dl/dir", self.dir_edit.text().strip())
        s.setValue("dl/speed", self.speed_combo.currentData())
        s.setValue("dl/subs", self.subs_chk.isChecked())
        s.setValue("dl/open", self.open_chk.isChecked())
        s.setValue("dl/cookies", self.cookie_edit.text().strip())

    # ------------------------------------------------------------ link / kalite
    def set_link(self, url, referer="", ua="", headers=None):
        self._headers, self._headers_url = dict(headers or {}), url
        low = {k.lower(): v for k, v in self._headers.items()}
        self.ref_edit.setText(referer or low.get("referer", ""))
        self.ua_edit.setText(ua or low.get("user-agent", ""))
        self.url_edit.setText(url)

    def _paste(self):
        text = QApplication.clipboard().text()
        url, headers = L.parse_clip(text)
        if url:
            self.set_link(url, headers=headers)
        else:
            self.url_edit.setText(text.strip())

    def _current_headers(self, url):
        headers = dict(self._headers) if url == self._headers_url else {}
        headers = {k: v for k, v in headers.items()
                   if k.lower() not in ("referer", "user-agent")}
        if self.ref_edit.text().strip():
            headers["Referer"] = self.ref_edit.text().strip()
        if self.ua_edit.text().strip():
            headers["User-Agent"] = self.ua_edit.text().strip()
        return headers

    def _fill_quality(self, options):
        """En iyi en üstte (varsayılan), sonra çözünürlükler, ses en altta."""
        audio = self.quality_combo.currentData() == L.Q_AUDIO
        self.quality_combo.clear()
        self.quality_combo.addItem(L.LABEL_BEST, L.Q_BEST)
        for label, res in options:
            self.quality_combo.addItem(label, res)
        self.quality_combo.addItem(L.LABEL_AUDIO, L.Q_AUDIO)
        self.quality_combo.setCurrentIndex(self.quality_combo.count() - 1 if audio else 0)

    def _url_changed(self, text):
        url = text.strip()
        if url == self._probed_url:
            return
        self._probed_url = ""
        self._cancel_probes()
        self._fill_quality([])
        self.status.setText("Hazır")
        if url.lower().startswith(("http://", "https://")):
            self._probe_timer.start()
        else:
            self._probe_timer.stop()

    def _probe(self):
        url = self.url_edit.text().strip()
        if not url.lower().startswith(("http://", "https://")):
            return
        self._cancel_probes()
        self._probed_url = url
        w = L.ProbeWorker(url, self._current_headers(url), self.cookie_edit.text().strip(),
                          ffmpeg_hint=self.q.ffmpeg_hint, parent=self)
        w.note.connect(self.status.setText)
        w.result.connect(self._probe_done)
        w.finished.connect(lambda w=w: self._probes.discard(w))
        self._probes.add(w)
        self.status.setText("Çözünürlükler aranıyor… (beklemeden \"En iyi\" ile indirebilirsin)")
        w.start()

    def _probe_done(self, url, options, text):
        if url != self.url_edit.text().strip():
            return
        self._fill_quality(options)
        if options:
            self.status.setText(f"{text}  —  {len(options)} çözünürlük bulundu")
        else:
            self.status.setText(text or "Çözünürlük bilgisi yok; \"En iyi\" kullanılacak.")

    def _cancel_probes(self):
        for w in list(self._probes):
            w.cancel()

    # ------------------------------------------------------------ kuyruğa ekleme
    def _enqueue(self, url, headers, quality, auto):
        self._save_settings()
        outdir = self.dir_edit.text().strip() or QStandardPaths.writableLocation(
            QStandardPaths.MoviesLocation)
        job = self.q.add(
            url, outdir=outdir, quality=quality, speed=self.speed_combo.currentData(),
            subs=self.subs_chk.isChecked(), headers=headers,
            cookies=self.cookie_edit.text().strip(),
            open_after=self.open_chk.isChecked() and not auto)
        self.status.setText("Kuyruğa eklendi." if job else "Bu link zaten kuyrukta.")

    def start_current(self):
        url = self.url_edit.text().strip()
        if not url.lower().startswith(("http://", "https://")):
            self.status.setText("Önce http ile başlayan bir link yapıştır.")
            return
        self._enqueue(url, self._current_headers(url),
                      self.quality_combo.currentData(), auto=False)

    # ------------------------------------------------------------ AUTO
    def auto_on(self):
        return self.btn_auto.isChecked()

    def _toggle_auto(self, on):
        self.btn_auto.setText("⚡ AUTO AÇIK" if on else "⚡ AUTO")
        if on:
            # panoda önceden duran link indirilmesin, yalnızca bundan sonra kopyalananlar
            self._seen_clip = QApplication.clipboard().text().strip()
            self._clip_timer.start()
            self.status.setText("AUTO açık: kopyaladığın linkler kendiliğinden indirilecek.")
        else:
            self._clip_timer.stop()
            self.status.setText("AUTO kapalı.")
        self.q.changed.emit(None)           # ana düğmenin yazısı yenilensin

    def _poll_clipboard(self):
        text = QApplication.clipboard().text().strip()
        if text == self._seen_clip:
            return
        self._seen_clip = text
        url, headers = L.parse_clip(text)
        if not url:
            return
        # belirli bir çözünürlük o videoya özeldir; AUTO "En iyi" ya da "ses" kullanır
        audio = self.quality_combo.currentData() == L.Q_AUDIO
        self._enqueue(url, headers, L.Q_AUDIO if audio else L.Q_BEST, auto=True)

    # ------------------------------------------------------------ liste
    def _on_changed(self, _job=None):
        ids = [j["id"] for j in self.q.jobs]
        if ids != self._rows:
            selected = {j["id"] for j in self._selected()}
            self.table.setRowCount(0)
            self.table.setRowCount(len(ids))
            self._rows = ids
            for r, j in enumerate(self.q.jobs):
                for c in (0, 1, 3, 4):
                    self.table.setItem(r, c, QTableWidgetItem())
                bar = QProgressBar()
                bar.setRange(0, 100)
                bar.setAlignment(Qt.AlignCenter)
                self.table.setCellWidget(r, 2, bar)
                if j["id"] in selected:
                    for c in (0, 1, 3, 4):
                        self.table.item(r, c).setSelected(True)
        for r, j in enumerate(self.q.jobs):
            status = (j["status"] == ST_RUN and j["note"]) or j["status"]
            for c, text in ((0, j["title"]), (1, status), (3, j["speed_txt"]), (4, j["eta"])):
                item = self.table.item(r, c)
                if item.text() != text:
                    item.setText(text)
            self.table.item(r, 0).setToolTip(j["url"])
            self.table.item(r, 1).setToolTip(j["msg"])
            self.table.cellWidget(r, 2).setValue(int(j["percent"]))

    def show_result(self, job):
        if job["status"] == ST_DONE:
            extra = f"  ({job['msg']})" if job["msg"] else ""
            self.status.setText(f"✔ İndirildi: {job['title']}{extra}")
        elif job["status"] == ST_ERR:
            self.status.setText(f"Hata: {job['msg']}")

    def _selected(self):
        rows = sorted({i.row() for i in self.table.selectedItems()})
        return [self.q.jobs[r] for r in rows if r < len(self.q.jobs)]

    def _each(self, action):
        jobs = self._selected()
        if not jobs:
            self.status.setText("Önce listeden bir satır seç.")
        for j in jobs:
            action(j)

    def _clear_finished(self):
        for j in [j for j in self.q.jobs if j["status"] in FINISHED]:
            self.q.remove(j)

    def _play_selected(self):
        for j in self._selected():
            if j["path"] and os.path.isfile(j["path"]):
                self.player_win.open_file(j["path"])
                return

    def _open_folder(self):
        jobs = self._selected()
        d = jobs[0]["outdir"] if jobs else self.dir_edit.text().strip()
        QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def _pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "İndirme klasörü", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def _pick_cookies(self):
        f, _ = QFileDialog.getOpenFileName(self, "cookies.txt", "",
                                           "Metin (*.txt);;Tümü (*.*)")
        if f:
            self.cookie_edit.setText(f)

    def shutdown(self):
        self._save_settings()
        self._clip_timer.stop()
        self._probe_timer.stop()
        for w in list(self._probes):
            w.cancel()
            if not w.wait(3000):
                w.terminate()
                w.wait(1000)
        self.q.shutdown()
        self.close()


# ----------------------------------------------------------------------------
class LinkDownloadMixin:
    """VideoStudioPlayer'a eklenir: "İndir" düğmesi, kuyruk ve pencere."""

    def _dl_init_state(self):
        self._dl_queue = None
        self._dl_window = None
        self.btn_dl = None

    def _dl_build_button(self, top_bar):
        self.btn_dl = QPushButton("İndir")
        self.btn_dl.setFixedSize(58, 25)
        self.btn_dl.setFocusPolicy(Qt.NoFocus)
        self.btn_dl.setToolTip("İndirme penceresi: kalite, hız, AUTO, kuyruk")
        self.btn_dl.clicked.connect(lambda: self.open_download_window())
        top_bar.addWidget(self.btn_dl)

    def _dl_ensure(self):
        if self._dl_window is None:
            self._dl_queue = DownloadQueue(getattr(self, "LS_FFMPEG", None), parent=self)
            self._dl_window = DownloadWindow(self, self._dl_queue)
            self._dl_queue.changed.connect(self._dl_update_button)
            self._dl_queue.finished.connect(self._dl_on_finished)
        return self._dl_window

    def open_download_window(self, url="", referer="", ua=""):
        win = self._dl_ensure()
        if url:
            win.set_link(url, referer, ua)
        elif not win.url_edit.text().strip():
            clip, headers = L.parse_clip(QApplication.clipboard().text())
            if clip:
                win.set_link(clip, headers=headers)
        win.show()
        win.raise_()
        win.activateWindow()

    def _dl_update_button(self, _job=None):
        running = next((j for j in self._dl_queue.jobs if j["status"] == ST_RUN), None)
        if running:
            text = f"⬇ {running['percent']:.0f}%"
        elif self._dl_window.auto_on():
            text = "⚡ AUTO"
        else:
            text = "İndir"
        if self.btn_dl.text() != text:
            self.btn_dl.setText(text)

    def _dl_on_finished(self, job):
        self._dl_window.show_result(job)
        if job["status"] == ST_DONE:
            if job["open_after"]:
                self.open_file(job["path"])
            # open_file durum yazısını temizler; sonucu onun ardından göster
            self.status_label.setText("✔ İndirildi: " + job["title"])
        elif job["status"] == ST_ERR:
            self.status_label.setText("İndirme başarısız: " + job["msg"][:120])
            if job["open_after"] and not self._dl_window.isVisible():
                QMessageBox.warning(self, "İndirme başarısız", job["msg"])

    def _dl_confirm_close(self):
        """Kapatırken indirme sürüyorsa sor; evet ise indirmeyi durdur."""
        if self._dl_window is None:
            return True
        if self._dl_queue.busy():
            r = QMessageBox.question(self, "İndirme sürüyor",
                                     "Süren ya da bekleyen indirme var. Kapatırsan durur "
                                     "(sonra aynı linkle devam edebilirsin). Kapatılsın mı?")
            if r != QMessageBox.Yes:
                return False
        self._dl_window.shutdown()
        return True
