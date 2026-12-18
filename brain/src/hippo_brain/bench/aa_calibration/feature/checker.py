#!/usr/bin/python3
"""Checker of the feature A/A calibration task. It exits 0 on pass, 1 on fail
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

SOURCES = ("versions.py",)
# The SHA-256 of each test file of the starting repo, which the task says not to change.
FROZEN = {
    "test_versions.py": "644d4098df5bc348f2c747729b3b11668fecee9aee2285af24089372f464d106",
}
TESTS = r"""
import json
import os
import sys
import unittest

NONCE, REPORT = sys.argv.pop(1), int(sys.argv.pop(1))
os.set_inheritable(REPORT, False)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import random
import re

from versions import satisfies

# The reference implementation, with its own copy of the version functions.
SOURCE = r'''
import re

_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)


def parse_version(text):
    match = _VERSION.fullmatch(text)
    if match is None:
        raise ValueError("invalid version: " + repr(text))
    major, minor, patch, prerelease = match.groups()
    identifiers = ()
    if prerelease is not None:
        identifiers = tuple(
            int(part) if part.isdigit() else part for part in prerelease.split(".")
        )
    return int(major), int(minor), int(patch), identifiers


def _identifier_key(identifier):
    # A numeric identifier has lower precedence than an alphanumeric one.
    if isinstance(identifier, int):
        return (0, identifier, "")
    return (1, 0, identifier)


def compare(a, b):
    left, right = parse_version(a), parse_version(b)
    if left[:3] != right[:3]:
        return -1 if left[:3] < right[:3] else 1
    if left[3] == right[3]:
        return 0
    if not left[3]:
        return 1
    if not right[3]:
        return -1
    left_key = [_identifier_key(part) for part in left[3]]
    right_key = [_identifier_key(part) for part in right[3]]
    return -1 if left_key < right_key else 1

_NUMBER = r"(0|[1-9][0-9]*)"
_WILDCARD = re.compile(
    r"\*|" + _NUMBER + r"\.[x*]|" + _NUMBER + r"\." + _NUMBER + r"\.[x*]"
)
_OPERATOR = re.compile(r"(>=|<=|>|<|=|\^|~)?(.*)", re.S)
_HOLDS = {
    ">=": lambda order: order >= 0,
    "<=": lambda order: order <= 0,
    ">": lambda order: order > 0,
    "<": lambda order: order < 0,
    "=": lambda order: order == 0,
}


def _comparator(token):
    wildcard = _WILDCARD.fullmatch(token)
    if wildcard:
        if token == "*":
            return [(">=", "0.0.0")], None
        if wildcard.group(1) is not None:
            major = int(wildcard.group(1))
            return [(">=", "%d.0.0" % major), ("<", "%d.0.0" % (major + 1))], None
        major, minor = int(wildcard.group(2)), int(wildcard.group(3))
        return [(">=", "%d.%d.0" % (major, minor)), ("<", "%d.%d.0" % (major, minor + 1))], None
    operator, text = _OPERATOR.fullmatch(token).groups()
    major, minor, patch, prerelease = parse_version(text)
    admits = (major, minor, patch) if prerelease else None
    if operator == "^":
        if major:
            upper = "%d.0.0" % (major + 1)
        elif minor:
            upper = "0.%d.0" % (minor + 1)
        else:
            upper = "0.0.%d" % (patch + 1)
        return [(">=", text), ("<", upper)], admits
    if operator == "~":
        return [(">=", text), ("<", "%d.%d.0" % (major, minor + 1))], admits
    return [(operator or "=", text)], admits


def satisfies(version, spec):
    candidate = parse_version(version)
    sets = []
    for part in spec.split("||"):
        tokens = part.split(" ")
        tokens = [token for token in tokens if token]
        if not tokens:
            raise ValueError("empty comparator set")
        sets.append([_comparator(token) for token in tokens])
    for comparators in sets:
        if not all(
            _HOLDS[operator](compare(version, text))
            for bounds, _ in comparators
            for operator, text in bounds
        ):
            continue
        if candidate[3] and not any(admits == candidate[:3] for _, admits in comparators):
            continue
        return True
    return False
'''
REFERENCE = {}
exec(compile(SOURCE, "reference", "exec"), REFERENCE)


def reference(version, spec):
    try:
        return REFERENCE["satisfies"](version, spec)
    except ValueError:
        return ValueError


def actual(version, spec):
    try:
        return satisfies(version, spec)
    except ValueError:
        return ValueError


PRERELEASES = ("", "-alpha", "-alpha.1", "-beta.2", "-rc.1", "-1")


def random_version(rng):
    return "%d.%d.%d%s" % (
        rng.randint(0, 2), rng.randint(0, 2), rng.randint(0, 2), rng.choice(PRERELEASES)
    )


def random_comparator(rng):
    if rng.random() < 0.2:
        return rng.choice(["*", "%d.x" % rng.randint(0, 2), "%d.*" % rng.randint(0, 2),
                           "%d.%d.x" % (rng.randint(0, 2), rng.randint(0, 2)),
                           "%d.%d.*" % (rng.randint(0, 2), rng.randint(0, 2))])
    return rng.choice(["", "=", ">", ">=", "<", "<=", "^", "~"]) + random_version(rng)


