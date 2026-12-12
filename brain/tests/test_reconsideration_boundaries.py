"""Boundaries of supplied-data comparison. These checks do not qualify task benefit."""

import builtins
import copy
import json
import socket
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest

from hippo_brain import reconsideration as module
from tests import test_reconsideration as fixtures


def test_supplied_reference_does_not_read_a_source_or_execute(monkeypatch):
    payload = fixtures.request()
    payload["excerpts"][0]["ref"] = "http://127.0.0.1/private"

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected external operation")

    with monkeypatch.context() as context:
        for target, name in [
            (builtins, "open"),
            (Path, "read_bytes"),
            (Path, "read_text"),
            (sqlite3, "connect"),
            (subprocess, "run"),
            (socket, "create_connection"),
            (httpx.Client, "send"),
            (httpx.AsyncClient, "send"),
        ]:
            context.setattr(target, name, forbidden)
        result = module.compare_conditions(payload, checked_at_ms=1000)
    assert result["status"] == "comparison"
    assert result["source_identity_verified"] is False
    assert result["environment_checked"] is False


def test_complete_core_packet_or_content_free_abstention(monkeypatch):
    monkeypatch.setattr(module, "MAX_RESULT_BYTES", 1000)
    result = module.compare_conditions(fixtures.request())
    assert result["status"] == "abstained"
    assert result["reason"] == "response_budget_exceeded"
    assert result["candidates"] == []
    assert "batch" not in json.dumps(result)
    assert result["execution_authorized"] is False
    assert result["adoption_authorized"] is False
    assert result["current_instructions_override"] is True


def test_input_byte_cap_precedes_comparison(monkeypatch):
    monkeypatch.setattr(module, "MAX_INPUT_BYTES", 128)
    with pytest.raises(ValueError, match="conditional input exceeds byte limit"):
        module.compare_conditions(fixtures.request())


def test_exact_unicode_quote_offsets_and_bounded_condition_identity():
    payload = fixtures.request()
    payload["excerpts"][0]["text"] = "Δ " + payload["excerpts"][0]["text"]
    payload["excerpts"][0]["ref"] = "supplied:folder name/café;example"
    candidate = fixtures.candidate(payload)
    receipt = next(
        item for item in candidate["quote_receipts"] if item["quote"] == "Use batch requests"
    )
    assert receipt["character_start"] == 2
    body = payload["excerpts"][0]["text"]
    assert body[receipt["character_start"] : receipt["character_end"]] == receipt["quote"]
    condition = candidate["objections"][0]["precondition"]
    assert condition["name"].startswith("condition:")
    assert len(condition["name"]) == len("condition:") + 64


def test_identical_claims_do_not_become_independent_evidence():
    payload = fixtures.request()
    payload["current_facts"].append(copy.deepcopy(payload["current_facts"][-1]))
    candidate = fixtures.candidate(payload)
    assert candidate["state"] == "changed"
    assert len(candidate["current_claims"]["batch_api"]) == 2
    assert "independent" not in candidate
    assert all(item["evidence"]["source"] is None for item in candidate["source_excerpts"])


def test_supplied_excerpts_do_not_pass_source_reuse_admission():
    from hippo_brain.reusable_evidence import EvidenceItem, ReuseProposal, assess_reuse

    candidate = fixtures.candidate(fixtures.request())
    items = [EvidenceItem(**item["evidence"]) for item in candidate["source_excerpts"]]
    proposal = ReuseProposal(
        evidence_ids=(items[0].id,),
        next_use="Review the supplied claim",
        preconditions=(),
        unknowns=(),
    )
    result = assess_reuse(
        items,
        proposal,
        allowed_projects=frozenset(),
        source_states={},
        artifact_states={},
        excluded_source_keys=frozenset(),
        cutoff_ms=1000,
        checked_at_ms=1000,
        check_identity="authored_supplied_origin_check",
        fingerprints={},
    )
    assert result["status"] == "abstained"
    assert result["reason"] == "missing_origin"


def test_unknown_objection_is_not_dropped_when_another_changes():
    payload = fixtures.request()
    payload["records"][0]["objections"].append({"id": "unstated"})
    result = fixtures.candidate(payload)
    assert len(result["objections"]) == 2
    assert result["objections"][0]["state"] == "changed"
    assert result["objections"][1]["state"] == "unknown"
    assert result["state"] == "unknown"
    assert result["review_suggested"] is False


@pytest.mark.parametrize("value", [True, -1, 1.0, 2**63])
def test_internal_check_time_validation(value):
    with pytest.raises(ValueError, match="invalid conditional comparison time"):
        module.compare_conditions(fixtures.request(), checked_at_ms=value)


@pytest.mark.parametrize(
    "change",
    [
        "empty_objections",
        "empty_scope",
        "unknown_kind",
        "unknown_quote",
        "empty_value",
        "extra_approval",
    ],
)
def test_invalid_or_authority_shaped_data_is_rejected(change):
    payload = fixtures.request()
    record = payload["records"][0]
    if change == "empty_objections":
        record["objections"] = []
    elif change == "empty_scope":
        record["applicability"] = []
    elif change == "unknown_kind":
        record["objections"][0]["kind"] = "approved"
    elif change == "unknown_quote":
        record["evidence"]["excerpt"] = "unavailable_source"
    elif change == "empty_value":
        payload["current_facts"][0]["value"] = " "
    else:
        record["approval_verified"] = True
    with pytest.raises(ValueError):
        module.compare_conditions(payload)


def test_documented_input_exercises_all_three_comparison_states():
    text = (Path(__file__).resolve().parents[2] / "docs/mcp-reference.md").read_text()
    section = text.split("### `compare_reconsideration`", 1)[1].split("## Tools", 1)[0]
    body = section.split("```json\n", 1)[1].split("```", 1)[0]
    payload = json.loads(body)
    assert fixtures.candidate(payload)["state"] == "changed"
    payload["excerpts"][1]["text"] = "service=example; batch=unavailable"
    payload["current_facts"][-1]["value"] = "unavailable"
    payload["current_facts"][-1]["evidence"][0]["text"] = "batch=unavailable"
    assert fixtures.candidate(payload)["state"] == "unchanged"
    payload["current_facts"].pop()
    result = fixtures.candidate(payload)
    assert result["state"] == "unknown"
    assert result["review_suggested"] is False
