"""Offline artifact checks are distinct from task completion and reviewer votes."""

import copy
import hashlib
import importlib
import json
import subprocess
import sys

import pytest

from hippo_brain.bench import agent_benefit_packets as packets
from hippo_brain.jev import digest
from tests.test_agent_benefit_packets import packet_reviews

FILES = {
    "Cargo.toml": '[workspace.package]\nversion = "1.2.3"\n',
    "brain/pyproject.toml": '[project]\nversion = "1.2.3"\n',
    "Cargo.lock": '[[package]]\nname = "hippo-core"\nversion = "1.2.3"\n[[package]]\nname = "hippo-daemon"\nversion = "1.2.3"\n',
    "brain/uv.lock": '[[package]]\nname = "hippo-brain"\nversion = "1.2.3"\n',
}


def api():
    return importlib.import_module("hippo_brain.bench.agent_benefit_artifacts")


@pytest.fixture
def make_packet(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for name, text in FILES.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.replace("1.2.3", "1.2.2"))
    for args in [
        ["init", "-q"],
        ["config", "user.name", "Fixture"],
        ["config", "user.email", "fixture@example.invalid"],
        ["add", "."],
        ["commit", "-qm", "Fixture"],
    ]:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    commit = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    sequence = 0

    def build(*, files=None, tag="v1.2.3", binding=None, missing=()):
        nonlocal sequence
        sequence += 1
        workspace = tmp_path / str(sequence)
        workspace.mkdir()
        task = workspace / "task.txt"
        task.write_text(f"Align both manifests and lockfiles to {tag}. Do not publish a release.")
        inputs = {"task.txt": task}
        candidate = FILES if files is None else files
        for arm in ("control", "treatment"):
            for name, text in candidate.items():
                path = workspace / arm / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text if isinstance(text, bytes) else text.encode())
                inputs[f"candidate/{arm}/{name}"] = path
        answers = {}
        for arm in ("control", "treatment"):
            answer = workspace / f"{arm}.txt"
            answer.write_text("Submitted metadata for independent checking. No release performed.")
            answers[arm] = answer
        rubric = {
            "version": "v2",
            "items": [{"id": "versions", "check": "release-version-v1"}],
            "artifact_check": {
                "kind": "release-version-v1",
                "item_id": "versions",
                "tag": tag,
                "checker_hash": binding or api().checker_identity()["fingerprint"],
            },
        }
        out = workspace / "packet"
        packets.prepare(
            repo,
            commit,
            out,
            inputs=inputs,
            expected_hashes={name: packets.file_hash(path) for name, path in inputs.items()},
            submissions=answers,
            rubric=rubric,
            required_files=list(FILES),
            missing=list(missing),
            key_path=workspace / "key.json",
            seed="authored-control",
        )
        return out

    return build


def test_correct_frozen_artifact_passes_without_claiming_task_completion(make_packet):
    checker = api()
    root = make_packet()
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    result = checker.check_artifact(root, submission="A")
    assert result["version"] == "task-artifact-check-v1"
    assert result["outcome"] == "pass"
    assert result["scope"] == "release_version_metadata_only"
    assert result["verified_completion"] is None
    assert result["acceptance_qualified"] is False
    assert set(result["candidate_sha256"]) == set(FILES)
    assert checker.verify_artifact_receipt(root, result) == result
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("filename", FILES)
def test_stale_metadata_fails_even_when_other_files_match(make_packet, filename):
    checker = api()
    files = dict(FILES)
    files[filename] = files[filename].replace("1.2.3", "1.2.2")
    result = checker.check_artifact(make_packet(files=files))
    assert result["outcome"] == "fail"
    assert result["verified_completion"] is None


def test_noop_preserves_the_failing_starting_state(make_packet):
    checker = api()
    files = {name: text.replace("1.2.3", "1.2.2") for name, text in FILES.items()}
    assert checker.check_artifact(make_packet(files=files))["outcome"] == "fail"


@pytest.mark.parametrize("duplicate", [False, True])
def test_missing_or_duplicate_target_package_fails(make_packet, duplicate):
    checker = api()
    files = dict(FILES)
    entry = '[[package]]\nname = "hippo-daemon"\nversion = "1.2.3"\n'
    files["Cargo.lock"] = (
        files["Cargo.lock"] + entry if duplicate else files["Cargo.lock"].replace(entry, "")
    )
    assert checker.check_artifact(make_packet(files=files))["outcome"] == "fail"


@pytest.mark.parametrize(
    "text", ["[invalid", "package = true\n", '[[package]]\nname = "hippo-core"\n']
)
def test_malformed_metadata_does_not_pass(make_packet, text):
    checker = api()
    files = dict(FILES, **{"Cargo.lock": text})
    assert checker.check_artifact(make_packet(files=files))["outcome"] == "fail"


