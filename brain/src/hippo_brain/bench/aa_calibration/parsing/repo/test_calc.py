import unittest

from calc import evaluate


class CalcTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(evaluate("1 + 2 * 3"), 7)
        self.assertEqual(evaluate("(1 + 2) * 3"), 9)
        self.assertEqual(evaluate("7 / 2"), 3.5)

    def test_power(self):
        self.assertEqual(evaluate("2 ** 3 ** 2"), 512)
        self.assertEqual(evaluate("-2 ** 2"), -4)

    def test_errors(self):
        for text in ("", "2 +", "(1", "1 2"):
            with self.assertRaises(ValueError):
                evaluate(text)


if __name__ == "__main__":
    unittest.main()
