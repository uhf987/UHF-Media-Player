"""Çeviri sonrası otomatik satır bölme testleri.  Çalıştır:  python test_reflow.py"""
import os
import sys
import types
import unittest

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
try:
    import live_subtitle as L
except ImportError:                      # PyQt5/requests yoksa taklit et (yalnızca test için)
    qt = types.ModuleType("PyQt5.QtCore")
    qt.QThread = type("QThread", (), {})
    qt.pyqtSignal = lambda *a, **k: None
    sys.modules.update({"PyQt5": types.ModuleType("PyQt5"), "PyQt5.QtCore": qt,
                        "requests": types.ModuleType("requests")})
    import live_subtitle as L


def vis(t):
    return L._vlen(t)


class Reflow(unittest.TestCase):
    def test_user_example(self):
        r = L.reflow_cue(10, 14, "merhaba benim adım hulusi, istanbulda yaşıyorum.")
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["text"], "merhaba benim adım hulusi,\nistanbulda yaşıyorum.")

    def test_short_untouched(self):
        self.assertEqual(L.reflow_cue(0, 2, "Merhaba!")[0]["text"], "Merhaba!")

    def test_manual_break_kept(self):
        t = "Bu zaten güzel\nbölünmüş bir satır."
        self.assertEqual(L.reflow_cue(0, 3, t)[0]["text"], t)

    def test_two_lines_limit(self):
        t = ("Dün akşam eve geldiğimde kapının açık olduğunu fark ettim ve içeri girmeden önce "
             "komşuyu çağırmaya karar verdim, çünkü içeride birinin olabileceğinden korkuyordum.")
        r = L.reflow_cue(0, 8, t)
        self.assertGreater(len(r), 1)
        for c in r:
            lines = c["text"].split("\n")
            self.assertLessEqual(len(lines), 2)
            self.assertTrue(all(vis(l) <= 42 for l in lines), c["text"])
        self.assertEqual(" ".join(c["text"].replace("\n", " ") for c in r), t)   # kelime kaybı yok
        self.assertAlmostEqual(r[0]["start"], 0)
        self.assertAlmostEqual(r[-1]["end"], 8)
        for a, b in zip(r, r[1:]):
            self.assertAlmostEqual(a["end"], b["start"])

    def test_prefers_sentence_end(self):
        t = ("Gitmek istemiyorum, bunu sana defalarca söyledim ama dinlemedin. "
             "Şimdi bırak beni, yalnız kalmak istiyorum artık, lütfen anla.")
        r = L.reflow_cue(0, 8, t)
        self.assertTrue(r[0]["text"].rstrip().endswith("dinlemedin."), r[0]["text"])

    def test_short_duration_no_tiny_pieces(self):
        t = "kelime " * 30
        r = L.reflow_cue(0, 1.2, t.strip())
        self.assertEqual(len(r), 1)

    def test_dialog(self):
        t = ("- Bugün işe gitmek zorunda değilsin, dinlenebilirsin istersen.\n"
             "- Hayır, gitmem lazım, patron beni bekliyor olacak.")
        r = L.reflow_cue(0, 6, t)
        for c in r:
            self.assertLessEqual(len(c["text"].split("\n")), 2)
        self.assertTrue(r[0]["text"].startswith("- "))
        self.assertTrue(any(c["text"].startswith("- Hayır") for c in r))

    def test_italic_balanced(self):
        t = "<i>" + "uzun bir cümle yazıyorum burada, " * 4 + "bitti.</i>"
        r = L.reflow_cue(0, 8, t)
        for c in r:
            self.assertEqual(c["text"].count("<i>"), c["text"].count("</i>"), c["text"])

    def test_cjk(self):
        t = "我今天早上去了市场买了很多新鲜的蔬菜和水果，然后回家做了午饭。"
        r = L.reflow_cues([{"start": 0, "end": 6, "text": t}], None, "zh")
        for c in r:
            self.assertTrue(all(len(l) <= 18 for l in c["text"].split("\n")))
        self.assertEqual("".join(c["text"].replace("\n", "") for c in r), t)

    def test_font_tags_untouched(self):
        t = '<font color="red">' + "x " * 60 + "</font>"
        self.assertEqual(L.reflow_cue(0, 5, t)[0]["text"], t)

    def test_cues_none_skipped(self):
        cues = [{"start": 0, "end": 1, "text": "a"}, {"start": 1, "end": 2, "text": "b"}]
        out = L.reflow_cues(cues, lambda c: None if c["text"] == "a" else "tamam")
        self.assertEqual([c["text"] for c in out], ["tamam"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
