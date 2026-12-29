"""Ses senkronlama: videoya uyumlu bir altyazıyı ölçü alıp, senkronu bozuk (dublaj) ses
dosyasını parça parça yerine oturtur. Boşluklar videonun orijinal sesiyle doldurulur.

  1. Dublaj sesi Whisper ile yazıya dökülür (<ses>.dokum.srt olarak saklanır, tekrar kullanılır).
  2. subtitle_sync ile döküm, uyumlu altyazıya hizalanır: video = a * ses + b (parça parça).
  3. Tek bir hız oranı (a) belirlenir, aynı kaymaya sahip parçalar birleştirilir.
  4. Dublaj ve orijinal sesteki ortak müzik/efektler karşılaştırılarak kayma inceltilir ve
     kesim yerleri bulunur (ortak ses yoksa bu adım kendiliğinden etkisiz kalır).
  5. Yeni ses dosyası videonun süresiyle birebir aynı uzunlukta yazılır.

Pencere:        python audio_sync.py
Komut satırı:   python audio_sync.py film.mkv altyazi.srt dublaj.ac3 [-o cikti.ac3]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback

import numpy as np

import subtitle_sync as S

SR = 48000                 # çıktı örnekleme hızı
ASR = 8000                 # karşılaştırma için örnekleme hızı
HOP = 80                   # 10 ms
FPS_F = ASR / HOP          # saniyedeki özellik karesi
MERGE_TOL = 0.6            # komşu parçaların kayması bundan yakınsa aynı parçadır (sn)
FADE = 0.02                # ek yerlerinde yumuşatma (sn)
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def is_frozen():
    """Derlenmiş exe mi? PyInstaller sys.frozen ayarlar; Nuitka ise modüle __compiled__ ekler."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def _bin(name):
    """ffmpeg/ffprobe: program klasörü ve alt klasörleri, PATH, Subtitle Edit ve XXL klasörleri."""
    exe = name + (".exe" if os.name == "nt" else "")
    base = os.path.dirname(os.path.abspath(sys.executable if is_frozen() else __file__))
    p = os.path.join(base, exe)
    if os.path.isfile(p):
        return p
    found = shutil.which(name)
    if found:
        return found
    roots = [base]
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(os.path.join(appdata, "Subtitle Edit"))
    try:
        import live_subtitle as LIVE
        xxl = LIVE.find_xxl_exe()
        if xxl:
            roots.append(os.path.dirname(xxl))
    except Exception:
        pass
    for root in roots:
        for d, dirs, files in os.walk(root):
            if d[len(root):].count(os.sep) >= 3:
                dirs[:] = []
            if exe in files:
                return os.path.join(d, exe)
    return None


def tool(name):
    path = _bin(name)
    if not path:
        raise RuntimeError(f"{name} bulunamadı. {name}.exe dosyasını audio_sync.py ile aynı klasöre koyun:\n"
                           + os.path.dirname(os.path.abspath(__file__)))
    return path


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} hatası: {p.stderr.decode(errors='replace')[-600:]}")
    return p.stdout


def _probe_with_ffmpeg(path):
    """ffprobe yoksa aynı bilgiyi 'ffmpeg -i' çıktısından okur. -> (süre | None, [kanal])"""
    p = subprocess.run([tool("ffmpeg"), "-hide_banner", "-i", path], capture_output=True,
                       creationflags=NO_WINDOW)
    text = p.stderr.decode("utf-8", errors="replace")
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", text)
    duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    channels = []
    for layout in re.findall(r"Stream #.*?: Audio: .*?\d+ Hz, ([^,\r\n]+)", text):
        n = re.match(r"(\d+) channels", layout)
        d = re.match(r"(\d)\.(\d)", layout)
        if n:
            channels.append(int(n.group(1)))
        elif d:
            channels.append(int(d.group(1)) + int(d.group(2)))
        else:
            channels.append({"mono": 1, "stereo": 2, "quad": 4, "downmix": 2}.get(layout.split("(")[0].strip(), 2))
    return duration, channels


def probe(path, track):
    """-> (süre_sn, kanal_sayısı)"""
    ffprobe = _bin("ffprobe")
    if ffprobe:
        j = json.loads(run([ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,channels",
                            "-of", "json", path]))
        duration = float(j["format"]["duration"])
        channels = [int(s["channels"]) for s in j.get("streams", []) if s.get("codec_type") == "audio"]
    else:
        duration, channels = _probe_with_ffmpeg(path)
    if track >= len(channels):
        raise RuntimeError(f"{os.path.basename(path)} dosyasında {track}. ses izi yok ({len(channels)} iz var).")
    if not duration:
        raise RuntimeError(f"{os.path.basename(path)} dosyasının süresi okunamadı.")
    return duration, channels[track]


def decode(path, track, out, rate, ch, extra=None):
    """Ses izini ham s16le dosyaya açar. aresample=first_pts=0: kap içindeki başlangıç gecikmesi korunur."""
    af = "aresample=async=1:first_pts=0"
    if extra:
        af += "," + extra
    run([tool("ffmpeg"), "-y", "-v", "error", "-i", path, "-map", f"0:a:{track}", "-vn", "-af", af,
         "-ac", str(ch), "-ar", str(rate), "-f", "s16le", out])
    return np.memmap(out, dtype=np.int16, mode="r").reshape(-1, ch)


# ============================================================== 1) döküm
def clean_ref(cues):
    """İşitme engelli notları, şarkı satırları ve biçim etiketleri konuşma değildir."""
    out = []
    for c in cues:
        t = re.sub(r"<[^>]+>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)", " ", c["text"])
        if "♪" in t or not re.search(r"\w", t):
            continue
        out.append({"start": c["start"], "end": c["end"], "text": " ".join(t.split())})
    return out


def local_models():
    """Bilgisayarda hazır duran modeller: [(ad, klasör)]. İlk sıradaki, oynatıcıda seçili olandır."""
    found, sel = [], None
    try:
        import live_subtitle as LIVE
        found = [(e["label"], e["path"]) for e in LIVE.whisper_entries() if e["downloaded"]]
        sel = LIVE.resolve_whisper(LIVE.selected_whisper_id())
    except Exception:
        pass
    # live_subtitle yüklenemese de programın model klasörüne doğrudan bak
    root = os.environ.get("UHF_DATA_DIR") or (
        os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "UHF") if os.name == "nt"
        else os.path.expanduser("~/.local/share/uhf"))
    wd = os.path.join(root, "whisper")
    if os.path.isdir(wd):
        for n in sorted(os.listdir(wd), reverse=True):
            d = os.path.join(wd, n)
            if os.path.isfile(os.path.join(d, "model.bin")) and os.path.isfile(os.path.join(d, ".complete")):
                if os.path.normcase(d) not in [os.path.normcase(f[1]) for f in found]:
                    found.append((n.replace("faster-whisper-", ""), d))
    found.sort(key=lambda f: 0 if sel and os.path.normcase(f[1]) == os.path.normcase(sel) else 1)
    return found


def resolve_model(model):
    """-> yerel model klasörü. Araç hiçbir zaman kendiliğinden model indirmez."""
    found = local_models()
    if not model:
        if found:
            return found[0][1]
        raise RuntimeError("Bilgisayarda hazır Whisper modeli bulunamadı. Oynatıcıdan indirin ya da "
                           "--model ile model klasörünü verin.")
    if os.path.isfile(os.path.join(model, "model.bin")):
        return model
    for name, d in found:
        if model in (name, os.path.basename(d), os.path.basename(d).replace("faster-whisper-", "")):
            return d
    raise RuntimeError(f"'{model}' modeli bilgisayarda bulunamadı.")


