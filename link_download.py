# -*- coding: utf-8 -*-
"""
Link indirme motoru (yt-dlp) - UHF Player
-----------------------------------------
Arayüz download_window.py içindedir; burada yalnızca iş yapan kısım vardır:

  ProbeWorker         : linkteki gerçek çözünürlükleri bulur (Kalite listesi)
  LinkDownloadWorker  : tek bir linki indirir (hız modu, çerez, altyazı)
  parse_clip          : panodaki linki (ve varsa başlıkları) ayrıştırır (AUTO)

Araçlar (yt-dlp, ffmpeg, deno, aria2c) ilk kullanımda 'bin' klasörüne indirilir ve
günde bir güncellenir (dl_tools.py).

YouTube'un kendi (elle yazılmış) İngilizce altyazısı varsa birlikte indirilir ve
film.ai.en.srt adıyla kaydedilir; böylece 🎙 beklemeden doğrudan 🌐 çeviriye geçilir.
"""

import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading

from PyQt5.QtCore import QThread, pyqtSignal

import dl_tools

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Kalite: "best" | "audio" | çözünürlük (int, ör. 720)
Q_BEST = "best"
Q_AUDIO = "audio"
LABEL_BEST = "En iyi"
LABEL_AUDIO = "Yalnızca ses (mp3)"

# Hız modu: anahtar -> (ad, -N parça sayısı, aria2c)
SPEED_MODES = {
    "normal": ("Normal (tek bağlantı)", 1, False),
    "fast": ("Hızlı (8 parça)", 8, False),
    "turbo": ("Çok hızlı (16 parça + aria2c)", 16, True),
}
SPEED_DEFAULT = "turbo"

KNOWN_HEADERS = ("referer", "origin", "user-agent", "cookie")
VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".ts", ".avi")

# yt-dlp ilerleme satırı:  [download]  42.3% of 100.00MiB at 5.00MiB/s ETA 00:12
PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
SPEED_RE = re.compile(r"\bat\s+(\S+/s)")
ETA_RE = re.compile(r"ETA\s+(\S+)")
# aria2c ilerleme satırı:  [#a1b2c3 3.2MiB/10MiB(32%) CN:16 DL:2.1MiB ETA:3s]
ARIA_RE = re.compile(r"\[#\w+\s+[\d.]+\w*/[\d.]+\w*\((\d+)%\)")
ARIA_DL_RE = re.compile(r"DL:([^\s\]]+)")
ARIA_ETA_RE = re.compile(r"ETA:([^\s\]]+)")
MERGE_PREFIXES = ("[Merger]", "[ExtractAudio]", "[VideoRemuxer]", "[FixupM3u8]",
                  "[FixupM4a]", "[FixupStretched]", "[FixupTimestamp]")

