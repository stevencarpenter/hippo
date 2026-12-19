"""Paired A/A noise of a finished cohort, read from its output directory. It runs nothing.

Each cohort run writes `<run_id>.run.json`. A test bed cohort keeps one request budget
journal for each run, in `runs/<run_id>/relay/request-budget/<sequence>.json`. A Codex
cohort kept one journal for the cohort, in `request-budget/<sequence>.json`. A pair is the `a` run and the `b` run of one task and
repetition, such as `parsing-r1-a` and `parsing-r1-b`. For each metric, the noise is the
standard deviation of log(b / a) over the pairs. The pairs needed is the size of a paired
test that finds the given relative reduction at a two-sided 5% level with 80% power,
under a normal model of the log ratio.

Usage: python -m hippo_brain.bench.agent_benefit_aa_noise OUT [OUT ...] [--effect 0.2]
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path

from hippo_brain.bench.agent_benefit_ledger import completed

METRICS = ("seconds", "requests", "total_tokens", "output_tokens", "uncached_input_tokens")
ALPHA = 0.05
POWER = 0.8


def run_metrics(out: Path) -> dict[str, dict]:
    """The metrics of each cohort run in out, by run id. Canary runs are not included."""
    records = {}
    for path in sorted(out.glob("*.run.json")):
        record = json.loads(path.read_text())
        if record["phase"] != "cohort":
            continue
        records[record["run_id"]] = {
            "task_id": record["task_id"],
            "slot": record["slot"],
            "started": record.get("unstarted_reason") is None,
            # A record without the completion fields carries no evidence that the run completed.
            "completed": completed({"native": None, "request_transport": None} | record),
            # A checker judges with exit 0 or 1. Any other outcome is unknown.
            "passed": {0: True, 1: False}.get(record["check"].get("exit_code")),
            "seconds": None
            if record.get("started_at_ms") is None or record.get("ended_at_ms") is None
            else (record["ended_at_ms"] - record["started_at_ms"]) / 1000,
            **dict.fromkeys(METRICS[1:], 0),
        }
    for folder in journals(out):
        owners, unsettled = {}, set()
        for path in sorted(folder.glob("*.json")):
            event = json.loads(path.read_text())
            if event["event"] == "request_reserved":
                owners[event["request"]] = event["run_id"]
                unsettled.add(event["request"])
                if event["run_id"] in records:
                    records[event["run_id"]]["requests"] += 1
            elif event["event"] == "request_settled":
                unsettled.discard(event["request"])
                run = records.get(owners[event["request"]])
                if run is None:
                    continue
                usage = event["usage"]
                run["total_tokens"] += usage["total_tokens"]
                run["output_tokens"] += usage["output_tokens"]
                # A receipt without a cached count makes the uncached input of the run unknown.
                cached = usage.get("cached_tokens")
                if run["uncached_input_tokens"] is not None:
                    run["uncached_input_tokens"] = (
                        None
                        if cached is None
                        else run["uncached_input_tokens"] + usage["input_tokens"] - cached
                    )
        # A reserved request without a receipt makes the token use of its run unknown.
        for request in unsettled:
            run = records.get(owners[request])
            if run is not None:
                run |= dict.fromkeys(("total_tokens", "output_tokens", "uncached_input_tokens"))
    return records


def journals(out: Path) -> list[Path]:
    """The request budget journals of a cohort: one for a Codex cohort, one for each run of a
    test bed cohort. Request numbers restart in each journal."""
    if (out / "request-budget").is_dir():
        return [out / "request-budget"]
    runs = out / "runs"
    return sorted(p / "relay" / "request-budget" for p in runs.iterdir()) if runs.is_dir() else []


def pairs(records: dict[str, dict], key: str = "completed") -> list[tuple[str, dict, dict]]:
    """(pair id, a run, b run) for each run in slot a whose two runs both have key. A run that
    timed out or did not complete has no comparable metrics, but its outcome still counts."""
    found = []
    for run_id, run in records.items():
        if run["slot"] != "a" or not run_id.endswith("-a"):
            continue
        other = records.get(run_id[:-1] + "b")
        if other is not None and run[key] and other[key]:
            found.append((run_id[:-2], run, other))
    return sorted(found, key=lambda pair: pair[0])


def pairs_needed(sd: float, effect: float) -> int:
    """The pairs of a paired test that finds a relative reduction effect."""
    normal = statistics.NormalDist()
    z = normal.inv_cdf(1 - ALPHA / 2) + normal.inv_cdf(POWER)
    return math.ceil((z * sd / math.log(1 - effect)) ** 2)


def summary(out: Path, effect: float = 0.2) -> dict:
    """The paired noise of the cohort in out."""
    records = run_metrics(out)
    found = pairs(records)
    result = {
        "pairs": len(found),
        "pass_disagreements": sum(
            a["passed"] != b["passed"]
            for _, a, b in pairs(records, "started")
            if a["passed"] is not None and b["passed"] is not None
        ),
        "effect": effect,
        "metrics": {},
        "per_pair": {
            pair: {metric: [a[metric], b[metric]] for metric in METRICS} for pair, a, b in found
        },
    }
    for metric in METRICS:
        logs = [
            math.log(b[metric] / a[metric])
            for _, a, b in found
            if a[metric] is not None and b[metric] is not None and a[metric] > 0 < b[metric]
        ]
        entry: dict = {"pairs": len(logs)}
        if len(logs) >= 2:
            sd = statistics.stdev(logs)
            entry |= {
                "sd_log_ratio": round(sd, 3),
                "median_abs_ratio": round(math.exp(statistics.median(map(abs, logs))), 3),
                "max_abs_ratio": round(math.exp(max(map(abs, logs))), 3),
                "pairs_needed": pairs_needed(sd, effect),
            }
        result["metrics"][metric] = entry
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paired A/A noise of finished cohorts.")
    parser.add_argument("out", nargs="+", type=Path, help="a cohort output directory")
    parser.add_argument("--effect", type=float, default=0.2, help="relative reduction to find")
    arguments = parser.parse_args(argv)
    if not 0 < arguments.effect < 1:
        parser.error("--effect must be between 0 and 1")
    print(json.dumps({str(out): summary(out, arguments.effect) for out in arguments.out}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
