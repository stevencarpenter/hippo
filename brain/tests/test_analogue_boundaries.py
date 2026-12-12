"""Admission, lineage, parsing and version boundaries with temporary authored data."""

import copy
import errno
import json
import os

import pytest

from hippo_brain.analogue_policy import DisclosureProfile
from hippo_brain.analogue_service import AnalogueService
from hippo_brain.investigations import CheckpointInput, CheckpointStore, _digest, _json
from tests import test_implementation_analogues as fixtures

analogue_store = fixtures.analogue_store
checkpoint_report = fixtures.checkpoint_report
implementation = fixtures.implementation
granted = fixtures.granted


def test_task_discovers_second_project_without_source_name(
    granted, analogue_store, checkpoint_report, implementation, tmp_path
):
    other = tmp_path / "another-project"
    other.mkdir()
    for path in analogue_store.projects["example"].iterdir():
        (other / path.name).write_bytes(path.read_bytes())
    projects = {"example": str(analogue_store.projects["example"]), "another": str(other)}
    store = CheckpointStore(analogue_store.root, projects, source_class="history")
    unrelated = copy.deepcopy(implementation)
    unrelated["problem"] = "Triangulate a geospatial polygon"
    first = store.save(
        "example",
        CheckpointInput.model_validate({**checkpoint_report, "implementation": unrelated}),
    )["ref"]
    second = store.save(
        "another",
        CheckpointInput.model_validate({**checkpoint_report, "implementation": implementation}),
    )["ref"]
    paths = [item["path"] for item in checkpoint_report["code_map"]]
    profile = granted[1]
    profile["scopes"]["approved"]["sources"] = [
        {"project": "example", "refs": [first], "paths": paths},
        {"project": "another", "refs": [second], "paths": paths},
    ]
    service = AnalogueService(store.root, projects, lambda: profile)
    result = service.find("approved", "prevent duplicate work")
    assert result["status"] == "analogue_candidates"
    assert result["results"][0]["project"] == "another"
    assert result["results"][0]["source_ref"] == second


@pytest.mark.parametrize("state", ["evaluation", "expired", "missing"])
def test_unusable_ancestor_prevents_derived_indexing(
    granted, analogue_store, checkpoint_report, implementation, monkeypatch, state
):
    parent_section = copy.deepcopy(implementation)
    parent_section["problem"] = "A separate ancestor"
    store = CheckpointStore(
        analogue_store.root,
        {"example": str(analogue_store.projects["example"])},
        source_class="evaluation" if state == "evaluation" else "history",
        retention_days=1,
    )
    parent = store.save(
        "example",
        CheckpointInput.model_validate({**checkpoint_report, "implementation": parent_section}),
    )["ref"]
    if state == "expired":
        monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: 1000.0 + 86401)
    section = copy.deepcopy(implementation)
    section["lineage"] = [{"ref": parent, "relation": "derived_from"}]
    child = fixtures.replace_report(granted, analogue_store, checkpoint_report, section)
    granted[1]["scopes"]["approved"]["sources"][0]["refs"] = [child, parent]
    if state == "missing":
        (store.root / (parent.removeprefix("checkpoint-") + ".json")).unlink()
    monkeypatch.setattr(
        "hippo_brain.analogue_service.observe_file",
        lambda *a, **kw: pytest.fail("unusable lineage reached code reads"),
    )
    assert fixtures.find(granted)["status"] == "no_analogue"


def test_future_derivation_order_is_not_indexed(
    granted, analogue_store, checkpoint_report, implementation, monkeypatch
):
    monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: 1001.0)
    parent = analogue_store.save(
        "example",
        CheckpointInput.model_validate({**checkpoint_report, "implementation": implementation}),
    )["ref"]
    monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: 1000.0)
    section = copy.deepcopy(implementation)
    section["problem"] = "Synchronized duplicate work"
    section["lineage"] = [{"ref": parent, "relation": "copied_from"}]
    child = fixtures.replace_report(granted, analogue_store, checkpoint_report, section)
    granted[1]["scopes"]["approved"]["sources"][0]["refs"] = [child, parent]
    monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: 1002.0)
    assert granted[0].find("approved", "synchronized")["status"] == "no_analogue"


