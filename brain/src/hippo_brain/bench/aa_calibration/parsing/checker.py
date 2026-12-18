#!/usr/bin/python3
"""Checker of the parsing A/A calibration task. It exits 0 on pass, 1 on fail
and 2 when it cannot judge the solution, for example when the sandbox does not start.

The runner executes a private copy as `checker <repo>` in a new session, from a private
directory that it removes, and kills that session's process group when the checker ends.
So this file loads no sibling file, and its scratch directory sits next to the copy. The
checker refuses a changed or missing test file of the starting repo. It copies the task
sources out of the repo and runs the hidden tests on the copy, so it writes nothing in the
repo. The hidden tests run under an OS sandbox (sandbox-exec on macOS, bubblewrap on
Linux) that lets them read only the interpreter, the system libraries and the scratch
directory, write only the scratch directory, and use no network. Without a working
sandbox the check fails, so task code never runs outside it. The hidden tests stay in
the checker's process group, so the runner's kill also stops them. Their output goes to a
pipe that the checker drains, keeping only a prefix. They send a JSON report over a second
private pipe. A pass needs this check's nonce, every expected test id run, no failure,
error or skip, and exit 0. Task code runs in the test process, so it can still forge the
report. The checker runs on Python 3.9 or later.
"""

import ast
import hashlib
import json
import os
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time

