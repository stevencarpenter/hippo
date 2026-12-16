#!/usr/bin/python3
"""Checker of the bugfix A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>`, so this file loads no sibling file.
It copies the task sources out of the repo and runs the hidden tests on the copy, so it
writes nothing in the repo. It runs on Python 3.9 or later.
"""

import os
import shutil
import subprocess
import sys
import tempfile

SOURCES = ("stats.py",)
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
TESTS = """
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stats import median


class Hidden(unittest.TestCase):
    def test_odd_count(self):
        self.assertEqual(median([3, 1, 2]), 2)
        self.assertEqual(median([5]), 5)
        self.assertEqual(median([9, 1, 5, 3, 7]), 5)

    def test_even_count(self):
        self.assertEqual(median([1, 2, 3, 4]), 2.5)
        self.assertEqual(median([4, 1, 3, 2]), 2.5)
        self.assertEqual(median([1, 2]), 1.5)
        self.assertEqual(median([-3, -1]), -2)
        self.assertEqual(median([10, 20, 30, 40, 50, 60]), 35)

    def test_empty(self):
        with self.assertRaises(ValueError):
            median([])

    def test_input_is_not_changed(self):
        values = [4, 1, 3, 2]
        median(values)
        self.assertEqual(values, [4, 1, 3, 2])


unittest.main()
"""


def main():
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print("usage: checker <repo>", file=sys.stderr)
        return 1
    python = shutil.which("python3", path=AGENT_PATH) or sys.executable
    work = tempfile.mkdtemp(prefix="aa-check-")
    try:
        for name in SOURCES:
            source = os.path.join(sys.argv[1], name)
            if os.path.islink(source) or not os.path.isfile(source):
                print("not a regular file: " + name, file=sys.stderr)
                return 1
            shutil.copyfile(source, os.path.join(work, name))
        with open(os.path.join(work, "hidden_check.py"), "w") as stream:
            stream.write(TESTS)
        try:
            result = subprocess.run(
                [python, "-I", "-B", "hidden_check.py"], cwd=work, timeout=TEST_SECONDS
            )
        except subprocess.TimeoutExpired:
            print("the hidden tests did not end in time", file=sys.stderr)
            return 1
        return 0 if result.returncode == 0 else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
