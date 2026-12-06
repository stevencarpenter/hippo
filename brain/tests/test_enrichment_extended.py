import time

from hippo_brain.enrichment import (
    build_enrichment_prompt,
    claim_pending_events_by_session,
    write_knowledge_node,
)
from hippo_brain.models import EnrichmentResult


def test_build_enrichment_prompt_without_optional_git_fields():
    events = [
        {
            "command": "ls -la",
            "exit_code": 0,
            "duration_ms": 10,
            "cwd": "/tmp",
        }
    ]
    prompt = build_enrichment_prompt(events)
    assert "git_branch" not in prompt
    assert "git_commit" not in prompt
    assert "git_repo" not in prompt


def test_claim_pending_events_reclaims_stale_processing_lock(tmp_db):
    conn, _ = tmp_db
    past_ms = int(time.time() * 1000) - 10_000
    stale_ms = past_ms - (10 * 60 * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (past_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'cargo test', 0, 1000, '/tmp', 'laptop', 'zsh')",
        (past_ms,),
    )
    conn.execute(
        """
        INSERT INTO enrichment_queue (event_id, status, locked_at, locked_by)
        VALUES (1, 'processing', ?, 'dead-worker')
        """,
        (stale_ms,),
    )
    conn.commit()

    chunks = claim_pending_events_by_session(
        conn, max_per_chunk=10, worker_id="new-worker", stale_secs=1
    )

    all_events = [e for chunk in chunks for e in chunk]
    assert [event["id"] for event in all_events] == [1]
    row = conn.execute(
        "SELECT status, locked_by FROM enrichment_queue WHERE event_id = 1"
    ).fetchone()
    assert row == ("processing", "new-worker")


def test_write_knowledge_node_empty_entities(tmp_db):
    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'echo hello', 0, 50, '/tmp', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute("INSERT INTO enrichment_queue (event_id) VALUES (1)")
    conn.commit()

    result = EnrichmentResult(
        summary="Printed hello",
        intent="misc",
        outcome="success",
        entities={},
        tags=[],
        embed_text="echo hello",
    )
    node_id = write_knowledge_node(conn, result, [1], "test-model")
    assert node_id > 0

    count = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    assert count == 0


def test_write_knowledge_node_entities_not_dict(tmp_db):
    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'echo hello', 0, 50, '/tmp', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute("INSERT INTO enrichment_queue (event_id) VALUES (1)")
    conn.commit()

    result = EnrichmentResult(
        summary="test",
        intent="misc",
        outcome="success",
        entities=["not", "a", "dict"],  # pyright: ignore[reportArgumentType]
        tags=[],
        embed_text="test",
    )
    node_id = write_knowledge_node(conn, result, [1], "test-model")
    assert node_id > 0
    count = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    assert count == 0
