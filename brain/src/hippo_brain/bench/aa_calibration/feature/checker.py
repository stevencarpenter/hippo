#!/usr/bin/python3
"""Checker of the feature A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>`, so this file loads no sibling file.
It copies the task sources out of the repo and runs the hidden tests on the copy, so it
writes nothing in the repo. It runs on Python 3.9 or later.
"""

import os
import shutil
import subprocess
import sys
import tempfile

SOURCES = ("batching.py",)
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
TESTS = """
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from batching import batch_count, chunk


class Hidden(unittest.TestCase):
    def test_chunks(self):
        self.assertEqual(chunk([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])
        self.assertEqual(chunk([1, 2, 3, 4], 2), [[1, 2], [3, 4]])
        self.assertEqual(chunk([1, 2], 5), [[1, 2]])
        self.assertEqual(chunk(["a", "b", "c"], 1), [["a"], ["b"], ["c"]])
        self.assertEqual(chunk([], 3), [])

    def test_count_matches_batch_count(self):
        self.assertEqual(len(chunk(list(range(10)), 3)), batch_count(10, 3))

    def test_invalid_size(self):
        for size in (0, -1):
            with self.assertRaises(ValueError):
                chunk([1, 2, 3], size)

    def test_input_is_not_changed(self):
        values = [1, 2, 3]
        chunk(values, 2)
        self.assertEqual(values, [1, 2, 3])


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