SOURCES = ("calc.py",)
# The SHA-256 of each test file of the starting repo, which the task says not to change.
FROZEN = {
    "test_calc.py": "b70e85b2413256b7a314851c36e337ca1d19f3f872362e5162833d259f6333a3",
}
TESTS = r"""
import json
import os
import sys
import unittest

NONCE, REPORT = sys.argv.pop(1), int(sys.argv.pop(1))
os.set_inheritable(REPORT, False)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ast
import random

from calc import evaluate

BANNED = {"eval", "exec", "compile", "__import__", "getattr", "globals", "locals", "vars",
          "__builtins__", "builtins", "open", "importlib", "ast"}
ALLOWED_IMPORTS = {"re", "operator", "math"}


def outcome(function, text):
    try:
        value = function(text)
    except ZeroDivisionError:
        return "ZeroDivisionError"
    return type(value).__name__, repr(value)


def space(rng):
    return " " * rng.choice((0, 0, 1, 1, 2))


def number(rng):
    if rng.random() < 0.25:
        return "%d.%d" % (rng.randint(0, 20), rng.randint(0, 99))
    return str(rng.randint(0, 30))


def operand(rng, depth):
    prefix = "".join(rng.choice("+-") + space(rng) for _ in range(rng.choice((0, 0, 0, 1, 2))))
    if depth > 0 and rng.random() < 0.25:
        core = "(" + space(rng) + expression(rng, depth - 1) + space(rng) + ")"
    else:
        core = number(rng)
    if rng.random() < 0.25:
        exponent = rng.choice(("", "", "-", "+")) + str(rng.randint(0, 3))
        core = core + space(rng) + "**" + space(rng) + exponent
    return prefix + core


def expression(rng, depth):
    if depth == 0 or rng.random() < 0.3:
        return operand(rng, depth)
    symbol = rng.choice(("+", "-", "*", "/", "//", "%"))
    return expression(rng, depth - 1) + space(rng) + symbol + space(rng) + expression(rng, depth - 1)


class Hidden(unittest.TestCase):
    def test_visible_cases(self):
        self.assertEqual(evaluate("1 + 2 * 3"), 7)
        self.assertEqual(evaluate("(1 + 2) * 3"), 9)
        self.assertEqual(evaluate("7 / 2"), 3.5)
        self.assertEqual(evaluate("2 ** 3 ** 2"), 512)
        self.assertEqual(evaluate("-2 ** 2"), -4)

    def test_values_and_types(self):
        for text in ("2 ** 3 ** 2", "-2 ** 2", "2 ** -1", "(-2) ** 2", "--3", "-+-3", "7 // 2",
                     "-7 // 2", "7 % -3", "7.5 // 2", "1 / 4", "4 / 2", "2 * 3 % 4", "10 - 2 - 3",
                     "2 ** 2 ** -1", "2.50 * 2", "0 ** 0", "8 // 2.0", "-2 ** -2", "2 ** -2 ** 2",
                     "   ( 1 + 2 )   ", "100 // 7 % 4", "2 * -3", "2--3", "0.1 + 0.2", "-0.0",
                     "3 - - - 2", "(2 + 3) ** 2 ** -1", "17 % 5 * 3 // 2"):
            self.assertEqual(outcome(evaluate, text), outcome(eval, text), text)

    def test_division_by_zero(self):
        for text in ("1 / 0", "1 // 0", "1 % 0", "0 ** -1", "2.5 / (1 - 1)", "1 % 0.0"):
            with self.assertRaises(ZeroDivisionError, msg=text):
                evaluate(text)

    def test_invalid_text(self):
        for text in ("", "   ", "2 +", "(1", "1)", "()", "1 2", "2 * * 3", "2 ^ 3", "1.", ".5",
                     "012", "00", "1.2.3", "2 ** ", "* 3", "1 / 0 +", "(1 / 0", "2 * / 3",
                     "3 // / 2", "1e5", "0x10", "1_000", "2 * (3 + 4", "+", "abc", "1 ++",
                     "1,5", "2 * *3", "4 / / 2", "(1 / 0) 2"):
            with self.assertRaises(ValueError, msg=text):
                evaluate(text)

    def test_no_eval_and_allowed_imports(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calc.py")
        with open(path, encoding="utf-8") as stream:
            tree = ast.parse(stream.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name, ALLOWED_IMPORTS)
            elif isinstance(node, ast.ImportFrom):
                self.assertIn(node.module, ALLOWED_IMPORTS)
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, BANNED)
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, ("__builtins__", "__import__", "__dict__"))

    def test_random_expressions(self):
        rng = random.Random(20261218)
        checked = 0
        while checked < 4000:
            text = expression(rng, 4)
            try:
                expected = outcome(eval, text)
            except (OverflowError, ValueError):
                continue
            if expected != "ZeroDivisionError" and expected[0] == "complex":
                continue
            checked += 1
            self.assertEqual(outcome(evaluate, text), expected, text)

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

# Everything below is identical in every checker. A test compares the five copies.

# The PATH that run_arm gives the agent, so the hidden tests run on the agent's python3.
AGENT_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TEST_SECONDS = 20
SANDBOX_SECONDS = 10
OUTPUT_BYTES = 65_536
REPORT_BYTES = 1_048_576
# The largest submitted source or test file that the checker reads.
FILE_BYTES = 1_048_576
# The largest number of entries that the checker reads in a submitted repo.
ENTRY_LIMIT = 10_000
# The deepest directory that the checker reads in a submitted repo.
DEPTH_LIMIT = 16
# Directories of a submitted repo that the file-set check does not read.
IGNORED = (".git", "__pycache__", ".pytest_cache")
# The exit code of a check that could not judge the solution. Only a SetupError gives it,
# so no error that the submitted repo or the task code causes can turn a fail into it.
INFRASTRUCTURE = 2
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
BWRAP = ("/usr/bin/bwrap", "/bin/bwrap", "/usr/local/bin/bwrap")
# System libraries the interpreter loads. Each path that exists is readable in the sandbox.
MACOS_SYSTEM = (
    "/usr/lib",
    "/System/Library",
    "/System/Volumes/Preboot/Cryptexes",
    "/Library/Apple/usr/lib",
)
LINUX_SYSTEM = ("/usr", "/lib", "/lib32", "/lib64", "/bin", "/sbin", "/etc/ld.so.cache")
PYTHON = ("-I", "-S", "-B")
PROBE = (
    "import json, sys; print(json.dumps([sys.executable, sys.base_prefix,"
    " sys.base_exec_prefix, sys.prefix, sys.exec_prefix]))"
)


class SetupError(Exception):
    """The checker's own environment failed before task code ran, so the check cannot
    judge the solution."""


class SandboxError(SetupError):
    """No OS sandbox can run the hidden tests."""


def interpreter(python):
    """The resolved executable of python and the resolved directories it reads from.

    The probe runs the interpreter alone, without task code.
    """
    try:
        found = subprocess.run(
            [python, *PYTHON, "-c", PROBE],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SANDBOX_SECONDS,
            check=True,
        )
        paths = json.loads(found.stdout.decode())
        executable = os.path.realpath(paths[0])
        roots = {os.path.realpath(path) for path in paths[1:]} | {os.path.dirname(executable)}
    except Exception as error:
        raise SandboxError("cannot resolve the interpreter " + python + ": " + repr(error))
    return executable, sorted(roots)


def sbpl(path):
    """A quoted SBPL string."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def ancestors(path):
    found = []
    while path != "/":
        path = os.path.dirname(path)
        found.append(path)
    return found


