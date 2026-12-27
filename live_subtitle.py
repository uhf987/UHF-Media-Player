# -*- coding: utf-8 -*-
"""
live_subtitle.py  -  Video Stüdyo & Oynatıcı için "Sesten altyazı" + "Canlı Türkçe çeviri"

İki bağımsız özellik (oynatıcıda yan yana iki düğme):

  1) TranscribeWorker  : Filmin sesini faster-whisper ile metne çevirir ve videonun
                         yanına  <film>.ai.<dil>.srt  olarak kaydeder (dil otomatik
                         algılanır). Dosya zaten varsa hiçbir şey yapmaz.
  2) TranslateWorker   : O .srt'yi Ollama + TranslateGemma (4B/12B/27B) ile Türkçeye çevirir.
                         Çeviri OYNATMA KONUMUNDAN başlar (ileri sararsanız oradan
                         devam eder), bitince  <film>.ai.tr.srt  olarak kaydedilir.

Gereksinimler:  pip install faster-whisper requests      (PyQt5 zaten kurulu)
                Ollama (https://ollama.com) açık olmalı. TranslateGemma'yı Ollama ile
                kendiniz yüklersiniz (uygulama indirmez):  ollama pull translategemma:12b
                Whisper modelleri oynatıcıdaki Araçlar > Model ayarları penceresinden indirilir.

Bu modül Qt'ye bağımlı iş parçacığı sınıfları (…Worker) ile Qt'siz saf mantığı
(SRT, cümle birleştirme, bölme, çeviri istemi) bir arada tutar.
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

import requests
from PyQt5.QtCore import QThread, pyqtSignal

OLLAMA_HOST = "http://localhost:11434"
TRANSLATE_MODEL = "translategemma:4b"
AI_TAG = "ai"            # film.ai.en.srt / film.ai.tr.srt  (gerçek altyazılarla karışmasın)
TARGET_LANG = "tr"

LANG_NAMES = {
    "en": "English", "tr": "Turkish", "de": "German", "fr": "French", "es": "Spanish",
    "it": "Italian", "ru": "Russian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
    "ar": "Arabic", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "sv": "Swedish",
    "da": "Danish", "no": "Norwegian", "fi": "Finnish", "cs": "Czech", "hu": "Hungarian",
    "ro": "Romanian", "el": "Greek", "he": "Hebrew", "hi": "Hindi", "id": "Indonesian",
    "th": "Thai", "vi": "Vietnamese", "uk": "Ukrainian", "fa": "Persian", "bg": "Bulgarian",
    "sr": "Serbian", "hr": "Croatian", "sk": "Slovak", "ca": "Catalan",
    "az": "Azerbaijani", "bn": "Bengali", "ur": "Urdu", "ms": "Malay", "sw": "Swahili",
    "ta": "Tamil", "te": "Telugu", "mr": "Marathi", "gu": "Gujarati", "kn": "Kannada",
    "ml": "Malayalam", "pa": "Punjabi", "af": "Afrikaans", "sl": "Slovenian", "lt": "Lithuanian",
    "lv": "Latvian", "et": "Estonian", "is": "Icelandic", "ka": "Georgian", "hy": "Armenian",
    "kk": "Kazakh", "ne": "Nepali", "fil": "Filipino", "my": "Burmese", "km": "Khmer",
}

# Arayüzde gösterilecek Türkçe adlar (yoksa İngilizce ad gösterilir)
TR_NAMES = {
    "en": "İngilizce", "tr": "Türkçe", "de": "Almanca", "fr": "Fransızca", "es": "İspanyolca",
    "it": "İtalyanca", "ru": "Rusça", "ja": "Japonca", "ko": "Korece", "zh": "Çince",
    "ar": "Arapça", "pt": "Portekizce", "nl": "Felemenkçe", "pl": "Lehçe", "sv": "İsveççe",
    "da": "Danca", "no": "Norveççe", "fi": "Fince", "cs": "Çekçe", "hu": "Macarca",
    "ro": "Romence", "el": "Yunanca", "he": "İbranice", "hi": "Hintçe", "id": "Endonezce",
    "th": "Tayca", "vi": "Vietnamca", "uk": "Ukraynaca", "fa": "Farsça", "bg": "Bulgarca",
    "sr": "Sırpça", "hr": "Hırvatça", "sk": "Slovakça", "ca": "Katalanca", "az": "Azerbaycanca",
    "bn": "Bengalce", "ur": "Urduca", "ms": "Malayca", "sw": "Svahili", "ta": "Tamilce",
    "te": "Telugu dili", "mr": "Marathi dili", "gu": "Guceratça", "kn": "Kannada dili",
    "ml": "Malayalam dili", "pa": "Pencapça", "af": "Afrikaanca", "sl": "Slovence",
    "lt": "Litvanca", "lv": "Letonca", "et": "Estonca", "is": "İzlandaca", "ka": "Gürcüce",
    "hy": "Ermenice", "kk": "Kazakça", "ne": "Nepalce", "fil": "Filipince", "my": "Birmanca",
    "km": "Kmerce",
}


def lang_label(code):
    """'tr' -> 'Türkçe'; bilinmeyen kod olduğu gibi döner."""
    code = (code or "").lower()
    return TR_NAMES.get(code) or LANG_NAMES.get(code) or code


def translate_langs():
    """[(kod, görünen ad)] - Türkçe ada göre sıralı, çeviri için seçilebilen tüm diller."""
    items = [(c, lang_label(c)) for c in LANG_NAMES]
    items.sort(key=lambda t: t[1].casefold())
    return items


def pick_source(video, dst):
    """Çeviri kaynağı: videonun yanındaki film.ai.<dil>.srt dosyalarından hedef dil
    OLMAYAN en eski olanı (Whisper çıktısı ilk üretilen dosyadır). -> (dil, yol) | None"""
    cands = [(l, p) for l, p in find_sources(video) if l != dst]
    if not cands:
        return None
    cands.sort(key=lambda lp: os.path.getmtime(lp[1]))
    return cands[0]


class OllamaDown(Exception):
    pass


class ModelMissing(Exception):
    pass


class Stopped(Exception):
    pass


class Degenerate(Exception):
    pass


# =============================================================== yollar
def _base(video):
    return os.path.splitext(video)[0]


def final_path(video, lang):
    return f"{_base(video)}.{AI_TAG}.{lang}.srt"


def find_sources(video):
    """Videonun yanındaki film.ai.<dil>.srt dosyaları -> [(dil, yol)]."""
    base = _base(video)
    skip = len(os.path.basename(base)) + len(AI_TAG) + 2
    out = []
    for p in glob.glob(glob.escape(base) + f".{AI_TAG}.*.srt"):
        lang = os.path.basename(p)[skip:-4]
        if re.fullmatch(r"[A-Za-z]{2,3}", lang):
            out.append((lang.lower(), p))
    return sorted(out)


def _replace(src, dst):
    """Windows'ta hedef dosya başka bir program tarafından açıksa kısa süre bekleyip dener."""
    for _ in range(15):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.2)
    os.replace(src, dst)


# ===================================================== ayarlar ve model yönetimi
def _app_dir(kind):
    """kind: 'config' | 'data'. UHF_DATA_DIR ortam değişkeni (testler için) ikisini de geçersiz kılar."""
    root = os.environ.get("UHF_DATA_DIR")
    if not root:
        if os.name == "nt":
            base = os.environ.get("APPDATA" if kind == "config" else "LOCALAPPDATA") or os.path.expanduser("~")
            root = os.path.join(base, "UHF")
        else:
            root = os.path.join(os.path.expanduser("~/.config" if kind == "config" else "~/.local/share"), "uhf")
    os.makedirs(root, exist_ok=True)
    return root


DEFAULT_CONFIG = {"whisper_model": None, "translate_model": TRANSLATE_MODEL, "custom_whisper_dirs": [],
                  "xxl_exe": None, "favorite_langs": ["tr", "en"], "last_target": None,
                  "sync_fill_missing": True,
                  "auto_split": True,          # 🌐 çeviri sonrası uzun satırları otomatik böl
                  "max_line": 42}   # 🔄 Senkronla: altyazıda olmayan ek sahneleri referanstan ekle


def config_path():
    return os.path.join(_app_dir("config"), "live_subtitle.json")


def load_config():
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_CONFIG.items()}
    try:
        with open(config_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in DEFAULT_CONFIG if k in data})
    except Exception:
        pass
    return cfg


def save_config(cfg):
    tmp = config_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    _replace(tmp, config_path())


# Whisper (faster-whisper / CTranslate2) modelleri. 'mb' yaklaşık indirme boyutudur
# (gerçek boyut indirme sırasında Hugging Face'ten okunur).
WHISPER_MODELS = [
    {"id": "tiny", "repo": "Systran/faster-whisper-tiny", "mb": 75, "note": "çok hızlı, düşük doğruluk"},
    {"id": "base", "repo": "Systran/faster-whisper-base", "mb": 145, "note": "hızlı, düşük doğruluk"},
    {"id": "small", "repo": "Systran/faster-whisper-small", "mb": 484, "note": "işlemci için dengeli"},
    {"id": "medium", "repo": "Systran/faster-whisper-medium", "mb": 1530, "note": "iyi doğruluk, yavaş"},
    {"id": "large-v2", "repo": "Systran/faster-whisper-large-v2", "mb": 3090, "note": "yüksek doğruluk"},
    {"id": "large-v3", "repo": "Systran/faster-whisper-large-v3", "mb": 3090, "note": "en yüksek doğruluk"},
    {"id": "large-v3-turbo", "repo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo", "mb": 1620,
     "note": "large-v3'e yakın, çok daha hızlı"},
]
# TranslateGemma boyutları (Ollama'da yüklenir; GB değerleri yaklaşık)
TRANSLATE_MODELS = [
    ("translategemma:4b", "4B", 3.3, "hızlı, hafif"),
    ("translategemma:12b", "12B", 8.1, "daha doğru çeviri"),
    ("translategemma:27b", "27B", 17.0, "en iyi çeviri, çok VRAM ister"),
]


def whisper_dir():
    d = os.path.join(_app_dir("data"), "whisper")
    os.makedirs(d, exist_ok=True)
    return d