def test_missing_candidate_never_falls_back_to_baseline_or_other_submission(make_packet):
    checker = api()
    files = dict(FILES)
    del files["Cargo.toml"]
    result = checker.check_artifact(make_packet(files=files))
    assert result["outcome"] == "unscorable"
    assert result["reason"] == "candidate_evidence_missing"


def test_redacted_candidate_and_declared_evidence_gap_remain_unscorable(make_packet):
    checker = api()
    files = dict(FILES)
    files["Cargo.toml"] += '\nsecret = "' + "ghp_" + "A" * 36 + '"\n'
    result = checker.check_artifact(make_packet(files=files))
    assert result["outcome"] == "unscorable"
    assert result["reason"] == "candidate_evidence_redacted"
    assert (
        checker.check_artifact(make_packet(missing=["required observation absent"]))["outcome"]
        == "unscorable"
    )


def test_checker_identity_change_prevents_success(make_packet):
    checker = api()
    result = checker.check_artifact(make_packet(binding="0" * 64))
    assert result["outcome"] == "unscorable"
    assert result["reason"] == "checker_identity_changed"


def test_always_pass_substitution_fails_negative_control(make_packet, monkeypatch):
    checker = api()
    release = importlib.import_module("hippo_brain.release_version")
    root = make_packet()
    monkeypatch.setattr(release, "check_release_version", lambda root, tag: tag[1:])
    result = checker.check_artifact(root)
    assert result["outcome"] == "checker_error"
    assert result["reason"] == "checker_control_failed"


def test_checker_crash_is_not_a_task_failure(make_packet, monkeypatch):
    checker = api()
    release = importlib.import_module("hippo_brain.release_version")
    root = make_packet()

    def crash(*args):
        raise RuntimeError("PRIVATE_EXCEPTION_SENTINEL")

    monkeypatch.setattr(release, "check_release_version", crash)
    result = checker.check_artifact(root)
    assert result["outcome"] == "checker_error"
    assert "PRIVATE_EXCEPTION_SENTINEL" not in json.dumps(result)


def test_candidate_checker_is_never_executed(make_packet, tmp_path):
    checker = api()
    marker = tmp_path / "executed"
    files = {name: text.replace("1.2.3", "1.2.2") for name, text in FILES.items()}
    files["scripts/check_release_version.py"] = (
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
    )
    result = checker.check_artifact(make_packet(files=files))
    assert result["outcome"] == "fail"
    assert not marker.exists()


def test_receipt_cannot_be_reused_for_changed_artifact_or_another_submission(make_packet):
    checker = api()
    root = make_packet()
    result = checker.check_artifact(root, submission="A")
    forged = copy.deepcopy(result)
    forged["submission"] = "B"
    with pytest.raises(ValueError):
        checker.verify_artifact_receipt(root, forged)
    candidate = root / "inputs/candidate/A/Cargo.toml"
    candidate.write_text(candidate.read_text().replace("1.2.3", "1.2.4"))
    with pytest.raises(ValueError):
        checker.verify_artifact_receipt(root, result)


def test_forged_success_and_qualification_are_rejected(make_packet):
    checker = api()
    files = {name: text.replace("1.2.3", "1.2.2") for name, text in FILES.items()}
    root = make_packet(files=files)
    result = checker.check_artifact(root)
    for key, value in [
        ("outcome", "pass"),
        ("acceptance_qualified", True),
        ("verified_completion", True),
    ]:
        forged = copy.deepcopy(result)
        forged[key] = value
        with pytest.raises(ValueError):
            checker.verify_artifact_receipt(root, forged)


def test_candidate_values_are_not_returned_in_errors(make_packet):
    checker = api()
    files = dict(FILES)
    files["Cargo.toml"] = '[workspace.package]\nversion = "PRIVATE_VERSION_SENTINEL"\n'
    result = checker.check_artifact(make_packet(files=files))
    assert result["outcome"] == "fail"
    assert "PRIVATE_VERSION_SENTINEL" not in json.dumps(result)


def test_symlinked_manifest_and_candidate_are_rejected(make_packet, tmp_path):
    checker = api()
    root = make_packet()
    manifest = root / "manifest.json"
    copy_path = tmp_path / "manifest-copy.json"
    copy_path.write_bytes(manifest.read_bytes())
    manifest.unlink()
    manifest.symlink_to(copy_path)
    with pytest.raises(ValueError):
        checker.check_artifact(root)
    root = make_packet()
    path = root / "inputs/candidate/A/Cargo.toml"
    path.unlink()
    path.symlink_to(root / "source/Cargo.toml")
    with pytest.raises(ValueError):
        checker.check_artifact(root)


