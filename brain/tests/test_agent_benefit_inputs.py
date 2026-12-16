"""The guarded cohort input readers and the Git link check. Authored dummy files only."""

import hashlib
import os
import shutil
import subprocess

import pytest

from hippo_brain.bench import agent_benefit_inputs as inputs
from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench import agent_benefit_trial_relay as integration
from tests.test_trial_cohort_admission import identity, read_spy


@pytest.fixture
def login(tmp_path):
    home = tmp_path / "login"
    home.mkdir(mode=0o700)
    (home / "auth.json").write_text("{}")
    (home / "auth.json").chmod(0o600)
    return home


def swapped_codex_home(tmp_path):
    """A run root whose codex-home is a symbolic link to a copy with the same config."""
    root = tmp_path / "run"
    (root / "codex-home").mkdir(parents=True)
    (root / "codex-home/config.toml").write_text('model = "authored"\n')
    shutil.copytree(root / "codex-home", tmp_path / "elsewhere")
    shutil.rmtree(root / "codex-home")
    (root / "codex-home").symlink_to(tmp_path / "elsewhere")
    return root


def test_a_symlinked_directory_component_is_not_traversed(tmp_path):
    root = swapped_codex_home(tmp_path)
    assert inputs.read_beneath(root, "codex-home/config.toml", lambda s: s.read()) is None
    assert inputs.read_beneath(tmp_path, "elsewhere/config.toml", lambda s: s.read()) == (
        b'model = "authored"\n'
    )


def test_a_configuration_template_through_a_swapped_codex_home_is_refused(tmp_path, monkeypatch):
    """Expected: the template read does not depend on a path check that a swap can follow.

    The realpath stub stands for a swap that lands after a path check.
    """
    root = swapped_codex_home(tmp_path)
    digest = hashlib.sha256((tmp_path / "elsewhere/config.toml").read_bytes()).hexdigest()
    monkeypatch.setattr(os.path, "realpath", lambda path, **_: str(path))
    with pytest.raises(ValueError, match="invalid trial request transport"):
        integration._template({"root": str(root), "hashes": {"codex-home/config.toml": digest}})


def test_read_beneath_reads_no_byte_of_a_refused_identity(tmp_path, login, monkeypatch):
    reads = read_spy(monkeypatch)
    with inputs.refusing({identity(login / "auth.json")}):
        assert inputs.read_beneath(login.parent, "login/auth.json", lambda s: s.read()) is None
    assert identity(login / "auth.json") not in reads


def git_repo_with_linked_head(tmp_path, login):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".git/HEAD").unlink()
    (repo / ".git/HEAD").symlink_to(login / "auth.json")
    return repo


def test_git_does_not_run_on_a_repo_whose_git_directory_holds_a_link(tmp_path, login, monkeypatch):
    """Expected: a .git/HEAD link to the login is refused before Git starts, by lstat only."""
    repo = git_repo_with_linked_head(tmp_path, login)
    reads = read_spy(monkeypatch)
    monkeypatch.setattr(
        trial.subprocess, "Popen", lambda *a, **k: pytest.fail("Git must not start")
    )
    with pytest.raises(ValueError, match="must hold no symbolic link"):
        trial._hardened_git(repo, "rev-parse", "HEAD")
    with inputs.refusing({identity(login / "auth.json")}):
        state = trial._checkout_state(repo)
        definition = {"root": str(tmp_path), "head": "authored-head"}
        assert trial._checkout_unchanged(definition, state, float("inf")) is False
    assert identity(login / "auth.json") not in reads


def test_a_nested_link_in_the_git_directory_is_found(tmp_path, login):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert trial._git_holds_link(repo) is False
    (repo / ".git/refs/heads/main").symlink_to(login / "auth.json")
    assert trial._git_holds_link(repo) is True
