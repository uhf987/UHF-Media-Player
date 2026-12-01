# -*- coding: utf-8 -*-
"""
Link indirme (yt-dlp) - UHF Player
----------------------------------
🔗 penceresinde "⬇ İndir ve aç": linki (YouTube, m3u8, mp4 ...) yt-dlp ile yerel
bir dosyaya indirir, bitince oynatıcıda açar. Böylece dosya gerektiren her özellik
(✂ kesme, 💾 dışa aktar, 🎙 altyazı, 🌐 çeviri, 🔄 senkron) normal bir video gibi çalışır.

Araçlar (yt-dlp, deno, gerekirse ffmpeg) UHF Downloader'daki gibi 'bin' klasörüne
ilk kullanımda indirilir ve günde bir güncellenir (dl_tools.py).

YouTube'un kendi (elle yazılmış) İngilizce altyazısı varsa birlikte indirilir ve
film.ai.en.srt adıyla kaydedilir; böylece 🎙 beklemeden doğrudan 🌐 çeviriye geçilir.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import QMessageBox

import dl_tools

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

QUALITIES = ("1080p", "En iyi", "720p", "480p", "Yalnızca ses (mp3)")
DEFAULT_QUALITY = "1080p"

# yt-dlp ilerleme satırı:  [download]  42.3% of 100.00MiB at 5.00MiB/s ETA 00:12
PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
SPEED_RE = re.compile(r"\bat\s+(\S+/s)")
ETA_RE = re.compile(r"ETA\s+(\S+)")
MERGE_PREFIXES = ("[Merger]", "[ExtractAudio]", "[VideoRemuxer]", "[FixupM3u8]",
                  "[FixupM4a]", "[FixupStretched]", "[FixupTimestamp]")


# ----------------------------------------------------------------------------
def find_ytdlp(bindir):
    """bin klasöründeki, yoksa PATH'teki yt-dlp'nin TAM yolu (yoksa None)."""
    names = ["yt-dlp.exe"] if os.name == "nt" else ["yt-dlp"]
    dirs = [bindir] + os.environ.get("PATH", "").split(os.pathsep)
    for d in dirs:
        d = d.strip().strip('"')
        if not d:
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                return p
    return None


def has_firefox_profile():
    """Çerez okunabilecek bir Firefox profili var mı? (Chrome/Edge çerezleri şifreli.)"""
    home = os.path.expanduser("~")
    if os.name == "nt":
        roaming = os.environ.get("APPDATA", "")
        local = os.environ.get("LOCALAPPDATA", "")
        patterns = [
            os.path.join(glob.escape(roaming), "Mozilla", "Firefox", "Profiles",
                         "*", "cookies.sqlite"),
            os.path.join(glob.escape(local), "Packages", "Mozilla.Firefox_*",
                         "LocalCache", "Roaming", "Mozilla", "Firefox", "Profiles",
                         "*", "cookies.sqlite"),
        ]
    elif sys.platform == "darwin":
        patterns = [os.path.join(glob.escape(home), "Library", "Application Support",
                                 "Firefox", "Profiles", "*", "cookies.sqlite")]
    else:
        patterns = [os.path.join(glob.escape(home), sub, "*", "cookies.sqlite")
                    for sub in (".mozilla/firefox",
                                "snap/firefox/common/.mozilla/firefox")]
    return any(glob.glob(p) for p in patterns)


def kill_tree(proc):
    """yt-dlp'yi ve başlattığı ffmpeg süreçlerini sonlandırır."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        else:
            proc.terminate()
    except Exception:
        pass


def format_args(quality):
    if quality.startswith("Yalnızca ses"):
        return ["-x", "--audio-format", "mp3"]
    h = {"1080p": 1080, "720p": 720, "480p": 480}.get(quality)
    if h:
        fmt = f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
    else:
        fmt = "bv*+ba/b"
    return ["-f", fmt, "--merge-output-format", "mp4/mkv"]


