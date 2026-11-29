"""Python ve Subtitle Edit kurulu olmayan bilgisayarda çalışan UHF paketini üretir.

Windows'ta derle.bat bunu çağırır. Varsayılan derleyici Nuitka'dır.
Elle: python derle.py [--gpu|--no-gpu] [--model small|none] [--pyinstaller]
"""
import argparse
import glob
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(ROOT, "tools")              # bulunan/indirilen ikili dosyalar burada saklanır
APP = os.path.join(ROOT, "dist", "UHF")
NUITKA_OUT = os.path.join(ROOT, "out")
WIN = os.name == "nt"
EXT = ".exe" if WIN else ""
FFMPEG_URL = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
              "ffmpeg-master-latest-win64-gpl.zip")
MPV_PAGE = "https://github.com/shinchiro/mpv-winbuild-cmake/releases"
VC_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
VC_DLLS = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
           "vcruntime140.dll", "vcruntime140_1.dll")


def stop(msg):
    print("\nHATA: " + msg)
    sys.exit(1)


def step(msg):
    print("\n=== " + msg, flush=True)


def find_file(names, min_size=0):
    """Dosyayı proje klasöründe, eski derleme klasörlerinde ve PATH'te arar."""
    dirs = [TOOLS, ROOT, APP, os.path.join(APP, "_internal"),
            os.path.join(NUITKA_OUT, "video_studio_player.dist"), os.path.dirname(ROOT)]
    dirs += os.environ.get("PATH", "").split(os.pathsep)
    for d in dirs:
        for n in names:
            p = os.path.join(d, n)
            if d and os.path.isfile(p) and os.path.getsize(p) >= min_size:
                return p
    return None


def keep(path):
    """dist klasörü her derlemede silindiği için dosyanın bir kopyasını tools/'ta tut."""
    os.makedirs(TOOLS, exist_ok=True)
    target = os.path.join(TOOLS, os.path.basename(path))
    if os.path.abspath(path) != os.path.abspath(target):
        shutil.copy2(path, target)
    return target


def get_libmpv():
    if not WIN:
        return None
    p = find_file(["libmpv-2.dll", "mpv-2.dll"])
    if not p:
        stop("libmpv-2.dll bulunamadı.\nProgramı şu an çalıştırdığın klasördeki libmpv-2.dll'i "
             f"bu klasöre kopyala:\n  {ROOT}\n(ya da {MPV_PAGE} adresinden 'mpv-dev-x86_64' "
             "arşivini indirip içindeki dll'i kopyala), sonra derle.bat'ı yeniden çalıştır.")
    return keep(p)


def get_ffmpeg():
    names = ["ffmpeg" + EXT, "ffprobe" + EXT]
    # küçük dosyalar kısayol ya da DLL isteyen sürümdür; tek başına çalışan büyük sürüm gerekir
    min_size = 30 * 1024 * 1024 if WIN else 0
    found = [find_file([n], min_size) for n in names]
    if all(found):
        return [keep(p) for p in found]
    if not WIN:
        stop("ffmpeg/ffprobe bulunamadı.")
    step("ffmpeg indiriliyor (yaklaşık 200 MB, bir kez)")
    import requests
    os.makedirs(TOOLS, exist_ok=True)
    archive = os.path.join(TOOLS, "ffmpeg.zip")
    with requests.get(FFMPEG_URL, stream=True, timeout=(10, 120)) as r:
        r.raise_for_status()
        with open(archive, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    out = []
    with zipfile.ZipFile(archive) as z:
        for n in names:
            member = next(m for m in z.namelist() if m.endswith("/bin/" + n))
            target = os.path.join(TOOLS, n)
            with z.open(member) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    os.remove(archive)
    return out


def pyinstaller():
    sep = os.pathsep
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
           "--windowed", "--noupx", "--name", "UHF",
           "--icon", os.path.join(ROOT, "icon.ico"),
           "--add-data", os.path.join(ROOT, "icon.ico") + sep + ".",
           "--collect-data", "faster_whisper", "--collect-binaries", "ctranslate2",
           "--hidden-import", "engine_check"]
    for m in ("torch", "torchvision", "tensorflow", "sentence_transformers"):
        cmd += ["--exclude-module", m]
    cmd.append(os.path.join(ROOT, "video_studio_player.py"))
    subprocess.run(cmd, cwd=ROOT, check=True)