def bundled_models_dir():
    base = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    return os.path.join(os.path.dirname(base), "models")


def whisper_model_dir(mid):
    """Klasör adı 'faster-whisper-<id>' (faster-whisper-xxl bu düzeni bekler).
    Eski sürümde 'whisper/<id>' olarak inmiş model varsa anında yeniden adlandırılır."""
    new = os.path.join(whisper_dir(), "faster-whisper-" + mid)
    # programla birlikte gelen model (exe'nin yanındaki 'models' klasörü)
    packed = os.path.join(bundled_models_dir(), "faster-whisper-" + mid)
    if (os.path.isfile(os.path.join(packed, ".complete"))
            and not os.path.isfile(os.path.join(new, ".complete"))):
        return packed
    old = os.path.join(whisper_dir(), mid)
    if not os.path.exists(new) and os.path.isdir(old):
        try:
            os.rename(old, new)
        except OSError:
            return old
    return new


def is_whisper_downloaded(mid):
    """Yalnızca indirme TAMAMEN bittiğinde yazılan '.complete' işaretine bakar;
    yarım inmiş klasör 'indirildi' sayılmaz."""
    return os.path.isfile(os.path.join(whisper_model_dir(mid), ".complete"))


def is_ct2_dir(path):
    return os.path.isfile(os.path.join(path, "model.bin")) and os.path.isfile(os.path.join(path, "config.json"))


def find_subtitle_edit_models(max_depth=6):
    """%APPDATA%\\Subtitle Edit\\Whisper altında CTranslate2 (model.bin) klasörü arar.
    (whisper.cpp 'ggml' .bin dosyaları faster-whisper ile UYUMLU DEĞİLDİR, bulunmaz.)"""
    found = []
    for root in _se_roots():          # yeni sürüm: SpeechToText, eski sürüm: Whisper
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip(os.sep).count(os.sep)
        for d, dirs, files in os.walk(root):
            if d.count(os.sep) - base_depth >= max_depth:
                dirs[:] = []
            if "model.bin" in files and is_ct2_dir(d):
                found.append((os.path.basename(d), d))
                dirs[:] = []
    return found


def whisper_entries(cfg=None):
    """Listede gösterilecek tüm Whisper modelleri (katalog + Subtitle Edit + elle eklenen)."""
    cfg = cfg or load_config()
    out = []
    for m in WHISPER_MODELS:
        out.append({"id": m["id"], "label": m["id"], "mb": m["mb"], "note": m["note"], "kind": "catalog",
                    "downloaded": is_whisper_downloaded(m["id"]), "path": whisper_model_dir(m["id"])})
    seen = set()
    extra = [("subtitle_edit", n, p) for n, p in find_subtitle_edit_models()] + \
            [("custom", os.path.basename(p.rstrip("\\/")) or p, p) for p in cfg.get("custom_whisper_dirs", [])]
    for kind, name, path in extra:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen or not is_ct2_dir(path):
            continue
        seen.add(key)
        label = ("Subtitle Edit: " if kind == "subtitle_edit" else "Klasör: ") + name
        out.append({"id": "dir:" + path, "label": label, "mb": None, "note": path, "kind": kind,
                    "downloaded": True, "path": path})
    return out


def resolve_whisper(mid):
    """Model kimliğini yerel klasöre çevirir; yoksa/indirilmemişse None."""
    if not mid:
        return None
    if mid.startswith("dir:"):
        return mid[4:] if is_ct2_dir(mid[4:]) else None
    return whisper_model_dir(mid) if is_whisper_downloaded(mid) else None


def whisper_label(mid):
    if mid and mid.startswith("dir:"):
        return os.path.basename(mid[4:].rstrip("\\/")) or mid[4:]
    return mid or "?"


def selected_whisper_id(cfg=None):
    """Kayıtlı seçim; yoksa/silinmişse indirilmiş en iyi model; hiçbiri yoksa öneri
    (GPU varsa large-v3, yoksa small) - bu durumda model henüz indirilmemiş olabilir."""
    cfg = cfg or load_config()
    mid = cfg.get("whisper_model")
    if mid and resolve_whisper(mid):
        return mid
    if mid:
        return mid                     # seçilmiş ama indirilmemiş/silinmiş: kullanıcı uyarılsın
    for m in ("large-v3", "large-v3-turbo", "large-v2", "medium", "small", "base", "tiny"):
        if is_whisper_downloaded(m):
            return m
    for e in whisper_entries(cfg):
        if e["downloaded"]:
            return e["id"]
    return "large-v3" if cuda_available() else "small"


def selected_translate_model(cfg=None):
    m = (cfg or load_config()).get("translate_model")
    return m if m in [t[0] for t in TRANSLATE_MODELS] else TRANSLATE_MODEL


HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
_WANTED_FILES = ("config.json", "preprocessor_config.json", "model.bin", "tokenizer.json")


class WhisperDownloadWorker(QThread):
    """Bir Whisper (CTranslate2) modelini Hugging Face'ten indirir. Kendi indiricimizdir:
    gerçek bayt ilerlemesi verir, iptal edilebilir ve kaldığı yerden devam eder."""
    progress = pyqtSignal(int, str)          # yüzde, "123 / 3090 MB"
    finished_ok = pyqtSignal(str)            # model kimliği
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, model_id, endpoint=None):
        super().__init__()
        self.model_id = model_id
        self.endpoint = (endpoint or HF_ENDPOINT).rstrip("/")
        self._stop = threading.Event()

    def cancel(self):
        self._stop.set()

    def run(self):
        try:
            meta = next((m for m in WHISPER_MODELS if m["id"] == self.model_id), None)
            if meta is None:
                self.failed.emit("Bilinmeyen model: " + self.model_id)
                return
            dest = whisper_model_dir(self.model_id)
            os.makedirs(dest, exist_ok=True)
            marker = os.path.join(dest, ".complete")
            if os.path.exists(marker):
                self.finished_ok.emit(self.model_id)
                return
            r = requests.get(f"{self.endpoint}/api/models/{meta['repo']}/tree/main", timeout=20)
            r.raise_for_status()
            files = [(f["path"], int(f["size"])) for f in r.json()
                     if f.get("type") == "file" and (f["path"] in _WANTED_FILES or f["path"].startswith("vocabulary."))]
            if "model.bin" not in [p for p, _ in files]:
                self.failed.emit("Beklenmeyen dosya listesi (model.bin yok).")
                return
            total = sum(s for _, s in files) or 1
            done, last = 0, 0.0
            for path, size in files:
                final = os.path.join(dest, path)
                if os.path.isfile(final) and os.path.getsize(final) == size:
                    done += size
                    continue
                part = final + ".part"
                have = os.path.getsize(part) if os.path.isfile(part) else 0
                if have > size:
                    os.remove(part)
                    have = 0
                if have < size:
                    headers = {"Range": f"bytes={have}-"} if have else {}
                    with requests.get(f"{self.endpoint}/{meta['repo']}/resolve/main/{path}", headers=headers,
                                      stream=True, timeout=(10, 60)) as resp:
                        if resp.status_code not in (200, 206):
                            raise RuntimeError(f"{path}: HTTP {resp.status_code}")
                        append = resp.status_code == 206
                        got = have if append else 0
                        with open(part, "ab" if append else "wb") as f:
                            for chunk in resp.iter_content(256 * 1024):
                                if self._stop.is_set():
                                    self.cancelled.emit()
                                    return                     # .part kalır: sonra devam eder
                                f.write(chunk)
                                got += len(chunk)
                                if time.monotonic() - last >= 0.2:
                                    last = time.monotonic()
                                    d = done + got
                                    self.progress.emit(min(99, int(100 * d / total)),
                                                       f"{d // 1048576} / {total // 1048576} MB")
                if os.path.getsize(part) != size:
                    raise RuntimeError(f"{path}: eksik indi, tekrar deneyin.")
                os.replace(part, final)
                done += size
            with open(marker, "w") as f:
                f.write("ok")
            self.progress.emit(100, f"{total // 1048576} MB")
            self.finished_ok.emit(self.model_id)
        except requests.exceptions.RequestException as e:
            self.failed.emit(f"İndirilemedi (internet bağlantısı?): {e}")
        except Exception as e:
            self.failed.emit(f"İndirme hatası: {e}")