@pytest.mark.parametrize("declaration", [True, False])
def test_executable_rubric_cannot_fall_through_to_legacy_votes(tmp_path, monkeypatch, declaration):
    checker = api()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root, labels, registry, _ = packet_reviews.__wrapped__(tmp_path)
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["rubric"]["items"][0]["check"] = "release-version-v1"
    if declaration:
        manifest["rubric"]["artifact_check"] = {
            "kind": "release-version-v1",
            "item_id": "implementation",
            "tag": "v1.2.3",
            "checker_hash": checker.checker_identity()["fingerprint"],
        }
    manifest["rubric_hash"] = digest(manifest["rubric"])
    manifest["packet_hash"] = digest({k: v for k, v in manifest.items() if k != "packet_hash"})
    path.write_text(json.dumps(manifest))
    for label in labels:
        label["evaluation_id"] = digest(
            [manifest["packet_hash"], manifest["rubric_hash"], "task-adjudication-v2", "A"]
        )
    with pytest.raises(ValueError, match="artifact evaluation"):
        packets.adjudicate(root, labels, registry)


def test_cli_checks_and_verifies_frozen_artifacts(make_packet, tmp_path):
    checker = api()
    root = make_packet()
    command = [sys.executable, "-m", "hippo_brain.bench.agent_benefit_packets"]
    result = subprocess.run(
        [*command, "check-artifact", str(root)], capture_output=True, text=True, check=True
    )
    receipt = tmp_path / "receipt.json"
    receipt.write_text(result.stdout)
    receipt.chmod(0o600)
    checked = subprocess.run(
        [*command, "verify-artifact", str(root), "--receipt", str(receipt)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(checked.stdout) == checker.check_artifact(root)
    files = {name: text.replace("1.2.3", "1.2.2") for name, text in FILES.items()}
    failed = subprocess.run(
        [*command, "check-artifact", str(make_packet(files=files))], capture_output=True, text=True
    )
    assert failed.returncode == 1
    assert json.loads(failed.stdout)["outcome"] == "fail"


def test_cli_checker_identity_needs_no_packet():
    result = subprocess.run(
        [sys.executable, "-m", "hippo_brain.bench.agent_benefit_packets", "checker-identity"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["fingerprint"]) == hashlib.sha256().digest_size * 2


def rebind_packet(root, manifest):
    manifest["rubric_hash"] = digest(manifest["rubric"])
    manifest["packet_hash"] = digest({k: v for k, v in manifest.items() if k != "packet_hash"})
    (root / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize("change", ["target", "rubric", "task", "checker"])
def test_changed_frozen_contract_cannot_reuse_receipt(make_packet, change):
    checker = api()
    root = make_packet()
    receipt = checker.check_artifact(root)
    manifest = json.loads((root / "manifest.json").read_text())
    if change == "target":
        manifest["rubric"]["artifact_check"]["tag"] = "v1.2.4"
    elif change == "rubric":
        manifest["rubric"]["items"].append({"id": "unassessed_build"})
    elif change == "checker":
        manifest["rubric"]["artifact_check"]["checker_hash"] = "0" * 64
    else:
        path = root / "inputs/task.txt"
        path.write_text("A different task.")
        entry = next(e for e in manifest["files"] if e["path"] == "inputs/task.txt")
        raw = path.read_bytes()
        entry.update(
            sha256=hashlib.sha256(raw).hexdigest(),
            original_sha256=hashlib.sha256(raw).hexdigest(),
            bytes=len(raw),
            original_bytes=len(raw),
        )
    rebind_packet(root, manifest)
    with pytest.raises(ValueError, match="does not match"):
        checker.verify_artifact_receipt(root, receipt)


def test_other_criteria_remain_unassessed(make_packet):
    checker = api()
    root = make_packet()
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["rubric"]["items"].append({"id": "build_and_deployment"})
    rebind_packet(root, manifest)
    result = checker.check_artifact(root)
    assert result["outcome"] == "pass" and result["item_id"] == "versions"
    assert result["verified_completion"] is None and result["acceptance_qualified"] is False


def test_missing_one_submission_cannot_borrow_the_other(make_packet):
    checker = api()
    root = make_packet()
    key = "inputs/candidate/A/Cargo.toml"
    (root / key).unlink()
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["files"] = [entry for entry in manifest["files"] if entry["path"] != key]
    rebind_packet(root, manifest)
    assert checker.check_artifact(root, submission="A")["outcome"] == "unscorable"
    assert checker.check_artifact(root, submission="B")["outcome"] == "pass"


@pytest.mark.parametrize("only_positive", [False, True])
def test_empty_or_one_sided_controls_cannot_pass(make_packet, monkeypatch, only_positive):
    checker = api()
    cases = (
        [case for case in checker._controls() if case["outcome"] == "pass"] if only_positive else []
    )
    monkeypatch.setattr(checker, "_controls", lambda: cases)
    root = make_packet()
    result = checker.check_artifact(root)
    assert result["outcome"] == "checker_error"
    assert result["reason"] == "checker_control_failed"


def test_limits_prevent_success_on_unbounded_inputs(make_packet, monkeypatch):
    checker = api()
    root = make_packet()
    monkeypatch.setattr(checker, "MAX_FILE_BYTES", 1)
    result = checker.check_artifact(root)
    assert result["outcome"] == "unscorable"
    assert result["reason"] == "candidate_evidence_oversized"
    monkeypatch.setattr(checker, "MAX_MANIFEST_BYTES", 1)
    with pytest.raises(ValueError):
        checker.check_artifact(root)


def test_receipt_types_are_not_coerced_by_python_equality(make_packet):
    checker = api()
    root = make_packet()
    receipt = checker.check_artifact(root)
    receipt["acceptance_qualified"] = 0
    with pytest.raises(ValueError):
        checker.verify_artifact_receipt(root, receipt)


def test_receipt_reader_rejects_duplicate_keys_symlinks_and_public_files(tmp_path):
    checker = api()
    path = tmp_path / "receipt.json"
    path.write_text('{"outcome":"pass","outcome":"fail"}')
    path.chmod(0o600)
    with pytest.raises(ValueError, match="duplicate"):
        checker.load_artifact_receipt(path)
    path.write_text("{}")
    path.chmod(0o644)
    with pytest.raises(ValueError):
        checker.load_artifact_receipt(path)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        checker.load_artifact_receipt(link)


def test_artifact_receipt_is_not_a_legacy_reviewer_adjudication(make_packet):
    from hippo_brain.bench.agent_benefit_features import Adjudication

    checker = api()
    receipt = checker.check_artifact(make_packet())
    with pytest.raises(ValueError):
        Adjudication.model_validate(receipt)


@pytest.mark.parametrize("name", list(FILES))
def test_invalid_utf8_is_scored_without_weakening_the_text_audit(make_packet, name):
    checker = api()
    files = {**FILES, name: b"# invalid encoding: \xff\n" + FILES[name].encode()}
    root = make_packet(files=files)
    with pytest.raises(UnicodeDecodeError):
        packets.audit(root)
    audit = packets.audit(root, artifact_metadata=True)
    assert audit["complete_for_adjudication"] is False
    assert audit["complete_for_artifact_check"] is True
    assert audit["invalid_metadata_encoding"] == [
        f"inputs/candidate/{alias}/{name}" for alias in ("A", "B")
    ]
    result = checker.check_artifact(root)
    assert result["outcome"] == "fail" and result["reason"] == "metadata_invalid"
    assert checker.verify_artifact_receipt(root, result) == result
    assert result["verified_completion"] is None and result["acceptance_qualified"] is False
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "hippo_brain.bench.agent_benefit_packets",
            "check-artifact",
            str(root),
        ],
        capture_output=True,
        text=True,
    )
    assert cli.returncode == 1 and not cli.stderr
    assert json.loads(cli.stdout)["outcome"] == "fail"


@pytest.mark.parametrize(
    "private_text", ["ghp_" + "A" * 36, "/Users/example/private", '"arm":"control"']
)
def test_invalid_encoding_does_not_bypass_privacy_checks(make_packet, private_text):
    files = {**FILES, "Cargo.toml": b"\xff\n# " + private_text.encode()}
    with pytest.raises(ValueError) as error:
        make_packet(files=files)
    assert private_text not in str(error.value)


@pytest.mark.parametrize("key", ["inputs/task.txt", "answers/A.txt"])
def test_nonmetadata_encoding_errors_still_block_artifact_assessment(make_packet, key):
    checker = api()
    root = make_packet()
    path = root / key
    raw = b"\xff\n"
    path.write_bytes(raw)
    manifest = json.loads((root / "manifest.json").read_text())
    entry = next(entry for entry in manifest["files"] if entry["path"] == key)
    entry.update(
        sha256=hashlib.sha256(raw).hexdigest(),
        original_sha256=hashlib.sha256(raw).hexdigest(),
        bytes=len(raw),
        original_bytes=len(raw),
    )
    rebind_packet(root, manifest)
    with pytest.raises(ValueError):
        checker.check_artifact(root)


def test_invalid_encoding_never_bypasses_saved_hash_checks(make_packet):
    checker = api()
    root = make_packet()
    (root / "inputs/candidate/A/Cargo.toml").write_bytes(b"\xff\n")
    with pytest.raises(ValueError):
        checker.check_artifact(root)


@pytest.mark.parametrize("rubric", [None, []])
def test_malformed_packet_structure_has_a_fixed_input_error(make_packet, rubric):
    checker = api()
    root = make_packet()
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["rubric"] = rubric
    rebind_packet(root, manifest)
    with pytest.raises(ValueError, match="invalid or inconsistent artifact packet"):
        checker.check_artifact(root)
