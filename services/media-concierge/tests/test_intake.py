"""intake tests: a job is only done when the arr says so, and every path ends the same way.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from homelab_core.state import JsonFile

from media_concierge import intake, jobs, qbmonitor, storage
from media_concierge.clients import arr as arr_client
from media_concierge.intake import Subbed

HASH = "ab" * 20


class FakeArr(arr_client._Arr):
    """The real history code over a canned /history."""
    def __init__(self):
        self.records, self.q, self.library = [], [], []

    def _j(self, method, path, **kw):
        want = kw["params"].get("downloadId")
        return {"records": [r for r in reversed(self.records) if want in (None, r["downloadId"])]}

    def queue(self):
        return self.q

    def list(self):
        return self.library

    def event(self, kind, at=None, **data):
        when = datetime.fromtimestamp(at or time.time(), timezone.utc)
        self.records.append({"eventType": kind, "downloadId": HASH.upper(), "data": data,
                             "date": when.strftime("%Y-%m-%dT%H:%M:%SZ")})


class FakeJf:
    def __init__(self, known=(), appears=()):
        self.known, self.appears = set(known), set(appears)
        self.scans, self.reread = 0, []

    def ids_by_path(self):
        return {p: p for p in self.known}

    def refresh(self):
        self.scans += 1
        self.known |= self.appears

    def scanning(self):
        return False

    def refresh_streams(self, item):
        self.reread.append(item)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.qbit = mock.Mock()
        self.arr, self.told, self.attached = FakeArr(), [], []
        for obj, name, new in (
                (jobs, "_STORE", JsonFile(self.root / "jobs.json")),
                (intake, "_seen", JsonFile(self.root / "seen.json", list)),
                (intake, "Radarr", lambda: self.arr), (intake, "Sonarr", lambda: self.arr),
                (intake, "Qbit", self.qbit), (intake, "_attach", self.attach),
                (intake.time, "sleep", lambda _: None)):
            p = mock.patch.object(obj, name, new)
            p.start()
            self.addCleanup(p.stop)

    def attach(self, video, lang, mode, _channel):
        self.attached.append((Path(video).name, lang, mode))
        return Subbed("subs ok", changed=True)

    def file(self, name):
        (self.root / name).write_text("x")
        return str(self.root / name)

    def notify(self, channel, text):
        self.told.append((channel, text))

    def tick(self, torrents=(), jf=None):
        with mock.patch.object(intake, "Jellyfin", lambda: jf or FakeJf()):
            intake.tick(self.notify, list(torrents))

    def job(self, jid):
        j = jobs.get(jid)
        assert j
        return j


class GrabTest(Base):
    def grab(self, **kw):
        return jobs.create("download", "Louis Theroux: Miami Mega Jail", 7,
                           **{"media_kind": "show", "guid": "g1", "subs_lang": "es",
                              "subs_mode": "soft", **kw}).id

    def test_not_done_until_the_arr_has_imported_it(self):
        j = self.grab()
        self.tick()                                       # not even in the history yet
        self.arr.event("grabbed", guid="g1")
        t = {"hash": HASH, "progress": 0.4, "name": "Louis.Theroux.Miami.Mega.Jail.S01E01"}
        self.tick([t])
        self.assertEqual(self.job(j).last_report, "downloading 40%")
        self.arr.q = [{"downloadId": HASH.upper()}]
        a, b = self.file("e1.mkv"), self.file("e2.mkv")
        self.arr.event("downloadFolderImported", importedPath=a)
        self.tick([{**t, "progress": 1.0}])               # still importing the rest of a pack
        self.assertEqual((self.job(j).state, self.told), ("open", []))
        self.arr.event("downloadFolderImported", importedPath=b)
        self.arr.q = []
        jf = FakeJf(appears=[a, b])
        self.tick(jf=jf)
        self.assertEqual(self.job(j).state, "done")
        self.assertEqual(self.attached, [("e1.mkv", "es", "soft"), ("e2.mkv", "es", "soft")])
        self.assertEqual(jf.scans, 1)                     # one for the pack, not one per file
        self.assertEqual(self.told[0][0], 7)
        self.assertTrue(self.told[0][1].endswith("In Jellyfin."))

    def test_an_earlier_import_of_the_same_torrent_does_not_count(self):
        self.arr.event("grabbed", at=time.time() - 9999, guid="g1")
        self.arr.event("downloadFolderImported", at=time.time() - 9000, importedPath="/old.mkv")
        j = self.grab()
        self.tick()
        self.assertNotIn("infohash", self.job(j).detail)

    def test_failed_download_is_reported(self):
        j = self.grab(infohash=HASH)
        self.arr.event("downloadFailed", message="no seeds")
        self.tick()
        self.assertEqual(self.job(j).state, "error")
        self.assertIn("no seeds", self.told[0][1])

    def test_dropped_download_is_reported_but_a_short_gap_is_not(self):
        j = self.grab(infohash=HASH, gone_since=time.time() - 9999)
        self.arr.q = [{"downloadId": HASH.upper()}]
        self.tick()                                       # it's back: the clock restarts
        self.arr.q = []
        self.tick()
        self.assertEqual(self.job(j).state, "open")
        jobs.update(j, gone_since=time.time() - 9999)
        self.tick()
        self.assertIn("without importing", self.told[0][1])

    def test_a_service_down_changes_nothing(self):
        j = self.grab(infohash=HASH)
        self.arr.queue = mock.Mock(side_effect=OSError("down"))
        self.arr.event("downloadFolderImported", importedPath="/x.mkv")
        with mock.patch.object(intake.traceback, "print_exc"):
            self.tick()
        self.assertEqual((self.job(j).state, self.told), ("open", []))

    def test_completion_is_not_announced_twice(self):
        self.grab(infohash=HASH)
        self.assertTrue(qbmonitor._covered_by_job(HASH))
        self.assertFalse(qbmonitor._covered_by_job("cd" * 20))


class MagnetTest(Base):
    def setUp(self):
        super().setUp()
        self.t = {"hash": HASH, "tags": "x, mb-1", "progress": 1.0, "content_path": "/dl/a"}

    def test_filed_once_even_if_the_bot_dies_during_the_subtitle_step(self):
        f = self.file("m.mkv")
        j = jobs.create("magnet", "Film", 0, tag="mb-1").id
        res = {"library_path": "/lib", "count": 1, "imported": [f], "skipped": []}
        with mock.patch.object(intake.organize, "import_download", return_value=res) as imp:
            with mock.patch.object(intake, "deliver", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                self.tick([self.t])
            self.tick([], jf=FakeJf(known=[f]))
        self.assertEqual(imp.call_count, 1)
        self.assertEqual((self.job(j).state, self.job(j).detail["infohash"]), ("done", HASH))
        self.assertIn("imported → /lib", self.told[0][1])

    def test_failed_import_keeps_the_torrent(self):
        j = jobs.create("magnet", "Film", 0, tag="mb-1").id
        with mock.patch.object(intake.organize, "import_download", side_effect=ValueError("ambiguous")):
            self.tick([self.t])
        self.assertEqual(self.job(j).state, "error")
        self.assertIn("ambiguous (files left at /dl/a)", self.told[0][1])
        self.qbit.return_value.delete.assert_not_called()


class WaitingTest(Base):
    """The server a title belongs on is off: say so once, go on when it's back."""
    def setUp(self):
        super().setUp()
        self.up = False
        big = storage.Location("big", str(self.root / "big"), str(self.root / "big-shows"))
        for name, new in (("locations", lambda: [big]),
                          ("free_bytes", lambda _loc: 1 if self.up else None)):
            p = mock.patch.object(storage, name, new)
            p.start()
            self.addCleanup(p.stop)

    def test_file_on_disk_waits_for_its_server(self):
        ident = {"kind": "movie", "title": "Heat", "year": 1995}
        j = jobs.create("import", "Heat (1995)", 7, path="/dl/heat", ident=ident, server="big").id
        f = self.file("Heat.mkv")
        res = {"library_path": "/lib", "count": 1, "imported": [f], "skipped": []}
        with mock.patch.object(intake.organize, "import_download",
                               side_effect=[storage.Offline("big"), res]) as imp:
            self.tick()
            self.tick()
            self.assertEqual((imp.call_count, len(self.told), self.job(j).state), (1, 1, "open"))
            self.assertIn("big is offline", self.told[0][1])
            self.up = True
            self.tick(jf=FakeJf(known=[f]))
        self.assertEqual((self.job(j).state, len(self.told)), ("done", 2))
        self.assertEqual(imp.call_args.kwargs["ident"].title, "Heat")
        self.assertEqual(imp.call_args.kwargs["server"], "big")

    def test_server_that_drops_out_mid_copy_is_waited_for(self):
        j = jobs.create("import", "Heat (1995)", 7, path="/dl/heat").id
        with mock.patch.object(intake.organize, "import_download",
                               side_effect=[OSError("I/O error"), FileExistsError("there")]):
            self.tick()
            self.assertIn("big went offline while", self.told[0][1])
            self.assertEqual(self.job(j).state, "open")
            jobs.update(j, waiting_for=None)
            self.tick()         # still off, but this one isn't about that
        self.assertEqual(self.job(j).state, "error")

    def test_imported_but_off_before_the_subs(self):
        (self.root / "big").mkdir()
        f = self.file("big/m.mkv")
        j = jobs.create("import", "M", 7, files=[f], head="ok").id
        self.tick()
        self.assertEqual((self.job(j).state, self.attached), ("open", []))
        self.up = True
        self.tick(jf=FakeJf(known=[f]))
        self.assertEqual((self.job(j).state, len(self.attached)), ("done", 1))