# =============================================================== SRT
TIME_RE = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def _t(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000.0


def read_text(path):
    """Altyazı dosyasını kodlamasını tahmin ederek okur: UTF-8 (BOM'lu/BOM'suz), UTF-16 (BOM),
    olmazsa Türkçe Windows (cp1254), en sonda latin-1 (her baytı okur, asla hata vermez)."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    for enc in ("utf-8-sig", "cp1254"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("latin-1")


def parse_srt(path):
    raw = read_text(path).replace("\r\n", "\n").strip()
    cues = []
    for block in re.split(r"\n\s*\n", raw):
        lines = block.split("\n")
        if len(lines) < 3:
            continue
        m = TIME_RE.match(lines[1].strip())
        if not m:
            continue
        g = m.groups()
        cues.append({"n": len(cues) + 1, "start": _t(*g[:4]), "end": _t(*g[4:]),
                     "text": "\n".join(lines[2:]).strip()})
    return cues


def fmt_ts(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(path, cues, text_of=None):
    """cues: start/end/text sözlükleri. text_of(cue) verilirse metni o belirler,
    None dönerse o satır yazılmaz."""
    i = 0
    with open(path, "w", encoding="utf-8") as f:
        for c in cues:
            txt = text_of(c) if text_of else c["text"]
            if txt is None:
                continue
            i += 1
            f.write(f"{i}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{txt}\n\n")


# ========================================================= Whisper -> altyazı satırları
MAX_LINE = 42
MAX_CHARS = 84


def _wrap(text):
    if len(text) <= MAX_LINE:
        return text
    mid = len(text) // 2
    best = None
    for m in re.finditer(" ", text):
        d = abs(m.start() - mid)
        if best is None or d < best[0]:
            best = (d, m.start())
    return text if best is None else text[:best[1]] + "\n" + text[best[1] + 1:]


def _split_text(text, level=0):
    """Uzun metni <=MAX_CHARS parçalara böler: önce cümle sonu, sonra virgül, sonra kelime."""
    if len(text) <= MAX_CHARS:
        return [text]
    pats = (r"(?<=[.!?…])\s+", r"(?<=[,;:])\s+")
    if level < len(pats):
        pieces = [p for p in re.split(pats[level], text) if p]
        if len(pieces) > 1:
            out, cur = [], ""
            for p in pieces:
                for q in _split_text(p, level + 1):
                    if cur and len(cur) + 1 + len(q) <= MAX_CHARS:
                        cur += " " + q
                    else:
                        if cur:
                            out.append(cur)
                        cur = q
            if cur:
                out.append(cur)
            return out
        return _split_text(text, level + 1)
    out, cur = [], ""
    for w in text.split():
        if cur and len(cur) + 1 + len(w) > MAX_CHARS:
            out.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        out.append(cur)
    return out


def filter_segments(segs):
    """Sessizlik/müzikte Whisper'ın uydurduğu satırları ve aynı cümlenin art arda
    3'ten fazla tekrarını eler ("No. No. No." kalır, döngü atılır)."""
    out, last, rep = [], None, 0
    for s in segs:
        t = " ".join(s["text"].split())
        if not t:
            continue
        if s.get("no_speech_prob", 0.0) > 0.6 and s.get("avg_logprob", 0.0) < -1.0:
            continue
        norm = re.sub(r"\W+", "", t.lower())
        if norm == last:
            rep += 1
        else:
            last, rep = norm, 0
        if rep >= 3:
            continue
        out.append({**s, "text": t})
    return out


def segments_to_cues(segs):
    """Whisper bölümleri -> okunabilir altyazı satırları (<=84 karakter, <=2 satır)."""
    cues = []
    for s in segs:
        parts = _split_text(" ".join(s["text"].split()))
        total = sum(len(p) for p in parts) or 1
        dur = max(0.4, s["end"] - s["start"])
        acc = 0
        for p in parts:
            a = s["start"] + dur * acc / total
            acc += len(p)
            b = s["start"] + dur * acc / total
            cues.append({"start": a, "end": b, "text": _wrap(p)})
    prev_end = 0.0
    for c in cues:                           # çakışmayı ve sıfır süreyi düzelt
        c["start"] = max(c["start"], prev_end)
        c["end"] = max(c["end"], c["start"] + 0.4)
        prev_end = c["end"]
    return cues


# ============================================================ cümle birleştirme
SENT_END = (".", "?", "!", "…", '"', "”", "»", ")", "]", "♪", "。")
DASHES = ("-", "–", "—")


def build_units(cues, max_lines=4, max_chars=260, max_gap=1.0):
    """Cümle bitmeden kesilen ardışık satırları tek birim yapar (diyalog çizgili
    satırlar, cümle sonu noktalaması ve uzun sessizlik birleştirmeyi keser)."""
    groups, cur = [], []
    for i, c in enumerate(cues):
        if cur:
            prev = cues[cur[-1]]
            chars = sum(len(cues[j]["text"]) for j in cur) + len(c["text"])
            dialog = any(l.lstrip().startswith(DASHES) for l in prev["text"].split("\n")) \
                or c["text"].lstrip().startswith(DASHES)
            ok = (not prev["text"].rstrip().endswith(SENT_END) and c["start"] - prev["end"] <= max_gap
                  and len(cur) < max_lines and chars <= max_chars and not dialog)
            if not ok:
                groups.append(cur)
                cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    units = []
    for g in groups:
        text = cues[g[0]]["text"] if len(g) == 1 else \
            " ".join(cues[j]["text"].replace("\n", " ") for j in g)
        units.append({"id": cues[g[0]]["n"], "idx": g, "text": text,
                      "lens": [len(cues[j]["text"].replace("\n", " ")) for j in g]})
    return units


def split_text(tr, lens):
    """Çevrilmiş tek cümleyi orijinal satırların uzunluk oranına göre k parçaya böler
    (kelime sınırında; virgül sonrası tercih edilir). Her parça dolu, kelimeler korunur."""
    k = len(lens)
    words = tr.split()
    if k == 1:
        return [tr]
    if len(words) < k:
        return words + ["…"] * (k - len(words))
    ends, pos = [], 0
    for w in words:
        pos += len(w) + 1
        ends.append(pos)
    total = sum(lens) or k
    bounds, prev, acc = [0], 0, 0
    for part in range(k - 1):
        acc += lens[part]
        target = ends[-1] * acc / total
        lo, hi = prev + 1, len(words) - (k - 1 - part)
        best = None
        for j in range(lo, hi + 1):
            d = abs(ends[j - 1] - target)
            if words[j - 1].endswith((",", ";", ":", "—")):
                d -= 4
            if best is None or d < best[0]:
                best = (d, j)
        prev = best[1]
        bounds.append(prev)
    bounds.append(len(words))
    return [" ".join(words[bounds[i]:bounds[i + 1]]) for i in range(k)]



# ============================================ çeviri sonrası otomatik satır bölme
# Çevrilmiş altyazıda uzun satırları okunur hale getirir:
#   * metin tek satıra sığıyorsa dokunmaz,
#   * 2 satıra sığıyorsa dengeli şekilde böler (virgül/noktalama sonrası tercih edilir),
#   * 2 satıra da sığmıyorsa altyazıyı birden fazla satıra (cue) ayırır ve süreyi
#     karakter oranına göre paylaştırır.
REFLOW_MAX_LINE = 42                                   # satır başına en fazla karakter
REFLOW_LINE_BY_LANG = {"zh": 18, "ja": 18, "ko": 22}   # geniş yazılı diller için daha kısa
NOSPACE_LANGS = ("zh", "ja", "th", "my", "km")         # kelimeler boşlukla ayrılmayan diller
REFLOW_MIN_DUR = 1.0                                   # bir parçaya düşen en az süre (sn)
_TAG_RE = re.compile(r"</?[ibu]>", re.I)
_SENT_P = ".!?…。！？"
_CLAUSE_P = ",;:—–，、；：" 
_TRAIL = "\"”»')]’"
_BONUS = {"line": (0, 60, 90), "chunk": (0, 200, 500)}   # virgül / cümle sonu ödülü


def _vlen(s):
    return len(_TAG_RE.sub("", s))


def _end_kind(tok):
    """0: düz kelime, 1: virgül vb. ile biten, 2: cümle sonu ile biten."""
    t = _TAG_RE.sub("", tok).rstrip(_TRAIL)
    if t and t[-1] in _SENT_P:
        return 2
    if t and t[-1] in _CLAUSE_P:
        return 1
    return 0


def _seglen_fn(toks, gap):
    pre = [0]
    for t in toks:
        pre.append(pre[-1] + _vlen(t) + gap)
    return lambda i, j: pre[j] - pre[i] - gap


def _count_lines(toks, i, j, gap, max_line):
    n, cur = 1, 0
    for t in toks[i:j]:
        w = _vlen(t)
        if cur and cur + gap + w > max_line:
            n, cur = n + 1, w
        else:
            cur = cur + (gap if cur else 0) + w
    return n


def _partition(toks, k, fits, seglen, bonus, short_pen):
    """toks'u TAM k ardışık parçaya böler. fits(i, j) her parça için doğru olmalı.
    Maliyet: parça uzunluğunun ideale uzaklığının karesi - noktalama ödülü.
    Mümkün değilse None, olursa [(i, j), ...] döner."""
    n = len(toks)
    if k < 1 or k > n:
        return None
    INF = float("inf")
    ideal = seglen(0, n) / k
    best = [[INF] * (n + 1) for _ in range(k + 1)]
    back = [[0] * (n + 1) for _ in range(k + 1)]
    best[0][0] = 0.0
    for p in range(1, k + 1):
        for j in range(p, n + 1):
            kind = _end_kind(toks[j - 1])
            for i in range(j - 1, p - 2, -1):
                if j - i > 1 and not fits(i, j):
                    break
                if best[p - 1][i] == INF:
                    continue
                c = best[p - 1][i] + (seglen(i, j) - ideal) ** 2
                if j < n:
                    c -= bonus[kind]
                    if kind == 0 and short_pen and _vlen(toks[j - 1]) <= 2:
                        c += short_pen          # satır sonunda "bir", "ve", "o" gibi kısa kelime kalmasın
                if c < best[p][j]:
                    best[p][j], back[p][j] = c, i
    if best[k][n] == INF:
        return None
    segs, j = [], n
    for p in range(k, 0, -1):
        i = back[p][j]
        segs.append((i, j))
        j = i
    return segs[::-1]


def _tokens(text, nospace):
    if nospace:
        return [ch for ch in text if not ch.isspace()], ""
    return text.split(), " "


def _break_lines(toks, joiner, max_line):
    """Tek bir parçayı olabilecek en az sayıda, birbirine yakın uzunlukta satıra böler."""
    gap = len(joiner)
    seglen = _seglen_fn(toks, gap)
    n_min = _count_lines(toks, 0, len(toks), gap, max_line)
    if n_min == 1:
        return joiner.join(toks)
    fits = lambda i, j: seglen(i, j) <= max_line
    for k in range(n_min, n_min + 3):
        segs = _partition(toks, k, fits, seglen, _BONUS["line"], 40 if joiner else 0)
        if segs:
            return "\n".join(joiner.join(toks[i:j]) for i, j in segs)
    return joiner.join(toks)


def _balance_tags(chunks):
    """Parçalara ayrılan metinde <i>/<b>/<u> etiketlerini her parçada kapatıp yeniden açar."""
    out, opened = [], []
    for c in chunks:
        pre = "".join(f"<{t}>" for t in opened)
        for m in re.finditer(r"<(/?)([ibu])>", c, re.I):
            t = m.group(2).lower()
            if m.group(1):
                if t in opened:
                    opened.remove(t)
            else:
                opened.append(t)
        post = "".join(f"</{t}>" for t in reversed(opened))
        out.append(pre + c + post)
    return out


def reflow_text(text, max_line=REFLOW_MAX_LINE, max_lines=2, nospace=False, max_chunks=None):
    """Metni parça listesine çevirir; her parça '\\n' ile satırlara bölünmüş olur (<=max_lines).
    Tek parça dönerse altyazı bölünmemiştir, birden fazlaysa ayrı altyazılara yazılmalıdır."""
    toks, joiner = _tokens(text, nospace)
    if not toks:
        return [text]
    gap = len(joiner)
    n = len(toks)
    n_lines = _count_lines(toks, 0, n, gap, max_line)
    if n_lines <= max_lines:
        return [_break_lines(toks, joiner, max_line)]
    k = -(-n_lines // max_lines)
    if max_chunks:
        k = max(1, min(k, max_chunks))
    seglen = _seglen_fn(toks, gap)
    segs = None
    for ml in range(max_lines, 10):               # süre yetmiyorsa parça başına satır sayısı artar
        fits = lambda i, j, ml=ml: _count_lines(toks, i, j, gap, max_line) <= ml
        segs = _partition(toks, k, fits, seglen, _BONUS["chunk"], 40 if joiner else 0)
        if segs:
            break
    if not segs:
        return [_break_lines(toks, joiner, max_line)]
    chunks = _balance_tags([joiner.join(toks[i:j]) for i, j in segs])
    return [_break_lines(_tokens(c, nospace)[0], joiner, max_line) for c in chunks]


def reflow_cue(start, end, text, max_line=REFLOW_MAX_LINE, max_lines=2, nospace=False,
               min_dur=REFLOW_MIN_DUR):
    """Tek bir altyazıyı gerekirse bölünmüş altyazılara çevirir: [{start, end, text}, ...]."""
    keep = [{"start": start, "end": end, "text": text}]
    if re.search(r"<font|\{\\", text, re.I):          # karmaşık biçim: dokunma
        return keep
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if not lines:
        return keep
    if len(lines) <= max_lines and all(_vlen(l) <= max_line for l in lines):
        return keep                                    # zaten okunabilir (elle bölünmüş olabilir)
    dur = max(0.0, end - start)
    max_chunks = max(1, int(dur // min_dur))

    dialog = len(lines) >= 2 and sum(1 for l in lines if l.startswith(DASHES)) >= 2
    if dialog:                                         # her konuşmacı satırı kendi başına bölünür
        segs = []
        for l in lines:
            if l.startswith(DASHES) or not segs:
                segs.append(l)
            else:
                segs[-1] += " " + l
        parts = [reflow_text(sg, max_line, max_lines, nospace) for sg in segs]
        if all(len(p) == 1 for p in parts) and sum(p[0].count("\n") + 1 for p in parts) <= max_lines:
            return [{"start": start, "end": end, "text": "\n".join(p[0] for p in parts)}]
        chunks = [c for p in parts for c in p]
    else:
        chunks = reflow_text(" ".join(lines), max_line, max_lines, nospace, max_chunks)

    if len(chunks) == 1:
        return [{"start": start, "end": end, "text": chunks[0]}]
    tot = sum(_vlen(c) for c in chunks) or 1
    out, acc = [], 0
    for c in chunks:
        a = start + dur * acc / tot
        acc += _vlen(c)
        out.append({"start": a, "end": start + dur * acc / tot, "text": c})
    return out


def reflow_cues(cues, text_of=None, lang=TARGET_LANG, max_line=None):
    """Altyazı listesine reflow_cue uygular. text_of(cue) metni verir (None -> satır atlanır)."""
    base = (lang or "").split("-")[0].lower()
    ml = max_line or REFLOW_LINE_BY_LANG.get(base, REFLOW_MAX_LINE)
    out = []
    for c in cues:
        txt = text_of(c) if text_of else c["text"]
        if txt is None:
            continue
        out.extend(reflow_cue(c["start"], c["end"], txt, ml, nospace=base in NOSPACE_LANGS))
    return out


def reflow_srt(src, dst, lang=TARGET_LANG, max_line=None):
    """Hazır bir .srt dosyasının uzun satırlarını bölüp dst'ye yazar (eski çeviriler için)."""
    write_srt(dst, reflow_cues(parse_srt(src), None, lang, max_line))


# ================================================================ Ollama
def ollama_models(host=OLLAMA_HOST, timeout=2.5):
    """-> ("down", []) | ("ok", [yüklü model adları])"""
    try:
        r = requests.get(host.rstrip("/") + "/api/tags", timeout=timeout)
        r.raise_for_status()
        return "ok", [m.get("name", "") for m in r.json().get("models", [])]
    except Exception:
        return "down", []


def model_installed(name, installed):
    return any(n == name or n.split("/")[-1] == name for n in installed)


def ollama_status(host=OLLAMA_HOST, model=TRANSLATE_MODEL, timeout=2.5):
    """-> "down" | "no_model" | "ok" """
    state, names = ollama_models(host, timeout)
    if state == "down":
        return "down"
    return "ok" if model_installed(model, names) else "no_model"


# =========================================================== çeviri mantığı
def build_prompt(src, dst, before, items, after):
    S, D = LANG_NAMES.get(src, src), LANG_NAMES.get(dst, dst)
    fmt = lambda t: t.replace("\n", " / ")
    body = "\n".join(f"[{i}] {fmt(t)}" for i, t in items)
    ctx = ""
    if before:
        ctx += "(Context, previous lines, DO NOT output: " + " | ".join(fmt(t) for t in before) + ")\n"
    if after:
        ctx += "(Following lines, context only, DO NOT output: " + " | ".join(fmt(t) for t in after) + ")\n"
    return (f"You are a professional {S} ({src}) to {D} ({dst}) translator. "
            f"Your goal is to accurately convey the meaning and nuances of the original {S} text "
            f"while adhering to {D} grammar, vocabulary, and cultural sensitivities.\n"
            f"Produce only the {D} translation, without any additional explanations or commentary. "
            f"Keep every [number] marker exactly as is, one line per marker. "
            f"Please translate the following {S} text into {D}:\n\n\n{ctx}{body}")


def parse_reply(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    out = {}
    for m in re.finditer(r"^\s*\[(\d+)\]\s*(.*?)\s*$", text, re.M):
        out[int(m.group(1))] = m.group(2).replace(" / ", "\n")
    return out


class Translator:
    """Qt'siz çeviri çekirdeği: birim aralığını çevirir; tutmazsa yeniden dener,
    ikiye böler, en son tek tek çevirir. Sonuçlar self.result[cue_no] içinde toplanır."""

    def __init__(self, cues, src, dst=TARGET_LANG, model=TRANSLATE_MODEL, host=OLLAMA_HOST,
                 ctx=3, retries=3, temp=0.2, num_ctx=4096, log=None, stop=None):
        self.cues, self.src, self.dst = cues, src, dst
        self.model, self.host = model, host.rstrip("/")
        self.ctx, self.retries, self.temp, self.num_ctx = ctx, retries, temp, num_ctx
        self.units = build_units(cues)
        self.result = {}
        self.log = log or (lambda m: None)
        self.stop = stop or threading.Event()

    # -- Ollama
    def _ask(self, prompt, want, limit, attempt):
        try:
            r = requests.post(self.host + "/api/generate", stream=True, timeout=(10, 600), json={
                "model": self.model, "prompt": prompt, "stream": True,
                "options": {"temperature": min(1.0, self.temp + 0.25 * attempt),
                            "num_ctx": self.num_ctx, "num_predict": limit,
                            "repeat_penalty": 1.0 + 0.1 * min(attempt, 2)}})
        except requests.exceptions.ConnectionError:
            raise OllamaDown("Ollama'ya ulaşılamıyor. Ollama'yı açıp tekrar deneyin.")
        if r.status_code == 404:
            r.close()
            raise ModelMissing(f"'{self.model}' Ollama'da yüklü değil (ollama pull {self.model}).")
        if r.status_code != 200:
            raise RuntimeError(f"Ollama {r.status_code}: {r.text[:200]}")
        buf = ""
        try:
            for line in r.iter_lines():
                if self.stop.is_set():
                    raise Stopped()
                if not line:
                    continue
                d = json.loads(line)
                if "error" in d:
                    raise RuntimeError(d["error"])
                piece = d.get("response", "")
                buf += piece
                if "\n" in piece or "]" in piece:
                    nums = [int(x) for x in re.findall(r"^\s*\[(\d+)\]", buf, re.M)]
                    if len(nums) != len(set(nums)):
                        raise Degenerate("model aynı satırı tekrarlamaya başladı")
                    if any(n not in want for n in nums):
                        break
                if d.get("done"):
                    break
        except requests.exceptions.ConnectionError:
            raise OllamaDown("Ollama bağlantısı koptu. Ollama'yı açıp tekrar deneyin.")
        finally:
            r.close()
        return buf

    # -- yayınlama
    def _publish(self, blk, got):
        for u in blk:
            tr = got[u["id"]]
            if len(u["idx"]) == 1:
                self.result[self.cues[u["idx"][0]]["n"]] = tr
            else:
                parts = split_text(tr.replace("\n", " "), u["lens"])
                for j, p in zip(u["idx"], parts):
                    self.result[self.cues[j]["n"]] = p

    # -- çeviri
    def translate_range(self, us, ue):
        units = self.units
        size = ue - us
        blk = units[us:ue]
        items = [(u["id"], u["text"]) for u in blk]
        src = dict(items)
        want = set(src)
        before = [u["text"] for u in units[max(0, us - self.ctx):us]]
        after = [u["text"] for u in units[ue:ue + self.ctx]]
        limit = int(sum(len(t) for t in src.values()) / 2) + 8 * size + 128
        attempts = 2 if size > 4 else self.retries
        label = f"{blk[0]['id']}-{blk[-1]['id']}"

        for attempt in range(attempts):
            try:
                got = parse_reply(self._ask(build_prompt(self.src, self.dst, before, items, after),
                                            want, limit, attempt))
                bad = [n for n in want if n in got and len(got[n]) > 3 * len(src[n]) + 60]
                if want <= set(got) and not bad:
                    self._publish(blk, got)
                    return
                self.log(f"Satır {label}: eksik/anormal çıktı, tekrar deneniyor ({attempt + 1}/{attempts})")
            except (Stopped, OllamaDown, ModelMissing):
                raise
            except Degenerate as e:
                self.log(f"Satır {label}: {e}, tekrar deneniyor ({attempt + 1}/{attempts})")
            except Exception as e:
                self.log(f"Hata: {e}")
                time.sleep(1.5)

        if size > 4:
            mid = (us + ue) // 2
            self.translate_range(us, mid)
            self.translate_range(mid, ue)
            return

        for k, u in enumerate(blk):                       # küçük aralık: birim birim
            res = None
            i = us + k
            for attempt in range(2):
                b = [x["text"] for x in units[max(0, i - self.ctx):i]]
                a = [x["text"] for x in units[i + 1:i + 1 + self.ctx]]
                try:
                    g = parse_reply(self._ask(
                        build_prompt(self.src, self.dst, b, [(u["id"], u["text"])], a),
                        {u["id"]}, len(u["text"]) + 128, attempt))
                    if u["id"] in g and len(g[u["id"]]) <= 3 * len(u["text"]) + 60:
                        res = g[u["id"]]
                        break
                except (Stopped, OllamaDown, ModelMissing):
                    raise
                except Exception:
                    pass
            if res is None:
                self.log(f"Satır {u['id']} çevrilemedi, orijinali bırakıldı")
                res = u["text"]
            self._publish([u], {u["id"]: res})


# ============================================================ Qt işçileri
class TranslateWorker(QThread):
    """Kaynak .srt'yi Türkçeye çevirir. Sıra: oynatma konumundan başlayıp sona,
    sonra başa dönüp kalanlar. Her blok sonrası 'canlı' dosya güncellenir."""
    progress = pyqtSignal(int, int)          # çevrilen satır, toplam satır
    live_updated = pyqtSignal(str)           # canlı altyazı dosyası güncellendi
    finished_ok = pyqtSignal(str)            # nihai film.ai.tr.srt
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, source_path, src_lang, out_path, get_pos, model=TRANSLATE_MODEL,
                 host=OLLAMA_HOST, block=10, ctx=3, dst_lang=TARGET_LANG, live=True):
        super().__init__()
        self.source_path, self.src_lang, self.out_path = source_path, src_lang, out_path
        self.get_pos, self.model, self.host = get_pos, model, host
        self.block, self.ctx = block, ctx
        self.dst_lang, self.live = dst_lang, live      # live=False: tüm dosya baştan sona çevrilir
        self._stop = threading.Event()
        key = hashlib.md5(out_path.encode("utf-8", "replace")).hexdigest()[:10]
        self.live_path = os.path.join(tempfile.gettempdir(), f"uhf_live_{key}.srt")

    def cancel(self):
        self._stop.set()

    def _pos(self):
        try:
            return float(self.get_pos() or 0.0)
        except Exception:
            return 0.0

    def _reflowed(self, cues, text_of):
        """Çeviri satırlarını (ayar açıksa) okunur uzunlukta satırlara/altyazılara böler."""
        cfg = load_config()
        if not cfg.get("auto_split", True):
            out = []
            for c in cues:
                t = text_of(c)
                if t is not None:
                    out.append({"start": c["start"], "end": c["end"], "text": t})
            return out
        try:
            ml = max(20, min(80, int(cfg.get("max_line") or REFLOW_MAX_LINE)))
        except (TypeError, ValueError):
            ml = REFLOW_MAX_LINE
        return reflow_cues(cues, text_of, self.dst_lang, ml)

    def _write_live(self, cues, result):
        tmp = self.live_path + ".tmp"
        write_srt(tmp, self._reflowed(cues, lambda c: result.get(c["n"])))
        _replace(tmp, self.live_path)

    def run(self):
        try:
            cues = parse_srt(self.source_path)
            if not cues:
                self.failed.emit("Kaynak altyazı boş.")
                return
            tr = Translator(cues, self.src_lang, self.dst_lang, self.model, self.host,
                            ctx=self.ctx, stop=self._stop)
            units, done = tr.units, set()
            last_emit = 0.0
            while True:
                if self._stop.is_set():
                    self.cancelled.emit()
                    return
                remaining = [i for i in range(len(units)) if i not in done]
                if not remaining:
                    break
                pos = self._pos() if self.live else 0.0
                start = next((i for i in remaining
                              if cues[units[i]["idx"][-1]]["end"] >= pos - 1.0), remaining[0])
                rs, end = set(remaining), start + 1
                while end < len(units) and end - start < self.block and end in rs:
                    end += 1
                tr.translate_range(start, end)
                done.update(range(start, end))
                self.progress.emit(len(tr.result), len(cues))
                if self.live and time.monotonic() - last_emit >= 3.0:
                    self._write_live(cues, tr.result)
                    self.live_updated.emit(self.live_path)
                    last_emit = time.monotonic()

            part = self.out_path + ".part"
            write_srt(part, self._reflowed(cues, lambda c: tr.result.get(c["n"], c["text"])))
            _replace(part, self.out_path)
            if self.live:
                self._write_live(cues, tr.result)
                self.live_updated.emit(self.live_path)
            self.finished_ok.emit(self.out_path)
        except Stopped:
            self.cancelled.emit()
        except (OllamaDown, ModelMissing) as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(f"Beklenmeyen hata: {e}")


def is_frozen():
    # PyInstaller sys.frozen ayarlar; Nuitka ise her modüle __compiled__ ekler
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def fw_import_error():
    """faster-whisper'ı GERÇEKTEN import etmeyi dener. Başarılıysa None, değilse
    gerçek hata metni (son zincir halkaları dahil) döner."""
    import traceback
    try:
        add_cuda_dll_dirs()
        import faster_whisper  # noqa: F401
        from faster_whisper import WhisperModel  # noqa: F401
        return None
    except BaseException as e:                      # ImportError, OSError (DLL), ...
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        lines = traceback.format_exception_only(type(e), e)
        cause = e.__cause__ or e.__context__
        while cause is not None and len(lines) < 4:
            lines += traceback.format_exception_only(type(cause), cause)
            cause = cause.__cause__ or cause.__context__
        return "".join(lines).strip()


def fw_missing_message(err=None):
    """faster-whisper yüklenemediğinde gösterilecek metin (asıl hata varsa onu da gösterir)."""
    detail = ("\n\nAsıl hata:\n" + err) if err else ""
    if is_frozen():
        return ("Programın ses tanıma bileşeni yüklenemedi; paket eksik ya da bozuk olabilir.\n"
                "Klasörün tamamını (özellikle _internal) kopyaladığınızdan emin olun. Sorun sürerse "
                "Microsoft Visual C++ Redistributable (x64) kurun." + detail)
    return ("faster-whisper yüklenemedi.\nKaynak koddan çalıştırıyorsanız: "
            "pip install faster-whisper" + detail)


def have_faster_whisper():
    import importlib.util
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ValueError, ImportError):
        return sys.modules.get("faster_whisper") is not None


def add_cuda_dll_dirs():
    """Windows: CUDA DLL'leri (cublas/cudnn) exe'nin yanına/'cuda' klasörüne ya da
    nvidia pip paketlerine konulmuşsa ctranslate2'nin bulabilmesi için arama yoluna ekle.
    Hiçbiri yoksa zararsızdır; GPU yoksa zaten işlemciye düşülür."""
    if sys.platform != "win32":
        return
    bases = []
    mp = getattr(sys, "_MEIPASS", None)
    if mp:
        bases.append(mp)
    bases.append(os.path.dirname(os.path.abspath(sys.executable if is_frozen() else __file__)))
    dirs = []
    for b in bases:
        dirs += [b, os.path.join(b, "cuda"), os.path.join(b, "_internal"),
                 os.path.join(b, "_internal", "cuda")]
        nv = os.path.join(b, "nvidia")
        if os.path.isdir(nv):                       # nvidia-cublas-cu12 / cudnn paketleri
            for n in os.listdir(nv):
                dirs.append(os.path.join(nv, n, "bin"))
    for d in dirs:
        if os.path.isdir(d):
            try:
                os.add_dll_directory(d)
            except Exception:
                pass
            if d not in os.environ.get("PATH", ""):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


def _se_roots():
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    base = os.path.join(appdata, "Subtitle Edit")
    return [os.path.join(base, "SpeechToText"), os.path.join(base, "Whisper")]


def find_xxl_exe(cfg=None):
    """Subtitle Edit'in indirdiği faster-whisper-xxl programını bulur (yoksa None)."""
    import shutil
    names = ["faster-whisper-xxl.exe", "faster-whisper-xxl"]
    cfg = cfg if cfg is not None else load_config()
    p = cfg.get("xxl_exe")
    if p and os.path.isfile(p):
        return p
    for root in _se_roots():
        for n in names:
            c = os.path.join(root, "Purfview-Faster-Whisper-XXL", n)
            if os.path.isfile(c):
                return c
    return shutil.which("faster-whisper-xxl")


def xxl_model_args(exe, model_path):
    """(model_dir, model_adı): faster-whisper-xxl 'faster-whisper-<ad>' klasörünü ister."""
    mp = model_path.rstrip("\\/")
    base = os.path.basename(mp)
    if base.startswith("faster-whisper-"):
        return os.path.dirname(mp), base[len("faster-whisper-"):]
    alt = os.path.join(os.path.dirname(exe), "_models", "faster-whisper-" + base)
    if os.path.isfile(os.path.join(alt, "model.bin")):
        return os.path.dirname(alt), base
    raise RuntimeError(
        f"'{base}' modeli faster-whisper-xxl'in beklediği klasör düzeninde değil.\n"
        "Araçlar > Model ayarları'ndan Subtitle Edit'ten gelen bir model "
        "(ör. 'Subtitle Edit: faster-whisper-large-v3') seçin.")


def cuda_available():
    add_cuda_dll_dirs()
    try:
        if sys.platform == "win32":
            # ekran kartı olsa da cuBLAS yoksa GPU ile tanıma çalışmaz
            import ctypes
            ctypes.WinDLL("cublas64_12.dll", winmode=0)
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def whisper_devices():
    """Sırayla denenecek (aygıt, hesap türü) listesi. Eski kartlar (GTX 10xx ve öncesi)
    float16 desteklemez; işlemciye düşmeden önce ekran kartında int8 denenir."""
    gpu = [("cuda", "float16"), ("cuda", "int8")] if cuda_available() else []
    return gpu + [("cpu", "int8")]


# ===================================================== karışık dilli videolar (parça bazlı dil tespiti)
def plan_chunks(speech, total, max_len=20.0, gap=0.4, pad=0.2):
    """VAD konuşma aralıkları [(bas, bit), ...] (sn) -> dil tespiti/tanıma için parçalar.
    Kısa sessizlikte birleştirir, max_len'i aşanları böler, kenarlara pad ekler."""
    pieces = []
    for a, b in speech:
        n = max(1, int((b - a) / max_len + 0.999))
        w = (b - a) / n
        pieces += [(a + i * w, a + (i + 1) * w) for i in range(n)]
    merged = []
    for a, b in pieces:
        if merged and a - merged[-1][1] <= gap and b - merged[-1][0] <= max_len:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(max(0.0, a - pad), min(total, b + pad), a, b) for a, b in merged if b - a > 0.15]


def _norm_probs(all_probs):
    out = {}
    for item in all_probs or []:
        try:
            k, v = (item if isinstance(item, (tuple, list)) else (item, all_probs[item]))
        except Exception:
            continue
        out[str(k).strip("<|>").lower()] = float(v)
    return out


def choose_languages(chunks, probs, min_share=0.07, min_secs=4.0, max_langs=3):
    """Parça başına dil seç. chunks: [(bas, bit, ...)], probs: [{dil: olasılık}].
    1) Videonun gerçekten konuşulan dillerini bul (süre payı) -> 'izinli' kümesi.
    2) Her parçada yalnızca izinli diller arasından en olasıyı seç (Galce/Latince gibi
       saçma tahminler elenir). 3) Kısa/emin olunmayan parçalarda önceki parçanın dilini koru.
    -> ([dil], {dil: süre_sn})"""
    dur = [c[3] - c[2] for c in chunks]
    votes = {}
    for d, pr in zip(dur, probs):
        if not pr:
            continue
        top = max(pr, key=pr.get)
        if pr[top] >= 0.5:
            votes[top] = votes.get(top, 0.0) + d
    total = sum(votes.values())
    if not total:
        return ["en"] * len(chunks), {}
    ranked = sorted(votes, key=votes.get, reverse=True)
    allowed = [l for l in ranked if votes[l] >= min_secs and votes[l] / total >= min_share][:max_langs]
    if not allowed:
        allowed = ranked[:1]
    langs, prev = [], allowed[0]
    for d, pr in zip(dur, probs):
        sub = {l: pr.get(l, 0.0) for l in allowed}
        s = sum(sub.values())
        if s <= 0:
            langs.append(prev)
            continue
        best = max(sub, key=sub.get)
        conf = sub[best] / s
        if best != prev and ((d < 1.2 and conf < 0.75) or conf < 0.55):
            best = prev                      # emin değil: dil sürekliliğini koru
        langs.append(best)
        prev = best
    secs = {}
    for d, l in zip(dur, langs):
        secs[l] = secs.get(l, 0.0) + d
    return langs, secs


def keep_chunk(pr, lang, dur):
    """Seçilen dil modunda: bu parça seçilen dilde mi? pr: {dil: olasılık}.
    Seçilen dil en olasıysa ya da yeterince olasıysa tutulur; yoksa parça boş bırakılır."""
    if not pr:
        return False
    p = pr.get(lang, 0.0)
    top = max(pr, key=pr.get)
    if top == lang:
        return True
    return p >= (0.40 if dur < 1.0 else 0.30)


# ===================================================== forced altyazı (normal altyazıdan türetme)
FORCED_TAG = "forced"


def _merge(wins, gap):
    out = []
    for w in sorted(wins):
        if out and w[0] - out[-1][1] <= gap:
            out[-1] = (out[-1][0], max(out[-1][1], w[1]))
        else:
            out.append((w[0], w[1]))
    return out


def main_windows(chunks, probs, main=None, min_main=0.4, short=1.5, sure=0.85,
                 support_win=8.0, min_support=0.0, bridge_gap=3.0):
    """Parça başına dil olasılıklarından ana dil (dublajlı izde Türkçe) ve yabancı konuşma
    aralıklarını çıkarır.  chunks: [(bas_pad, bit_pad, bas, bit)], probs: [{dil: olasılık}].
    1) Ana dil olasılığı düşük parçalar 'yabancı' adayıdır; kısa ve kararsızlar ana dil sayılır.
    2) (İsteğe bağlı, min_support > 0) Yalnız başına duran zayıf yabancı parçalar elenir:
       çevresinde (±support_win sn) yeterli yabancı konuşma yoksa ana dil sayılır.
       Varsayılan kapalıdır: yanlışlıkla fazla satır, eksik satırdan iyidir.
    3) İki yabancı parça arasına sıkışmış kısa, kararsız 'ana dil' parçaları yabancı sayılır.
    -> (ana_dil, [(bas, bit)] ana dil, {dil: süre_sn}, [(bas, bit, dil)] yabancı)"""
    secs = {}
    for c, pr in zip(chunks, probs):
        if not pr:
            continue
        top = max(pr, key=pr.get)
        if pr[top] >= 0.5:
            secs[top] = secs.get(top, 0.0) + (c[3] - c[2])
    if not main:
        main = max(secs, key=secs.get) if secs else None
    if main is None:
        return None, [], secs, []
    n = len(chunks)
    dur = [c[3] - c[2] for c in chunks]
    top = [max(pr, key=pr.get) if pr else None for pr in probs]
    pm = [pr.get(main, 0.0) if pr else 0.0 for pr in probs]
    fo = [top[i] is not None and not (top[i] == main or pm[i] >= min_main
          or (dur[i] < short and pm[i] >= 0.15 and probs[i][top[i]] < sure)) for i in range(n)]
    # 2) destek: çevredeki başka yabancı parçaların toplam süresi
    base = fo[:]
    for i in range(n):
        if not base[i]:
            continue
        strong = dur[i] >= 3.0 and pm[i] < 0.05
        sup, j = 0.0, i - 1
        while j >= 0 and chunks[i][2] - chunks[j][3] <= support_win:
            sup += dur[j] if base[j] else 0.0
            j -= 1
        j = i + 1
        while j < n and chunks[j][2] - chunks[i][3] <= support_win:
            sup += dur[j] if base[j] else 0.0
            j += 1
        if not strong and sup < min_support:
            fo[i] = False
    # 3) iki yabancı parça arasındaki kısa kararsız parçalar
    for i in range(1, n - 1):
        if (not fo[i] and fo[i - 1] and fo[i + 1] and dur[i] < 2.5 and pm[i] < 0.9
                and chunks[i][2] - chunks[i - 1][3] <= bridge_gap
                and chunks[i + 1][2] - chunks[i][3] <= bridge_gap):
            fo[i] = True
    wins, foreign = [], []
    for i in range(n):
        c = chunks[i]
        if fo[i]:
            foreign.append((c[2], c[3], top[i]))
        elif top[i] is not None:
            wins.append((c[2], c[3]))
    return main, _merge(wins, 0.3), secs, foreign


def classify_cues(cues, main_wins, foreign, min_foreign=0.25, drop_main=0.4, join=1.5):
    """Her altyazı satırı için ses analizine bakar -> (tut, belirsiz, at).
    at       : satırın en az drop_main'ı ana dil (Türkçe) konuşmayla örtüşüyor
    tut      : satırın en az min_foreign'ı yabancı konuşmayla örtüşüyor
    belirsiz : geri kalan her şey: hiç konuşma tespit edilmeyen yerler (gürültülü sahnelerde
               konuşma tespiti Türkçe dublajı da kaçırır) ve ekrandaki yazıların çevirileri
               ('BERLİN', 'KAHİRE, MISIR': dublajda çevrilmez, forced'a girer). Bunlara
               satırın kendi sesine bakılarak karar verilir (bkz. unknown_keep)."""
    fw = _merge([(a, b) for a, b, _ in foreign], join)

    def cov(c, ws):
        ov = 0.0
        for a, b in ws:
            if b <= c["start"]:
                continue
            if a >= c["end"]:
                break
            ov += min(c["end"], b) - max(c["start"], a)
        return ov / (c["end"] - c["start"])

    keep, unknown, drop = [], [], []
    for c in cues:
        if c["end"] - c["start"] <= 0:
            continue
        t, f = cov(c, main_wins), cov(c, fw)
        if t >= drop_main and t > f:
            drop.append(c)
        elif f >= min_foreign and f >= t:
            keep.append(c)
        else:
            unknown.append(c)
    return keep, unknown, drop


def unknown_keep(pr, main, drop_main=0.5):
    """Satırın kendi sesinden ölçülen dil olasılıkları -> satır tutulsun mu? Ana dil belirgin
    biçimde baskınsa (olasılığı >= drop_main, ya da en olası dil ve >= 0.3) Türkçe dublaj
    sayılıp atılır. Müzik/sessizlik/ekran yazısı gibi emin olunamayan durumlarda ve ölçüm
    yoksa satır TUTULUR (eksik forced, fazla forced'dan kötüdür)."""
    if not pr:
        return True
    pm = pr.get(main, 0.0)
    top = max(pr, key=pr.get)
    return not (pm >= drop_main or (top == main and pm >= 0.3))


def cue_window(c, total, pad=0.2, min_len=0.8, max_len=20.0):
    """Satırın ses aralığı (sn): kenarlara pad eklenir, çok kısaysa genişletilir."""
    a, b = c["start"] - pad, c["end"] + pad
    if b - a < min_len:
        mid = (a + b) / 2.0
        a, b = mid - min_len / 2.0, mid + min_len / 2.0
    b = min(b, a + max_len)
    return max(0.0, a), min(total, b)


def forced_path(user_srt):
    """film.tr.srt -> film.tr.forced.srt  (Plex/Jellyfin/Kodi de bu adı forced olarak tanır).
    film.tr.synced.srt -> film.tr.forced.srt"""
    stem = user_srt[:-4] if user_srt.lower().endswith(".srt") else user_srt
    if stem.endswith(".synced"):
        stem = stem[:-len(".synced")]
    if stem.endswith("." + FORCED_TAG):
        stem = stem[:-len(FORCED_TAG) - 1]
    return f"{stem}.{FORCED_TAG}.srt"



class TranscribeWorker(QThread):
    """Filmin sesini faster-whisper ile altyazıya çevirir -> film.ai.<dil>.srt
    (model_path: yerel CTranslate2 model klasörü; indirme 📦 penceresinde yapılır)."""
    progress = pyqtSignal(int, str)          # yüzde (-1 = belirsiz), durum metni
    finished_ok = pyqtSignal(str, str)       # srt yolu, dil
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, video, ff_index=None, model_path=None, model_label="", ffmpeg="ffmpeg",
                 no_window=0, language=None):
        super().__init__()
        self.video, self.ff_index = video, ff_index
        self.model_path, self.model_label = model_path, model_label or "model"
        self.ffmpeg, self.no_window, self.language = ffmpeg, no_window, language
        self._stop = threading.Event()

    def cancel(self):
        self._stop.set()

    # -- ffmpeg: seçili ses izi -> 16 kHz mono wav
    def _extract(self, wav):
        cmd = [self.ffmpeg, "-y", "-v", "error", "-i", self.video, "-map",
               f"0:{self.ff_index}" if self.ff_index is not None else "0:a:0",
               "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             creationflags=self.no_window)
        while p.poll() is None:
            if self._stop.is_set():
                p.terminate()
                p.wait()
                raise Stopped()
            time.sleep(0.2)
        if p.returncode != 0:
            err = p.stderr.read().decode(errors="replace")[:300]
            raise RuntimeError("Ses çıkarılamadı: " + err)

    def run(self):
        wav = None
        part = None
        try:
            existing = find_sources(self.video)
            if existing:                                   # zaten var: tekrar üretme
                lang, path = existing[0]
                self.finished_ok.emit(path, lang)
                return
            if not self.model_path or not os.path.isdir(self.model_path):
                self.failed.emit("Whisper modeli bulunamadı. Araçlar > Model ayarları'ndan indirin.")
                return
            # 1) Python içi faster-whisper; 2) olmazsa Subtitle Edit'in faster-whisper-xxl programı
            WhisperModel, xxl = None, None
            fw_err = fw_import_error()
            if fw_err is None:
                from faster_whisper import WhisperModel
            else:
                xxl = find_xxl_exe()
                if not xxl:
                    self.failed.emit(fw_missing_message(fw_err))
                    return

            self.progress.emit(-1, "Ses çıkarılıyor…")
            fd, wav = tempfile.mkstemp(suffix=".wav", prefix="uhf_asr_")
            os.close(fd)
            self._extract(wav)

            segs, lang, last_err = None, None, None
            if xxl:
                try:
                    segs, lang = self._transcribe_xxl(xxl, wav)
                except Stopped:
                    raise
                except Exception as e:
                    last_err = e
            else:
                # Tanıma (CUDA yoksa/başarısızsa işlemciye düşer)
                devices = whisper_devices()
                for dev, ctype in devices:
                    try:
                        segs, lang = self._transcribe(WhisperModel, wav, dev, ctype)
                        break
                    except Stopped:
                        raise
                    except Exception as e:
                        last_err = e
                        if (dev, ctype) == ("cuda", "int8"):
                            self.progress.emit(-1, f"GPU kullanılamadı ({e}), işlemci ile devam ediliyor…")
            if segs is None:
                self.failed.emit(f"Ses tanıma başarısız: {last_err}")
                return

            cues = segments_to_cues(filter_segments(segs))
            if not cues:
                self.failed.emit(f"Seçilen dilde ({lang_label(self.language)}) konuşma bulunamadı." if self.language else "Seste konuşma bulunamadı.")
                return
            out = final_path(self.video, lang)
            part = out + ".part"
            write_srt(part, cues)
            _replace(part, out)
            part = None
            self.finished_ok.emit(out, lang)
        except Stopped:
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(f"Beklenmeyen hata: {e}")
        finally:
            for p in (wav, part):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def _transcribe_xxl(self, exe, wav):
        """Subtitle Edit'in kullandığı bağımsız faster-whisper-xxl programı ile tanıma.
        Python/faster-whisper kurulumu gerekmez. -> (segmentler, dil)"""
        import queue
        import wave
        parent, name = xxl_model_args(exe, self.model_path)
        try:
            with wave.open(wav, "rb") as w:
                total = w.getnframes() / float(w.getframerate() or 16000)
        except Exception:
            total = 0.0
        outdir = tempfile.mkdtemp(prefix="uhf_xxl_")
        cmd = [exe, "--model", name, "--model_dir", parent, "--output_format", "srt",
               "--output_dir", outdir, "--beep_off"]
        if self.language:
            cmd += ["--language", self.language]
        cmd.append(wav)
        lang, tail = self.language, []
        proc = None
        try:
            proc = subprocess.Popen(cmd, cwd=os.path.dirname(exe), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, creationflags=self.no_window)
            q = queue.Queue()

            def reader():
                for raw in iter(proc.stdout.readline, b""):
                    q.put(raw.decode("utf-8", "replace").rstrip())
                q.put(None)
            threading.Thread(target=reader, daemon=True).start()

            seg_re = re.compile(r"^\[(?:(\d\d):)?(\d\d):(\d\d)[.,]\d+ --> (?:(\d\d):)?(\d\d):(\d\d)[.,](\d+)\]")
            pct_re = re.compile(r"^\s*(\d{1,3})%\s*\|")
            det_re = re.compile(r"[Dd]etected language '?([A-Za-z]{2,3})'?")
            label = f"Altyazı üretiliyor ({name}, faster-whisper-xxl)…"
            while True:
                if self._stop.is_set():
                    raise Stopped()
                try:
                    line = q.get(timeout=0.3)
                except queue.Empty:
                    continue
                if line is None:
                    break
                tail = (tail + [line])[-6:]
                m = det_re.search(line)
                if m and not self.language:
                    lang = m.group(1).lower()
                m = seg_re.match(line)
                if m and total:
                    end = (int(m.group(4) or 0) * 3600 + int(m.group(5)) * 60 + int(m.group(6)))
                    self.progress.emit(int(min(99, 100 * end / total)), label)
                    continue
                m = pct_re.match(line)
                if m:
                    self.progress.emit(min(99, int(m.group(1))), label)
            proc.wait()
            srts = glob.glob(os.path.join(outdir, "*.srt"))
            if not srts:
                raise RuntimeError("faster-whisper-xxl çıktı üretmedi:\n" + "\n".join(tail[-4:]))
            cues = parse_srt(srts[0])
            segs = [{"start": c["start"], "end": c["end"], "text": c["text"],
                     "no_speech_prob": 0.0, "avg_logprob": 0.0} for c in cues]
            return segs, (lang or "en")
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except Exception:
                    proc.kill()
            import shutil
            shutil.rmtree(outdir, ignore_errors=True)

    def _transcribe(self, WhisperModel, wav, device, ctype):
        model = WhisperModel(self.model_path, device=device, compute_type=ctype)
        try:
            if True:                         # parça bazlı dil tespiti (dil seçiliyse sadece o dil)
                try:
                    return self._transcribe_mixed(model, wav, device)
                except Stopped:
                    raise
                except (ImportError, AttributeError, TypeError) as e:   # eski faster-whisper API'si
                    self.progress.emit(-1, f"Karışık dil modu kullanılamadı ({e}); tek dil ile devam…")
            return self._transcribe_single(model, wav, device)
        finally:
            del model                      # GPU belleği çeviri modeli için boşalsın
            import gc
            gc.collect()

    def _transcribe_mixed(self, model, wav, device):
        """Konuşmayı VAD ile parçalara böler, HER PARÇANIN dilini ayrı tespit eder ve parçayı
        o dilde (task=transcribe) tanır: Türkçe kısımlar Türkçe, İngilizce kısımlar orijinal
        İngilizce kalır; dil etiketi yanlış olduğu için oluşan istemsiz çeviri engellenir."""
        from faster_whisper import decode_audio
        from faster_whisper.vad import get_speech_timestamps
        try:
            from faster_whisper.vad import VadOptions
            vopt = VadOptions(min_silence_duration_ms=300, speech_pad_ms=120)
        except ImportError:
            vopt = None
        SR = 16000
        self.progress.emit(-1, "Ses analiz ediliyor (konuşma bölgeleri)…")
        audio = decode_audio(wav, sampling_rate=SR)
        total = len(audio) / float(SR)
        ts = get_speech_timestamps(audio, vopt) if vopt else get_speech_timestamps(audio)
        speech = [(t["start"] / SR, t["end"] / SR) for t in ts]
        chunks = plan_chunks(speech, total)
        if not chunks:
            return [], "en"

        # 1) her parçada dil olasılıkları
        probs = []
        for i, (a, b, _, _) in enumerate(chunks):
            if self._stop.is_set():
                raise Stopped()
            seg = audio[int(a * SR):int(b * SR)]
            _l, _p, allp = model.detect_language(seg)
            probs.append(_norm_probs(allp))
            self.progress.emit(int(25 * (i + 1) / len(chunks)), "Diller algılanıyor…")
        only = (self.language or "").lower() or None
        if only:                             # kullanıcı dil seçti: o dil dışındaki parçalar BOŞ kalır
            keep = [keep_chunk(pr, only, c[3] - c[2]) for pr, c in zip(probs, chunks)]
            langs = [only] * len(chunks)
            secs = {only: sum(c[3] - c[2] for c, k in zip(chunks, keep) if k)}
            self.skipped = sum(1 for k in keep if not k)
        else:
            keep = [True] * len(chunks)
            langs, secs = choose_languages(chunks, probs)

        # 2) her parçayı kendi dilinde, çevirmeden tanı
        segs = []
        for i, ((a, b, _, _), lang) in enumerate(zip(chunks, langs)):
            if self._stop.is_set():
                raise Stopped()
            if not keep[i]:
                self.progress.emit(25 + int(74 * (i + 1) / len(chunks)),
                                   f"Altyazı üretiliyor ({self.model_label}, dil: {only}, {device})…")
                continue
            seg = audio[int(a * SR):int(b * SR)]
            it, _info = model.transcribe(
                seg, language=lang, task="transcribe", vad_filter=False,
                condition_on_previous_text=False, beam_size=5 if device == "cuda" else 1)
            for s in it:
                segs.append({"start": a + s.start, "end": a + s.end, "text": s.text,
                             "no_speech_prob": getattr(s, "no_speech_prob", 0.0),
                             "avg_logprob": getattr(s, "avg_logprob", 0.0)})
            used = "+".join(sorted(secs, key=secs.get, reverse=True)) or lang
            self.progress.emit(25 + int(74 * (i + 1) / len(chunks)),
                               f"Altyazı üretiliyor ({self.model_label}, diller: {used}, {device})…")
        # Dosya etiketi: çeviri adımının kaynak olarak alabilmesi için hedef dil (tr) dışındaki
        # en baskın dil; yoksa en baskın dil.
        if only:
            return segs, only
        non_dst = [l for l in sorted(secs, key=secs.get, reverse=True) if l != TARGET_LANG]
        lang = non_dst[0] if non_dst else (max(secs, key=secs.get) if secs else "en")
        return segs, lang

    def _transcribe_single(self, model, wav, device):
        seg_iter, info = model.transcribe(
            wav, language=self.language, task="transcribe", vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False, beam_size=5 if device == "cuda" else 1)
        lang = info.language
        total = info.duration or 0.0
        segs = []
        for s in seg_iter:
            if self._stop.is_set():
                raise Stopped()
            segs.append({"start": s.start, "end": s.end, "text": s.text,
                         "no_speech_prob": getattr(s, "no_speech_prob", 0.0),
                         "avg_logprob": getattr(s, "avg_logprob", 0.0)})
            pct = int(min(99, 100 * s.end / total)) if total else -1
            self.progress.emit(pct, f"Altyazı üretiliyor ({self.model_label}, dil: {lang}, {device})…")
        return segs, lang


class ForcedWorker(TranscribeWorker):
    """Normal bir altyazıyı FORCED altyazıya çevirir (-> <altyazı>.forced.srt).
    1) Sesteki konuşma parçalarının dili tespit edilir (yazıya dökülmez); ana dil Türkçe
       konuşmayla örtüşen satırlar atılır, yabancı konuşmayla örtüşenler tutulur.
    2) Hiç konuşma tespit edilmeyen yerlerdeki satırlar için (gürültülü sahneler) satırın
       KENDİ zaman aralığındaki sesin dili ayrıca ölçülür; Türkçe değilse ya da emin
       olunamıyorsa satır tutulur.
    Altyazı filmle senkron olmalıdır (gerekirse önce 'Altyazı senk.')."""
    finished_ok = pyqtSignal(str, dict)      # forced srt yolu, rapor
    SR = 16000

    def __init__(self, video, user_srt, out_path, ff_index=None, model_path=None, model_label="",
                 ffmpeg="ffmpeg", no_window=0, main_lang=None, min_foreign=0.25, min_support=0.0,
                 drop_main=0.5):
        super().__init__(video, ff_index, model_path, model_label, ffmpeg, no_window, None)
        self.user_srt, self.out_path, self.main_lang = user_srt, out_path, (main_lang or None)
        self.min_foreign, self.min_support, self.drop_main = min_foreign, min_support, drop_main
        self._wav = self._audio = None
        self._cache = {}

    # ---- önbellek: dil analizi pahalı, sonuç videonun yanına kaydedilir (v2 dosyaları da okunur)
    def _cache_path(self):
        return _base(self.video) + ".langmap.json"

    def _cache_load(self):
        try:
            with open(self._cache_path(), encoding="utf-8") as f:
                d = json.load(f)
            if d.get("v") in (2, 3) and d.get("idx") == self.ff_index \
                    and d.get("size") == os.path.getsize(self.video):
                d.setdefault("cue_probs", {})
                return d
        except Exception:
            pass
        return {}

    def _cache_save(self):
        try:
            c = self._cache
            slim = lambda p: dict(sorted(p.items(), key=lambda kv: -kv[1])[:6])   # noqa: E731
            out = {"v": 3, "idx": self.ff_index, "size": os.path.getsize(self.video),
                   "chunks": c.get("chunks", []), "probs": [slim(p) for p in c.get("probs", [])],
                   "cue_probs": {k: slim(v) for k, v in c.get("cue_probs", {}).items()}}
            with open(self._cache_path(), "w", encoding="utf-8") as f:
                json.dump(out, f)
        except Exception:
            pass

    def _audio_16k(self):
        if self._audio is None:
            from faster_whisper import decode_audio
            if self._wav is None:
                self.progress.emit(-1, "Ses çıkarılıyor…")
                fd, self._wav = tempfile.mkstemp(suffix=".wav", prefix="uhf_forced_")
                os.close(fd)
                self._extract(self._wav)
            self._audio = decode_audio(self._wav, sampling_rate=self.SR)
        return self._audio

    def run(self):
        part = None
        try:
            cues = parse_srt(self.user_srt)
            if not cues:
                self.failed.emit("Altyazı dosyasında satır bulunamadı.")
                return
            if not self.model_path or not os.path.isdir(self.model_path):
                self.failed.emit("Whisper modeli bulunamadı. Araçlar > Model ayarları'ndan indirin.")
                return
            fw_err = fw_import_error()
            if fw_err is not None:
                self.failed.emit("Forced altyazı, dil tespiti için Python'daki faster-whisper'ı "
                                 "kullanır (Subtitle Edit'in bağımsız motoru dil tespiti yapamaz).\n\n"
                                 + fw_missing_message(fw_err))
                return
            from faster_whisper import WhisperModel
            self._cache = self._cache_load()
            devices = whisper_devices()
            result, last_err = None, None
            for dev, ctype in devices:
                try:
                    result = self._analyze(WhisperModel, cues, dev, ctype)
                    break
                except Stopped:
                    raise
                except Exception as e:
                    last_err = e
                    if (dev, ctype) == ("cuda", "int8"):
                        self.progress.emit(-1, f"GPU kullanılamadı ({e}), işlemci ile devam ediliyor…")
            if result is None:
                self.failed.emit(f"Dil tespiti başarısız: {last_err}")
                return
            kept, rep = result
            if not kept:
                self.failed.emit(
                    f"Ana dil ({lang_label(rep.get('main'))}) dışında konuşma bulunamadı; "
                    "film tamamen dublajlı görünüyor, forced altyazı gerekmiyor olabilir.")
                return
            part = self.out_path + ".part"
            write_srt(part, kept)
            _replace(part, self.out_path)
            part = None
            self.finished_ok.emit(self.out_path, rep)
        except Stopped:
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(f"Beklenmeyen hata: {e}")
        finally:
            for p in (self._wav, part):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def _detect(self, model, audio, a, b):
        _l, _p, allp = model.detect_language(audio[int(a * self.SR):int(b * self.SR)])
        return _norm_probs(allp)

    def _analyze(self, WhisperModel, cues, device, ctype):
        SR = self.SR
        model = None
        try:
            c = self._cache
            # --- 1) konuşma parçaları ve dilleri (önbellekte yoksa)
            if not c.get("chunks"):
                model = WhisperModel(self.model_path, device=device, compute_type=ctype)
                from faster_whisper.vad import get_speech_timestamps
                try:
                    from faster_whisper.vad import VadOptions
                    vopt = VadOptions(min_silence_duration_ms=300, speech_pad_ms=120)
                except ImportError:
                    vopt = None
                self.progress.emit(-1, "Ses analiz ediliyor (konuşma bölgeleri)…")
                audio = self._audio_16k()
                total = len(audio) / float(SR)
                ts = get_speech_timestamps(audio, vopt) if vopt else get_speech_timestamps(audio)
                chunks = plan_chunks([(t["start"] / SR, t["end"] / SR) for t in ts], total,
                                     max_len=8.0, gap=0.2)
                probs = []
                for i, (a, b, _, _) in enumerate(chunks):
                    if self._stop.is_set():
                        raise Stopped()
                    probs.append(self._detect(model, audio, a, b))
                    self.progress.emit(int(60 * (i + 1) / max(1, len(chunks))),
                                       f"Diller algılanıyor ({self.model_label}, {device})…")
                c["chunks"], c["probs"] = [list(x) for x in chunks], probs
                self._cache_save()
            chunks = [tuple(x) for x in c["chunks"]]
            if not chunks:
                raise RuntimeError("Seste konuşma bulunamadı.")
            main, wins, secs, foreign = main_windows(chunks, c["probs"], main=self.main_lang,
                                                     min_support=self.min_support)
            keep, unknown, drop = classify_cues(cues, wins, foreign, min_foreign=self.min_foreign)

            # --- 2) konuşma tespit edilmeyen satırlar: satırın kendi sesine bak
            cp = c.setdefault("cue_probs", {})
            key = lambda q: f"{q['start']:.2f}-{q['end']:.2f}"          # noqa: E731
            todo = [q for q in unknown if key(q) not in cp]
            if todo:
                if model is None:
                    model = WhisperModel(self.model_path, device=device, compute_type=ctype)
                audio = self._audio_16k()
                total = len(audio) / float(SR)
                for i, q in enumerate(todo):
                    if self._stop.is_set():
                        raise Stopped()
                    a, b = cue_window(q, total)
                    cp[key(q)] = self._detect(model, audio, a, b) if b - a > 0.2 else {}
                    self.progress.emit(60 + int(39 * (i + 1) / len(todo)),
                                       f"Konuşması tespit edilemeyen satırlar inceleniyor "
                                       f"({i + 1}/{len(todo)})…")
                self._cache_save()
            unk_keep = [q for q in unknown if unknown_keep(cp.get(key(q)), main, self.drop_main)]
            kept = sorted(keep + unk_keep, key=lambda q: q["start"])
            rep = {"main": main, "secs": secs, "windows": len(foreign),
                   "foreign_secs": sum(b - a for a, b, _ in foreign),
                   "foreign_langs": sorted({l for _, _, l in foreign}),
                   "kept": len(kept), "total": len(cues),
                   "unknown": len(unknown), "unknown_kept": len(unk_keep)}
            return kept, rep
        finally:
            del model                      # GPU belleği boşalsın
            import gc
            gc.collect()
