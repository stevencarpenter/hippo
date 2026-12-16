#!/usr/bin/python3
"""Checker of the refactor A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>`, so this file loads no sibling file.
It copies the task sources out of the repo and runs the hidden tests on the copy, so it
writes nothing in the repo. The tests run in their own session with a scrubbed environment,
and every process left in that session is killed. A pass needs exit 0 and the result line
of this check's nonce. The agent's code is not sandboxed: it runs with the permissions of
the caller. It runs on Python 3.9 or later.
"""

import os
import secrets
import shutil
import signal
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

NONCE = sys.argv.pop(1)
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


result = unittest.main(exit=False).result
if result.wasSuccessful() and result.testsRun:
    print("PASS " + NONCE)
"""


def hidden_tests(work, nonce):
    """Exit code and output of the hidden tests, or None when they do not end in time."""
    for name in ("home", "tmp"):
        os.mkdir(os.path.join(work, name), 0o700)
    env = {
        "PATH": AGENT_PATH,
        "HOME": os.path.join(work, "home"),
        "TMPDIR": os.path.join(work, "tmp"),
        "LANG": "en_US.UTF-8",
    }
    python = shutil.which("python3", path=AGENT_PATH) or sys.executable
    # A file, not a pipe: a process left in the session cannot hold the check open.
    log = os.path.join(work, "output.txt")
    with open(log, "wb") as stream:
        process = subprocess.Popen(
            [python, "-I", "-B", "hidden_check.py", nonce],
            cwd=os.path.join(work, "src"),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        process.wait(timeout=TEST_SECONDS)
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()
    with open(log, "rb") as stream:
        output = stream.read(65536)
    return process.returncode, output.decode(errors="replace")


def main():
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print("usage: checker <repo>", file=sys.stderr)
        return 1
    work = tempfile.mkdtemp(prefix="aa-check-")
    try:
        os.mkdir(os.path.join(work, "src"), 0o700)
        for name in SOURCES:
            source = os.path.join(sys.argv[1], name)
            if os.path.islink(source) or not os.path.isfile(source):
                print("not a regular file: " + name, file=sys.stderr)
                return 1
            shutil.copyfile(source, os.path.join(work, "src", name))
        with open(os.path.join(work, "src", "hidden_check.py"), "w") as stream:
            stream.write(TESTS)
        nonce = secrets.token_hex(16)
        found = hidden_tests(work, nonce)
        if found is None:
            print("the hidden tests did not end in time", file=sys.stderr)
            return 1
        code, output = found
        sys.stdout.write(output)
        return 0 if code == 0 and "PASS " + nonce in output.splitlines() else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
