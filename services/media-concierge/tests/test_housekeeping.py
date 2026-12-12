"""housekeeping tests: arr import settings, stuck-import DMs, download orphans.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from media_concierge import housekeeping as hk


class FakeArr:
    def __init__(self, root, hardlinks=True, skip=False, queue=()):
        self.root = root
        self.mm = {"id": 1, "copyUsingHardlinks": hardlinks,
                   "skipFreeSpaceCheckWhenImporting": skip}
        self.puts = []
        self._queue = list(queue)

    def _j(self, method, path, json=None, **_kw):
        if method == "PUT":
            self.puts.append(json)
            return json
        return dict(self.mm)

    def root_folder(self):
        return self.root

    def queue(self):
        return self._queue


class ImportSettingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dl = os.path.join(tmp.name, "dl")
        self.lib = os.path.join(tmp.name, "lib")
        os.mkdir(self.dl)
        os.mkdir(self.lib)

    def test_hardlinks_on_one_fs_turn_the_check_off(self):
        arr = FakeArr(self.lib)
        self.assertEqual(len(hk.ensure_import_settings([arr], self.dl)), 1)
        self.assertTrue(arr.puts[0]["skipFreeSpaceCheckWhenImporting"])
        self.assertEqual(arr.puts[0]["id"], 1)        # full object sent back

    def test_left_alone_without_hardlinks_or_when_already_off(self):
        for arr in (FakeArr(self.lib, hardlinks=False), FakeArr(self.lib, skip=True)):
            self.assertEqual(hk.ensure_import_settings([arr], self.dl), [])
            self.assertEqual(arr.puts, [])

    def test_left_alone_when_root_is_elsewhere(self):
        arr = FakeArr("/nonexistent/root")
        self.assertEqual(hk.ensure_import_settings([arr], self.dl), [])


MOOD = {"downloadId": "86B9", "title": "In the Mood for Love 2000 1080p", "status": "completed",
        "trackedDownloadState": "importPending", "trackedDownloadStatus": "warning",
        "statusMessages": [{"messages": ["Not enough free space"]}]}


class StuckImportsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = hk.StuckImports(Path(tmp.name) / "stuck.json")
        p = mock.patch.object(hk.disk, "free_gb", return_value=4.2)
        p.start()
        self.addCleanup(p.stop)
        self.sent = []

    def tick(self, items, now):
        self.w.tick(self.sent.append, items=items, now=now)

    def test_stuck_items_reads_reason_from_arr_queue(self):
        downloading = {"downloadId": "x", "title": "y", "status": "downloading",
                       "trackedDownloadState": "downloading", "trackedDownloadStatus": "ok"}
        items = hk.stuck_items([FakeArr("/", queue=[MOOD, downloading])])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["reason"], "Not enough free space")

    def test_dm_once_after_grace(self):
        items = hk.stuck_items([FakeArr("/", queue=[MOOD])])
        t0 = time.time()
        self.tick(items, t0)
        self.assertEqual(self.sent, [])                         # could be transient
        self.tick(items, t0 + hk.GRACE_SECS)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Not enough free space", self.sent[0])
        self.assertIn("4.2 GB free", self.sent[0])
        self.tick(items, t0 + 3 * hk.GRACE_SECS)
        self.assertEqual(len(self.sent), 1)                     # not repeated

    def test_cleared_item_alerts_again_if_it_recurs(self):
        items = hk.stuck_items([FakeArr("/", queue=[MOOD])])
        t0 = time.time()
        self.tick(items, t0)
        self.tick(items, t0 + hk.GRACE_SECS)
        self.tick([], t0 + 2 * hk.GRACE_SECS)                   # imported
        self.tick(items, t0 + 3 * hk.GRACE_SECS)
        self.tick(items, t0 + 4 * hk.GRACE_SECS)
        self.assertEqual(len(self.sent), 2)

    def test_failed_dm_retries(self):
        items = hk.stuck_items([FakeArr("/", queue=[MOOD])])
        t0 = time.time()

        def boom(_text):
            raise RuntimeError("discord down")
        self.w.tick(boom, items=items, now=t0)
        self.w.tick(boom, items=items, now=t0 + hk.GRACE_SECS)
        self.tick(items, t0 + hk.GRACE_SECS + 1)
        self.assertEqual(len(self.sent), 1)


class OrphanTest(unittest.TestCase):
    def test_only_old_unowned_entries(self):
        with tempfile.TemporaryDirectory() as d:
            old = time.time() - 2 * hk.ORPHAN_MIN_AGE_SECS
            for name in ("owned", "orphan", "fresh", ".DS_Store"):
                p = Path(d) / name
                p.mkdir()
                (p / "a.mkv").write_bytes(b"x" * 10)
                if name != "fresh":
                    os.utime(p, (old, old))
            torrents = [{"content_path": f"{d}/owned/a.mkv"}]
            got = hk.orphan_downloads(torrents, d)
            self.assertEqual([Path(p).name for p, _ in got], ["orphan"])


if __name__ == "__main__":
    unittest.main()
