"""Create the withheld-source control; no writes to the original database."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from freeze_cases import records
from hippo_brain.bench.agent_benefit_packets import file_hash
from hippo_brain.decision_capture import external_path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--study", type=Path, required=True)
    args = p.parse_args()
    os.umask(0o077)
    study = external_path(args.study)
    old = study / "frozen/hippo.db"
    audit = study / "runs/census/cases.jsonl"
    identity = json.loads((study / "frozen/identity.json").read_bytes())
    a = json.loads((study / "runs/census/summary.json").read_bytes())
    if (
        file_hash(old) != identity["sha256"]
        or file_hash(audit) != a["dataset_sha256"]
        or a["snapshot_sha256"] != identity["sha256"]
    ):
        raise ValueError("changed inputs")
    out = study / "withheld"
    out.mkdir(mode=0o700, exist_ok=False)
    new = out / "hippo.db"
    shutil.copyfile(old, new)
    groups = defaultdict(list)
    mutations = []
    for case in map(json.loads, audit.read_text().splitlines()):
        if case["status"] == "verified_pair":
            groups[case["ref"]].append(case)
    with closing(sqlite3.connect(new)) as c, c:
        for ref, items in groups.items():
            sid = int(ref.removeprefix("codex-"))
            (raw,) = c.execute(
                "select user_prompts_json from agentic_sessions where id=? and harness='codex' and probe_tag is null",
                (sid,),
            ).fetchone()
            prompts = json.loads(raw)
            positions = set()
            for item in items:
                i = item["prompt_index"]
                reply = records(prompts[i])[item["item_index"]]
                if (reply["question"], reply["answer"]) != (
                    item["question"],
                    item["answer"],
                ):
                    raise ValueError("source mismatch")
                positions.add(i)
            for i in positions:
                prompts[i] = ""
            after = json.dumps(prompts, ensure_ascii=False)
            updated = c.execute(
                "update agentic_sessions set user_prompts_json=? where id=? and probe_tag is null and user_prompts_json=?",
                (after, sid, raw),
            )
            if updated.rowcount != 1:
                raise ValueError("unexpected mutation count")
            mutations.append(
                {
                    "ref": ref,
                    "indices": sorted(positions),
                    "before": hashlib.sha256(raw.encode()).hexdigest(),
                    "after": hashlib.sha256(after.encode()).hexdigest(),
                }
            )
    new.chmod(0o400)
    ident = {
        "parent_sha256": identity["sha256"],
        "source_audit_sha256": file_hash(audit),
        "sha256": file_hash(new),
        "mutations": mutations,
    }
    (out / "identity.json").write_text(json.dumps(ident, indent=2) + "\n")
    print("mutated segments", len(mutations))


if __name__ == "__main__":
    main()
