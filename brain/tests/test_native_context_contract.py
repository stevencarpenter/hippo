"""Shared authored contract also checked against the Rust capture writer."""

import hashlib
import json
from pathlib import Path

from hippo_brain.native_context import project_pi_context
from tests.test_native_context import packet

FIXTURES = Path(__file__).resolve().parents[2] / "crates/hippo-daemon/tests/fixtures/pi"


def check_stored_context(raw: str) -> dict:
    """Check either the expected fixture or bytes emitted by the Rust persistence test."""
    context = json.loads(raw)
    source = (FIXTURES / "context-v1.jsonl").read_bytes()
    assert context["source_sha256"] == hashlib.sha256(source).hexdigest()
    for event, line in zip(context["events"], source.splitlines()[1:], strict=True):
        assert event["record_sha256"] == hashlib.sha256(line).hexdigest()
    result = project_pi_context(
        packet(),
        captured_context=raw,
        legacy_content_sha256=context["legacy_content_sha256"],
        # This is an authored snapshot placeholder, not a database attestation.
        snapshot_sha256="d" * 64,
        project="example",
        projected_at_ms=context["captured_at_ms"] + 1,
        data_class="evaluation",
    )
    assert result["status"] == "context"
    assert [e["id"] for e in result["events"]] == ["request", "action", "correction", "response"]
    assert result["events"][2]["parent_id"] == "action"
    assert [item["source"]["native_role"] for item in result["items"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert result["correction_classification"] == "not_performed"
    assert result["human_authorship_verified"] is False
    assert result["correction_application_verified"] is False
    assert result["execution_authorized"] is False
    assert all(item["source"]["data_class"] == "evaluation" for item in result["items"])
    return result


def test_shared_native_context_contract():
    check_stored_context((FIXTURES / "context-v1.expected.json").read_text())
