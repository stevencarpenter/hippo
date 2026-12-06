import asyncio
import os
import time
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from hippo_brain.server import BrainServer, create_app
from hippo_brain.version import get_version
from hippo_brain.watchdog import PreflightDecision


def _make_server(db_path: str) -> BrainServer:
    return BrainServer(
        db_path=db_path,
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=60,
        enrichment_batch_size=5,
    )


def _make_app(db_path: str):
    from starlette.applications import Starlette

    server = _make_server(db_path)
    return Starlette(routes=server.get_routes())


def _seed_events(conn):
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'cargo test -p hippo-core', 0, 3000, "
        "'/projects/hippo', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (2, 1, ?, 'npm run build', 0, 5000, "
        "'/projects/webapp', 'laptop', 'zsh')",
        (now_ms + 1,),
    )
    conn.commit()


def _seed_knowledge_nodes(conn):
    import json

    now_ms = int(time.time() * 1000)
    content = json.dumps({"summary": "Ran cargo test", "intent": "testing"})
    conn.execute(
        "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, outcome, tags, "
        "enrichment_model, created_at, updated_at) "
        "VALUES (1, 'uuid-1', ?, 'cargo test hippo-core all passed', 'success', "
        "'[\"rust\"]', 'model', ?, ?)",
        (content, now_ms, now_ms),
    )
    conn.commit()


def test_health_endpoint(tmp_db, monkeypatch):
    monkeypatch.setattr("hippo_brain.server.os.getpid", lambda: 4242)
    conn, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["pid"] == 4242
    assert data["version"] == get_version()
    assert "inference_reachable" in data
    assert isinstance(data["telemetry_enabled"], bool)
    assert isinstance(data["telemetry_active"], bool)
    assert data["enrichment_running"] is False
    assert data["db_reachable"] is True
    assert data["queue_depth"] == 0
    assert data["queue_failed"] == 0
    assert data["last_success_at_ms"] is None
    assert data["last_error"] is None
    assert data["last_error_at_ms"] is None


def test_health_telemetry_fields_reflect_runtime_state(tmp_db):
    from hippo_brain.server import is_telemetry_active as server_is_active

    telemetry_globals = server_is_active.__globals__

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    env_off = {k: v for k, v in os.environ.items() if k != "HIPPO_OTEL_ENABLED"}
    original_active = telemetry_globals.get("_telemetry_active", False)
    try:
        with patch.dict(os.environ, env_off, clear=True):
            telemetry_globals["_telemetry_active"] = False
            data = client.get("/health").json()
            assert data["telemetry_enabled"] is False
            assert data["telemetry_active"] is False

        # OpenTelemetry allows the process to set its global meter provider only once.
        with patch.dict(os.environ, {"HIPPO_OTEL_ENABLED": "1"}):
            telemetry_globals["_telemetry_active"] = True
            data = client.get("/health").json()
            assert data["telemetry_enabled"] is True
            assert data["telemetry_active"] is True
    finally:
        telemetry_globals["_telemetry_active"] = original_active


def test_query_returns_matching_knowledge_nodes(tmp_db):
    conn, db_path = tmp_db
    _seed_events(conn)
    _seed_knowledge_nodes(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "cargo", "mode": "lexical"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "lexical"
    assert [event["command"] for event in data["events"]] == ["cargo test -p hippo-core"]
    assert len(data["nodes"]) == 1
    assert data["nodes"][0]["uuid"] == "uuid-1"
    assert "cargo test" in data["nodes"][0]["embed_text"]


def test_query_no_results(tmp_db):
    conn, db_path = tmp_db
    _seed_events(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "nonexistent_xyz", "mode": "lexical"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "lexical"
    assert data["events"] == []
    assert data["nodes"] == []


def test_query_limit_is_applied(tmp_db):
    conn, db_path = tmp_db
    _seed_events(conn)
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, cwd, hostname, shell) "
        "VALUES (3, 1, ?, 'cargo build', 0, 1200, '/projects/hippo', 'laptop', 'zsh')",
        (int(time.time() * 1000) + 2,),
    )
    conn.commit()

    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "cargo", "mode": "lexical", "limit": 1})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["events"]) == 1


