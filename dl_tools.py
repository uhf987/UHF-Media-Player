"""
Yardımcı programların (yt-dlp, ffmpeg, deno, aria2c) yönetimi.
(UHF Downloader'dan alındı; oynatıcıda yalnızca link indirme için kullanılır.)

Programın hiçbir şeye (Python, pip, PATH ayarı) ihtiyaç duymaması için resmi
Windows exe'leri 'bin' klasörüne indirilir ve oradan kullanılır.

Tek başına da çalışır (exe ile birlikte dağıtmak için):
    python tools.py <hedef_klasor>
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IS_WINDOWS = os.name == "nt"

_GH = "https://github.com"
_YTDLP = _GH + "/yt-dlp/yt-dlp/releases/latest/download/"
_FFMPEG = _GH + "/yt-dlp/FFmpeg-Builds/releases/download/latest/"
_DENO = _GH + "/denoland/deno/releases/latest/download/"
_ARIA = _GH + "/aria2/aria2/releases/download/release-1.37.0/"

_FFMPEG_ZIP = "ffmpeg-master-latest-win64-gpl-shared.zip"
_DENO_ZIP = "deno-x86_64-pc-windows-msvc.zip"

# name: görünen ad · main: kurulumun tamam sayılması için gereken dosyalar
# url: indirilecek dosya · sums: SHA-256 özet dosyası (ya da sabit sha256)
TOOLS = [
    {"name": "yt-dlp", "main": ["yt-dlp.exe"], "required": True,
     "url": _YTDLP + "yt-dlp.exe", "sums": _YTDLP + "SHA2-256SUMS"},
    {"name": "ffmpeg", "main": ["ffmpeg.exe", "ffprobe.exe"], "required": True,
     "url": _FFMPEG + _FFMPEG_ZIP, "sums": _FFMPEG + "checksums.sha256"},
    {"name": "deno", "main": ["deno.exe"], "required": False,
     "url": _DENO + _DENO_ZIP, "sums": _DENO + _DENO_ZIP + ".sha256sum"},
    {"name": "aria2c", "main": ["aria2c.exe"], "required": False,
     "url": _ARIA + "aria2-1.37.0-win-64bit-build1.zip",
     "sha256": "67d015301eef0b612191212d564c5bb0a14b5b9c4796b76454276a4d28d9b288"},
]

UPDATE_EVERY = 24 * 3600          # otomatik güncelleme kontrolü: günde bir
_STAMP = "last_update_check"


def app_dir():
    """exe'nin (ya da .py dosyasının) bulunduğu klasör."""
    if getattr(sys, "frozen", False):                 # PyInstaller
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))  # kaynak kod / Nuitka


