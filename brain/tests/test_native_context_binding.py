"""Row-binding regressions found during direct implementing-parent audit."""

import json
from dataclasses import replace

import pytest

from hippo_brain.native_context import project_pi_context
from tests.test_native_context import capture, packet


def compare(source):
    return project_pi_context(
        source,
        captured_context=json.dumps(capture()),
        legacy_content_sha256="c" * 64,
        snapshot_sha256="d" * 64,
        project="example",
        projected_at_ms=2000,
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"ref": "pi-2", "row_id": 2},
        {"session_id": "different-session"},
        {"segment_index": 1},
    ],
)
def test_captured_context_cannot_be_attached_to_another_source(changed):
    result = compare(replace(packet(), **changed))
    assert result["status"] == "abstained"
    assert result["reason"] == "captured_source_mismatch"
    assert result["items"] == result["events"] == []


def test_same_source_binding_control():
    result = compare(packet())
    assert result["status"] == "context"
    assert len(result["items"]) == 4
