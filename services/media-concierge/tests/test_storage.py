"""storage tests: which server a title goes to, with the disks and Jellyfin faked.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_concierge import disk, organize, storage, tools

GB = storage.GB


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for d in ("a/movies", "a/shows", "b/movies", "b/shows", "dl"):
            (self.root / d).mkdir(parents=True)
        r = str(self.root)
        self.free: dict[str, int | None] = {"main": 50 * GB, "big": 800 * GB}  # None = offline
        self.patch(storage, "CFG", SimpleNamespace(
            server_name="main", media_movies=r + "/a/movies", media_shows=r + "/a/shows",
            media_downloads=r + "/dl", min_free_gb=8,
            second_name="big", second_movies=r + "/b/movies", second_shows=r + "/b/shows"))
        self.patch(storage, "free_bytes", lambda loc: self.free[loc.name])
        # one temp dir is one filesystem: tell the "disks" apart by their folder
        self.patch(storage, "same_fs", lambda a, b: "/b/" not in a + "/" and "/b/" not in b + "/")
        self.jf_items = []
        self.patch(__import__("media_concierge.clients.jellyfin", fromlist=["x"]), "Jellyfin",
                   lambda: SimpleNamespace(items=lambda _k: self.jf_items))

    def patch(self, obj, name, new):
        p = mock.patch.object(obj, name, new)
        p.start()
        self.addCleanup(p.stop)


class Choose(Base):
    def test_this_host_until_the_floor(self):
        self.assertEqual(storage.choose("movie", 42 * GB).name, "main")
        self.assertEqual(storage.choose("movie", 43 * GB).name, "big")

    def test_named_server(self):
        self.assertEqual(storage.choose("movie", GB, "BIG").name, "big")
        with self.assertRaisesRegex(storage.StorageError, "no server called 'x'"):
            storage.choose("movie", GB, "x")

    def test_named_server_offline_is_refused_not_replaced(self):
        self.free["big"] = None
        with self.assertRaisesRegex(storage.Offline, "big is offline"):
            storage.choose("movie", GB, "big")

    def test_running_downloads_count_against_this_host(self):
        self.assertEqual(storage.choose("movie", 20 * GB, pending=30 * GB).name, "big")
        self.assertEqual(storage.choose("movie", 20 * GB, pending=20 * GB).name, "main")
        with self.assertRaisesRegex(storage.StorageError, "still downloading"):
            storage.check_download(1, pending=1 << 60)

    def test_offline_names_the_server_that_is_off(self):
        paths = [storage.CFG.media_movies + "/A/a.mkv", storage.CFG.second_shows + "/B/b.mkv"]
        self.assertIsNone(storage.offline(paths))
        self.free["big"] = None
        self.assertEqual(storage.offline(paths), storage.by_name("big"))
        self.assertIsNone(storage.offline(paths[:1]))

    def test_no_room_anywhere(self):
        self.free["big"] = None
        with self.assertRaisesRegex(storage.StorageError, "no room for 45.0 GB.*big is offline"):
            storage.choose("movie", 45 * GB)

    def test_file_already_on_this_disk_costs_nothing(self):
        src = str(self.root / "dl")
        self.assertEqual(storage.choose("movie", 45 * GB, src=src).name, "main")
        self.free = {"main": 5 * GB, "big": 800 * GB}   # under the floor: move it off
        self.assertEqual(storage.choose("movie", GB, src=src).name, "big")
        self.free["big"] = None                          # nowhere else: still filed
        self.assertEqual(storage.choose("movie", GB, src=src).name, "main")

    def test_location_of(self):
        self.assertEqual(storage.location_of(storage.CFG.second_movies + "/X/x.mkv"),
                         storage.by_name("big"))
        self.assertIsNone(storage.location_of("/elsewhere/x.mkv"))

    def test_probe_of_a_missing_mount_is_offline(self):
        loc = storage.Location("gone", str(self.root / "nope"), "")
        self.assertIsNone(storage.usage(loc))


class Import(Base):
    def setUp(self):
        super().setUp()
        film = {"title": "Heat", "year": 1995, "tmdbId": 1}
        self.patch(organize, "Radarr", lambda: SimpleNamespace(lookup=lambda _t: [film]))
        self.patch(organize, "Sonarr", lambda: SimpleNamespace(
            lookup=lambda _t: [{"title": "Show", "tvdbId": 9}]))
        self.src = self.root / "dl" / "Heat.1995"
        self.src.mkdir()
        (self.src / "Heat.1995.mkv").write_bytes(b"new")

    def movie(self, **kw):
        return organize.import_download(str(self.src), None, "movie", **kw)

    def test_named_server_gets_the_file(self):
        res = self.movie(server="big")
        dest = self.root / "b/movies/Heat (1995)/Heat (1995).mkv"
        self.assertEqual(res["imported"], [str(dest)])
        self.assertEqual(dest.read_bytes(), b"new")
        self.assertFalse(self.src.exists())

    def test_movie_on_the_other_server_is_a_duplicate(self):
        d = self.root / "b/movies/Heat (1995)"
        d.mkdir()
        (d / "Heat (1995).mp4").write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            self.movie()
        self.assertTrue((self.src / "Heat.1995.mkv").exists())

    def test_title_on_an_offline_server_is_refused(self):
        self.free["big"] = None
        self.jf_items = [{"Path": str(self.root / "b/movies/Heat (1995)/Heat (1995).mp4")}]
        with self.assertRaisesRegex(storage.StorageError, "is on big, which is offline"):
            self.movie()
        self.jf_items = []
        self.assertIn("/a/movies/", self.movie()["library_path"])

    def test_failed_copy_keeps_the_source_and_no_half_file(self):
        def dies(_src, dst):
            Path(dst).write_bytes(b"n")
            raise OSError("server went away")
        with mock.patch.object(organize.shutil, "copy2", dies), self.assertRaises(OSError):
            self.movie(server="big")
        self.assertEqual((self.src / "Heat.1995.mkv").read_bytes(), b"new")
        self.assertEqual([p for p in (self.root / "b").rglob("*") if p.is_file()], [])

    def pack(self):
        src = self.root / "dl" / "Show.S01"
        src.mkdir()
        for n in (1, 2):
            (src / f"Show.S01E0{n}.mkv").write_bytes(b"ep%d" % n)
        return src

    def test_pack_cut_short_is_picked_up_whole(self):
        src, real = self.pack(), organize.shutil.copy2

        def dies(s, d):
            if "E02" in str(s):
                raise OSError("server went away")
            return real(s, d)
        with mock.patch.object(organize.shutil, "copy2", dies), self.assertRaises(OSError):
            organize.import_download(str(src), None, "show", server="big")
        self.assertEqual(len(list(src.iterdir())), 2)       # nothing lost from the download
        res = organize.import_download(str(src), None, "show", server="big")
        self.assertEqual((res["count"], res["skipped"]), (2, []))
        self.assertFalse(src.exists())

    def test_new_season_follows_the_show(self):
        (self.root / "b/shows/Show/Season 01").mkdir(parents=True)
        src = self.root / "dl" / "Show.S02"
        src.mkdir()
        (src / "Show.S02E01.mkv").write_bytes(b"ep")
        res = organize.import_download(str(src), None, "show")
        self.assertEqual(res["library_path"], str(self.root / "b/shows/Show"))
        self.assertEqual(res["count"], 1)


class PickRoot(Base):
    def pick(self, size, server="", queue=(), **item):
        app = mock.Mock()
        app.queue.return_value = queue
        it = {"id": 1, "title": "Heat", "path": storage.CFG.media_movies + "/Heat (1995)", **item}
        self.patch(storage, "check_download", lambda *_: None)
        return tools._pick_root(app, "movie", it, size, server), app.set_root

    def test_repoints_only_when_the_server_changes(self):
        loc, set_root = self.pick(GB)
        self.assertEqual(loc.name, "main")
        set_root.assert_not_called()
        loc, set_root = self.pick(45 * GB)
        self.assertEqual(loc.name, "big")
        self.assertEqual(set_root.call_args.args[1], storage.CFG.second_movies)

    def test_title_with_files_stays(self):
        with self.assertRaisesRegex(storage.StorageError, "already has files on main"):
            self.pick(GB, "big", hasFile=True)
        with self.assertRaisesRegex(storage.StorageError, "no room"):
            self.pick(45 * GB, hasFile=True)

    def test_title_with_a_download_on_its_way_stays(self):
        with self.assertRaisesRegex(storage.StorageError, "already has files on main"):
            self.pick(GB, "big", queue=[{"movieId": 1}])

    def test_download_that_cannot_land_is_refused(self):
        with self.assertRaisesRegex(storage.StorageError, "downloads land on main first"):
            storage.check_download(1 << 60)


class Reclaim(Base):
    def test_only_titles_on_the_disk_being_freed(self):
        def t(name, server, fav=False):
            return disk.TitleSize("movie", name, 2000, "/x", 20 * GB, True, 0.0, "id", server, fav)
        self.patch(disk, "inventory_sizes", lambda: [
            t("fav", "main", True), t("on big", "big"), t("here", "main"), t("?", "")])
        plan = disk.reclaim_plan(60)
        self.assertEqual([p["title"] for p in plan["plan"]], ["here"])
        self.assertEqual([p["title"] for p in disk.reclaim_plan(810, "big")["plan"]], ["on big"])


if __name__ == "__main__":
    unittest.main()