def test_expiry_during_observation_withholds_result(granted, analogue_store, monkeypatch):
    from hippo_brain import analogue_service

    path = analogue_store.root / (granted[2].removeprefix("checkpoint-") + ".json")
    expiry = json.loads(path.read_bytes())["expires_at_ms"]
    original = analogue_service.observe_file

    def observe(*args, **kwargs):
        value = original(*args, **kwargs)
        monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: (expiry + 1) / 1000)
        return value

    monkeypatch.setattr(analogue_service, "observe_file", observe)
    assert fixtures.find(granted)["reason"] == "source_changed_or_unavailable"


def test_symlinked_code_file_does_not_read_target(granted, analogue_store, tmp_path, monkeypatch):
    outside = tmp_path / "ungranted.py"
    outside.write_text("PRIVATE_TARGET\ndef guard(key):\n    return key\n")
    target = outside.stat()
    path = analogue_store.projects["example"] / "guard.py"
    path.unlink()
    path.symlink_to(outside)
    original = os.read

    def read(fd, size):
        current = os.fstat(fd)
        assert (current.st_dev, current.st_ino) != (target.st_dev, target.st_ino)
        return original(fd, size)

    monkeypatch.setattr(os, "read", read)
    item = fixtures.candidate(granted)
    assert item["current_references"][0]["state"] == "source_unavailable"
    assert "PRIVATE_TARGET" not in _json(item).decode()


def test_root_retargeting_during_observation_refuses(
    granted, analogue_store, tmp_path, monkeypatch
):
    from hippo_brain import analogue_service

    root = analogue_store.projects["example"]
    outside = tmp_path / "ungranted"
    outside.mkdir()
    original = analogue_service.observe_file

    def observe(*args, **kwargs):
        value = original(*args, **kwargs)
        root.rename(tmp_path / "original-root")
        root.symlink_to(outside, target_is_directory=True)
        return value

    monkeypatch.setattr(analogue_service, "observe_file", observe)
    assert fixtures.find(granted)["reason"] == "disclosure_policy_or_root_changed"


@pytest.mark.parametrize(
    "body,state",
    [
        (b"# PRIVATE_PARSE_DETAIL\n\xff", "parse_unavailable"),
        (b"#" * 64001, "parse_budget_exceeded"),
    ],
)
def test_parse_failures_do_not_disclose_source(granted, analogue_store, body, state):
    (analogue_store.projects["example"] / "guard.py").write_bytes(body)
    item = fixtures.candidate(granted)
    assert item["current_references"][0]["state"] == state
    assert "PRIVATE_PARSE_DETAIL" not in _json(item).decode()


def test_unsupported_language_keeps_only_unverified_reference(
    granted, analogue_store, checkpoint_report, implementation
):
    section = copy.deepcopy(implementation)
    section["symbols"][0]["path"] = "guard.rs"
    report = copy.deepcopy(checkpoint_report)
    report["code_map"][0]["path"] = "guard.rs"
    (analogue_store.projects["example"] / "guard.rs").write_text("fn guard() {}\n")
    fixtures.replace_report(granted, analogue_store, report, section)
    granted[1]["scopes"]["approved"]["sources"][0]["paths"][0] = "guard.rs"
    item = fixtures.candidate(granted)
    assert item["current_references"][0]["state"] == "unsupported_language"
    assert item["current_references"][0]["line_start"] is None
    assert item["current_references"][0]["git_commit"] is None


