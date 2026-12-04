"""Bounded context replay over real MCP stdio, with private source-bound labels."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import pwd
import statistics
import time
import tomllib
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

from hippo_brain.bench.agent_benefit_packets import file_hash
from hippo_brain.bench.agent_benefit_study import require
from hippo_brain.bench.claim_packets import create_directory, write_artifact
from hippo_brain.decision_capture import external_path
from hippo_brain.evaluation import graded_retrieval_metrics, mrr, recall_at_k
from hippo_brain.jev import valid_api_key
from hippo_brain.retrieval import jev_rerank_enabled, parse_tuning

TOOLS = {"agent_query", "search_knowledge", "search_hybrid"}


def response_hits(wire: dict) -> tuple[list[dict], dict]:
    """Accept structured objects and the SDK's legacy JSON text blocks."""
    structured = wire.get("structuredContent")
    values = [structured] if structured is not None else []
    if not values:
        for block in wire.get("content", []):
            if block.get("type") == "text":
                try:
                    values.append(json.loads(block["text"]))
                except ValueError:
                    continue
    hits, metadata = [], {}
    parsed_context = False
    for value in values:
        if isinstance(value, dict):
            metadata.update({key: value[key] for key in ("error", "retrieval") if key in value})
            parsed_context |= "error" in value
            value = value.get("hits", value.get("result", value))
        if isinstance(value, dict):
            parsed_context |= bool(value.get("uuid"))
            value = [value]
        if isinstance(value, list):
            parsed_context |= all(
                isinstance(hit, dict) and (hit.get("uuid") or hit.get("truncated")) for hit in value
            )
            hits.extend(hit for hit in value if isinstance(hit, dict) and hit.get("uuid"))
    metadata["parsed_context"] = parsed_context
    return hits, metadata


def score_response(case: dict, wire: dict, elapsed_ms: float) -> dict:
    hits, metadata = response_hits(wire)
    ids = [hit["uuid"] for hit in hits]
    judgments = case["judgments"]
    known = {uid for uid, grade in judgments.items() if grade >= 2}
    facts = {
        fact["id"]: any(
            hit["uuid"] in fact["node_ids"]
            and any(text.casefold() in json.dumps(hit).casefold() for text in fact["any_text"])
            for hit in hits
        )
        for fact in case.get("facts", [])
    }
    refs = [
        evidence["ref"]
        for hit in hits
        for evidence in hit.get("evidence", [])
        if isinstance(evidence, dict) and evidence.get("ref")
    ]
    return {
        "id": case["id"],
        "family": case["family"],
        "tool": case["tool"],
        "success": not wire.get("isError", False)
        and "error" not in metadata
        and metadata["parsed_context"]
        and len(set(ids)) == len(ids),
        "elapsed_ms": round(elapsed_ms, 3),
        "returned_ids": ids,
        "known_support_recall": recall_at_k(list(dict.fromkeys(ids)), known, len(ids))
        if known
        else None,
        "known_support_mrr": mrr(ids, known) if known else None,
        "graded": graded_retrieval_metrics(list(dict.fromkeys(ids)), judgments),
        "literal_fact_availability": facts,
        "result_bytes": len(json.dumps(wire, ensure_ascii=False).encode()),
        "text_chars": sum(len(block.get("text", "")) for block in wire.get("content", [])),
        "structured": wire.get("structuredContent") is not None,
        "structured_chars": len(json.dumps(wire["structuredContent"], ensure_ascii=False))
        if wire.get("structuredContent") is not None
        else 0,
        "duplicate_source_fraction": 1 - len(set(refs)) / len(refs) if refs else None,
        **metadata,
    }


def child_environment(server: dict) -> dict[str, str]:
    """The environment the MCP SDK gives hippo-mcp: a few inherited variables, such as HOME and
    PATH, then the server config's env over them."""
    return get_default_environment() | dict(server.get("env") or {})


def child_home(env: dict[str, str]) -> str:
    """The home directory that hippo-mcp's Path.home() gives in that environment: HOME, or the
    password database entry only when HOME is absent. An empty HOME is refused: Path.home() would
    give "/" in the child."""
    if "HOME" not in env:
        return pwd.getpwuid(os.getuid()).pw_dir
    require(
        env["HOME"] != "", "the hippo-mcp environment has an empty HOME; set HOME to a directory"
    )
    return env["HOME"]


def _in_child(server: dict, path: Path) -> Path:
    """A relative path resolves against the child's working directory."""
    if not path.is_absolute() and server.get("cwd"):
        return Path(server["cwd"]) / path
    return path


def _expand_child_user(value: str, env: dict[str, str]) -> Path:
    """Path(value).expanduser() as the child runs it: "~" and "~/..." use the child's HOME;
    "~user" uses the password database, which the child shares."""
    if value == "~" or value.startswith("~/"):
        return Path((child_home(env).rstrip("/") + value[1:]) or "/")
    return Path(value).expanduser()


