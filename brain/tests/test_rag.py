import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from hippo_brain.rag import (
    _build_rag_prompt,
    _shape_rag_sources,
    ask,
    format_rag_response,
)
from hippo_brain.retrieval import Filters, SearchResult


SAMPLE_HITS = [
    {
        "_distance": 0.08,
        "summary": "Configured Firefox native messaging",
        "embed_text": "Set up NM host manifest for hippo daemon",
        "commands_raw": "cargo build --release && hippo daemon install --force",
        "cwd": "/home/user/projects/hippo",
        "git_branch": "main",
        "captured_at": 1743379200000,
        "outcome": "success",
        "tags": '["firefox", "native-messaging"]',
        "uuid": "uuid-1",
        "key_decisions": "[]",
        "problems_encountered": "[]",
    },
    {
        "_distance": 0.15,
        "summary": "Added browser event schema v4",
        "embed_text": "Created browser_events table and enrichment queue",
        "commands_raw": "cargo test -p hippo-core",
        "cwd": "/home/user/projects/hippo",
        "git_branch": "main",
        "captured_at": 1743292800000,
        "outcome": "success",
        "tags": '["schema", "browser"]',
        "uuid": "uuid-2",
        "key_decisions": "[]",
        "problems_encountered": "[]",
    },
]


def _healthy_client(chat_return="The answer is 42."):
    client = AsyncMock()
    client.base_url = "http://mock:1234/v1"
    client.health_check.return_value = {"ok": True, "reason": None, "loaded_models": ["m"]}
    client.embed.return_value = [[0.1] * 768]
    client.chat.return_value = chat_return
    return client


class TestShapeRagSources:
    def test_relative_rank_metadata_survives_source_shaping_and_text(self):
        from hippo_brain.rag import _result_to_hit

        hit = _result_to_hit(
            _fake_search_result(
                score=1.0,
                score_semantics="relative_rank",
                confidence={
                    "level": "medium",
                    "explanation": "Relative ranking does not establish relevance or answerability.",
                },
            )
        )
        sources = _shape_rag_sources([hit])
        assert sources[0]["score_semantics"] == "relative_rank"
        text = format_rag_response({"answer": "A note", "sources": sources})
        assert "rank score 1.000; relative_rank" in text
        assert "100%" not in text
        assert "does not establish relevance" in text
        assert f"node: {sources[0]['uuid']}" in text

    def test_commands_raw_is_truncated_like_summary(self):
        from hippo_brain.rag import _SOURCE_COMMANDS_RAW_CAP

        huge = "x" * (_SOURCE_COMMANDS_RAW_CAP + 500)
        sources = _shape_rag_sources([{"_distance": 0.1, "commands_raw": huge}])
        assert len(sources[0]["commands_raw"]) <= _SOURCE_COMMANDS_RAW_CAP

    def test_missing_fields_default_gracefully(self):
        sources = _shape_rag_sources([{"_distance": 0.1}])
        src = sources[0]
        assert src["summary"] == ""
        assert src["cwd"] == ""
        assert src["timestamp"] == 0

    def test_filters_low_score_sources(self):
        hits = [
            {"_distance": 0.08, "summary": "good"},
            {"_distance": 1.5, "summary": "bad"},
        ]
        sources = _shape_rag_sources(hits)
        assert len(sources) == 1
        assert sources[0]["summary"] == "good"

    def test_caps_at_default_limit(self):
        from hippo_brain.rag import DEFAULT_SOURCES_LIMIT

        hits = [{"_distance": 0.1, "summary": f"hit {i}"} for i in range(DEFAULT_SOURCES_LIMIT + 5)]
        sources = _shape_rag_sources(hits)
        assert len(sources) == DEFAULT_SOURCES_LIMIT