def _writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".write_test")
        with open(probe, "w"):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def bin_dir():
    """
    Program klasöründeki 'bin' yazılabiliyorsa orası (taşınabilir kullanım),
    yazılamıyorsa (ör. Program Files) %LOCALAPPDATA% altı. İkinci durumda
    programla gelen dosyalar oraya kopyalanır ki güncellenebilsinler.
    """
    bundled = os.path.join(app_dir(), "bin")
    if _writable(bundled):
        return bundled
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    target = os.path.join(base, "UHFDownloader", "bin")
    os.makedirs(target, exist_ok=True)
    if os.path.isdir(bundled):
        for n in os.listdir(bundled):
            src, dst = os.path.join(bundled, n), os.path.join(target, n)
            if os.path.isfile(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass
    return target


def has_tool(d, tool):
    return all(os.path.isfile(os.path.join(d, f)) for f in tool["main"])


def missing_tools(d, names=None):
    """Eksik araçlar. names verilirse yalnızca o adlar (ör. ("yt-dlp", "deno")) sayılır."""
    return [t for t in TOOLS
            if (names is None or t["name"] in names) and not has_tool(d, t)]


# ── İndirme ────────────────────────────────────────────────────
def _fetch(url, dest, progress=None):
    """
    url'yi dest dosyasına indirir. Python'un indirmesi başarısız olursa
    (yeni kurulmuş Windows'ta sertifika, proxy vb.) Windows'un kendi
    curl.exe'si denenir.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "UHF-Downloader"})
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress and total:
                    progress(done * 100 // total)
        if total and done != total:
            raise OSError("download was cut off")
    except Exception as first:
        curl = shutil.which("curl")
        if not curl:
            raise
        res = subprocess.run(
            [curl, "-fsSL", "--retry", "2", "--connect-timeout", "30",
             "-o", dest, url],
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=NO_WINDOW)
        if res.returncode != 0:
            raise OSError(f"download failed: {first}")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _expected_hash(tool, tmp):
    """Yayıncının özet dosyasından beklenen SHA-256 değerini okur."""
    if "sha256" in tool:
        return tool["sha256"]
    path = tmp + ".sums"
    _fetch(tool["sums"], path)
    with open(path, "rb") as f:
        raw = f.read()
    os.remove(path)
    text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8",
                      errors="replace")
    fname = tool["url"].rsplit("/", 1)[-1]
    lines = text.splitlines()
    # Çok satırlı listede dosya adına göre; tek dosyalık özetlerde ilk 64 hane
    for line in lines:
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == fname:
            return parts[0].lower()
    found = re.findall(r"\b[0-9a-fA-F]{64}\b", text)
    if len(found) == 1:
        return found[0].lower()
    raise OSError(f"checksum for {fname} not found")


def _extract(zip_path, d, tool):
    """Zip içinden gereken exe/dll dosyalarını (klasörsüz) d'ye çıkarır."""
    with zipfile.ZipFile(zip_path) as z:
        picked = {}
        for info in z.infolist():
            base = info.filename.replace("\\", "/").rsplit("/", 1)[-1]
            low = base.lower()
            if low in tool["main"] or (tool["name"] == "ffmpeg" and low.endswith(".dll")):
                picked[base] = info
        lacking = [m for m in tool["main"] if m not in {n.lower() for n in picked}]
        if lacking:
            raise OSError("archive does not contain " + ", ".join(lacking))
        # Ana exe'ler en son yazılır: yarıda kalırsa kurulum eksik sayılır
        for base in sorted(picked, key=lambda n: n.lower() in tool["main"]):
            part = os.path.join(d, base + ".part")
            with z.open(picked[base]) as src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(part, os.path.join(d, base))


def install(d, tool, log):
    """Tek bir aracı indirir, doğrular ve kurar. Hata olursa istisna fırlatır."""
    os.makedirs(d, exist_ok=True)
    name = tool["name"]
    tmp = os.path.join(d, name + ".download")
    shown = [-10]

    def progress(pct):
        if pct >= shown[0] + 10:
            shown[0] = pct - pct % 10
            log(f"⬇ Downloading {name}... {shown[0]}%", True)

    try:
        log(f"⬇ Downloading {name}...", False)
        want = _expected_hash(tool, tmp)
        _fetch(tool["url"], tmp, progress)
        if _sha256(tmp) != want:
            raise OSError("checksum mismatch (broken download), try again")
        if tool["url"].endswith(".zip"):
            _extract(tmp, d, tool)
        else:
            os.replace(tmp, os.path.join(d, tool["main"][0]))
        log(f"✔ {name} installed", False)
    finally:
        for leftover in (tmp, tmp + ".sums"):
            if os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass


def install_missing(d, log, names=None):
    """Eksik araçları kurar. Kurulamayanların listesini döndürür."""
    failed = []
    for tool in missing_tools(d, names):
        try:
            install(d, tool, log)
        except Exception as e:
            failed.append(tool)
            log(f"⚠ Could not install {tool['name']}: {e}", False)
    return failed


# ── Güncelleme ─────────────────────────────────────────────────
def _run(cmd, env=None, timeout=300):
    res = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, creationflags=NO_WINDOW, env=env,
        timeout=timeout)
    return res.returncode, res.stdout.decode("utf-8", errors="replace")


def update_due(d):
    try:
        return time.time() - os.path.getmtime(os.path.join(d, _STAMP)) > UPDATE_EVERY
    except OSError:
        return True


def _touch_stamp(d):
    try:
        with open(os.path.join(d, _STAMP), "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def update_ytdlp(d, log, env=None):
    """bin klasöründeki yt-dlp.exe'yi kendi güncelleyicisiyle (-U) yeniler."""
    exe = os.path.join(d, "yt-dlp.exe")
    if not os.path.isfile(exe):
        return False
    try:
        log("⟳ Checking for yt-dlp updates...", False)
        rc, out = _run([exe, "--ignore-config", "-U"], env=env)
        for line in out.splitlines():
            if line.strip():
                log("   " + line.strip(), False)
        if rc != 0:
            log("⚠ yt-dlp update failed (current version will be used)", False)
            return False
        _touch_stamp(d)
        return True
    except Exception as e:
        log(f"⚠ yt-dlp update failed: {e}", False)
        return False


def update_deno(d, log, env=None):
    exe = os.path.join(d, "deno.exe")
    if not os.path.isfile(exe):
        return
    try:
        log("⟳ Checking for deno updates...", False)
        rc, _ = _run([exe, "upgrade"], env=env)
        log("✔ deno checked" if rc == 0 else "⚠ deno update failed", False)
    except Exception as e:
        log(f"⚠ deno update failed: {e}", False)


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(app_dir(), "bin")

    def _print(text, progress=False):
        # Windows konsolu emoji basamayabilir
        print(text.encode("ascii", "ignore").decode().strip(), flush=True)

    sys.exit(1 if install_missing(target, _print) else 0)
