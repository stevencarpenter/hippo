import unittest

from versions import compare, parse_version


class VersionTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_version("1.4.0-rc.1"), (1, 4, 0, ("rc", 1)))

    def test_compare(self):
        self.assertEqual(compare("1.0.0-rc.1", "1.0.0"), -1)
        self.assertEqual(compare("2.0.0", "1.9.9"), 1)

    def test_satisfies(self):
        from versions import satisfies

        self.assertTrue(satisfies("1.4.2", "^1.2.0"))
        self.assertFalse(satisfies("2.0.0", "^1.2.0"))
        self.assertTrue(satisfies("1.2.9", ">=1.2.3 <1.3.0 || 2.x"))


if __name__ == "__main__":
    unittest.main()