class TestBuildRagPrompt:
    def test_system_prompt_contains_verbatim_preservation_rule(self):
        messages = _build_rag_prompt("test", SAMPLE_HITS)
        system = messages[0]["content"]
        assert "ONLY the context" in system
        assert "Do not make up" in system
        assert "VERBATIM" in system
        assert "version strings" in system
        assert "environment variable" in system.lower()
        assert "hallucinated" in system.lower() or "hallucinate" in system.lower()

    def test_user_message_contains_context_from_hits(self):
        messages = _build_rag_prompt("how did I set up NM?", SAMPLE_HITS)
        assert [message["role"] for message in messages] == ["system", "user"]
        user = messages[1]["content"]
        assert "how did I set up NM?" in user
        assert "[1]" in user and "[2]" in user
        assert "firefox" in user and "native-messaging" in user
        assert "…" not in user
        assert "Configured Firefox native messaging" in user
        assert "cargo build --release" in user
        assert "/home/user/projects/hippo" in user

    def test_malformed_tags_do_not_crash(self):
        hit = dict(SAMPLE_HITS[0])
        hit["tags"] = "{{not json"
        messages = _build_rag_prompt("test", [hit])
        assert "Tags:" not in messages[1]["content"]

    def test_context_budget_truncates_oversized_payload(self):
        huge = "X" * 50_000
        hits = [
            dict(SAMPLE_HITS[0], embed_text=huge, commands_raw=huge),
            dict(SAMPLE_HITS[1], embed_text=huge, commands_raw=huge),
        ]
        messages = _build_rag_prompt("q", hits, max_chars=4000)
        context = messages[1]["content"]
        assert len(context) < 4000 + 500
        assert "Configured Firefox native messaging" in context
        assert "XXXX" in context
        assert "…" in context

    def test_design_decisions_omitted_when_empty(self):
        hit = dict(SAMPLE_HITS[0], design_decisions=[])
        messages = _build_rag_prompt("test", [hit])
        assert "Design decisions:" not in messages[1]["content"]

    def test_design_decisions_partial_entry_skipped_in_render(self):
        hit = dict(
            SAMPLE_HITS[0],
            design_decisions=[
                {"considered": "X", "chosen": "Y", "reason": "Z"},
                {"considered": "A", "chosen": "B"},
                "garbage",
            ],
        )
        messages = _build_rag_prompt("test", [hit])
        user = messages[1]["content"]
        assert "considered 'X'" in user
        assert "considered 'A'" not in user

    def test_design_decisions_are_truncated_with_context_budget(self):
        hit = dict(
            SAMPLE_HITS[0],
            embed_text="",
            commands_raw="",
            design_decisions=[
                {
                    "considered": "A" * 400,
                    "chosen": "B" * 400,
                    "reason": "C" * 400,
                }
            ],
        )
        messages = _build_rag_prompt("test", [hit], max_chars=220)
        user = messages[1]["content"]
        assert "Design decisions:" in user
        assert "…" in user
        assert ("A" * 200) not in user


class TestFormatRagResponse:
    def test_formats_answer_and_sources(self):
        result = {
            "answer": "You set it up by running install.",
            "sources": _shape_rag_sources(SAMPLE_HITS),
            "model": "test-model",
            "degraded": False,
        }
        text = format_rag_response(result)
        assert "You set it up by running install." in text
        assert " 1. [retrieval score 0.920; unknown]" in text
        assert " 2. [" in text
        assert "2025-03-31" in text
        assert "Configured Firefox native messaging" in text
        assert "Sources:" in text

    def test_formats_error_result(self):
        result = {"error": "inference server down", "sources": [], "model": "test-model"}
        text = format_rag_response(result)
        assert "inference server down" in text

    def test_formats_empty_sources(self):
        result = {"answer": "No data found.", "sources": [], "model": "m"}
        text = format_rag_response(result)
        assert "No data found." in text

    def test_degraded_renders_raw_notes_header(self):
        result = {
            "answer": None,
            "error": "synthesize failed [TimeoutException] model='m' endpoint=x: read timeout",
            "sources": _shape_rag_sources(SAMPLE_HITS),
            "model": "m",
            "degraded": True,
        }
        text = format_rag_response(result)
        assert "Raw notes" in text
        assert "(degraded:" in text
        assert "read timeout" in text
        assert "cargo build" in text


