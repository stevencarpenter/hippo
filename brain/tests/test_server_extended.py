import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from hippo_brain.server import (
    BrainServer,
    _collect_classification_depths,
    _collect_queue_depths,
    _source_label_for_claude_segments,
)
from hippo_brain.watchdog import PreflightDecision


def _make_server(db_path: str, **kwargs) -> BrainServer:
    defaults = dict(
        db_path=db_path,
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=60,
        enrichment_batch_size=5,
    )
    defaults.update(kwargs)
    return BrainServer(**defaults)


def _make_app(db_path: str, **kwargs) -> Starlette:
    server = _make_server(db_path, **kwargs)
    return Starlette(routes=server.get_routes())


def test_server_derives_data_dir_from_explicit_db_path(tmp_path: Path):
    db_path = tmp_path / "isolated" / "hippo.db"
    server = _make_server(str(db_path))
    assert Path(server.data_dir) == db_path.parent


def test_server_close_releases_owned_vector_connection(tmp_path: Path):
    server = _make_server(str(tmp_path / "hippo.db"))
    vector_db = MagicMock()
    server._vector_db = vector_db
    server._vector_table = object()

    server.close()

    vector_db.close.assert_called_once_with()
    assert server._vector_db is None
    assert server._vector_table is None


def test_collect_queue_depths_splits_agentic_sources():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE enrichment_queue (status TEXT NOT NULL);
        CREATE TABLE browser_enrichment_queue (status TEXT NOT NULL);
        CREATE TABLE workflow_enrichment_queue (status TEXT NOT NULL);
        CREATE TABLE agentic_sessions (
            id INTEGER PRIMARY KEY,
            harness TEXT NOT NULL,
            probe_tag TEXT
        );
        CREATE TABLE agentic_enrichment_queue (
            session_id INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        INSERT INTO enrichment_queue (status) VALUES ('pending');
        INSERT INTO browser_enrichment_queue (status) VALUES ('failed');
        INSERT INTO workflow_enrichment_queue (status) VALUES ('processing');
        INSERT INTO agentic_sessions (id, harness, probe_tag) VALUES
            (1, 'opencode', NULL),
            (2, 'claude-code', NULL),
            (3, 'codex', NULL),
            (4, 'codex', NULL),
            (5, 'opencode', 'probe');
        INSERT INTO agentic_enrichment_queue (session_id, status) VALUES
            (1, 'failed'), (2, 'pending'), (3, 'pending'), (4, 'pending'), (5, 'pending');
        """
    )

    rows = {(source, status): count for source, status, count in _collect_queue_depths(conn)}

    assert rows[("shell", "pending")] == 1
    assert rows[("claude", "pending")] == 1
    assert rows[("codex", "pending")] == 2
    assert rows[("opencode", "failed")] == 1
    assert all(source != "classification" for source, _ in rows)
    assert rows[("workflow", "processing")] == 1
    assert rows[("browser", "failed")] == 1
    conn.close()


def test_collect_classification_depths_is_separate_and_tolerates_missing_table():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    assert _collect_classification_depths(conn) == []
    conn.executescript(
        """
        CREATE TABLE knowledge_node_classifications (status TEXT NOT NULL);
        INSERT INTO knowledge_node_classifications (status) VALUES ('pending'), ('pending'), ('ready');
        """
    )
    assert _collect_classification_depths(conn) == [
        ("pending", 2),
        ("processing", 0),
        ("failed", 0),
    ]


def test_collect_queue_depths_tolerates_missing_table():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE enrichment_queue (status TEXT NOT NULL);
        INSERT INTO enrichment_queue (status) VALUES ('pending');
        INSERT INTO enrichment_queue (status) VALUES ('pending');
        """
    )

    rows = {(source, status): count for source, status, count in _collect_queue_depths(conn)}

    assert rows[("shell", "pending")] == 2
    assert ("workflow", "pending") not in rows
    assert ("opencode", "pending") not in rows
    conn.close()


