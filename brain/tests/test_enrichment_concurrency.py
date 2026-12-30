"""Enrichment modes: one concurrency limit for every queue, resting, and refilling."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from hippo_brain.claude_sessions import (
    SessionSegment,
    claim_pending_claude_segments,
    insert_segment,
)
from hippo_brain.enrichment_modes import CATCH_UP, EVERYDAY, EnrichmentProfile, load_profiles
from hippo_brain.enrichment_sources import ENRICHMENT_SOURCES, renew_claims
from hippo_brain.server import BrainServer
from hippo_brain.watchdog import PreflightDecision


class _TrackingClient:
    """Record how many chat calls overlap; fail prompts that contain ``fail_on``."""

    def __init__(self, fail_on: str | None = None):
        self.fail_on = fail_on
        self.active = 0
        self.peak = 0

    async def chat(self, messages, model="", **_kwargs):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            for _ in range(5):
                await asyncio.sleep(0)
            prompt = messages[1]["content"]
            if self.fail_on and self.fail_on in prompt:
                raise RuntimeError("inference failed")
            return json.dumps(
                {
                    "summary": prompt,
                    "intent": "testing",
                    "outcome": "success",
                    "entities": {},
                    "tags": ["test"],
                    "embed_text": prompt,
                }
            )
        finally:
            self.active -= 1


def _server(db_path, client, concurrency):
    server = BrainServer(
        db_path=str(db_path),
        enrichment_model="m",
        poll_interval_secs=0,
        enrichment_profiles={
            EVERYDAY: EnrichmentProfile(concurrency=concurrency),
            CATCH_UP: EnrichmentProfile(concurrency=concurrency, continuous=True),
        },
    )
    server.client = client
    return server


def _insert_segments(conn, count):
    for i in range(count):
        insert_segment(
            conn,
            SessionSegment(
                session_id=f"s{i}",
                project_dir="proj",
                cwd="/proj",
                git_branch=None,
                segment_index=0,
                start_time=1000 + i,
                end_time=2000 + i,
                user_prompts=[f"unique prompt {i}"],
                message_count=3,
                source_file="/tmp/test.jsonl",
            ),
        )


def _claim_segments(conn, count):
    _insert_segments(conn, count)
    return claim_pending_claude_segments(conn, "test")


def _statuses(conn):
    return dict(
        conn.execute("SELECT status, COUNT(*) FROM agentic_enrichment_queue GROUP BY status")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "expected_peak"), [(3, 3), (1, 1)])
async def test_segments_run_in_parallel_up_to_the_limit(tmp_db, configured, expected_peak):
    conn, db_path = tmp_db
    batches = _claim_segments(conn, 8)
    client = _TrackingClient()

    await _server(db_path, client, configured)._enrich_claude_batches(batches)

    assert client.peak == expected_peak
    assert _statuses(conn) == {"done": 8}
    assert conn.execute("SELECT COUNT(*) FROM knowledge_nodes").fetchone()[0] == 8


@pytest.mark.asyncio
async def test_limit_is_shared_across_sources(tmp_db):
    _, db_path = tmp_db
    server = _server(db_path, _TrackingClient(), 2)
    active = peak = 0

    async def item(_):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    await asyncio.gather(*(server._enrich_bounded(item, range(5)) for _ in range(3)))

    assert peak == 2


@pytest.mark.asyncio
async def test_failed_segment_does_not_affect_the_others(tmp_db):
    conn, db_path = tmp_db
    batches = _claim_segments(conn, 5)

    await _server(db_path, _TrackingClient(fail_on="unique prompt 2"), 4)._enrich_claude_batches(
        batches
    )

    assert _statuses(conn) == {"done": 4, "pending": 1}
    assert conn.execute(
        "SELECT retry_count, error_message FROM agentic_enrichment_queue WHERE status = 'pending'"
    ).fetchone() == (1, "inference failed")


@pytest.mark.asyncio
async def test_error_is_raised_after_every_item_ran(tmp_db):
    _, db_path = tmp_db
    server = _server(db_path, _TrackingClient(), 2)
    ran = []

    async def item(n):
        ran.append(n)
        if n == 0:
            raise RuntimeError("write failed")

    with pytest.raises(RuntimeError, match="write failed"):
        await server._enrich_bounded(item, range(4))

    assert ran == [0, 1, 2, 3]


def _set_mode(db_path, mode):
    (db_path.parent / "enrichment-state.json").write_text(
        json.dumps({"paused": False, "changed_at_ms": 1, "mode": mode})
    )


async def _run_loop_until(server, done):
    ok = PreflightDecision(proceed=True, reason="ok", loaded_models=["m"])
    with patch("hippo_brain.server.preflight_inference", AsyncMock(return_value=ok)):
        task = asyncio.create_task(server._enrichment_loop())
        try:
            async with asyncio.timeout(10):
                while not done():
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_catch_up_refills_a_slot_while_a_slow_item_runs(tmp_db):
    conn, db_path = tmp_db
    _insert_segments(conn, 8)
    _set_mode(db_path, CATCH_UP)
    client = _TrackingClient()
    release = asyncio.Event()
    fast_chat = client.chat

    async def chat(messages, **kwargs):
        if "unique prompt 0" in messages[1]["content"]:
            await release.wait()
        return await fast_chat(messages, **kwargs)

    client.chat = chat
    server = _server(db_path, client, 2)

    await _run_loop_until(server, lambda: _statuses(conn).get("done") == 7)

    assert _statuses(conn) == {"done": 7, "processing": 1}
    assert server._enrichment_active is False
    assert not server._enrichment_cycles


@pytest.mark.asyncio
async def test_catch_up_claims_one_row_ahead_when_every_slot_is_busy(tmp_db):
    conn, db_path = tmp_db
    _insert_segments(conn, 8)
    _set_mode(db_path, CATCH_UP)
    client = _TrackingClient()

    async def chat(messages, **kwargs):
        await asyncio.Event().wait()

    client.chat = chat
    claimed = []
    server = _server(db_path, client, 2)

    def settled():
        claimed.append(_statuses(conn).get("processing", 0))
        return len(claimed) > 30

    await _run_loop_until(server, settled)

    assert max(claimed) == 3


@pytest.mark.asyncio
async def test_everyday_rests_only_while_the_backlog_is_small(tmp_db, monkeypatch):
    conn, db_path = tmp_db
    _insert_segments(conn, 3)
    server = _server(db_path, _TrackingClient(), 1)
    slept = []

    async def sleep(secs):
        slept.append(secs)
        raise asyncio.CancelledError

    monkeypatch.setattr("hippo_brain.server.asyncio.sleep", sleep)

    def profile(**kwargs):
        server.enrichment_profiles = {EVERYDAY: EnrichmentProfile(concurrency=1, **kwargs)}

    profile(rest_ratio=2.0, rest_max_pending=2)
    await server._rest(10)
    profile(rest_ratio=0.0)
    await server._rest(10)
    assert slept == []

    profile(rest_ratio=2.0, rest_max_pending=3)
    server.poll_interval_secs = 60
    with pytest.raises(asyncio.CancelledError):
        await server._rest(10)
    assert slept == [pytest.approx(20, abs=0.5)]


@pytest.mark.asyncio
async def test_rest_ends_when_the_backlog_grows(tmp_db):
    conn, db_path = tmp_db
    server = _server(db_path, _TrackingClient(), 1)
    server.enrichment_profiles = {
        EVERYDAY: EnrichmentProfile(concurrency=1, rest_ratio=1.0, rest_max_pending=2)
    }
    _set_mode(db_path, EVERYDAY)
    rest = asyncio.create_task(server._rest(60))
    await asyncio.sleep(0.05)
    assert not rest.done()
    _insert_segments(conn, 3)
    async with asyncio.timeout(5):
        await rest


@pytest.mark.asyncio
async def test_item_slower_than_the_lock_timeout_is_not_claimed_again(tmp_db):
    conn, db_path = tmp_db
    _insert_segments(conn, 1)
    prompts = []

    class Client:
        async def chat(self, messages, **_kwargs):
            prompts.append(messages[1]["content"])
            await asyncio.Event().wait()

    server = _server(db_path, Client(), 2)
    server.poll_interval_secs = 0.02
    server.lock_timeout_ms = 400
    _set_mode(db_path, CATCH_UP)
    reaper = asyncio.create_task(server._reaper_loop())
    deadline = asyncio.get_running_loop().time() + 1.5
    try:
        await _run_loop_until(server, lambda: asyncio.get_running_loop().time() > deadline)
    finally:
        reaper.cancel()

    assert len(prompts) == 1
    assert conn.execute("SELECT status, retry_count FROM agentic_enrichment_queue").fetchall() == [
        ("processing", 0)
    ]


def test_only_running_claims_are_renewed(tmp_db):
    conn, _ = tmp_db
    _insert_segments(conn, 3)
    batches = claim_pending_claude_segments(conn, "test")
    conn.execute("UPDATE agentic_enrichment_queue SET locked_at = 1")
    conn.execute(
        "UPDATE agentic_enrichment_queue SET status = 'done' WHERE session_id = ?",
        (batches[1][0]["id"],),
    )

    renew_claims(conn, {"claude": batches[:2]}, 99)

    locked = dict(conn.execute("SELECT session_id, locked_at FROM agentic_enrichment_queue"))
    assert [locked[batch[0]["id"]] for batch in batches] == [99, 1, 1]


def test_every_source_names_a_real_queue_column(tmp_db):
    conn, _ = tmp_db
    for source in ENRICHMENT_SOURCES:
        conn.execute(f"SELECT {source.queue_key}, locked_at, status FROM {source.queue_table}")


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_during", ["mode change", "preflight"])
async def test_pause_before_the_claim_stops_the_claim(tmp_db, pause_during):
    conn, db_path = tmp_db
    _insert_segments(conn, 1)
    server = _server(db_path, _TrackingClient(), 1)
    paused = asyncio.Event()

    def pause():
        server._paused = True
        paused.set()

    async def preflight(*_args, **_kwargs):
        if pause_during == "preflight":
            pause()
        return PreflightDecision(proceed=True, reason="ok", loaded_models=["m"])

    async def apply_mode():
        if pause_during == "mode change":
            pause()

    server._apply_enrichment_mode = apply_mode
    with patch("hippo_brain.server.preflight_inference", preflight):
        task = asyncio.create_task(server._enrichment_loop())
        await paused.wait()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert _statuses(conn) == {"pending": 1}


@pytest.mark.asyncio
async def test_node_names_the_model_that_answered(tmp_db):
    conn, db_path = tmp_db
    batches = _claim_segments(conn, 1)
    client = _TrackingClient()
    server = _server(db_path, client, 1)
    fast_chat = client.chat
    asked = []

    async def chat(messages, model="", **kwargs):
        asked.append(model)
        server.enrichment_model = "other"
        return await fast_chat(messages, **kwargs)

    client.chat = chat
    await server._enrich_claude_batches(batches)

    assert asked == ["m"]
    assert conn.execute("SELECT enrichment_model FROM knowledge_nodes").fetchall() == [("m",)]


@pytest.mark.asyncio
async def test_mode_change_waits_for_items_in_flight(tmp_db):
    _, db_path = tmp_db
    server = _server(db_path, _TrackingClient(), 1)
    release = asyncio.Event()
    in_flight = asyncio.create_task(release.wait())
    server._enrichment_cycles[in_flight] = {}
    _set_mode(db_path, CATCH_UP)

    change = asyncio.create_task(server._apply_enrichment_mode())
    await asyncio.sleep(0.01)
    assert server.enrichment_mode == EVERYDAY
    release.set()
    await change
    assert server.enrichment_mode == CATCH_UP


def test_default_profiles_run_twelve_items_without_rests():
    profile = EnrichmentProfile(concurrency=12, continuous=True)
    assert load_profiles({}) == {EVERYDAY: profile, CATCH_UP: profile}


def test_profiles_load_from_config():
    profiles = load_profiles(
        {
            "everyday": {"concurrency": 0, "rest_ratio": 1.5, "rest_max_pending": 40},
            "catch_up": {"concurrency": 12},
        }
    )
    assert profiles == {
        EVERYDAY: EnrichmentProfile(concurrency=1, rest_ratio=1.5, rest_max_pending=40),
        CATCH_UP: EnrichmentProfile(concurrency=12, continuous=True),
    }
