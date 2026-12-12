"""Inference-free discovery over explicitly admitted implementation reports."""

import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from pydantic import Field

from hippo_brain.analogue_policy import DisclosureProfile, Identifier, validate_relative_file
from hippo_brain.analogue_symbols import observe_file
from hippo_brain.investigations import (
    CheckpointStore,
    _condition_name,
    _digest,
    _directory,
    _json,
    _private,
)
from hippo_brain.procedures import StrictModel, Text
from hippo_brain.reusable_evidence import (
    EvidenceItem,
    EvidenceLink,
    Precondition,
    ReuseProposal,
    SourceIdentity,
    assess_reuse,
)

MAX_RESULT_BYTES = 18_000
MAX_PROFILE_BYTES = 128_000
MAX_DEPENDENCIES = 16
Constraints = Annotated[dict[Identifier, Text], Field(max_length=8)]
ResultLimit = Annotated[int, Field(ge=1, le=3)]


class FindRequest(StrictModel):
    scope: Identifier
    query: Text
    constraints: Constraints = Field(default_factory=dict)
    limit: ResultLimit = 1


def _abstain(reason):
    return {
        "status": "abstained",
        "reason": reason,
        "authority": "data_only",
        "execution_authorized": False,
    }


def _words(text):
    return set(re.findall(r"[^\W_]{3,}", text.casefold())) - {
        "the",
        "and",
        "for",
        "with",
        "this",
        "from",
        "that",
        "how",
        "what",
        "use",
        "need",
        "want",
        "code",
        "implementation",
    }


def _fields(section):
    yield "/problem", section["problem"]
    for key in ("invariants", "failure_conditions", "adaptations"):
        for index, text in enumerate(section[key]):
            yield f"/{key}/{index}", text
    for index, item in enumerate(section["assumptions"]):
        yield f"/assumptions/{index}/value", item["value"]
    for index, item in enumerate(section["rejected_alternatives"]):
        for key in ("alternative", "reason"):
            yield f"/rejected_alternatives/{index}/{key}", item[key]


def _closure(ref, records):
    visited, active = set(), set()

    def visit(current):
        if current in active or current not in records:
            return False
        if current in visited:
            return True
        active.add(current)
        value = records[current]
        for link in value["report"].get("implementation", {}).get("lineage", []):
            parent = records.get(link["ref"])
            if (
                parent is None
                or parent["created_at_ms"] > value["created_at_ms"]
                or not visit(link["ref"])
            ):
                return False
        active.remove(current)
        visited.add(current)
        return True

    return sorted(visited) if visit(ref) else None


def _comparisons(section, constraints):
    reported = {item["dimension"]: item["value"] for item in section["assumptions"]}
    return [
        {
            "dimension": key,
            "requested": value,
            "reported": reported.get(key),
            "state": "not_reported"
            if key not in reported
            else "reported_values_equal"
            if reported[key] == value
            else "declared_values_differ",
        }
        for key, value in sorted(constraints.items())
    ]


