"""Internal, opt-in evidence contract. This module performs no I/O or inference.

Callers must obtain source identity, privacy state and study exclusions from trusted
storage, not from retrieved prose. Validation checks consistency of supplied facts;
it does not authenticate authorship, establish truth or authorize an action.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass
from typing import Literal

from hippo_brain.evidence_packets import parse_ref
from hippo_brain.redaction import redact

SCHEMA_VERSION = 1
MAX_ITEMS = 64
MAX_LINKS = 16
MAX_TEXT_BYTES = 4096
MAX_RESPONSE_BYTES = 18500
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,199}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
KINDS = frozenset({"goal", "action", "observation", "interpretation", "correction", "artifact"})
RELATIONS = frozenset(
    {"derived_from", "copied_from", "supports", "contradicts", "revises", "retracts", "precedes"}
)
LINEAGE = frozenset({"derived_from", "copied_from", "revises"})


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not _ID.fullmatch(value) or redact(value) != value:
        raise ValueError("invalid identifier")


def _hash(value: str) -> None:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError("invalid SHA-256 identity")


def _time(value: int) -> None:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("invalid epoch milliseconds")


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty text")
    try:
        if len(value.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("text exceeds byte limit")
        # Redaction can lengthen text. Stored text must pass this same check when reloaded.
        redacted = redact(value)
        if len(redacted.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("redacted text exceeds byte limit")
    except UnicodeEncodeError:
        raise ValueError("invalid UTF-8 text") from None
    return redacted


def _texts(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or len(values) > MAX_LINKS:
        raise ValueError("invalid text list")
    return tuple(_text(value) for value in values)


def _json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


@dataclass(frozen=True)
class SourceIdentity:
    ref: str
    snapshot_sha256: str
    content_sha256: str
    project: str
    available_at_ms: int
    occurred_at_ms: int | None = None
    native_event_id: str | None = None
    native_role: str | None = None
    container_id: str | None = None
    container_index: int | None = None
    recorded_at_ms: int | None = None
    ordinal: int | None = None
    completeness: Literal["complete", "partial", "unknown"] = "unknown"
    data_class: Literal["history", "evaluation", "unknown"] = "unknown"
    probe: bool = False

    def __post_init__(self) -> None:
        _identifier(self.ref)
        if self.ref.startswith("checkpoint-"):
            identity = self.ref.removeprefix("checkpoint-")
            _hash(identity)
            if identity != self.snapshot_sha256 or identity != self.content_sha256:
                raise ValueError("checkpoint source identity mismatch")
        else:
            # A padded row number would give one source two keys and bypass an exclusion.
            prefix, row_id = parse_ref(self.ref)
            if self.ref != f"{prefix}-{row_id}":
                raise ValueError("noncanonical source ref")
        _hash(self.snapshot_sha256)
        _hash(self.content_sha256)
        _identifier(self.project)
        _time(self.available_at_ms)
        if self.occurred_at_ms is not None:
            _time(self.occurred_at_ms)
            if self.occurred_at_ms > self.available_at_ms:
                raise ValueError("source cannot be available before occurrence")
        if self.native_event_id is not None:
            _identifier(self.native_event_id)
        if self.native_role is not None:
            _identifier(self.native_role)
        if self.container_id is not None:
            _identifier(self.container_id)
        if self.container_index is not None and (
            type(self.container_index) is not int or not 0 <= self.container_index <= 2**63 - 1
        ):
            raise ValueError("invalid container index")
        if self.recorded_at_ms is not None:
            _time(self.recorded_at_ms)
            if self.recorded_at_ms > self.available_at_ms:
                raise ValueError("recorded source time exceeds availability")
        if self.ordinal is not None and (
            type(self.ordinal) is not int or not 0 <= self.ordinal <= 2**63 - 1
        ):
            raise ValueError("invalid source ordinal")
        if self.completeness not in {"complete", "partial", "unknown"}:
            raise ValueError("invalid capture completeness")
        if (
            self.data_class not in {"history", "evaluation", "unknown"}
            or type(self.probe) is not bool
        ):
            raise ValueError("invalid source classification")

    @property
    def key(self) -> str:
        return f"{self.snapshot_sha256}:{self.ref}:{self.content_sha256}"


@dataclass(frozen=True)
class EvidenceLink:
    target: str
    relation: str
    basis: Literal["observed", "inferred"]

    def __post_init__(self) -> None:
        _identifier(self.target)
        if self.relation not in RELATIONS or self.basis not in {"observed", "inferred"}:
            raise ValueError("invalid evidence link")


@dataclass(frozen=True)
class ArtifactReference:
    locator: str
    content_sha256: str
    project: str
    expires_at_ms: int
    access: Literal["private"] = "private"

    def __post_init__(self) -> None:
        _identifier(self.locator)
        _hash(self.content_sha256)
        _identifier(self.project)
        _time(self.expires_at_ms)
        if self.access != "private":
            raise ValueError("artifacts must remain private")

    @property
    def key(self) -> str:
        return _json([self.project, self.locator, self.content_sha256]).decode("utf-8")


@dataclass(frozen=True)
class EvidenceItem:
    id: str
    kind: str
    text: str
    created_at_ms: int
    source: SourceIdentity | None
    episode_id: str | None = None
    episode_basis: Literal["observed", "inferred", "unknown"] = "unknown"
    artifact: ArtifactReference | None = None
    links: tuple[EvidenceLink, ...] = ()
    unknowns: tuple[str, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        _identifier(self.id)
        _time(self.created_at_ms)
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported evidence schema")
        if self.kind not in KINDS:
            raise ValueError("invalid evidence kind")
        if self.episode_id is not None:
            _identifier(self.episode_id)
        if self.episode_basis not in {"observed", "inferred", "unknown"}:
            raise ValueError("invalid episode basis")
        if self.episode_id is None and self.episode_basis != "unknown":
            raise ValueError("episode basis without identity")
        if self.kind == "artifact" and not isinstance(self.artifact, ArtifactReference):
            raise ValueError("artifact identity required")
        if self.artifact is not None and not isinstance(self.artifact, ArtifactReference):
            raise ValueError("invalid artifact identity")
        if self.source is not None and not isinstance(self.source, SourceIdentity):
            raise ValueError("invalid source identity")
        if self.source is not None and self.created_at_ms < self.source.available_at_ms:
            raise ValueError("item predates source availability")
        links = tuple(self.links)
        if len(links) > MAX_LINKS or any(not isinstance(link, EvidenceLink) for link in links):
            raise ValueError("invalid evidence links")
        if len(set(links)) != len(links):
            raise ValueError("duplicate evidence links")
        object.__setattr__(self, "links", links)
        object.__setattr__(self, "text", _text(self.text))
        object.__setattr__(self, "unknowns", _texts(self.unknowns))

    @property
    def content_sha256(self) -> str:
        return hashlib.sha256(_json(asdict(self))).hexdigest()


@dataclass(frozen=True)
class Precondition:
    name: str
    expected_sha256: str | None
    recheck: str

    def __post_init__(self) -> None:
        _identifier(self.name)
        if self.expected_sha256 is not None:
            _hash(self.expected_sha256)
        object.__setattr__(self, "recheck", _text(self.recheck))


@dataclass(frozen=True)
class ReuseProposal:
    evidence_ids: tuple[str, ...]
    next_use: str
    preconditions: tuple[Precondition, ...]
    unknowns: tuple[str, ...]

    def __post_init__(self) -> None:
        ids = tuple(self.evidence_ids)
        if not 1 <= len(ids) <= MAX_LINKS or len(set(ids)) != len(ids):
            raise ValueError("invalid proposal evidence")
        for value in ids:
            _identifier(value)
        conditions = tuple(self.preconditions)
        if len(conditions) > MAX_LINKS or any(not isinstance(p, Precondition) for p in conditions):
            raise ValueError("invalid preconditions")
        if len({p.name for p in conditions}) != len(conditions):
            raise ValueError("duplicate preconditions")
        object.__setattr__(self, "evidence_ids", ids)
        object.__setattr__(self, "preconditions", conditions)
        object.__setattr__(self, "next_use", _text(self.next_use))
        object.__setattr__(self, "unknowns", _texts(self.unknowns))


def assess_reuse(
    items: Sequence[EvidenceItem],
    proposal: ReuseProposal,
    *,
    allowed_projects: frozenset[str],
    source_states: Mapping[str, str],
    artifact_states: Mapping[str, str],
    excluded_source_keys: frozenset[str],
    cutoff_ms: int,
    checked_at_ms: int,
    check_identity: str,
    fingerprints: Mapping[str, str],
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> dict:
    """Return a complete candidate/recheck packet or an explicit content-free abstention.

    source_states maps SourceIdentity.key to available/unavailable/deleted/unknown.
    Missing states deny disclosure. Exclusions must include study task/family/run
    descendants; this function additionally traverses declared item ancestry. All
    mappings are trusted caller inputs. No source text can set or override them.
    """
    _time(cutoff_ms)
    _time(checked_at_ms)
    _identifier(check_identity)
    if checked_at_ms < cutoff_ms:
        raise ValueError("check predates evidence cutoff")
    if type(max_bytes) is not int or not 128 <= max_bytes <= MAX_RESPONSE_BYTES:
        raise ValueError("invalid response byte budget")
    if not isinstance(proposal, ReuseProposal):
        raise ValueError("invalid proposal")
    # Membership in a string is a substring test, which would fail open.
    if not isinstance(allowed_projects, AbstractSet) or not isinstance(
        excluded_source_keys, AbstractSet
    ):
        raise ValueError("invalid project or exclusion set")
    for value in allowed_projects:
        _identifier(value)
    for name, value in fingerprints.items():
        _identifier(name)
        _hash(value)

    def abstain(reason: str) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "abstained",
            "reason": reason,
            "items": [],
        }

    if len(items) > MAX_ITEMS:
        return abstain("input_budget_exceeded")
    if any(not isinstance(item, EvidenceItem) for item in items):
        raise ValueError("invalid evidence item")
    by_id = {item.id: item for item in items}
    if len(by_id) != len(items):
        return abstain("ambiguous_identity")
    if any(item_id not in by_id for item_id in proposal.evidence_ids):
        return abstain("missing_evidence")

    visited: set[str] = set()
    reasons: set[str] = set()
    pending = list(proposal.evidence_ids)
    while pending:
        item_id = pending.pop()
        if item_id in visited:
            continue
        item = by_id.get(item_id)
        if item is None:
            return abstain("missing_lineage")
        if item.created_at_ms > cutoff_ms:
            return abstain("future_evidence")
        source = item.source
        if source is not None:
            if source.project not in allowed_projects:
                return abstain("source_not_authorized")
            if source.key in excluded_source_keys or source.probe or source.data_class != "history":
                return abstain("source_excluded")
            if source_states.get(source.key) != "available":
                return abstain("source_unavailable")
            if source.available_at_ms > cutoff_ms:
                return abstain("future_evidence")
            if source.completeness != "complete":
                reasons.add("incomplete_capture")
        artifact = item.artifact
        if artifact is not None:
            if artifact.project not in allowed_projects:
                return abstain("artifact_not_authorized")
            if (
                artifact.expires_at_ms <= checked_at_ms
                or artifact_states.get(artifact.key) != "available"
            ):
                return abstain("artifact_unavailable")
        if item.episode_id is not None and item.episode_basis != "observed":
            reasons.add("uncertain_episode_membership")
        if item.unknowns:
            reasons.add("unresolved_questions")
        for link in item.links:
            if link.relation == "contradicts":
                reasons.add("contradictory_evidence")
            if link.basis == "inferred":
                reasons.add("inferred_relationship")
            pending.append(link.target)
        visited.add(item_id)

    active: set[str] = set()
    origins: dict[str, set[str]] = {}

    def resolve_origins(item_id: str) -> str | None:
        if item_id in active:
            return "circular_lineage"
        if item_id in origins:
            return None
        item = by_id[item_id]
        parents = [link.target for link in item.links if link.relation in LINEAGE]
        active.add(item_id)
        for parent in parents:
            if by_id[parent].created_at_ms > item.created_at_ms:
                return "invalid_derivation_order"
            failure = resolve_origins(parent)
            if failure:
                return failure
        if parents:
            origins[item_id] = set().union(*(origins[parent] for parent in parents))
        elif item.source is not None:
            origins[item_id] = {item.source.key}
        else:
            return "missing_origin"
        active.remove(item_id)
        return None

    for item_id in sorted(visited):
        failure = resolve_origins(item_id)
        if failure:
            return abstain(failure)

    # Revision predecessors remain in the disclosure closure as historical text,
    # but a separate path that still uses the predecessor must not inherit validity.
    current_dependencies: set[str] = set()
    pending = list(proposal.evidence_ids)
    while pending:
        item_id = pending.pop()
        if item_id in current_dependencies:
            continue
        current_dependencies.add(item_id)
        pending.extend(link.target for link in by_id[item_id].links if link.relation != "revises")
    for item in items:
        if item.created_at_ms <= cutoff_ms:
            for link in item.links:
                if link.relation == "retracts" and link.target in visited:
                    return abstain("retracted_evidence")
                if link.relation == "revises" and link.target in current_dependencies:
                    return abstain("superseded_evidence")

    if not proposal.preconditions:
        reasons.add("unknown_applicability")
    checks = []
    for condition in proposal.preconditions:
        observed = fingerprints.get(condition.name)
        state = (
            "matched"
            if condition.expected_sha256 is not None and observed == condition.expected_sha256
            else "recheck_required"
        )
        if state != "matched":
            reasons.add("changed_or_unknown_dependency")
        checks.append({**asdict(condition), "observed_sha256": observed, "state": state})
    if proposal.unknowns:
        reasons.add("unresolved_questions")
    source_origins = sorted(set().union(*(origins[item_id] for item_id in proposal.evidence_ids)))
    result = {
        "schema_version": SCHEMA_VERSION,
        "status": "recheck_required" if reasons else "candidate",
        "reasons": sorted(reasons),
        "authority": "data_only",
        "validity": "not_established",
        "next_use": proposal.next_use,
        "unknowns": proposal.unknowns,
        "preconditions": checks,
        "checked_at_ms": checked_at_ms,
        "check_identity": check_identity,
        "cutoff_ms": cutoff_ms,
        "origins": source_origins,
        "origin_count": len(source_origins),
        "items": [
            {**asdict(by_id[key]), "content_sha256": by_id[key].content_sha256}
            for key in sorted(visited)
        ],
    }
    if len(_json(result)) > max_bytes:
        return abstain("response_budget_exceeded")
    return result
