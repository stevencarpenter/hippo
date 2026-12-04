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

from hippo_brain import _default_config_path, _storage_data_dir
from hippo_brain.bench.agent_benefit_packets import file_hash
from hippo_brain.bench.agent_benefit_study import require
from hippo_brain.bench.claim_packets import create_directory, write_artifact
from hippo_brain.decision_capture import external_path
from hippo_brain.evaluation import graded_retrieval_metrics, mrr, recall_at_k
from hippo_brain.jev import op_reference, valid_api_key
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


def child_config_path(env: dict[str, str]) -> Path:
    """The config.toml that hippo-mcp reads in that environment: XDG_CONFIG_HOME when it is set
    and not empty, else HOME/.config, as hippo_brain._default_config_path resolves it. The path
    must be absolute and the file must exist; the harness does not resolve a relative path."""
    base = env.get("XDG_CONFIG_HOME") or str(Path(env.get("HOME", "")) / ".config")
    path = Path(base) / "hippo/config.toml"
    require(
        path.is_absolute(),
        f"the isolated config path {path} is not absolute; set XDG_CONFIG_HOME or HOME in the "
        "server config env to an absolute directory",
    )
    require(
        path.is_file(),
        f"no isolated config at {path}, the path hippo-mcp reads; create it and set "
        "storage.data_dir to an absolute path",
    )
    return path


def child_data_dir(config_path: Path, brain_config: dict) -> Path:
    """The data directory that hippo-mcp opens with that config: storage.data_dir, which must be
    an absolute path with no "~" component, so it is the same in the harness and the child."""
    configured = brain_config.get("storage", {}).get("data_dir")
    path = Path(configured) if isinstance(configured, str) else None
    require(
        path is not None
        and path.is_absolute()
        and not any(part.startswith("~") for part in path.parts),
        f"{config_path} must set storage.data_dir to an absolute path with no ~ component",
    )
    return path


def _harness_config(path: Path) -> dict:
    """A live config.toml, or {} when it does not exist."""
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ValueError(
            f"cannot parse the harness config {path} to find the live data directory: {error}"
        ) from error


def live_data_dir() -> Path:
    """The data directory of the harness's own hippo, resolved as hippo-mcp and the brain resolve
    it for the live process: storage.data_dir from $XDG_CONFIG_HOME/hippo/config.toml (when that
    variable is set and not empty) or ~/.config/hippo/config.toml, else $XDG_DATA_HOME/hippo or
    ~/.local/share/hippo, with ~ expanded, all from the harness environment."""
    return _storage_data_dir(_harness_config(_default_config_path()))


def passwd_home() -> Path:
    """This user's home directory in the password database, which a HOME setting does not change."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def passwd_data_dir() -> Path:
    """The live data directory under the password-database home with the default XDG rules:
    storage.data_dir from HOME/.config/hippo/config.toml, with ~ as that home, else
    HOME/.local/share/hippo. A harness run with a scratch HOME or XDG variables still finds the
    data directory of the user's installed hippo this way."""
    home = passwd_home()
    configured = _harness_config(home / ".config/hippo/config.toml").get("storage", {})
    configured = configured.get("data_dir")
    if configured is None:
        return home / ".local/share/hippo"
    configured = str(configured)
    if configured == "~" or configured.startswith("~/"):
        return home / configured[2:]
    return Path(configured).expanduser()


def live_data_dirs() -> list[Path]:
    """Every candidate live data directory: the one from the harness environment and the one
    from the password-database home, without repeats."""
    candidates: list[Path] = []
    for path in (live_data_dir(), passwd_data_dir()):
        if all(path.resolve() != other.resolve() for other in candidates):
            candidates.append(path)
    return candidates


def same_directory(a: Path, b: Path) -> bool:
    """True when both paths resolve to the same path, or both exist with the same st_dev and
    st_ino (a symlink or a different letter case on a case-insensitive volume)."""
    if a.resolve() == b.resolve():
        return True
    try:
        first, second = a.stat(), b.stat()
    except FileNotFoundError:
        return False
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def same_file(a: Path, b: Path) -> bool:
    """True when both paths exist with the same st_dev and st_ino after following symlinks: one
    file, also through a hard link or a symlink. A missing path matches nothing."""
    try:
        first, second = a.stat(), b.stat()
    except FileNotFoundError, NotADirectoryError:
        return False
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def isolated_server_env(
    server: dict, brain_config: dict, *, forward_jev_key: bool = False
) -> dict[str, str]:
    """The full environment for the isolated hippo-mcp subprocess.

    hippo-mcp never runs op. The harness always sets HIPPO_JEV_KEY_SOCKET=off, so hippo-mcp
    never reads a brain key socket and can never get the live brain's key; it can only use
    TYPESAFE_API_KEY from its environment. The MCP SDK does not pass TYPESAFE_API_KEY to the
    child, and the harness owns that variable: it adds the harness key only when the operator
    passes --forward-jev-key, and refuses a server config env that sets it, empty or not. A
    child config that enables Jev reranking needs the flag; the flag needs such a config with
    no reference, and a well-formed harness key. Error messages never quote the key.
    """
    configured = dict(server.get("env") or {})
    require(
        "TYPESAFE_API_KEY" not in configured,
        "server config env sets TYPESAFE_API_KEY; remove it: the harness owns that variable and "
        "passes its own key only with --forward-jev-key",
    )
    env = child_environment(server)
    env["HIPPO_JEV_KEY_SOCKET"] = "off"
    jev = jev_rerank_enabled(parse_tuning(brain_config.get("retrieval")))
    if not forward_jev_key:
        require(
            not jev,
            "the isolated config enables Jev reranking; pass --forward-jev-key to forward the "
            "harness TYPESAFE_API_KEY, or disable Jev reranking in the isolated config",
        )
        return env
    require(
        jev,
        "--forward-jev-key needs an isolated config that enables Jev reranking "
        '(rerank = true and rerank_backend = "jev")',
    )
    # The check hippo-mcp applies to its configured reference; the message never quotes it.
    try:
        reference = op_reference(brain_config.get("brain", {}).get("typesafe_api_key_op_ref", ""))
    except ValueError:
        raise ValueError(
            "isolated config has a malformed typesafe_api_key_op_ref; remove it to use "
            "--forward-jev-key"
        ) from None
    require(
        reference == "",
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
    require(
        server["env"]["HOME"] != "",
        "the hippo-mcp environment has an empty HOME; set HOME to a directory",
    )
    # Hash the database that hippo-mcp opens: the child's config, not the harness's.
    brain_path = child_config_path(child_environment(server))
    brain_config = tomllib.loads(brain_path.read_text())
    data_dir = child_data_dir(brain_path, brain_config)
    # Before any hash reads it: a replay must never open the live database, by its directory or
    # by a hard link or symlink to the file itself.
    for live in live_data_dirs():
        require(
            not same_directory(data_dir, live),
            f"{brain_path} sets storage.data_dir to the live data directory {live}; point it at "
            "an isolated copy",
        )
        require(
            not same_file(data_dir / "hippo.db", live / "hippo.db"),
            f"{data_dir / 'hippo.db'} is the live database {live / 'hippo.db'} (a hard link or "
            "symlink); point storage.data_dir at an isolated copy",
        )
    database = external_path(data_dir / "hippo.db")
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
