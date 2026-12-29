"""watched_cleanup tests: grace clock, TV-client rewatch signal, Radarr vs trash.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import tempfile
import unittest
from pathlib import Path

from media_concierge.removal import Remover
from media_concierge.storage import Location
from media_concierge.watched_cleanup import WatchedCleanup, candidates

DAY = 86400


def movie(iid, path, played=True, fav=False, pos=0, name=None):
    return {"Id": iid, "Name": name or iid, "Path": path,
            "UserData": {"Played": played, "IsFavorite": fav, "PlaybackPositionTicks": pos}}


class FakeJf:
    def __init__(self, movies, playing=()):
        self.movies, self.playing, self.refreshed = movies, set(playing), 0

    def movies_userdata(self):
        return self.movies

    def now_playing_ids(self):
        return self.playing

    def refresh(self):
        self.refreshed += 1

    def scanning(self):
        return False

    def items(self, kinds=()):
        return []

    def rebuild_card(self, kind):
        self.cards = [*getattr(self, "cards", []), kind]


class FakeRadarr:
    def __init__(self, movies=(), removes=True):
        self.movies, self.removes, self.deleted = list(movies), removes, []

    def list(self):
        return self.movies

    def delete(self, mid, delete_files=True):
        self.deleted.append(mid)
        m = next(m for m in self.movies if m["id"] == mid)
        if self.removes:
            for f in Path(m["path"]).iterdir():
                f.unlink()
            Path(m["path"]).rmdir()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "movies"
        self.root.mkdir()
        self.state = Path(self.tmp.name) / "state.json"
        self.trashed = []
        self.wc = WatchedCleanup(path=self.state, grace=3 * DAY)

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        return str(p)

    def run_at(self, t, jf, radarr=None, **kw):
        return self.wc.run(self.remover(jf, radarr, self.trashed.append), now=t, **kw)

    def remover(self, jf, radarr, trash):
        return Remover(jf, radarr or FakeRadarr(), None, trash=trash, sleep=lambda _: None,
                       locs=[Location("main", str(self.root), "")])


class CandidateTest(unittest.TestCase):
    def test_only_idle_unfavorited_played(self):
        ms = [movie("a", "/m/a.mkv"), movie("b", "/m/b.mkv", played=False),
              movie("c", "/m/c.mkv", fav=True), movie("d", "/m/d.mkv", pos=5),
              movie("e", "/m/e.mkv"), movie("f", None)]
        self.assertEqual(sorted(candidates(ms, {"e"}, "/m")), ["a"])

    def test_other_server_is_left_alone(self):
        ms = [movie("a", "/lib/A/a.mp4"), movie("b", "/second/B/b.mp4")]
        self.assertEqual(sorted(candidates(ms, set(), "/lib")), ["a"])


class GraceTest(Base):
    def test_deleted_only_after_grace_from_first_seen(self):
        p = self.file("A (2000)/A (2000).mkv")
        jf = FakeJf([movie("a", p)])
        self.assertIn("watched: a (deleting in 3 d)", self.run_at(0, jf))
        self.run_at(2.9 * DAY, jf)
        self.assertEqual(self.trashed, [])
        self.run_at(3 * DAY, jf)
        self.assertEqual(self.trashed, [str(self.root / "A (2000)")])
        self.assertEqual((jf.refreshed, jf.cards), (1, ["movie"]))

    def test_tv_rewatch_position_resets_the_clock(self):
        p = self.file("A/A.mkv")
        self.run_at(0, FakeJf([movie("a", p)]))
        lines = self.run_at(2 * DAY, FakeJf([movie("a", p, pos=10**9)]))
        self.assertIn("kept (no longer watched/idle): a", lines)
        self.run_at(4 * DAY, FakeJf([movie("a", p)]))   # finished again: new clock
        self.run_at(6 * DAY, FakeJf([movie("a", p)]))
        self.assertEqual(self.trashed, [])
        self.run_at(7 * DAY, FakeJf([movie("a", p)]))
        self.assertEqual(len(self.trashed), 1)

    def test_unmarked_or_favorited_is_kept(self):
        p = self.file("A/A.mkv")
        self.run_at(0, FakeJf([movie("a", p)]))
        self.run_at(1 * DAY, FakeJf([movie("a", p, fav=True)]))
        self.run_at(5 * DAY, FakeJf([movie("a", p, fav=True)]))
        self.assertEqual(self.trashed, [])

    def test_playing_on_a_stock_client_waits(self):
        p = self.file("A/A.mkv")
        self.run_at(0, FakeJf([movie("a", p)]))
        self.run_at(4 * DAY, FakeJf([movie("a", p)], playing={"a"}))
        self.assertEqual(self.trashed, [])

    def test_dry_run_changes_nothing(self):
        p = self.file("A/A.mkv")
        self.run_at(0, FakeJf([movie("a", p)]))
        before = self.state.read_text()
        lines = self.run_at(4 * DAY, FakeJf([movie("a", p)]), dry_run=True)
        self.assertTrue(lines[0].startswith("would delete: a"))
        self.assertEqual((self.trashed, self.state.read_text()), ([], before))


class DeleteTest(Base):
    def setUp(self):
        super().setUp()
        self.p = self.file("B (2001)/B (2001).mp4")
        self.file("B (2001)/B (2001).en.srt")
        self.radarr = FakeRadarr([{"id": 7, "path": str(self.root / "B (2001)")},
                                  {"id": 8, "path": str(self.root / "Other")}])
        self.run_at(0, FakeJf([movie("b", self.p)]))

    def test_radarr_movie_goes_through_radarr(self):
        lines = self.run_at(3 * DAY, FakeJf([movie("b", self.p)]), self.radarr)
        self.assertEqual(self.radarr.deleted, [7])
        self.assertEqual(self.trashed, [])
        self.assertEqual(lines[0], "deleted via Radarr: b")
        self.assertEqual(self.state.read_text().strip(), "{}")

    def test_file_radarr_left_behind_is_trashed(self):
        lines = self.run_at(3 * DAY, FakeJf([movie("b", self.p)]), FakeRadarr(
            self.radarr.movies, removes=False))
        self.assertEqual(self.trashed, [str(self.root / "B (2001)")])
        self.assertTrue(lines[0].startswith("trashed: b"))

    def test_failure_keeps_the_movie_queued(self):
        def boom(_):
            raise OSError("disk")
        lines = self.wc.run(self.remover(FakeJf([movie("b", self.p)]), None, boom),
                            now=3 * DAY)
        self.assertTrue(lines[0].startswith("FAILED b"))
        self.assertIn('"b"', self.state.read_text())


if __name__ == "__main__":
    unittest.main()
