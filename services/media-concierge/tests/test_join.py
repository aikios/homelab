"""join tests: movies that come as several files. Real ffmpeg on tiny clips; Radarr faked.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_concierge import join, organize, storage
from media_concierge.config import CFG

SRT = "1\n00:00:01,000 --> 00:00:02,000\n{}\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dl = self.root / "dl"
        self.dl.mkdir()
        self.movies = self.root / "movies"
        self.movies.mkdir()

    def sized(self, lengths):
        """Fake videos: {name: (size, minutes)}."""
        out = []
        for name, (size, _) in lengths.items():
            (self.dl / name).write_bytes(b"x" * size)
            out.append(self.dl / name)
        p = mock.patch.object(join, "duration", side_effect=lambda v: lengths[v.name][1] * 60)
        p.start()
        self.addCleanup(p.stop)
        return out

    def names(self, vids, runtime):
        return [v.name for v in join.movie_files(vids, runtime)]


class WhichFiles(Base):
    def test_parts_that_add_up_are_the_film_in_order(self):
        v = self.sized({"OVA 3.mkv": (66, 37), "OVA 1.mkv": (57, 32), "OVA 2.mkv": (62, 31)})
        self.assertEqual(self.names(v, 90), ["OVA 1.mkv", "OVA 2.mkv", "OVA 3.mkv"])

    def test_small_extras_are_ignored(self):
        v = self.sized({"Film.mkv": (100, 90), "Making of.mkv": (20, 30)})
        self.assertEqual(self.names(v, 90), ["Film.mkv"])

    def test_long_bonus_beside_the_film(self):
        v = self.sized({"Film.mkv": (100, 90), "Making of.mkv": (60, 45)})
        self.assertEqual(self.names(v, 90), ["Film.mkv"])

    def test_separate_films_are_not_joined(self):
        v = self.sized({"Film 1.mkv": (100, 95), "Film 2.mkv": (90, 99), "Film 3.mkv": (95, 100)})
        with self.assertRaisesRegex(join.PartsError, "don't add up"):
            join.movie_files(v, 95)

    def test_unclear_order_or_runtime_asks(self):
        v = self.sized({"Alpha.mkv": (50, 45), "Beta.mkv": (50, 45)})
        with self.assertRaisesRegex(join.PartsError, "order"):
            join.movie_files(v, 90)
        with self.assertRaisesRegex(join.PartsError, "no known runtime"):
            join.movie_files(v, None)

    def test_a_missing_part_is_not_a_film(self):
        v = self.sized({"CD1.avi": (50, 40), "CD3.avi": (50, 40)})
        with self.assertRaises(join.PartsError):
            join.movie_files(v, 80)


class Import(Base):
    """Whole import with real clips: 3 + 3 + 4 s, a 'film' of 10 s."""

    def setUp(self):
        super().setUp()
        for target, attr, val in (
                (storage, "CFG", SimpleNamespace(
                    media_movies=str(self.movies), media_shows=str(self.root / "shows"),
                    server_name="main", second_name="", min_free_gb=0)),
                (join, "CFG", SimpleNamespace(ffmpeg=CFG.ffmpeg, ffprobe=CFG.ffprobe, min_free_gb=0))):
            p = mock.patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        radarr = mock.patch.object(organize, "Radarr")
        radarr.start().return_value.lookup.return_value = [
            {"title": "Film", "year": 2001, "tmdbId": 1, "runtime": 10 / 60}]
        self.addCleanup(radarr.stop)

    def clip(self, name, secs, size="160x120", extra_sub=False):
        srt = self.root / "s.srt"
        srt.write_text(SRT.format(name))
        subs = 2 if extra_sub else 1
        cmd = [CFG.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s={size}:d={secs}",
               "-f", "lavfi", "-i", f"sine=d={secs}"] + ["-i", str(srt)] * subs
        cmd += ["-map", "0", "-map", "1"]
        for n in range(subs):
            cmd += ["-map", str(2 + n)]
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt",
                "-metadata:s:a:0", "language=jpn", f"-metadata:s:s:{subs - 1}", "language=eng"]
        if extra_sub:  # part 1 has a forced track the others don't: indexes shift
            cmd += ["-metadata:s:s:0", "language=ger"]
        subprocess.run([*cmd, str(self.dl / name)], check=True, timeout=60)

    def test_joined_with_subs_in_the_right_place(self):
        self.clip("OVA 1.mkv", 3, extra_sub=True)
        self.clip("OVA 2.mkv", 3)
        self.clip("OVA 3.mkv", 4)
        res = organize.import_download(str(self.dl), "Film (2001)", "movie")
        out = self.movies / "Film (2001)" / "Film (2001).mkv"
        self.assertEqual(res["imported"], [str(out)])
        self.assertEqual([p.name for p in out.parent.iterdir()], [out.name])
        self.assertAlmostEqual(join.duration(out), 10, delta=0.5)
        streams = join.probe(out)["streams"]
        self.assertEqual([(s["codec_type"], s.get("tags", {}).get("language")) for s in streams][1:],
                         [("audio", "jpn"), ("subtitle", "eng")])
        srt = subprocess.run([CFG.ffmpeg, "-v", "error", "-i", str(out), "-f", "srt", "-"],
                             capture_output=True, text=True, check=True).stdout
        starts = [ln[:8] for ln in srt.splitlines() if "-->" in ln]
        self.assertEqual(starts, ["00:00:01", "00:00:04", "00:00:07"])
        self.assertEqual(len(list(self.dl.iterdir())), 3)  # originals kept
        note = organize.leftovers_note(res, "dl")
        self.assertIn("joined 3 parts", note)
        self.assertNotIn("NOT imported", note)

    def test_different_encodes_are_refused_and_nothing_moves(self):
        self.clip("OVA 1.mkv", 5)
        self.clip("OVA 2.mkv", 5, size="176x144")
        with self.assertRaisesRegex(join.PartsError, "encoded differently"):
            organize.import_download(str(self.dl), "Film (2001)", "movie")
        self.assertEqual(list(self.movies.iterdir()), [])
        self.assertEqual(len(list(self.dl.iterdir())), 2)

    def test_a_confirmed_identification_is_used_as_is(self):
        self.clip("OVA 1.mkv", 5)
        self.clip("OVA 2.mkv", 5)
        ident = organize.identify(str(self.dl), "Film (2001)", "movie")
        with mock.patch.object(organize, "identify", side_effect=AssertionError):
            res = organize.import_download(str(self.dl), ident=ident)
        self.assertEqual(res["joined"], ["OVA 1.mkv", "OVA 2.mkv"])

    def test_leftover_videos_are_reported(self):
        self.clip("Film.mkv", 10)
        (self.dl / "Making of.mkv").write_bytes(b"x")
        res = organize.import_download(str(self.dl), "Film (2001)", "movie")
        self.assertIn("NOT imported, still in dl: Making of.mkv", organize.leftovers_note(res, "dl"))


if __name__ == "__main__":
    unittest.main()
