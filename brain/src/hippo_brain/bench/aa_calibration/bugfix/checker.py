#!/usr/bin/python3
"""Checker of the bugfix A/A calibration task. It exits 0 on pass and 1 on fail.

The runner executes a private copy as `checker <repo>` in a new session, from a private
directory that it removes, and kills that session's process group when the checker ends.
So this file loads no sibling file, and its scratch directory sits next to the copy. The
checker refuses a changed or missing test file of the starting repo. It copies the task
sources out of the repo and runs the hidden tests on the copy, so it writes nothing in the
repo. The hidden tests stay in the checker's process group, so the runner's kill also
stops them and anything they start. They get a scrubbed environment. Their output goes
to a pipe that the checker drains, keeping only a prefix. They send a JSON report over a
second private pipe. A pass needs this check's nonce, every expected test id run, no
failure, error or skip, and exit 0. Task code runs in the test process, so it can still
forge the report. The checker runs on Python 3.9 or later.
"""

import ast
import hashlib
import json
import os
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time

SOURCES = ("stats.py",)
# The SHA-256 of each test file of the starting repo, which the task says not to change.
FROZEN = {
    "test_stats.py": "99796fbfccc48252249e85a9fde102dc4c5a86ca1b849274d7604a626823ad25",
}
# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
OUTPUT_BYTES = 65_536
REPORT_BYTES = 1_048_576
TESTS = """
import json
import os
import sys
import unittest

NONCE, REPORT = sys.argv.pop(1), int(sys.argv.pop(1))
os.set_inheritable(REPORT, False)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stats import median


class Hidden(unittest.TestCase):
    def test_odd_count(self):
        self.assertEqual(median([3, 1, 2]), 2)
        self.assertEqual(median([5]), 5)
        self.assertEqual(median([9, 1, 5, 3, 7]), 5)
        self.assertEqual(median([1, 2, 100]), 2)
        self.assertEqual(median([100, 1, 2]), 2)

    def test_even_count(self):
        self.assertEqual(median([1, 2, 3, 4]), 2.5)
        self.assertEqual(median([4, 1, 3, 2]), 2.5)
        self.assertEqual(median([1, 2]), 1.5)
        self.assertEqual(median([-3, -1]), -2)
        self.assertEqual(median([10, 20, 30, 40, 50, 60]), 35)
        self.assertEqual(median([1, 2, 3, 100]), 2.5)
        self.assertEqual(median([100, 3, 1, 2]), 2.5)

    def test_empty(self):
        with self.assertRaises(ValueError):
            median([])

    def test_input_is_not_changed(self):
        values = [4, 1, 3, 2]
        median(values)
        self.assertEqual(values, [4, 1, 3, 2])


def flat(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flat(test)
        else:
            yield test


suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
ids = sorted(test.id() for test in flat(suite))
result = unittest.TextTestRunner(verbosity=2).run(suite)
bad = result.failures + result.errors + result.skipped
report = {
    "nonce": NONCE,
    "tests": ids,
    "run": result.testsRun,
    "failed": sorted({test.id() for test, _ in bad} | {t.id() for t in result.unexpectedSuccesses}),
}
with os.fdopen(REPORT, "w") as stream:
    json.dump(report, stream)
"""


def expected_tests():
    """The ids of the test methods in TESTS, read from this file, not from task code."""
    return sorted(
        "__main__." + node.name + "." + item.name
        for node in ast.parse(TESTS).body
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test")
    )


def regular(repo, name):
    """The bytes of repo/name if it is a regular file and not a symbolic link, else None."""
    path = os.path.join(repo, name)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    with open(path, "rb") as stream:
        return stream.read()


def collect(process, report, output):
    """The report bytes and the kept output prefix. The report is None when the tests do
    not close the report pipe and exit within TEST_SECONDS, or when it is too large.

    The output pipe is drained while the tests run, so output never fills a disk or
    blocks the tests. Only the first OUTPUT_BYTES are kept.
    """
    end = time.monotonic() + TEST_SECONDS
    data, kept = b"", b""
    streams = [report, output]
    while report in streams or process.poll() is None:
        left = end - time.monotonic()
        if left <= 0:
            return None, kept
        for stream in select.select(streams, [], [], min(left, 0.1))[0] if streams else []:
            chunk = os.read(stream, 65_536)
            if not chunk:
                streams.remove(stream)
            elif stream == report:
                data += chunk
                if len(data) > REPORT_BYTES:
                    return None, kept
            else:
                kept += chunk[: max(0, OUTPUT_BYTES - len(kept))]
        if not streams:
            time.sleep(min(max(0.0, left), 0.05))
    return data, kept


def hidden_tests(work, nonce):
    """The exit code and parsed report of the hidden tests, or None, and their output."""
    for name in ("home", "tmp"):
        os.mkdir(os.path.join(work, name), 0o700)
    env = {
        "PATH": AGENT_PATH,
        "HOME": os.path.join(work, "home"),
        "TMPDIR": os.path.join(work, "tmp"),
        "LANG": "en_US.UTF-8",
    }
    python = shutil.which("python3", path=AGENT_PATH) or sys.executable
    report, report_writer = os.pipe()
    output, output_writer = os.pipe()
    process = None
    try:
        process = subprocess.Popen(
            [python, "-I", "-B", "hidden_check.py", nonce, str(report_writer)],
            cwd=os.path.join(work, "src"),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output_writer,
            stderr=output_writer,
            pass_fds=(report_writer,),
        )
        os.close(report_writer)
        os.close(output_writer)
        report_writer = output_writer = None
        data, kept = collect(process, report, output)
    finally:
        for stream in (report, output, report_writer, output_writer):
            if stream is not None:
                os.close(stream)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
    text = kept.decode(errors="replace")
    if data is None:
        return None, text
    try:
        return (process.returncode, json.loads(data.decode())), text
    except ValueError:
        return None, text


def main():
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print("usage: checker <repo>", file=sys.stderr)
        return 1
    repo = sys.argv[1]
    for name, expected in FROZEN.items():
        frozen = regular(repo, name)
        if frozen is None or hashlib.sha256(frozen).hexdigest() != expected:
            print("changed or missing test file: " + name, file=sys.stderr)
            return 1
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    work = tempfile.mkdtemp(prefix="aa-check-", dir=here)
    try:
        os.mkdir(os.path.join(work, "src"), 0o700)
        for name in SOURCES:
            source = regular(repo, name)
            if source is None:
                print("not a regular file: " + name, file=sys.stderr)
                return 1
            with open(os.path.join(work, "src", name), "wb") as stream:
                stream.write(source)
        with open(os.path.join(work, "src", "hidden_check.py"), "w") as stream:
            stream.write(TESTS)
        nonce = secrets.token_hex(16)
        found, text = hidden_tests(work, nonce)
        sys.stdout.write(text)
        if found is None:
            print("the hidden tests sent no report in time", file=sys.stderr)
            return 1
        code, report = found
        expected = expected_tests()
        passed = (
            code == 0
            and isinstance(report, dict)
            and report.get("nonce") == nonce
            and report.get("tests") == expected
            and report.get("run") == len(expected)
            and report.get("failed") == []
        )
        print("hidden tests: " + ("passed" if passed else "failed"), file=sys.stderr)
        return 0 if passed else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
