"""Arm recipes: the exact MCP surface and required call of each trial arm. No I/O."""

from __future__ import annotations

import json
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


def query_arguments(request: str, project: str) -> dict:
    """The agent_query arguments of the guided treatment: the original request and project."""
    if not request.strip() or not project.strip():
        raise ValueError("missing original task or project")
    return {"query": request[:1000], "mode": "evidence", "project": project, "limit": 5}


def guided_prompt(contract: dict, request: str, project: str) -> str:
    """The treatment prompt: the original request, the frozen query policy and the exact
    agent_query arguments."""
    return (
        request
        + "\n\n"
        + contract["studies"]["guided"]["query_policy"]
        + "\nUse exactly these agent_query arguments (do not append these instructions):\n"
        + json.dumps(query_arguments(request, project), ensure_ascii=False, sort_keys=True)
        + "\n"
    )
