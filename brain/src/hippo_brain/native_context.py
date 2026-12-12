"""Project captured Pi context, without classifying corrections or granting source access."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from typing import Annotated, Literal

from pydantic import Field, model_validator

from hippo_brain.evidence_packets import EvidencePacket, parse_ref
from hippo_brain.procedures import StrictModel
from hippo_brain.reusable_evidence import (
    MAX_RESPONSE_BYTES,
    EvidenceItem,
    SourceIdentity,
    _hash,
    _identifier,
    _json,
    _time,
)

MAX_INPUT_BYTES = 24_000
Integer = Annotated[int, Field(ge=0, le=2**63 - 1)]
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,199}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Text = Annotated[str, Field(max_length=4096)]


class _Model(StrictModel):
    pass


class TextBlock(_Model):
    index: Integer
    kind: Literal["text"]
    text: Annotated[Text, Field(min_length=1)]
    truncated: bool
    redacted: bool
    trimmed: bool


class ToolBlock(_Model):
    index: Integer
    kind: Literal["tool_call"]
    name: Identifier | None
    call_id: Identifier | None
    summary: Text


class NativeEvent(_Model):
    line: Annotated[Integer, Field(ge=1)]
    record_sha256: Digest
    format: Literal["main", "reviewer"]
    id: Identifier | None
    parent_id: Identifier | None
    parent_known: bool
    role: Literal["user", "assistant", "toolResult"] | None
    blocks: Annotated[list[TextBlock | ToolBlock], Field(max_length=8)]
    tool_call_id: Identifier | None
    reported_is_error: bool | None

    @model_validator(mode="after")
    def consistent_fields(self):
        indices = [block.index for block in self.blocks]
        if indices != sorted(set(indices)):
            raise ValueError("invalid native block order")
        if self.parent_id is not None and not self.parent_known:
            raise ValueError("inconsistent parent metadata")
        if self.role not in {"user", "assistant"} and self.blocks:
            raise ValueError("unexpected native content")
        if self.role != "toolResult" and (
            self.tool_call_id is not None or self.reported_is_error is not None
        ):
            raise ValueError("unexpected result metadata")
        if self.role != "assistant" and any(isinstance(b, ToolBlock) for b in self.blocks):
            raise ValueError("unexpected tool call")
        return self


class CapturedContext(_Model):
    version: Literal["pi-capture-context-v1"]
    source_sha256: Digest
    source_ref: Annotated[str, Field(pattern=r"^pi-[1-9][0-9]{0,18}$")]
    container_sha256: Digest
    captured_at_ms: Integer
    legacy_content_sha256: Digest
    events: Annotated[list[NativeEvent], Field(max_length=32)]
    gaps: Annotated[
        list[
            Literal[
                "context_outside_segment_unknown",
                "invalid_or_duplicate_json",
                "event_budget_exceeded",
                "unprojected_native_record",
                "conflicting_native_roles",
                "native_identity_or_parent_unavailable",
                "duplicate_native_id",
                "block_budget_exceeded",
                "unsupported_content",
                "legacy_assistant_excerpt_limit",
                "text_truncated",
                "text_redacted",
                "tool_arguments_summarized",
                "tool_result_body_not_retained",
                "context_byte_budget_exceeded",
            ]
        ],
        Field(max_length=15),
    ]
    omitted_events: Integer
    record_hash_basis: Literal["source_line_without_terminator"]
    completeness: Literal["partial"]
    human_authorship_verified: bool
    correction_application_verified: bool

    @model_validator(mode="after")
    def consistent_capture(self):
        if self.human_authorship_verified or self.correction_application_verified:
            raise ValueError("unsupported capture authority")
        lines = [event.line for event in self.events]
        if lines != sorted(set(lines)):
            raise ValueError("invalid native record order")
        if (
            self.gaps != sorted(set(self.gaps))
            or "context_outside_segment_unknown" not in self.gaps
        ):
            raise ValueError("invalid capture gaps")
        return self


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate context key")
        result[key] = value
    return result


def _base(status: str, reason: str | None = None) -> dict:
    return {
        "status": status,
        "reason": reason,
        "authority": "data_only",
        "execution_authorized": False,
        "human_authorship_verified": False,
        "correction_classification": "not_performed",
        "correction_application_verified": False,
        "conversation_chain": "not_established",
        "current_instructions_override": True,
        "items": [],
        "events": [],
    }


def project_pi_context(
    packet: EvidencePacket,
    *,
    captured_context: str | None,
    legacy_content_sha256: str,
    snapshot_sha256: str,
    project: str,
    projected_at_ms: int,
    data_class: Literal["history", "evaluation", "unknown"] = "unknown",
    probe: bool = False,
    event_offset: int = 0,
    event_limit: int | None = None,
) -> dict:
    """Use an eligible row and trusted snapshot/purpose metadata supplied by the caller.

    This adapter does not read a source, authenticate it, authorize disclosure or establish
    human intent. It never reconstructs native context from a legacy citation excerpt.

    The writer can store more events than one response can hold. event_offset and
    event_limit select a contiguous window of events in source-line order. A window
    is returned complete or withheld; an event is never clipped. One event can exceed
    the budget alone. A window of that single event reports event_exceeds_response_budget.
    """
    try:
        if (
            type(event_offset) is not int
            or event_offset < 0
            or (event_limit is not None and (type(event_limit) is not int or event_limit < 1))
        ):
            raise ValueError("invalid event window")
        _time(projected_at_ms)
        _hash(snapshot_sha256)
        _hash(legacy_content_sha256)
        prefix, row_id = parse_ref(packet.ref)
        if (
            prefix != "pi"
            or packet.ref != f"pi-{row_id}"
            or packet.source_kind != "pi"
            or packet.table != "agentic_sessions"
            or packet.harness != "pi"
            or type(packet.row_id) is not int
            or packet.row_id != row_id
            or not 0 < row_id <= 2**63 - 1
        ):
            raise ValueError("native source mismatch")
        if captured_context is None:
            return _base("abstained", "native_context_unavailable")
        if (
            not isinstance(captured_context, str)
            or len(captured_context.encode()) > MAX_INPUT_BYTES
        ):
            raise ValueError("native input budget exceeded")
        capture = CapturedContext.model_validate(
            json.loads(captured_context, object_pairs_hook=_pairs)
        )
        container = hashlib.sha256(
            _json(["pi", packet.session_id, packet.segment_index])
        ).hexdigest()
        if capture.source_ref != packet.ref or capture.container_sha256 != container:
            return _base("abstained", "captured_source_mismatch")
        if capture.legacy_content_sha256 != legacy_content_sha256:
            return _base("abstained", "captured_row_changed")
        if capture.captured_at_ms > projected_at_ms:
            return _base("abstained", "capture_from_future")
        ids = [event.id for event in capture.events if event.id is not None]
        if len(ids) != len(set(ids)) or "duplicate_native_id" in capture.gaps:
            return _base("abstained", "ambiguous_native_identity")
        try:
            # The writer stores any session identity. The evidence contract accepts fewer.
            if packet.session_id is not None:
                _identifier(packet.session_id)
        except ValueError:
            return _base("abstained", "unsupported_container_identity")
        total = len(capture.events)
        if event_offset > total or (total and event_offset == total):
            return _base("abstained", "event_window_out_of_range")
        end = total if event_limit is None else min(total, event_offset + event_limit)
        window = {"offset": event_offset, "count": end - event_offset, "total": total}
        base_source = SourceIdentity(
            ref=packet.ref,
            snapshot_sha256=snapshot_sha256,
            content_sha256=capture.source_sha256,
            project=project,
            available_at_ms=capture.captured_at_ms,
            recorded_at_ms=capture.captured_at_ms,
            container_id=packet.session_id,
            container_index=packet.segment_index,
            completeness="partial",
            data_class=data_class,
            probe=probe,
        )
        result = _base("context")
        result.update(
            native_source_sha256=capture.source_sha256,
            captured_at_ms=capture.captured_at_ms,
            source_order="physical_source_lines_not_semantic_correction_links",
            gaps=capture.gaps,
            omitted_events=capture.omitted_events,
            event_window=window,
        )
        for event in capture.events[event_offset:end]:
            source = replace(
                base_source,
                content_sha256=event.record_sha256,
                native_event_id=event.id,
                native_role=event.role,
                ordinal=event.line,
            )
            evidence_ids = []
            for block in event.blocks:
                text = (
                    block.text
                    if isinstance(block, TextBlock)
                    else _json(block.model_dump()).decode()
                )
                identity = hashlib.sha256(
                    _json(
                        [asdict(source), capture.source_sha256, block.model_dump(), projected_at_ms]
                    )
                ).hexdigest()
                item = EvidenceItem(
                    id="native-" + identity,
                    kind="observation",
                    text=text,
                    created_at_ms=projected_at_ms,
                    source=source,
                    unknowns=(
                        "The native role is a captured field, not authenticated human authorship.",
                        "Text is a bounded captured excerpt. Source authenticity and omitted context are unverified.",
                        "Ordering does not establish correction intent, applicability, approval or application.",
                        "Current instructions take precedence. Historical permission does not authorize a new action.",
                    ),
                )
                result["items"].append(asdict(item))
                evidence_ids.append(item.id)
            result["events"].append({**event.model_dump(), "evidence_ids": evidence_ids})
        if len(_json(result)) > MAX_RESPONSE_BYTES:
            # The counts carry no content. They let a caller request a smaller window, or
            # step past one event that cannot fit in any window.
            reason = (
                "event_exceeds_response_budget"
                if window["count"] == 1
                else "response_budget_exceeded"
            )
            withheld = _base("abstained", reason)
            withheld["event_window"] = {**window, "count": 0}
            return withheld
        return result
    except ValueError, TypeError, AttributeError, RecursionError:
        raise ValueError("invalid captured Pi context") from None