class DeliverTest(Base):
    def test_listed_video_is_reread_without_a_scan(self):
        f = self.file("m.mp4")
        jf = FakeJf(known=[f])
        self.assertEqual(intake.deliver([f], jf=jf)[1], "")
        self.assertEqual((jf.scans, jf.reread), (0, [f]))

    def test_follows_a_video_the_transcoder_replaced(self):
        new = self.file("m.mp4")
        self.assertEqual(intake.deliver([str(self.root / "m.mkv")], jf=FakeJf(known=[new]))[1], "")
        self.assertEqual(self.attached[0][0], "m.mp4")

    def test_says_so_when_jellyfin_never_lists_it(self):
        jf = FakeJf()
        self.assertIn("doesn't list m.mkv", intake.deliver([self.file("m.mkv")], jf=jf)[1])
        self.assertEqual(jf.scans, 2)

    def test_finished_burn_is_reported_once(self):
        jobs.create("burn", "old.mkv", 0)
        j = jobs.create("burn", "m.mkv", 3, report=True).id
        self.tick()
        self.assertEqual(self.told, [])
        jobs.update(j, state="done", last_report="burned m.mkv")
        self.tick()
        self.tick()
        self.assertEqual(self.told, [(3, "✅ m.mkv: burned m.mkv")])