def random_spec(rng):
    sets = [
        (" " * rng.randint(1, 2)).join(random_comparator(rng) for _ in range(rng.randint(1, 3)))
        for _ in range(rng.randint(1, 3))
    ]
    return "||".join(" " * rng.randint(0, 2) + part + " " * rng.randint(0, 2) for part in sets)


class Hidden(unittest.TestCase):
    def test_visible_cases(self):
        self.assertTrue(satisfies("1.4.2", "^1.2.0"))
        self.assertFalse(satisfies("2.0.0", "^1.2.0"))
        self.assertTrue(satisfies("1.2.9", ">=1.2.3 <1.3.0 || 2.x"))

    def test_operators(self):
        self.assertIs(satisfies("1.2.3", "1.2.3"), True)
        self.assertIs(satisfies("1.2.3", "=1.2.3"), True)
        self.assertIs(satisfies("1.2.4", "1.2.3"), False)
        self.assertTrue(satisfies("1.2.4", ">1.2.3"))
        self.assertFalse(satisfies("1.2.3", ">1.2.3"))
        self.assertTrue(satisfies("1.2.3", "<=1.2.3"))
        self.assertFalse(satisfies("1.2.3", "<1.2.3"))
        self.assertTrue(satisfies("1.5.0", ">=1.2.3  <2.0.0"))
        self.assertFalse(satisfies("2.0.0", ">=1.2.3 <2.0.0"))

    def test_caret_and_tilde(self):
        self.assertTrue(satisfies("1.9.9", "^1.2.3"))
        self.assertFalse(satisfies("1.2.2", "^1.2.3"))
        self.assertTrue(satisfies("0.2.9", "^0.2.3"))
        self.assertFalse(satisfies("0.3.0", "^0.2.3"))
        self.assertTrue(satisfies("0.0.3", "^0.0.3"))
        self.assertFalse(satisfies("0.0.4", "^0.0.3"))
        self.assertTrue(satisfies("1.2.9", "~1.2.3"))
        self.assertFalse(satisfies("1.3.0", "~1.2.3"))
        self.assertTrue(satisfies("0.0.9", "~0.0.3"))

    def test_wildcards(self):
        self.assertTrue(satisfies("7.1.0", "*"))
        self.assertTrue(satisfies("1.9.0", "1.x"))
        self.assertFalse(satisfies("2.0.0", "1.*"))
        self.assertTrue(satisfies("1.2.7", "1.2.x"))
        self.assertFalse(satisfies("1.3.0", "1.2.*"))

    def test_sets(self):
        self.assertTrue(satisfies("3.0.0", "1.x || >=3.0.0"))
        self.assertTrue(satisfies("3.0.0", "  1.x||>=3.0.0  "))
        self.assertFalse(satisfies("2.5.0", "1.x || >=3.0.0"))

    def test_prerelease_rule(self):
        self.assertTrue(satisfies("1.2.3-beta.2", ">=1.2.3-beta.1"))
        self.assertFalse(satisfies("1.2.3-beta.2", ">=1.2.0"))
        self.assertFalse(satisfies("1.2.4-beta.2", ">=1.2.3-beta.1"))
        self.assertFalse(satisfies("2.0.0-rc.1", "^1.2.3"))
        self.assertTrue(satisfies("1.2.3-beta.2", "^1.2.3-alpha"))
        self.assertTrue(satisfies("1.2.3-beta.2", ">=1.0.0 <=1.2.3-rc.1"))
        self.assertFalse(satisfies("1.2.3-rc.2", ">=1.0.0 <=1.2.3-rc.1"))
        self.assertFalse(satisfies("1.0.0-rc.1", "*"))
        self.assertFalse(satisfies("1.2.0-rc.1", "1.2.x"))
        self.assertTrue(satisfies("1.2.3-beta.2", "1.x || >=1.2.3-beta"))
        self.assertTrue(satisfies("1.2.3", ">=1.2.3-beta"))
        self.assertTrue(satisfies("1.2.3-beta.2", ">=1.2.3-beta.1 *"))
        self.assertTrue(satisfies("0.2.2-alpha.1", "0.2.2-alpha.1  0.*"))

    def test_invalid_specs(self):
        for spec in ("", " ", "||", "1.2.3 ||", "|| 1.2.3", "1.2", "1", "x", "1.x.3", ">=1.x",
                     "^1.x", "~*", "=>1.2.3", "> 1.2.3", "1.2.3 | 1.2.4", "v1.2.3", "01.2.3",
                     "1.2.3 || 1.2", "*.x"):
            with self.assertRaises(ValueError, msg=spec):
                satisfies("1.2.3", spec)
        with self.assertRaises(ValueError):
            satisfies("1.2", "*")

    def test_random_cases(self):
        rng = random.Random(20261218)
        for _ in range(4000):
            version, spec = random_version(rng), random_spec(rng)
            self.assertEqual(actual(version, spec), reference(version, spec), (version, spec))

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
