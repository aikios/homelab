"""removal tests: choosing a title, arr vs trash, and Jellyfin being brought in line.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from media_concierge import storage
from media_concierge.removal import Remover, run, trash_targets
from media_concierge.storage import Location


class FakeArr:
    """Deletes like the real ones: answers at once, removes the folder a bit later."""
    def __init__(self, entries=()):
        self.entries: Any = [*entries]
        self.deleted, self.pending = [], []

    def list(self):
        return self.entries

    def delete(self, eid, delete_files=True):
        self.deleted.append((eid, delete_files))
        if delete_files:
            self.pending.append(next(e["path"] for e in self.entries if e["id"] == eid))

    def tick(self):
        while self.pending:
            shutil.rmtree(self.pending.pop())


class FakeJf:
    """A scan drops the titles whose path is gone, unless told to miss it `misses` times."""
    def __init__(self, items=(), misses=0):
        self.all, self.misses, self.scans, self.cards = list(items), misses, 0, []

    def items(self, kinds=("Movie", "Series")):
        return [i for i in self.all if i["Type"] in kinds]

    def refresh(self):
        self.scans += 1
        if self.scans > self.misses:
            # like the real one, it takes an empty library folder for an unavailable one
            self.all = [i for i in self.all if os.path.exists(i["Path"])
                        or not any(Path(i["Path"]).parent.iterdir())]

    def scanning(self):
        return False

    def rebuild_card(self, kind):
        self.cards.append(kind)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp, self.root, self.shows = tmp, Path(tmp.name) / "movies", Path(tmp.name) / "shows"
        self.root.mkdir()
        self.shows.mkdir()
        self.radarr, self.sonarr, self.trashed = FakeArr(), FakeArr(), []
        self.more: list[Location] = []

    def file(self, rel, root=None):
        p = (root or self.root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
        return str(p)

    def trash(self, path):
        self.trashed.append(path)
        shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)

    def remover(self, jf):
        def sleep(_):
            self.sonarr.tick()
            self.radarr.tick()
        return Remover(jf, self.radarr, self.sonarr, trash=self.trash, sleep=sleep,
                       locs=[Location("main", str(self.root), str(self.shows)), *self.more])

    def show(self, name="Mega-Jail", folder="Mega Jail", arr_title="Mega Jail"):
        self.file(f"{folder}/Season 01/e1.mkv", self.shows)
        path = str(self.shows / folder)
        if arr_title:
            self.sonarr.entries.append({"id": 5, "title": arr_title, "year": 2011, "path": path})
        return {"Id": "s", "Name": name, "Type": "Series", "Path": path, "ProductionYear": 2011}


class RunTest(Base):
    def test_scan_waits_for_the_arrs_background_delete(self):
        jf = FakeJf([self.show()])
        lines = run("mega jail", "show", remover=self.remover(jf))
        self.assertEqual(lines, ["deleted via Sonarr: Mega-Jail",
                                 "Jellyfin: gone from the library, card rebuilt"])
        self.assertEqual((jf.scans, jf.cards, self.trashed), (1, ["show"], []))

    def test_either_spelling_finds_it(self):
        rm = self.remover(FakeJf([self.show(arr_title="The Mega Jail")]))
        for t in ("Mega-Jail", "The Mega Jail", "mega jail (2011)"):
            self.assertEqual([(x.item_id, x.arr_id) for x in rm.find(t, "show")], [("s", 5)], t)

    def test_second_scan_when_the_first_misses_it(self):
        jf = FakeJf([self.show()], misses=1)
        run("Mega Jail", "show", remover=self.remover(jf))
        self.assertEqual((jf.scans, jf.cards), (2, ["show"]))

    def test_says_so_when_jellyfin_never_drops_it(self):
        jf = FakeJf([self.show()], misses=9)
        lines = run("Mega Jail", "show", remover=self.remover(jf))
        self.assertIn("STILL lists Mega-Jail", lines[1])
        self.assertEqual((jf.scans, jf.cards), (2, []))

    def test_show_sonarr_does_not_manage_is_trashed(self):
        jf = FakeJf([self.show(arr_title=None)])
        run("Mega Jail", "show", remover=self.remover(jf))
        self.assertEqual(self.trashed, [str(self.shows / "Mega Jail")])
        self.assertEqual(jf.items(), [])

    def test_arr_entry_without_a_file(self):
        self.radarr.entries.append({"id": 1, "title": "Soon", "year": 2027,
                                    "path": str(self.root / "Soon (2027)")})
        self.radarr.tick = self.radarr.pending.clear
        self.assertEqual(run("Soon", "movie", remover=self.remover(FakeJf()))[0],
                         "deleted via Radarr: Soon")

    def test_same_title_twice_removes_neither(self):
        jf = FakeJf([{"Id": y, "Name": "Dune", "Type": "Movie", "ProductionYear": y,
                      "Path": self.file(f"Dune ({y})/Dune.mkv")} for y in (1984, 2021)])
        rm = self.remover(jf)
        self.assertIn("nothing removed", run("Dune", "movie", remover=rm)[0])
        self.assertEqual((self.trashed, jf.scans), ([], 0))
        run("Dune (1984)", "movie", remover=rm)
        self.assertEqual(self.trashed, [str(self.root / "Dune (1984)")])

    def test_unknown_title_and_dry_run_touch_nothing(self):
        jf = FakeJf([self.show()])
        rm = self.remover(jf)
        self.assertIn("no show titled", run("Nope", "show", remover=rm)[0])
        self.assertIn("would remove: Mega-Jail", run("Mega Jail", "show", dry_run=True,
                                                     remover=rm)[0])
        self.assertEqual((self.sonarr.deleted, self.trashed, jf.scans), ([], [], 0))

    def test_keep_files_only_drops_the_arr_entry(self):
        jf = FakeJf([self.show()])
        run("Mega Jail", "show", delete_files=False, remover=self.remover(jf))
        self.assertEqual((self.sonarr.deleted, self.trashed, jf.scans), ([(5, False)], [], 0))
        self.assertTrue((self.shows / "Mega Jail").exists())


class SecondServerTest(Base):
    def setUp(self):
        super().setUp()
        self.big = Path(self.tmp.name) / "big"
        (self.big / "movies").mkdir(parents=True)
        self.more = [Location("big", str(self.big / "movies"), str(self.big / "shows"))]
        self.file("Mega Jail/Season 01/e1.mkv", self.big / "shows")
        path = str(self.big / "shows" / "Mega Jail")
        self.item = {"Id": "s", "Name": "Mega Jail", "Type": "Series", "Path": path}

    def test_unmanaged_title_there_is_trashed(self):
        run("Mega Jail", "show", remover=self.remover(FakeJf([self.item])))
        self.assertEqual(self.trashed, [self.item["Path"]])

    def test_last_title_in_a_library_folder_leaves_jellyfin_too(self):
        jf = FakeJf([self.item])
        run("Mega Jail", "show", remover=self.remover(jf))
        self.assertEqual((jf.items(), jf.scans), ([], 1))

    def test_refused_while_it_is_off(self):
        self.sonarr.entries.append({"id": 5, "title": "Mega Jail", "path": self.item["Path"]})
        jf = FakeJf([self.item])
        with mock.patch.object(storage, "free_bytes", lambda loc: None if loc.name == "big" else 1):
            lines = run("Mega Jail", "show", remover=self.remover(jf))
        self.assertEqual(lines, ["FAILED Mega Jail: it is on big, which is offline"])
        self.assertEqual((self.sonarr.deleted, self.trashed, jf.scans), ([], [], 0))


class TrashTargetsTest(Base):
    def test_loose_file_in_root_takes_only_its_own_files(self):
        p = self.file("Loose (2002) - [1080p].mp4")
        self.file("Loose (2002) - [1080p].en.srt")
        self.file("Other (1999).mkv")
        self.assertEqual([Path(t).name for t in trash_targets(p, str(self.root))],
                         ["Loose (2002) - [1080p].en.srt", "Loose (2002) - [1080p].mp4"])

    def test_folder_shared_with_another_movie_is_not_removed(self):
        p = self.file("Coll/One.mkv")
        self.file("Coll/Two.mkv")
        self.assertEqual(trash_targets(p, str(self.root)), [p])

    def test_never_outside_the_root(self):
        outside = os.path.join(self.tmp.name, "elsewhere.mkv")
        Path(outside).write_text("x")
        with self.assertRaises(ValueError):
            trash_targets(outside, str(self.root))


if __name__ == "__main__":
    unittest.main()
