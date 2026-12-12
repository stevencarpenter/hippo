"""Owner-managed grants for the analogue tool, not downstream routing verification."""

from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from hippo_brain.investigations import _relative_file
from hippo_brain.procedures import StrictModel

MAX_ADMITTED_RECORDS = 32
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")]
CheckpointRef = Annotated[str, Field(pattern=r"^checkpoint-[0-9a-f]{64}$")]
RelativeFile = Annotated[str, Field(min_length=1, max_length=180)]
ReleaseField = Literal["implementation_report", "current_references", "evidence_limits"]
REQUIRED_RELEASE_FIELDS = frozenset(
    {"implementation_report", "current_references", "evidence_limits"}
)


def validate_relative_file(value: str) -> str:
    if any(part.casefold() == ".git" for part in _relative_file(value)):
        raise ValueError("invalid analogue file path")
    return value


class SourceGrant(StrictModel):
    project: Identifier
    refs: Annotated[list[CheckpointRef], Field(min_length=1, max_length=MAX_ADMITTED_RECORDS)]
    paths: Annotated[list[RelativeFile], Field(max_length=64)]

    @field_validator("paths")
    @classmethod
    def exact_paths(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("duplicate analogue path grant")
        for value in values:
            validate_relative_file(value)
        return values

    @field_validator("refs")
    @classmethod
    def distinct_refs(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("duplicate analogue reference grant")
        return values


class ScopeSet(StrictModel):
    sources: Annotated[list[SourceGrant], Field(max_length=MAX_ADMITTED_RECORDS)]

    @model_validator(mode="after")
    def bounded_identity(self):
        refs = [ref for source in self.sources for ref in source.refs]
        if len(refs) > MAX_ADMITTED_RECORDS or len(set(refs)) != len(refs):
            raise ValueError("ambiguous or oversized analogue scope")
        return self


class DisclosureProfile(StrictModel):
    """A trusted startup profile; tool callers cannot select or construct it."""

    name: Identifier
    client: Identifier
    providers: Annotated[list[Identifier], Field(min_length=1, max_length=8)]
    release_fields: Annotated[list[ReleaseField], Field(max_length=3)]
    scopes: Annotated[dict[Identifier, ScopeSet], Field(max_length=8)]

    @model_validator(mode="after")
    def unique_grants(self):
        if len(set(self.providers)) != len(self.providers) or len(set(self.release_fields)) != len(
            self.release_fields
        ):
            raise ValueError("duplicate analogue release grant")
        return self

    def admits_complete_packet(self) -> bool:
        return set(self.release_fields) == REQUIRED_RELEASE_FIELDS
