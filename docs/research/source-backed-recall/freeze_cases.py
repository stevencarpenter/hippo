"""Audit Codex reply envelopes on a frozen database. Private output, no model calls."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from hippo_brain.decision_capture import external_path
from hippo_brain.retrieval_eligibility import agentic_session_eligible_sql

OPEN = "<send_user_message_question_reply>"
WRAPPER = re.compile(
    re.escape(OPEN) + r"\s*(\[.*\])\s*</send_user_message_question_reply>", re.DOTALL
)


def digest(x):
    return hashlib.sha256(x).hexdigest()


def records(text):
    m = WRAPPER.fullmatch(text.strip())
    if not m:
        return []
    try:
        arr = json.loads(m[1])
    except ValueError:
        return []
    return arr if isinstance(arr, list) else []


def ticket(item):
    if not isinstance(item, dict):
        return None
    try:
        tool, call, ordinal = json.loads(item["questionItemId"])
    except (TypeError, KeyError, ValueError):
        return None
    if (
        tool != "request_user_input_async"
        or not isinstance(call, str)
        or not call
        or type(ordinal) is not int
        or ordinal < 0
        or not all(
            isinstance(item.get(k), str) and item[k].strip()
            for k in ("question", "answer")
        )
    ):
        return None
    return call, ordinal


def original_witness(path, source_root, wanted):
    calls, replies = defaultdict(list), defaultdict(list)
    p = Path(path).expanduser().resolve() if path else None
    if (
        not p
        or not p.is_relative_to(source_root)
        or p.suffix != ".jsonl"
        or not p.is_file()
    ):
        return {}, {}, {"status": "source_unavailable"}
    filehash = hashlib.sha256()
    with p.open("rb") as stream:
        for i, line in enumerate(stream, 1):
            filehash.update(line)
            if b"request_user_input_async" not in line or b"response_item" not in line:
                continue
            event = json.loads(line)
            if event.get("type") != "response_item":
                continue
            v = event.get("payload", {})
            witness = {
                "line": i,
                "line_sha256": digest(line),
                "time": event.get("timestamp"),
            }
            if (
                v.get("type") == "function_call"
                and v.get("name") == "request_user_input_async"
            ):
                call = v.get("call_id")
                if call not in wanted:
                    continue
                args = json.loads(v["arguments"])
                for k, q in enumerate(args.get("questions", [])):
                    # Each hash authenticates the exact source text without retaining unredacted logs.
                    if isinstance(q, dict) and isinstance(q.get("title"), str):
                        calls[call, k].append(
                            {**witness, "question_hash": digest(q["title"].encode())}
                        )
            elif v.get("type") == "message" and v.get("role") == "user":
                for part in v.get("content", []):
                    if not isinstance(part, dict) or part.get("type") not in (
                        "input_text",
                        "text",
                    ):
                        continue
                    for item in records(part.get("text", "")):
                        key = ticket(item)
                        if key and key[0] in wanted:
                            replies[key].append(
                                {
                                    **witness,
                                    "q_hash": digest(item["question"].encode()),
                                    "a_hash": digest(item["answer"].encode()),
                                }
                            )
    return (
        calls,
        replies,
        {"status": "inspected", "source_sha256": filehash.hexdigest()},
    )


def audit(db, root, when):
    candidates = defaultdict(list)
    cases = []
    stats = Counter()
    c = sqlite3.connect(db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        c.execute("pragma query_only=on")
        predicate = agentic_session_eligible_sql("a", now_ms=when)
        for sid, sess, path, cwd, lo, hi, raw in c.execute(
            f"""select id,session_id,source_file,cwd,start_time,end_time,user_prompts_json from agentic_sessions a where probe_tag is null and harness='codex' and is_subagent=0 and nullif(parent_session_id,'') is null and {predicate} and instr(user_prompts_json,?)>0 order by id""",
            (OPEN,),
        ):
            stats["segments_with_marker"] += 1
            # A source ref is a segment address, not a global project attribution.
            scope = [
                r[0]
                for r in c.execute(
                    """select distinct p.canonical_name from knowledge_node_agentic_sessions l join knowledge_nodes n on n.id=l.knowledge_node_id join projects p on p.id=n.project_id where l.agentic_session_id=? and n.node_type='observation' order by 1""",
                    (sid,),
                )
            ]
            for pi, text in enumerate(json.loads(raw)):
                if not isinstance(text, str) or OPEN not in text:
                    continue
                rows = records(text)
                stats["marker_prompts"] += 1
                if not rows:
                    cases.append(
                        {
                            "ref": f"codex-{sid}",
                            "prompt_index": pi,
                            "status": "not_complete_envelope",
                            "prompt_sha256": digest(text.encode()),
                        }
                    )
                    continue
                for ix, item in enumerate(rows):
                    key = ticket(item)
                    case = {
                        "ref": f"codex-{sid}",
                        "prompt_index": pi,
                        "item_index": ix,
                        "session": sess,
                        "start_ms": lo,
                        "end_ms": hi,
                        "scopes": scope,
                        "cwd_name": Path(cwd).name if cwd else None,
                    }
                    if not key:
                        cases.append({**case, "status": "invalid_item"})
                        continue
                    candidates[path].append(
                        (
                            key,
                            {
                                **case,
                                "question": item["question"],
                                "answer": item["answer"],
                            },
                        )
                    )
    finally:
        c.close()
    for path, group in candidates.items():
        calls, replies, meta = original_witness(path, root, {k[0] for k, _ in group})
        for key, case in group:
            questions = calls.get(key, [])
            answers = replies.get(key, [])
            qh = digest(case["question"].encode())
            ah = digest(case["answer"].encode())
            status = (
                "source_unavailable"
                if meta["status"] != "inspected"
                else "original_not_unique_or_mismatch"
            )
            if len(questions) == len(answers) == 1:
                q, a = questions[0], answers[0]
                ms = round(datetime.fromisoformat(a["time"]).timestamp() * 1000)
                if (
                    q["line"] < a["line"]
                    and q["question_hash"] == qh == a["q_hash"]
                    and ah == a["a_hash"]
                    and case["start_ms"] <= ms <= case["end_ms"]
                ):
                    status = "verified_pair"
            cases.append(
                {
                    **case,
                    **meta,
                    "status": status,
                    "call_id": key[0],
                    "question_ordinal": key[1],
                    "prior_calls": questions,
                    "user_messages": answers,
                }
            )
    return cases, stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--study", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--source-root", type=Path, required=True)
    args = p.parse_args()
    args.out = external_path(args.out)
    args.study = external_path(args.study)
    os.umask(0o077)
    args.out.mkdir(mode=0o700, exist_ok=False)
    frozen = args.study / "frozen"
    ident = json.loads((frozen / "identity.json").read_bytes())
    db = frozen / "hippo.db"
    with db.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != ident["sha256"]:
            raise ValueError("snapshot hash mismatch")
    when = round(datetime.fromisoformat(ident["utc"]).timestamp() * 1000)
    cases, stats = audit(db, args.source_root.resolve(), when)
    cases.sort(
        key=lambda c: (int(c["ref"][6:]), c["prompt_index"], c.get("item_index", -1))
    )
    data = b"".join(
        (json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n").encode()
        for c in cases
    )
    (args.out / "cases.jsonl").write_bytes(data)
    summary = {
        "snapshot_sha256": ident["sha256"],
        "dataset_sha256": digest(data),
        "runner_sha256": digest(Path(__file__).read_bytes()),
        "counts": dict(stats),
        "dispositions": dict(Counter(c["status"] for c in cases)),
        "verified_sessions": len(
            {c["session"] for c in cases if c["status"] == "verified_pair"}
        ),
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
