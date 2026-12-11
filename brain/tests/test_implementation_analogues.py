"""Authored analogue discovery cases, not task-benefit or provider qualification."""

import copy
import os
import subprocess

import pytest

from hippo_brain.analogue_service import AnalogueService
from hippo_brain.investigations import CheckpointInput, CheckpointStore, _json
from tests import test_analogue_checkpoints as fixtures

analogue_store = fixtures.analogue_store
checkpoint_report = fixtures.checkpoint_report
implementation = fixtures.implementation


@pytest.fixture
def granted(analogue_store, checkpoint_report, implementation):
    checkpoint = CheckpointInput.model_validate(
        {**checkpoint_report, "implementation": implementation}
    )
    ref = analogue_store.save("example", checkpoint)["ref"]
    profile = {
        "name": "authored-profile",
        "client": "authored-client",
        "providers": ["authored-provider"],
        "release_fields": ["implementation_report", "current_references", "evidence_limits"],
        "scopes": {
            "approved": {
                "sources": [
                    {
                        "project": "example",
                        "refs": [ref],
                        "paths": [item["path"] for item in checkpoint_report["code_map"]],
                    }
                ]
            }
        },
    }
    service = AnalogueService(
        analogue_store.root,
        {key: str(value) for key, value in analogue_store.projects.items()},
        lambda: profile,
    )
    return service, profile, ref


def find(granted, **kwargs):
    return granted[0].find("approved", "Prevent duplicate work for the same key", **kwargs)


def candidate(granted, **kwargs):
    result = find(granted, **kwargs)
    assert result["status"] == "analogue_candidates", result
    return result["results"][0]


def replace_report(granted, store, report, section):
    ref = store.save(
        "example", CheckpointInput.model_validate({**report, "implementation": section})
    )["ref"]
    granted[1]["scopes"]["approved"]["sources"][0]["refs"] = [ref]
    return ref


@pytest.mark.parametrize(
    "path",
    ["guard-renamed.py", "folder name/guard.py", "café.py", "literal;name.py", "g" * 177 + ".py"],
)
def test_safe_paths_fit_evidence_condition_identifiers(
    granted, analogue_store, checkpoint_report, implementation, path
):
    root = analogue_store.projects["example"]
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    (root / "guard.py").rename(target)
    report, section = copy.deepcopy(checkpoint_report), copy.deepcopy(implementation)
    report["code_map"][0]["path"] = path
    section["symbols"][0]["path"] = path
    replace_report(granted, analogue_store, report, section)
    granted[1]["scopes"]["approved"]["sources"][0]["paths"] = [
        item["path"] for item in report["code_map"]
    ]
    packet = candidate(granted)
    assert packet["current_references"][0]["path"] == path
    assert packet["current_references"][0]["state"] == "definition_present_in_syntax"
    checks = packet["reuse"]["preconditions"]
    assert all(check["state"] == "matched" for check in checks)
    assert len({check["name"] for check in checks}) == len(report["code_map"])
    assert all(len(check["name"]) <= 200 for check in checks)


def test_condition_names_map_to_each_declared_source_and_path(
    granted, analogue_store, checkpoint_report, implementation
):
    parent = granted[2]
    section = copy.deepcopy(implementation)
    section["problem"] += " Distributed coordination."
    section["lineage"] = [{"ref": parent, "relation": "copied_from"}]
    child = replace_report(granted, analogue_store, checkpoint_report, section)
    granted[1]["scopes"]["approved"]["sources"][0]["refs"] = [parent, child]
    result = granted[0].find("approved", "distributed coordination")
    assert result["status"] == "analogue_candidates", result
    packet = result["results"][0]
    assert packet["source_ref"] == child
    checks = {check["name"]: check for check in packet["reuse"]["preconditions"]}
    files = packet["declared_file_checks"]
    expected = {
        (ref, item["path"]) for ref in (parent, child) for item in checkpoint_report["code_map"]
    }
    assert {(item["source_ref"], item["path"]) for item in files} == expected
    assert len({item["condition_name"] for item in files}) == len(expected)
    for item in files:
        check = checks[item["condition_name"]]
        assert item["project"] == "example"
        assert item["saved_sha256"] == check["expected_sha256"]
        assert item["observed_sha256"] == check["observed_sha256"]
        assert item["identity_state"] == check["state"] == "matched"