def nuitka():
    """Nuitka ile derler ve sonucu dist/UHF klasörüne taşır."""
    cmd = [sys.executable, "-m", "nuitka", "--standalone", "--assume-yes-for-downloads",
           "--enable-plugin=pyqt5", "--output-dir=" + NUITKA_OUT, "--output-filename=UHF" + EXT,
           "--include-data-files=" + os.path.join(ROOT, "icon.ico") + "=icon.ico",
           # ses tanıma motoru: bazıları yalnızca çalışırken yüklendiği için açıkça eklenir
           "--include-package=faster_whisper", "--include-package-data=faster_whisper",
           "--include-package=ctranslate2", "--include-package=av",
           "--include-module=engine_check"]
    # programın kullanmadığı ağır bölümler derlemeye girmesin
    cmd.append("--nofollow-import-to=torch,torchvision,tensorflow,transformers,"
               "sentence_transformers,onnxruntime.transformers,onnxruntime.quantization,"
               "onnxruntime.tools")
    if WIN:
        cmd += ["--windows-console-mode=disable",
                "--windows-icon-from-ico=" + os.path.join(ROOT, "icon.ico")]
    cmd.append(os.path.join(ROOT, "video_studio_player.py"))
    subprocess.run(cmd, cwd=ROOT, check=True)
    shutil.rmtree(APP, ignore_errors=True)
    if os.path.exists(APP):
        stop(f"{APP} silinemedi. UHF açıksa kapatıp tekrar derle.")
    shutil.move(os.path.join(NUITKA_OUT, "video_studio_player.dist"), APP)
    if WIN:                      # Nuitka paket klasörlerindeki DLL'leri kendiliğinden almayabilir
        import ctranslate2
        source = os.path.dirname(ctranslate2.__file__)
        target = os.path.join(APP, "ctranslate2")
        os.makedirs(target, exist_ok=True)
        for d in glob.glob(os.path.join(source, "*.dll")):
            shutil.copy2(d, target)


def copy_vc_runtime():
    """Sıfır bilgisayarda Visual C++ çalışma zamanı olmayabilir; ayrıca PyQt5 ile gelen eski
    msvcp140.dll ses tanıma kütüphanelerini çökertebilir. Bu bilgisayardaki güncel dosyaları
    pakete koyup eskilerin üzerine yazar."""
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    sources = {n: os.path.join(system32, n) for n in VC_DLLS}
    missing = [n for n, p in sources.items() if not os.path.isfile(p)]
    if missing:
        stop(f"Visual C++ çalışma zamanı eksik ({', '.join(missing)}). Kur: {VC_URL}")
    for folder, _dirs, files in os.walk(APP):
        for f in files:
            if f.lower() in sources:
                shutil.copy2(sources[f.lower()], os.path.join(folder, f))
    for folder in (APP, os.path.join(APP, "_internal")):   # _internal yalnız PyInstaller'da var
        if os.path.isdir(folder):
            for n, p in sources.items():
                shutil.copy2(p, os.path.join(folder, n))


def add_gpu():
    step("NVIDIA ekran kartı kütüphaneleri ekleniyor (büyük indirme)")
    subprocess.run([sys.executable, "-m", "pip", "install",
                    "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"], check=True)
    dlls = glob.glob(os.path.join(sysconfig.get_paths()["purelib"], "nvidia", "*", "bin", "*.dll"))
    if not dlls:
        stop("NVIDIA DLL dosyaları bulunamadı.")
    target = os.path.join(APP, "cuda")
    os.makedirs(target, exist_ok=True)
    for d in dlls:
        shutil.copy2(d, target)


