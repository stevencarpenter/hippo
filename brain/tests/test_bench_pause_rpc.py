from __future__ import annotations

from unittest.mock import patch

from starlette.applications import Starlette
from starlette.testclient import TestClient

from hippo_brain.bench.pause_rpc import PauseRpcClient
from hippo_brain.server import BrainServer


def _make_app(db_path: str) -> Starlette:
    server = BrainServer(
        db_path=db_path,
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=60,
        enrichment_batch_size=5,
    )
    return Starlette(routes=server.get_routes())


def test_pause_returns_200_with_paused_at(tmp_db):
    _, db_path = tmp_db
    client = TestClient(_make_app(str(db_path)))

    resp = client.post("/control/pause")
    assert resp.status_code == 200
    data = resp.json()
    assert "paused_at" in data
    assert isinstance(data["paused_at"], str)
    import datetime as _dt

    parsed = _dt.datetime.fromisoformat(data["paused_at"])
    assert parsed.tzinfo is not None
    assert data["in_flight_finished"] is True
    assert data["enrichment_active"] is False
    assert data["query_inflight"] == 0


def test_pause_in_flight_finished_false_when_enrichment_active(tmp_db):
    _, db_path = tmp_db
    server = BrainServer(
        db_path=str(db_path),
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=60,
        enrichment_batch_size=5,
    )
    server._enrichment_active = True
    client = TestClient(Starlette(routes=server.get_routes()))

    data = client.post("/control/pause").json()
    assert data["enrichment_active"] is True
    assert data["in_flight_finished"] is False


def test_resume_sets_resume_event(tmp_db):
    _, db_path = tmp_db
    server = BrainServer(
        db_path=str(db_path),
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=60,
        enrichment_batch_size=5,
    )
    client = TestClient(Starlette(routes=server.get_routes()))

    client.post("/control/pause")
    assert not server._resume_event.is_set()
    client.post("/control/resume")
    assert server._resume_event.is_set()


def test_pause_idempotent(tmp_db):
    _, db_path = tmp_db
    client = TestClient(_make_app(str(db_path)))

    first = client.post("/control/pause").json()
    second = client.post("/control/pause").json()
    assert first["paused_at"] == second["paused_at"]


def test_resume_returns_200_with_resumed_at(tmp_db):
    _, db_path = tmp_db
    client = TestClient(_make_app(str(db_path)))

    client.post("/control/pause")
    resp = client.post("/control/resume")
    assert resp.status_code == 200
    data = resp.json()
    assert "resumed_at" in data
    assert isinstance(data["resumed_at"], str)
    import datetime as _dt

    parsed = _dt.datetime.fromisoformat(data["resumed_at"])
    assert parsed.tzinfo is not None


def test_resume_idempotent(tmp_db):
    _, db_path = tmp_db
    client = TestClient(_make_app(str(db_path)))

    resp = client.post("/control/resume")
    assert resp.status_code == 200
    assert "resumed_at" in resp.json()


def test_health_reflects_paused_state(tmp_db):
    _, db_path = tmp_db
    client = TestClient(_make_app(str(db_path)))

    pre = client.get("/health").json()
    assert pre["paused"] is False
    assert pre["paused_at"] is None

    client.post("/control/pause")
    post = client.get("/health").json()
    assert post["paused"] is True
    assert isinstance(post["paused_at"], str)
    client.post("/control/resume")
    resumed = client.get("/health").json()
    assert resumed["paused"] is False
    assert resumed["paused_at"] is None


def test_skip_flag_no_http_calls():
    rpc = PauseRpcClient(base_url="http://x", skip=True)

    with (
        patch("hippo_brain.bench.pause_rpc.httpx.post") as mock_post,
        patch("hippo_brain.bench.pause_rpc.httpx.get") as mock_get,
    ):
        assert rpc.pause() is None
        assert rpc.resume() is None
        assert rpc.probe_health() is None
        mock_post.assert_not_called()
        mock_get.assert_not_called()


async def test_enrichment_active_cleared_on_cancellation(tmp_db):
    import asyncio

    _, db_path = tmp_db
    server = BrainServer(
        db_path=str(db_path),
        inference_base_url="http://localhost:1234/v1",
        enrichment_model="test-model",
        poll_interval_secs=0.01,
        enrichment_batch_size=5,
    )

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(60)

    with patch("hippo_brain.server.preflight_inference", side_effect=_hang):
        task = asyncio.create_task(server._enrichment_loop())
        try:
            for _ in range(100):
                if server._enrichment_active:
                    break
                await asyncio.sleep(0.01)
            assert server._enrichment_active, (
                "loop never reached preflight — patch target or fixture wrong"
            )

            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    assert server._enrichment_active is False, (
        "Post-review I-2: _enrichment_loop's finally (server.py:949-950) must "
        "clear _enrichment_active on CancelledError — the pause-quiescence "
        "contract depends on it"
    )