def test_agent_query_happy_path(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/agent/query", json={"query": "cargo", "mode": "known", "limit": 5})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "known"
    assert data["query"] == "cargo"
    assert "answer" in data
    assert "hits" in data
    assert "freshness" in data
    assert data["limit"] == 5
    assert data["truncated"] is False


def test_agent_query_invalid_mode_returns_400(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/agent/query", json={"query": "cargo", "mode": "bogus"})
    assert resp.status_code == 400
    assert "unknown mode" in resp.json()["error"]


def test_agent_query_missing_query_returns_400(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/agent/query", json={"mode": "known"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "query is required"


def _seed_memory_document(conn, tmp_path):
    from hippo_brain.auto_memory import ingest_memory_file, write_memory_knowledge_node
    from hippo_brain.models import EnrichmentResult

    path = tmp_path / "MEMORY.md"
    path.write_text("# HTTP\n\nmemory contract test\n")
    ingested = ingest_memory_file(conn, path, repository="hippo", now_ms=1000)
    result = EnrichmentResult(
        summary="memory contract test",
        intent="memory",
        outcome="success",
        tags=["memory"],
        embed_text="memory contract test",
    )
    write_memory_knowledge_node(conn, result, ingested.revision_id, "mock-model", now_ms=1000)
    return ingested


def test_memory_query_happy_path(tmp_db, tmp_path):
    conn, db_path = tmp_db
    _seed_memory_document(conn, tmp_path)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post(
        "/memory/query",
        json={"query": "contract", "repository": "hippo", "limit": 5},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["view"] == "current"
    assert data["results"]
    assert "source_path" not in data["results"][0]


def test_memory_query_invalid_limit_returns_400(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/memory/query", json={"limit": 0})
    assert resp.status_code == 400
    assert "limit must be greater than 0" in resp.json()["error"]


def test_memory_history_requires_identity(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/memory/history", json={})
    assert resp.status_code == 400
    assert "document_uuid or repository+logical_path is required" in resp.json()["error"]


def test_memory_history_matches_cli_shape(tmp_db, tmp_path):
    conn, db_path = tmp_db
    _seed_memory_document(conn, tmp_path)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post(
        "/memory/history",
        json={
            "repository": "hippo",
            "logical_path": "MEMORY.md",
            "limit": 10,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["view"] == "history"
    assert data["results"][0]["revision_number"] == 1


def test_query_empty_text_returns_400(tmp_db):
    conn, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": ""})
    assert resp.status_code == 400
    data = resp.json()
    assert data["error"] == "text is required"


def test_query_missing_text_returns_400(tmp_db):
    conn, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={})
    assert resp.status_code == 400
    data = resp.json()
    assert data["error"] == "text is required"


def test_query_limit_above_max_returns_400(tmp_db):
    from hippo_brain.server import MAX_QUERY_LIMIT

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post(
        "/query", json={"text": "anything", "limit": MAX_QUERY_LIMIT + 1, "mode": "lexical"}
    )
    assert resp.status_code == 400
    assert str(MAX_QUERY_LIMIT) in resp.json()["error"]


def test_query_limit_at_max_is_accepted(tmp_db):
    from hippo_brain.server import MAX_QUERY_LIMIT

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post(
        "/query", json={"text": "anything", "limit": MAX_QUERY_LIMIT, "mode": "lexical"}
    )
    assert resp.status_code == 200, resp.text


def test_ask_limit_validates_integer_and_range(tmp_db):
    from hippo_brain.server import MAX_QUERY_LIMIT

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    bad_inputs = [
        ({"question": "hi", "limit": "not-a-number"}, "must be an integer"),
        ({"question": "hi", "limit": 0}, "greater than 0"),
        ({"question": "hi", "limit": -5}, "greater than 0"),
        ({"question": "hi", "limit": MAX_QUERY_LIMIT + 1}, str(MAX_QUERY_LIMIT)),
    ]
    for body, expected_substring in bad_inputs:
        resp = client.post("/ask", json=body)
        assert resp.status_code == 400, f"input {body} should 400, got {resp.status_code}"
        assert expected_substring in resp.json()["error"], (
            f"input {body} error '{resp.json()['error']}' missing '{expected_substring}'"
        )


def test_ask_max_tokens_validates_integer_and_range(tmp_db):
    from hippo_brain.server import MAX_ANSWER_TOKENS_CEILING

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    bad_inputs = [
        ({"question": "hi", "max_tokens": "not-a-number"}, "must be an integer"),
        ({"question": "hi", "max_tokens": 0}, "greater than 0"),
        ({"question": "hi", "max_tokens": -5}, "greater than 0"),
        (
            {"question": "hi", "max_tokens": MAX_ANSWER_TOKENS_CEILING + 1},
            str(MAX_ANSWER_TOKENS_CEILING),
        ),
    ]
    for body, expected_substring in bad_inputs:
        resp = client.post("/ask", json=body)
        assert resp.status_code == 400, f"input {body} should 400, got {resp.status_code}"
        assert expected_substring in resp.json()["error"], (
            f"input {body} error '{resp.json()['error']}' missing '{expected_substring}'"
        )


def test_list_endpoints_reject_oversized_limit(tmp_db):
    from hippo_brain.server import MAX_LIST_LIMIT

    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    too_big = MAX_LIST_LIMIT + 1
    for path in ("/knowledge", "/events", "/sessions"):
        resp = client.get(path, params={"limit": too_big})
        assert resp.status_code == 400, f"{path} should reject limit={too_big}"
        assert str(MAX_LIST_LIMIT) in resp.json()["error"]


def test_list_endpoints_reject_negative_offset(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    for path in ("/knowledge", "/events", "/sessions"):
        resp = client.get(path, params={"offset": -1})
        assert resp.status_code == 400, f"{path} should reject offset=-1"
        assert "offset" in resp.json()["error"]


def test_brain_server_default_db_path():
    from pathlib import Path

    server = BrainServer()
    expected = str(Path.home() / ".local" / "share" / "hippo" / "hippo.db")
    assert server.db_path == expected


@pytest.mark.parametrize(
    "authority", ["127.0.0.1:9175", "localhost:9175", "[::1]:9175", "localhost"]
)
def test_local_http_accepts_cli_and_same_origin(tmp_db, authority):
    _, db_path = tmp_db
    client = TestClient(
        create_app(db_path=str(db_path)),
        base_url="http://127.0.0.1:9175",
        headers={"Host": authority},
    )
    assert client.get("/openapi.json").status_code == 200
    assert (
        client.post("/control/pause", headers={"Origin": f"http://{authority}"}).status_code == 200
    )
    assert client.post("/control/resume").status_code == 200


@pytest.mark.parametrize(
    "headers, status",
    [
        ([("Host", "attacker.example")], 400),
        ([("Host", "127.0.0.1.attacker.example")], 400),
        ([("Host", "127.0.0.1:0")], 400),
        ([("Host", "127.0.0.1:65536")], 400),
        ([("Host", "localhost:")], 400),
        ([("Host", "[::1")], 400),
        ([("Host", "127.0.0.1:9175"), ("Host", "attacker.example")], 400),
        ([("Origin", "https://attacker.example")], 403),
        ([("Origin", "null")], 403),
        ([("Origin", "http://localhost:9175")], 403),
        ([("Origin", "http://127.0.0.1:9999")], 403),
        ([("Origin", "https://127.0.0.1:9175")], 403),
        ([("Origin", "http://127.0.0.1:9175/")], 403),
        ([("Origin", "http://127.0.0.1:9175@attacker.example")], 403),
        ([("Origin", "http://[::1")], 403),
        ([("Origin", "http://127.0.0.1:9175 http://attacker.example")], 403),
        ([("Origin", "http://127.0.0.1:9175"), ("Origin", "http://127.0.0.1:9175")], 403),
    ],
)
def test_local_http_rejects_foreign_and_malformed_browser_requests(tmp_db, headers, status):
    _, db_path = tmp_db
    with patch.object(BrainServer, "control_pause", new_callable=AsyncMock) as pause:
        client = TestClient(create_app(db_path=str(db_path)), base_url="http://127.0.0.1:9175")
        response = client.post(
            "/control/pause",
            headers=[*headers, ("Content-Type", "application/x-www-form-urlencoded")],
        )
        assert response.status_code == status
        pause.assert_not_called()
    assert client.get("/knowledge", headers=headers).status_code == status


async def test_local_http_requires_host(tmp_db):
    import httpx

    _, db_path = tmp_db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(db_path=str(db_path))),
        base_url="http://127.0.0.1:9175",
    ) as client:
        request = client.build_request("GET", "/openapi.json")
        del request.headers["host"]
        assert (await client.send(request)).status_code == 400


def test_query_semantic_fallback_to_lexical(tmp_db):
    conn, db_path = tmp_db
    _seed_events(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.post("/query", json={"text": "cargo"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "lexical"
    assert "warning" in data
    assert len(data["events"]) == 1


def test_query_returns_500_on_db_error(tmp_db):
    _, db_path = tmp_db
    server = _make_server(str(db_path))

    server.db_path = "/nonexistent/path/to/db.db"

    from starlette.applications import Starlette

    app = Starlette(routes=server.get_routes())
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.post("/query", json={"text": "hello", "mode": "lexical"})
    assert resp.status_code == 500
    data = resp.json()
    assert "error" in data


async def test_enrichment_loop_handles_chat_failure(tmp_db):
    conn, db_path = tmp_db
    old_ms = int(time.time() * 1000) - 300_000

    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (old_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
        "cwd, hostname, shell) VALUES (1, 1, ?, 'bad cmd', 1, 100, '/proj', 'laptop', 'zsh')",
        (old_ms,),
    )
    conn.execute("INSERT INTO enrichment_queue (event_id, max_retries) VALUES (1, 3)")
    conn.commit()

    server = _make_server(str(db_path))
    server.poll_interval_secs = 0
    server.session_stale_secs = 120

    server.client.chat = AsyncMock(side_effect=RuntimeError("model offline"))

    ok = PreflightDecision(proceed=True, reason="ok", loaded_models=["test-model"])
    with patch("hippo_brain.server.preflight_inference", new_callable=AsyncMock, return_value=ok):
        task = asyncio.create_task(server._enrichment_loop())
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    row = conn.execute(
        "SELECT status, retry_count, error_message FROM enrichment_queue WHERE event_id = 1"
    ).fetchone()
    assert row[0] in ("pending", "failed")
    assert row[1] >= 1
    assert "model offline" in row[2]


async def test_enrichment_loop_retries_after_preflight_error(tmp_db, monkeypatch):
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    server.poll_interval_secs = 0
    retried = asyncio.Event()

    async def preflight(*args, **kwargs):
        if server.last_error is None:
            raise RuntimeError("preflight failed")
        retried.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("hippo_brain.server.preflight_inference", preflight)
    task = asyncio.create_task(server._enrichment_loop())
    try:
        await asyncio.wait_for(retried.wait(), timeout=2)
        assert server.last_error == "preflight failed"
        assert server.last_error_at_ms is not None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.close()


async def test_enrichment_loop_yields_to_arriving_query(tmp_db):
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    server.poll_interval_secs = 30

    preflight_calls = 0

    async def fake_preflight(*args, **kwargs):
        nonlocal preflight_calls
        preflight_calls += 1
        return PreflightDecision(proceed=False, reason="no_models", loaded_models=[])

    with patch("hippo_brain.server.preflight_inference", side_effect=fake_preflight):
        task = asyncio.create_task(server._enrichment_loop())
        try:
            await asyncio.sleep(0.1)
            assert preflight_calls == 0, "loop should still be sleeping on its first iteration"

            server._query_inflight += 1
            server._query_arrived.set()

            await asyncio.sleep(0.3)
            assert preflight_calls == 0, "preflight must not run while a query is in flight"

            server._query_inflight = max(0, server._query_inflight - 1)
            if server._query_inflight == 0:
                server._query_arrived.clear()

            await asyncio.sleep(0.3)
            assert preflight_calls == 1, (
                "loop must proceed to preflight exactly once after the query drains"
            )

            await asyncio.sleep(0.3)
            assert preflight_calls == 1, "no more preflight while wait_for sleeps"
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_brain_server_rejects_wrong_schema_version(tmp_path):
    import sqlite3

    db_path = tmp_path / "bad_version.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 99")
    conn.close()

    server = _make_server(str(db_path))
    try:
        server._get_conn()
        raise AssertionError("Expected RuntimeError was not raised")
    except RuntimeError as e:
        assert "schema version mismatch" in str(e).lower()


def test_brain_server_rejects_v11_db(tmp_path):
    import sqlite3

    db_path = tmp_path / "v11.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA user_version = 11")
    conn.close()

    server = _make_server(str(db_path))
    try:
        server._get_conn()
        raise AssertionError("Expected RuntimeError was not raised")
    except RuntimeError as e:
        assert "schema version mismatch" in str(e).lower()


def _server_with_preferred(tmp_db, preferred: str) -> BrainServer:
    _, db_path = tmp_db
    server = _make_server(str(db_path))
    server._preferred_model = preferred
    server.enrichment_model = preferred
    return server


def test_resolve_model_preferred_available(tmp_db):
    server = _server_with_preferred(tmp_db, "qwen3.5-35b-a3b")
    result = server._pick_enrichment_model(["qwen3.5-35b-a3b", "text-embedding-nomic"])
    assert result is True
    assert server.enrichment_model == "qwen3.5-35b-a3b"


def test_resolve_model_restores_preferred(tmp_db):
    server = _server_with_preferred(tmp_db, "qwen3.5-35b-a3b")
    assert server._pick_enrichment_model(["gemma-4-26b", "text-embedding-nomic"]) is True
    assert server.enrichment_model == "gemma-4-26b"

    result = server._pick_enrichment_model(
        ["qwen3.5-35b-a3b", "gemma-4-26b", "text-embedding-nomic"]
    )
    assert result is True
    assert server.enrichment_model == "qwen3.5-35b-a3b"


def test_resolve_model_no_chat_models(tmp_db):
    server = _server_with_preferred(tmp_db, "qwen3.5-35b-a3b")
    result = server._pick_enrichment_model(
        ["text-embedding-nomic", "nomic-embed-v2", "modernbert-base"]
    )
    assert result is False


def test_resolve_model_empty_preferred_uses_first(tmp_db):
    server = _server_with_preferred(tmp_db, "")
    result = server._pick_enrichment_model(["llama-3-8b", "text-embedding-nomic"])
    assert result is True
    assert server.enrichment_model == "llama-3-8b"


def test_resolve_model_empty_model_list(tmp_db):
    server = _server_with_preferred(tmp_db, "qwen3.5-35b-a3b")
    result = server._pick_enrichment_model([])
    assert result is False


def test_health_exposes_enrichment_model(tmp_db):
    _, db_path = tmp_db
    app = create_app(
        db_path=str(db_path),
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="my-model",
        poll_interval_secs=9999,
        enrichment_batch_size=5,
    )
    with TestClient(app, base_url="http://127.0.0.1:9175") as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enrichment_model"] == "my-model"
        assert data["enrichment_model_preferred"] == "my-model"
        assert data["status"] == "ok"
        assert data["enrichment_running"] is True


def _seed_knowledge_nodes_for_list(conn):
    import json

    now_ms = int(time.time() * 1000)
    nodes = [
        {
            "id": 1,
            "uuid": "uuid-1",
            "content": json.dumps({"summary": "First node", "key": "value1"}),
            "embed_text": "first node embed text",
            "node_type": "observation",
            "outcome": "success",
            "tags": json.dumps(["rust", "testing"]),
            "created": now_ms,
        },
        {
            "id": 2,
            "uuid": "uuid-2",
            "content": json.dumps({"summary": "Second node", "key": "value2"}),
            "embed_text": "second node embed text",
            "node_type": "concept",
            "outcome": "success",
            "tags": json.dumps(["python"]),
            "created": now_ms + 1000,
        },
        {
            "id": 3,
            "uuid": "uuid-3",
            "content": json.dumps({"summary": "Third node", "key": "value3"}),
            "embed_text": "third node embed text",
            "node_type": "observation",
            "outcome": "failure",
            "tags": json.dumps(["debug"]),
            "created": now_ms + 2000,
        },
    ]
    for node in nodes:
        conn.execute(
            "INSERT INTO knowledge_nodes (id, uuid, content, embed_text, node_type, outcome, tags, "
            "enrichment_model, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'model', ?, ?)",
            (
                node["id"],
                node["uuid"],
                node["content"],
                node["embed_text"],
                node["node_type"],
                node["outcome"],
                node["tags"],
                node["created"],
                node["created"],
            ),
        )
    conn.commit()


def test_knowledge_list_default(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    assert len(data["nodes"]) == 3
    node = data["nodes"][0]
    assert "id" in node
    assert "uuid" in node
    assert "content" in node
    assert "node_type" in node
    assert "outcome" in node
    assert "tags" in node
    assert "created_at" in node


def test_knowledge_list_pagination(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge?limit=2&offset=1")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["nodes"]) == 2
    assert data["total"] == 3
    assert data["nodes"][0]["uuid"] == "uuid-2"


def test_knowledge_list_filter_by_node_type(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge?node_type=observation")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    for node in data["nodes"]:
        assert node["node_type"] == "observation"


def test_knowledge_list_invalid_params_returns_400(tmp_db):
    conn, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge?limit=abc")
    assert resp.status_code == 400
    assert "error" in resp.json()


def test_get_knowledge_returns_full_details(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes_for_list(conn)
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO entities (id, type, name, canonical, first_seen, last_seen, created_at) "
        "VALUES (1, 'tool', 'swift', 'swift', ?, ?, ?)",
        (now_ms, now_ms, now_ms),
    )
    conn.execute("INSERT INTO knowledge_node_entities (knowledge_node_id, entity_id) VALUES (1, 1)")
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) VALUES (99, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, cwd, hostname, shell) "
        "VALUES (77, 99, ?, 'swift test', 0, 350, '/projects/hippo', 'laptop', 'zsh')",
        (now_ms,),
    )
    conn.execute("INSERT INTO knowledge_node_events (knowledge_node_id, event_id) VALUES (1, 77)")
    conn.commit()
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge/1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == 1
    assert data["uuid"] == "uuid-1"
    assert "First node" in data["content"]
    assert data["embed_text"] == "first node embed text"
    assert data["node_type"] == "observation"
    assert data["outcome"] == "success"
    assert data["tags"] == ["rust", "testing"]
    assert "created_at" in data
    assert data["related_entities"] == [{"id": 1, "name": "swift", "type": "tool"}]
    assert data["related_events"] == [{"id": 77, "command": "swift test"}]


def test_get_knowledge_returns_404_for_missing_node(tmp_db):
    conn, db_path = tmp_db
    _seed_knowledge_nodes_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/knowledge/999")
    assert resp.status_code == 404
    assert "error" in resp.json()


def _seed_events_for_list(conn):
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (1, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    conn.execute(
        "INSERT INTO sessions (id, start_time, shell, hostname, username) "
        "VALUES (2, ?, 'zsh', 'laptop', 'user')",
        (now_ms,),
    )
    events = [
        (1, 1, now_ms, "cargo test -p hippo-core", 0, 3000, "/projects/hippo", "main"),
        (2, 1, now_ms + 1, "npm run build", 0, 5000, "/projects/webapp", "main"),
        (3, 2, now_ms + 2, "git status", 0, 100, "/projects/hippo", "feature-branch"),
        (4, 2, now_ms + 3, "make lint", 1, 2000, "/projects/hippo", "feature-branch"),
    ]
    for eid, sid, ts, cmd, exit_code, dur, cwd, branch in events:
        conn.execute(
            "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
            "cwd, hostname, shell, git_branch) VALUES (?, ?, ?, ?, ?, ?, ?, 'laptop', 'zsh', ?)",
            (eid, sid, ts, cmd, exit_code, dur, cwd, branch),
        )
    conn.commit()


def test_events_list_default(tmp_db):
    conn, db_path = tmp_db
    _seed_events_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 4
    assert len(data["events"]) == 4
    event = data["events"][0]
    assert "id" in event
    assert "session_id" in event
    assert "timestamp" in event
    assert "command" in event
    assert "exit_code" in event
    assert "duration_ms" in event
    assert "cwd" in event
    assert "git_branch" in event


def test_events_list_pagination(tmp_db):
    conn, db_path = tmp_db
    _seed_events_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events?limit=2&offset=1")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["events"]) == 2
    assert data["total"] == 4


def test_events_list_filter_by_session_id(tmp_db):
    conn, db_path = tmp_db
    _seed_events_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events?session_id=1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    for event in data["events"]:
        assert event["session_id"] == 1


def test_events_list_filter_by_project(tmp_db):
    conn, db_path = tmp_db
    _seed_events_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events?project=webapp")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["events"][0]["command"] == "npm run build"


def test_events_list_invalid_params_returns_400(tmp_db):
    conn, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events?limit=abc")
    assert resp.status_code == 400
    assert "error" in resp.json()


def test_events_list_invalid_session_id_returns_400(tmp_db):
    _, db_path = tmp_db
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/events?session_id=notanint")
    assert resp.status_code == 400
    assert "error" in resp.json()


def _seed_sessions_for_list(conn):
    now_ms = int(time.time() * 1000)
    sessions = [
        (1, now_ms - 10000, "zsh", "laptop", "user"),
        (2, now_ms - 5000, "bash", "desktop", "user"),
        (3, now_ms, "zsh", "laptop", "user"),
    ]
    for sid, start, shell, host, user in sessions:
        conn.execute(
            "INSERT INTO sessions (id, start_time, shell, hostname, username) VALUES (?, ?, ?, ?, ?)",
            (sid, start, shell, host, user),
        )
    events = [
        (1, 1, now_ms - 10000, "cargo test", 0, 1000, "/projects/hippo"),
        (2, 1, now_ms - 9000, "cargo build", 0, 2000, "/projects/hippo"),
        (3, 2, now_ms - 5000, "make", 0, 500, "/projects/make"),
        (4, 3, now_ms, "ls", 0, 10, "/home"),
    ]
    for eid, sid, ts, cmd, exit_code, dur, cwd in events:
        conn.execute(
            "INSERT INTO events (id, session_id, timestamp, command, exit_code, duration_ms, "
            "cwd, hostname, shell) VALUES (?, ?, ?, ?, ?, ?, ?, 'laptop', 'zsh')",
            (eid, sid, ts, cmd, exit_code, dur, cwd),
        )
    conn.commit()


def test_sessions_list_default(tmp_db):
    conn, db_path = tmp_db
    _seed_sessions_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/sessions")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    assert len(data["sessions"]) == 3
    session = data["sessions"][0]
    assert "id" in session
    assert "start_time" in session
    assert "hostname" in session
    assert "shell" in session
    assert {s["id"]: s["event_count"] for s in data["sessions"]} == {1: 2, 2: 1, 3: 1}


def test_sessions_list_pagination(tmp_db):
    conn, db_path = tmp_db
    _seed_sessions_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/sessions?limit=2&offset=1")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["sessions"]) == 2
    assert data["total"] == 3


def test_sessions_list_filter_by_since_ms(tmp_db):
    conn, db_path = tmp_db
    _seed_sessions_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    now_ms = int(time.time() * 1000)
    resp = client.get(f"/sessions?since_ms={now_ms - 15000}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    for session in data["sessions"]:
        assert session["start_time"] > now_ms - 15000


def test_sessions_list_invalid_params_returns_400(tmp_db):
    conn, db_path = tmp_db
    _seed_sessions_for_list(conn)
    app = _make_app(str(db_path))
    client = TestClient(app)

    resp = client.get("/sessions?limit=abc")
    assert resp.status_code == 400
    assert "error" in resp.json()


def _read_brain_preflight_row(conn):
    row = conn.execute(
        "SELECT last_event_ts, last_success_ts, last_error_ts, last_error_msg, "
        "consecutive_failures FROM source_health WHERE source = 'brain-preflight'"
    ).fetchone()
    return row


def test_record_preflight_success_resets_failures(tmp_db):
    conn, db_path = tmp_db
    conn.execute(
        "UPDATE source_health SET consecutive_failures = 5, last_error_msg = 'old' "
        "WHERE source = 'brain-preflight'"
    )
    conn.commit()

    server = _make_server(str(db_path))
    server._record_preflight_to_source_health(
        PreflightDecision(proceed=True, reason="ok", loaded_models=["m"])
    )

    import sqlite3 as _sqlite3

    check = _sqlite3.connect(str(db_path))
    row = _read_brain_preflight_row(check)
    check.close()

    assert row is not None
    last_event_ts, last_success_ts, _, last_error_msg, consecutive_failures = row
    assert last_event_ts is not None
    assert last_success_ts == last_event_ts
    assert last_error_msg is None
    assert consecutive_failures == 0


def test_record_preflight_failure_increments_failures(tmp_db):
    _, db_path = tmp_db
    server = _make_server(str(db_path))

    server._record_preflight_to_source_health(
        PreflightDecision(
            proceed=False, reason="unreachable", loaded_models=[], error="conn refused"
        )
    )
    server._record_preflight_to_source_health(
        PreflightDecision(
            proceed=False, reason="unreachable", loaded_models=[], error="conn refused"
        )
    )

    import sqlite3 as _sqlite3

    check = _sqlite3.connect(str(db_path))
    row = _read_brain_preflight_row(check)
    check.close()

    _, _, last_error_ts, last_error_msg, consecutive_failures = row
    assert last_error_ts is not None
    assert last_error_msg == "conn refused"
    assert consecutive_failures == 2


def test_record_preflight_upsert_when_row_missing(tmp_db):
    conn, db_path = tmp_db
    conn.execute("DELETE FROM source_health WHERE source = 'brain-preflight'")
    conn.commit()

    server = _make_server(str(db_path))
    server._record_preflight_to_source_health(
        PreflightDecision(proceed=False, reason="no_models", loaded_models=[])
    )

    import sqlite3 as _sqlite3

    check = _sqlite3.connect(str(db_path))
    row = _read_brain_preflight_row(check)
    check.close()

    assert row is not None, "upsert must insert when no prior row exists"
    _, _, last_error_ts, last_error_msg, consecutive_failures = row
    assert last_error_ts is not None
    assert last_error_msg == "no_models"
    assert consecutive_failures == 1


def test_record_preflight_swallows_missing_table(tmp_db):
    conn, db_path = tmp_db
    conn.execute("DROP TABLE source_health")
    conn.commit()

    server = _make_server(str(db_path))
    server._record_preflight_to_source_health(
        PreflightDecision(proceed=True, reason="ok", loaded_models=["m"])
    )
