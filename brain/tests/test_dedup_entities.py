from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "dedup-entities.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("dedup_entities", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dedup(monkeypatch):
    monkeypatch.setenv("HIPPO_PROJECT_ROOTS", "/Users/test/projects/hippo")
    from hippo_brain.entity_resolver import _cached_fallback_roots

    _cached_fallback_roots.cache_clear()
    return _load_script_module()


def _seed_entity(conn, etype, name, canonical, *, created_at: int | None = None):
    if created_at is None:
        created_at = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO entities (type, name, canonical, first_seen, last_seen, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (etype, name, canonical, created_at, created_at, created_at),
    )
    conn.commit()


def test_lone_polluted_row_gets_rebranded(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(
        conn,
        "file",
        "/Users/test/projects/hippo/.claude/worktrees/agent-old/brain/foo.py",
        "/users/test/projects/hippo/.claude/worktrees/agent-old/brain/foo.py",
    )

    stats = dedup.run(conn, dry_run=False)

    assert stats["rebranded"] == 1
    assert stats["deleted"] == 0
    row = conn.execute("SELECT name, canonical FROM entities WHERE type='file'").fetchone()
    assert ".claude/worktrees/" not in row[0]
    assert ".claude/worktrees/" not in row[1]
    assert row[1] == "brain/foo.py"


def test_lone_already_clean_row_not_touched(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(conn, "file", "brain/foo.py", "brain/foo.py")

    stats = dedup.run(conn, dry_run=False)

    assert stats["rebranded"] == 0
    assert stats["deleted"] == 0


def test_non_path_lone_row_with_worktree_substring_preserved(tmp_db, dedup):
    conn, _ = tmp_db
    error_msg = (
        "filenotfounderror: cannot stat /users/test/projects/hippo/.claude/worktrees/agent-x/foo.py"
    )
    _seed_entity(conn, "concept", error_msg, error_msg)

    stats = dedup.run(conn, dry_run=False)

    assert stats["rebranded"] == 0, "non-path lone row should not be rebranded"
    row = conn.execute("SELECT name FROM entities WHERE type='concept'").fetchone()
    assert row[0] == error_msg


def test_duplicate_group_merge_also_strips_survivor_name(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(
        conn,
        "file",
        "/Users/test/projects/hippo/.claude/worktrees/agent-old/brain/bar.py",
        "/users/test/projects/hippo/.claude/worktrees/agent-old/brain/bar.py",
        created_at=1_700_000_000_000,
    )
    _seed_entity(conn, "file", "brain/bar.py", "brain/bar.py", created_at=1_700_000_001_000)

    stats = dedup.run(conn, dry_run=False)

    assert stats["deleted"] == 1
    rows = conn.execute("SELECT name, canonical FROM entities WHERE type='file'").fetchall()
    assert len(rows) == 1
    name, canonical = rows[0]
    assert ".claude/worktrees/" not in name, f"survivor name still polluted: {name}"
    assert canonical == "brain/bar.py"


def test_rebrand_handles_canonical_swap_without_unique_collision(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(conn, "file", "/Users/test/projects/hippo/alpha", "stale_alpha_canonical")
    _seed_entity(conn, "file", "/Users/test/projects/hippo/beta", "alpha")

    stats = dedup.run(conn, dry_run=False)

    assert stats["rebranded"] == 2
    rows = conn.execute(
        "SELECT canonical FROM entities WHERE type='file' ORDER BY canonical"
    ).fetchall()
    canonicals = sorted(r[0] for r in rows)
    assert canonicals == ["alpha", "beta"]


def test_placeholder_does_not_collide_with_existing_entity_canonical(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(
        conn,
        "file",
        "/Users/test/projects/hippo/.claude/worktrees/agent-x/foo.py",
        "/users/test/projects/hippo/.claude/worktrees/agent-x/foo.py",
    )
    _seed_entity(conn, "file", "__dedup_pending_1__", "__dedup_pending_1__")

    stats = dedup.run(conn, dry_run=False)

    assert stats["rebranded"] == 1
    canonicals = {
        r[0] for r in conn.execute("SELECT canonical FROM entities WHERE type='file'").fetchall()
    }
    assert "__dedup_pending_1__" in canonicals
    assert "foo.py" in canonicals or any("foo.py" in c for c in canonicals)


def test_dry_run_makes_no_changes(tmp_db, dedup):
    conn, _ = tmp_db
    _seed_entity(
        conn,
        "file",
        "/Users/test/projects/hippo/.claude/worktrees/agent-x/foo.py",
        "/users/test/projects/hippo/.claude/worktrees/agent-x/foo.py",
    )

    stats = dedup.run(conn, dry_run=True)

    assert stats["rebranded"] == 0
    row = conn.execute("SELECT name, canonical FROM entities").fetchone()
    assert ".claude/worktrees/" in row[0]
    assert ".claude/worktrees/" in row[1]
