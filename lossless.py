"""Kayıpsız kesim.

Video yeniden kodlanmadan yalnızca anahtar karelerden kesilebilir. Kareye tam
kesmek için ("akıllı kesim") parçanın ortası aynen kopyalanır, uçlarda anahtar
kareye kadar kalan birkaç kare yüksek kalitede yeniden kodlanır. Bu yöntem
8 bit, taramasız H.264 kaynaklarda uygulanır; diğerlerinde anahtar kareden
düz kopyalama yapılır.
"""
import json
import os
import shutil
import subprocess
import tempfile

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
PROFILES = {"Constrained Baseline": "baseline", "Baseline": "baseline",
            "Main": "main", "High": "high"}


class Cancelled(Exception):
    pass


class LosslessCut:
    def __init__(self, ffmpeg, ffprobe, src, dst, segments, video_index,
                 audio_index=None, progress=None):
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.src, self.dst = src, dst
        self.segments = segments
        self.video = video_index      # ffmpeg akış numarası
        self.audio = audio_index      # None = ses yok
        self.progress = progress or (lambda percent: None)
        self.proc = None
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()

    def _run(self, cmd):
        if self.cancelled:
            raise Cancelled()
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        out, err = self.proc.communicate()
        if self.cancelled:
            raise Cancelled()
        self.last_errors = err
        if self.proc.returncode:
            raise RuntimeError(err[-1500:])
        return out

    def _ff(self, *args):
        self._run([self.ffmpeg, "-v", "error", "-y", *args])

    def _probe(self, path, stream, entries):
        return json.loads(self._run(
            [self.ffprobe, "-v", "error", "-select_streams", str(stream),
             "-show_entries", entries, "-of", "json", path]))

    def run(self):
        """(kare_hassas_mı, fazladan_saniye, hatasız_mı) döndürür."""
        folder = tempfile.mkdtemp(prefix="uhf_kayipsiz_",
                                  dir=os.path.dirname(os.path.abspath(self.dst)))
        try:
            info = self._probe(
                self.src, self.video,
                "stream=codec_name,profile,level,pix_fmt,field_order,color_range,"
                "color_space,color_transfer,color_primaries:format=start_time")
            stream = info["streams"][0]
            origin = float(info.get("format", {}).get("start_time") or 0)
            packets = self._probe(self.src, self.video,
                                  "packet=pts_time,flags")["packets"]
            self.progress(10)
            if (stream.get("codec_name") == "h264"
                    and stream.get("profile") in PROFILES
                    and stream.get("pix_fmt") in ("yuv420p", "yuvj420p")
                    and stream.get("field_order", "progressive") in ("progressive", "unknown")
                    and all("pts_time" in p for p in packets)):
                try:
                    self._smart(folder, stream, origin, packets)
                    return True, 0.0, True
                except RuntimeError:
                    pass  # doğrulanamadı: düz kopyalamaya düş
            extra = self._copy(folder, origin, packets)
            return False, extra, self._plays_clean()
        except BaseException:
            if os.path.exists(self.dst):
                os.remove(self.dst)
            raise
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    # ---------------------------------------------------------- akıllı kesim
    def _smart(self, folder, stream, origin, packets):
        pts = [float(p["pts_time"]) for p in packets]      # çözme sırasında
        times = sorted(pts)
        count = len(times)
        times.append(times[-1] + (times[-1] - times[-2] if count > 1 else 0.04))
        index = {t: i for i, t in enumerate(times[:-1])}

        # Güvenli kesim noktası: kendisinden sonrakiler hep ileride, öncekiler
        # hep geride olan anahtar kare (açık GOP'lar elenir)
        later_min = [float("inf")] * (count + 1)
        for i in range(count - 1, -1, -1):
            later_min[i] = min(pts[i], later_min[i + 1])
        keys, earlier_max = [], float("-inf")
        for i, p in enumerate(packets):
            if "K" in p["flags"] and earlier_max < pts[i] <= later_min[i]:
                keys.append(index[pts[i]])
            earlier_max = max(earlier_max, pts[i])

        encode = ["-c:v", "libx264", "-preset", "medium", "-crf", "12",
                  "-pix_fmt", stream["pix_fmt"],
                  "-profile:v", PROFILES[stream["profile"]],
                  # kopyalanan bölümün SPS/PPS numaralarıyla çakışmasın
                  "-x264-params", "sps-id=3", "-fps_mode", "passthrough"]
        for key, flag in (("color_range", "-color_range"), ("color_space", "-colorspace"),
                          ("color_transfer", "-color_trc"),
                          ("color_primaries", "-color_primaries")):
            if stream.get(key) not in (None, "unknown"):
                encode += [flag, stream[key]]

        ranges, plan = [], []
        for start, end in self.segments:
            inside = [i for i in range(count)
                      if start - 0.002 <= times[i] - origin < end - 0.002]
            if not inside:
                continue
            first, stop = inside[0], inside[-1] + 1
            ranges.append((times[first] - origin, times[stop] - times[first]))
            k1 = next((k for k in keys if first <= k < stop), None)
            k2 = max((k for k in keys + [count] if k <= stop), default=None)
            if k1 is None or k2 <= k1:
                plan.append((first, stop, False))
            else:
                plan += [(a, b, copy) for a, b, copy in
                         ((first, k1, False), (k1, k2, True), (k2, stop, False)) if b > a]
        if not plan:
            raise RuntimeError("kare bulunamadı")

        lines = []
        for n, (a, b, copy) in enumerate(plan):
            name = f"p{n}.ts"
            # kopyada anahtar karenin hemen sonrasına, kodlamada hemen öncesine
            seek = times[a] - origin + (0.002 if copy else -0.002)
            self._ff("-ss", f"{max(0.0, seek):.6f}", "-i", self.src,
                     "-map", f"0:{self.video}", "-frames:v", str(b - a),
                     *(["-c:v", "copy", "-bsf:v", "h264_mp4toannexb,dump_extra=freq=keyframe"] if copy else encode),
                     "-f", "mpegts", os.path.join(folder, name))
            lines += [f"file {name}", f"duration {times[b] - times[a]:.6f}"]
            self.progress(10 + int(75 * (n + 1) / len(plan)))

        listing = os.path.join(folder, "list.txt")
        with open(listing, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self._mux(listing, ranges)

        written = len(self._probe(self.dst, "v:0", "packet=flags")["packets"])
        expected = sum(b - a for a, b, _ in plan)
        if written != expected:
            raise RuntimeError(f"kare sayısı tutmadı: {written} / {expected}")
        if not self._plays_clean():
            raise RuntimeError("çıktı hatasız çözülemedi")

    def _plays_clean(self):
        """Çıktının videosunu baştan sona çözer; hata varsa False."""
        self._ff("-i", self.dst, "-map", "0:v:0", "-fps_mode", "passthrough",
                 "-f", "null", "-")
        return not self.last_errors.strip()

    def _mux(self, listing, ranges):
        """Birleşen videoya, aynı aralıklardan alınan sesi ekler."""
        cmd = ["-f", "concat", "-safe", "0", "-i", listing]
        if self.audio is not None:
            for start, length in ranges:
                cmd += ["-ss", f"{start:.6f}", "-t", f"{length:.6f}", "-i", self.src]
        cmd += ["-map", "0:v:0"]
        if self.audio is not None and len(ranges) == 1:
            cmd += ["-map", f"1:{self.audio}", "-c:a", "copy"]
        elif self.audio is not None:
            # Birleşim yerlerinde kayma olmasın diye ses yeniden kodlanır
            pads = "".join(f"[{i + 1}:{self.audio}]" for i in range(len(ranges)))
            cmd += ["-filter_complex", f"{pads}concat=n={len(ranges)}:v=0:a=1[a]",
                    "-map", "[a]", "-c:a", "aac", "-b:a", "320k"]
        self._ff(*cmd, "-c:v", "copy", self.dst)

    # ------------------------------------------- yedek yol: düz kopyalama
    def _copy(self, folder, origin, packets):
        keys = sorted(float(p["pts_time"]) - origin for p in packets
                      if "K" in p["flags"] and "pts_time" in p)
        ext = os.path.splitext(self.dst)[1] or ".mkv"
        audio = [] if self.audio is None else ["-map", f"0:{self.audio}"]
        lines, extra = [], 0.0
        for n, (start, end) in enumerate(self.segments):
            key = max((k for k in keys if k <= start + 0.002), default=start)
            extra += max(0.0, start - key)
            name = f"c{n}{ext}"
            self._ff("-ss", f"{key + 0.002:.6f}", "-i", self.src, "-t", f"{end - key:.6f}",
                     "-map", f"0:{self.video}", *audio, "-c", "copy",
                     "-avoid_negative_ts", "make_zero", os.path.join(folder, name))
            lines.append(f"file {name}")
            self.progress(10 + int(80 * (n + 1) / len(self.segments)))
        listing = os.path.join(folder, "list.txt")
        with open(listing, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self._ff("-f", "concat", "-safe", "0", "-i", listing,
                 "-map", "0", "-c", "copy", self.dst)
        return extra