def test_task_query_returns_report_and_current_syntax_separately(granted, analogue_store):
    result = find(granted)
    item = candidate(granted)
    assert item["source_ref"] == granted[2]
    assert item["current_references"][0]["state"] == "definition_present_in_syntax"
    assert item["current_references"][0]["line_start"] == 1
    assert item["current_references"][0]["git_commit"] is None
    assert item["current_references"][0]["runtime_presence_verified"] is False
    assert item["historical_report"]["symbols"][0]["reported_revision"] == "reported-revision"
    assert all(check["identity_state"] == "matched" for check in item["declared_file_checks"])
    assert item["transferability"] == "not_established"
    assert item["correctness_verified"] is False
    assert item["execution_verified"] is False
    assert item["execution_authorized"] is False
    assert item["atomic_snapshot"] is False
    assert item["why_matches"]["method"] == "reported_field_term_overlap"
    assert all(citation["ref"] == granted[2] for citation in item["why_matches"]["citations"])
    assert result["disclosure"]["basis"] == "owner_configured_client_route_not_runtime_verified"
    assert str(analogue_store.projects["example"]) not in _json(result).decode()
    assert "return key" not in _json(result).decode()


def test_no_term_match_is_not_claimed_global_absence(granted):
    result = granted[0].find("approved", "geospatial polygon triangulation")
    assert result["status"] == "no_analogue"
    assert result["results"] == []
    assert "unknown" in result["coverage"]


@pytest.mark.parametrize(
    "missing",
    ["profile", "implementation_report", "current_references", "evidence_limits", "scope"],
)
def test_missing_release_grant_refuses_before_repository_or_store_io(granted, monkeypatch, missing):
    service, profile, _ = granted
    if missing == "profile":
        service.profile = lambda: None
    elif missing == "scope":
        profile["scopes"] = {}
    else:
        profile["release_fields"].remove(missing)

    def forbidden(*args, **kwargs):
        pytest.fail("read attempted before release authorization")

    monkeypatch.setattr("hippo_brain.analogue_service.CheckpointStore", forbidden)
    monkeypatch.setattr("hippo_brain.analogue_service.observe_file", forbidden)
    assert find(granted)["reason"] == "disclosure_not_authorized"


def test_ungranted_paths_never_enter_search_or_code_reader(granted, monkeypatch):
    granted[1]["scopes"]["approved"]["sources"][0]["paths"] = ["requirements.txt"]
    monkeypatch.setattr(
        "hippo_brain.analogue_service.observe_file",
        lambda *a, **kw: pytest.fail("ungranted code read"),
    )
    assert find(granted)["status"] == "no_analogue"


def test_only_exact_admitted_record_names_are_opened(
    granted, analogue_store, checkpoint_report, implementation, monkeypatch
):
    other = copy.deepcopy(implementation)
    other["problem"] = "Private unrelated report"
    excluded = analogue_store.save(
        "example", CheckpointInput.model_validate({**checkpoint_report, "implementation": other})
    )["ref"]
    original = CheckpointStore._read
    opened = []

    def read(self, fd, filename):
        opened.append(filename)
        assert filename != excluded.removeprefix("checkpoint-") + ".json"
        return original(self, fd, filename)

    monkeypatch.setattr(CheckpointStore, "_read", read)
    candidate(granted)
    assert opened == [granted[2].removeprefix("checkpoint-") + ".json"] * 2


@pytest.mark.parametrize(
    "change,expected",
    [
        ("rename", "definition_absent"),
        ("remove", "source_unavailable"),
        ("duplicate", "definition_ambiguous"),
    ],
)
def test_removed_renamed_or_ambiguous_definitions_are_not_fabricated(
    granted, analogue_store, change, expected
):
    path = analogue_store.projects["example"] / "guard.py"
    if change == "remove":
        path.unlink()
    elif change == "rename":
        path.write_text("def renamed(key):\n    return key\n")
    else:
        path.write_text("def guard(key):\n    return key\ndef guard(key):\n    return None\n")
    item = candidate(granted)
    assert item["current_references"][0]["state"] == expected
    assert item["current_references"][0]["line_start"] is None
    assert item["correctness_verified"] is False


def test_assumption_differences_and_unknowns_remain_explicit(granted):
    item = candidate(
        granted, constraints={"concurrency": "concurrent", "security": "untrusted-input"}
    )
    states = {row["dimension"]: row["state"] for row in item["assumption_comparison"]}
    assert states == {"concurrency": "declared_values_differ", "security": "not_reported"}
    matched = candidate(granted, constraints={"concurrency": "single-threaded"})
    assert matched["assumption_comparison"][0]["state"] == "reported_values_equal"
    assert matched["transferability"] == "not_established"