class TestAsk:
    @pytest.mark.asyncio
    async def test_returns_answer_and_sources(self):
        client = _healthy_client()
        with patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS):
            result = await ask("what is the answer?", client, MagicMock(), "m", "e")

        assert result["answer"] == "The answer is 42."
        assert result["model"] == "m"
        assert result["degraded"] is False
        assert len(result["sources"]) == 2
        sources = result["sources"]
        assert [source["score"] for source in sources] == [0.92, 0.85]
        assert sources[0]["summary"] == "Configured Firefox native messaging"
        assert sources[0]["cwd"] == "/home/user/projects/hippo"
        assert sources[0]["git_branch"] == "main"
        assert sources[0]["timestamp"] == 1743379200000
        assert "cargo build" in sources[0]["commands_raw"]
        assert sources[0]["uuid"] == "uuid-1"
        client.chat.assert_awaited_once()
        assert client.chat.call_args.kwargs["model"] == "m"
        assert "max_tokens" not in client.chat.call_args.kwargs

    @pytest.mark.asyncio
    async def test_passes_explicit_max_tokens_to_chat(self):
        client = _healthy_client(chat_return="answer")
        with patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS):
            await ask("q", client, MagicMock(), "big-model", "embed-model", max_tokens=2048)

        assert client.chat.call_args.kwargs["max_tokens"] == 2048

    @pytest.mark.asyncio
    async def test_preflight_failure_returns_degraded_without_calling_embed(self):
        client = _healthy_client()
        client.health_check.return_value = {
            "ok": False,
            "reason": "query model 'big' not loaded. Loaded: ['small']",
            "loaded_models": ["small"],
        }

        result = await ask("q", client, MagicMock(), "big", "embed")

        assert result["degraded"] is True
        assert result["answer"] is None
        assert result["stage"] == "preflight"
        assert "not loaded" in result["error"]
        client.embed.assert_not_called()
        client.chat.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_stage", ["preflight", "embed"])
    async def test_unreachable_backend_still_returns_lexical_notes(self, failing_stage):
        client = _healthy_client()
        if failing_stage == "preflight":
            client.health_check.return_value = {"ok": False, "reason": "backend unreachable"}
        else:
            client.embed.side_effect = RuntimeError("backend unreachable")
        conn = sqlite3.connect(":memory:")
        try:
            with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
                retrieval_mock.return_value = [_fake_search_result()]
                result = await ask("q", client, None, "m", "e", project="hippo", conn=conn)
        finally:
            conn.close()

        assert result["degraded"] is True
        assert result["stage"] == failing_stage
        assert len(result["sources"]) == 1
        assert retrieval_mock.call_args.args[2] is None
        assert retrieval_mock.call_args.kwargs["mode"] == "lexical"
        assert retrieval_mock.call_args.kwargs["filters"].project == "hippo"
        client.chat.assert_not_called()
        assert "Raw notes" in format_rag_response(result)

    @pytest.mark.asyncio
    async def test_preflight_exception_is_trapped(self):
        client = _healthy_client()
        client.health_check.side_effect = RuntimeError("socket gone")

        result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is True
        assert result["stage"] == "preflight"
        assert "socket gone" in result["error"]
        assert "RuntimeError" in result["error"]

    @pytest.mark.asyncio
    async def test_skip_preflight_bypasses_health_check(self):
        client = _healthy_client()
        with patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS):
            result = await ask("q", client, MagicMock(), "m", "e", skip_preflight=True)
        assert result["degraded"] is False
        client.health_check.assert_not_called()

    @pytest.mark.asyncio
    async def test_embed_timeout_surfaces_type_model_endpoint(self):
        client = _healthy_client()
        client.embed.side_effect = httpx.TimeoutException("read timeout")

        result = await ask("q", client, MagicMock(), "m", "e-model")

        assert result["degraded"] is True
        assert result["stage"] == "embed"
        assert "TimeoutException" in result["error"]
        assert "e-model" in result["error"]
        assert "http://mock:1234/v1" in result["error"]
        assert "read timeout" in result["error"]
        assert result["sources"] == []

    @pytest.mark.asyncio
    async def test_embed_generic_exception_with_empty_message(self):
        client = _healthy_client()
        client.embed.side_effect = Exception("")

        result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is True
        assert "Exception" in result["error"]
        assert "embed" in result["error"]
        assert result["error"].strip() != "embed failed:"

    @pytest.mark.asyncio
    async def test_embed_empty_response_degrades(self):
        client = _healthy_client()
        client.embed.return_value = []

        result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is True
        assert result["stage"] == "embed"
        assert "no vectors" in result["error"]

    @pytest.mark.asyncio
    async def test_synthesis_failure_returns_degraded_with_sources(self):
        client = _healthy_client()
        client.chat.side_effect = httpx.HTTPError("model not loaded")

        with patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS):
            result = await ask("q", client, MagicMock(), "query-m", "e")

        assert result["degraded"] is True
        assert result["answer"] is None
        assert result["stage"] == "synthesize"
        assert "HTTPError" in result["error"]
        assert "query-m" in result["error"]
        assert "model not loaded" in result["error"]
        assert len(result["sources"]) == 2

    @pytest.mark.asyncio
    async def test_synthesis_empty_response_degrades(self):
        client = _healthy_client(chat_return="   ")

        with patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS):
            result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is True
        assert result["stage"] == "synthesize"
        assert "empty" in result["error"].lower()
        assert len(result["sources"]) == 2

    @pytest.mark.asyncio
    async def test_no_results_returns_no_knowledge_message(self):
        client = _healthy_client()

        with patch("hippo_brain.rag.search_similar", return_value=[]):
            result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is False
        assert "No relevant knowledge" in result["answer"]
        assert result["sources"] == []
        client.chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_retrieval_exception_degrades(self):
        client = _healthy_client()

        with patch("hippo_brain.rag.search_similar", side_effect=RuntimeError("index corrupt")):
            result = await ask("q", client, MagicMock(), "m", "e")

        assert result["degraded"] is True
        assert result["stage"] == "retrieve"
        assert "index corrupt" in result["error"]
        assert "RuntimeError" in result["error"]
        client.chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_oversized_context_is_capped_before_chat(self):
        client = _healthy_client(chat_return="ok")
        huge_hit = dict(SAMPLE_HITS[0], embed_text="Z" * 100_000, commands_raw="Z" * 100_000)

        with patch("hippo_brain.rag.search_similar", return_value=[huge_hit, huge_hit]):
            await ask("q", client, MagicMock(), "m", "e", max_context_chars=3000)

        messages = (
            client.chat.call_args.args[0]
            if client.chat.call_args.args
            else client.chat.call_args.kwargs.get("messages")
        )
        if messages is None:
            messages = client.chat.call_args[0][0]
        user_content = messages[1]["content"]
        assert len(user_content) < 4500

    @pytest.mark.asyncio
    async def test_limit_caps_sources_returned(self):
        client = _healthy_client(chat_return="ok")
        many_hits = [dict(SAMPLE_HITS[0], uuid=f"u-{i}") for i in range(8)]

        with patch("hippo_brain.rag.search_similar", return_value=many_hits):
            result = await ask("q", client, MagicMock(), "m", "e", limit=3)

        assert len(result["sources"]) == 3


