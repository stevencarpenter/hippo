"""Check one frozen metadata invariant, not overall or within-budget task completion."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import tomllib
from contextlib import ExitStack
from pathlib import Path

from hippo_brain import release_version
from hippo_brain.bench.agent_benefit_packets import audit
from hippo_brain.bench.agent_benefit_study import require
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import digest

VERSION = "task-artifact-check-v1"
KIND = "release-version-v1"
FILES = release_version.RELEASE_METADATA_FILES
MAX_FILE_BYTES = 2_000_000
MAX_MANIFEST_BYTES = 8_000_000
BASE = {
    "Cargo.toml": '[workspace.package]\nversion = "1.2.3"\n',
    "brain/pyproject.toml": '[project]\nversion = "1.2.3"\n',
    "Cargo.lock": '[[package]]\nname = "hippo-core"\nversion = "1.2.3"\n[[package]]\nname = "hippo-daemon"\nversion = "1.2.3"\n[[package]]\nname = "other"\nversion = "9.9.9"\n',
    "brain/uv.lock": '[[package]]\nname = "hippo-brain"\nversion = "1.2.3"\n',
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _controls() -> list[dict]:
    cases = [{"name": "consistent", "files": dict(BASE), "tag": "v1.2.3", "outcome": "pass"}]
    cases.append(
        {
            "name": "other_target",
            "files": {p: s.replace("1.2.3", "7.8.9") for p, s in BASE.items()},
            "tag": "v7.8.9",
            "outcome": "pass",
        }
    )
    for filename, package in (
        ("Cargo.toml", None),
        ("brain/pyproject.toml", None),
        ("Cargo.lock", "hippo-core"),
        ("Cargo.lock", "hippo-daemon"),
        ("brain/uv.lock", "hippo-brain"),
    ):
        files = dict(BASE)
        prefix = f'name = "{package}"\n' if package else ""
        files[filename] = files[filename].replace(
            prefix + 'version = "1.2.3"', prefix + 'version = "1.2.2"'
        )
        cases.append(
            {
                "name": f"stale:{filename}:{package}",
                "files": files,
                "tag": "v1.2.3",
                "outcome": "fail",
            }
        )
    for filename, package in (
        ("Cargo.lock", "hippo-core"),
        ("Cargo.lock", "hippo-daemon"),
        ("brain/uv.lock", "hippo-brain"),
    ):
        entry = f'[[package]]\nname = "{package}"\nversion = "1.2.3"\n'
        for duplicate in (False, True):
            files = dict(BASE)
            files[filename] = (
                files[filename] + entry if duplicate else files[filename].replace(entry, "")
            )
            cases.append(
                {
                    "name": f"membership:{package}:{duplicate}",
                    "files": files,
                    "tag": "v1.2.3",
                    "outcome": "fail",
                }
            )
    for malformed in ("[invalid", "package = true\n", '[[package]]\nname = "hippo-core"\n'):
        cases.append(
            {
                "name": "malformed:" + malformed,
                "files": {**BASE, "Cargo.lock": malformed},
                "tag": "v1.2.3",
                "outcome": "fail",
            }
        )
    return cases


def checker_identity() -> dict:
    """Observed source/runtime identities, not a complete dependency attestation."""
    parser_root = Path(tomllib.__file__).parent
    parser = {p.name: _sha(p.read_bytes()) for p in sorted(parser_root.glob("*.py"))}
    require(bool(parser), "checker identity unavailable")
    dependencies = {
        function.__module__: _sha(Path(sys.modules[function.__module__].__file__).read_bytes())
        for function in (audit, require, external_path, digest)
    }
    identity = {
        "version": KIND,
        "source_sha256": _sha(Path(release_version.__file__).read_bytes()),
        "adapter_sha256": _sha(Path(__file__).read_bytes()),
        "controls_sha256": digest(_controls()),
        "application_dependencies_sha256": digest(dependencies),
        "runtime_description_sha256": digest(
            {
                "python": sys.version,
                "implementation": sys.implementation.name,
                "executable": _sha(Path(sys.executable).resolve().read_bytes()),
                "tomllib": parser,
            }
        ),
    }
    return {**identity, "fingerprint": digest(identity)}


def _read_private(root: Path, name: str, limit: int) -> bytes:
    """Read bounded regular files through private, non-symlink directory descriptors."""
    parts = name.split("/")
    require(all(p not in ("", ".", "..") for p in parts), "invalid artifact path")
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        for component in [None, *parts[:-1]]:
            if component is not None:
                directory = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                stack.callback(os.close, directory)
            info = os.fstat(directory)
            require(
                info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                "invalid artifact directory",
            )
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        require(
            stat.S_ISREG(before.st_mode)
            and before.st_uid == os.getuid()
            and stat.S_IMODE(before.st_mode) == 0o600
            and before.st_size <= limit,
            "invalid artifact file",
        )
        stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
        raw = stream.read(limit + 1)
        after = os.fstat(fd)
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode")
        require(
            len(raw) == before.st_size
            and all(getattr(before, field) == getattr(after, field) for field in fields),
            "changed artifact file",
        )
        return raw


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate artifact key")
        result[key] = value
    return result


def _declaration(manifest: dict) -> dict:
    require(isinstance(manifest["rubric"], dict), "invalid artifact rubric")
    spec = manifest["rubric"].get("artifact_check")
    require(
        isinstance(spec, dict) and set(spec) == {"kind", "item_id", "tag", "checker_hash"},
        "invalid artifact check specification",
    )
    require(spec["kind"] == KIND, "unsupported artifact check")
    require(
        isinstance(spec["tag"], str)
        and len(spec["tag"]) <= 128
        and re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", spec["tag"])
        is not None,
        "invalid artifact target",
    )
    require(
        isinstance(spec["checker_hash"], str)
        and re.fullmatch(r"[0-9a-f]{64}", spec["checker_hash"]) is not None,
        "invalid checker identity",
    )
    require(
        isinstance(spec["item_id"], str)
        and 0 < len(spec["item_id"]) <= 120
        and bool(spec["item_id"].strip()),
        "invalid artifact criterion",
    )
    items = [item for item in manifest["rubric"]["items"] if item["id"] == spec["item_id"]]
    require(len(items) == 1 and items[0].get("check") == KIND, "artifact criterion not declared")
    return spec


def _snapshot(root: Path, submission: str) -> tuple[dict, dict, dict[str, bytes], str | None]:
    try:
        require(not Path(root).is_symlink(), "artifact directory symlink forbidden")
        root = external_path(root)
        raw_manifest = _read_private(root, "manifest.json", MAX_MANIFEST_BYTES)
        manifest = json.loads(raw_manifest, object_pairs_hook=_unique_object)
        entries = manifest["files"]
        require(
            len({entry["path"] for entry in entries}) == len(entries), "duplicate artifact entries"
        )
        spec = _declaration(manifest)
        evidence = audit(root, artifact_metadata=True)
        require(
            evidence["packet_hash"] == manifest["packet_hash"]
            and evidence["rubric_hash"] == manifest["rubric_hash"],
            "changed artifact packet",
        )
        reason = None if evidence["complete_for_artifact_check"] else "packet_evidence_incomplete"
        files = {}
        by_path = {entry["path"]: entry for entry in entries}
        for name in FILES:
            key = f"inputs/candidate/{submission}/{name}"
            entry = by_path.get(key)
            if entry is None:
                reason = reason or "candidate_evidence_missing"
                continue
            if entry["redacted"] is not False:
                reason = reason or "candidate_evidence_redacted"
                continue
            require(
                type(entry["bytes"]) is int
                and type(entry["original_bytes"]) is int
                and entry["original_bytes"] == entry["bytes"]
                and entry["original_sha256"] == entry["sha256"],
                "inconsistent candidate identity",
            )
            if entry["bytes"] > MAX_FILE_BYTES:
                reason = reason or "candidate_evidence_oversized"
                continue
            raw = _read_private(root, key, MAX_FILE_BYTES)
            require(
                len(raw) == entry["bytes"] and _sha(raw) == entry["sha256"],
                "changed candidate evidence",
            )
            files[name] = raw
        require(
            _read_private(root, "manifest.json", MAX_MANIFEST_BYTES) == raw_manifest,
            "changed artifact packet",
        )
        return manifest, spec, {} if reason else files, reason
    except OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError:
        raise ValueError("invalid or inconsistent artifact packet") from None


def _evaluate(files: dict[str, bytes], tag: str) -> str:
    # Only the trusted checker runs. Candidate bytes are TOML data in fixed files.
    try:
        for name in FILES:
            try:
                files[name].decode("utf-8")
            except UnicodeDecodeError:
                return "fail"
        with tempfile.TemporaryDirectory(prefix="hippo-artifact-check-") as directory:
            root = Path(directory)
            for name in FILES:
                path = root / name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with os.fdopen(
                    os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as stream:
                    stream.write(files[name])
            try:
                version = release_version.check_release_version(root, tag)
            except ValueError, KeyError, TypeError, UnicodeError, RecursionError:
                return "fail"
            return "pass" if version == tag[1:] else "checker_error"
    except Exception:
        return "checker_error"


def _controls_pass() -> bool:
    cases = _controls()
    if not cases or {case["outcome"] for case in cases} != {"pass", "fail"}:
        return False
    return all(
        _evaluate({p: text.encode() for p, text in case["files"].items()}, case["tag"])
        == case["outcome"]
        for case in cases
    )


def check_artifact(root: Path, *, submission: str = "A") -> dict:
    """Evaluate the declared release metadata item; leave overall completion unknown."""
    require(type(submission) is str and submission in ("A", "B"), "invalid artifact submission")
    manifest, spec, files, reason = _snapshot(root, submission)
    identity = checker_identity()
    binding = {
        "version": VERSION,
        "packet_sha256": manifest["packet_hash"],
        "rubric_sha256": manifest["rubric_hash"],
        "submission": submission,
        "item_id": spec["item_id"],
        "target_tag": spec["tag"],
        "checker": identity,
        "candidate_sha256": {name: _sha(raw) for name, raw in files.items()},
    }
    if spec["checker_hash"] != identity["fingerprint"]:
        outcome, reason = "unscorable", "checker_identity_changed"
    elif reason:
        outcome = "unscorable"
    elif not _controls_pass():
        outcome, reason = "checker_error", "checker_control_failed"
    else:
        outcome = _evaluate(files, spec["tag"])
        reason = {
            "pass": "metadata_matches",
            "fail": "metadata_invalid",
            "checker_error": "checker_failed",
        }[outcome]
        if checker_identity() != identity:
            outcome, reason = "unscorable", "checker_identity_changed"
    return {
        **binding,
        "evaluation_id": digest(binding),
        "outcome": outcome,
        "reason": reason,
        "scope": "release_version_metadata_only",
        "verified_completion": None,
        "acceptance_qualified": False,
    }


def load_artifact_receipt(path: Path) -> dict:
    require(not path.is_symlink(), "artifact receipt symlink forbidden")
    path = external_path(path)
    raw = _read_private(path.parent, path.name, 64_000)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)


def verify_artifact_receipt(root: Path, receipt: dict) -> dict:
    """Recheck the exact bound bytes and result. No receipt is trusted on its own."""
    require(
        type(receipt) is dict and receipt.get("version") == VERSION, "unsupported artifact receipt"
    )
    result = check_artifact(root, submission=receipt.get("submission"))
    try:
        original = json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False)
        current = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError, TypeError, RecursionError:
        raise ValueError("invalid artifact receipt") from None
    require(original == current, "artifact receipt does not match current checked evidence")
    return result
