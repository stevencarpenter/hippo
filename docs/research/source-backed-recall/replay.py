"""Replay decision questions through MCP on a disposable copy of a frozen corpus."""

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from hippo_brain.bench.agent_benefit_packets import file_hash
from hippo_brain.bench.claim_packets import write_artifact
from hippo_brain.bench.mcp_context import replay
from hippo_brain.decision_capture import external_path

SEED = "codex-39725"


def tree_hash(root):
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(
                str(p.relative_to(root)).encode()
                + b"\0"
                + file_hash(p).encode()
                + b"\n"
            )
    return h.hexdigest()


def dataset(study, mode, cohort):
    census = study / "runs/census"
    audit = census / "cases.jsonl"
    ident = json.loads((census / "summary.json").read_bytes())
    frozen = json.loads((study / "frozen/identity.json").read_bytes())
    if (
        file_hash(audit) != ident["dataset_sha256"]
        or frozen["sha256"] != ident["snapshot_sha256"]
        or file_hash(study / "frozen/hippo.db") != frozen["sha256"]
        or file_hash(study / "protocol.md") != frozen["protocol"]
    ):
        raise ValueError("study identity mismatch")
    cases = []
    oracle = {}
    seen = set()

    def add(name, kind, q, scope, gold):
        cases.append(
            {
                "id": name,
                "family": gold.get("session", kind),
                "tool": "agent_query",
                "arguments": {"query": q, "project": scope, "mode": mode, "limit": 3},
                "judgments": {},
            }
        )
        oracle[name] = {"kind": kind, **gold}

    for c in map(json.loads, audit.read_text().splitlines()):
        if c["status"] != "verified_pair" and not (
            cohort == "all" and c["status"] == "source_unavailable"
        ):
            continue
        key = (c["session"], c["call_id"], c["question_ordinal"])
        if key in seen:
            continue
        seen.add(key)
        scope = c["scopes"][0] if len(c["scopes"]) == 1 else c["cwd_name"]
        if not scope:
            raise ValueError("no non-empty project scope")
        name = f"{c['ref']}/{c['prompt_index']}/{c['item_index']}"
        kind = "literal" if c["status"] == "verified_pair" else "capture-only"
        add(name, kind, c["question"], scope, c)
        if c["ref"] == SEED and "Guarantee v25" in c["answer"]:
            add(
                "migration-paraphrase",
                "known-development",
                "We are changing the storage upgrade tests. Which old databases did we promise to support, and which are just archives?",
                scope,
                c,
            )
    add(
        "invented",
        "invented-control",
        "What retention policy did we approve for the fictitious LumenSpool adapter?",
        "hippo",
        {},
    )
    return {
        "source_audit": str(audit),
        "source_audit_sha256": file_hash(audit),
        "snapshot_sha256": frozen["sha256"],
        "cases": cases,
    }, oracle


def text_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from text_values(child)