def _fake_search_result(**overrides):
    base = dict(
        uuid="abc-123",
        score=0.91,
        summary="Filtered result",
        embed_text="filtered embed",
        outcome="success",
        tags=["alpha", "beta"],
        cwd="/home/user/projects/hippo",
        git_branch="postgres",
        captured_at=1743379200000,
        design_decisions=[],
        linked_event_ids=[42, 43],
    )
    base.update(overrides)
    return SearchResult(**base)


class TestFilteredRetrievalRouting:
    @pytest.mark.asyncio
    async def test_flat_kwargs_route_through_retrieval_search(self):
        client = _healthy_client(chat_return="answered")
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with (
                patch("hippo_brain.rag.retrieval_search") as retrieval_mock,
                patch("hippo_brain.rag.search_similar") as legacy_mock,
            ):
                retrieval_mock.return_value = [_fake_search_result()]
                result = await ask(
                    "q",
                    client,
                    None,
                    "m",
                    "e",
                    project="/home/user/projects/hippo",
                    since=1743292800000,
                    source="claude",
                    branch="postgres",
                    conn=sentinel_conn,
                )

            assert result["degraded"] is False
            legacy_mock.assert_not_called()
            retrieval_mock.assert_called_once()
            kwargs = retrieval_mock.call_args.kwargs
            assert retrieval_mock.call_args.args[0] is sentinel_conn
            passed = kwargs["filters"]
            assert isinstance(passed, Filters)
            assert passed.project == "/home/user/projects/hippo"
            assert passed.since_ms == 1743292800000
            assert passed.source == "claude"
            assert passed.branch == "postgres"
            assert kwargs["mode"] == "hybrid"
            assert kwargs["limit"] == 10
        finally:
            sentinel_conn.close()

    @pytest.mark.asyncio
    async def test_filters_object_passed_through_unchanged(self):
        client = _healthy_client(chat_return="ok")
        sentinel_conn = sqlite3.connect(":memory:")
        my_filters = Filters(project="/x", since_ms=100, source="shell")
        try:
            with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
                retrieval_mock.return_value = [_fake_search_result()]
                await ask(
                    "q",
                    client,
                    None,
                    "m",
                    "e",
                    filters=my_filters,
                    conn=sentinel_conn,
                    mode="semantic",
                )

            assert retrieval_mock.call_args.kwargs["filters"] is my_filters
            assert retrieval_mock.call_args.kwargs["mode"] == "semantic"
        finally:
            sentinel_conn.close()

    @pytest.mark.asyncio
    async def test_no_filters_with_non_sqlite_handle_uses_legacy(self):
        client = _healthy_client(chat_return="legacy")
        table = MagicMock(name="lancedb_table")

        with (
            patch("hippo_brain.rag.retrieval_search") as rs_mock,
            patch("hippo_brain.rag.search_similar", return_value=SAMPLE_HITS) as legacy_mock,
        ):
            result = await ask("q", client, table, "m", "e")

        assert result["answer"] == "legacy"
        rs_mock.assert_not_called()
        legacy_mock.assert_called_once()
        assert legacy_mock.call_args.args[0] is table

    @pytest.mark.asyncio
    async def test_no_filters_with_sqlite_conn_uses_hybrid(self):
        # Semantic search alone favored one cluster for broad questions (#28).
        client = _healthy_client(chat_return="hybrid")
        conn = sqlite3.connect(":memory:")
        try:
            with (
                patch("hippo_brain.rag.retrieval_search") as rs_mock,
                patch("hippo_brain.rag.search_similar") as legacy_mock,
            ):
                rs_mock.return_value = [_fake_search_result()]
                result = await ask("q", client, conn, "m", "e")

            assert result["answer"] == "hybrid"
            legacy_mock.assert_not_called()
            rs_mock.assert_called_once()
            assert rs_mock.call_args.kwargs["filters"] is None
            assert rs_mock.call_args.kwargs["mode"] == "hybrid"
        finally:
            conn.close()

    @pytest.mark.asyncio
    async def test_filters_path_surfaces_uuid_and_linked_events_in_sources(self):
        client = _healthy_client(chat_return="ok")
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
                retrieval_mock.return_value = [
                    _fake_search_result(uuid="u-1", linked_event_ids=[1, 2, 3]),
                    _fake_search_result(uuid="u-2", score=0.5, linked_event_ids=[]),
                ]
                result = await ask(
                    "q",
                    client,
                    None,
                    "m",
                    "e",
                    project="/home/user",
                    conn=sentinel_conn,
                )

            assert [s["uuid"] for s in result["sources"]] == ["u-1", "u-2"]
            assert result["sources"][0]["linked_event_ids"] == [1, 2, 3]
            assert result["sources"][1]["linked_event_ids"] == []
            assert result["sources"][0]["score"] == pytest.approx(0.91, abs=0.001)
        finally:
            sentinel_conn.close()

    @pytest.mark.asyncio
    async def test_filters_path_surfaces_design_decisions_in_prompt(self):
        client = _healthy_client(chat_return="ok")
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
                retrieval_mock.return_value = [
                    _fake_search_result(
                        design_decisions=[
                            {
                                "considered": "sqlite direct reads",
                                "chosen": "hybrid retrieval",
                                "reason": "better recall",
                            }
                        ]
                    )
                ]
                await ask(
                    "why hybrid?", client, None, "m", "e", project="/home/user", conn=sentinel_conn
                )

            prompt = client.chat.call_args.args[0][1]["content"]
            assert "Design decisions:" in prompt
            assert "sqlite direct reads" in prompt
            assert "hybrid retrieval" in prompt
            assert "better recall" in prompt
        finally:
            sentinel_conn.close()

    @pytest.mark.asyncio
    async def test_filters_without_connection_degrades(self):
        client = _healthy_client()

        with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
            result = await ask("q", client, None, "m", "e", project="/x")

        assert result["degraded"] is True
        assert result["stage"] == "retrieve"
        assert "no sqlite connection" in result["error"]
        retrieval_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_filters_path_degrades_when_retrieval_raises(self):
        client = _healthy_client()
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with patch(
                "hippo_brain.rag.retrieval_search", side_effect=RuntimeError("vec0 missing")
            ):
                result = await ask(
                    "q",
                    client,
                    None,
                    "m",
                    "e",
                    filters=Filters(project="/x"),
                    conn=sentinel_conn,
                )

            assert result["degraded"] is True
            assert result["stage"] == "retrieve"
            assert "vec0 missing" in result["error"]
            client.chat.assert_not_called()
        finally:
            sentinel_conn.close()


