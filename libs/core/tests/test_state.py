import tempfile
import unittest
from pathlib import Path

from homelab_core.state import JsonFile


class JsonFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "s.json"

    def test_missing_or_broken_reads_as_default(self):
        self.assertEqual(JsonFile(self.path).load(), {})
        self.path.write_text('{"half":')
        self.assertIsNone(JsonFile(self.path, lambda: None).load())

    def test_edit_saves_and_leaves_no_temp_file(self):
        s = JsonFile(self.path, list)
        with s.edit() as d:
            d.append(1)
        self.assertEqual(s.load(), [1])
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["s.json"])

    def test_edit_that_fails_saves_nothing(self):
        s = JsonFile(self.path)
        with self.assertRaises(ZeroDivisionError), s.edit() as d:
            d["x"] = 1 / 0
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
