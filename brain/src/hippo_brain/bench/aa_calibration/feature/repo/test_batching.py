import unittest

from batching import batch_count


class BatchCountTest(unittest.TestCase):
    def test_partial_last_batch(self):
        self.assertEqual(batch_count(5, 2), 3)

    def test_exact_batches(self):
        self.assertEqual(batch_count(4, 2), 2)

    def test_invalid_size(self):
        with self.assertRaises(ValueError):
            batch_count(4, 0)


if __name__ == "__main__":
    unittest.main()
