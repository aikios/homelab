import unittest

from media_concierge.titles import named, same


class TitlesTest(unittest.TestCase):
    def test_same(self):
        for a, b in (("Louis Theroux: Miami Mega-Jail", "louis theroux miami mega jail"),
                     ("Hana & Alice", "Hana and Alice"), ("Re:boot", "Reboot"),
                     ("Carlito's Way", "Carlito’s Way"), ("儀式", "儀式"), ("!!!", "!!!")):
            self.assertTrue(same(a, b), (a, b))
        for a, b in (("Ritual", "The Ritual"), ("Skins", "Skins 2"), ("!!!", "???"), ("", "x")):
            self.assertFalse(same(a, b), (a, b))

    def test_named_takes_a_year_but_not_the_wrong_one(self):
        self.assertTrue(named("Black Sunday (1977)", "Black Sunday", 1977))
        self.assertTrue(named("black sunday", "Black Sunday", 1977))
        self.assertFalse(named("Black Sunday (1960)", "Black Sunday", 1977))


if __name__ == "__main__":
    unittest.main()
