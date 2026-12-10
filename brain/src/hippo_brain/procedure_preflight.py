"""Caller-declared file-byte conditions, not complete or authenticated prerequisites."""

from pathlib import Path
from typing import Annotated

from pydantic import ConfigDict, Field, field_validator

from hippo_brain.investigations import _condition_name, _file_hash, _relative_file
from hippo_brain.procedures import StrictModel
from hippo_brain.reusable_evidence import Precondition

MAX_FILE_PREREQUISITES = 8
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class DeclaredFilePrerequisite(StrictModel):
    model_config = ConfigDict(frozen=True)

    path: Annotated[str, Field(min_length=1, max_length=180)]
    expected_sha256: Digest | None

    @field_validator("path")
    @classmethod
    def repository_file(cls, value: str) -> str:
        parts = _relative_file(value)
        if any(part.casefold() == ".git" for part in parts):
            raise ValueError("invalid procedure prerequisite path")
        return value


FilePrerequisites = Annotated[
    list[DeclaredFilePrerequisite], Field(max_length=MAX_FILE_PREREQUISITES)
]


def normalize_file_prerequisites(value) -> tuple[DeclaredFilePrerequisite, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_FILE_PREREQUISITES:
        raise ValueError("invalid declared file prerequisites")
    # Revalidate direct callers' model instances; do not trust mutable input state.
    conditions = tuple(
        DeclaredFilePrerequisite.model_validate(
            item.model_dump() if isinstance(item, DeclaredFilePrerequisite) else item
        )
        for item in value
    )
    if len({item.path for item in conditions}) != len(conditions):
        raise ValueError("duplicate declared file prerequisite")
    return conditions


def observe_file_prerequisites(
    root: Path, declared: tuple[DeclaredFilePrerequisite, ...]
) -> tuple[tuple[Precondition, ...], dict[str, str]]:
    """Reuse bounded no-symlink checkpoint reads; never return contents or infer baselines."""
    if not root.is_absolute() or root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise ValueError("configured procedure root changed")
    conditions = []
    fingerprints = {}
    for item in declared:
        name = _condition_name("file:" + item.path)
        conditions.append(
            Precondition(
                name,
                item.expected_sha256,
                "Review this caller-declared file identity before considering any procedure step.",
            )
        )
        # An unknown baseline cannot pass. Do not read bytes just to invent a baseline.
        if item.expected_sha256 is not None:
            observed = _file_hash(root, item.path)
            if observed is not None:
                fingerprints[name] = observed
    return tuple(conditions), fingerprints


def file_check_report(declared: tuple[DeclaredFilePrerequisite, ...], reuse: dict) -> dict:
    """Report only the declared subset; overall evidence status does not authorize binding."""
    checks = []
    for item, check in zip(declared, reuse["preconditions"], strict=True):
        if check["name"] != _condition_name("file:" + item.path):
            raise ValueError("inconsistent declared file checks")
        reason = (
            "expected_identity_unknown"
            if item.expected_sha256 is None
            else "file_unavailable_or_uncheckable"
            if check["observed_sha256"] is None
            else "identity_changed"
            if check["state"] != "matched"
            else None
        )
        checks.append({"path": item.path, **check, "reason": reason})
    return {
        "status": (
            "not_requested"
            if not checks
            else "matched"
            if all(c["state"] == "matched" for c in checks)
            else "recheck_required"
        ),
        "expectation_origin": "caller_declared_unverified",
        "scope": "Named file-byte identities only, not compatibility or complete prerequisites.",
        "atomic_snapshot": False,
        "checks": checks,
    }
