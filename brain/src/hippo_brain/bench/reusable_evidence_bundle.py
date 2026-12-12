"""Private development bundles for reusable evidence; no index or runtime integration."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict
from pathlib import Path

from hippo_brain.bench.claim_packets import create_directory, write_artifact
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import canonical
from hippo_brain.reusable_evidence import (
    MAX_ITEMS,
    SCHEMA_VERSION,
    ArtifactReference,
    EvidenceItem,
    EvidenceLink,
    SourceIdentity,
)

MAX_BUNDLE_BYTES = 1_048_576


def _epoch(value: int) -> None:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("invalid epoch milliseconds")


def _private_file(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("bundle must be an owner-private regular file")
    if info.st_size > MAX_BUNDLE_BYTES:
        raise ValueError("bundle byte limit exceeded")


def _payload(items: Sequence[EvidenceItem], created_at_ms: int, expires_at_ms: int) -> dict:
    _epoch(created_at_ms)
    _epoch(expires_at_ms)
    if created_at_ms >= expires_at_ms:
        raise ValueError("invalid bundle retention interval")
    if not 1 <= len(items) <= MAX_ITEMS or any(not isinstance(i, EvidenceItem) for i in items):
        raise ValueError("invalid bundle items")
    if len({i.id for i in items}) != len(items):
        raise ValueError("duplicate bundle identity")
    if any(i.created_at_ms > created_at_ms for i in items):
        raise ValueError("bundle predates an item")
    return {
        "schema_version": SCHEMA_VERSION,
        "purpose": "private_development",
        "created_at_ms": created_at_ms,
        "expires_at_ms": expires_at_ms,
        "items": [asdict(item) for item in items],
    }


def save_bundle(
    root: Path,
    items: Sequence[EvidenceItem],
    *,
    created_at_ms: int,
    expires_at_ms: int,
) -> Path:
    """Publish once outside Git/live data, using the existing atomic artifact writer."""
    payload = _payload(items, created_at_ms, expires_at_ms)
    body = (canonical(payload) + "\n").encode("utf-8")
    if len(body) > MAX_BUNDLE_BYTES:
        raise ValueError("bundle byte limit exceeded")
    root = root.expanduser()
    if root.is_symlink():
        raise ValueError("bundle root cannot be a symlink")
    root = external_path(root)
    if not root.exists():
        create_directory(root)
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("bundle root must be an owner-private directory")
    path = root / (hashlib.sha256(body).hexdigest() + ".json")
    if path.exists() or path.is_symlink():
        raise FileExistsError("bundle already exists")
    write_artifact(path, payload)
    return path


def _item(value: dict) -> EvidenceItem:
    if not isinstance(value, dict):
        raise ValueError("invalid bundle item")
    data = dict(value)
    if data.get("source") is not None:
        data["source"] = SourceIdentity(**data["source"])
    if data.get("artifact") is not None:
        data["artifact"] = ArtifactReference(**data["artifact"])
    data["links"] = tuple(EvidenceLink(**link) for link in data.get("links", ()))
    return EvidenceItem(**data)


def load_bundle(
    path: Path, *, now_ms: int, revoked_source_keys: frozenset[str]
) -> tuple[EvidenceItem, ...]:
    """Load local development data, not permission to retrieve or act on its contents.

    The caller supplies current revocations from trusted storage and must still use
    assess_reuse before disclosure. A hash proves integrity, not source authenticity.
    Expired bundles remain on disk for explicit owner deletion; they are not returned.
    """
    _epoch(now_ms)
    if not isinstance(revoked_source_keys, AbstractSet):
        raise ValueError("invalid revocation set")
    path = path.expanduser()
    if path.is_symlink():
        raise ValueError("bundle cannot be a symlink")
    path = external_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _private_file(stream.fileno())
        body = stream.read(MAX_BUNDLE_BYTES + 1)
    if len(body) > MAX_BUNDLE_BYTES:
        raise ValueError("bundle byte limit exceeded")
    if path.name != hashlib.sha256(body).hexdigest() + ".json":
        raise ValueError("bundle content identity mismatch")
    try:
        value = json.loads(body)
        if not isinstance(value, dict) or set(value) != {
            "schema_version",
            "purpose",
            "created_at_ms",
            "expires_at_ms",
            "items",
        }:
            raise ValueError("invalid bundle envelope")
        if (
            type(value["schema_version"]) is not int
            or value["schema_version"] != SCHEMA_VERSION
            or value["purpose"] != "private_development"
        ):
            raise ValueError("unsupported bundle schema or purpose")
        _epoch(value["created_at_ms"])
        _epoch(value["expires_at_ms"])
        if not value["created_at_ms"] <= now_ms < value["expires_at_ms"]:
            raise ValueError("bundle is future-dated or expired")
        if not isinstance(value["items"], list) or not 1 <= len(value["items"]) <= MAX_ITEMS:
            raise ValueError("invalid bundle item count")
        items = tuple(_item(record) for record in value["items"])
        normalized = _payload(items, value["created_at_ms"], value["expires_at_ms"])
        if (canonical(normalized) + "\n").encode("utf-8") != body:
            raise ValueError("noncanonical or unredacted bundle")
    except TypeError, KeyError, UnicodeError, RecursionError, ValueError:
        raise ValueError("invalid, expired or noncanonical evidence bundle") from None
    if any(item.source is not None and item.source.key in revoked_source_keys for item in items):
        raise ValueError("bundle contains revoked source data")
    return items
