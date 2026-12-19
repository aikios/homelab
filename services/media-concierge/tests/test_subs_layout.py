"""Subtitle sidecar layout: styled .ass (not default) + default SRT copy of it.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests

The ensure_compat / write_sidecar cases run the real ffmpeg (CFG.ffmpeg) and are
skipped where it isn't installed.
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from media_concierge import subs
from media_concierge.config import CFG

HAVE_FFMPEG = Path(CFG.ffmpeg).exists()


def house_ass() -> str:
    return ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
            "MarginV, Encoding\n" + subs._style_line() + "\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
            "Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:02.50,Default,,0,0,0,,Goddamn, it's hot.\n"
            "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,Two\\Nlines\n")


class LayoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.video = str(self.dir / "Better Luck Tomorrow (2002) - [1080p].mp4")
        Path(self.video).write_bytes(b"")

    def put(self, suffix: str, text: str) -> Path:
        f = Path(self.video).with_name(Path(self.video).stem + suffix)
        f.write_text(text)
        return f

    def test_names(self):
        self.assertTrue(str(subs.styled_sidecar(self.video)).endswith(".en.styled.ass"))
        self.assertTrue(str(subs.compat_sidecar(self.video)).endswith(".en.default.srt"))

    def test_srt_tidy_keeps_colour_and_italic_only(self):
        raw = ('1\n00:00:01,000 --> 00:00:02,000\n<font face="TeX Gyre Heros" size="54" '
               'color="#ffff00"><i>hi</i></font>\n\n2\n00:00:03,000 --> 00:00:04,000\n'
               '<font face="X" size="54">plain</font>\n')
        out = subs.ass_to_compat_srt(raw)
        self.assertIn('<font color="#ffff00"><i>hi</i></font>', out)
        self.assertIn("\nplain\n", out)
        self.assertNotIn("size=", out)
        self.assertNotIn("face=", out)

    def test_our_ass_finds_legacy_and_transcoder_names_in_order(self):
        eng = self.put(".eng.ass", house_ass())          # transcoder-extracted, our style
        self.put(".eng.release.ass", "[Script Info]\n")   # someone else's: not ours
        self.assertEqual(subs.our_ass_all(self.video), [eng])
        legacy = self.put(".en.default.ass", house_ass())
        self.assertEqual(subs.our_ass_all(self.video), [legacy, eng])

    def test_no_styled_ass_means_nothing_to_do(self):
        self.put(".en.srt", "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        self.assertEqual(subs.ensure_compat(self.video), [])

    @unittest.skipUnless(HAVE_FFMPEG, "needs jellyfin-ffmpeg")
    def test_ensure_compat_migrates_legacy_and_keeps_originals(self):
        orig = self.put(".en.srt", "1\n00:00:01,000 --> 00:00:02,000\noriginal\n")
        self.put(".en.default.ass", house_ass())
        self.put(".eng.ass", house_ass())
        done = subs.ensure_compat(self.video)
        self.assertTrue(done)
        names = sorted(f.name[len(Path(self.video).stem):] for f in self.dir.iterdir())
        self.assertEqual(names, [".en.default.srt", ".en.srt", ".en.styled.ass", ".mp4"])
        self.assertEqual(orig.read_text(), "1\n00:00:01,000 --> 00:00:02,000\noriginal\n")
        srt = subs.compat_sidecar(self.video).read_text()
        self.assertIn('<font color="#ffff00"><i>Goddamn, it\'s hot.</i></font>', srt)
        self.assertIn("00:00:01,000 --> 00:00:02,500", srt)
        self.assertEqual(subs.ensure_compat(self.video), [])  # idempotent

    @unittest.skipUnless(HAVE_FFMPEG, "needs jellyfin-ffmpeg")
    def test_restyled_ass_rewrites_a_stale_srt(self):
        ass = self.put(".en.styled.ass", house_ass())
        subs.ensure_compat(self.video)
        srt = subs.compat_sidecar(self.video)
        old = time.time() - 60
        os.utime(srt, (old, old))
        self.assertEqual(subs.ensure_compat(self.video), [f"wrote {srt.name}"])
        self.assertTrue(ass.exists())

    @unittest.skipUnless(HAVE_FFMPEG, "needs jellyfin-ffmpeg")
    def test_write_sidecar_replaces_legacy(self):
        self.put(".en.default.ass", house_ass())
        new = self.dir / "work.styled.ass"
        new.write_text(house_ass())
        out = subs.write_sidecar(self.video, str(new))
        self.assertEqual(out, str(subs.styled_sidecar(self.video)))
        self.assertFalse(subs.legacy_styled_sidecar(self.video).exists())
        self.assertTrue(subs.compat_sidecar(self.video).exists())
        self.assertFalse(list(self.dir.glob(".*.tmp")))

    def test_cleanup_online_keeps_the_synced_copy(self):
        raw = self.put(".en.srt", "x")
        synced = self.put(".en.synced.srt", "x")
        subs.cleanup_online(str(synced))
        self.assertFalse(raw.exists())
        self.assertTrue(synced.exists())
        subs.cleanup_online(str(raw.with_name(raw.name)))  # no re-timing: keep the download
        self.assertTrue(synced.exists())


if __name__ == "__main__":
    unittest.main()