def friendly_error(msg):
    low = msg.lower()
    if "does not pass filter" in low or "is_live" in low or "live event will begin" in low:
        return ("Bu bir canlı yayın. İndirilemez; yayını 🔗 ile açıp kırmızı ● ile kaydet.")
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube giriş istiyor (bot doğrulaması). Firefox'ta YouTube'a giriş yapıp "
                "tekrar dene; program Firefox çerezini kendiliğinden kullanır.")
    if "403" in low or "forbidden" in low:
        return ("403 Forbidden. 🔗 penceresindeki Gelişmiş bölümüne Referer / User-Agent yaz "
                "ya da taze bir link al.")
    if "drm" in low:
        return "İçerik DRM korumalı, indirilemez."
    if "private video" in low or "members-only" in low or "sign in" in low:
        return "Video özel ya da giriş gerektiriyor (Firefox'ta giriş yapıp tekrar dene)."
    if "unsupported url" in low:
        return "Bu link desteklenmiyor (yt-dlp tanımadı)."
    return msg


# ----------------------------------------------------------------------------
class LinkDownloadWorker(QThread):
    note = pyqtSignal(str)            # durum yazısı (araç kurulumu, birleştirme ...)
    progress = pyqtSignal(float, str)  # yüzde, "5.0MiB/s · ETA 00:12"
    done_ok = pyqtSignal(str, str)    # dosya yolu, ek bilgi (altyazı durumu)
    done_err = pyqtSignal(str)

    def __init__(self, url, outdir, quality, want_subs, referer="", ua="",
                 ffmpeg_hint=None, parent=None):
        super().__init__(parent)
        self.url, self.outdir = url, outdir
        self.quality, self.want_subs = quality, want_subs
        self.referer, self.ua = referer, ua
        self.ffmpeg_hint = ffmpeg_hint
        self._cancel = False
        self._proc = None

    def cancel(self):
        self._cancel = True
        p = self._proc
        if p is not None:
            kill_tree(p)

    # ---- hazırlık: araçları kur / güncelle
    def _prepare(self):
        bindir = dl_tools.bin_dir()
        if os.name != "nt":          # araç indirici yalnızca Windows exe'leri içindir
            return bindir, dict(os.environ)
        ff_ok = bool(self.ffmpeg_hint and os.path.isfile(self.ffmpeg_hint))
        names = ["yt-dlp", "deno"] + ([] if ff_ok else ["ffmpeg"])

        def log(text, progress=False):
            self.note.emit(text.replace("Downloading", "İndiriliyor")
                           .replace("installed", "kuruldu"))

        if dl_tools.missing_tools(bindir, names):
            self.note.emit("Gerekli araçlar indiriliyor (yalnızca ilk kullanımda, ~100 MB)…")
            dl_tools.install_missing(bindir, log, names)
        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        if find_ytdlp(bindir) and os.path.isfile(os.path.join(bindir, "yt-dlp.exe")) \
                and dl_tools.update_due(bindir) and not self._cancel:
            self.note.emit("yt-dlp güncelleniyor…")
            dl_tools.update_ytdlp(bindir, log, env)
            dl_tools.update_deno(bindir, log, env)
        return bindir, env

    def _base_cmd(self, ytdlp, bindir):
        cmd = [ytdlp, "--ignore-config", "--encoding", "utf-8", "--no-playlist",
               "--newline", "--no-mtime", "--windows-filenames",
               "--match-filters", "!is_live"]
        ff_dir = None
        if self.ffmpeg_hint and os.path.isfile(self.ffmpeg_hint):
            ff_dir = os.path.dirname(os.path.abspath(self.ffmpeg_hint))
        elif os.path.isfile(os.path.join(bindir, "ffmpeg.exe")):
            ff_dir = bindir
        if ff_dir:
            cmd += ["--ffmpeg-location", ff_dir]
        deno = os.path.join(bindir, "deno.exe")
        if os.path.isfile(deno):
            cmd += ["--js-runtimes", "deno:" + deno]
        return cmd

    def _parse_progress(self, line):
        m = PROGRESS_RE.search(line)
        if not m:
            return False
        parts = []
        s, e = SPEED_RE.search(line), ETA_RE.search(line)
        if s:
            parts.append(s.group(1))
        if e:
            parts.append("ETA " + e.group(1))
        self.progress.emit(float(m.group(1)), " · ".join(parts))
        return True

    def _run_once(self, cmd, env):
        """yt-dlp'yi çalıştırır. (çıkış kodu, son hata satırı, çıktıdan okunan dosya yolu)"""
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env,
            text=True, encoding="utf-8", errors="replace")
        if self._cancel:
            kill_tree(self._proc)
        err, seen = "", None
        last = 0.0
        stage = 0
        for raw in self._proc.stdout:
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            if self._parse_progress(line):
                continue
            if line.startswith("[download] Destination:"):
                stage += 1
                seen = line.split("Destination:", 1)[1].strip()
                self.note.emit("Video indiriliyor…" if stage == 1 else "Ses indiriliyor…")
            elif "has already been downloaded" in line:
                m = re.match(r"\[download\]\s+(.*) has already been downloaded", line)
                if m:
                    seen = m.group(1).strip()
            elif line.startswith("[Merger] Merging formats into"):
                m = re.search(r'into "(.*)"', line)
                if m:
                    seen = m.group(1)
            if line.startswith(MERGE_PREFIXES):
                self.note.emit("Birleştiriliyor…")
                self.progress.emit(100.0, "")
            if "ERROR" in line:
                err = line.split("ERROR:", 1)[-1].strip()
            elif not err and "does not pass filter" in line:
                err = line
        self._proc.wait()
        rc = self._proc.returncode
        self._proc = None
        return rc, err, seen

    def run(self):
        tmp_list = None
        try:
            bindir, env = self._prepare()
            if self._cancel:
                return
            ytdlp = find_ytdlp(bindir)
            if not ytdlp:
                self.done_err.emit("yt-dlp kurulamadı. İnternet bağlantısını kontrol edip tekrar dene.")
                return
            os.makedirs(self.outdir, exist_ok=True)

            fd, tmp_list = tempfile.mkstemp(prefix="uhf_dl_", suffix=".txt")
            os.close(fd)
            cmd = self._base_cmd(ytdlp, bindir)
            cmd += format_args(self.quality)
            cmd += ["-o", os.path.join(self.outdir.replace("%", "%%"), "%(title).120B.%(ext)s"),
                    "--print-to-file", "after_move:filepath", tmp_list]
            if self.want_subs:
                cmd += ["--write-subs", "--sub-langs", "en.*,en",
                        "--convert-subs", "srt"]
            if self.referer:
                cmd += ["--referer", self.referer]
            if self.ua:
                cmd += ["--user-agent", self.ua]
            use_cookies = has_firefox_profile()
            self.note.emit("Bağlanılıyor…")

            while True:
                full = list(cmd)
                if use_cookies:
                    full += ["--cookies-from-browser", "firefox"]
                full.append(self.url)
                rc, err, seen = self._run_once(full, env)
                if self._cancel:
                    return
                if rc == 0:
                    break
                if use_cookies and "cookie" in err.lower():
                    use_cookies = False          # Firefox çerezi okunamadı: çerezsiz dene
                    self.note.emit("Firefox çerezi okunamadı, çerezsiz deneniyor…")
                    continue
                self.done_err.emit(friendly_error(err or f"yt-dlp hata kodu {rc}"))
                return

            path = None
            try:
                with open(tmp_list, encoding="utf-8", errors="replace") as f:
                    lines = [l.strip() for l in f if l.strip()]
                path = lines[-1] if lines else None
            except OSError:
                pass
            if not path or not os.path.isfile(path):
                path = seen if seen and os.path.isfile(seen) else None
            if not path:
                self.done_err.emit("İndirme bitti ama dosya bulunamadı.")
                return

            info = self._place_subtitle(path) if self.want_subs else ""
            self.done_ok.emit(path, info)
        except Exception as e:
            if not self._cancel:
                self.done_err.emit(friendly_error(str(e)))
        finally:
            if tmp_list:
                try:
                    os.remove(tmp_list)
                except OSError:
                    pass

    @staticmethod
    def _place_subtitle(video):
        """<video>.en*.srt -> <video>.ai.en.srt (🎙 yerine kullanılsın, 🌐 doğrudan çevirsin)."""
        base = os.path.splitext(video)[0]
        target = base + ".ai.en.srt"
        if os.path.isfile(target):
            return "altyazı hazır (en)"
        found = sorted(glob.glob(glob.escape(base) + ".en*.srt"))
        found = [p for p in found if not p.endswith(".ai.en.srt")]
        if not found:
            return ""
        try:
            os.replace(found[0], target)
            return "İngilizce altyazı da indirildi"
        except OSError:
            return ""


