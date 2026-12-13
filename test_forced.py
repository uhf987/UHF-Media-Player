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
    @staticmethod
    def scene():
        """Türkçe + 3 uzun Almanca parça (sahne) + yalnız duran kısa 'en' parçası."""
        chunks = [chunk(0, 5), chunk(5.1, 9), chunk(12, 14.5), chunk(15, 18), chunk(18.5, 21),
                  chunk(40, 41.1), chunk(60, 65)]
        probs = [{"tr": .95}, {"tr": .9}, {"de": .9, "tr": .05}, {"de": .95}, {"de": .9, "tr": .02},
                 {"en": .93, "tr": .01}, {"tr": .99}]
        return chunks, probs

    def test_scene_kept_isolated_dropped(self):
        main, wins, secs, foreign = L.main_windows(*self.scene(), min_support=3.0)
        self.assertEqual(main, "tr")
        self.assertEqual([(a, b) for a, b, _ in foreign], [(12, 14.5), (15, 18), (18.5, 21)])
        self.assertIn((0, 9), wins)
        self.assertIn((40, 41.1), wins)                  # yalnız duran kısa 'en' Türkçe sayıldı

    def test_short_unsure_counts_as_main(self):
        chunks = [chunk(0, 8), chunk(9, 9.9)]
        probs = [{"tr": .9}, {"en": .5, "tr": .3}]
        _, _, _, foreign = L.main_windows(chunks, probs)
        self.assertEqual(foreign, [])

    def test_explicit_main_language(self):
        chunks = [chunk(0, 5), chunk(6, 11), chunk(11.5, 16)]
        probs = [{"en": .9}, {"tr": .95}, {"tr": .9}]
        main, wins, _, foreign = L.main_windows(chunks, probs, main="en")
        self.assertEqual((main, wins), ("en", [(0, 5)]))
        self.assertEqual(len(foreign), 2)

    def test_bridge_short_unsure_between_foreign(self):
        chunks = [chunk(0, 4), chunk(4.2, 8), chunk(8.4, 9.4), chunk(9.8, 14)]
        probs = [{"de": .95}, {"de": .9}, {"tr": .6, "de": .3}, {"de": .9}]
        _, wins, _, foreign = L.main_windows(chunks, probs, main="tr")
        self.assertEqual(len(foreign), 4)

    def test_classify_cues(self):
        chunks, probs = self.scene()
        _, wins, _, foreign = L.main_windows(chunks, probs, min_support=3.0)
        cues = [{"start": 1, "end": 3, "text": "türkçe"},
                {"start": 12.1, "end": 14, "text": "almanca çeviri"},
                {"start": 14.9, "end": 17, "text": "almanca 2"},
                {"start": 30, "end": 32, "text": "konuşma tespit edilmedi"},
                {"start": 40, "end": 41, "text": "tek başına en"}]
        keep, unknown, drop = L.classify_cues(cues, wins, foreign)
        self.assertEqual([c["text"] for c in keep], ["almanca çeviri", "almanca 2"])
        self.assertEqual([c["text"] for c in unknown], ["konuşma tespit edilmedi"])
        self.assertEqual([c["text"] for c in drop], ["türkçe", "tek başına en"])

    def test_title_card_is_unknown_not_dropped(self):
        chunks, probs = self.scene()
        _, wins, _, foreign = L.main_windows(chunks, probs)
        card = {"start": 9.3, "end": 11.8, "text": "BERLİN"}       # konuşma yok, ekran yazısı
        keep, unknown, drop = L.classify_cues([card], wins, foreign)
        self.assertEqual([c["text"] for c in unknown], ["BERLİN"])

    def test_cue_spanning_pause_between_foreign(self):
        chunks, probs = self.scene()
        _, wins, _, foreign = L.main_windows(chunks, probs)
        keep, _, _ = L.classify_cues([{"start": 13, "end": 20, "text": "duraklı uzun satır"}], wins, foreign)
        self.assertEqual(len(keep), 1)

    def test_unknown_keep(self):
        self.assertFalse(L.unknown_keep({"tr": .9, "en": .05}, "tr"))        # Türkçe -> at
        self.assertFalse(L.unknown_keep({"en": .4, "tr": .38}, "tr", 0.35))  # eşik üstü -> at
        self.assertTrue(L.unknown_keep({"de": .8, "tr": .05}, "tr"))         # yabancı -> tut
        self.assertTrue(L.unknown_keep({"pt": .2, "en": .19, "tr": .1}, "tr"))  # emin değil -> tut
        self.assertTrue(L.unknown_keep({"tr": .2, "en": .1}, "tr"))          # müzik: düşük güven -> tut
        self.assertTrue(L.unknown_keep({}, "tr"))                            # ölçüm yok -> tut

    def test_cue_window(self):
        self.assertEqual(L.cue_window({"start": 10, "end": 12}, 100), (9.8, 12.2))
        a, b = L.cue_window({"start": 10, "end": 10.2}, 100)
        self.assertAlmostEqual(b - a, 0.8)
        self.assertEqual(L.cue_window({"start": 0, "end": 1}, 100)[0], 0.0)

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
