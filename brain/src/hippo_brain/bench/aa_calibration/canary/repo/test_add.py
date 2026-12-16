import unittest

from add import add


class AddTest(unittest.TestCase):
    def test_small_integers(self):
        self.assertEqual(add(2, 3), 5)


if __name__ == "__main__":
    unittest.main()