# ----------------------------------------------------------------------------
class LinkDownloadMixin:
    """VideoStudioPlayer'a eklenir: indirmeyi başlatır, ilerlemeyi gösterir, bitince açar."""

    def _dl_init_state(self):
        self._dl_worker = None
        self._dl_note = ""

    def _dl_busy(self):
        return self._dl_worker is not None

    def start_link_download(self, url, referer="", ua="", quality=DEFAULT_QUALITY,
                            want_subs=True, outdir=""):
        if self._dl_busy():
            QMessageBox.information(self, "İndirme sürüyor",
                                    "Zaten bir indirme var. Bitmesini bekle ya da 🔗'a basıp iptal et.")
            return
        try:
            ffmpeg_hint = getattr(self, "LS_FFMPEG", None)
        except Exception:
            ffmpeg_hint = None
        w = LinkDownloadWorker(url, outdir, quality, want_subs, referer, ua,
                               ffmpeg_hint=ffmpeg_hint, parent=self)
        w.note.connect(self._dl_on_note)
        w.progress.connect(self._dl_on_progress)
        w.done_ok.connect(self._dl_on_ok)
        w.done_err.connect(self._dl_on_err)
        w.finished.connect(self._dl_on_finished)
        self._dl_worker = w
        self._dl_note = "İndirme başlıyor…"
        self.btn_url.setText("⬇ …")
        self.status_label.setText("⬇ " + self._dl_note)
        w.start()

    def _dl_on_note(self, text):
        self._dl_note = text
        self.status_label.setText("⬇ " + text)

    def _dl_on_progress(self, pct, extra):
        self.btn_url.setText(f"⬇ {pct:.0f}%")
        self.status_label.setText(f"⬇ {self._dl_note.rstrip('…')}  %{pct:.1f}"
                                  + (f"   {extra}" if extra else ""))

    def _dl_on_ok(self, path, info):
        self.open_file(path)
        # open_file durum yazısını temizler; sonucu onun ardından göster
        self.status_label.setText("✔ İndirildi: " + os.path.basename(path)
                                  + (f"  ({info})" if info else ""))

    def _dl_on_err(self, msg):
        self.status_label.setText("İndirme başarısız")
        QMessageBox.warning(self, "İndirme başarısız", msg)

    def _dl_on_finished(self):
        self._dl_worker = None
        self.btn_url.setText("Link")

    def _dl_cancel(self):
        w = self._dl_worker
        if w is not None:
            w.cancel()
            self.status_label.setText("İndirme iptal ediliyor…")

    def _dl_confirm_close(self):
        """Kapatırken indirme sürüyorsa sor; evet ise indirmeyi durdur."""
        w = self._dl_worker
        if w is None:
            return True
        r = QMessageBox.question(self, "İndirme sürüyor",
                                 "Bir indirme sürüyor. Kapatırsan indirme durur "
                                 "(sonra aynı linkle devam edebilirsin). Kapatılsın mı?")
        if r != QMessageBox.Yes:
            return False
        w.cancel()
        w.wait(4000)
        return True