_tools_lock = threading.Lock()      # iki iş aynı anda araç kurmasın/güncellemesin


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
    """yt-dlp'yi ve başlattığı ffmpeg/aria2c süreçlerini sonlandırır."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        pass


def _popen(cmd, env, **kw):
    return subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env,
        start_new_session=(os.name != "nt"),
        text=True, encoding="utf-8", errors="replace", **kw)


# ---------------------------------------------------------------- pano / başlık
def parse_clip(text):
    """
    Pano metnini (url, başlıklar) olarak ayırır (UHF Downloader ile aynı).
    Düz link  -> (link, {})
    Eklenti   -> ilk satır link, sonraki satırlar 'Referer: ...' gibi.
    'yt-dlp ...' komutu da çözülür. Link değilse (None, {}).
    """
    text = (text or "").strip()
    if text.startswith("yt-dlp "):
        return _parse_command(text)
    if not text.lower().startswith(("http://", "https://")):
        return None, {}
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if " " in lines[0]:                     # linkle başlayan düz yazı, link değil
        return None, {}
    headers = {}
    for l in lines[1:]:
        name, sep, val = l.partition(":")
        if sep and name.strip().lower() in KNOWN_HEADERS:
            headers[name.strip()] = val.strip()
    return lines[0], headers


def _parse_command(text):
    try:
        toks = shlex.split(text)
    except ValueError:
        return None, {}
    url, headers, i = None, {}, 1
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if t in ("--referer", "--user-agent"):
            headers["Referer" if t == "--referer" else "User-Agent"] = nxt
            i += 2
        elif t == "--add-header":
            name, sep, val = nxt.partition(":")
            if sep and name.strip().lower() in KNOWN_HEADERS:
                headers[name.strip()] = val.strip()
            i += 2
        else:
            if t.startswith(("http://", "https://")):
                url = t
            i += 1
    return (url, headers) if url else (None, {})


def header_args(headers):
    args = []
    for name, val in (headers or {}).items():
        n = name.lower()
        if n == "referer":
            args += ["--referer", val]
        elif n == "user-agent":
            args += ["--user-agent", val]
        else:
            args += ["--add-header", f"{name}: {val}"]
    return args


# ---------------------------------------------------------------- argümanlar
def format_args(quality):
    """
    "best"  : en iyi görüntü + en iyi ses
    int     : o çözünürlük (-S res: kısa kenara bakar, dikey videoda da doğru çalışır)
    "audio" : yalnızca ses, mp3
    """
    if quality == Q_AUDIO:
        return ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    args = ["-f", "bv*+ba/b", "--merge-output-format", "mp4/mkv"]
    if quality != Q_BEST:
        args += ["-S", f"res:{int(quality)}"]
    return args


def speed_args(mode, env):
    """Hız moduna göre (yt-dlp argümanları, aria2c kullanılıyor mu)."""
    _name, n, want_aria = SPEED_MODES.get(mode, SPEED_MODES[SPEED_DEFAULT])
    if n <= 1:
        return [], False
    args = ["-N", str(n)]           # m3u8 / mpd parçaları paralel
    if want_aria and shutil.which("aria2c", path=env.get("PATH")):
        # düz dosyalar (mp4 ...) aria2c ile; m3u8/dash yt-dlp'nin kendi indiricisiyle
        args += ["--downloader", "aria2c", "--downloader", "dash,m3u8:native",
                 "--downloader-args", "aria2c:-x16 -s16 -k1M --summary-interval=1"]
        return args, True
    return args, False


def resolution_options(info):
    """yt-dlp -J çıktısından [(etiket, çözünürlük), ...] - büyükten küçüğe."""
    found = {}
    for f in info.get("formats") or [info]:
        if f.get("vcodec") == "none" or f.get("ext") == "mhtml":
            continue
        w, h = f.get("width"), f.get("height")
        res = min(w, h) if w and h else h
        if not res or res < 144:
            continue
        m = re.match(r"(\d{3,4})p", str(f.get("format_note") or ""))
        name = int(m.group(1)) if m else res
        if name != res and w and h:         # sinemaskop: "1080p (1920×800)"
            label = f"{name}p  ({w}×{h})"
        else:
            label = f"{res}p"
        if res not in found or m:
            found[res] = label
    return [(found[r], r) for r in sorted(found, reverse=True)]


def friendly_error(msg):
    low = msg.lower()
    if "does not pass filter" in low or "is_live" in low or "live event will begin" in low:
        return ("Bu bir canlı yayın. İndirilemez; yayını 🔗 ile açıp kırmızı ● ile kaydet.")
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube giriş istiyor (bot doğrulaması). Firefox'ta YouTube'a giriş yapıp "
                "tekrar dene; program Firefox çerezini kendiliğinden kullanır.")
    if "403" in low or "forbidden" in low:
        return ("403 Forbidden. Gelişmiş bölümüne Referer / User-Agent yaz "
                "ya da taze bir link al.")
    if "drm" in low:
        return "İçerik DRM korumalı, indirilemez."
    if "private video" in low or "members-only" in low or "sign in" in low:
        return "Video özel ya da giriş gerektiriyor (Firefox'ta giriş yapıp tekrar dene)."
    if "unsupported url" in low:
        return "Bu link desteklenmiyor (yt-dlp tanımadı)."
    return msg


# ---------------------------------------------------------------- araçlar
def prepare_tools(note, ffmpeg_hint=None, aria=False, force_update=False,
                  cancelled=lambda: False):
    """Eksik araçları kurar, günde bir günceller. (bindir, env) döndürür."""
    bindir = dl_tools.bin_dir()
    env = dict(os.environ)
    env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    if os.name != "nt":             # araç indirici yalnızca Windows exe'leri içindir
        return bindir, env

    def log(text, progress=False):
        note(text.replace("Downloading", "İndiriliyor").replace("installed", "kuruldu"))

    with _tools_lock:
        ff_ok = bool(ffmpeg_hint and os.path.isfile(ffmpeg_hint))
        names = ["yt-dlp", "deno"] + ([] if ff_ok else ["ffmpeg"]) + (["aria2c"] if aria else [])
        if dl_tools.missing_tools(bindir, names):
            note("Gerekli araçlar indiriliyor (yalnızca ilk kullanımda)…")
            dl_tools.install_missing(bindir, log, names)
        if os.path.isfile(os.path.join(bindir, "yt-dlp.exe")) and not cancelled() \
                and (force_update or dl_tools.update_due(bindir)):
            note("yt-dlp güncelleniyor…")
            dl_tools.update_ytdlp(bindir, log, env)
            dl_tools.update_deno(bindir, log, env)
    return bindir, env


def _base_cmd(ytdlp, bindir, ffmpeg_hint=None):
    cmd = [ytdlp, "--ignore-config", "--encoding", "utf-8",
           "--no-playlist", "--windows-filenames"]
    if ffmpeg_hint and os.path.isfile(ffmpeg_hint):
        cmd += ["--ffmpeg-location", os.path.dirname(os.path.abspath(ffmpeg_hint))]
    elif os.path.isfile(os.path.join(bindir, "ffmpeg.exe")):
        cmd += ["--ffmpeg-location", bindir]
    deno = os.path.join(bindir, "deno.exe")
    if os.path.isfile(deno):
        cmd += ["--js-runtimes", "deno:" + deno]
    return cmd


class _YtdlpThread(QThread):
    """İptal edilebilen, çerez yedeği olan ortak taban."""

    def __init__(self, url, headers=None, cookies="", ffmpeg_hint=None, parent=None):
        super().__init__(parent)
        self.url = url
        self.headers = dict(headers or {})
        self.cookies = cookies
        self.ffmpeg_hint = ffmpeg_hint
        self._cancel = False
        self._proc = None
        self._use_browser = True

    def cancel(self):
        self._cancel = True
        p = self._proc
        if p is not None:
            kill_tree(p)

    def _cookie_args(self):
        if self.cookies:
            return ["--cookies", self.cookies]
        if self._use_browser and has_firefox_profile():
            return ["--cookies-from-browser", "firefox"]
        return []

    def _start(self, cmd, env, **kw):
        self._proc = _popen(cmd, env, **kw)
        if self._cancel:
            kill_tree(self._proc)
        return self._proc

    def _capture(self, args, env):
        """Kısa yt-dlp çağrısı. Firefox çerezi okunamazsa çerezsiz tekrar dener."""
        while True:
            cookie = self._cookie_args()
            p = self._start(args + cookie + header_args(self.headers) + [self.url], env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate()
            self._proc = None
            if (p.returncode != 0 and not self._cancel
                    and "--cookies-from-browser" in cookie and "cookie" in err.lower()):
                self._use_browser = False
                continue
            return p.returncode, out, err


class ProbeWorker(_YtdlpThread):
    """Linkteki çözünürlükleri bulur."""
    note = pyqtSignal(str)
    result = pyqtSignal(str, object, str)   # url, [(etiket, res)], başlık ya da hata

    def run(self):
        try:
            bindir, env = prepare_tools(self.note.emit, self.ffmpeg_hint,
                                        cancelled=lambda: self._cancel)
            ytdlp = find_ytdlp(bindir)
            if self._cancel:
                return
            if not ytdlp:
                self.result.emit(self.url, [], "yt-dlp kurulamadı.")
                return
            rc, out, err = self._capture(
                _base_cmd(ytdlp, bindir, self.ffmpeg_hint) + ["-J", "--flat-playlist"], env)
            if self._cancel:
                return
            if rc != 0:
                lines = [l for l in err.splitlines() if "ERROR" in l]
                msg = lines[-1].split("ERROR:", 1)[-1].strip() if lines else f"hata {rc}"
                self.result.emit(self.url, [], friendly_error(msg))
                return
            info = json.loads(out)
            if info.get("is_live"):
                self.result.emit(self.url, [], friendly_error("is_live"))
                return
            options = [] if info.get("_type") == "playlist" else resolution_options(info)
            self.result.emit(self.url, options, info.get("title") or "")
        except Exception as e:
            if not self._cancel:
                self.result.emit(self.url, [], str(e))


class LinkDownloadWorker(_YtdlpThread):
    note = pyqtSignal(str)                  # durum yazısı
    title = pyqtSignal(str)                 # dosya adı belli oldu
    progress = pyqtSignal(float, str, str)  # yüzde, hız, kalan süre
    done_ok = pyqtSignal(str, str)          # dosya yolu, ek bilgi
    done_err = pyqtSignal(str)

    def __init__(self, url, outdir, quality=Q_BEST, speed=SPEED_DEFAULT, want_subs=True,
                 headers=None, cookies="", ffmpeg_hint=None, parent=None):
        super().__init__(url, headers, cookies, ffmpeg_hint, parent)
        self.outdir = outdir
        self.quality, self.speed = quality, speed
        self.want_subs = want_subs and quality != Q_AUDIO

    def _parse_progress(self, line):
        m = PROGRESS_RE.search(line)
        if m:
            s, e = SPEED_RE.search(line), ETA_RE.search(line)
            self.progress.emit(float(m.group(1)), s.group(1) if s else "",
                               e.group(1) if e else "")
            return True
        m = ARIA_RE.search(line)
        if m:
            s, e = ARIA_DL_RE.search(line), ARIA_ETA_RE.search(line)
            self.progress.emit(float(m.group(1)), s.group(1) + "/s" if s else "",
                               e.group(1) if e else "")
            return True
        return False

    def _run_once(self, cmd, env):
        """(çıkış kodu, son hata satırı)"""
        p = self._start(cmd, env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        err, streams = "", 0
        for raw in p.stdout:
            line = raw.strip()
            if not line or self._parse_progress(line):
                continue
            if line.startswith("[download] Destination:"):
                if not line.endswith((".srt", ".vtt")):
                    streams += 1
                    self.note.emit("indiriliyor" if streams == 1 else "ses indiriliyor")
            elif line.startswith(MERGE_PREFIXES):
                self.note.emit("birleştiriliyor")
                self.progress.emit(100.0, "", "")
            if "ERROR" in line:
                err = line.split("ERROR:", 1)[-1].strip()
            elif not err and "does not pass filter" in line:
                err = line
        p.wait()
        self._proc = None
        return p.returncode, err

    def _output_template(self, base, env):
        """
        Aynı adda bitmiş bir dosya varsa ' (2)' ekler. Aksi halde yt-dlp "zaten
        indirilmiş" deyip eski (belki başka kalitedeki) dosyayı bırakır.
        Yarım kalan (.part) indirmeler aynı adla kaldığı yerden devam eder.
        """
        plain = os.path.join(self.outdir.replace("%", "%%"), "%(title).120B.%(ext)s")
        rc, out, _err = self._capture(
            base + format_args(self.quality)
            + ["--simulate", "--print", "filename", "-o", plain], env)
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        if rc != 0 or not lines:
            return plain            # asıl indirme hatayı gösterecek
        stem = os.path.splitext(lines[-1])[0]
        exts = (".mp3",) if self.quality == Q_AUDIO else VIDEO_EXTS
        name, i = stem, 2
        while any(os.path.exists(name + x) for x in exts):
            name, i = f"{stem} ({i})", i + 1
        self.title.emit(os.path.basename(name))
        return name.replace("%", "%%") + ".%(ext)s"

    def run(self):
        tmp_list = None
        try:
            _n, _count, aria = SPEED_MODES.get(self.speed, SPEED_MODES[SPEED_DEFAULT])
            self.note.emit("hazırlanıyor")
            bindir, env = prepare_tools(self.note.emit, self.ffmpeg_hint, aria=aria,
                                        cancelled=lambda: self._cancel)
            if self._cancel:
                return
            ytdlp = find_ytdlp(bindir)
            if not ytdlp:
                self.done_err.emit("yt-dlp kurulamadı. İnternet bağlantısını kontrol edip tekrar dene.")
                return
            os.makedirs(self.outdir, exist_ok=True)

            base = _base_cmd(ytdlp, bindir, self.ffmpeg_hint) + ["--playlist-items", "1"]
            self.note.emit("bağlanılıyor")
            out_template = self._output_template(base, env)
            if self._cancel:
                return

            fd, tmp_list = tempfile.mkstemp(prefix="uhf_dl_", suffix=".txt")
            os.close(fd)
            fast, using_aria = speed_args(self.speed, env)
            subs = self.want_subs
            while True:
                cmd = base + format_args(self.quality) + [
                    "--newline", "--progress", "--no-mtime", "--match-filters", "!is_live",
                    "-o", out_template, "--print-to-file", "after_move:filepath", tmp_list]
                if subs:
                    cmd += ["--write-subs", "--sub-langs", "en.*,en", "--convert-subs", "srt"]
                cookie = self._cookie_args()
                cmd += cookie + header_args(self.headers) + fast + [self.url]
                rc, err = self._run_once(cmd, env)
                if self._cancel:
                    return
                if rc == 0:
                    break
                if "--cookies-from-browser" in cookie and "cookie" in err.lower():
                    self._use_browser = False
                    self.note.emit("çerezsiz deneniyor")
                elif subs and "subtitle" in err.lower():
                    subs = False        # altyazı alınamadı diye video da gitmesin
                    self.note.emit("altyazısız deneniyor")
                elif using_aria:
                    fast, using_aria = fast[:2], False      # yalnızca -N kalır
                    self.note.emit("aria2c olmadan deneniyor")
                else:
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
                # canlı yayın süzgeci: yt-dlp 0 döndürür ama hiçbir şey indirmez
                self.done_err.emit(friendly_error(err) if err else
                                   "İndirme bitti ama dosya bulunamadı.")
                return

            info = self._place_subtitle(path) if subs else ""
            if self.want_subs and not subs:
                info = "altyazı indirilemedi"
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
        if not found:
            return ""
        try:
            os.replace(found[0], target)
            return "İngilizce altyazı da indirildi"
        except OSError:
            return ""