class TestEntitiesLine:
    def _hit(self, **overrides):
        base = dict(SAMPLE_HITS[0])
        base["entities"] = {}
        base.update(overrides)
        return base

    def test_entities_line_appears_above_detail_line(self):
        hit = self._hit(
            entities={
                "tool": ["pytest"],
                "file": ["brain/src/hippo_brain/rag.py"],
            }
        )
        messages = _build_rag_prompt("q", [hit])
        user = messages[1]["content"]
        ent_idx = user.index("Entities:")
        detail_idx = user.index("Detail:")
        assert ent_idx < detail_idx, (
            "Entities: line must render above Detail: line; "
            f"got entities@{ent_idx} detail@{detail_idx}"
        )

    def test_entities_survive_proportional_truncation(self):
        huge = "X" * 50_000
        hit = self._hit(
            embed_text=huge,
            commands_raw=huge,
            entities={
                "tool": ["pytest", "ruff"],
                "service": ["sqlite-vec"],
                "project": ["hippo"],
            },
        )
        messages = _build_rag_prompt("q", [hit, hit], max_chars=4000)
        context = messages[1]["content"]
        assert "…" in context
        assert len(context) < 5000
        for token in ("pytest", "ruff", "sqlite-vec", "hippo"):
            assert token in context, (
                f"identifier token {token!r} dropped by proportional truncation"
            )

    def test_entities_dedup_across_types(self):
        hit = self._hit(
            entities={
                "tool": ["hippo", "ruff"],
                "project": ["hippo"],
            }
        )
        messages = _build_rag_prompt("q", [hit])
        user = messages[1]["content"]
        line = next(line for line in user.splitlines() if line.startswith("Entities:"))
        payload = line[len("Entities: ") :]
        tokens = [t.strip() for t in payload.split(",")]
        assert tokens.count("hippo") == 1, f"expected 1 'hippo' token, got tokens={tokens}"
        assert "ruff" in tokens

    def test_entities_cap_truncates_at_token_boundaries(self):
        long_tokens = [f"identifier_{i:03d}_xxxxxxxxxxxxxxxx" for i in range(100)]
        hit = self._hit(entities={"tool": long_tokens})
        messages = _build_rag_prompt("q", [hit])
        user = messages[1]["content"]
        line = next(line for line in user.splitlines() if line.startswith("Entities:"))
        payload = line[len("Entities: ") :]
        assert len(payload) <= 500
        assert payload.endswith(", …"), (
            f"expected token-boundary ellipsis tail, got payload={payload!r}"
        )
        kept = [t.strip() for t in payload.removesuffix(", …").split(",")]
        for tok in kept:
            assert tok in long_tokens, (
                f"truncation produced non-original token {tok!r}; "
                f"this is the mid-identifier-cut failure mode the helper exists to prevent"
            )

    def test_entities_borderline_first_token_still_signals_omission(self):
        long_first = "X" * 497
        hit = self._hit(entities={"tool": [long_first, "ruff", "pytest"]})
        messages = _build_rag_prompt("q", [hit])
        user = messages[1]["content"]
        line = next(line for line in user.splitlines() if line.startswith("Entities:"))
        payload = line[len("Entities: ") :]
        assert long_first in payload, "verbatim preservation was sacrificed"
        assert payload.endswith("…"), f"expected ellipsis signal, got {payload!r}"
        assert len(payload) <= 500

    def test_entities_omitted_when_all_types_empty(self):
        for variant in (
            self._hit(entities={}),
            self._hit(entities={"tool": []}),
            self._hit(entities={"tool": [], "file": [], "service": []}),
        ):
            messages = _build_rag_prompt("q", [variant])
            assert "Entities:" not in messages[1]["content"], (
                f"unexpected Entities: line for {variant['entities']!r}"
            )

        bare = dict(SAMPLE_HITS[0])
        bare.pop("entities", None)
        messages = _build_rag_prompt("q", [bare])
        assert "Entities:" not in messages[1]["content"]

    def test_env_var_entities_surface_on_entities_line(self):
        hit = self._hit(
            entities={
                "tool": ["pytest"],
                "env_var": ["HIPPO_PROJECT_ROOTS", "RUST_LOG"],
            }
        )
        messages = _build_rag_prompt("what env var?", [hit])
        user = messages[1]["content"]
        line = next(line for line in user.splitlines() if line.startswith("Entities:"))
        assert "HIPPO_PROJECT_ROOTS" in line
        assert "RUST_LOG" in line
        assert "pytest" in line

    def test_concept_entities_excluded_from_entities_line(self):
        hit = self._hit(
            entities={
                "tool": ["pytest"],
                "concept": ["UNIQUE constraint failed", "database is locked"],
            }
        )
        messages = _build_rag_prompt("q", [hit])
        user = messages[1]["content"]
        line = next(line for line in user.splitlines() if line.startswith("Entities:"))
        assert "pytest" in line
        assert "UNIQUE constraint failed" not in line
        assert "database is locked" not in line