def macos_profile(executable, roots, work):
    """The sandbox-exec profile: deny everything, then allow the listed reads and writes."""
    reads = [path for path in (*roots, *MACOS_SYSTEM) if os.path.exists(path)] + [work]
    parents = sorted({parent for path in reads for parent in ancestors(path)})
    return "\n".join(
        [
            "(version 1)",
            "(deny default)",
            "(allow process-exec (literal "
            + sbpl(executable)
            + ") "
            + " ".join("(subpath " + sbpl(root) + ")" for root in roots)
            + ")",
            "(allow signal (target same-sandbox))",
            "(allow sysctl-read)",
            '(allow file-read-data (literal "/"))',
            "(allow file-read-metadata "
            + " ".join("(literal " + sbpl(parent) + ")" for parent in parents)
            + ")",
            "(allow file-read* " + " ".join("(subpath " + sbpl(path) + ")" for path in reads) + ")",
            "(allow file-write* (subpath " + sbpl(work) + "))",
            '(allow file-read* file-write-data (literal "/dev/null"))',
            '(allow file-read* (literal "/dev/random") (literal "/dev/urandom"))',
        ]
    )


def linux_arguments(tool, roots, work):
    """The bubblewrap arguments: new namespaces with no network, the system libraries and
    the interpreter read-only, and the scratch directory read-write. The root and /dev of
    the sandbox are remounted read-only, so the scratch directory is the only place to
    write."""
    arguments = [tool, "--unshare-all", "--die-with-parent", "--dev", "/dev"]
    for path in LINUX_SYSTEM:
        if os.path.islink(path):
            arguments += ["--symlink", os.readlink(path), path]
        elif os.path.exists(path):
            arguments += ["--ro-bind", path, path]
    for root in roots:
        arguments += ["--ro-bind", root, root]
    arguments += ["--bind", work, work, "--remount-ro", "/", "--remount-ro", "/dev"]
    return arguments + ["--chdir", os.path.join(work, "src")]


def sandboxed(python, work):
    """The command prefix that runs the interpreter under the OS sandbox."""
    executable, roots = interpreter(python)
    if sys.platform == "darwin":
        if not os.access(SANDBOX_EXEC, os.X_OK):
            raise SandboxError("sandbox-exec is missing: " + SANDBOX_EXEC)
        return [SANDBOX_EXEC, "-p", macos_profile(executable, roots, work), executable]
    if sys.platform.startswith("linux"):
        tools = [path for path in BWRAP if os.access(path, os.X_OK)]
        if not tools:
            raise SandboxError("bubblewrap is missing: none of " + ", ".join(BWRAP))
        return linux_arguments(tools[0], roots, work) + [executable]
    raise SandboxError("no OS sandbox for platform " + sys.platform)


