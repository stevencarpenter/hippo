import unittest

from shipping import bulkfreight_price, parcelpost_price, swiftship_price


class ShippingTest(unittest.TestCase):
    def test_parcelpost(self):
        self.assertEqual(parcelpost_price(1200, 2), 868)

    def test_swiftship(self):
        self.assertEqual(swiftship_price(1200, 2), 960)
        self.assertEqual(swiftship_price(12000, 3), 6834)

    def test_bulkfreight(self):
        self.assertEqual(bulkfreight_price(25500, 2), 10120)
        with self.assertRaises(ValueError):
            bulkfreight_price(999, 1)

    def test_quote(self):
        from shipping import quote

        self.assertEqual(quote("swiftship", 1200, 2), 960)


if __name__ == "__main__":
    unittest.main()