class TestEnrichmentFieldsInPrompt:
    def test_intent_key_decisions_problems_rendered(self):
        from hippo_brain.rag import _build_rag_prompt

        hit = dict(
            SAMPLE_HITS[0],
            intent="debugging",
            key_decisions=["Chose build.rs over vergen crate for zero dependencies"],
            problems_encountered=["linker OOM; fixed by switching to mold"],
        )
        user = _build_rag_prompt("what happened?", [hit])[1]["content"]
        assert "Intent: debugging" in user
        assert "Key decisions:" in user
        assert "Chose build.rs over vergen crate" in user
        assert "Problems encountered:" in user
        assert "switching to mold" in user

    def test_new_fields_omitted_when_absent(self):
        from hippo_brain.rag import _build_rag_prompt

        hit = dict(SAMPLE_HITS[0], intent="", key_decisions=[], problems_encountered=[])
        user = _build_rag_prompt("q", [hit])[1]["content"]
        assert "Intent:" not in user
        assert "Key decisions:" not in user
        assert "Problems encountered:" not in user

    def test_result_to_hit_carries_new_fields(self):
        from hippo_brain.rag import _result_to_hit
        from hippo_brain.retrieval import SearchResult

        r = SearchResult(
            uuid="u",
            score=0.9,
            summary="s",
            embed_text="e",
            outcome="success",
            tags=[],
            cwd="/p",
            git_branch="main",
            captured_at=1_700_000_000_000,
            intent="testing",
            commands_raw="pytest -x",
            key_decisions=["kd"],
            problems_encountered=["pe"],
        )
        hit = _result_to_hit(r)
        assert hit["intent"] == "testing"
        assert hit["commands_raw"] == "pytest -x"
        assert hit["key_decisions"] == ["kd"]
        assert hit["problems_encountered"] == ["pe"]