def test_source_label_for_claude_segments_splits_codex_metrics():
    assert _source_label_for_claude_segments([{"harness": "codex"}]) == "codex"
    assert (
        _source_label_for_claude_segments(
            [{"source_file": "/Users/me/.codex/sessions/rollout-abc.jsonl"}]
        )
        == "codex"
    )
    assert (
        _source_label_for_claude_segments(
            [{"source_file": "/Users/me/.claude/projects/proj/session.jsonl"}]
        )
        == "claude"
    )


def test_source_label_for_cursor_segments():
    from hippo_brain.server import _source_label_for_claude_segments

    cursor_segs = [{"source_file": "/Users/me/.cursor/projects/p/agent-transcripts/s/s.jsonl"}]
    assert _source_label_for_claude_segments(cursor_segs) == "cursor"

    mixed = [
        {"source_file": "/Users/me/.cursor/projects/p/agent-transcripts/s/s.jsonl"},
        {"source_file": "/Users/me/.claude/projects/p/s.jsonl"},
    ]
    assert _source_label_for_claude_segments(mixed) == "claude"


def test_health_reports_degraded_on_embed_model_drift(tmp_db, request: pytest.FixtureRequest):
    _, db_path = tmp_db
    server = _make_server(str(db_path), embedding_model="live-model")
    request.addfinalizer(server.close)

    with patch("hippo_brain.server.get_stored_embed_model", return_value="stored-model"):
        app = Starlette(routes=server.get_routes())
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "degraded"
        assert data["embed_model_drift"] is not None
        assert "stored-model" in data["embed_model_drift"]
        assert "live-model" in data["embed_model_drift"]


def test_health_ok_when_embed_models_match(tmp_db, request: pytest.FixtureRequest):
    _, db_path = tmp_db
    server = _make_server(str(db_path), embedding_model="same-model")
    request.addfinalizer(server.close)

    with patch("hippo_brain.server.get_stored_embed_model", return_value="same-model"):
        app = Starlette(routes=server.get_routes())
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["embed_model_drift"] is None


@pytest.mark.parametrize(
    "endpoint", ["/query", "/ask", "/agent/query", "/memory/query", "/memory/history"]
)
@pytest.mark.parametrize("body", [b"", b"{", b"\xff", b"[]", b"null", b'"text"', b"1", b"true"])
def test_query_endpoints_reject_invalid_json_objects(tmp_db, endpoint: str, body: bytes) -> None:
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    try:
        app = Starlette(routes=server.get_routes())
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post(
                endpoint, content=body, headers={"content-type": "application/json"}
            )

            assert response.status_code == 400
            assert response.json() == {"error": "request body must be a JSON object"}
            assert client.get("/health").status_code == 200
    finally:
        server.close()


def test_query_rejects_zero_limit(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "hello", "limit": 0})
    assert resp.status_code == 400
    assert "greater than 0" in resp.json()["error"]


def test_query_rejects_negative_limit(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "hello", "limit": -1})
    assert resp.status_code == 400
    assert "greater than 0" in resp.json()["error"]


@pytest.mark.asyncio
async def test_query_semantic_falls_back_to_lexical_on_embed_failure(
    tmp_db, tmp_path, request: pytest.FixtureRequest
):
    import sqlite3
    from contextlib import closing

    import httpx

    from hippo_brain.vector_store import EMBED_DIM, insert_vectors

    conn, _ = tmp_db
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, "
        "duration_ms, cwd, hostname, shell) "
        "VALUES (1, 1, ?, 'cargo test foo', 0, 100, '/p', 'h', 'zsh')",
        (now_ms,),
    )
    conn.commit()

    db_path = tmp_path / "hippo.db"
    with closing(sqlite3.connect(db_path)) as target:
        conn.backup(target)
    server = _make_server(str(db_path), embedding_model="fake-embed")
    request.addfinalizer(server.close)
    vector = [1.0] + [0.0] * (EMBED_DIM - 1)
    db = server._vector_db
    db.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text) "
        """VALUES (1, 'git-node', '{"summary":"Committed an auth fix"}', 'git commit')"""
    )
    insert_vectors(db, 1, vector, vector)
    db.commit()
    server.client.embed = AsyncMock(side_effect=[[vector], RuntimeError("embed offline")])

    app = Starlette(routes=server.get_routes())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        semantic = await client.post("/query", json={"text": "version control"})
        assert semantic.status_code == 200
        assert semantic.json()["mode"] == "semantic"
        assert [hit["summary"] for hit in semantic.json()["results"]] == ["Committed an auth fix"]

        fallback = await client.post("/query", json={"text": "cargo", "mode": "semantic"})
        assert fallback.status_code == 200
        data = fallback.json()
        assert data["mode"] == "lexical"
        assert "embed offline" in data["warning"]
        assert [event["command"] for event in data["events"]] == ["cargo test foo"]


