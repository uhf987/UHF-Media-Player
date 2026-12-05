"""Paket öz testi: "UHF.exe --selftest rapor.txt".

Altyazı üretmek için gereken her şeyin programın İÇİNDE olduğunu ve gerçekten
yüklendiğini sınar. Çıkış kodu 0 = tamam, 1 = eksik/bozuk bileşen var.
"""
import os
import subprocess
import tempfile
import traceback
import wave


def run(report_path, live, ffmpeg, ffprobe):
    frozen = live is not None and live.is_frozen()
    report_path = report_path or os.path.join(tempfile.gettempdir(), "uhf_selftest.txt")
    lines, failed = [], []

    def check(name, func, required=True):
        try:
            info = func()
            lines.append(f"[TAMAM] {name}" + (f": {info}" if info else ""))
        except BaseException:                       # DLL hataları dahil her şey
            lines.append(f"[{'HATA' if required else 'UYARI'}] {name}\n{traceback.format_exc()}")
            if required:
                failed.append(name)

    def tool(path):
        def f():
            if frozen and not os.path.isabs(path):
                raise RuntimeError("pakette yok (yalnızca sistem PATH'inde aranıyor)")
            subprocess.run([path, "-version"], check=True, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return path
        return f

    def engine():
        if live is None:
            raise RuntimeError("live_subtitle modülü yüklenemedi")
        err = live.fw_import_error()
        if err:
            raise RuntimeError(err)
        import ctranslate2
        return f"ctranslate2 {ctranslate2.__version__}, GPU: {'var' if live.cuda_available() else 'yok'}"

    def audio_and_vad():
        import numpy as np
        from faster_whisper import decode_audio
        from faster_whisper.vad import get_speech_timestamps
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\0\0" * 32000)
            audio = decode_audio(path, sampling_rate=16000)
            assert len(audio) == 32000 and audio.dtype == np.float32
            get_speech_timestamps(audio)
        finally:
            os.remove(path)

    def model():
        ready = [e for e in live.whisper_entries() if e["downloaded"]]
        if not ready:
            return "pakette model yok, ilk kullanımda programdan indirilecek"
        import numpy as np
        from faster_whisper import WhisperModel
        m = WhisperModel(ready[0]["path"], device="cpu", compute_type="int8")
        segments, _ = m.transcribe(np.zeros(16000, dtype=np.float32), language="en")
        list(segments)
        return ready[0]["label"] + " yüklendi ve çalıştı"

    check("ffmpeg", tool(ffmpeg))
    check("ffprobe", tool(ffprobe))
    check("Ses tanıma motoru (faster-whisper)", engine)
    check("Ses okuma ve konuşma algılama", audio_and_vad)
    check("Whisper modeli", model)
    check("Altyazı senkronlama", lambda: __import__("subtitle_sync") and None)
    check("Ses senkronlama", lambda: __import__("audio_sync") and None)
    check("Şarkı tanıma", lambda: __import__("shazamio") and None, required=False)

    lines.append("SONUÇ: " + ("BAŞARILI" if not failed else "BAŞARISIZ -> " + ", ".join(failed)))
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 1 if failed else 0
