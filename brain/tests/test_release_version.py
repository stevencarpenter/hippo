import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/check_release_version.py"
check_release_version = runpy.run_path(str(SCRIPT))["check_release_version"]


@pytest.fixture
def release_tree(tmp_path):
    (tmp_path / "brain").mkdir()
    files = {
        "Cargo.toml": '[workspace.package]\nversion = "1.2.3"\n',
        "brain/pyproject.toml": '[project]\nversion = "1.2.3"\n',
        "Cargo.lock": (
            '[[package]]\nname = "hippo-core"\nversion = "1.2.3"\n'
            '[[package]]\nname = "hippo-daemon"\nversion = "1.2.3"\n'
            '[[package]]\nname = "third-party"\nversion = "9.9.9"\n'
        ),
        "brain/uv.lock": '[[package]]\nname = "hippo-brain"\nversion = "1.2.3"\n',
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    return tmp_path


def test_matching_release_versions(release_tree):
    assert check_release_version(release_tree, "v1.2.3") == "1.2.3"


@pytest.mark.parametrize(
    "tag", ["1.2.3", "v1.2", "v01.2.3", "v1.2.3-test", "v1.2.3+build", "v1.2.3\n"]
)
def test_rejects_unsupported_tag(release_tree, tag):
    with pytest.raises(ValueError, match="stable release tag"):
        check_release_version(release_tree, tag)


@pytest.mark.parametrize(
    "filename, package",
    [
        ("Cargo.toml", None),
        ("brain/pyproject.toml", None),
        ("Cargo.lock", "hippo-core"),
        ("Cargo.lock", "hippo-daemon"),
        ("brain/uv.lock", "hippo-brain"),
    ],
)
def test_rejects_stale_package_version(release_tree, filename, package):
    path = release_tree / filename
    prefix = f'name = "{package}"\n' if package else ""
    path.write_text(
        path.read_text().replace(prefix + 'version = "1.2.3"', prefix + 'version = "1.2.2"')
    )
    with pytest.raises(ValueError, match="(do|does) not match"):
        check_release_version(release_tree, "v1.2.3")


@pytest.mark.parametrize("duplicate", [False, True])
def test_rejects_missing_or_duplicate_lock_package(release_tree, duplicate):
    path = release_tree / "Cargo.lock"
    entry = '[[package]]\nname = "hippo-daemon"\nversion = "1.2.3"\n'
    content = path.read_text()
    path.write_text(content + entry if duplicate else content.replace(entry, ""))
    with pytest.raises(ValueError, match="hippo-daemon"):
        check_release_version(release_tree, "v1.2.3")


def standalone_script(release_tree):
    script = release_tree / "scripts/check_release_version.py"
    script.parent.mkdir()
    script.write_bytes(SCRIPT.read_bytes())
    shared = release_tree / "brain/src/hippo_brain/release_version.py"
    shared.parent.mkdir(parents=True)
    shared.write_bytes(
        (SCRIPT.parents[1] / "brain/src/hippo_brain/release_version.py").read_bytes()
    )
    return script


@pytest.mark.parametrize(
    "filename, content",
    [
        ("Cargo.toml", 'workspace = "1.2.3"\n'),
        ("brain/pyproject.toml", "project = 5\n"),
        ("Cargo.lock", 'package = "hippo-core"\n'),
        ("brain/uv.lock", "package = [1]\n"),
    ],
)
def test_standalone_cli_reports_a_wrong_manifest_shape_without_a_traceback(
    release_tree, tmp_path, filename, content
):
    script = standalone_script(release_tree)
    (release_tree / filename).write_text(content)
    failed = subprocess.run(
        [sys.executable, "-I", "-S", str(script), "v1.2.3"],
        cwd=tmp_path.parent,
        capture_output=True,
        text=True,
    )
    assert failed.returncode == 1 and not failed.stdout
    assert failed.stderr.startswith("Release version validation failed: ")
    assert "Traceback" not in failed.stderr


def test_standalone_cli_needs_no_brain_installation_and_ignores_cwd(release_tree, tmp_path):
    script = standalone_script(release_tree)
    command = [sys.executable, "-I", "-S", str(script)]
    result = subprocess.run(
        [*command, "v1.2.3"], cwd=tmp_path.parent, capture_output=True, text=True
    )
    assert result.returncode == 0 and not result.stderr
    assert result.stdout == "Release 1.2.3: manifests and lockfiles match\n"
    failed = subprocess.run(
        [*command, "v1.2.4"], cwd=tmp_path.parent, capture_output=True, text=True
    )
    assert failed.returncode == 1 and not failed.stdout
    assert "Cargo.toml: version '1.2.3' does not match v1.2.4" in failed.stderr