class TestRerankIntegration:
    @pytest.mark.asyncio
    async def test_rerank_reorders_sources(self):
        from hippo_brain.retrieval import Tuning

        client = _healthy_client()
        client.chat.side_effect = ["[2, 1]", "synthesized answer"]
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with (
                patch("hippo_brain.rag.retrieval_search") as retrieval_mock,
                patch(
                    "hippo_brain.rag.retrieval_get_tuning",
                    return_value=Tuning(rerank=True, rerank_pool=30),
                ),
            ):
                retrieval_mock.return_value = [
                    _fake_search_result(uuid="first", summary="one"),
                    _fake_search_result(uuid="second", summary="two", score=0.5),
                ]
                result = await ask(
                    "q", client, None, "m", "e", project="/home/user", conn=sentinel_conn
                )

            assert retrieval_mock.call_args.kwargs["limit"] == 30
            assert [s["uuid"] for s in result["sources"]] == ["second", "first"]
            assert result["answer"] == "synthesized answer"
            assert client.chat.await_count == 2
        finally:
            sentinel_conn.close()

    @pytest.mark.asyncio
    async def test_rerank_off_keeps_single_llm_call(self):
        client = _healthy_client(chat_return="answer")
        sentinel_conn = sqlite3.connect(":memory:")
        try:
            with patch("hippo_brain.rag.retrieval_search") as retrieval_mock:
                retrieval_mock.return_value = [
                    _fake_search_result(uuid="a"),
                    _fake_search_result(uuid="b", score=0.5),
                ]
                result = await ask(
                    "q", client, None, "m", "e", project="/home/user", conn=sentinel_conn
                )
            assert [s["uuid"] for s in result["sources"]] == ["a", "b"]
            assert client.chat.await_count == 1
        finally:
            sentinel_conn.close()
