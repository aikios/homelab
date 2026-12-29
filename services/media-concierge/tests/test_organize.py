"""organize tests: wrong-part matches and library overwrites (Radarr is faked).

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_concierge import organize, storage

PARTS = [{"title": "BOCCHI THE ROCK! Recap Part 2", "year": 2024, "tmdbId": 2},
         {"title": "BOCCHI THE ROCK! Recap Part 1", "year": 2024, "tmdbId": 1}]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.movies = self.root / "movies"
        self.shows = self.root / "shows"
        self.movies.mkdir()
        self.lookup = PARTS
        cfg = mock.patch.object(storage, "CFG", SimpleNamespace(
            media_movies=str(self.movies), media_shows=str(self.shows),
            media_downloads=str(self.root), min_free_gb=0, server_name="main",
            second_name="", second_movies="", second_shows=""))
        radarr = mock.patch.object(organize, "Radarr")
        cfg.start()
        self.addCleanup(cfg.stop)
        radarr.start().return_value.lookup.side_effect = lambda _term: self.lookup
        self.addCleanup(radarr.stop)

    def download(self, name):
        d = self.root / "dl" / name
        d.mkdir(parents=True)
        (d / (name + ".mkv")).write_bytes(b"new")
        return d


class PickHit(Base):
    def test_named_part_wins_over_lookup_order(self):
        ident = organize.identify("x.mkv", "BOCCHI THE ROCK! Recap Part 1")
        self.assertEqual((ident.title, ident.tmdb_id), ("BOCCHI THE ROCK! Recap Part 1", 1))

    def test_word_part_numbers_match(self):
        self.lookup = [{"title": "Dune: Part Two", "year": 2024}, {"title": "Dune: Part One", "year": 2021}]
        self.assertEqual(organize.identify("x.mkv", "Dune Part 1").year, 2021)

    def test_no_part_named_among_several_parts_is_ambiguous(self):
        self.assertEqual(organize.identify("Bocchi Re Re 2024.mkv").confidence, "ambiguous")

    def test_plain_movie_keeps_first_hit(self):
        self.lookup = [{"title": "Dune", "year": 2021}, {"title": "Dune: Part Two", "year": 2024}]
        self.assertEqual(organize.identify("Dune.2021.mkv").title, "Dune")

    def test_named_part_of_a_single_title_falls_back_to_it(self):
        self.lookup = [{"title": "Heat", "year": 1995}]
        self.assertEqual(organize.identify("x.mkv", "Heat Part 1").title, "Heat")


def film(title, year, tmdb, original=None, alt=()):
    return {"title": title, "year": year, "tmdbId": tmdb, "originalTitle": original or title,
            "alternateTitles": [{"title": a} for a in alt]}


ANNO = film("Ritual", 2000, 39056, "\u5f0f\u65e5", ["Shiki-Jitsu"])
RITUALS = [film("The Ritual", 2025, 1278950), film("The Ritual", 2017, 2), ANNO,
           film("The Ritual Killer", 2023, 4), film("Ritual", 2002, 5)]


class SameTitle(Base):
    """Films sharing a title: the owner is asked, never the first hit."""

    def test_bare_title_is_ambiguous_and_lists_the_films(self):
        self.lookup = RITUALS
        ident = organize.identify("x.mkv", "Ritual", "movie")
        self.assertEqual(ident.confidence, "ambiguous")
        msg = organize.ambiguous_message(ident)
        self.assertIn("Ritual (2000) / \u5f0f\u65e5 [tmdb:39056]", msg)
        self.assertIn("The Ritual (2025)", msg)
        self.assertNotIn("Killer", msg)

    def test_a_long_list_says_how_many_are_left_out(self):
        self.lookup = [film("Ritual", 1980 + n, n) for n in range(1, 14)]
        msg = organize.ambiguous_message(organize.identify("x.mkv", "Ritual", "movie"))
        self.assertIn("and 3 more", msg)

    def test_year_from_the_release_name_when_the_hint_has_none(self):
        self.lookup = RITUALS
        ident = organize.identify("Ritual.2000.1080p.BluRay.x264-GRP", "Ritual", "movie")
        self.assertEqual((ident.tmdb_id, ident.confidence), (39056, "matched"))

    def test_same_title_and_year_is_still_ambiguous(self):
        self.lookup = [ANNO, film("Ritual", 2000, 7)]
        self.assertEqual(organize.identify("x.mkv", "Ritual (2000)", "movie").confidence, "ambiguous")

    def test_exact_title_beats_one_with_an_article(self):
        self.lookup = [film("The Ritual", 2000, 8), ANNO]
        self.assertEqual(organize.identify("x.mkv", "Ritual (2000)", "movie").tmdb_id, 39056)

    def test_tmdb_id_settles_it(self):
        terms = []
        organize.Radarr.return_value.lookup.side_effect = lambda t: terms.append(t) or [ANNO]
        ident = organize.identify("x.mkv", "Ritual (2000) tmdb:39056")
        self.assertEqual((ident.kind, ident.tmdb_id, terms), ("movie", 39056, ["tmdb:39056"]))

    def test_alternate_title(self):
        self.lookup = [ANNO]
        self.assertEqual(organize.identify("Shiki-Jitsu.2000.mkv").tmdb_id, 39056)

    def test_year_one_off_is_accepted_but_not_a_different_film(self):
        self.lookup = [film("Better Luck Tomorrow", 2003, 14290)]
        self.assertEqual(organize.identify("Better.Luck.Tomorrow.2002.mkv").tmdb_id, 14290)
        self.assertEqual(organize.identify("Better.Luck.Tomorrow.1990.mkv").confidence, "ambiguous")

    def test_number_in_the_title_is_not_a_year(self):
        self.lookup = [film("2001: A Space Odyssey", 1968, 62), film("ONE: A Space Odyssey", 2001, 9)]
        self.assertEqual(organize.identify("x.mkv", "2001 A Space Odyssey", "movie").tmdb_id, 62)
        self.lookup = [film("Blade Runner 2049", 2017, 335984)]
        self.assertEqual(organize.identify("x.mkv", "Blade Runner 2049", "movie").tmdb_id, 335984)

    def test_unidentified_movie_without_a_year_is_not_filed(self):
        self.lookup = []
        src = self.download("whatever")
        with self.assertRaisesRegex(ValueError, "couldn't identify"):
            organize.import_download(str(src), None, "movie")
        self.assertTrue((src / "whatever.mkv").exists())


class AskBeforeDownload(Base):
    def start(self, **kw):
        from media_concierge import tools
        added = []
        with mock.patch.object(tools, "Qbit"), mock.patch.object(tools, "_log"), \
                mock.patch.object(tools.jobs, "create") as create:
            create.return_value.id = "j"
            msg = tools._start_manual(lambda *a: added.append(a), "Ritual", None, "movie",
                                      "Ritual", "en", "soft", source="indexer", **kw)
        return msg, added, create

    def test_ambiguous_title_downloads_nothing(self):
        self.lookup = RITUALS
        msg, added, create = self.start()
        self.assertIn("nothing was downloaded", msg)
        self.assertEqual(added, [])
        create.assert_not_called()

    def test_resolved_film_is_pinned_for_the_import(self):
        self.lookup = RITUALS
        _, added, create = self.start(release="Ritual.2000.1080p.BluRay")
        self.assertEqual(len(added), 1)
        self.assertEqual(create.call_args.kwargs["title_hint"], "Ritual (2000) tmdb:39056")


class ImportDownload(Base):
    def test_files_the_part_it_was_asked_for(self):
        res = organize.import_download(str(self.download("a")), "BOCCHI THE ROCK! Recap Part 1", "movie")
        self.assertIn("Recap Part 1 (2024)", res["library_path"])

    def test_refuses_overwrite_even_across_extensions(self):
        slot = self.movies / "BOCCHI THE ROCK! Recap Part 1 (2024)"
        slot.mkdir()
        kept = slot / "BOCCHI THE ROCK! Recap Part 1 (2024).mp4"
        kept.write_bytes(b"old")
        src = self.download("a")
        with self.assertRaises(FileExistsError):
            organize.import_download(str(src), "BOCCHI THE ROCK! Recap Part 1", "movie")
        self.assertEqual(kept.read_bytes(), b"old")
        self.assertTrue((src / "a.mkv").exists())

    def test_ambiguous_title_leaves_the_download(self):
        src = self.download("Bocchi Re Re 2024")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            organize.import_download(str(src), None, "movie")
        self.assertTrue((src / "Bocchi Re Re 2024.mkv").exists())

    def test_existing_episode_is_skipped_not_overwritten(self):
        self.lookup = []
        sonarr = mock.patch.object(organize, "Sonarr")
        sonarr.start().return_value.lookup.return_value = [{"title": "Show", "tvdbId": 9}]
        self.addCleanup(sonarr.stop)
        season = self.shows / "Show" / "Season 01"
        season.mkdir(parents=True)
        kept = season / "Show - S01E01.mp4"
        kept.write_bytes(b"old")
        src = self.root / "dl" / "Show.S01"
        src.mkdir(parents=True)
        (src / "Show.S01E01.mkv").write_bytes(b"new")
        (src / "Show.S01E02.mkv").write_bytes(b"new")
        res = organize.import_download(str(src), None, "show")
        self.assertEqual(res["count"], 1)
        self.assertEqual(kept.read_bytes(), b"old")
        self.assertIn("already in library", res["skipped"][0])

    def test_loose_file_takes_only_its_own_subs(self):
        dl = self.root / "dl"
        dl.mkdir()
        for n in ("Recap Part 1.mkv", "Recap Part 1.en.srt", "Other Film.en.srt"):
            (dl / n).write_text("x")
        organize.import_download(str(dl / "Recap Part 1.mkv"),
                                 "BOCCHI THE ROCK! Recap Part 1", "movie")
        self.assertEqual([p.name for p in dl.iterdir()], ["Other Film.en.srt"])

    def test_movie_folder_brings_all_its_subs_without_overwriting(self):
        d = self.download("a")
        for n in ("2_English.srt", "English SDH.srt", "Spanish.es.srt"):
            (d / n).write_text(n)
        res = organize.import_download(str(d), "BOCCHI THE ROCK! Recap Part 1", "movie")
        base = Path(res["library_path"]).name
        got = {p.name.removeprefix(base): p.read_bytes() for p in Path(res["library_path"]).iterdir()}
        self.assertEqual(got, {".mkv": b"new", ".en.srt": b"2_English.srt",
                               ".es.srt": b"Spanish.es.srt"})

    def test_a_shared_root_is_refused(self):
        (self.movies / "x.mkv").write_text("x")
        with self.assertRaisesRegex(ValueError, "many titles"):
            organize.import_download(str(self.movies), None, "movie")

    def episodes(self, *names):
        self.lookup = []
        sonarr = mock.patch.object(organize, "Sonarr")
        sonarr.start().return_value.lookup.return_value = [{"title": "Show", "tvdbId": 9}]
        self.addCleanup(sonarr.stop)
        src = self.root / "dl" / "pack"
        src.mkdir(parents=True)
        for n in names:
            (src / n).write_text("x")
        return src

    def test_hint_can_name_the_episode_of_a_single_file(self):
        src = self.episodes("junk.mkv")
        res = organize.import_download(str(src), "Show S02E03", "show")
        self.assertEqual([Path(p).name for p in res["imported"]], ["Show - S02E03.mkv"])

    def test_nothing_placed_is_an_error_and_moves_nothing(self):
        src = self.episodes("junk.mkv", "readme.txt")
        with self.assertRaisesRegex(ValueError, "nothing could be placed"):
            organize.import_download(str(src), "Show", "show")
        self.assertEqual(len(list(src.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
