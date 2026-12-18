"""The test bed relay: ResponsesRelay for one run, served in its own container.

The controller writes `policy.json` into the control directory and starts this module in
the relay container. The relay starts the run in its request budget, listens, and then
writes its secret to `secret`, which tells the controller that it is ready. On SIGTERM it
finishes the run with the terminal that the controller wrote to `terminal`, closes the
budget and writes `snapshot.json`. The agent container never mounts this directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import uvicorn

from hippo_brain.bench.agent_benefit_budget import BudgetError, BudgetPolicy
from hippo_brain.bench.agent_benefit_transport import ResponsesRelay

PORT = 8080
TERMINALS = ("completed", "failed", "cancelled")


def write_private(path: Path, text: str) -> None:
    """Write text to a new owner-only file, then rename it into place."""
    partial = path.with_name(path.name + ".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.replace(partial, path)


def policy(value: dict) -> BudgetPolicy:
    return BudgetPolicy(
        authorization_hash=value["authorization_hash"],
        bound_evidence_hash=value["bound_evidence_hash"],
        model=value["model"],
        max_runs=1,
        max_tokens=value["max_tokens"],
        max_seconds=value["max_seconds"],
        request_token_bound=value["request_token_bound"],
    )


def terminal(control: Path) -> str:
    """The terminal that the controller wrote, or "failed" when it wrote none."""
    try:
        value = (control / "terminal").read_text().strip()
    except FileNotFoundError:
        return "failed"
    return value if value in TERMINALS else "failed"


class _Server(uvicorn.Server):
    def __init__(self, config, ready):
        super().__init__(config)
        self.ready = ready

    async def startup(self, sockets=None):
        await super().startup(sockets)
        self.ready()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the test bed relay for one run.")
    parser.add_argument("--control", required=True, type=Path)
    parser.add_argument("--budget", required=True, type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    value = json.loads((args.control / "policy.json").read_text())
    relay = ResponsesRelay(args.budget, policy(value), value["upstream"], mode="testbed")
    relay.start_run(value["run_id"])
    config = uvicorn.Config(
        relay, host="0.0.0.0", port=args.port, access_log=False, log_level="warning", lifespan="off"
    )
    server = _Server(config, lambda: write_private(args.control / "secret", relay.secret))
    try:
        server.run()
    finally:
        try:
            relay.finish_run(value["run_id"], terminal=terminal(args.control))
        except BudgetError:
            pass
        relay.close()
        write_private(args.control / "snapshot.json", json.dumps(relay.snapshot(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