class HealTest(Base):
    def heal(self, *files):
        self.arr.library = [{"title": "T", "movieFile": {
            "path": f, "dateAdded": datetime.now(timezone.utc).isoformat()}} for f in files]
        with mock.patch.object(intake, "Jellyfin", lambda: FakeJf(known=files)):
            intake.heal(self.notify)

    def test_untracked_import_gets_subs_once(self):
        f = self.file("m.mkv")
        self.heal(f)
        self.heal(f)
        self.assertEqual((len(self.attached), len(self.told)), (1, 1))

    def test_leaves_files_of_a_job_alone(self):
        f = self.file("m.mkv")
        jobs.create("download", "T", 0, media_kind="movie", infohash=HASH, subs_lang="es")
        self.arr.event("downloadFolderImported", importedPath=f)
        self.heal(f)                    # the job is still open
        self.assertEqual(self.attached, [])
        self.tick(jf=FakeJf(known=[f]))
        self.heal(f)                    # and after it
        self.assertEqual(self.attached, [("m.mkv", "es", "soft")])

    def test_already_styled_is_not_news(self):
        with mock.patch.object(intake, "_attach", return_value=Subbed("ok", news=False)):
            self.heal(self.file("m.mkv"))
        self.assertEqual(self.told, [])


if __name__ == "__main__":
    unittest.main()