def child_config_path(server: dict, env: dict[str, str]) -> Path:
    """The config.toml that hippo-mcp reads in that environment: XDG_CONFIG_HOME when it is set
    and not empty, else HOME/.config, as hippo_brain._default_config_path resolves it. The home
    directory is read only when XDG_CONFIG_HOME is unset or empty."""
    base = env.get("XDG_CONFIG_HOME") or Path(child_home(env)) / ".config"
    return _in_child(server, Path(base) / "hippo/config.toml")


def child_data_dir(server: dict, env: dict[str, str], brain_config: dict) -> Path:
    """The data directory that hippo-mcp opens with that config in that environment, as
    hippo_brain._storage_data_dir resolves it: storage.data_dir, else XDG_DATA_HOME/hippo, else
    HOME/.local/share/hippo. "~" expands against the child's HOME, and a relative path resolves
    against the child's working directory."""
    configured = brain_config.get("storage", {}).get("data_dir")
    if configured is None:
        base = env.get("XDG_DATA_HOME") or str(Path(child_home(env)) / ".local/share")
        configured = str(Path(base) / "hippo")
    require(isinstance(configured, str), "storage.data_dir must be a string")
    return _in_child(server, _expand_child_user(configured, env))


def isolated_server_env(
    server: dict, brain_config: dict, *, forward_jev_key: bool = False
) -> dict[str, str]:
    """The full environment for the isolated hippo-mcp subprocess.

    hippo-mcp never runs op. It reads the Jev key from the brain socket, and no brain serves an
    isolated data directory, so it then uses TYPESAFE_API_KEY from its environment. The MCP SDK
    does not pass TYPESAFE_API_KEY to the child, and the harness adds it only when the operator
    passes --forward-jev-key. That flag needs a child config that enables Jev reranking and sets
    no reference (hippo-mcp would refuse the env key), and a well-formed harness key. A
    Jev-enabled child config without the flag must opt out with an empty TYPESAFE_API_KEY in the
    server config env. A non-empty TYPESAFE_API_KEY there is refused as a plaintext key in a
    config file. Error messages never quote the key.
    """
    configured = dict(server.get("env") or {})
    require(
        not configured.get("TYPESAFE_API_KEY"),
        "server config env sets a non-empty TYPESAFE_API_KEY (a plaintext key in a config "
        "file); remove it and pass --forward-jev-key with TYPESAFE_API_KEY exported in the "
        "harness shell, or set it to an empty value to run without Jev",
    )
    env = child_environment(server)
    jev = jev_rerank_enabled(parse_tuning(brain_config.get("retrieval")))
    if not forward_jev_key:
        require(
            not jev or "TYPESAFE_API_KEY" in configured,
            "the isolated config enables Jev reranking; pass --forward-jev-key to forward the "
            'harness TYPESAFE_API_KEY, or set TYPESAFE_API_KEY = "" in the server config env '
            "to run without Jev",
        )
        return env
    require(
        jev,
        "--forward-jev-key needs an isolated config that enables Jev reranking "
        '(rerank = true and rerank_backend = "jev")',
    )
    require(
        "TYPESAFE_API_KEY" not in configured,
        "--forward-jev-key conflicts with the empty TYPESAFE_API_KEY opt-out in the server "
        "config env; remove one of them",
    )
    require(
        brain_config.get("brain", {}).get("typesafe_api_key_op_ref", "") == "",
        "isolated config sets typesafe_api_key_op_ref; remove it to use --forward-jev-key",
    )
    key = os.environ.get("TYPESAFE_API_KEY", "")
    require(bool(key), "--forward-jev-key needs TYPESAFE_API_KEY in the harness environment")
    # The message never quotes the key.
    require(
        valid_api_key(key),
        "the harness TYPESAFE_API_KEY is malformed: a Jev key is printable ASCII with no space",
    )
    env["TYPESAFE_API_KEY"] = key
    return env


def load_inputs(
    config_path: Path,
    cases_path: Path,
    max_calls: int,
    repeats: int,
    *,
    forward_jev_key: bool = False,
) -> tuple:
    config_path, cases_path = external_path(config_path), external_path(cases_path)
    manifest = json.loads(cases_path.read_text())
    source_audit = external_path(Path(manifest["source_audit"]))
    require(file_hash(source_audit) == manifest["source_audit_sha256"], "changed source audit")
    server = tomllib.loads(config_path.read_text())["mcp_servers"]["hippo"]
    require(
        "HOME" in (server.get("env") or {}),
        "server config env does not set HOME; set it to the isolated home hippo-mcp runs with",
    )
    env = child_environment(server)
    child_home(env)
    brain_config = tomllib.loads(child_config_path(server, env).read_text())
    # Hash the database that hippo-mcp opens, resolved in its environment, not the harness's.
    database = external_path(child_data_dir(server, env, brain_config) / "hippo.db")
    require(file_hash(database) == manifest["snapshot_sha256"], "changed server snapshot")
    server = {
        **server,
        "env": isolated_server_env(server, brain_config, forward_jev_key=forward_jev_key),
    }
    cases = manifest["cases"]
    require(1 <= repeats <= 10 and 1 <= len(cases) * repeats <= max_calls <= 100, "call budget")
    require(len({case["id"] for case in cases}) == len(cases), "duplicate case IDs")
    for case in cases:
        require(bool(case["id"]) and bool(case["family"]), "missing case identity")
        require(case["tool"] in TOOLS and isinstance(case["arguments"], dict), "context tool")
        graded_retrieval_metrics([], case["judgments"])
        require(
            len({fact["id"] for fact in case.get("facts", [])}) == len(case.get("facts", [])),
            "duplicate fact IDs",
        )
        for fact in case.get("facts", []):
            require(
                bool(fact["node_ids"])
                and all(case["judgments"].get(uid, 0) >= 2 for uid in fact["node_ids"])
                and bool(fact["any_text"])
                and all(isinstance(text, str) and text.strip() for text in fact["any_text"]),
                "fact requires audited support nodes and literal phrases",
            )
    return manifest, server, database