def add_model(mid):
    step(f"Whisper modeli pakete ekleniyor: {mid}")
    data = os.path.join(TOOLS, "model-data")
    os.environ["UHF_DATA_DIR"] = data
    sys.path.insert(0, ROOT)
    import live_subtitle as live
    errors = []
    worker = live.WhisperDownloadWorker(mid)
    worker.progress.connect(lambda pct, txt: print(f"\r  %{pct}  {txt}      ", end="", flush=True))
    worker.failed.connect(errors.append)
    worker.run()                                    # aynı iş parçacığında, bitene kadar
    print()
    if errors:
        stop(errors[0])
    name = "faster-whisper-" + mid
    shutil.copytree(os.path.join(data, "whisper", name), os.path.join(APP, "models", name))


def selftest():
    """Paketi, bu bilgisayardaki Python/ayar/PATH'ten yalıtılmış olarak sınar."""
    step("Paket sınanıyor")
    with tempfile.TemporaryDirectory() as tmp:
        report = os.path.join(tmp, "rapor.txt")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "CUDA"))}
        env.pop("VIRTUAL_ENV", None)
        env.update(UHF_DATA_DIR=os.path.join(tmp, "veri"), APPDATA=os.path.join(tmp, "appdata"))
        if WIN:
            windir = os.environ.get("SystemRoot", r"C:\Windows")
            env["PATH"] = os.pathsep.join([os.path.join(windir, "System32"), windir])
        else:
            env["QT_QPA_PLATFORM"] = "offscreen"
        try:
            code = subprocess.run([os.path.join(APP, "UHF" + EXT), "--selftest", report],
                                  env=env, cwd=tmp, timeout=600).returncode
        except subprocess.TimeoutExpired:
            stop("Öz test zaman aşımına uğradı (bir hata penceresi açık kalmış olabilir).")
        if os.path.isfile(report):
            with open(report, encoding="utf-8") as f:
                text = f.read()
            print(text)
            shutil.copy2(report, os.path.join(ROOT, "dist", "oztest-raporu.txt"))
        if code != 0:
            stop(f"Paket öz testi geçemedi (kod {code}). Bu paketi dağıtma.")


def ask(question, default):
    if not sys.stdin.isatty():
        return default
    return input(f"{question} [{default}]: ").strip() or default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gpu", action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--model", help="pakete eklenecek model (ör. small) ya da none")
    ap.add_argument("--pyinstaller", action="store_true", help="Nuitka yerine PyInstaller")
    args = ap.parse_args()
    if args.model is None:
        print("Model pakete eklenirse hedef bilgisayarda indirme gerekmez.\n"
              "  none = ekleme (ilk kullanımda programdan indirilir)\n"
              "  small = 0,5 GB | large-v3-turbo = 1,6 GB | large-v3 = 3 GB")
        args.model = ask("Hangi model eklensin?", "none")
    if args.gpu is None:
        args.gpu = WIN and ask("NVIDIA ekran kartı desteği eklensin mi? (paket 1 GB'tan fazla "
                               "büyür) e/h", "h").lower().startswith("e")
    if args.model != "none":
        sys.path.insert(0, ROOT)
        import live_subtitle
        ids = [m["id"] for m in live_subtitle.WHISPER_MODELS]
        if args.model not in ids:
            stop(f"Bilinmeyen model '{args.model}'. Seçenekler: none, {', '.join(ids)}")

    libmpv = get_libmpv()
    ffmpeg_files = get_ffmpeg()
    if args.pyinstaller:
        step("PyInstaller ile derleniyor (birkaç dakika sürer)")
        pyinstaller()
    else:
        step("Nuitka ile derleniyor (ilk seferde 15-60 dakika sürebilir, pencereyi kapatma)")
        nuitka()
    for p in ffmpeg_files + ([libmpv] if libmpv else []):
        shutil.copy2(p, APP)
    if WIN:
        copy_vc_runtime()
    if args.gpu:
        add_gpu()
    if args.model != "none":
        add_model(args.model)
    selftest()
    step("Zip hazırlanıyor")
    archive = shutil.make_archive(os.path.join(ROOT, "dist", "UHF-tasinabilir"), "zip",
                                  os.path.dirname(APP), "UHF")
    print(f"\nBİTTİ.\nKlasör: {APP}\nZip:    {archive}\n"
          "Diğer bilgisayarda zip'i aç ve UHF.exe'yi çalıştır.")


if __name__ == "__main__":
    main()