class Heartbeat:
    """Uzun ve sessiz adımlarda programın çalıştığını gösterir."""

    def __init__(self, say, what, every=20):
        self.say, self.what, self.every = say, what, every
        self.done = threading.Event()

    def _beat(self):
        t = 0
        while not self.done.wait(self.every):
            t += self.every
            self.say(f"  …{self.what} sürüyor ({t // 60} dk {t % 60} sn)")

    def __enter__(self):
        threading.Thread(target=self._beat, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.done.set()


# Whisper ayrı bir süreçte çalışır: eksik/uyumsuz CUDA DLL'leri gibi hatalar Python istisnası
# vermeden süreci öldürebilir. Böylece pencere kapanmaz ve işlemciyle yeniden denenebilir.
# (Kod ayrı tutulur: bu süreçte PyQt hiç yüklenmez.)
_CHILD = r"""
import json, os, sys

def out(**k):
    print(json.dumps(k), flush=True)

path, wav, lang, want = sys.argv[1:5]
if sys.platform == "win32":
    import glob
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and glob.glob(os.path.join(glob.escape(d), "cu*64_*.dll")):
            try:
                os.add_dll_directory(d)
            except OSError:
                pass
dev = "cpu"
if want == "auto":
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.WinDLL("cublas64_12.dll", winmode=0)
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            dev = "cuda"
    except Exception as e:
        out(note="CUDA kullanilamiyor: %s" % e)
out(dev=dev)
from faster_whisper import WhisperModel
m = WhisperModel(path, device=dev, compute_type="float16" if dev == "cuda" else "int8",
                 local_files_only=True)
out(loaded=True)
# Ses diziye burada çevrilir: faster-whisper'ın dosya okuyucusu (PyAV) bazı sürümlerde hata veriyor
import wave
import numpy as np
with wave.open(wav, "rb") as w:
    audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
segs, info = m.transcribe(audio, language=lang or None, word_timestamps=True, vad_filter=True,
                          condition_on_previous_text=False)
for s in segs:
    words = []
    if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0):
        words = [[w.start, w.end, w.word] for w in (s.words or [])]
    out(words=words, pct=int(100 * s.end / max(info.duration, 1)))
out(done=True)
sys.stdout.flush()
os._exit(0)      # CTranslate2 GPU belleğini bırakırken Windows'ta çökebiliyor
"""


def _add_cuda_paths():
    """cublas/cudnn DLL klasörlerini PATH'e ekler: programın bildiği yerler, pip ile kurulan
    nvidia paketleri ve Subtitle Edit'in faster-whisper-xxl klasörü."""
    dirs, xxl = [], None
    try:
        import live_subtitle as LIVE
        LIVE.add_cuda_dll_dirs()
        xxl = LIVE.find_xxl_exe()
    except Exception:
        pass
    for base in sys.path:
        nv = os.path.join(base or ".", "nvidia")
        if os.path.isdir(nv):
            dirs += [os.path.join(nv, n, "bin") for n in os.listdir(nv)]
    if xxl:
        root = os.path.dirname(xxl)
        dirs += [root, os.path.join(root, "_xxl_data"), os.path.join(root, "_xxl_data", "torch", "lib")]
    dirs = [d for d in dirs if os.path.isdir(d) and any(
        f.lower().startswith(("cublas", "cudnn")) and f.lower().endswith(".dll") for f in os.listdir(d))]
    if dirs:                      # sona eklenir: başka klasörlerdeki aynı adlı DLL'leri gölgelemesin
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + os.pathsep.join(dirs)


def check(stop):
    if stop is not None and stop.is_set():
        raise S.Stopped()


def _run_child(path, wav, language, want, errlog, say, stop):
    """-> (kelimeler | None, kullanılan_aygıt, çıkış_kodu)"""
    env = dict(os.environ, PYTHONFAULTHANDLER="1", PYTHONIOENCODING="utf-8")
    words, done, dev, last = [], False, None, -1
    with open(errlog, "ab") as err:
        err.write(f"\n===== deneme: {want} =====\n".encode())
        err.flush()
        proc = subprocess.Popen([sys.executable, "-u", "-c", _CHILD, path, wav, language or "", want],
                                stdout=subprocess.PIPE, stderr=err, env=env,
                                cwd=os.path.dirname(wav), creationflags=NO_WINDOW)
        def watch():                              # iptal: alt süreci hemen sonlandır
            while proc.poll() is None:
                if stop.wait(0.3):
                    proc.kill()
                    break
        threading.Thread(target=watch, daemon=True).start()
        try:
            with Heartbeat(say, "ses tanıma", 30):
                for raw in proc.stdout:
                    try:
                        j = json.loads(raw)
                    except ValueError:
                        continue
                    if "note" in j:
                        say(j["note"])
                    elif "dev" in j:
                        dev = j["dev"]
                        say("Whisper modeli diskten yükleniyor ("
                            + ("ekran kartı" if dev == "cuda" else "işlemci") + ")…")
                        if dev == "cpu":
                            say("İşlemcide large-v3 ile uzun bir film saatler sürebilir; "
                                "large-v3-turbo ya da medium çok daha hızlıdır.")
                    elif "loaded" in j:
                        say("Model yüklendi. Konuşmalar taranıyor; ilk yüzde birkaç dakika sürebilir…")
                    elif "words" in j:
                        words += [tuple(w) for w in j["words"]]
                        if j["pct"] > last:
                            last = j["pct"]
                            say(f"Ses yazıya dökülüyor… %{last}")
                    elif "done" in j:
                        done = True
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
    check(stop)
    return (words if done else None), dev, proc.returncode


def find_xxl():
    """Oynatıcının bildiği ya da program klasörünün içindeki faster-whisper-xxl (yoksa None)."""
    try:
        import live_subtitle as LIVE
        exe = LIVE.find_xxl_exe()
        if exe:
            return exe
    except Exception:
        pass
    base = os.path.dirname(os.path.abspath(sys.executable if is_frozen() else __file__))
    for d, dirs, files in os.walk(base):
        if d[len(base):].count(os.sep) >= 3:
            dirs[:] = []
        for n in ("faster-whisper-xxl.exe", "faster-whisper-xxl"):
            if n in files:
                return os.path.join(d, n)
    return None


def _live_worker(path, language, stop, say):
    """Oynatıcının tanıma kodunu (live_subtitle) bu iş parçacığında çalıştırmak için nesne."""
    import live_subtitle as LIVE
    from PyQt5.QtCore import Qt
    w = LIVE.TranscribeWorker("", model_path=path, model_label=os.path.basename(path),
                              ffmpeg=_bin("ffmpeg") or "ffmpeg", no_window=NO_WINDOW, language=language)
    w._stop = stop
    last = [None]

    def progress(pct, text):
        line = text if pct < 0 else f"{text} %{pct}"
        if line != last[0]:
            last[0] = line
            say(line)

    w.progress.connect(progress, Qt.DirectConnection)
    return LIVE, w


def _engine_cues(path, wav, language, stop, say):
    """Önce faster-whisper-xxl; derlenmiş programda (alt Python süreci açılamaz) oynatıcının
    kendi tanıyıcısı. -> satırlar | None (alt süreç yolu kullanılsın)"""
    xxl, frozen = find_xxl(), is_frozen()
    if not xxl and not frozen:
        return None
    try:
        LIVE, w = _live_worker(path, language, stop, say)
    except Exception as e:  # noqa: BLE001
        if frozen:
            raise
        say(f"Oynatıcının tanıma modülü yüklenemedi ({e}).")
        return None
    segs, error = None, None
    try:
        if xxl:
            say(f"Döküm motoru: {xxl}")
            try:
                with Heartbeat(say, "faster-whisper-xxl", 60):
                    segs, _ = w._transcribe_xxl(xxl, wav)
            except LIVE.Stopped:
                raise
            except Exception as e:  # noqa: BLE001
                error = e
                say(f"faster-whisper-xxl ile olmadı: {e}")
        if segs is None and frozen:
            from faster_whisper import WhisperModel
            for dev, ctype in ([("cuda", "float16")] if LIVE.cuda_available() else []) + [("cpu", "int8")]:
                try:
                    segs, _ = w._transcribe(WhisperModel, wav, dev, ctype)
                    break
                except LIVE.Stopped:
                    raise
                except Exception as e:  # noqa: BLE001
                    error = e
    except LIVE.Stopped:
        raise S.Stopped()
    if segs is None:
        if frozen:
            raise RuntimeError(f"Ses tanıma başarısız: {error}")
        return None
    return LIVE.filter_segments(segs)


def transcribe(audio, track, model, language, tmp, say, stop=None):
    stop = stop or threading.Event()
    path = resolve_model(model)
    say(f"Model: {path}")
    _add_cuda_paths()                             # PATH'i alt süreç de görür
    wav = os.path.join(tmp, "asr.wav")
    say("Dublaj sesi çıkarılıyor…")
    run([tool("ffmpeg"), "-y", "-v", "error", "-i", audio, "-map", f"0:a:{track}", "-vn",
         "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000", wav])
    check(stop)
    cues = _engine_cues(path, wav, language, stop, say)
    if cues is not None:
        return cues
    errlog = os.path.splitext(audio)[0] + ".whisper-hata.txt"
    if os.path.exists(errlog):
        os.remove(errlog)
    words, dev, code = _run_child(path, wav, language, "auto", errlog, say, stop)
    first_ok = words is not None
    if words is None and dev != "cpu":
        say(f"Ekran kartıyla çalışmadı (çıkış kodu {code}). İşlemciyle yeniden deneniyor…")
        words, dev, code = _run_child(path, wav, language, "cpu", errlog, say, stop)
    if words is None:
        with open(errlog, "rb") as f:
            tail = f.read().decode("utf-8", errors="replace")[-1500:]
        if "No module named 'faster_whisper'" in tail:
            raise RuntimeError(
                "Programı çalıştıran Python'da faster-whisper yüklü değil:\n" + sys.executable +
                "\nYa pencereden faster-whisper-xxl.exe dosyasını seçin, ya da oynatıcıyı "
                "faster-whisper kurulu Python ile başlatın: py -3.12 video_studio_player.py")
        raise RuntimeError(f"Ses tanıma çöktü (çıkış kodu {code}). Ayrıntı: {errlog}\n{tail}")
    if first_ok:
        os.remove(errlog)
    else:
        say(f"Ekran kartı hatasının ayrıntısı: {errlog}")
    return words_to_cues(words)


def words_to_cues(words):
    """[(bas, bit, kelime)] -> altyazı benzeri satırlar (duraklama / cümle sonu / süre ile bölünür)."""
    cues, cur = [], []

    def flush():
        if cur:
            cues.append({"start": cur[0][0], "end": cur[-1][1], "text": "".join(w[2] for w in cur).strip()})
            cur.clear()

    for w in words:
        if cur and (w[0] - cur[-1][1] > 0.6 or w[1] - cur[0][0] > 6.0):
            flush()
        cur.append(w)
        if w[2].strip().endswith((".", "?", "!", "…")) and w[1] - cur[0][0] >= 1.0:
            flush()
    flush()
    return cues


# ============================================================== 2-3) altyazıyla hizalama
def text_ratio(asr, ref, thr=0.4, tol=0.5, reach=300.0):
    """Hız oranını yazı eşleşmelerinden seçer. Kesilmiş/uzatılmış sürümlerde kayma basamak basamak
    büyür; tüm filme tek doğru uydurmak bu basamakları hız farkı sanır. Burada her aday oran için
    yalnızca birbirine yakın (reach sn) satır çiftlerinin aynı kaymayı söyleyip söylemediği sayılır.
    -> oran | None (yazı benzerliği yetersiz: ör. döküm ve altyazı farklı dilde)"""
    rw = [_words(c["text"]) for c in ref]
    pairs = []
    for i, c in enumerate(asr):
        mine = _words(c["text"])
        if len(mine) < 2:
            continue
        for w, r in zip(rw, ref):
            if w and len(mine & w) / len(mine | w) >= thr:
                pairs.append((i, c["start"], r["start"]))
    if len(pairs) < 20:
        return None
    line, x, y = (np.array(v) for v in zip(*pairs))
    near = (np.abs(x[:, None] - x[None, :]) <= reach) & (line[:, None] != line[None, :])

    def score(r):
        d = y - r * x
        err = np.abs(d[:, None] - d[None, :])
        return float((near * np.clip(1.0 - err / tol, 0, None)).sum())

    cand = sorted(set(float(r) for r in S.COMMON_RATIOS) | {1.0})
    scores = {r: score(r) for r in cand}
    best = max(cand, key=scores.get)
    if scores[best] < 40:
        return None
    if scores[1.0] >= 0.95 * scores[best]:       # belirsizse hıza dokunma
        return 1.0
    return best


def scan_slope(hits, win=20.0):
    """Ses taramasında aynı parçadaki pencerelerin kayması zamanla düzenli artıyorsa hız oranı yanlıştır.
    -> saniye başına kayma artışı (kanıt yetersizse 0)"""
    slopes = [(c - b) / (v - u) for i, (u, b) in enumerate(hits) for v, c in hits[i + 1:]
              if win <= v - u <= 120 and abs(c - b) < 0.6]
    if len(slopes) < 15:
        return 0.0
    m = float(np.median(slopes))
    return m if abs(m) > 0.0004 else 0.0


def edge_parts(parts, asr, ref, a, fd, fo):
    """İlk parçadan önceki ve son parçadan sonraki kısa bölümler (ör. açılış jeneriğinden önceki giriş)
    ses taramasında yeterli pencere vermez. Orada art arda en az 3 dublaj satırı altyazıda aynı
    kaymayla bulunuyorsa ayrı parça yapılır; ortak ses varsa kayma onunla inceltilir."""
    if not parts or not ref or not asr:
        return parts
    rs = [c["start"] for c in ref]
    rw = [_words(c["text"]) for c in ref]
    parts = sorted(parts, key=lambda p: p["u0"])
    for head in (True, False):
        edge = parts[0] if head else parts[-1]
        lines = [c for c in asr if len(_words(c["text"])) >= 2]
        if not head:
            lines.reverse()
        run = []                                          # [(u_bas, u_bit, kayma)]
        for c in lines:
            u = a * c["start"]
            if (u >= edge["u0"] + 20) if head else (u <= edge["u1"] - 20):
                break
            mine = _words(c["text"])
            fits = [r - u for r, w in zip(rs, rw) if w and len(mine & w) / len(mine | w) >= 0.4
                    and (-30 <= r - u <= edge["b"] - 3 if head else r - u >= edge["b"] + 3)]
            if not fits:
                continue
            want = float(np.median([x[2] for x in run])) if run else min(fits, key=abs if head else None)
            d = min(fits, key=lambda f: abs(f - want))
            if run and abs(d - want) > 1.5:
                if len(run) >= 3:
                    break
                run = []
            run.append((u, a * c["end"], d))
        if len(run) < 3:
            continue
        u0, u1 = min(x[0] for x in run), max(x[1] for x in run)
        b, audio = float(np.median([x[2] for x in run])), False
        r = match_window(fd, fo, int(max(0.0, u0 - 2) * FPS_F), min(len(fd), int((u1 + 1) * FPS_F)), b, 2.0)
        if r and r[1]:
            b, audio = r[0], True
        new = {"b": b, "u0": u0, "u1": u1, "n": len(run), "audio": audio}
        parts.insert(0 if head else len(parts), new)
    return parts


def fit_segments(asr, ref):
    """-> (a, [parça]) ; parça: {'b', 'u0', 'u1', 'n'} ; u = a * ses_zamanı, video = u + b"""
    _, rep = S.sync_cues(asr, ref, fill_missing=False)
    segs = rep["segments"]
    starts = [s["start"] for s in segs]
    rs = np.array(sorted(c["start"] for c in ref))
    groups = [[] for _ in segs]
    used = set()
    for c in asr:
        k = max(0, int(np.searchsorted(starts, (c["start"] + c["end"]) / 2, side="right")) - 1)
        s = segs[k]
        icpt = s["shift"] + s["from"] - s["scale"] * s["from"]
        p = s["scale"] * c["start"] + icpt
        j = int(np.searchsorted(rs, p))
        near = [q for q in (j - 1, j) if 0 <= q < len(rs) and q not in used]
        if not near:
            continue
        q = min(near, key=lambda q: abs(rs[q] - p))
        if abs(rs[q] - p) <= 1.2:
            used.add(q)
            groups[k].append((c["start"], rs[q], c["end"]))
    groups = [np.array(g) for g in groups if len(g) >= 4]
    if not groups:
        raise S.SyncFailed("Ses dökümü ile altyazı arasında yeterli eşleşme yok.")

    # tek hız oranı: her parçanın kendi kayması olacak şekilde ortak eğim
    a = float(np.average([s["scale"] for s in segs], weights=[s["pairs"] for s in segs]))
    for _ in range(8):
        num = den = 0.0
        for g in groups:
            x, y = g[:, 0], g[:, 1]
            r = y - a * x
            keep = np.abs(r - np.median(r)) <= 0.8
            if keep.sum() < 3:
                continue
            dx = x[keep] - x[keep].mean()
            num += float((dx * (y[keep] - y[keep].mean())).sum())
            den += float((dx * dx).sum())
        if den > 0:
            a = num / den
    near = min(S.COMMON_RATIOS, key=lambda r: abs(r - a))
    if abs(near - a) < 0.0005:
        a = float(near)
    by_text = text_ratio(asr, ref)
    if by_text is not None:
        a = by_text

    def offset(g):
        return float(np.median(g[:, 1] - a * g[:, 0]))

    while len(groups) > 1:
        d = [abs(offset(groups[k + 1]) - offset(groups[k])) for k in range(len(groups) - 1)]
        k = int(np.argmin(d))
        if d[k] >= MERGE_TOL:
            break
        groups[k:k + 2] = [np.vstack(groups[k:k + 2])]
    parts = []
    for g in groups:
        b = offset(g)
        core = _dense_core(asr, g, a, b)
        parts.append({"b": b, "u0": a * float(core[:, 0].min()), "u1": a * float(core[:, 2].max()), "n": len(g)})
    if by_text is not None:
        # tek doğru uydurması kesimli sürümde bütün filmi tek parça sayabilir: parçaları yazıdan kur
        end = a * max(c["end"] for c in asr)
        lo = min(p["b"] for p in parts) - 150
        hi = max(p["b"] for p in parts) + 150
        anchors = text_anchors(asr, ref, a, 0.0, end, lo, hi)
        if len(anchors) >= 2 and sum(x[3] for x in anchors) >= 30:
            parts = [{"b": b, "u0": u0, "u1": u1, "n": n} for b, u0, u1, n in anchors]
    return a, parts, rep


def _dense_core(asr, g, a, b, half=4, share=0.6):
    """Parçanın güvenilir uçları: kopukluğun ötesinde rastlantıyla eşleşen tek tük satırlar parçayı
    uzatmasın diye, yalnızca çevresindeki döküm satırlarının çoğu da aynı kaymaya uyanlar sayılır."""
    xs = np.array([c["start"] for c in asr])
    good = g[np.abs(g[:, 1] - a * g[:, 0] - b) <= 0.7]
    hit = np.isin(xs, good[:, 0]).astype(float)
    dens = {x: hit[max(0, k - half): k + half + 1].mean() for k, x in enumerate(xs)}
    core = good[[dens[x] >= share for x in good[:, 0]]]
    return core if len(core) >= 3 else g


def text_boundary(p, q, asr, ref, a):
    """Ortak ses yokken kesim aralığı: iki parça arasındaki döküm satırları hangi kaymayla altyazıya
    daha iyi oturuyor? -> (son 'p' satırının sonu, ilk 'q' satırının başı) (u cinsinden)"""
    extra = max(0.0, p["b"] - q["b"])
    lines = [c for c in asr if p["u1"] - 1 <= a * c["start"] <= q["u0"] + 1]
    if not lines:
        return p["u1"], max(p["u1"], q["u0"] - extra)
    rs = np.array([c["start"] for c in ref]); re_ = np.array([c["end"] for c in ref])

    words = [_words(c["text"]) for c in ref]

    def fit(c, b):
        s, e = a * c["start"] + b, a * c["end"] + b
        inter = np.minimum(re_, e) - np.maximum(rs, s)
        iou = np.clip(inter / (np.maximum(re_, e) - np.minimum(rs, s)), 0, None)
        mine = _words(c["text"])
        sim = 0.0                                          # aynı dilde yazı benzerliği zamanlamadan güvenilirdir
        if mine:
            for i in np.where(np.abs(rs - s) <= 4.0)[0]:
                sim = max(sim, len(mine & words[i]) / len(mine | words[i]))
        return 0.3 * float(iou.max()) + sim

    d = np.array([fit(c, p["b"]) - fit(c, q["b"]) for c in lines])
    score = np.concatenate([[0], np.cumsum(d)])
    k = int(np.argmax(score))                      # ilk k satır p'ye ait
    left = a * lines[k - 1]["end"] if k else p["u1"]
    right = a * lines[k]["start"] if k < len(lines) else q["u0"]
    return left, max(left, right - extra)


# ============================================================== 4) ortak müzik/efekt karşılaştırması
def features(x):
    """Bant bant ses yükselişleri (10 ms). Dil farkından az, ortak efektlerden çok etkilenir."""
    n = max(0, (len(x) - 256) // HOP + 1)
    edges = np.unique(np.geomspace(2, 129, 25).astype(int))
    out = np.zeros((n, len(edges) - 1), np.float32)
    win = np.hanning(256).astype(np.float32)
    for s in range(0, n, 20000):
        idx = np.arange(s, min(n, s + 20000))[:, None] * HOP + np.arange(256)
        sp = np.abs(np.fft.rfft(x[idx].astype(np.float32) / 32768.0 * win, axis=1)) ** 2
        for k in range(len(edges) - 1):
            out[s:s + len(idx), k] = np.log10(sp[:, edges[k]:edges[k + 1]].sum(1) + 1e-6)
    flux = np.maximum(np.diff(out, axis=0, prepend=out[:1]), 0)
    flux -= flux.mean(axis=0)
    return flux


def match_window(fd, fo, i0, i1, b, search):
    """fd[i0:i1] penceresi için b ± search içinde en iyi kayma. -> (kayma_sn, güçlü_mü)"""
    pad = int(search * FPS_F)
    base = i0 + int(round(b * FPS_F))
    L = i1 - i0
    if base - pad < 0 or base + L + pad > len(fo) or L < 100:
        return None
    A, B = fd[i0:i1], fo[base - pad: base + L + pad]
    n = 1 << int(np.ceil(np.log2(len(B) + L)))
    c = np.fft.irfft((np.fft.rfft(B, n, axis=0) * np.conj(np.fft.rfft(A, n, axis=0))).sum(1), n)[:2 * pad + 1]
    cs = np.concatenate([[0], np.cumsum((B * B).sum(1))])
    c = c / (np.sqrt((A * A).sum() * (cs[L:L + 2 * pad + 1] - cs[:2 * pad + 1])) + 1e-9)
    k = int(np.argmax(c))
    rest = c.copy()
    rest[max(0, k - 15): k + 16] = -1
    strong = c[k] > 0.06 and c[k] > 1.5 * max(rest.max(), 1e-6)
    frac = 0.0
    if 0 < k < len(c) - 1:
        den = c[k - 1] - 2 * c[k] + c[k + 1]
        if den:
            frac = float(0.5 * (c[k - 1] - c[k + 1]) / den)
    lag = (base - pad + k + frac - i0) / FPS_F
    return lag, bool(strong)


def refine(parts, fd, fo):
    """Her parçanın kaymasını ortak sesle inceltir (yeterli pencere aynı değeri söylerse)."""
    for p in parts:
        span = p["u1"] - p["u0"]
        L = min(30.0, max(8.0, span))
        count = int(min(40, max(1, span // L)))
        lags = []
        for s in np.linspace(p["u0"], max(p["u0"], p["u1"] - L), count):
            r = match_window(fd, fo, int(s * FPS_F), min(len(fd), int((s + L) * FPS_F)), p["b"], 2.0)
            if r and r[1]:
                lags.append(r[0])
        p["audio"] = False
        if lags:
            lags = np.array(lags)
            votes = [(np.abs(lags - v) <= 0.05).sum() for v in lags]
            v = lags[int(np.argmax(votes))]
            good = lags[np.abs(lags - v) <= 0.05]
            if len(good) >= max(min(2, count), int(0.25 * len(lags))):
                p["b"], p["audio"] = float(np.median(good)), True


def scan(fd, fo, lo, hi, say, stop=None, win=20.0, step=5.0):
    """Tüm dublajı pencere pencere orijinal seste arar (kayma lo..hi sn). Whisper'dan bağımsızdır.
    -> [(pencere_başı_sn, kayma_sn)] yalnızca belirgin tepesi olan pencereler"""
    L, span = int(win * FPS_F), int((hi - lo) * FPS_F)
    off = int(round(lo * FPS_F))
    n = 1 << int(np.ceil(np.log2(span + 2 * L)))
    starts = range(0, max(0, len(fd) - L), int(step * FPS_F))
    hits, last = [], -1
    for k, i0 in enumerate(starts):
        check(stop)
        pct = int(100 * k / max(1, len(starts)))
        if pct >= last + 10:
            last = pct
            say(f"Film baştan sona ses karşılaştırmasıyla taranıyor… %{pct}")
        A = fd[i0:i0 + L]
        B = np.zeros((span + L, fo.shape[1]), np.float32)
        a, b = max(0, i0 + off), min(len(fo), i0 + off + span + L)
        if b - a < L:
            continue
        B[a - i0 - off: b - i0 - off] = fo[a:b]
        c = np.fft.irfft((np.fft.rfft(B, n, axis=0) * np.conj(np.fft.rfft(A, n, axis=0))).sum(1), n)[:span + 1]
        cs = np.concatenate([[0], np.cumsum((B * B).sum(1, dtype=np.float64))])
        energy = cs[L:L + span + 1] - cs[:span + 1]
        c = c / np.sqrt((A * A).sum() * np.maximum(energy, 0.2 * np.median(energy) + 1e-9) + 1e-9)
        j = int(np.argmax(c))
        peak = c[j]
        c[max(0, j - 15): j + 16] = -1
        if peak > 0.06 and peak > 1.35 * max(c.max(), 1e-6):
            hits.append((i0 / FPS_F, (off + j) / FPS_F))
    return hits


def parts_from_scan(hits, win=20.0, tol=0.08):
    """Aynı kaymayı söyleyen pencereler -> parçalar. Tek tük (rastlantı) pencereler atılır."""
    good = [(u, b) for u, b in hits
            if sum(1 for v, c in hits if v != u and abs(v - u) <= 90 and abs(c - b) <= tol) >= 2]
    groups = []
    for u, b in good:
        if groups and abs(b - np.median([x[1] for x in groups[-1]])) <= tol:
            groups[-1].append((u, b))
        else:
            groups.append([(u, b)])
    # kısa bir "ada": iki yanı aynı kaymadaysa, ya da az pencereyle komşularının aralığı dışındaysa atılır
    changed = True
    while changed:
        changed = False
        med = [float(np.median([x[1] for x in g])) for g in groups]
        for k in range(1, len(groups) - 1):
            lo, hi = sorted((med[k - 1], med[k + 1]))
            if len(groups[k]) < 6 and (hi - lo <= tol or not lo - 1 <= med[k] <= hi + 1):
                del groups[k]
                changed = True
                break
        else:
            for k in range(len(groups) - 1):
                if abs(med[k + 1] - med[k]) <= tol:
                    groups[k:k + 2] = [groups[k] + groups[k + 1]]
                    changed = True
                    break
    return [{"b": float(np.median([x[1] for x in g])), "u0": g[0][0], "u1": g[-1][0] + win,
             "n": len(g), "audio": True, "hits": [x[0] for x in g]} for g in groups if len(g) >= 3]


def rescue(parts, hits, asr, ref, a, win=20.0, tol=0.08):
    """parts_from_scan'in attığı seyrek pencereleri geri kazanır. Çok kesilmiş sürümlerde (TV kopyası,
    uzatılmış video) kısa bölümlerde yalnızca bir-iki pencere tutar. Parçalarla aynı kaymadaki pencere
    o parçayı uzatır; yeni bir kayma ise komşu kaymaların arasında kalmalı ve o bölgedeki konuşma
    başlangıçları altyazıyla da doğrulanmalıdır."""
    if not parts or not ref:
        return parts
    parts = [dict(p, hits=list(p["hits"])) for p in parts]
    rs = np.array(sorted(c["start"] for c in ref))
    xs = np.array([a * c["start"] for c in asr])
    used = {u for p in parts for u in p["hits"]}
    loose = []                                              # [[u...], b]
    for u, b in hits:
        if u in used:
            continue
        if loose and abs(b - loose[-1][1]) <= tol and u - loose[-1][0][-1] <= 300:
            loose[-1][0].append(u)
        else:
            loose.append([[u], b])

    def spoken(u0, u1, b):
        x = xs[(xs >= u0 - 15) & (xs <= u1 + 15)]
        if len(x) < 4:
            return 0.0, len(x)
        err = np.min(np.abs(rs[None, :] - (x + b)[:, None]), axis=1)
        return float((err < 0.5).mean()), len(x)

    for us, b in loose:
        u0, u1 = us[0], us[-1] + win
        before = [p for p in parts if p["u0"] <= us[0]]
        after = [p for p in parts if p["u0"] > us[0]]
        left = before[-1] if before else None
        right = after[0] if after else None
        same = [p for p in (left, right) if p and abs(p["b"] - b) <= tol]
        if same:
            q = same[0]
            q["u0"], q["u1"] = min(q["u0"], u0), max(q["u1"], u1)
            q["hits"] = sorted(q["hits"] + us)
            q["n"] = len(q["hits"])
            continue
        if left and (b < left["b"] - 1 or u0 < left["u1"] - win):
            continue
        if right and (b > right["b"] + 1 or u1 > right["u0"] + win):
            continue
        share, n = spoken(u0, u1, b)
        have = int(((rs >= u0 + b - 15) & (rs <= u1 + b + 15)).sum())
        holey = n >= 4 and have < 0.5 * n                   # altyazıda o bölgede satır yoksa doğrulanamaz
        if (holey and len(us) >= 2) or (share >= (0.4 if len(us) >= 2 else 0.6) and n >= 4):
            parts.append({"b": float(b), "u0": u0, "u1": u1, "n": len(us), "audio": True, "hits": us})
            parts.sort(key=lambda p: p["u0"])
    return parts


def _words(t):
    """Kelime kökleri (ilk 5 harf): Türkçe ekler yüzünden 'üzerine' ile 'üzerinde' aynı sayılır."""
    return {w[:5] for w in re.findall(r"\w+", t.lower()) if len(w) > 2}


def text_anchors(asr, ref, a, g0, g1, lo, hi, thr=0.5):
    """Aynı dilde yazıdan bağlar: [g0,g1] arasındaki her dublaj satırının altyazıda benzer metni
    yalnızca izin verilen kayma aralığında [lo,hi] aranır. Aynı kaymayı gösteren en az 3 satır bir parça
    sayılır (çok sayıda kısa kesim olan, ses taramasının yakalayamadığı aksiyon sahneleri için).
    -> [(kayma, u_bas, u_bit)]"""
    rs = [c["start"] for c in ref]
    rw = [_words(c["text"]) for c in ref]
    order = np.argsort(rs)
    rs = np.array(rs)[order]
    rw = [rw[i] for i in order]
    anchors = []
    for c in asr:
        u = a * c["start"]
        if not g0 - 10 <= u <= g1 + 10:
            continue
        mine = _words(c["text"])
        if not mine:
            continue
        i0, i1 = np.searchsorted(rs, [u + lo - 2.0, u + hi + 2.0])
        best, bi = 0.0, None
        for i in range(i0, i1):
            if rw[i]:
                j = len(mine & rw[i]) / len(mine | rw[i])
                if j > best:
                    best, bi = j, i
        if bi is not None and best >= 0.05:                    # zayıf eşleşmeler yalnızca güçlü bağları destekler
            anchors.append((u, rs[bi] - u, a * c["end"], best if len(mine) >= 2 else min(best, 0.3)))
    found, left = [], list(anchors)
    while True:
        top, strong = [], 0
        for seed in left:
            if seed[3] < thr:
                continue
            grp = [x for x in left if abs(x[1] - seed[1]) <= (0.8 if x[3] >= thr else 1.3) and abs(x[0] - seed[0]) <= 150]
            st = sum(1 for x in grp if x[3] >= thr)
            if (st, len(grp)) > (strong, len(top)):
                top, strong = grp, st
        if not (strong >= 3 or (strong >= 1 and len(top) >= 5)):
            break
        left = [x for x in left if x not in top]
        u0, u1 = min(x[0] for x in top) - 0.5, max(x[2] for x in top) + 0.5
        if u1 - u0 >= 10.0:                                    # birkaç saniyelik üç satır rastlantı olabilir
            found.append((float(np.median([x[1] for x in top])), u0, u1, len(top)))
    chain = []                                                 # zaman çakışmayan, kayması sıralı en kalabalık kümeler
    for f in sorted(found, key=lambda f: -f[3]):
        if all(f[2] <= c[1] or f[1] >= c[2] for c in chain) and all(
                (c[0] <= f[0] + 1.0) if c[1] < f[1] else (c[0] >= f[0] - 1.0) for c in chain):
            chain.append(f)
    return sorted(chain, key=lambda f: f[1])


def text_fill(parts, asr, ref, a, win=30.0, step=10.0, tol=0.35):
    """Ses taramasının hiç pencere bulamadığı uzun boşluklarda (iki parça arasında kayma değişiyorsa)
    ara kaymaları dublaj satırı başlangıçları ile altyazıdan arar. Tek pencere yetmez: aynı kayma
    en az iki ardışık pencerede en az %80 eşleşmeli. Bulunanlar 'yalnızca altyazıya göre' işaretlenir."""
    if not parts or not ref or not asr:
        return parts
    rs = np.array(sorted(c["start"] for c in ref))
    xs = np.array(sorted(a * c["start"] for c in asr))
    parts = sorted(parts, key=lambda p: p["u0"])
    for _ in range(3):
        added = []
        for p, q in zip(parts, parts[1:]):
            g0, g1 = p["u1"], q["u0"]
            lo, hi = sorted((p["b"], q["b"]))
            if g1 - g0 < 60 or hi - lo < 1.0:
                continue
            cover = []
            for b, u0, u1, cnt in text_anchors(asr, ref, a, g0, g1, lo, hi):
                if min(abs(b - p["b"]), abs(b - q["b"])) > 0.6 and lo - 1 <= b <= hi + 1:
                    added.append({"b": float(b), "u0": u0, "u1": u1, "n": 8, "audio": False, "hits": []})
                    cover.append((u0 - 5.0, u1 + 5.0))
            grid = np.arange(lo - 1.0, hi + 1.0, 0.1)
            good = []                                          # (başlangıç, kayma, eşleşen sayısı)
            for w0 in np.arange(g0 - 10.0, g1 - win + 10.0 + 1e-6, step):
                x = xs[(xs >= w0) & (xs < w0 + win)]
                if len(x) < 6 or any(w0 < c1 and w0 + win > c0 for c0, c1 in cover):
                    continue
                hit = np.array([(np.min(np.abs(rs[None, :] - (x + b)[:, None]), axis=1) < tol).sum()
                                for b in grid])
                k = int(np.argmax(hit))
                far = np.abs(grid - grid[k]) > 2.0              # başka bir kayma da aynı derecede uyuyorsa belirsiz
                if far.any() and hit[far].max() > hit[k] - 0.12 * len(x):
                    continue
                if hit[k] >= 0.8 * len(x):
                    good.append((w0, float(grid[k]), int(hit[k])))
            groups = []
            for g in good:
                if groups and g[0] - groups[-1][-1][0] <= step * 2.01 and abs(g[1] - groups[-1][-1][1]) <= 0.6:
                    groups[-1].append(g)
                else:
                    groups.append([g])
            for grp in groups:
                if len(grp) < 2:
                    continue
                u0, u1 = grp[0][0], grp[-1][0] + win
                x = xs[(xs >= u0) & (xs < u1)]
                b0 = float(np.median([g[1] for g in grp]))
                res = [rs[np.argmin(np.abs(rs - (v + b0)))] - v for v in x]
                res = np.array([r for r in res if abs(r - b0) < tol])
                if len(res) < 8:
                    continue
                b = float(np.median(res))
                if min(abs(b - p["b"]), abs(b - q["b"])) <= 0.6 or not (lo - 1 <= b <= hi + 1):
                    continue
                added.append({"b": b, "u0": u0, "u1": u1, "n": 8, "audio": False, "hits": []})
        if not added:
            break
        parts = sorted(parts + added, key=lambda p: p["u0"])
        merged = []
        for t in parts:                                        # art arda gelen aynı kaymalı altyazı parçaları
            if (merged and not t["hits"] and not merged[-1]["hits"] and abs(t["b"] - merged[-1]["b"]) <= 0.4
                    and t["u0"] - merged[-1]["u1"] < 60):
                m = merged[-1]
                m["b"], m["u1"] = (m["b"] + t["b"]) / 2, max(m["u1"], t["u1"])
                continue
            merged.append(t)
        parts = merged
    return parts


def absorb_islands(parts, fd, fo, small=14):
    """Az pencereli ve komşusuna çok yakın / iki yanı aynı kaymalı parçalar çoğunlukla tekrar eden
    müzikten doğan yanılgıdır: o bölge komşunun kaymasıyla da aynı derecede uyuyorsa birleştirilir."""
    parts = [dict(p) for p in parts]

    def score(p, b):
        return float(np.mean([_similarity(fd, fo, int(u * FPS_F), int((u + 20) * FPS_F), b).mean()
                              for u in p["hits"]]))

    changed = True
    while changed:
        changed = False
        for k, p in enumerate(parts):
            if "hits" not in p or not p["hits"] or p["n"] > small:
                continue
            near = [parts[j] for j in (k - 1, k + 1) if 0 <= j < len(parts) and parts[j].get("hits")]
            sandwich = len(near) == 2 and abs(near[0]["b"] - near[1]["b"]) <= 0.15
            near = [q for q in near if q["n"] > p["n"] and (sandwich or abs(q["b"] - p["b"]) <= 0.3)]
            if not near:
                continue
            q = max(near, key=lambda q: score(p, q["b"]))
            if score(p, q["b"]) >= 0.8 * score(p, p["b"]):
                q["u0"], q["u1"] = min(q["u0"], p["u0"]), max(q["u1"], p["u1"])
                q["hits"] = sorted(q["hits"] + p["hits"])
                q["n"] += p["n"]
                del parts[k]
                changed = True
                break
        for k in range(len(parts) - 1):          # birleşme sonrası aynı kaymalı komşular
            p, q = parts[k], parts[k + 1]
            if "hits" in p and "hits" in q and abs(p["b"] - q["b"]) <= 0.08:
                big = max(p, q, key=lambda x: x["n"])
                parts[k:k + 2] = [dict(big, u0=p["u0"], u1=q["u1"], n=p["n"] + q["n"],
                                       hits=p["hits"] + q["hits"])]
                changed = True
                break
    return parts


def combine(text_parts, sound, dub_len):
    """Ses taraması filmin yeterli kısmını kapsıyorsa o esas alınır; altyazıdan gelen parçalar yalnızca
    taramanın uzun süre sessiz kaldığı yerlerde ve sıraya uyuyorsa eklenir. -> (parçalar, tarama_esas_mı)"""
    covered = sum(min(p["n"] * 5.0 + 15.0, p["u1"] - p["u0"]) for p in sound)
    strong = sum(p["n"] for p in sound if p["n"] >= 8)        # uzun, tutarlı eşleşme kanıtı
    if not sound or (covered < 0.2 * dub_len and strong < 60):
        return drop_outliers(text_parts), False
    out = list(sound)
    for t in text_parts:
        mid = (t["u0"] + t["u1"]) / 2
        if any(abs(mid - u) < 150 for p in sound for u in p["hits"]):
            continue
        before = [p for p in sound if p["u0"] < mid]
        after = [p for p in sound if p["u0"] > mid]
        lo = before[-1]["b"] if before else -1e9
        hi = after[0]["b"] if after else 1e9
        if t["n"] >= 12 and min(lo, hi) + 1 < t["b"] < max(lo, hi) - 1:
            out.append(dict(t, audio=False))
    return sorted(out, key=lambda p: p["u0"]), True


def drop_outliers(parts):
    """Sesle doğrulanmamış ve iki komşusunun kayma aralığının çok dışında kalan parça yanlış eşleşmedir."""
    parts = list(parts)
    k = 1
    while k < len(parts) - 1:
        lo, hi = sorted((parts[k - 1]["b"], parts[k + 1]["b"]))
        if not parts[k]["audio"] and not lo - 30 <= parts[k]["b"] <= hi + 30:
            del parts[k]
        else:
            k += 1
    return parts


def _similarity(fd, fo, i0, i1, b):
    """Dublaj karesi i ile orijinalin i + b karesi arasındaki benzerlik (kare başına)."""
    out = np.zeros(i1 - i0, np.float32)
    i = np.arange(i0, i1)
    j = i + int(round(b * FPS_F))
    ok = (i >= 0) & (i < len(fd)) & (j >= 0) & (j < len(fo))
    x, y = fd[i[ok]], fo[j[ok]]
    out[ok] = (x * y).sum(1) / (np.linalg.norm(x, axis=1) * np.linalg.norm(y, axis=1) + 1e-6)
    return out


def line_cut(p, q, asr, ref, a, lo, hi):
    """Kesim yeri, konuşma satırlarından. Her dublaj satırının BAŞLANGICI hangi kaymayla bir
    altyazı başlangıcına denk geliyor? Kesim, eski kaymaya uyan son satır ile yeni kaymaya uyan
    ilk satır arasındadır. Video tarafında boşluk açılıyorsa, o aralıkta boşluğun en çok
    (dublajı olmayan) altyazıyı kapsadığı yer seçilir.
    lo/hi: p'nin son doğrulanmış penceresinin başı / q'nunki (+20 sn) -> (bas_u, bit_u) | None"""
    gap = q["b"] - p["b"]
    extra = max(0.0, -gap)
    lines = [c for c in asr if lo <= a * c["start"] <= hi]
    if len(lines) < 3 or not ref:
        return None
    rs = np.array([c["start"] for c in ref])
    re_ = np.array([c["end"] for c in ref])

    def fit(c, b):
        err = np.min(np.abs(rs - (a * c["start"] + b)))
        return float(np.exp(-0.5 * (err / 0.35) ** 2))

    fp = np.array([fit(c, p["b"]) for c in lines])
    fq = np.array([fit(c, q["b"]) for c in lines])
    d = fp - fq
    k = int(np.argmax(np.concatenate([[0], np.cumsum(d)])))     # ilk k satır p'ye ait
    chosen = np.concatenate([fp[:k], fq[k:]])
    other = np.concatenate([fq[:k], fp[k:]])
    if chosen.sum() - other.sum() < 1.5 or chosen.mean() - other.mean() < 0.12:
        return None                                             # satırlar ayırt edemiyor
    # kesin kanıt veren satırlar arasındaki serbest aralık
    before = [i for i in range(k) if d[i] > 0.5]
    after = [i for i in range(k, len(lines)) if d[i] < -0.5]
    left = a * lines[before[-1]]["end"] if before else lo
    right = a * lines[after[0]]["start"] - extra if after else hi - extra
    left = min(max(left, lo), hi)
    right = min(max(right, left + 0.2), max(hi, left + 0.2))
    # kesim bir konuşmanın ortasına düşemez: aralıktaki en uzun dublaj sessizliğini al
    quiet, end = [], left
    for c in lines:
        s0, s1 = a * c["start"], a * c["end"]
        if s1 <= left or s0 >= right:
            continue
        quiet.append((end, max(end, s0)))
        end = max(end, s1)
    quiet.append((end, max(end, right)))
    q0, q1 = max(quiet, key=lambda x: x[1] - x[0])
    if q1 - q0 >= 2:
        left, right = q0, min(q1, right)
    if gap > 5 and right - left > 1:
        grid = np.arange(left, right, 0.1)
        cover = np.array([np.clip(np.minimum(re_, u + q["b"]) - np.maximum(rs, u + p["b"]),
                                  0, None).sum() for u in grid])
        good = np.flatnonzero(cover >= cover.max() - 0.5)
        runs = np.split(good, np.flatnonzero(np.diff(good) > 1) + 1)
        run = max(runs, key=len)
        left, right = float(grid[run[0]]), float(grid[run[-1]]) + 0.2
    return left, right


def speech_mask(cues, scale, length):
    """Konuşma olan 10 ms'lik kareler."""
    m = np.zeros(length, bool)
    for c in cues:
        m[max(0, int(scale * c["start"] * FPS_F)): max(0, int(scale * c["end"] * FPS_F))] = True
    return m


def _unheard_cut(p, q, fd, fo, i0, i1, ex, speech):
    """İki parça arasında ses karşılaştırmasının hiçbir şey söylemediği uzun bir aralık varsa kesimi
    dublaj dökümü ile altyazının konuşma zamanları belirler. -> kare | None"""
    if speech is None:
        return None
    dub, video = speech
    half = int(4 * FPS_F)
    kernel = np.ones(2 * half) / (2 * half)

    def smooth(b, shift):
        x = _similarity(fd, fo, i0 + shift - half, i1 + shift + half, b)
        return np.convolve(x, kernel, mode="same")[half:half + i1 - i0]

    def typical(r):
        h = r["hits"][:: max(1, len(r["hits"]) // 30)]
        return float(np.median([_similarity(fd, fo, int(u * FPS_F), int((u + 20) * FPS_F), r["b"]).mean()
                                for u in h]))

    sp, sq = smooth(p["b"], 0), smooth(q["b"], ex)
    heard_p = np.flatnonzero((sp > 0.5 * typical(p)) & (sp > sq))
    heard_q = np.flatnonzero((sq > 0.5 * typical(q)) & (sq > sp))
    right = int(heard_q[0]) if len(heard_q) else i1 - i0
    before = heard_p[heard_p < right]
    left = int(before[-1]) if len(before) else 0
    if right - left < 10 * FPS_F:                  # ses zaten kesimi dar bir aralığa sıkıştırıyor
        return None

    def agree(b, shift):                           # +1: ikisinde de konuşma / ikisinde de sessizlik
        i = np.arange(i0 + left, i0 + right) + shift
        j = i + int(round(b * FPS_F))
        ok = (i >= 0) & (i < len(dub)) & (j >= 0) & (j < len(video))
        out = np.zeros(len(i))
        out[ok] = np.where(dub[i[ok]] == video[j[ok]], 1.0, -1.0)
        return out

    a, b = agree(p["b"], 0), agree(q["b"], ex)
    score = np.concatenate([[0], np.cumsum(a)]) + np.concatenate([np.cumsum(b[::-1])[::-1], [0]])
    if score.max() - np.median(score) < 2 * FPS_F:  # konuşma da ayırt edemiyor
        return None
    return i0 + left + int(np.argmax(score))


def find_cut(p, q, fd, fo, loud, hint, speech=None, lines=None):
    """İki parça arasındaki kesim: dublajda u < c ise p, sonrası q. Dublajda fazlalık varsa
    (q.b < p.b) q, u = c + (p.b - q.b) anından başlar. -> (p_bitiş_u, q_başlangıç_u)"""
    extra = max(0.0, p["b"] - q["b"])
    acoustic = fd is not None and p["audio"] and q["audio"]
    if acoustic and "hits" in p and "hits" in q:
        # taramadan gelen parçalar: kesim yalnızca p'nin son doğrulanmış penceresi ile q'nun ilk
        # doğrulanmış penceresi arasında olabilir; doğrulanmış bölümlerin içine giremez
        x, y = p["u1"] - 20.0, q["u0"] + 20.0 - extra
        lo, hi = min(x, y), max(x, y)
    elif acoustic:
        # altyazıdan gelen parça uçları yaklaşıktır: ses ile iki parçanın ortaları arasında aranır
        lo = (p["u0"] + p["u1"]) / 2
        hi = max(lo, (q["u0"] + q["u1"]) / 2 - extra)
    else:
        lo, hi = hint
        if hi - lo >= 40.0:
            # iki satır/parça arasında uzun, konuşmasız ve ses kanıtı olmayan boşluk: dublaj orada hangi
            # kaymaya ait bilinmiyor. Rastgele bir sessiz noktadan bölmek yerine aralığı orijinal sese bırak
            # (müzik/efekt orijinalde zaten var; yanlış yerleşmiş dublaj sesi duyulmaz).
            return lo, hi + extra
    by_lines = None
    if (acoustic and lines and "hits" in p and "hits" in q and abs(q["b"] - p["b"]) > 5
            and q["u0"] - (p["u1"] - 20.0) > 25):               # ses kanıtı uzun süre yoksa
        by_lines = line_cut(p, q, *lines, p["u1"] - 20.0, q["u0"] + 20.0)
        if by_lines:
            lo, hi = by_lines
            speech = None
    i0, i1 = int(lo * FPS_F), int(hi * FPS_F) + 1
    ex = int(round(extra * FPS_F))
    c = None
    if acoustic and i1 - i0 > 1:
        sp = _similarity(fd, fo, i0, i1, p["b"])
        sq = _similarity(fd, fo, i0 + ex, i1 + ex, q["b"])
        score = np.concatenate([[0], np.cumsum(sp)]) + np.concatenate([np.cumsum(sq[::-1])[::-1], [0]])
        c = i0 + int(np.argmax(score))
        if "hits" in p and "hits" in q:
            by_text = _unheard_cut(p, q, fd, fo, i0, i1, ex, speech)
            c = c if by_text is None else by_text
        if by_lines and i1 - i0 > 200:                   # satır arasındaki sessizlikte ses belirler
            c = min(max(c, i0 + 40), i1 - 40)
        i0, i1 = max(i0, c - 40), min(i1, c + 40)       # ±0.4 sn içinde sessiz yere kaydır
    # en sessiz kesim noktası (fazlalık varsa iki ucun toplam sesi en az olan)
    idx = np.arange(i0, max(i1, i0 + 1))
    level = loud[np.clip(idx, 0, len(loud) - 1)] + loud[np.clip(idx + ex, 0, len(loud) - 1)]
    if c is not None:
        level = level + 0.01 * np.abs(idx - c) * (level.std() + 1e-9) / 10
    u = idx[int(np.argmin(level))] / FPS_F
    return u, u + extra


def plan(parts, fd, fo, loud, dub_len, video_len, asr, ref, a):
    """-> [(video_bas, video_bit, dublaj_u_bas)]"""
    bounds = [[0.0, dub_len] for _ in parts]
    speech = (speech_mask(asr, a, int(dub_len * FPS_F) + 1), speech_mask(ref, 1.0, int(video_len * FPS_F) + 1))
    for k in range(len(parts) - 1):
        bounds[k][1], bounds[k + 1][0] = find_cut(
            parts[k], parts[k + 1], fd, fo, loud, text_boundary(parts[k], parts[k + 1], asr, ref, a),
            speech, (asr, ref, a))
    pieces, pos = [], 0.0
    for p, (u0, u1) in zip(parts, bounds):
        v0, v1 = max(u0 + p["b"], pos, 0.0), min(u1 + p["b"], video_len)
        if v1 - v0 > 0.1:
            pieces.append((v0, v1, v0 - p["b"]))
            pos = v1
    return pieces


# ============================================================== kesim denetimi
STEP = 10                    # karar adımı: 10 kare = 0.1 sn


def line_matches(asr, ref, a, reach=300.0, thr=0.5):
    """Her dublaj satırı için yazısı benzeyen altyazıların kaymaları -> [[(benzerlik, kayma)]]"""
    rw = [_words(c["text"]) for c in ref]
    rs = np.array([c["start"] for c in ref])
    out = []
    for c in asr:
        mine, found = _words(c["text"]), []
        if len(mine) >= 2:
            u = a * c["start"]
            for i in np.flatnonzero(np.abs(rs - u) <= reach):
                if rw[i]:
                    sim = len(mine & rw[i]) / len(mine | rw[i])
                    if sim >= thr:
                        found.append((sim, float(rs[i] - u)))
        out.append(found)
    return out


def candidate_shifts(parts, asr, ref, a):
    """Denenecek kaymalar: ses taramasının/yazının bulduğu parçalar ve yakın satırların (60 sn)
    en az ikisinin birlikte gösterdiği, henüz listede olmayan ara kaymalar (kısa sahneler)."""
    cand = []
    for p in sorted(parts, key=lambda p: (not p.get("audio"), -p.get("n", 0))):
        if all(abs(p["b"] - b) > 0.3 for b in cand):
            cand.append(float(p["b"]))
    if not cand:
        return cand
    lo, hi = min(cand) - 30, max(cand) + 30
    pts = [(a * c["start"], d, i) for i, (c, m) in enumerate(zip(asr, line_matches(asr, ref, a))) for _, d in m
           if lo <= d <= hi]
    for u, d, i in pts:
        near = [y for x, y, j in pts if j != i and abs(x - u) <= 60 and abs(y - d) <= 0.7]
        if near:
            b = float(np.median(near + [d]))
            if all(abs(b - c) > 1.0 for c in cand):
                cand.append(b)
    return sorted(cand)


def step_mask(cues, scale, n):
    """0.1 sn'lik adımlarda konuşma var mı."""
    return speech_mask(cues, scale, n * STEP).reshape(n, STEP).mean(axis=1) >= 0.5


def shifted(mask, b, n):
    """Dublaj adımı t için videoda t + b anındaki değer (video dışı: False)."""
    j = np.arange(n) + int(round(b * FPS_F / STEP))
    out = np.zeros(n, bool)
    ok = (j >= 0) & (j < len(mask))
    out[ok] = mask[j[ok]]
    return out


def speech_shifts(cand, asr, voice, a, n, win=12.0, step=3.0):
    """Orijinal sesin dökümü varken: dublajın kısa pencerelerinde konuşma/sessizlik deseni videoda
    hangi kaymayla örtüşüyor? Listede olmayan, art arda iki pencerenin doğruladığı kaymalar
    (ses taramasının göremediği kısa sahneler) eklenir."""
    dub = step_mask(asr, a, n)
    sps = FPS_F / STEP
    video = step_mask(voice, 1.0, int((max(c["end"] for c in voice) + 1) * sps))
    lo, hi = int((min(cand) - 8) * sps), int((max(cand) + 8) * sps)
    L, new, prev = int(win * sps), [], None
    for i0 in range(0, n - L, int(step * sps)):
        x = dub[i0:i0 + L].astype(float)
        if not 0.25 <= x.mean() <= 0.8:
            prev = None
            continue
        pad = np.zeros(L + hi - lo)
        j0, j1 = max(0, i0 + lo), min(len(video), i0 + hi + L)
        if j1 > j0:
            pad[j0 - i0 - lo: j1 - i0 - lo] = video[j0:j1]
        views = np.lib.stride_tricks.sliding_window_view(pad, L)
        agree = 1.0 - np.abs(views - x).mean(axis=1)
        k = int(np.argmax(agree))
        far = np.abs(np.arange(len(agree)) - k) > 10
        if agree[k] < 0.82 or (far.any() and agree[far].max() > agree[k] - 0.05):
            prev = None
            continue
        b = (lo + k) / sps
        if prev is not None and abs(b - prev) <= 0.4 and all(abs(b - c) > 1.0 for c in cand + new):
            new.append(float((b + prev) / 2))
        prev = b
    return sorted(cand + new)


def evidence(cand, parts, fd, fo, asr, ref, a, n, voice=None):
    """Her 0.1 sn'lik dublaj adımı için her kaymanın puanı. Birim: kabaca '1 sn net ses uyumu'."""
    sims = np.stack([_similarity(fd, fo, 0, n * STEP, b) for b in cand])
    good, bad = [], []
    for p in parts:                                        # doğru / yanlış kaymada tipik benzerlik
        for u in p.get("hits", []):
            i0, i1 = int(u * FPS_F), min(n * STEP, int((u + 20) * FPS_F))
            k = int(np.argmin([abs(p["b"] - b) for b in cand]))
            if i1 > i0:
                good.append(sims[k, i0:i1].mean())
                bad.append(np.median(sims[:, i0:i1].mean(axis=1)))
    floor = float(np.median(bad)) if bad else 0.0
    scale = max(0.03, float(np.median(good)) - floor) if good else 0.3
    e = (sims.reshape(len(cand), n, STEP).mean(axis=2) - floor) / scale
    e = np.clip(e, -1.0, 2.0).astype(np.float64) * (STEP / FPS_F)
    # konuşma sırasında dublajla orijinal ses ortak değildir: oradaki ses benzerliği yanıltabilir
    e[:, step_mask(asr, a, n)] *= 0.35

    rs = np.array([c["start"] for c in ref])
    rw = [_words(c["text"]) for c in ref]
    for c in asr:
        mine = _words(c["text"])
        i0 = max(0, int(a * c["start"] * FPS_F / STEP))
        i1 = min(n, max(i0 + 1, int(a * c["end"] * FPS_F / STEP)))
        if i1 <= i0:
            continue
        score = np.zeros(len(cand))
        for k, b in enumerate(cand):
            v = a * c["start"] + b
            for i in np.flatnonzero(np.abs(rs - v) <= 3.0):
                err = abs(rs[i] - v)
                sim = len(mine & rw[i]) / len(mine | rw[i]) if mine and rw[i] else 0.0
                score[k] = max(score[k], 10.0 * sim * np.exp(-(err / 1.5) ** 2) + 2.0 * np.exp(-(err / 0.5) ** 2))
        e[:, i0:i1] += ((score - score.mean()) / (i1 - i0))[:, None]

    # konuşma zamanı: dublajda konuşulurken videoda da konuşulmalı. Orijinal sesin dökümü varsa
    # odur (saniyesi saniyesine); yoksa altyazı satırları (daha kaba, daha düşük ağırlık)
    weight = 1.5 if voice else 0.9
    dub = step_mask(asr, a, n)
    top = max(c["end"] for c in (voice or ref)) + 1
    video = step_mask(voice or ref, 1.0, int(top * FPS_F / STEP))
    talk = np.stack([shifted(video, b, n) for b in cand])
    term = np.where(dub, np.where(talk, 1.0, -1.0), np.where(talk, -0.25, 0.1))
    e += weight * (STEP / FPS_F) * (term - term.mean(axis=0))
    return e.T, scale                                      # e: (adım, kayma)


def settle_cut(fd, fo, loud, asr, a, b0, b1, u, lo, hi, scale):
    """Kesim, dublajın konuşmasız bir boşluğuna düşüyorsa boşluğun neresinde olduğu konuşma
    zamanlarından anlaşılamaz; oradaki ses efektine/müziğe bakılır. Ses bir yeri açıkça gösteriyorsa
    orası, göstermiyorsa önceki satırdan sonraki ilk sakin an seçilir (ardından gelen ses efekti
    sonraki sahneye aittir). -> yeni kesim anı (dublaj sn) | None"""
    before = [a * c["end"] for c in asr if a * c["start"] < u - 0.2]
    after = [a * c["start"] for c in asr if a * c["start"] >= u - 0.5]
    if not before or not after:
        return None
    start = max(max(before) + 0.15, lo - 1.0)
    end = min(min(after) - 0.15, hi + 1.0)
    i0, i1 = int(start * FPS_F), min(int(end * FPS_F), len(fd), len(loud))
    if i1 - i0 < FPS_F:
        return None
    # gain[i]: kesim i0 + i karesindeyken eski kaymaya göre kazanılan ses uyumu
    d = _similarity(fd, fo, i0, i1, b0) - _similarity(fd, fo, i0, i1, b1)
    gain = np.concatenate([[0.0], np.cumsum(d)])
    best = np.flatnonzero(gain >= gain.max() - 0.05 * scale * FPS_F)
    if gain.max() - gain.min() > 0.4 * scale * FPS_F and best[-1] - best[0] < FPS_F:
        return (i0 + int(best[0])) / FPS_F
    w = loud[i0:i1]
    floor = float(w.min())
    quiet = np.flatnonzero(w <= floor + 0.2 * (float(np.median(w)) - floor))
    return (i0 + int(quiet[0])) / FPS_F


def switch_cost(asr, a, loud, n):
    """Kesimin o adımda yapılmasının bedeli: sessizlikte ucuz, konuşmanın ortasında pahalı."""
    level = loud[: n * STEP].reshape(n, STEP).mean(axis=1)
    rank = np.argsort(np.argsort(level)) / max(1, n - 1)
    cost = 6.0 + 1.5 * rank
    for c in asr:
        i0, i1 = int(a * c["start"] * FPS_F / STEP), int(a * c["end"] * FPS_F / STEP)
        cost[max(0, i0 + 2): max(0, i1 - 2)] += 8.0
    return cost


def plan_checked(parts, fd, fo, loud, dub_len, video_len, asr, ref, a, voice=None):
    """Dublajı baştan sona 0.1 sn adımlarla yürüyüp her adımda hangi kaymanın geçerli olduğuna bütün
    kanıtlarla birlikte karar verir (dinamik programlama). -> (parçalar, kesimler) | None
    kesim: {'u', 'from', 'to', 'lo', 'hi'} ; lo..hi = neredeyse aynı derecede olası kesim aralığı"""
    cand = candidate_shifts(parts, asr, ref, a)
    n = int(min(dub_len * FPS_F, len(fd), len(loud)) // STEP)
    if len(cand) < 2 or n < 10:
        return None
    if voice:
        cand = speech_shifts(cand, asr, voice, a, n)
    K = len(cand)
    e, scale = evidence(cand, parts, fd, fo, asr, ref, a, n, voice)
    cost = switch_cost(asr, a, loud, n)
    b = np.array(cand)
    drop = np.maximum(b[:, None] - b[None, :], 0.0)        # [eski, yeni]: dublajda fazlalık (seyrek)
    extra = np.where(drop > 0, 8.0 + 0.2 * drop, 0.0)
    extra[np.arange(K), np.arange(K)] = np.inf
    F = np.zeros((n, K))
    back = np.tile(np.arange(K), (n, 1))
    F[0] = e[0]
    for t in range(1, n):
        move = F[t - 1][:, None] - cost[t] - extra
        j = np.argmax(move, axis=0)
        best = move[j, np.arange(K)]
        sw = best > F[t - 1]
        F[t] = np.where(sw, best, F[t - 1]) + e[t]
        back[t][sw] = j[sw]
    B = np.zeros((n, K))                                   # t'den sona en iyi puan (e[t] dahil)
    B[-1] = e[-1]
    for t in range(n - 2, -1, -1):
        move = B[t + 1][None, :] - cost[t + 1] - extra
        B[t] = e[t] + np.maximum(B[t + 1], move.max(axis=1))
    path = np.zeros(n, int)
    path[-1] = int(np.argmax(F[-1]))
    for t in range(n - 1, 0, -1):
        path[t - 1] = back[t, path[t]]

    edges = [0] + [int(x) for x in np.flatnonzero(np.diff(path)) + 1] + [n]
    spans = []                                             # her kesimin belirsizlik aralığı
    for m in range(1, len(edges) - 1):
        t0, t1 = edges[m], edges[m + 1]
        j, k = path[t0 - 1], path[t0]
        lim0, lim1 = max(1, edges[m - 1] + 1), min(n, t1)
        total = F[lim0 - 1:lim1 - 1, j] - cost[lim0:lim1] - extra[j, k] + B[lim0:lim1, k]
        i0 = i1 = min(max(t0 - lim0, 0), len(total) - 1)
        near = total >= total[i0] - 1.5
        while i0 > 0 and near[i0 - 1]:
            i0 -= 1
        while i1 < len(near) - 1 and near[i1 + 1]:
            i1 += 1
        spans.append((j, k, (lim0 + i0) * STEP / FPS_F, (lim0 + i1) * STEP / FPS_F))
    starts = [t * STEP / FPS_F for t in edges[:-1]]
    states = [int(path[t]) for t in edges[:-1]]
    for m, (j, k, lo, hi) in enumerate(spans, 1):
        if b[k] > b[j]:                                    # videoda fazladan sahne
            u = settle_cut(fd, fo, loud, asr, a, b[j], b[k], starts[m], lo, hi, scale)
            after = starts[m + 1] if m + 1 < len(starts) else dub_len
            if u is not None and starts[m - 1] < u < after:
                starts[m] = u
    pieces, cuts, pos = [], [], 0.0
    for m, (u0, u1) in enumerate(zip(starts, starts[1:] + [dub_len])):
        k = states[m]
        v0, v1 = max(u0 + b[k], pos, 0.0), min(u1 + b[k], video_len)
        if v1 - v0 > 0.1:
            pieces.append((float(v0), float(v1), float(v0 - b[k])))
            pos = v1
        if m:
            j, _, lo, hi = spans[m - 1]
            cuts.append({"u": u0, "from": float(b[j]), "to": float(b[k]), "lo": lo, "hi": hi})
    return pieces, cuts


def review(pieces, cuts, asr, ref, a, voice=None):
    """Kararları tek tek yazar: her kesim, belirsizliği ve yerleşime uymayan konuşma satırları."""
    out = ["", "Kesimler (dublaj anı; video = dublaj + kayma):"]
    for c in cuts:
        line = f"  {hms(c['u'])}: kayma {c['from']:+.1f} -> {c['to']:+.1f} sn (video {hms(c['u'] + c['to'])})"
        if c["hi"] - c["lo"] > 4:
            line += f"  BELİRSİZ: kesim {hms(c['lo'])} - {hms(c['hi'])} arasında herhangi bir yerde olabilir"
        out.append(line)
    bad = []
    for c, m in zip(asr, line_matches(asr, ref, a, thr=0.6)):
        u = a * c["start"]
        piece = next((p for p in pieces if p[2] <= u < p[2] + p[1] - p[0]), None)
        if not piece or not m:
            continue
        have = piece[0] - piece[2]
        near = [d for _, d in m if abs(d - have) <= 30]
        if near and min(abs(d - have) for d in near) > 2:
            d = min(near, key=lambda d: abs(d - have))
            bad.append(f"  video {hms(u + have)}: \"{c['text'][:50]}\" altyazıda {d - have:+.1f} sn ötede")
    if bad:
        out.append("Kulakla kontrol edin (satır yerleşimle çelişiyor):")
        out += bad
    # bağımsız denetim: yerleşen dublaj konuşması videodaki konuşmanın üstüne düşüyor mu
    speech = voice or ref
    vs = np.array([c["start"] for c in speech]); ve = np.array([c["end"] for c in speech])
    lonely = []
    for c in asr:
        u0, u1 = a * c["start"], a * c["end"]
        piece = next((p for p in pieces if p[2] <= u0 < p[2] + p[1] - p[0]), None)
        if not piece or u1 - u0 < 0.8:
            continue
        b = piece[0] - piece[2]
        over = np.clip(np.minimum(ve, u1 + b) - np.maximum(vs, u0 + b), 0, None).sum()
        if over < 0.35 * (u1 - u0):
            lonely.append(f"  video {hms(u0 + b)}: \"{c['text'][:50]}\"")
    if lonely:
        out.append("Şüpheli (dublaj konuşuyor ama " + ("orijinal seste" if voice else "altyazıda")
                   + " o anda konuşma yok):")
        out += lonely
    return out


# ============================================================== 5) montaj
def render(pieces, dub, orig, video_len, out_path, tmp, fill):
    ch = dub.shape[1]
    total = int(round(video_len * SR))
    raw = os.path.join(tmp, "out.raw")
    out = np.memmap(raw, dtype=np.int16, mode="w+", shape=(total, ch))

    def put(v0, v1, src, s0):
        a, b = int(round(v0 * SR)), min(total, int(round(v1 * SR)))
        s = int(round(s0 * SR))
        n = max(0, min(b - a, len(src) - s))
        if n <= 0:
            return
        out[a:a + n] = src[s:s + n]
        f = min(int(FADE * SR), n // 2)
        if f:
            ramp = np.linspace(0, 1, f, dtype=np.float32)[:, None]
            out[a:a + f] = (out[a:a + f] * ramp).astype(np.int16)
            out[a + n - f:a + n] = (out[a + n - f:a + n] * ramp[::-1]).astype(np.int16)

    gaps, pos = [], 0.0
    for v0, v1, u0 in pieces:
        if v0 - pos > 0.05:
            gaps.append((pos, v0))
        put(v0, v1, dub, u0)
        pos = v1
    if video_len - pos > 0.05:
        gaps.append((pos, video_len))
    if fill and orig is not None:
        for g0, g1 in gaps:
            put(g0, g1, orig, g0)
    out.flush()
    del out
    ext = os.path.splitext(out_path)[1].lower()
    codec = {".ac3": ["-c:a", "ac3", "-b:a", "640k" if ch > 2 else "224k"],
             ".eac3": ["-c:a", "eac3", "-b:a", "768k" if ch > 2 else "256k"],
             ".m4a": ["-c:a", "aac", "-b:a", f"{96 * ch}k"],
             ".flac": ["-c:a", "flac"], ".wav": ["-c:a", "pcm_s16le", "-rf64", "auto"]}.get(ext)
    if codec is None:
        raise RuntimeError("Çıktı uzantısı .ac3, .eac3, .m4a, .flac ya da .wav olmalı.")
    run([tool("ffmpeg"), "-y", "-v", "error", "-f", "s16le", "-ar", str(SR), "-ac", str(ch), "-i", raw]
        + codec + [out_path])
    return gaps


def audit(pieces, parts, asr, ref, a, tol=0.4):
    """Ses yazılmış parçaları altyazıya karşı bağımsız denetler (izlemeden kontrol listesi).
    -> (satırlar, doğrulanan_oran): dublaj bölümlerinin altyazıyla uyum oranı ve şüpheli yerler."""
    if not pieces or not ref or not asr:
        return [], None
    rs = np.array(sorted(c["start"] for c in ref))
    xs = np.array(sorted(a * c["start"] for c in asr))
    known = sorted({round(p["b"], 3) for p in parts})

    def share(x, b):
        return float((np.min(np.abs(rs[None, :] - (x + b)[:, None]), axis=1) < tol).mean())

    ok = tot = 0
    flags, weak = [], []
    for v0, v1, u0 in pieces:
        b = v0 - u0
        u1 = u0 + (v1 - v0)
        for w in np.arange(u0, max(u0 + 1, u1 - 19.9), 10.0):
            x = xs[(xs >= w) & (xs < w + 20)]
            if len(x) < 5:
                continue
            sa = share(x, b)
            tot += 1
            ok += sa >= 0.6
            if sa <= 0.45:
                best, bb = max((share(x, k), k) for k in known)
                if best >= 0.8 and abs(bb - b) > 1.0:
                    flags.append((w, bb, b))
                else:
                    weak.append(w + b)
    out = []
    groups = []
    for f in flags:
        if groups and f[0] - groups[-1][-1][0] <= 20 and abs(f[1] - groups[-1][-1][1]) < 1:
            groups[-1].append(f)
        else:
            groups.append([f])
    for g in groups:
        w0, bb, b = g[0]
        w1 = g[-1][0] + 20
        if len(g) < 2:                                  # tek pencere rastlantı olabilir
            continue
        out.append(f"Kontrol: video {hms(w0 + b)} - {hms(w1 + b)} şu an +{b:.1f} sn ile yerleşti ama altyazı "
                   f"+{bb:.1f} sn ile çok daha iyi uyuyor")
    runs = []
    for t in sorted(weak):
        if runs and t - runs[-1][1] <= 25:
            runs[-1][1] = t
        else:
            runs.append([t, t])
    for t0, t1 in runs:
        if t1 - t0 >= 40:
            out.append(f"Kontrol: video {hms(t0)} - {hms(t1 + 20)} aralığında dublaj satırları altyazıyla "
                       "uyuşmuyor (altyazıda satır yok ya da kayma yanlış olabilir)")
    return out, (ok / tot if tot else None)


VERSION = "audio_sync 2026-12-29 b"


def hms(t):
    return S.fmt_ts(t)[:-4]


def sync_audio(video, srt, audio, out=None, model=None, language=None, video_track=0, audio_track=0,
               fill=True, keep_pitch=True, transcript=None, say=print, stop=None, check_original=True):
    ref = clean_ref(S.parse_srt(srt))
    video_len, _ = probe(video, video_track)
    _, ch = probe(audio, audio_track)
    if ch > 6:
        ch = 6
    if out is None:
        out = os.path.splitext(audio)[0] + ".senkron.ac3"
    if os.path.abspath(out) in (os.path.abspath(audio), os.path.abspath(video)):
        raise RuntimeError("Çıktı, girdi dosyalarından biriyle aynı olamaz.")
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(out))) as tmp:
        cache = transcript or os.path.splitext(audio)[0] + f".iz{audio_track}.dokum.srt"
        if os.path.isfile(cache):
            say(f"Hazır döküm kullanılıyor: {os.path.basename(cache)}")
            asr = S.parse_srt(cache)
        else:
            asr = transcribe(audio, audio_track, model, language, tmp, say, stop)
            S.write_srt(cache, asr)
        check(stop)
        voice = None
        if check_original:
            heard = os.path.splitext(audio)[0] + f".orijinal{video_track}.dokum.srt"
            try:
                if os.path.isfile(heard):
                    say(f"Hazır döküm kullanılıyor: {os.path.basename(heard)}")
                    voice = S.parse_srt(heard)
                else:
                    say("Videonun orijinal sesi de taranıyor (konuşma zamanları için, bir kez)…")
                    voice = transcribe(video, video_track, model, None, tmp, say, stop)
                    S.write_srt(heard, voice)
            except S.Stopped:
                raise
            except Exception as e:  # noqa: BLE001
                say(f"Orijinal ses taranamadı, altyazı zamanlarıyla devam ediliyor: {e}")
        say("Döküm altyazıyla eşleştiriliyor…")
        a, parts, rep = fit_segments(asr, ref)
        say(f"Hız oranı {a:.5f}, {len(parts)} parça. Ses dosyaları açılıyor…")
        orig = decode(video, video_track, os.path.join(tmp, "orig.raw"), SR, ch)
        low_o = decode(video, video_track, os.path.join(tmp, "orig8.raw"), ASR, 1)[:, 0]
        fo = features(low_o)
        for attempt in range(2):
            speed = None
            if abs(a - 1.0) > 0.0002:
                speed = (f"atempo={1 / a:.8f}" if keep_pitch else
                         f"asetrate={SR / a:.4f},aresample={SR}")
                speed = f"aresample={SR}," + speed
            dub = decode(audio, audio_track, os.path.join(tmp, f"dub{attempt}.raw"), SR, ch, speed)
            low_d = decode(audio, audio_track, os.path.join(tmp, f"dub8_{attempt}.raw"), ASR, 1, speed)[:, 0]
            check(stop)
            say("Ortak müzik ve efektler karşılaştırılıyor…")
            fd = features(low_d)
            refine(parts, fd, fo)
            dub_len = len(dub) / SR
            top = max([video_len - dub_len] + [p["b"] for p in parts if p["audio"]]) + 120
            bottom = min([0.0] + [p["b"] for p in parts if p["audio"]]) - 120
            hits = scan(fd, fo, bottom, top, say, stop)
            slope = scan_slope(hits)
            if not slope or attempt:
                break
            new = a * (1.0 + slope)
            near = min(set(S.COMMON_RATIOS) | {1.0}, key=lambda r: abs(r - new))
            new = float(near) if abs(near - new) < 0.0006 else new
            say(f"Ses taraması hız oranını düzeltti: {a:.5f} -> {new:.5f}. Yeniden taranıyor…")
            for p in parts:                                   # parça uçları yeni ölçeğe taşınır
                mid = (p["u0"] + p["u1"]) / 2
                p["b"] += mid * (1 - new / a)
                p["u0"], p["u1"] = p["u0"] * new / a, p["u1"] * new / a
            a = new
        with open(out + ".tarama.txt", "w", encoding="utf-8") as f:       # sorun incelemek için
            f.writelines(f"{u:.0f}\t{b:+.2f}\n" for u, b in hits)
        found = absorb_islands(text_fill(rescue(parts_from_scan(hits), hits, asr, ref, a), asr, ref, a), fd, fo)
        parts, by_sound = combine(parts, found, dub_len)
        parts = edge_parts(parts, asr, ref, a, fd, fo)
        say(f"Ses taraması {len(found)} parça buldu; " +
            ("bu sonuç esas alındı." if by_sound else "yetersiz olduğu için altyazı eşleşmesi esas alındı."))
        m = len(low_d) // HOP
        loud = np.sqrt((low_d[:m * HOP].reshape(m, HOP).astype(np.float32) ** 2).mean(1))
        loud = np.convolve(loud, np.ones(15) / 15, mode="same")
        checked = plan_checked(parts, fd, fo, loud, len(dub) / SR, video_len, asr, ref, a, voice)
        if checked:
            pieces, cuts = checked
        else:
            pieces, cuts = plan(parts, fd, fo, loud, len(dub) / SR, video_len, asr, ref, a), []
        check(stop)
        say("Parçalar yerine oturtuluyor ve ses yazılıyor…")
        gaps = render(pieces, dub, orig, video_len, out, tmp, fill)
        del dub, orig, low_d, low_o

    lines = [f"Program sürümü: {VERSION}",
             f"Hız oranı: {a:.5f}  (video zamanı = oran × ses zamanı + kayma)",
             f"Altyazıyla eşleşen döküm satırı: {rep['matched']}/{rep['total']}"]
    if rep["quality"] == "weak":
        lines.append("UYARI: eşleşme zayıf, sonucu mutlaka kontrol edin.")
    lines.append("")
    for k, p in enumerate(parts, 1):
        lines.append(f"Parça {k}: video {hms(max(0, p['u0'] + p['b']))} - {hms(p['u1'] + p['b'])}, "
                     f"kayma {p['b']:+.3f} sn, " +
                     ((f"ses karşılaştırmasıyla doğrulandı" + (f" ({p['n']} pencere)" if "hits" in p else ""))
                      if p["audio"] else
                      "YALNIZCA altyazıya göre (kontrol edin)"))
    for p in parts:
        h = p.get("hits")
        if h:
            for x, y in zip(h, h[1:]):
                if y - x > 240:
                    lines.append(f"Dikkat: video {hms(x + p['b'])} - {hms(y + p['b'])} arasında ses "
                                 "doğrulaması yok, burayı kontrol edin")
    checks, share = audit(pieces, parts, asr, ref, a)
    if share is not None:
        lines.append(f"Altyazı denetimi: dublaj bölümlerinin %{share * 100:.0f}'i altyazıyla uyumlu")
    lines.extend(checks or ["Altyazı denetimi: başka kayma önerisi bulunamadı"])
    for g0, g1 in gaps:
        lines.append(f"Boşluk: {hms(g0)} - {hms(g1)} ({g1 - g0:.1f} sn) "
                     + ("orijinal sesle dolduruldu" if fill else "sessiz"))
    if cuts:
        lines.append("" if voice else "Not: orijinal ses dökümü yok, konuşma zamanları altyazıdan alındı.")
        lines.extend(review(pieces, cuts, asr, ref, a, voice))
    text = "\n".join(lines)
    with open(out + ".rapor.txt", "w", encoding="utf-8") as f:
        f.write(text + "\n")
    say(text)
    say(f"\nHazır: {out}")
    return out, a, parts, pieces


# ============================================================== pencere
def make_window(parent=None, video="", srt="", video_track=0):
    """Ses hizalama penceresi. Oynatıcı bunu kendi içinden açar; shutdown() işi iptal eder."""
    from PyQt5.QtCore import Qt, QThread, pyqtSignal
    from PyQt5.QtWidgets import (QDialog, QGridLayout, QLabel, QLineEdit, QPushButton,
                                 QFileDialog, QPlainTextEdit, QCheckBox, QSpinBox, QComboBox)

    class Worker(QThread):
        log = pyqtSignal(str)

        def __init__(self, kw):
            super().__init__()
            self.kw = kw
            self.stop = threading.Event()

        def run(self):
            try:
                sync_audio(say=self.log.emit, stop=self.stop, **self.kw)
            except S.Stopped:
                self.log.emit("İptal edildi.")
            except Exception as e:  # noqa: BLE001
                self.log.emit(f"HATA: {e}")
                if isinstance(e, OSError):
                    self.log.emit(traceback.format_exc())

    holder = []

    class Window(QDialog):
        def shutdown(self, wait_ms=5000):
            for t in holder:
                t.stop.set()
                t.wait(wait_ms)

        def reject(self):                         # Esc / çarpı: çalışan iş iptal edilir
            self.shutdown()
            super().reject()

    w = Window(parent)
    w.setWindowFlags(w.windowFlags() & ~Qt.WindowContextHelpButtonHint)
    w.setWindowTitle("Sesi altyazıya göre hizala")
    w.resize(720, 460)
    g = QGridLayout(w)
    edits = []
    for row, name in enumerate(("Video (orijinal sesli)", "Uyumlu altyazı (.srt)", "Senkronu bozuk ses")):
        e, btn = QLineEdit(), QPushButton("Seç…")
        btn.clicked.connect(lambda _, e=e: e.setText(QFileDialog.getOpenFileName(w)[0] or e.text()))
        g.addWidget(QLabel(name), row, 0)
        g.addWidget(e, row, 1, 1, 3)
        btn.setAutoDefault(False)
        g.addWidget(btn, row, 4)
        edits.append(e)
    edits[0].setText(video or "")
    edits[1].setText(srt or "")
    vt, at = QSpinBox(), QSpinBox()
    vt.setValue(video_track)
    g.addWidget(QLabel("Video ses izi (0 = ilk)"), 3, 0)
    g.addWidget(vt, 3, 1)
    g.addWidget(QLabel("Bozuk ses izi"), 3, 2)
    g.addWidget(at, 3, 3)
    fill = QCheckBox("Boşlukları orijinal sesle doldur")
    fill.setChecked(True)
    pitch = QCheckBox("Hız düzeltirken ses perdesini koru")
    pitch.setChecked(True)
    g.addWidget(fill, 4, 0, 1, 2)
    g.addWidget(pitch, 4, 2, 1, 3)
    mc, lc = QComboBox(), QComboBox()
    for name, d in local_models():
        mc.addItem(name, d)
    for name, code in (("Otomatik", None), ("Türkçe", "tr"), ("İngilizce", "en"), ("Almanca", "de"),
                       ("Fransızca", "fr"), ("İspanyolca", "es"), ("İtalyanca", "it"), ("Rusça", "ru")):
        lc.addItem(name, code)
    lc.setCurrentIndex(1)
    g.addWidget(QLabel("Whisper modeli"), 5, 0)
    g.addWidget(mc, 5, 1)
    g.addWidget(QLabel("Bozuk sesin dili"), 5, 2)
    g.addWidget(lc, 5, 3)
    go, log = QPushButton("Hizala"), QPlainTextEdit()
    log.setReadOnly(True)
    xx, xb = QLineEdit(find_xxl() or ""), QPushButton("Seç…")
    xx.setPlaceholderText("faster-whisper-xxl.exe (bulunamadıysa buradan seçin)")
    xb.setAutoDefault(False)

    def pick_xxl():
        path = QFileDialog.getOpenFileName(w, "faster-whisper-xxl.exe", "", "Program (*.exe);;Tümü (*)")[0]
        if path:
            xx.setText(path)
            try:                                  # bir kez seçmek yeterli: oynatıcı ayarlarına yazılır
                import live_subtitle as LIVE
                cfg = LIVE.load_config()
                cfg["xxl_exe"] = path
                LIVE.save_config(cfg)
            except Exception as e:  # noqa: BLE001
                log.appendPlainText(f"Ayar kaydedilemedi: {e}")

    xb.clicked.connect(pick_xxl)
    g.addWidget(QLabel("Faster-Whisper-XXL"), 6, 0)
    g.addWidget(xx, 6, 1, 1, 3)
    g.addWidget(xb, 6, 4)
    g.addWidget(go, 7, 0, 1, 5)
    g.addWidget(log, 8, 0, 1, 5)
    def start():
        v, s, a = (e.text().strip() for e in edits)
        if holder and holder[0].isRunning():          # çalışıyor -> İPTAL
            holder[0].stop.set()
            log.appendPlainText("İptal ediliyor…")
            return
        if not all(os.path.isfile(p) for p in (v, s, a)):
            log.appendPlainText("Önce üç dosyayı da seçin.")
            return
        t = Worker(dict(video=v, srt=s, audio=a, video_track=vt.value(), audio_track=at.value(),
                        fill=fill.isChecked(), keep_pitch=pitch.isChecked(),
                        model=mc.currentData(), language=lc.currentData()))
        t.log.connect(log.appendPlainText)
        t.finished.connect(lambda: go.setText("Hizala"))
        holder[:] = [t]
        go.setText("İptal")
        t.start()

    go.setAutoDefault(False)
    go.clicked.connect(start)
    return w


def gui():
    from PyQt5.QtWidgets import QApplication
    app = QApplication(sys.argv)
    w = make_window()
    w.show()
    code = app.exec_()
    w.shutdown()
    sys.exit(code)


def main():
    if len(sys.argv) == 1:
        gui()
        return
    p = argparse.ArgumentParser(description="Bozuk senkronlu sesi uyumlu altyazıya göre hizalar.")
    p.add_argument("video")
    p.add_argument("altyazi")
    p.add_argument("ses")
    p.add_argument("-o", "--cikti", help=".ac3 (varsayılan), .eac3, .m4a, .flac, .wav")
    p.add_argument("--model", help="faster-whisper model adı ya da klasörü")
    p.add_argument("--dil", help="dublaj dili (ör. tr); verilmezse otomatik")
    p.add_argument("--video-izi", type=int, default=0)
    p.add_argument("--ses-izi", type=int, default=0)
    p.add_argument("--sessiz-bosluk", action="store_true", help="boşlukları orijinal sesle doldurma")
    p.add_argument("--perde-koruma-yok", action="store_true",
                   help="hızı perdeyle birlikte değiştir (PAL hızlandırılmış, tiz sesli dublajlar için)")
    p.add_argument("--dokum", help="hazır döküm .srt (Whisper adımını atlar)")
    o = p.parse_args()
    try:
        sync_audio(o.video, o.altyazi, o.ses, o.cikti, o.model, o.dil, o.video_izi, o.ses_izi,
                   not o.sessiz_bosluk, not o.perde_koruma_yok, o.dokum)
    except (S.SyncFailed, RuntimeError) as e:
        sys.exit(f"HATA: {e}")


if __name__ == "__main__":
    main()
