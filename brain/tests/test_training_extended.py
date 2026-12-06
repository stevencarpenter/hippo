import json
import tempfile
import time
from pathlib import Path

import pytest

from hippo_brain.training import export_training_data


def _seed_many(conn, count: int, base_ts: int | None = None):
    now_ms = base_ts or int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )

    for i in range(1, count + 1):
        ts = now_ms + i * 1000
        conn.execute(
            "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
            "cwd, hostname, shell, git_branch) "
            "VALUES (?, 1, ?, ?, 0, ?, '/project', 'laptop', 'zsh', 'main')",
            (i, ts, f"cmd-{i}", 500 + i),
        )

        content = json.dumps(
            {"summary": f"Summary for node {i}", "intent": "testing", "outcome": "success"}
        )
        conn.execute(
            "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
            "enrichment_model, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'observation', 'success', '[\"test\"]', 'model', ?, ?)",
            (i, f"uuid-{i}", content, f"embed text {i}", ts, ts),
        )

        conn.execute(
            "INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (?, ?)",
            (i, i),
        )

    conn.commit()


def test_export_with_since_ms_filter(tmp_db):
    conn, _ = tmp_db
    base_ts = 1_000_000_000_000
    _seed_many(conn, 5, base_ts=base_ts)

    with tempfile.TemporaryDirectory() as tmpdir:
        cutoff = base_ts + 4 * 1000
        stats = export_training_data(conn, tmpdir, since_ms=cutoff)
        assert stats["total"] == 2


def test_export_since_ms_no_matches(tmp_db):
    conn, _ = tmp_db
    _seed_many(conn, 3)

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir, since_ms=99_999_999_999_999)
        assert stats["total"] == 0
        assert stats["sources"] == {}


@pytest.mark.parametrize("total,train,valid,test", [(10, 8, 1, 1), (20, 16, 2, 2)])
def test_80_10_10_split_with_enough_examples(tmp_db, total, train, valid, test):
    conn, _ = tmp_db
    _seed_many(conn, total)

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir)
        assert stats == {
            "total": total,
            "train": train,
            "valid": valid,
            "test": test,
            "sources": {"shell": total},
        }

        for split, expected_count in [("train", train), ("valid", valid), ("test", test)]:
            path = Path(tmpdir) / f"{split}.jsonl"
            assert path.exists()
            lines = path.read_text().strip().split("\n")
            assert len(lines) == expected_count


def test_min_events_filter(tmp_db):
    conn, _ = tmp_db
    _seed_many(conn, 3)

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir, min_events=2)
        assert stats["total"] == 0


def test_export_non_json_content_is_skipped(tmp_db):
    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'make build', 0, 1000, '/project', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
        "enrichment_model, created_at, updated_at) "
        "VALUES (1, 'uuid-x', 'not json', 'the embed fallback text', 'observation', 'success', '[]', "
        "'model', ?, ?)",
        (now_ms, now_ms),
    )
    conn.execute("INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (1, 1)")
    conn.commit()

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir)
        assert stats["total"] == 0


def test_export_skips_failure_outcome(tmp_db):
    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'cmd', 1, 500, '/p', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
        "enrichment_model, created_at, updated_at) "
        "VALUES (1, 'uuid-fail', '{}', 'text', 'observation', 'failure', '[]', 'model', ?, ?)",
        (now_ms, now_ms),
    )
    conn.execute("INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (1, 1)")
    conn.commit()

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir)
        assert stats["total"] == 0


def test_export_multi_source(tmp_db):
    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) "
        "VALUES (1, 1, ?, 'cargo build', 0, 500, '/p', 'laptop', 'zsh')",
        (now_ms,),
    )
    shell_content = json.dumps(
        {"summary": "Built project", "intent": "build", "outcome": "success"}
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
        "enrichment_model, created_at, updated_at) "
        "VALUES (1, 'uuid-shell', ?, 'build', 'observation', 'success', '[]', 'm', ?, ?)",
        (shell_content, now_ms, now_ms),
    )
    conn.execute("INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (1, 1)")

    conn.execute(
        "INSERT INTO agentic_sessions (id, session_id, harness, segment_index, cwd, project_dir, "
        "summary_text, start_time, end_time) "
        "VALUES (1, 's-1', 'claude-code', 0, '/p', '/p', 'Refactored auth', ?, ?)",
        (now_ms, now_ms + 5000),
    )
    agentic_content = json.dumps(
        {"summary": "Refactored auth module", "intent": "refactor", "outcome": "success"}
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
        "enrichment_model, created_at, updated_at) "
        "VALUES (2, 'uuid-agentic', ?, 'refactor', 'observation', 'success', '[]', 'm', ?, ?)",
        (agentic_content, now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO knowledge_node_agentic_sessions (knowledge_node_id, agentic_session_id) VALUES (2, 1)"
    )
    conn.commit()

    with tempfile.TemporaryDirectory() as tmpdir:
        stats = export_training_data(conn, tmpdir)
        assert stats["total"] == 2
        assert stats["sources"]["shell"] == 1
        assert stats["sources"]["agentic"] == 1