def test_knowledge_rejects_non_integer_since_ms(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge?since_ms=abc")
    assert resp.status_code == 400
    assert "since_ms" in resp.json()["error"]


def test_knowledge_filter_by_since_ms_cuts_off_old(tmp_db):
    import json as _json

    conn, db_path = tmp_db
    old_ms = int(time.time() * 1000) - 60_000
    new_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
        "outcome, tags, enrichment_model, created_at, updated_at) "
        "VALUES (10, 'uuid-old', ?, 'old', 'observation', 'success', ?, 'm', ?, ?)",
        (_json.dumps({"summary": "old"}), _json.dumps([]), old_ms, old_ms),
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
        "outcome, tags, enrichment_model, created_at, updated_at) "
        "VALUES (11, 'uuid-new', ?, 'new', 'observation', 'success', ?, 'm', ?, ?)",
        (_json.dumps({"summary": "new"}), _json.dumps([]), new_ms, new_ms),
    )
    conn.commit()

    app = _make_app(str(db_path))
    client = TestClient(app)

    cutoff = old_ms + 1000
    resp = client.get(f"/knowledge?since_ms={cutoff}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    uuids = [n["uuid"] for n in data["nodes"]]
    assert uuids == ["uuid-new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_model", ["", "fake-embed"])
async def test_shell_enrichment_schedules_embedding(
    tmp_db, request: pytest.FixtureRequest, embedding_model: str, monkeypatch
):
    conn, db_path = tmp_db
    old_ms = int(time.time() * 1000) - 300_000
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (old_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, "
        "duration_ms, cwd, hostname, shell) "
        "VALUES (1, 1, ?, 'cargo test', 0, 1000, '/p', 'l', 'zsh')",
        (old_ms,),
    )
    conn.execute("INSERT INTO enrichment_queue (event_id) VALUES (1)")
    conn.commit()

    server = _make_server(str(db_path), embedding_model=embedding_model)
    request.addfinalizer(server.close)
    server.poll_interval_secs = 0
    server.session_stale_secs = 120
    server.client.chat = AsyncMock(
        return_value=(
            '{"summary": "ran tests", "intent": "testing", "outcome": "success", '
            '"entities": {"projects": [], "tools": [], "files": [], "services": [], "errors": []}, '
            '"tags": ["t"], "embed_text": "ran tests"}'
        )
    )

    embed_calls: list[tuple[int, str]] = []

    async def _rec(node_id, node_dict, source_label):
        embed_calls.append((node_id, source_label))

    monkeypatch.setattr(server, "_embed_node", _rec)

    ok = PreflightDecision(proceed=True, reason="ok", loaded_models=["test-model"])
    with patch("hippo_brain.server.preflight_inference", new_callable=AsyncMock, return_value=ok):
        task = asyncio.create_task(server._enrichment_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    server.client.chat.assert_awaited()
    assert server.enrichment_running is False
    assert (
        conn.execute("SELECT status FROM enrichment_queue WHERE event_id = 1").fetchone()[0]
        == "done"
    )
    (node_id,) = conn.execute(
        "SELECT knowledge_node_id FROM knowledge_node_events WHERE event_id = 1"
    ).fetchone()
    assert embed_calls == ([(node_id, "shell")] if embedding_model else [])


@pytest.mark.asyncio
async def test_browser_enrichment_writes_node_and_schedules_embedding(
    tmp_db, request: pytest.FixtureRequest, monkeypatch
):
    conn, db_path = tmp_db
    old_ms = int(time.time() * 1000) - 300_000
    conn.execute(
        "INSERT INTO browser_events (id, timestamp, url, title, domain, dwell_ms, "
        "scroll_depth, extracted_text, search_query) "
        "VALUES (1, ?, 'https://example.com/a', 'A', 'example.com', 60000, 0.8, "
        "'hello world content for enrichment', NULL)",
        (old_ms,),
    )
    conn.execute("INSERT INTO browser_enrichment_queue (browser_event_id) VALUES (1)")
    conn.commit()

    server = _make_server(str(db_path), embedding_model="fake-embed")
    request.addfinalizer(server.close)
    server.poll_interval_secs = 0
    server.client.chat = AsyncMock(
        return_value=(
            '{"summary": "read article", "intent": "research", "outcome": "success", '
            '"entities": {"projects": [], "tools": [], "files": [], "services": [], "errors": []}, '
            '"tags": ["read"], "embed_text": "read article"}'
        )
    )

    embed_calls: list[tuple[int, str]] = []

    async def _rec(node_id, node_dict, source_label):
        embed_calls.append((node_id, source_label))

    monkeypatch.setattr(server, "_embed_node", _rec)

    ok = PreflightDecision(proceed=True, reason="ok", loaded_models=["test-model"])
    with patch("hippo_brain.server.preflight_inference", new_callable=AsyncMock, return_value=ok):
        task = asyncio.create_task(server._enrichment_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    status = conn.execute(
        "SELECT status FROM browser_enrichment_queue WHERE browser_event_id = 1"
    ).fetchone()[0]
    assert status == "done"

    assert any(src == "browser" for _, src in embed_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_model", ["", "fake-embed"])
async def test_workflow_enrichment_schedules_embedding(
    tmp_db, request: pytest.FixtureRequest, embedding_model: str, monkeypatch
):
    conn, db_path = tmp_db
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO workflow_runs (id, repo, head_sha, event, status, conclusion, "
        "html_url, raw_json, first_seen_at, last_seen_at) "
        "VALUES (42, 'org/repo', 'abc123', 'push', 'completed', 'success', "
        "'https://x', '{}', ?, ?)",
        (now_ms, now_ms),
    )
    conn.execute(
        "INSERT INTO workflow_enrichment_queue (run_id, enqueued_at, updated_at) VALUES (42, ?, ?)",
        (now_ms, now_ms),
    )
    conn.commit()

    server = _make_server(str(db_path), embedding_model=embedding_model)
    request.addfinalizer(server.close)
    server.poll_interval_secs = 0
    server.client.chat = AsyncMock(
        return_value=(
            '{"summary": "CI run completed successfully", "intent": "ci", '
            '"outcome": "success", "entities": {"projects": [], "tools": [], '
            '"files": [], "services": [], "errors": []}, "tags": [], '
            '"embed_text": "ci run org/repo abc123 success"}'
        )
    )

    embed_calls: list[tuple[int, str]] = []

    async def _rec(node_id, node_dict, source_label):
        embed_calls.append((node_id, source_label))

    monkeypatch.setattr(server, "_embed_node", _rec)

    ok = PreflightDecision(proceed=True, reason="ok", loaded_models=["test-model"])
    with patch("hippo_brain.server.preflight_inference", new_callable=AsyncMock, return_value=ok):
        task = asyncio.create_task(server._enrichment_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    (node_id,) = conn.execute(
        "SELECT knowledge_node_id FROM knowledge_node_workflow_runs WHERE run_id = 42"
    ).fetchone()
    assert embed_calls == ([(node_id, "workflow")] if embedding_model else [])


@pytest.mark.asyncio
async def test_stop_enrichment_is_noop_with_no_tasks(tmp_db):
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    assert server._enrichment_task is None
    assert server._reaper_task is None

    await server.stop_enrichment()


def test_brain_server_stores_reaper_settings():
    server = BrainServer(
        db_path=":memory:",
        embed_reaper_interval_secs=120,
        embed_reaper_batch_size=7,
        embed_orphan_stale_secs=600,
    )
    assert server.embed_reaper_interval_secs == 120
    assert server.embed_reaper_batch_size == 7
    assert server.embed_orphan_stale_secs == 600


@pytest.mark.parametrize(
    "endpoint", ["/query", "/ask", "/agent/query", "/memory/query", "/memory/history"]
)
def test_paused_queries_rejected_until_resume(tmp_db, endpoint):
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    try:
        with TestClient(Starlette(routes=server.get_routes())) as client:
            initial_status = client.post(endpoint, json={}).status_code
            assert client.post("/control/pause").json()["in_flight_finished"] is True
            response = client.post(endpoint, json={})
            assert response.status_code == 503
            assert server._query_inflight == 0
            assert client.post("/control/resume").status_code == 200
            assert client.post(endpoint, json={}).status_code == initial_status
    finally:
        server.close()


@pytest.mark.asyncio
async def test_pause_during_query_body_read_prevents_inference(tmp_db, monkeypatch) -> None:
    _, db_path = tmp_db
    server = _make_server(str(db_path), embedding_model="test-embed")
    server._vector_table = object()
    server.client.embed = AsyncMock(return_value=[[0.0]])
    monkeypatch.setattr("hippo_brain.server.search_similar", lambda *args, **kwargs: [])
    reading = asyncio.Event()
    release = asyncio.Event()

    async def read_body() -> dict[str, str]:
        reading.set()
        await release.wait()
        return {"text": "query"}

    request = MagicMock(json=read_body)
    task = asyncio.create_task(server.query(request))
    try:
        await asyncio.wait_for(reading.wait(), 1)
        assert b'"in_flight_finished":true' in (await server.control_pause(None)).body
        release.set()
        assert (await asyncio.wait_for(task, 1)).status_code == 503
        server.client.embed.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()


@pytest.mark.asyncio
async def test_pause_waits_for_active_query(tmp_db, monkeypatch):
    _, db_path = tmp_db
    server = _make_server(str(db_path), embedding_model="test-embed")
    server._vector_table = object()
    started = asyncio.Event()
    release = asyncio.Event()

    async def embed(*args, **kwargs):
        started.set()
        await release.wait()
        return [[0.0]]

    monkeypatch.setattr(server.client, "embed", embed)
    monkeypatch.setattr("hippo_brain.server.search_similar", lambda *args, **kwargs: [])
    request = MagicMock(json=AsyncMock(return_value={"text": "query"}))
    task = asyncio.create_task(server.query(request))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert b'"in_flight_finished":false' in (await server.control_pause(None)).body
        assert (await server.query(request)).status_code == 503
        release.set()
        assert (await asyncio.wait_for(task, 1)).status_code == 200
        assert b'"in_flight_finished":true' in (await server.control_pause(None)).body
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()


@pytest.mark.asyncio
async def test_pause_during_enrichment_poll_prevents_new_inference(tmp_db, monkeypatch):
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    polling = asyncio.Event()
    release_poll = asyncio.Event()
    waiting_for_resume = asyncio.Event()

    async def poll():
        polling.set()
        await release_poll.wait()

    async def wait_for_resume():
        waiting_for_resume.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(server._query_arrived, "wait", poll)
    monkeypatch.setattr(server._resume_event, "wait", wait_for_resume)
    preflight = AsyncMock()
    monkeypatch.setattr("hippo_brain.server.preflight_inference", preflight)
    task = asyncio.create_task(server._enrichment_loop())
    try:
        await asyncio.wait_for(polling.wait(), 1)
        response = await server.control_pause(None)
        assert b'"in_flight_finished":true' in response.body
        release_poll.set()
        await asyncio.wait_for(waiting_for_resume.wait(), 1)
        preflight.assert_not_called()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_pause_drains_active_embed_reaper_and_stops_batch(tmp_db, monkeypatch, cancel):
    conn, db_path = tmp_db
    conn.execute("CREATE TABLE IF NOT EXISTS knowledge_vectors_rowids (rowid INTEGER PRIMARY KEY)")
    for nid in (1, 2):
        conn.execute(
            "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
            "created_at, updated_at) VALUES (?, ?, 'c', 'et', 'observation', 1, 1)",
            (nid, f"pause-{nid}"),
        )
    conn.commit()
    server = _make_server(str(db_path))
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def embed(node_id, node_dict, source_label):
        seen.append(node_id)
        started.set()
        await release.wait()

    monkeypatch.setattr(server, "_embed_node", embed)
    task = asyncio.create_task(server._embed_reaper_tick())
    try:
        await asyncio.wait_for(started.wait(), 1)
        response = await server.control_pause(None)
        assert b'"in_flight_finished":false' in response.body
        if cancel:
            task.cancel()
        else:
            release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        response = await server.control_pause(None)
        assert b'"in_flight_finished":true' in response.body
        assert seen == [1]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.close()


@pytest.mark.asyncio
async def test_embed_reaper_tick_reembeds_only_old_orphans(tmp_db, monkeypatch):
    conn, db_path = tmp_db
    now_ms = int(time.time() * 1000)
    old = now_ms - 3_600_000
    recent = now_ms - 60_000
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge_vectors_rowids "
        "(rowid INTEGER PRIMARY KEY, id, chunk_id, chunk_offset);"
    )
    for nid, created in ((1, old), (2, recent), (3, old)):
        conn.execute(
            "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
            "created_at, updated_at) VALUES (?, ?, 'c', 'et', 'observation', ?, ?)",
            (nid, f"u{nid}", created, created),
        )
    conn.execute("INSERT INTO knowledge_vectors_rowids (rowid) VALUES (3)")
    conn.commit()

    server = _make_server(str(db_path), embed_orphan_stale_secs=900, embed_reaper_batch_size=50)
    embedded: list[int] = []

    async def _rec(node_id, node_dict, source_label):
        embedded.append(node_id)

    monkeypatch.setattr(server, "_embed_node", _rec)

    await server._embed_reaper_tick()

    assert embedded == [1]


@pytest.mark.asyncio
async def test_embed_reaper_tick_survives_single_embed_failure(tmp_db, monkeypatch):
    conn, db_path = tmp_db
    now_ms = int(time.time() * 1000)
    old = now_ms - 3_600_000
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge_vectors_rowids "
        "(rowid INTEGER PRIMARY KEY, id, chunk_id, chunk_offset);"
    )
    for nid in (1, 2):
        conn.execute(
            "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
            "created_at, updated_at) VALUES (?, ?, 'c', 'et', 'observation', ?, ?)",
            (nid, f"u{nid}", old, old),
        )
    conn.commit()

    server = _make_server(str(db_path), embed_orphan_stale_secs=900)
    seen: list[int] = []

    async def _rec(node_id, node_dict, source_label):
        seen.append(node_id)
        if node_id == 1:
            raise RuntimeError("embed boom")

    monkeypatch.setattr(server, "_embed_node", _rec)

    await server._embed_reaper_tick()
    assert seen == [1, 2]


@pytest.mark.asyncio
async def test_embed_reaper_tick_skips_when_paused(tmp_db, monkeypatch):
    conn, db_path = tmp_db
    now_ms = int(time.time() * 1000)
    old = now_ms - 3_600_000
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge_vectors_rowids "
        "(rowid INTEGER PRIMARY KEY, id, chunk_id, chunk_offset);"
    )
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, "
        "created_at, updated_at) VALUES (1, 'u1', 'c', 'et', 'observation', ?, ?)",
        (old, old),
    )
    conn.commit()

    server = _make_server(str(db_path), embed_orphan_stale_secs=900)
    server._paused = True
    embedded: list[int] = []

    async def _rec(node_id, node_dict, source_label):
        embedded.append(node_id)

    monkeypatch.setattr(server, "_embed_node", _rec)

    await server._embed_reaper_tick()
    assert embedded == []


@pytest.mark.asyncio
async def test_embed_reaper_tick_propagates_non_missing_table_errors(tmp_db, monkeypatch):
    import sqlite3

    _, db_path = tmp_db
    server = _make_server(str(db_path), embed_orphan_stale_secs=900)

    class _LockedConn:
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    monkeypatch.setattr(server, "_get_conn", _LockedConn)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await server._embed_reaper_tick()
