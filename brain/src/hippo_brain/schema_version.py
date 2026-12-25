"""The daemon checks the expected schema version before migration.

See docs/schema.md for the compatible migrations, including SNUG-115.
"""

from __future__ import annotations

import sqlite3

EXPECTED_SCHEMA_VERSION: int = 31

ACCEPTED_READ_VERSIONS: frozenset[int] = frozenset(
    {24, 25, 26, 27, 28, 29, 30, EXPECTED_SCHEMA_VERSION}
)


def require_accepted_schema(conn: sqlite3.Connection) -> None:
    """Reject connections to DBs the brain cannot read safely."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in ACCEPTED_READ_VERSIONS:
        conn.close()
        raise RuntimeError(
            f"DB schema version mismatch: expected {EXPECTED_SCHEMA_VERSION}, found {version}. "
            "Please run migrations or delete the database."
        )
