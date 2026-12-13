"""Forced altyazı mantığı testleri (Qt/Whisper gerekmez; sentetik veri).
Çalıştır:  python test_forced.py"""
import os
import sys
import types
import unittest

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)

try:                                    # PyQt5 yoksa yalnızca saf mantığı sınamak için taklit et
    import PyQt5.QtCore  # noqa: F401
except ImportError:
    qt = types.ModuleType("PyQt5")
    core = types.ModuleType("PyQt5.QtCore")
    core.QThread = type("QThread", (), {"__init__": lambda self, *a, **k: None})
    core.pyqtSignal = lambda *a, **k: None
    qt.QtCore = core
    sys.modules.update({"PyQt5": qt, "PyQt5.QtCore": core})
try:
    import requests  # noqa: F401
except ImportError:
    sys.modules["requests"] = types.ModuleType("requests")

import live_subtitle as L  # noqa: E402


def chunk(a, b):
    return (a - 0.2, b + 0.2, a, b)


class ForcedTests(unittest.TestCase):
    def test_main_windows_and_foreign(self):
        chunks = [chunk(0, 5), chunk(5.1, 9), chunk(12, 14), chunk(20, 25)]
        probs = [{"tr": .95}, {"tr": .9}, {"de": .9, "tr": .05}, {"tr": .8, "en": .1}]
        main, wins, secs, foreign = L.main_windows(chunks, probs)
        self.assertEqual(main, "tr")
        self.assertEqual(wins, [(0, 9), (20, 25)])        # bitişik Türkçe parçalar birleşti
        self.assertEqual(foreign, [(12, 14, "de")])

    def test_short_unsure_counts_as_main(self):
        chunks = [chunk(0, 8), chunk(9, 9.9), chunk(10, 11.5)]
        probs = [{"tr": .9}, {"en": .5, "tr": .3}, {"ru": .95, "tr": .01}]
        _, wins, _, foreign = L.main_windows(chunks, probs)
        self.assertEqual(foreign, [(10, 11.5, "ru")])     # kararsız kısa parça Türkçe sayıldı

    def test_explicit_main_language(self):
        chunks = [chunk(0, 5), chunk(6, 9)]
        probs = [{"en": .9}, {"tr": .9}]
        main, wins, _, foreign = L.main_windows(chunks, probs, main="en")
        self.assertEqual((main, wins, foreign), ("en", [(0, 5)], [(6, 9, "tr")]))

    def test_select_drops_main_language_cues(self):
        cues = [{"start": 1, "end": 3, "text": "türkçe"},
                {"start": 12.1, "end": 14, "text": "yabancı çeviri"},
                {"start": 21, "end": 23, "text": "türkçe 2"},
                {"start": 30, "end": 32, "text": "konuşma tespit edilmeyen"}]
        got = L.select_forced(cues, [(0, 9), (20, 25)])
        self.assertEqual([c["text"] for c in got], ["yabancı çeviri", "konuşma tespit edilmeyen"])

    def test_partial_overlap_threshold(self):
        cues = [{"start": 8, "end": 12, "text": "az örtüşen"}]      # 1/4 Türkçe -> kalır
        self.assertEqual(len(L.select_forced(cues, [(0, 9)])), 1)
        cues = [{"start": 6, "end": 10, "text": "çok örtüşen"}]     # 3/4 Türkçe -> silinir
        self.assertEqual(len(L.select_forced(cues, [(0, 9)])), 0)

    def test_forced_path(self):
        self.assertEqual(L.forced_path("a/film.tr.srt"), "a/film.tr.forced.srt")
        self.assertEqual(L.forced_path("film.tr.synced.srt"), "film.tr.forced.srt")
        self.assertEqual(L.forced_path("film.tr.forced.srt"), "film.tr.forced.srt")


class EncodingTests(unittest.TestCase):
    def _roundtrip(self, enc, bom=b""):
        import tempfile
        txt = "1\n00:00:01,000 --> 00:00:02,000\nYağmur çok şiddetli, ğüşıöç\n\n"
        f = tempfile.NamedTemporaryFile(suffix=".srt", delete=False)
        f.write(bom + txt.encode(enc))
        f.close()
        try:
            return L.parse_srt(f.name)[0]["text"]
        finally:
            os.remove(f.name)

    def test_encodings(self):
        want = "Yağmur çok şiddetli, ğüşıöç"
        self.assertEqual(self._roundtrip("utf-8"), want)
        self.assertEqual(self._roundtrip("utf-8", b"\xef\xbb\xbf"), want)
        self.assertEqual(self._roundtrip("cp1254"), want)
        self.assertEqual(self._roundtrip("utf-16"), want)


if __name__ == "__main__":
    unittest.main(verbosity=2)