async def replay(
    config_path: Path,
    cases_path: Path,
    output: Path,
    *,
    max_calls: int,
    repeats: int,
    timeout_seconds: float,
    forward_jev_key: bool = False,
) -> dict:
    require(1 <= timeout_seconds <= 120, "timeout must be 1..120 seconds")
    manifest, server, database = load_inputs(
        config_path, cases_path, max_calls, repeats, forward_jev_key=forward_jev_key
    )
    output = create_directory(output)
    write_artifact(
        output / "inputs.json",
        {
            "cases_sha256": file_hash(cases_path),
            "server_config_sha256": file_hash(config_path),
            "snapshot_sha256": file_hash(database),
            "source_audit_sha256": manifest["source_audit_sha256"],
            "max_calls": max_calls,
            "repeats": repeats,
            "timeout_seconds": timeout_seconds,
            # Whether the harness passed a Jev key; never the key.
            "typesafe_api_key_passed": bool(server["env"].get("TYPESAFE_API_KEY")),
            "role": "diagnostic_context_replay",
        },
    )
    params = StdioServerParameters(
        command=server["command"],
        args=server.get("args", []),
        env=server.get("env"),
        cwd=server.get("cwd"),
    )
    rows = []
    started = time.monotonic()
    with (output / "server.stderr.log").open("x") as errlog:
        os.chmod(errlog.name, 0o600)
        async with stdio_client(params, errlog=errlog) as (reader, writer):
            async with ClientSession(
                reader, writer, read_timeout_seconds=float(timeout_seconds)
            ) as session:
                await session.initialize()
                inventory = await session.list_tools()
                require(inventory.next_cursor is None, "incomplete tool inventory")
                write_artifact(
                    output / "inventory.json", inventory.model_dump(mode="json", by_alias=True)
                )
                require(TOOLS <= {tool.name for tool in inventory.tools}, "missing context tools")
                startup_ms = (time.monotonic() - started) * 1000
                for repeat in range(repeats):
                    for position, case in enumerate(manifest["cases"]):
                        call_started = time.monotonic()
                        try:
                            result = await session.call_tool(case["tool"], case["arguments"])
                            wire = result.model_dump(mode="json", by_alias=True)
                        except Exception as error:
                            wire = {
                                "isError": True,
                                "content": [],
                                "error_type": type(error).__name__,
                            }
                        elapsed_ms = (time.monotonic() - call_started) * 1000
                        write_artifact(output / f"call-{repeat}-{position}.json", wire)
                        row = score_response(case, wire, elapsed_ms)
                        row["repeat"] = repeat
                        rows.append(row)
                        write_artifact(output / f"score-{repeat}-{position}.json", row)
    elapsed = sorted(row["elapsed_ms"] for row in rows)
    report = {
        "role": "diagnostic_context_replay",
        "rows": rows,
        "case_count": len(manifest["cases"]),
        "family_count": len({row["family"] for row in rows}),
        "startup_ms": round(startup_ms, 3),
        "call_count": len(rows),
        "call_successes": sum(row["success"] for row in rows),
        "latency_p50_ms": statistics.median(elapsed),
        "latency_p95_ms": elapsed[math.ceil(len(elapsed) * 0.95) - 1],
    }
    write_artifact(output / "report.json", report)
    return {key: value for key, value in report.items() if key != "rows"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-config", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-calls", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--timeout-seconds", type=float, default=90)
    parser.add_argument(
        "--forward-jev-key",
        action="store_true",
        help="pass the harness TYPESAFE_API_KEY to hippo-mcp; the isolated config must enable "
        "Jev reranking",
    )
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            asyncio.run(
                replay(
                    args.server_config,
                    args.cases,
                    args.out,
                    max_calls=args.max_calls,
                    repeats=args.repeats,
                    timeout_seconds=args.timeout_seconds,
                    forward_jev_key=args.forward_jev_key,
                )
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