def test_changed_dependency_does_not_hide_unchanged_definition(granted, analogue_store):
    (analogue_store.projects["example"] / "requirements.txt").write_text("example==2\n")
    item = candidate(granted)
    states = {row["path"]: row["identity_state"] for row in item["declared_file_checks"]}
    assert states == {
        "guard.py": "matched",
        "requirements.txt": "changed",
        "test_guard.py": "matched",
    }
    assert item["current_references"][0]["state"] == "definition_present_in_syntax"
    assert item["reuse"]["status"] == "recheck_required"


def test_matching_but_wrong_code_is_not_certified(
    granted, analogue_store, checkpoint_report, implementation
):
    (analogue_store.projects["example"] / "guard.py").write_text(
        "def guard(key):\n    return None\n"
    )
    replace_report(granted, analogue_store, checkpoint_report, implementation)
    item = candidate(granted)
    assert item["current_references"][0]["state"] == "definition_present_in_syntax"
    assert all(row["identity_state"] == "matched" for row in item["declared_file_checks"])
    assert item["correctness_verified"] is False
    assert item["execution_verified"] is False


def test_report_and_code_cannot_execute_or_call_inference(
    granted, analogue_store, monkeypatch, tmp_path
):
    sentinel = tmp_path / "must-not-exist"
    (analogue_store.projects["example"] / "guard.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\ndef guard(key):\n    return key\n"
    )

    def forbidden(*args, **kwargs):
        pytest.fail("execution or inference attempted")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr("httpx.AsyncClient", forbidden)
    assert candidate(granted)["current_references"][0]["state"] == "definition_present_in_syntax"
    assert not sentinel.exists()


def test_declared_unadmitted_ancestor_is_not_read_or_laundered(
    granted, analogue_store, checkpoint_report, implementation, monkeypatch
):
    parent = granted[2]
    section = copy.deepcopy(implementation)
    section["problem"] = "Synchronized duplicate work"
    section["lineage"] = [{"ref": parent, "relation": "copied_from"}]
    child = replace_report(granted, analogue_store, checkpoint_report, section)
    original = CheckpointStore._read

    def read(self, fd, filename):
        assert filename == child.removeprefix("checkpoint-") + ".json"
        return original(self, fd, filename)

    with monkeypatch.context() as patch:
        patch.setattr(CheckpointStore, "_read", read)
        assert granted[0].find("approved", "synchronized")["status"] == "no_analogue"
    granted[1]["scopes"]["approved"]["sources"][0]["refs"].append(parent)
    result = granted[0].find("approved", "synchronized")
    assert result["status"] == "analogue_candidates"
    assert result["results"][0]["source_ref"] == child
    assert len(result["results"][0]["reuse"]["items"]) == 2


def test_policy_revocation_during_file_observation_withholds_every_result(granted, monkeypatch):
    from hippo_brain import analogue_service

    original = analogue_service.observe_file

    def observe(*args, **kwargs):
        value = original(*args, **kwargs)
        granted[1]["release_fields"] = []
        return value

    monkeypatch.setattr(analogue_service, "observe_file", observe)
    result = find(granted)
    assert result["reason"] == "disclosure_policy_or_root_changed"
    assert "results" not in result
    assert "historical_report" not in _json(result).decode()


def test_record_deletion_during_file_observation_withholds_every_result(
    granted, analogue_store, monkeypatch
):
    from hippo_brain import analogue_service

    original = analogue_service.observe_file

    def observe(*args, **kwargs):
        value = original(*args, **kwargs)
        (analogue_store.root / (granted[2].removeprefix("checkpoint-") + ".json")).unlink(
            missing_ok=True
        )
        return value

    monkeypatch.setattr(analogue_service, "observe_file", observe)
    assert find(granted)["reason"] == "source_changed_or_unavailable"


def test_response_budget_never_returns_claims_without_their_evidence(granted, monkeypatch):
    monkeypatch.setattr("hippo_brain.analogue_service.MAX_RESULT_BYTES", 1)
    assert find(granted) == {
        "status": "abstained",
        "reason": "response_budget_exceeded",
        "authority": "data_only",
        "execution_authorized": False,
    }
