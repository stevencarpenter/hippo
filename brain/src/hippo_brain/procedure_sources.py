"""Bounded shell-source reads for opt-in procedure extraction. No command replay."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from hippo_brain.evidence_packets import EvidencePacket
from hippo_brain.procedures import canonical
from hippo_brain.redaction import redact
from hippo_brain.reusable_evidence import EvidenceItem
from hippo_brain.reusable_evidence_projection import project_packet

MAX_SOURCE_BYTES = 24_000


@dataclass(frozen=True)
class SourceBatch:
    snapshot_sha256: str
    records: tuple[dict, ...]
    items: tuple[EvidenceItem, ...]

    @property
    def quote_fields(self) -> dict[str, dict[str, str | int]]:
        fields = {
            "captured_command",
            "captured_stdout",
            "captured_stderr",
            "project_relative_cwd",
            "recorded_at_ms",
            "recorded_exit_code",
            "recorded_duration_ms",
        }
        return {
            record["ref"]: {
                key: value
                for key, value in record.items()
                if key in fields and isinstance(value, (str, int))
            }
            for record in self.records
        }


def read_sources(
    conn: sqlite3.Connection,
    refs: list[str],
    *,
    project: str,
    project_root: Path,
    now_ms: int,
) -> SourceBatch:
    """Observe selected fields, not a whole-database snapshot or a complete episode.

    Caller-owned configuration supplies project scope and history purpose. The
    caller must use a consistent read transaction and recheck after derivation or binding.
    Oversized outputs are omitted as unknown, never shortened into evidence.
    """
    if not 1 <= len(refs) <= 8 or len(set(refs)) != len(refs):
        raise ValueError("select distinct bounded shell sources")
    if type(now_ms) is not int or not 0 <= now_ms <= 2**63 - 1:
        raise ValueError("invalid procedure observation time")
    root = project_root
    if not root.is_absolute() or root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise ValueError("configured procedure root changed")
    records = []
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        for ref in refs:
            if not isinstance(ref, str) or not re.fullmatch(r"shell-[1-9][0-9]{0,18}", ref):
                raise ValueError("procedure extraction requires shell references")
            row_id = int(ref[6:])
            if row_id > 2**63 - 1:
                raise ValueError("invalid procedure source identity")
            row = cursor.execute(
                """SELECT id, timestamp, command, cwd, exit_code, duration_ms,
                   CASE WHEN length(CAST(stdout AS BLOB)) <= 512 THEN stdout END AS stdout,
                   CASE WHEN length(CAST(stderr AS BLOB)) <= 512 THEN stderr END AS stderr,
                   (stdout IS NOT NULL AND length(CAST(stdout AS BLOB)) <= 512
                     AND stdout_truncated = 0) AS stdout_complete,
                   (stderr IS NOT NULL AND length(CAST(stderr AS BLOB)) <= 512
                     AND stderr_truncated = 0) AS stderr_complete
                   FROM events WHERE id = ? AND probe_tag IS NULL AND source_kind = 'shell'
                     AND archived_at IS NULL
                     AND coalesce(payload_expiry, created_at + 7776000000) > ?
                     AND timestamp <= ? AND created_at <= ?
                     AND length(CAST(command AS BLOB)) BETWEEN 1 AND 2048
                     AND length(CAST(cwd AS BLOB)) BETWEEN 1 AND 4096""",
                (row_id, now_ms, now_ms, now_ms),
            ).fetchone()
            if row is None:
                raise ValueError("procedure source is unavailable")
            cwd = Path(row["cwd"])
            if (
                not cwd.is_absolute()
                or ".." in cwd.parts
                or not cwd.is_relative_to(root)
                or not cwd.resolve().is_relative_to(root)
            ):
                raise ValueError("procedure source is outside configured project")
            record = {
                "ref": ref,
                "recorded_at_ms": row["timestamp"],
                "project_relative_cwd": redact(cwd.relative_to(root).as_posix()),
                "source_context_sha256": hashlib.sha256(
                    canonical({"project_root": str(root), "captured_cwd": row["cwd"]})
                ).hexdigest(),
                "captured_command": redact(row["command"]),
                "recorded_exit_code": row["exit_code"],
                "recorded_duration_ms": row["duration_ms"],
                "captured_stdout": redact(row["stdout"]) if row["stdout"] is not None else None,
                "captured_stderr": redact(row["stderr"]) if row["stderr"] is not None else None,
                "stdout_complete": bool(row["stdout_complete"]),
                "stderr_complete": bool(row["stderr_complete"]),
            }
            records.append(record)
    finally:
        cursor.close()
    body = canonical({"kind": "bounded_shell_source_read", "project": project, "records": records})
    if len(body) > MAX_SOURCE_BYTES:
        raise ValueError("procedure source byte limit exceeded")
    snapshot = hashlib.sha256(body).hexdigest()
    items = tuple(
        project_packet(
            EvidencePacket(
                ref=r["ref"],
                source_kind="shell",
                table="events",
                row_id=int(r["ref"][6:]),
                timestamp_ms=r["recorded_at_ms"],
                excerpt=canonical(r).decode("utf-8"),
            ),
            snapshot_sha256=snapshot,
            project=project,
            available_at_ms=now_ms,
            projected_at_ms=now_ms,
            data_class="history",
        )
        for r in records
    )
    return SourceBatch(snapshot, tuple(records), items)