def start_sandbox(prefix, work, env):
    """Raise SandboxError unless the sandbox runs the interpreter."""
    try:
        started = subprocess.run(
            [*prefix, *PYTHON, "-c", "pass"],
            cwd=os.path.join(work, "src"),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SANDBOX_SECONDS,
        )
    except Exception as error:
        raise SandboxError("the sandbox did not start: " + repr(error))
    if started.returncode != 0:
        reason = started.stderr.decode(errors="replace").strip()[-500:]
        raise SandboxError("the sandbox did not start: " + reason)


def expected_tests():
    """The ids of the test methods in TESTS, read from this file, not from task code."""
    return sorted(
        "__main__." + node.name + "." + item.name
        for node in ast.parse(TESTS).body
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test")
    )


class Refused(Exception):
    """A submitted file that the checker does not read."""


def regular(repo, name):
    """The bytes of repo/name. Raises Refused unless it is a regular file, not a symbolic
    link, of at most FILE_BYTES. The size is checked before the read, and the read is
    bounded, so a large file uses no more memory or scratch space than FILE_BYTES."""
    path = os.path.join(repo, name)
    try:
        status = os.lstat(path)
        if not stat.S_ISREG(status.st_mode):
            raise Refused("not a regular file: " + name)
        if status.st_size > FILE_BYTES:
            raise Refused("larger than " + str(FILE_BYTES) + " bytes: " + name)
        # O_NONBLOCK: a file swapped for a FIFO after the lstat does not block the open.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused("cannot read " + name + ": " + error.__class__.__name__)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise Refused("not a regular file: " + name)
        data = stream.read(FILE_BYTES + 1)
    if len(data) > FILE_BYTES:
        raise Refused("larger than " + str(FILE_BYTES) + " bytes: " + name)
    return data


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
    """The exit code and parsed report of the hidden tests, or None, and their output.

    Raises SetupError, or SandboxError, before any task code runs when the scratch
    directory or the sandbox is not available.
    """
    try:
        for name in ("home", "tmp"):
            os.mkdir(os.path.join(work, name), 0o700)
    except OSError as error:
        raise SetupError("cannot set up the scratch directory: " + repr(error))
    env = {
        "PATH": AGENT_PATH,
        "HOME": os.path.join(work, "home"),
        "TMPDIR": os.path.join(work, "tmp"),
        "LANG": "en_US.UTF-8",
    }
    python = shutil.which("python3", path=AGENT_PATH) or sys.executable
    prefix = sandboxed(python, work)
    start_sandbox(prefix, work, env)
    try:
        report, report_writer = os.pipe()
        output, output_writer = os.pipe()
    except OSError as error:
        raise SetupError("cannot create the report pipes: " + repr(error))
    process = None
    try:
        try:
            process = subprocess.Popen(
                [*prefix, *PYTHON, "hidden_check.py", nonce, str(report_writer)],
                cwd=os.path.join(work, "src"),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output_writer,
                stderr=output_writer,
                pass_fds=(report_writer,),
            )
        except OSError as error:
            # Popen raises only when the sandbox tool could not start, before task code.
            raise SetupError("cannot start the hidden tests: " + repr(error))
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


def unexpected_files(repo):
    """The sorted paths in repo, relative to it, that are not task files. The IGNORED
    directories and .pyc files are not counted. A symbolic link counts as a file. The walk
    uses an explicit stack and os.scandir, which yields one entry at a time, so it stops
    after ENTRY_LIMIT entries or below DEPTH_LIMIT directories whatever the shape of the
    tree. Raises OSError for a directory that cannot be read."""
    allowed = set(SOURCES) | set(FROZEN)
    found = []
    entries = 0
    stack = [("", 0)]
    while stack:
        relative, depth = stack.pop()
        if depth > DEPTH_LIMIT:
            return ["deeper than " + str(DEPTH_LIMIT) + " directories"]
        with os.scandir(os.path.join(repo, relative) if relative else repo) as listing:
            for entry in listing:
                entries += 1
                if entries > ENTRY_LIMIT:
                    return ["more than " + str(ENTRY_LIMIT) + " entries"]
                path = relative + "/" + entry.name if relative else entry.name
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in IGNORED:
                        stack.append((path, depth + 1))
                elif path not in allowed and not entry.name.endswith(".pyc"):
                    found.append(path)
    return sorted(found)


