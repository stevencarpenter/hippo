"""Opt-in: runs the installed Codex once through the cohort relay under a loopback sandbox.

Set HIPPO_CODEX_ROUTE_PROBE=1 to run it. It needs a codex executable on PATH.
"""

import os
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("HIPPO_CODEX_ROUTE_PROBE") != "1" or shutil.which("codex") is None,
    reason="set HIPPO_CODEX_ROUTE_PROBE=1 with codex on PATH to run the Codex route probe",
)


def test_codex_stays_on_loopback_and_keeps_its_login():
    done = subprocess.run(
        [sys.executable, "-m", "hippo_brain.bench.codex_route_probe"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stdout + done.stderr
