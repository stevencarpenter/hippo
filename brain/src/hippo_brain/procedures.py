"""Review-only procedure interpretations and literal argument binding.

This module does not execute commands, install instructions, or certify a
procedure. Argument structure and path checks do not establish command safety.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hippo_brain.redaction import redact

MAX_DRAFT_BYTES = 12_000
MAX_RESULT_BYTES = 18_000
Text = Annotated[str, Field(min_length=1, max_length=800, pattern=r"\S")]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Ref = Annotated[str, Field(pattern=r"^shell-[1-9][0-9]{0,18}$")]
_ARG = re.compile(r"[A-Za-z0-9_./:=+@,-]{1,240}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
_PART = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
_SHELLS = {"sh", "bash", "zsh", "fish", "dash", "csh", "tcsh", "cmd", "powershell", "pwsh", "eval"}


def canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @model_validator(mode="after")
    def restricted_text(self):
        def visit(value):
            if isinstance(value, str):
                if redact(value) != value or any(ord(c) < 32 and c not in "\n\t" for c in value):
                    raise ValueError("procedure contains restricted text")
            elif isinstance(value, dict):
                for key, item in value.items():
                    visit(key)
                    visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)

        visit(self.model_dump())
        return self


class Quote(StrictModel):
    ref: Ref
    quote: Text


class Claim(StrictModel):
    text: Text
    evidence: list[Quote] = Field(min_length=1, max_length=4)


class Parameter(StrictModel):
    name: Name
    kind: Literal["token", "relative_path"]


class ParameterSlot(StrictModel):
    parameter: Name


def _argument_value(argument: str) -> str:
    prefix, separator, value = argument.partition("=")
    if separator and "/" in prefix:
        raise ValueError("unsupported path before argument separator")
    return value if separator else argument


class Step(StrictModel):
    description: Text
    role: Literal["essential", "incidental", "unknown"]
    evidence: list[Quote] = Field(min_length=1, max_length=4)
    argv: list[str | ParameterSlot] | None = Field(max_length=24)
    expected_observations: list[Claim] = Field(max_length=4)
    side_effects: list[Claim] = Field(max_length=4)

    @model_validator(mode="after")
    def argument_structure(self):
        if self.argv is None:
            return self
        if not self.argv or not isinstance(self.argv[0], str) or not _TOKEN.fullmatch(self.argv[0]):
            raise ValueError("procedure requires a fixed executable name")
        if self.argv[0].lower() in _SHELLS:
            raise ValueError("shell programs cannot be parameterized")
        for arg in self.argv:
            if isinstance(arg, str):
                if not _ARG.fullmatch(arg) or arg in {"-c", "--command", "-e", "--eval"}:
                    raise ValueError("unsupported literal argument")
                # Do not turn an absolute historical path into a proposed host target.
                value = _argument_value(arg)
                if (
                    value.startswith("/")
                    or "://" in value
                    or any(p == ".." or p.casefold() == ".git" for p in value.split("/"))
                ):
                    raise ValueError("host or traversal path in procedure argument")
        return self


class ProcedureDraft(StrictModel):
    purpose: Text
    parameters: list[Parameter] = Field(max_length=8)
    environment: list[Claim] = Field(max_length=8)
    capabilities: list[Claim] = Field(max_length=8)
    read_only_preflight: list[Claim] = Field(max_length=8)
    steps: list[Step] = Field(min_length=1, max_length=8)
    stop_conditions: list[Claim] = Field(max_length=8)
    recovery: list[Claim] = Field(max_length=8)
    unknowns: list[Text] = Field(max_length=8)

    @model_validator(mode="after")
    def complete_parameters(self):
        names = [p.name for p in self.parameters]
        used = {
            a.parameter for s in self.steps for a in (s.argv or []) if isinstance(a, ParameterSlot)
        }
        if len(set(names)) != len(names) or used != set(names):
            raise ValueError("procedure parameters must be unique and used in whole argument slots")
        if len(canonical(self.model_dump())) > MAX_DRAFT_BYTES:
            raise ValueError("procedure draft exceeds byte limit")
        return self


def _relative_path(value: str, root: Path) -> None:
    parts = value.split("/")
    if not parts or any(
        not _PART.fullmatch(p) or p in {".", ".."} or p.casefold() == ".git" or p.startswith("-")
        for p in parts
    ):
        raise ValueError("invalid project-relative procedure path")
    try:
        if not (root / value).resolve().is_relative_to(root):
            raise ValueError("procedure path escapes configured project")
    except OSError, RuntimeError:
        raise ValueError("procedure path cannot be checked") from None


def bind_arguments(
    draft: ProcedureDraft, bindings: dict[str, str], *, project_root: Path
) -> list[list[str]]:
    """Return argv data, not a shell string or permission to execute it.

    Declared relative_path parameters and slash-containing literals are checked
    against the current project. Other operands are not identified as paths.
    This is not a disposable-boundary check or protection against later changes.
    """
    if not isinstance(draft, ProcedureDraft) or not isinstance(bindings, dict):
        raise ValueError("invalid procedure binding")
    if set(bindings) != {p.name for p in draft.parameters}:
        raise ValueError("bind exactly the declared procedure parameters")
    if not project_root.is_absolute() or project_root.is_symlink() or not project_root.is_dir():
        raise ValueError("invalid configured project root")
    root = project_root.resolve()
    for parameter in draft.parameters:
        value = bindings[parameter.name]
        if not isinstance(value, str) or len(value) > 240 or redact(value) != value:
            raise ValueError("invalid procedure parameter value")
        if parameter.kind == "token":
            if not _TOKEN.fullmatch(value):
                raise ValueError("invalid procedure token parameter")
        else:
            _relative_path(value, root)
    commands = []
    for step in draft.steps:
        if step.argv is None:
            raise ValueError("procedure contains an unparsed step; no binding returned")
        command = [bindings[a.parameter] if isinstance(a, ParameterSlot) else a for a in step.argv]
        for argument in command[1:]:
            value = _argument_value(argument)
            if "/" in value:
                _relative_path(value, root)
        commands.append(command)
    return commands


def verify_quotes(draft: ProcedureDraft, sources: dict[str, dict[str, str | int]]) -> list[dict]:
    """Return matching field identities, not entailment, chronology or execution truth."""
    claims = [
        *draft.environment,
        *draft.capabilities,
        *draft.read_only_preflight,
        *draft.stop_conditions,
        *draft.recovery,
    ]
    quotes = [q for step in draft.steps for q in step.evidence]
    for step in draft.steps:
        claims.extend(step.expected_observations)
        claims.extend(step.side_effects)
    quotes.extend(q for claim in claims for q in claim.evidence)
    if not quotes:
        raise ValueError("procedure has no source quotes")
    matches = []
    for ref, text in sorted({(q.ref, q.quote) for q in quotes}):
        fields = sorted(
            field
            for field, value in sources.get(ref, {}).items()
            if (isinstance(value, str) and text in value)
            or (type(value) is int and text == str(value))
        )
        if not fields:
            raise ValueError("procedure quote is not present in its selected source fields")
        matches.append({"ref": ref, "quote": text, "fields": fields})
    return matches