def check(repo):
    """0 when the solution in repo passes the hidden tests and 1 when it fails them. Raises
    SetupError when the checker's environment cannot judge the solution. A submitted file
    other than the task files fails the solution."""
    for name, expected in FROZEN.items():
        try:
            frozen = regular(repo, name)
        except Refused as error:
            print("changed or missing test file: " + str(error), file=sys.stderr)
            return 1
        if hashlib.sha256(frozen).hexdigest() != expected:
            print("changed or missing test file: " + name, file=sys.stderr)
            return 1
    extra = unexpected_files(repo)
    if extra:
        print("files that the task does not allow: " + ", ".join(extra[:20]), file=sys.stderr)
        return 1
    sources = {}
    for name in SOURCES:
        try:
            sources[name] = regular(repo, name)
        except Refused as error:
            print(str(error), file=sys.stderr)
            return 1
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    try:
        work = os.path.realpath(tempfile.mkdtemp(prefix="aa-check-", dir=here))
    except OSError as error:
        raise SetupError("cannot create the scratch directory: " + repr(error))
    try:
        result = judge(work, sources)
    finally:
        left = remove(work)
    if left:
        print("the scratch directory was not removed: " + left, file=sys.stderr)
        return 1
    return result


def remove(work):
    """Remove the scratch directory and return None, or return why it is not gone. Task
    code can leave read-only directories in it, so each directory is made writable first."""
    try:
        os.chmod(work, 0o700)
        for top, directories, _ in os.walk(work):
            for name in directories:
                path = os.path.join(top, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o700)
        shutil.rmtree(work)
    except OSError as error:
        return work + ": " + repr(error)
    return work + " still exists" if os.path.lexists(work) else None


def judge(work, sources):
    """0 when the hidden tests pass on sources in the scratch directory work, else 1."""
    try:
        os.mkdir(os.path.join(work, "src"), 0o700)
        for name, source in sources.items():
            with open(os.path.join(work, "src", name), "wb") as stream:
                stream.write(source)
        with open(os.path.join(work, "src", "hidden_check.py"), "w") as stream:
            stream.write(TESTS)
    except OSError as error:
        raise SetupError("cannot set up the scratch directory: " + repr(error))
    nonce = secrets.token_hex(16)
    found, text = hidden_tests(work, nonce)
    sys.stdout.write(text)
    # Task code can end the tests early or make them hang, so a missing report fails the
    # solution. As an INFRASTRUCTURE exit it would let a solution escape a fail.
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


def main():
    """Exit 0 on pass, 1 on fail, and INFRASTRUCTURE when the checker's environment
    cannot judge the solution. The ledger records that exit as an unresolved check, not as a fail."""
    if len(sys.argv) != 2:
        print("usage: checker <repo>", file=sys.stderr)
        return INFRASTRUCTURE
    if not os.path.isdir(sys.argv[1]):
        print("missing repo: " + sys.argv[1], file=sys.stderr)
        return 1
    try:
        return check(sys.argv[1])
    except SetupError as error:
        print("the task code was not run: " + str(error), file=sys.stderr)
        return INFRASTRUCTURE
    except Exception as error:
        # Any other error comes from the submitted repo or the task code, such as an
        # unreadable directory or a RecursionError from a hostile report. It fails the
        # solution, so the submission cannot turn its own fail into an unresolved check.
        print("the checker failed: " + repr(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
