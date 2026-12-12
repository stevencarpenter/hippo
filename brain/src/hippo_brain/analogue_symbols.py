"""Bounded Python syntax observations. Never import code or infer runtime correctness."""

import ast
import hashlib
from pathlib import Path

from hippo_brain.investigations import _file_bytes

MAX_PARSE_BYTES = 64_000
MAX_AST_NODES = 20_000


def _definitions(body: bytes) -> tuple[str, dict[str, list[tuple[int, int]]]]:
    if len(body) > MAX_PARSE_BYTES:
        return "parse_budget_exceeded", {}
    try:
        tree = ast.parse(body)
        if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES:
            return "parse_budget_exceeded", {}
        found = {}
        pending = [(tree, ())]
        while pending:
            node, prefix = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                prefix = (*prefix, node.name)
                found.setdefault(".".join(prefix), []).append((node.lineno, node.end_lineno))
            pending.extend((child, prefix) for child in ast.iter_child_nodes(node))
        return "parsed", found
    except SyntaxError, ValueError, UnicodeError, RecursionError, MemoryError:
        # CPython reports parser stack exhaustion on deeply nested source as MemoryError.
        return "parse_unavailable", {}


def observe_file(root: Path, path: str, names: list[str], now_ms: int) -> dict:
    """The caller must grant this exact path before invoking the byte reader."""
    body = _file_bytes(root, path)
    fingerprint = hashlib.sha256(body).hexdigest() if body is not None else None
    if body is None:
        status, definitions = "source_unavailable", {}
    elif not path.endswith(".py"):
        status, definitions = "unsupported_language", {}
    elif names:
        status, definitions = _definitions(body)
    else:
        status, definitions = "not_requested", {}
    references = []
    for name in names:
        matches = definitions.get(name, [])
        state = status
        if status == "parsed":
            state = (
                "definition_present_in_syntax"
                if len(matches) == 1
                else "definition_ambiguous"
                if matches
                else "definition_absent"
            )
        references.append(
            {
                "path": path,
                "requested_definition": name,
                "state": state,
                "line_start": matches[0][0] if len(matches) == 1 else None,
                "line_end": matches[0][1] if len(matches) == 1 else None,
                "observed_file_sha256": fingerprint,
                "observed_at_ms": now_ms,
                "git_commit": None,
                "runtime_presence_verified": False,
            }
        )
    return {"sha256": fingerprint, "references": references}
