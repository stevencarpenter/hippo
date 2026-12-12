"""Regrade saved MCP wire responses without inference or a database connection."""

import argparse
import json
from pathlib import Path

from replay import score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run",
        type=Path,
        help="A follow-up transport run with cases.json, oracle.json, wire/ and scores.json.",
    )
    args = parser.parse_args()
    out = args.run
    gold = json.loads((out / "oracle.json").read_bytes())
    cases = json.loads((out / "cases.json").read_bytes())["cases"]
    wanted = {f"call-0-{i}.json" for i in range(len(cases))}
    if {p.name for p in (out / "wire").glob("call-*.json")} != wanted:
        raise ValueError("incomplete or extra wire files")
    report = score(out, gold)
    # Normalize tuples used internally to the JSON arrays in the artifact.
    if json.loads(json.dumps(report)) != json.loads((out / "scores.json").read_bytes()):
        raise ValueError("saved scores disagree with wire responses")
    print(len(cases), "responses regraded")


if __name__ == "__main__":
    main()
