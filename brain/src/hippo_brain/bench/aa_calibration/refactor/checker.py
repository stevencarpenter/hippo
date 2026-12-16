#!/usr/bin/python3
"""Checker of the refactor A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>`, so this file loads no sibling file.
It copies the task sources out of the repo and runs the hidden tests on the copy, so it
writes nothing in the repo. It runs on Python 3.9 or later.
"""

import os
import shutil
import subprocess
import sys
import tempfile

SOURCES = ("inventory.py",)
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
TESTS = """
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ast

import inventory
from inventory import format_row, format_total, pad_cell


def expected_cell(text, width):
    text = str(text)
    return text[:width] + " " * max(0, width - len(text))


def expected_row(name, count):
    return expected_cell(name, 12) + "|" + expected_cell(count, 6)


ROWS = [
    ("bolts", 42),
    ("", 0),
    ("adjustable spanner", 1234567),
    ("exactly12chr", 123456),
    ("nuts", -5),
    (7, 3.5),
]
FORBIDDEN_CALLS = {"ljust", "rjust", "center", "format"}


class Hidden(unittest.TestCase):
    def test_pad_cell(self):
        self.assertEqual(pad_cell("abc", 5), "abc  ")
        self.assertEqual(pad_cell("abcdefgh", 4), "abcd")
        self.assertEqual(pad_cell(12345, 3), "123")
        self.assertEqual(pad_cell(42, 4), "42  ")
        self.assertEqual(pad_cell("", 3), "   ")
        self.assertEqual(pad_cell("abc", 0), "")

    def test_output_is_unchanged(self):
        for name, count in ROWS:
            self.assertEqual(format_row(name, count), expected_row(name, count))
        self.assertEqual(format_total(ROWS), expected_row("TOTAL", sum(c for _, c in ROWS)))
        self.assertEqual(format_total([]), expected_row("TOTAL", 0))

    def test_rows_use_pad_cell_alone(self):
        with open(inventory.__file__) as stream:
            tree = ast.parse(stream.read())
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        for name in ("format_row", "format_total"):
            nodes = list(ast.walk(functions[name]))
            calls = [node.func for node in nodes if isinstance(node, ast.Call)]
            self.assertTrue(any(isinstance(f, ast.Name) and f.id == "pad_cell" for f in calls))
            self.assertFalse(
                any(isinstance(f, ast.Attribute) and f.attr in FORBIDDEN_CALLS for f in calls)
            )
            self.assertFalse(
                any(isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult) for node in nodes)
            )
            self.assertFalse(any(isinstance(node, ast.Slice) for node in nodes))
            self.assertFalse(
                any(isinstance(node, ast.FormattedValue) and node.format_spec for node in nodes)
            )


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
