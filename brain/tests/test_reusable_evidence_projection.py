from dataclasses import replace

import pytest

from hippo_brain.bench.reusable_evidence_bundle import load_bundle, save_bundle
from hippo_brain.evidence_packets import EvidencePacket, make_agentic_packet, make_shell_packet
from hippo_brain.reusable_evidence import Precondition, ReuseProposal, assess_reuse
from hippo_brain.reusable_evidence_projection import project_packet

SHA = "a" * 64


def packet():
    return EvidencePacket(
        **make_agentic_packet(
            row_id=1,
            harness="pi",
            session_id="native-session",
            segment_index=2,
            timestamp_ms=100,
            summary_text="Captured hypothesis, not a proven conclusion.",
            source_path="/private/source/session.jsonl",
        )
    )


def project(value=None, **kwargs):
    return project_packet(
        value or packet(),
        **(
            dict(snapshot_sha256=SHA, project="hippo", available_at_ms=150, projected_at_ms=200)
            | kwargs
        ),
    )


def assess(record, **kwargs):
    proposal = ReuseProposal(
        (record.id,),
        "Inspect the original source before using the hypothesis.",
        (Precondition("blob", SHA, "Check current blob."),),
        (),
    )
    return assess_reuse(
        [record],
        proposal,
        **(
            dict(
                allowed_projects=frozenset({"hippo"}),
                source_states={record.source.key: "available"},
                artifact_states={},
                excluded_source_keys=frozenset(),
                cutoff_ms=210,
                checked_at_ms=220,
                check_identity="projection-fixture",
                fingerprints={"blob": SHA},
            )
            | kwargs
        ),
    )


def test_preserves_capture_container_without_inventing_native_events_or_episode():
    result = project()
    assert result.source.ref == "pi-1"
    assert result.source.container_id == "native-session"
    assert result.source.container_index == 2
    assert result.source.recorded_at_ms == 100
    assert result.source.occurred_at_ms is None
    assert result.source.native_event_id is None
    assert result.source.ordinal is None
    assert result.source.completeness == "unknown"
    assert result.episode_id is None
    assert not result.links
    assert result.artifact is None
    assert result.unknowns
    assert "/private/source" not in repr(result)
    assert assess(result)["reason"] == "source_excluded"


def test_trusted_history_classification_still_does_not_create_complete_evidence():
    result = project(data_class="history")
    assessed = assess(result)
    assert assessed["status"] == "recheck_required"
    assert set(assessed["reasons"]) == {"incomplete_capture", "unresolved_questions"}
    assert assessed["validity"] == "not_established"
    assert assessed["items"][0]["text"] == result.text


def test_late_projection_is_not_backdated_to_capture_time():
    result = project(data_class="history")
    assert result.created_at_ms == 200
    assert assess(result, cutoff_ms=199)["reason"] == "future_evidence"


def test_ranking_and_source_path_do_not_change_content_or_origin_identity():
    original = packet()
    reranked = replace(original, rank=4, retrieval_score=0.9, source_path="/other/private/source")
    assert project(original) == project(reranked)
    assert (
        project(replace(original, excerpt="Different captured text.")).source.key
        != project(original).source.key
    )
    assert project(original, projected_at_ms=201).id != project(original).id
    assert project(original, projected_at_ms=201).source.key == project(original).source.key


def test_same_known_source_at_two_projection_times_counts_once():
    a = project(data_class="history")
    b = project(projected_at_ms=201, data_class="history")
    proposal = ReuseProposal((a.id, b.id), "Inspect source.", (), ())
    result = assess_reuse(
        [a, b],
        proposal,
        allowed_projects=frozenset({"hippo"}),
        source_states={a.source.key: "available"},
        artifact_states={},
        excluded_source_keys=frozenset(),
        cutoff_ms=210,
        checked_at_ms=220,
        check_identity="fixture",
        fingerprints={},
    )
    assert result["origin_count"] == 1
    assert result["status"] == "recheck_required"


def test_shell_excerpt_does_not_invent_an_execution_result():
    original = EvidencePacket(
        **make_shell_packet(
            event_id=2, timestamp_ms=100, command="pytest fixture.py", source_kind="shell"
        )
    )
    result = project(original, data_class="history")
    assert result.text == "pytest fixture.py"
    assert result.kind == "observation"
    assert result.source.occurred_at_ms is None
    assert any("claims" in unknown for unknown in result.unknowns)
    assert assess(result)["status"] == "recheck_required"


def test_projection_redacts_text_before_binding_content_identity():
    secret = "ghp_" + "A" * 36
    original = replace(packet(), excerpt=f"Never send {secret}")
    projected = project(original)
    assert secret not in repr(projected)
    already_redacted = replace(original, excerpt=projected.text)
    assert project(already_redacted) == projected


@pytest.mark.parametrize(
    "change",
    [
        {"ref": "eval-1"},
        {"table": "unrelated"},
        {"row_id": 2},
        {"row_id": True},
        {"harness": "codex"},
        {"timestamp_ms": True},
        {"timestamp_ms": 151},
        {"session_id": "a" * 201},
        {"segment_index": 2**63},
        {"segment_index": -1},
        {"excerpt": ""},
        {"excerpt": "x" * 4097},
    ],
)
def test_mismatched_or_unbounded_packet_metadata_is_rejected(change):
    with pytest.raises(ValueError):
        project(replace(packet(), **change))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"projected_at_ms": 149},
        {"projected_at_ms": True},
        {"snapshot_sha256": "wrong"},
        {"data_class": "approved"},
        {"project": ""},
    ],
)
def test_missing_trusted_context_cannot_be_inferred_from_excerpt(kwargs):
    with pytest.raises(ValueError):
        project(**kwargs)


def test_projection_persistence_and_reuse_enforce_policy_after_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    record = project(data_class="history")
    path = save_bundle(tmp_path / "packets", [record], created_at_ms=205, expires_at_ms=500)
    (restored,) = load_bundle(path, now_ms=220, revoked_source_keys=frozenset())
    assert restored == record
    assert assess(restored)["status"] == "recheck_required"
    assert (
        assess(restored, excluded_source_keys=frozenset({restored.source.key}))["reason"]
        == "source_excluded"
    )
    assert assess(restored, source_states={})["reason"] == "source_unavailable"
