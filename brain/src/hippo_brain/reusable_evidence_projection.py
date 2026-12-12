"""Conservative adapter for existing citation packets, not an episode extractor."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, replace
from typing import Literal

from hippo_brain.evidence_packets import EvidencePacket, parse_ref
from hippo_brain.reusable_evidence import EvidenceItem, SourceIdentity, _json, _text, _time

_AGENT_PREFIXES = frozenset({"claude", "codex", "cursor", "opencode", "pi"})
_TABLES = {
    "shell": "events",
    "browser": "browser_events",
    "workflow": "workflow_runs",
    "memory": "memory_chunks",
}


def project_packet(
    packet: EvidencePacket,
    *,
    snapshot_sha256: str,
    project: str,
    available_at_ms: int,
    projected_at_ms: int,
    data_class: Literal["history", "evaluation", "unknown"] = "unknown",
    probe: bool = False,
) -> EvidenceItem:
    """Observe a captured excerpt without manufacturing missing event semantics.

    The caller must already enforce source eligibility and supply trusted snapshot,
    project and classification metadata. Existing packets do not carry those facts.
    Projection creation time is retained, even when that prevents historical reuse.
    """
    if not isinstance(packet, EvidencePacket):
        raise ValueError("expected an evidence packet")
    prefix, row_id = parse_ref(packet.ref)
    table = "agentic_sessions" if prefix in _AGENT_PREFIXES else _TABLES[prefix]
    if type(packet.row_id) is not int or packet.row_id != row_id or packet.table != table:
        raise ValueError("packet source identity mismatch")
    if prefix in _AGENT_PREFIXES:
        harness = "claude-code" if prefix == "claude" else prefix
        if packet.harness != harness:
            raise ValueError("packet harness mismatch")
    _time(projected_at_ms)
    text = _text(packet.excerpt)
    captured = {
        "ref": packet.ref,
        "table": table,
        "excerpt": text,
        "recorded_at_ms": packet.timestamp_ms,
        "container_id": packet.session_id,
        "container_index": packet.segment_index,
    }
    source = SourceIdentity(
        ref=packet.ref,
        snapshot_sha256=snapshot_sha256,
        content_sha256="0" * 64,
        project=project,
        available_at_ms=available_at_ms,
        recorded_at_ms=packet.timestamp_ms,
        container_id=packet.session_id,
        container_index=packet.segment_index,
        completeness="unknown",
        data_class=data_class,
        probe=probe,
    )
    source = replace(source, content_sha256=hashlib.sha256(_json(captured)).hexdigest())
    identity = hashlib.sha256(
        _json({"source": asdict(source), "projected_at_ms": projected_at_ms})
    ).hexdigest()
    return EvidenceItem(
        id="packet-" + identity,
        kind="observation",
        text=text,
        created_at_ms=projected_at_ms,
        source=source,
        unknowns=(
            "Only the captured excerpt is observed; its claims and omitted context are unverified.",
            "Native event identity, event order and event time are not established by a citation packet.",
            "Episode membership, copy lineage and applicability were not reconstructed.",
            "A source-path reference does not establish artifact availability.",
        ),
    )