def test_unexpected_io_error_is_not_a_no_match(granted, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError(errno.EIO, "PRIVATE_IO_DETAIL")

    monkeypatch.setattr("hippo_brain.analogue_symbols._file_bytes", fail)
    with pytest.raises(OSError) as error:
        fixtures.find(granted)
    assert error.value.errno == errno.EIO


@pytest.mark.parametrize(
    "change",
    [
        "unknown_path",
        "test_not_code",
        "duplicate_symbol",
        "duplicate_assumption",
        "duplicate_parent",
        "invalid_name",
        "invalid_ref",
        "certification",
    ],
)
def test_invalid_report_structure_cannot_supply_authority(
    checkpoint_report, implementation, change
):
    section = copy.deepcopy(implementation)
    report = copy.deepcopy(checkpoint_report)
    if change == "unknown_path":
        section["symbols"][0]["path"] = "unlisted.py"
    elif change == "test_not_code":
        report["code_map"][2]["kind"] = "artifact"
    elif change == "duplicate_symbol":
        section["symbols"] *= 2
    elif change == "duplicate_assumption":
        section["assumptions"] *= 2
    elif change == "duplicate_parent":
        section["lineage"] = [{"ref": "checkpoint-" + "a" * 64, "relation": "copied_from"}] * 2
    elif change == "invalid_name":
        section["symbols"][0]["qualified_name"] = "guard;execute"
    elif change == "invalid_ref":
        section["lineage"] = [{"ref": "../private", "relation": "copied_from"}]
    else:
        section["correctness_verified"] = True
    with pytest.raises(ValueError):
        CheckpointInput.model_validate({**report, "implementation": section})


@pytest.mark.parametrize(
    "change",
    [
        "provider_missing",
        "duplicate_ref",
        "ambiguous_ref",
        "unsafe_path",
        "git_path",
        "caller_approval",
    ],
)
def test_invalid_profile_is_not_a_grant(granted, change):
    profile = copy.deepcopy(granted[1])
    source = profile["scopes"]["approved"]["sources"][0]
    if change == "provider_missing":
        profile["providers"] = []
    elif change == "duplicate_ref":
        source["refs"] *= 2
    elif change == "ambiguous_ref":
        profile["scopes"]["approved"]["sources"] *= 2
    elif change == "unsafe_path":
        source["paths"] = ["../outside"]
    elif change == "git_path":
        source["paths"] = [".GIT/config"]
    else:
        profile["provider_approved"] = True
    with pytest.raises(ValueError):
        DisclosureProfile.model_validate(profile)


@pytest.mark.parametrize("version,remove_section", [(2, False), (1, False), (3, True)])
def test_record_version_cannot_hide_or_invent_implementation_section(
    granted, analogue_store, version, remove_section
):
    value = json.loads(
        (analogue_store.root / (granted[2].removeprefix("checkpoint-") + ".json")).read_bytes()
    )
    value["version"] = version
    if remove_section:
        value["report"].pop("implementation")
    if version == 1:
        for location in value["report"]["code_map"]:
            location.pop("kind")
    body = _json(value)
    ref = "checkpoint-" + _digest(body)
    path = analogue_store.root / (ref.removeprefix("checkpoint-") + ".json")
    path.write_bytes(body)
    path.chmod(0o600)
    granted[1]["scopes"]["approved"]["sources"][0]["refs"] = [ref]
    assert fixtures.find(granted)["status"] == "no_analogue"
    assert path.read_bytes() == body


def test_parser_stack_exhaustion_is_a_parse_failure(monkeypatch):
    from types import SimpleNamespace

    from hippo_brain import analogue_symbols

    # Deep nesting exhausts the CPython parser stack far below the byte budget.
    status, definitions = analogue_symbols._definitions(b"-" * 8000 + b"1\n")
    assert status in {"parse_unavailable", "parse_budget_exceeded"} and definitions == {}

    def exhausted(body):
        raise MemoryError("Parser stack overflowed")

    monkeypatch.setattr(analogue_symbols, "ast", SimpleNamespace(parse=exhausted))
    assert analogue_symbols._definitions(b"value = 1\n") == ("parse_unavailable", {})
