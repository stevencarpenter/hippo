import unittest

from inventory import format_row, format_total


class InventoryTest(unittest.TestCase):
    def test_row(self):
        self.assertEqual(format_row("bolts", 42), "bolts       |42    ")

    def test_long_cells_are_cut(self):
        self.assertEqual(format_row("adjustable spanner", 1234567), "adjustable s|123456")

    def test_total(self):
        self.assertEqual(format_total([("bolts", 40), ("nuts", 2)]), "TOTAL       |42    ")


if __name__ == "__main__":
    unittest.main()
