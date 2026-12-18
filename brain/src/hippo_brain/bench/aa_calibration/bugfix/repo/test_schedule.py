import unittest

from schedule import free_slots, merge


class ScheduleTest(unittest.TestCase):
    def test_merge_overlapping(self):
        self.assertEqual(merge([(1, 4), (3, 6), (8, 9)]), [(1, 6), (8, 9)])

    def test_free_slots(self):
        self.assertEqual(
            free_slots([(540, 600), (660, 690)], 480, 720, 30),
            [(480, 540), (600, 660), (690, 720)],
        )

    def test_nested_meeting(self):
        self.assertEqual(
            free_slots([(540, 600), (550, 570)], 480, 720, 30), [(480, 540), (600, 720)]
        )


if __name__ == "__main__":
    unittest.main()
