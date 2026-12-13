"""Arm recipes: the exact MCP surface and required call of each trial arm. No I/O."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

TOOLS = frozenset(
    {
        "agent_query",
        "ask",
        "get_lessons",
        "list_projects",
        "search_hybrid",
        "get_entities",
        "search_events",
        "search_knowledge",
        "get_context",
        "query_memory",
        "get_ci_status",
        "query_memory_history",
    }
)

GUIDED_QUERY = ("hippo", "agent_query")


@dataclass(frozen=True)
class ArmRecipe:
    """Runtime inventory and config must match `servers` exactly: server name to tool set."""

    servers: Mapping[str, frozenset[str]] = field(default_factory=lambda: MappingProxyType({}))
    required_call: tuple[str, str] | None = None


NO_HIPPO = ArmRecipe()

GUIDED = MappingProxyType(
    {
        "control": NO_HIPPO,
        "treatment": ArmRecipe(MappingProxyType({"hippo": TOOLS}), required_call=GUIDED_QUERY),
    }
)


@dataclass(frozen=True)
class StudyKind:
    """A spec that declares `kind` runs each schedule slot with its recipe and a verbatim prompt."""

    name: str
    slots: Mapping[str, ArmRecipe]


AA_CALIBRATION = StudyKind("aa_calibration", MappingProxyType({"a": NO_HIPPO, "b": NO_HIPPO}))


def recipe_for(arm: str) -> ArmRecipe:
    """An arm the guided pair does not name gets no servers."""
    return GUIDED.get(arm, NO_HIPPO)