def score(output, oracle):
    manifest = json.loads((output / "cases.json").read_bytes())
    rows = []
    for i, case in enumerate(manifest["cases"]):
        gold = oracle[case["id"]]
        wire = json.loads((output / f"wire/call-0-{i}.json").read_bytes())
        result = wire.get("structuredContent") or {}
        hits = result.get("hits", [])
        ref = gold.get("ref")
        question = gold.get("question")
        answer = gold.get("answer")
        matches = []
        others = []
        available = False
        retrieved = False
        for hit in hits:
            packets = hit.get("evidence", [])
            source = any(p.get("ref") == ref for p in packets)
            retrieved |= source
            # This is literal availability on a source-linked hit, not a finding of attribution.
            if source and answer:
                available |= any(
                    answer.casefold() in text.casefold() for text in text_values(hit)
                )
            for p in packets:
                for pair in p.get("recorded_replies", []):
                    key = (
                        p.get("ref"),
                        pair.get("prompt_index"),
                        pair.get("item_index"),
                    )
                    if (
                        key == (ref, gold.get("prompt_index"), gold.get("item_index"))
                        and pair.get("question") == question
                        and pair.get("answer") == answer
                    ):
                        matches.append(key)
                    else:
                        others.append(key)
        rows.append(
            {
                "id": case["id"],
                "kind": gold["kind"],
                "source_ref_returned": retrieved,
                "answer_literal_on_linked_hit": available,
                "attributed_pair": bool(matches),
                "other_pair_count": len(others),
                "other_keys": others,
                "hits": len(hits),
                "error": bool(
                    wire.get("isError")
                    or "error" in result
                    or not isinstance(result.get("hits"), list)
                ),
            }
        )
    return {
        "rows": rows,
        "totals": {
            kind: {
                k: sum(r[k] for r in rows if r["kind"] == kind)
                for k in (
                    "source_ref_returned",
                    "answer_literal_on_linked_hit",
                    "attributed_pair",
                    "error",
                    "other_pair_count",
                )
            }
            for kind in sorted({r["kind"] for r in rows})
        },
    }


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--study", required=True, type=Path)
    p.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Archived directory containing hippo_brain",
    )
    p.add_argument("--name", required=True)
    p.add_argument("--mode", choices=["decisions", "decision_evidence"], required=True)
    p.add_argument("--embedding", required=True)
    p.add_argument(
        "--rephrased",
        action="store_true",
        help="Use frozen answer-blind caller wording",
    )
    p.add_argument("--cohort", choices=["original", "all"], default="original")
    p.add_argument(
        "--withheld", action="store_true", help="Use the sealed withheld-source fixture"
    )
    args = p.parse_args()
    os.umask(0o077)
    study = external_path(args.study)
    src = external_path(args.source)
    pkg = src / "hippo_brain"
    if Path(args.name).name != args.name or not args.name.strip():
        raise ValueError("name must be one component")
    out = study / "runs" / args.name
    out.mkdir(mode=0o700, exist_ok=False)
    m, oracle = dataset(study, args.mode, args.cohort)
    if args.rephrased:
        wording = study / "runs/wording"
        meta = json.loads((wording / "summary.json").read_bytes())
        queries = wording / "queries.json"
        if (
            file_hash(queries) != meta["queries_sha256"]
            or meta["source_sha256"] != m["source_audit_sha256"]
        ):
            raise ValueError("changed caller wording or source selection")
        alternatives = json.loads(queries.read_bytes())
        kept = []
        for case in m["cases"]:
            if oracle[case["id"]]["kind"] in ("capture-only", "literal"):
                q = case["arguments"]["query"]
                alternative = alternatives[hashlib.sha256(q.encode()).hexdigest()]
                if alternative is None:
                    continue
                case["arguments"]["query"] = alternative
                kept.append(case)
        m["cases"] = kept
        m["wording_sha256"] = meta["queries_sha256"]
    db_source = study / "frozen/hippo.db"
    if args.withheld:
        w = study / "withheld"
        identity = json.loads((w / "identity.json").read_bytes())
        if (
            identity["parent_sha256"] != m["snapshot_sha256"]
            or identity["source_audit_sha256"] != m["source_audit_sha256"]
            or file_hash(w / "hippo.db") != identity["sha256"]
        ):
            raise ValueError("withheld fixture has wrong parent or audit")
        db_source = w / "hippo.db"
        m["snapshot_sha256"] = identity["sha256"]
    write_artifact(out / "cases.json", m)
    write_artifact(out / "oracle.json", oracle)
    write_artifact(
        out / "identity.json",
        {
            "server_tree_sha256": tree_hash(pkg),
            "source": str(src),
            "python": sys.version,
            "embedding": args.embedding,
            "runner_sha256": file_hash(Path(__file__)),
        },
    )
    with tempfile.TemporaryDirectory(dir=out, prefix="private-") as tmp:
        home = Path(tmp)
        data = home / "data/hippo"
        data.mkdir(parents=True)
        db = data / "hippo.db"
        shutil.copyfile(db_source, db)
        config = home / ".config/hippo"
        config.mkdir(parents=True)
        qt = json.dumps
        brain_config = (
            "[storage]\ndata_dir="
            + qt(str(data))
            + '\n[inference]\nbase_url="http://127.0.0.1:42069/v1"\n[models]\nembedding='
            + qt(args.embedding)
            + "\n[retrieval]\nrerank=false\n[classification]\nenabled=false\n[telemetry]\nenabled=false\n"
        )
        (config / "config.toml").write_text(brain_config)
        (out / "brain-config.toml").write_text(brain_config)
        env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / "data"),
            "PYTHONPATH": str(src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HIPPO_OTEL_ENABLED": "0",
            "OTEL_SDK_DISABLED": "true",
            "NO_PROXY": "localhost,127.0.0.1",
        }
        # Import from the archived tree before invoking the stdio entry point.
        boot = (
            "from pathlib import Path; import hippo_brain.mcp as m; assert Path(m.__file__).resolve().parent==Path("
            + repr(str(pkg))
            + "); m.main()"
        )
        cfg = (
            "[mcp_servers.hippo]\ncommand="
            + qt(sys.executable)
            + "\nargs="
            + qt(["-c", boot])
            + "\ncwd="
            + qt(str(home))
            + "\n[mcp_servers.hippo.env]\n"
            + "".join(k + "=" + qt(v) + "\n" for k, v in env.items())
        )
        (out / "server.toml").write_text(cfg)
        await replay(
            out / "server.toml",
            out / "cases.json",
            out / "wire",
            max_calls=len(m["cases"]),
            repeats=1,
            timeout_seconds=90,
        )
    report = score(out, oracle)
    write_artifact(out / "scores.json", report)
    print("calls", len(report["rows"]), "totals", report["totals"])


if __name__ == "__main__":
    asyncio.run(main())
