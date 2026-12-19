"""The spend ledger of a paid route, which every paid run on the host adds to.

A paid run reserves its per-run cap in the ledger of its route before its relay starts, and
settles the spend of its budget journal after the relay stops. The relay counts the ledger
total from before the reservation against `max_total_usd`, so the cap holds across probes,
single runs and cohorts. A run with no settlement, such as one whose controller was killed,
counts the larger of its reservation and the spend in its journal. The ledger lives under
the bench data root, apart from the hippo data, unless the caller names another directory.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from hippo_brain.bench.paths import hippo_bench_root


def default_ledger(route: str) -> Path:
    return hippo_bench_root() / "agent-benefit" / "spend" / route


def journal(folder: Path) -> list[dict]:
    """The request budget journal of one run, in sequence order. A missing folder is empty."""
    found = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or "event" not in value:
            raise ValueError(f"bad journal entry: {path}")
        found.append(value)
    return found


def spent(entries: list[dict]) -> int:
    """The nano-USD that one run's journal counts as spent: each settled cost, and the whole
    reservation of a request that has no settlement."""
    settled = {e["request"]: e["cost"]["usd_nanos"] for e in entries if e.get("cost")}
    reserved = {
        e["request"]: e.get("reserved_usd_nanos", 0)
        for e in entries
        if e["event"] == "request_reserved"
    }
    return sum(settled.get(request, amount) for request, amount in reserved.items()) + sum(
        amount for request, amount in settled.items() if request not in reserved
    )


def _write(path: Path, value: dict) -> None:
    partial = path.with_name(path.name + ".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(value, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, path)


class SpendLedger:
    """One directory of entries for each paid route: `<id>.reserved.json` when a run
    starts and `<id>.settled.json` when it ends. Entries are never rewritten."""

    def __init__(self, root: Path, create: bool = True):
        """create=False refuses a directory that does not exist, so a mistyped ledger path
        cannot start a new ledger at zero spend."""
        self.root = Path(root).expanduser()
        if not create and not self.root.is_dir():
            raise ValueError(f"the spend ledger {self.root} does not exist")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def _locked(self):
        with (self.root / ".lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def total(self) -> int:
        """The nano-USD of every run in the ledger. A malformed entry raises."""
        result = 0
        for path in sorted(self.root.glob("*.reserved.json")):
            entry = json.loads(path.read_text())
            settlement = path.with_name(path.name.replace(".reserved.", ".settled."))
            if settlement.exists():
                result += json.loads(settlement.read_text())["usd_nanos"]
                continue
            try:
                found = spent(journal(Path(entry["journal"])))
            except OSError, ValueError, KeyError, TypeError:
                found = 0
            result += max(entry["reserved_usd_nanos"], found)
        return result

    def reserve(self, run_id: str, journal_dir: Path, usd_nanos: int) -> tuple[str, int]:
        """Add the reservation of one run. Returns its entry id and the total before it."""
        with self._locked():
            prior = self.total()
            entry = f"{time.time_ns():020d}-{uuid.uuid4().hex[:12]}"
            _write(
                self.root / f"{entry}.reserved.json",
                {
                    "run_id": run_id,
                    "journal": str(Path(journal_dir).resolve()),
                    "reserved_usd_nanos": usd_nanos,
                    "recorded_at_ms": time.time_ns() // 1_000_000,
                },
            )
        return entry, prior

    def settle(self, entry: str, usd_nanos: int) -> None:
        _write(
            self.root / f"{entry}.settled.json",
            {"usd_nanos": usd_nanos, "recorded_at_ms": time.time_ns() // 1_000_000},
        )
