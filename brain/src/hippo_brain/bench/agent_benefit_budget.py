"""Private benchmark request admission. This does not authenticate a provider or run inference.

The caller must establish the per-request token bound and route every inference request
through admission. A reservation precedes transmission; only a valid provider receipt
releases its unused portion. A process restart cannot reopen an existing budget directory.
"""

from __future__ import annotations

import math
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic
from typing import Any, NoReturn

from hippo_brain.bench.claim_packets import create_directory, write_artifact
from hippo_brain.decision_capture import external_path
from hippo_brain.jev import digest

VERSION = "agent-benefit-request-budget-v1"
MAX_INTEGER = 2**63 - 1
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")


class BudgetError(RuntimeError):
    pass


def valid_run_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _integer(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= MAX_INTEGER


@dataclass(frozen=True)
class BudgetPolicy:
    authorization_hash: str
    bound_evidence_hash: str
    model: str
    max_runs: int
    max_tokens: int
    max_seconds: int
    request_token_bound: int
    max_run_tokens: int | None = None

    def __post_init__(self) -> None:
        for value in (self.authorization_hash, self.bound_evidence_hash):
            if not isinstance(value, str) or not _HASH.fullmatch(value):
                raise ValueError("budget evidence requires SHA-256 identities")
        if not isinstance(self.model, str) or not _ID.fullmatch(self.model):
            raise ValueError("invalid pinned model")
        if not all(
            _integer(value, 1)
            for value in (
                self.max_runs,
                self.max_tokens,
                self.max_seconds,
                self.request_token_bound,
            )
        ):
            raise ValueError("budget limits require positive bounded integers")
        if self.request_token_bound > self.max_tokens:
            raise ValueError("one request exceeds the entire token budget")
        if self.max_run_tokens is not None and not (
            _integer(self.max_run_tokens, 1)
            and self.request_token_bound <= self.max_run_tokens <= self.max_tokens
        ):
            raise ValueError("invalid per-run token limit")


def receipt_usage(value: Any) -> dict:
    """Count cached input within input_tokens, never in addition to it."""
    if not isinstance(value, dict):
        raise ValueError("missing provider usage")
    result = {name: value.get(name) for name in ("input_tokens", "output_tokens", "total_tokens")}
    if not all(_integer(count) for count in result.values()):
        raise ValueError("invalid provider usage")
    if result["total_tokens"] != result["input_tokens"] + result["output_tokens"]:
        raise ValueError("inconsistent provider usage")
    for field, detail, maximum in (
        ("input_tokens_details", "cached_tokens", result["input_tokens"]),
        ("output_tokens_details", "reasoning_tokens", result["output_tokens"]),
    ):
        details = value.get(field)
        count = details.get(detail) if isinstance(details, dict) else None
        if details is not None and not isinstance(details, dict):
            raise ValueError("invalid provider usage details")
        if count is not None and (not _integer(count) or count > maximum):
            raise ValueError("invalid provider usage details")
        result[detail] = count
    return result


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class RequestBudget:
    """Single-owner, sequential requests with durable, non-overwriting receipts.

    The caller owns the canonical authorization-specific directory and must not create
    another directory to renew its allowance. Owner-private files are not a sandbox
    against another process with the same operating-system identity.
    """

    def __init__(self, root: Path, policy: BudgetPolicy):
        root = Path(root).expanduser()
        if root.is_symlink():
            raise ValueError("budget root must not be a symlink")
        path = external_path(root)
        parent = path.parent.stat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid()
            or parent.st_mode & 0o077
        ):
            raise ValueError("budget parent must be an existing owner-private directory")
        self._root = create_directory(path)
        self._policy = policy
        self._lock = threading.Lock()
        self._started = self._last_clock = monotonic()
        if not math.isfinite(self._started):
            raise ValueError("invalid monotonic clock")
        self._closed = False
        self._reason: str | None = None
        self._sequence = 0
        self._previous_hash: str | None = None
        self._run: str | None = None
        self._runs: set[str] = set()
        self._pending: dict | None = None
        self._requests = 0
        self._responses: set[str] = set()
        self._spent = 0
        self._run_spent = 0
        self._bound_violated = False
        _sync_directory(self._root.parent)
        self._append("opened", policy={k: v for k, v in asdict(policy).items() if v is not None})

    @contextmanager
    def _operation(self):
        with self._lock:
            try:
                yield
            except BaseException:
                self._closed = True
                self._reason = self._reason or "operation_failed"
                raise

    def _append(self, event: str, **fields: Any) -> None:
        record = {
            "version": VERSION,
            "sequence": self._sequence,
            "previous_hash": self._previous_hash,
            "recorded_at_ms": time.time_ns() // 1_000_000,
            "event": event,
            **fields,
        }
        try:
            write_artifact(self._root / f"{self._sequence:06d}.json", record)
            _sync_directory(self._root)
        except Exception:
            self._closed = True
            self._reason = "journal_write_failed"
            raise
        self._previous_hash = digest(record)
        self._sequence += 1

    def _stop(self, reason: str) -> NoReturn:
        self._closed = True
        # A later failure must not replace the first stop reason. A clean close is not a stop.
        if self._reason in (None, "closed"):
            self._reason = reason
        self._append("stopped", reason=reason)
        raise BudgetError(reason)

    def _check(self) -> None:
        if self._closed:
            raise BudgetError(self._reason or "budget_closed")
        now = monotonic()
        if not math.isfinite(now) or now < self._last_clock:
            self._stop("clock_invalid")
        self._last_clock = now
        if now - self._started >= self._policy.max_seconds:
            self._stop("time_budget_exhausted")

    def start_run(self, run_id: str) -> None:
        """Reserve a launch slot before starting its native client, including failed starts."""
        with self._operation():
            self._check()
            if not valid_run_id(run_id):
                self._stop("invalid_run_identity")
            if self._run is not None or run_id in self._runs:
                self._stop("run_overlap_or_retry")
            if len(self._runs) >= self._policy.max_runs:
                self._stop("run_budget_exhausted")
            self._append("run_reserved", run_id=run_id)
            self._runs.add(run_id)
            self._run = run_id
            self._run_spent = 0
            self._check()

    def reserve(self, run_id: str, request_hash: str) -> int:
        """Return a request number only after its maximum cost is durably reserved."""
        with self._operation():
            self._check()
            if run_id != self._run or self._run is None:
                self._stop("request_without_active_run")
            if self._pending is not None:
                self._stop("unsettled_request")
            if not isinstance(request_hash, str) or not _HASH.fullmatch(request_hash):
                self._stop("invalid_request_identity")
            if self._spent + self._policy.request_token_bound > self._policy.max_tokens:
                self._stop("token_budget_not_available")
            limit = self._policy.max_run_tokens
            if limit is not None and self._run_spent + self._policy.request_token_bound > limit:
                self._stop("run_token_budget_not_available")
            pending = {
                "request": self._requests + 1,
                "run_id": run_id,
                "request_hash": request_hash,
                "reserved_tokens": self._policy.request_token_bound,
            }
            self._append("request_reserved", **pending)
            self._pending = pending
            self._requests += 1
            self._check()
            return pending["request"]

    def settle(self, request: int, *, model: str, response_id: str, usage: Any) -> None:
        """Record a matching receipt even after a stop; never reopen the budget."""
        with self._operation():
            if (
                type(request) is not int
                or self._pending is None
                or request != self._pending["request"]
            ):
                self._stop("receipt_without_reservation")
            if model != self._policy.model:
                self._stop("response_model_changed")
            if not isinstance(response_id, str) or not _ID.fullmatch(response_id):
                self._stop("invalid_response_identity")
            if response_id in self._responses:
                self._stop("duplicate_response_identity")
            try:
                counts = receipt_usage(usage)
            except ValueError:
                self._stop("usage_unavailable_or_invalid")
            violated = counts["total_tokens"] > self._policy.request_token_bound
            self._bound_violated = self._bound_violated or violated
            self._append(
                "request_settled",
                request=request,
                response_id=response_id,
                model=model,
                usage=counts,
                bound_violated=violated,
            )
            self._spent += counts["total_tokens"]
            self._run_spent += counts["total_tokens"]
            self._responses.add(response_id)
            self._pending = None
            if violated:
                self._stop("provider_bound_violated")

    def finish_run(self, run_id: str, *, terminal: str) -> None:
        with self._operation():
            if run_id != self._run or self._run is None:
                self._stop("finish_without_active_run")
            if self._pending is not None:
                self._stop("unsettled_request")
            if not isinstance(terminal, str) or terminal not in {
                "completed",
                "failed",
                "cancelled",
            }:
                self._stop("invalid_run_terminal")
            self._append("run_finished", run_id=run_id, terminal=terminal)
            self._run = None
            if terminal != "completed":
                self._stop("run_did_not_complete")

    def close(self) -> None:
        with self._operation():
            if not self._closed:
                self._closed = True
                self._reason = "closed_with_pending_work" if self._run is not None else "closed"
                self._append("closed", reason=self._reason)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "version": VERSION,
                "closed": self._closed,
                "reason": self._reason,
                "runs_reserved": len(self._runs),
                "requests_reserved": self._requests,
                "settled_tokens": self._spent,
                "unsettled_reserved_tokens": self._pending["reserved_tokens"]
                if self._pending
                else 0,
                "provider_bound_violated": self._bound_violated,
                "last_record_hash": self._previous_hash,
            }
