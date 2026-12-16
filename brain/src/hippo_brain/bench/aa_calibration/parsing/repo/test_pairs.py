import unittest

from pairs import parse_pairs


class ParsePairsTest(unittest.TestCase):
    def test_pairs(self):
        self.assertEqual(parse_pairs("a=1, b = 2"), {"a": "1", "b": "2"})

    def test_value_with_equals_sign(self):
        self.assertEqual(parse_pairs("token=a=b"), {"token": "a=b"})

    def test_blank(self):
        self.assertEqual(parse_pairs(""), {})


if __name__ == "__main__":
    unittest.main()
