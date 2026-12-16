#!/usr/bin/python3
"""Checker of the feature A/A calibration task. It exits 0 on pass and 1 on fail.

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

SOURCES = ("batching.py",)
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
TESTS = """
import os
import sys
import unittest

NONCE = sys.argv.pop(1)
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