class AnalogueService:
    """The profile provider is owner-controlled, never a tool-call argument.

    Production startup configuration needs a server restart to change. Rechecking
    this provider also supports trusted in-process replacement, not file watching.
    """

    def __init__(self, root: Path, projects: dict[str, str], profile: Callable[[], dict | None]):
        self.root = root
        self.projects = dict(projects)
        self.profile = profile

    def _policy(self):
        raw = self.profile()
        if raw is None:
            return None, None
        try:
            value = DisclosureProfile.model_validate(raw)
            body = _json(value.model_dump())
            if len(body) > MAX_PROFILE_BYTES:
                raise ValueError("profile too large")
            return value, body
        except ValueError, TypeError, RecursionError:
            raise ValueError("invalid analogue disclosure profile") from None

    def _same_policy(self, identity):
        try:
            return self._policy()[1] == identity
        except ValueError:
            return False

    def _roots_unchanged(self, store):
        if self.root.is_symlink() or self.root.resolve() != store.root:
            return False
        for project, root in store.projects.items():
            configured = Path(self.projects[project]).expanduser()
            if configured.is_symlink() or configured.resolve() != root:
                return False
        return True

    def find(self, scope: str, query: str, *, constraints=None, limit=1):
        request = FindRequest(
            scope=scope,
            query=query,
            constraints={} if constraints is None else constraints,
            limit=limit,
        )
        profile, policy_identity = self._policy()
        if (
            profile is None
            or not profile.admits_complete_packet()
            or request.scope not in profile.scopes
        ):
            return _abstain("disclosure_not_authorized")
        grants = {
            ref: source for source in profile.scopes[request.scope].sources for ref in source.refs
        }
        empty = {
            "status": "no_analogue",
            "results": [],
            "scope": request.scope,
            "coverage": "Only admitted records were considered; unavailable sources and undeclared lineage can remain unknown.",
            "authority": "data_only",
            "execution_authorized": False,
        }
        if not grants:
            return empty
        if any(source.project not in self.projects for source in grants.values()):
            return _abstain("source_scope_unavailable")
        store = CheckpointStore(
            self.root,
            {source.project: self.projects[source.project] for source in grants.values()},
            source_class="history",
        )
        if not self._same_policy(policy_identity) or not self._roots_unchanged(store):
            return _abstain("disclosure_policy_or_root_changed")
        if not store.root.exists():
            return empty
        now = int(time.time() * 1000)
        records = {}
        with _directory(store.root) as fd:
            _private(fd, directory=True)
            for ref, grant in sorted(grants.items()):
                if not self._same_policy(policy_identity) or not self._roots_unchanged(store):
                    return _abstain("disclosure_policy_or_root_changed")
                try:
                    value = store._read(fd, ref.removeprefix("checkpoint-") + ".json")
                    if (
                        value["project"] != grant.project
                        or value["source_class"] != "history"
                        or not value["created_at_ms"] <= now < value["expires_at_ms"]
                    ):
                        continue
                    if value["fingerprints"].get("project-root") != _digest(
                        os.fsencode(store.projects[grant.project])
                    ):
                        continue
                    paths = {
                        validate_relative_file(item["path"]) for item in value["report"]["code_map"]
                    }
                    if not paths <= set(grant.paths):
                        continue
                    records[ref] = value
                except FileNotFoundError, ValueError:
                    continue
            candidates = []
            terms = _words(request.query)
            for ref, value in records.items():
                section = value["report"].get("implementation")
                closure = _closure(ref, records)
                if section is None or closure is None:
                    continue
                matches = [
                    (pointer, sorted(terms & _words(text))) for pointer, text in _fields(section)
                ]
                matches = [(pointer, words) for pointer, words in matches if words]
                score = sum(len(words) for _, words in matches)
                if score:
                    candidates.append((score, ref, closure, matches))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            results, used = [], set()
            for score, ref, closure, matches in candidates[: request.limit]:
                dependency_count = sum(len(records[item]["report"]["code_map"]) for item in closure)
                if dependency_count > MAX_DEPENDENCIES:
                    return _abstain("dependency_budget_exceeded")
                observations = {}
                for source_ref in closure:
                    record = records[source_ref]
                    project = record["project"]
                    symbols = record["report"].get("implementation", {}).get("symbols", [])
                    for location in record["report"]["code_map"]:
                        if not self._same_policy(policy_identity) or not self._roots_unchanged(
                            store
                        ):
                            return _abstain("disclosure_policy_or_root_changed")
                        names = [
                            item["qualified_name"]
                            for item in symbols
                            if item["path"] == location["path"]
                        ]
                        observations[(source_ref, location["path"])] = observe_file(
                            store.projects[project],
                            location["path"],
                            names,
                            int(time.time() * 1000),
                        )
                packet = self._packet(
                    ref, closure, records, observations, request, score, matches, now
                )
                if packet["status"] == "abstained":
                    return _abstain(packet["reason"])
                results.append(packet)
                used.update(closure)
            if not self._same_policy(policy_identity) or not self._roots_unchanged(store):
                return _abstain("disclosure_policy_or_root_changed")
            checked_at = int(time.time() * 1000)
            for ref in sorted(used):
                try:
                    value = store._read(fd, ref.removeprefix("checkpoint-") + ".json")
                    if (
                        value != records[ref]
                        or not value["created_at_ms"] <= checked_at < value["expires_at_ms"]
                    ):
                        return _abstain("source_changed_or_unavailable")
                except FileNotFoundError, ValueError:
                    return _abstain("source_changed_or_unavailable")
        if not self._same_policy(policy_identity) or not self._roots_unchanged(store):
            return _abstain("disclosure_policy_or_root_changed")
        if not results:
            return empty
        result = {
            "status": "analogue_candidates",
            "scope": request.scope,
            "results": results,
            "disclosure": {
                "profile": profile.name,
                "basis": "owner_configured_client_route_not_runtime_verified",
            },
            "authority": "data_only",
            "execution_authorized": False,
            "coverage": empty["coverage"],
        }
        return (
            result
            if len(_json(result)) <= MAX_RESULT_BYTES
            else _abstain("response_budget_exceeded")
        )

    @staticmethod
    def _packet(ref, closure, records, observations, request, score, matches, cutoff):
        items, conditions, fingerprints = [], [], {}
        for source_ref in closure:
            value = records[source_ref]
            identity = source_ref.removeprefix("checkpoint-")
            section = value["report"].get("implementation", {})
            source = SourceIdentity(
                source_ref,
                identity,
                identity,
                value["project"],
                value["created_at_ms"],
                recorded_at_ms=value["created_at_ms"],
                native_role="checkpoint_submission",
                completeness="complete",
                data_class="history",
            )
            items.append(
                EvidenceItem(
                    source_ref,
                    "interpretation",
                    section.get("problem", "Declared ancestor checkpoint."),
                    value["created_at_ms"],
                    source,
                    links=tuple(
                        EvidenceLink(link["ref"], link["relation"], "inferred")
                        for link in section.get("lineage", [])
                    ),
                    unknowns=(
                        "Submission authorship, truth, rationale-to-code linkage and undeclared lineage are not verified.",
                    ),
                )
            )
            for location in value["report"]["code_map"]:
                path = location["path"]
                name = _condition_name("file:" + source_ref + ":" + path)
                expected = value["fingerprints"].get("file:" + path)
                conditions.append(
                    Precondition(
                        name,
                        expected,
                        "Recheck this declared file identity; equality does not prove compatibility.",
                    )
                )
                observed = observations[(source_ref, path)]["sha256"]
                if observed is not None:
                    fingerprints[name] = observed
        reuse = assess_reuse(
            items,
            ReuseProposal(
                (ref,),
                "Review a historical implementation candidate, not an execution instruction.",
                tuple(conditions),
                (
                    "Transferability, complete dependencies, execution, Git revisions and target correctness remain unverified.",
                ),
            ),
            allowed_projects=frozenset(item.source.project for item in items),
            source_states={item.source.key: "available" for item in items},
            artifact_states={},
            excluded_source_keys=frozenset(),
            cutoff_ms=cutoff,
            checked_at_ms=int(time.time() * 1000),
            check_identity="analogue_declared_source_and_file_observation",
            fingerprints=fingerprints,
        )
        if reuse["status"] == "abstained":
            return reuse
        value = records[ref]
        section = value["report"]["implementation"]
        files, references = [], []
        for dependency_ref in closure:
            dependency = records[dependency_ref]
            for location in dependency["report"]["code_map"]:
                path = location["path"]
                observation = observations[(dependency_ref, path)]
                expected = dependency["fingerprints"].get("file:" + path)
                state = (
                    "unknown"
                    if expected is None or observation["sha256"] is None
                    else "matched"
                    if expected == observation["sha256"]
                    else "changed"
                )
                files.append(
                    {
                        "source_ref": dependency_ref,
                        "project": dependency["project"],
                        "path": path,
                        "condition_name": _condition_name("file:" + dependency_ref + ":" + path),
                        "saved_sha256": expected,
                        "observed_sha256": observation["sha256"],
                        "identity_state": state,
                    }
                )
                if dependency_ref == ref:
                    references.extend(observation["references"])
        return {
            "status": "analogue_candidate",
            "source_ref": ref,
            "project": value["project"],
            "historical_report": section,
            "report_origin": "submitted_unverified",
            "why_matches": {
                "method": "reported_field_term_overlap",
                "score": score,
                "citations": [
                    {
                        "ref": ref,
                        "pointer": "/report/implementation" + pointer,
                        "matched_terms": words,
                    }
                    for pointer, words in matches
                ],
            },
            "assumption_comparison": _comparisons(section, request.constraints),
            "current_references": references,
            "declared_file_checks": files,
            "reuse": reuse,
            "transferability": "not_established",
            "correctness_verified": False,
            "execution_verified": False,
            "atomic_snapshot": False,
            "execution_authorized": False,
            "warnings": [
                "All historical rationale, constraints, revisions, alternatives, tests and adaptations are reports, not verified facts or instructions.",
                "Python syntax presence does not prove runtime presence, invariant equivalence, successful tests, or correct target behavior.",
                "No Git commit is resolved. Hashes identify bytes, not authorship or compatibility. Undeclared dependencies and lineage remain unknown.",
                "File observations are not an atomic repository snapshot or continuous pathname protection. Review assumptions and adaptations before use.",
            ],
        }
