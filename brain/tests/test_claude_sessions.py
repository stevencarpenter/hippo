import json
from pathlib import Path

import pytest

from hippo_brain.claude_sessions import (
    SessionFile,
    SessionSegment,
    _skip_ineligible_claude_segments,
    build_claude_enrichment_prompt,
    claim_pending_claude_segments,
    extract_segments,
    insert_segment,
    iter_session_files,
    mark_claude_queue_failed,
    write_claude_knowledge_node,
)
from hippo_brain.models import EnrichmentResult


def _make_jsonl_line(entry_type, **kwargs):
    base = {"type": entry_type, "timestamp": kwargs.pop("timestamp", "2026-03-28T12:00:00.000Z")}
    base.update(kwargs)
    return json.dumps(base)


def _user_msg(text, timestamp="2026-03-28T12:00:00.000Z", cwd="/projects/test"):
    return _make_jsonl_line(
        "user",
        timestamp=timestamp,
        cwd=cwd,
        message={"content": [{"type": "text", "text": text}]},
    )


def _assistant_msg(text="", tools=None, timestamp="2026-03-28T12:01:00.000Z", cwd="/projects/test"):
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for tool in tools or []:
        content.append({"type": "tool_use", "name": tool["name"], "input": tool.get("input", {})})
    return _make_jsonl_line(
        "assistant",
        timestamp=timestamp,
        cwd=cwd,
        message={
            "content": content,
            "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    )


def _write_session_file(tmp_dir, project, session_id, lines, subagent=False, parent=None):
    project_dir = Path(tmp_dir) / project
    if subagent and parent:
        session_dir = project_dir / parent / "subagents"
    else:
        session_dir = project_dir
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / f"{session_id}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


class TestIterSessionFiles:
    def test_discovers_main_sessions(self, tmp_path):
        _write_session_file(tmp_path, "project-a", "sess-1", [_user_msg("hello")])
        _write_session_file(tmp_path, "project-a", "sess-2", [_user_msg("world")])

        files = iter_session_files(tmp_path)
        assert len(files) == 2
        assert all(not f.is_subagent for f in files)

    def test_discovers_subagent_sessions(self, tmp_path):
        _write_session_file(tmp_path, "project-a", "sess-1", [_user_msg("main")])
        _write_session_file(
            tmp_path,
            "project-a",
            "agent-1",
            [_user_msg("sub")],
            subagent=True,
            parent="sess-1",
        )

        files = iter_session_files(tmp_path)
        assert len(files) == 2
        subs = [f for f in files if f.is_subagent]
        assert len(subs) == 1
        assert subs[0].parent_session_id == "sess-1"

    def test_empty_directory(self, tmp_path):
        files = iter_session_files(tmp_path)
        assert files == []

    def test_nonexistent_directory(self, tmp_path):
        files = iter_session_files(tmp_path / "nonexistent")
        assert files == []


class TestExtractSegments:
    def test_single_segment(self, tmp_path):
        lines = [
            _user_msg("Fix the bug", timestamp="2026-03-28T12:00:00.000Z"),
            _assistant_msg(
                "Looking at the code...",
                tools=[{"name": "Read", "input": {"file_path": "/src/main.rs"}}],
                timestamp="2026-03-28T12:01:00.000Z",
            ),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert len(segments) == 1
        assert segments[0].session_id == "s1"
        assert len(segments[0].user_prompts) == 1
        assert "Fix the bug" in segments[0].user_prompts[0]
        assert len(segments[0].tool_calls) == 1
        assert segments[0].tool_calls[0]["name"] == "Read"

    def test_splits_on_time_gap(self, tmp_path):
        lines = [
            _user_msg("Task 1", timestamp="2026-03-28T12:00:00.000Z"),
            _assistant_msg("Done 1", timestamp="2026-03-28T12:01:00.000Z"),
            _user_msg("Task 2", timestamp="2026-03-28T12:11:00.000Z"),
            _assistant_msg("Done 2", timestamp="2026-03-28T12:12:00.000Z"),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert len(segments) == 2
        assert "Task 1" in segments[0].user_prompts[0]
        assert "Task 2" in segments[1].user_prompts[0]
        assert segments[0].segment_index == 0
        assert segments[1].segment_index == 1

    def test_skips_noise_types(self, tmp_path):
        lines = [
            _make_jsonl_line("file-history-snapshot"),
            _make_jsonl_line("progress"),
            _user_msg("Real prompt"),
            _make_jsonl_line("queue-operation", operation="enqueue"),
            _assistant_msg("Response"),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert len(segments) == 1
        assert segments[0].message_count == 2

    def test_filters_system_content_from_user(self, tmp_path):
        lines = [
            _make_jsonl_line(
                "user",
                timestamp="2026-03-28T12:00:00.000Z",
                cwd="/test",
                message="<local-command-caveat>System stuff</local-command-caveat>",
            ),
            _user_msg("Real human prompt"),
            _assistant_msg("Response"),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert len(segments) == 1
        assert len(segments[0].user_prompts) == 1
        assert "Real human prompt" in segments[0].user_prompts[0]

    def test_extracts_tool_summaries(self, tmp_path):
        lines = [
            _user_msg("Do stuff"),
            _assistant_msg(
                "",
                tools=[
                    {"name": "Bash", "input": {"command": "cargo test"}},
                    {"name": "Edit", "input": {"file_path": "/src/lib.rs"}},
                    {"name": "Grep", "input": {"pattern": "fn main", "path": "/src"}},
                ],
            ),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        tools = segments[0].tool_calls
        assert len(tools) == 3
        assert tools[0] == {"name": "Bash", "summary": "cargo test"}
        assert tools[1] == {"name": "Edit", "summary": "/src/lib.rs"}
        assert tools[2] == {"name": "Grep", "summary": "fn main in /src"}

    def test_forked_history_is_skipped_and_new_work_keeps_its_index(self, tmp_path):
        """The same transcript as the Rust test of this name."""

        def row(kind, minute, text, **extra):
            content = (
                [{"type": "text", "text": f"{text} with enough length to keep"}]
                if kind == "assistant"
                else text
            )
            return _make_jsonl_line(
                kind,
                timestamp=f"2026-10-01T10:{minute:02}:00.000Z",
                cwd="/p",
                message={"role": kind, "content": content},
                **extra,
            )

        copied = {"forkedFrom": {"sessionId": "source", "messageUuid": "m"}}
        lines = [
            row("user", 0, "copied one", **copied),
            row("assistant", 1, "copied reply one", **copied),
            row("user", 10, "copied two", **copied),
            row("user", 11, "summary of the copies", isCompactSummary=True),
            row("user", 20, "copied three", **copied),
            row("user", 22, "new work"),
            row("assistant", 23, "new reply"),
            row("user", 40, "later work"),
        ]
        sf = SessionFile(
            path=_write_session_file(tmp_path, "proj", "fork", lines),
            project_dir="proj",
            session_id="fork",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert [(s.segment_index, s.user_prompts, s.message_count) for s in segments] == [
            (2, ["new work"], 2),
            (3, ["later work"], 1),
        ]
        assert segments[0].end_time - segments[0].start_time == 60_000

    def test_empty_session(self, tmp_path):
        lines = [
            _make_jsonl_line("file-history-snapshot"),
            _make_jsonl_line("progress"),
        ]
        path = _write_session_file(tmp_path, "proj", "s1", lines)
        sf = SessionFile(
            path=path,
            project_dir="proj",
            session_id="s1",
            is_subagent=False,
            parent_session_id=None,
        )

        segments = extract_segments(sf)
        assert len(segments) == 0


class TestBuildClaudeEnrichmentPrompt:
    def test_formats_segment(self):
        seg = SessionSegment(
            session_id="s1",
            project_dir="proj",
            cwd="/projects/hippo",
            git_branch="main",
            segment_index=0,
            start_time=1711612800000,
            end_time=1711614600000,
            user_prompts=["Fix the enrichment bug"],
            assistant_texts=["Looking at enrichment.py..."],
            tool_calls=[
                {"name": "Read", "summary": "/src/enrichment.py"},
                {"name": "Edit", "summary": "/src/enrichment.py"},
            ],
            message_count=10,
        )

        prompt = build_claude_enrichment_prompt([seg])
        assert "/projects/hippo" in prompt
        assert "main" in prompt
        assert "Fix the enrichment bug" in prompt
        assert "Read: /src/enrichment.py" in prompt
        assert "Looking at enrichment.py" in prompt

    def test_strips_worktree_from_cwd(self):
        seg = SessionSegment(
            session_id="s1",
            project_dir="proj",
            cwd="/projects/hippo/.claude/worktrees/agent-ac83d4d3/crates/hippo-core",
            git_branch="main",
            segment_index=0,
            start_time=1711612800000,
            end_time=1711614600000,
            user_prompts=["test"],
            message_count=1,
        )
        prompt = build_claude_enrichment_prompt([seg])
        assert "/projects/hippo/crates/hippo-core" in prompt
        assert ".claude/worktrees" not in prompt
        assert "agent-ac83d4d3" not in prompt


class TestInsertAndClaim:
    def test_insert_segment(self, tmp_db):
        db_conn, _ = tmp_db
        seg = SessionSegment(
            session_id="test-session",
            project_dir="proj",
            cwd="/projects/test",
            git_branch="main",
            segment_index=0,
            start_time=1000,
            end_time=2000,
            user_prompts=["Hello"],
            tool_calls=[{"name": "Bash", "summary": "echo hi"}],
            message_count=5,
            source_file="/tmp/test.jsonl",
        )

        seg_id = insert_segment(db_conn, seg)
        assert seg_id is not None
        assert seg_id > 0

        row = db_conn.execute(
            "SELECT session_id, cwd, harness FROM agentic_sessions WHERE id = ?", (seg_id,)
        ).fetchone()
        assert row == ("test-session", "/projects/test", "claude-code")

        queue = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()
        assert queue[0] == "pending"
        assert insert_segment(db_conn, seg) is None

    def test_claim_groups_by_cwd(self, tmp_db):
        db_conn, _ = tmp_db
        for i, cwd in enumerate(["/proj-a", "/proj-a", "/proj-b"]):
            seg = SessionSegment(
                session_id=f"s{i}",
                project_dir="p",
                cwd=cwd,
                git_branch=None,
                segment_index=0,
                start_time=1000 + i * 1000,
                end_time=2000 + i * 1000,
                user_prompts=[f"prompt {i}"],
                tool_calls=[{"name": "Read", "summary": "foo"}],
                message_count=5,
                source_file="/tmp/test.jsonl",
            )
            insert_segment(db_conn, seg)

        batches = claim_pending_claude_segments(db_conn, "test-worker")
        assert len(batches) == 3
        total_segments = sum(len(b) for b in batches)
        assert total_segments == 3

    def test_write_claude_knowledge_node(self, tmp_db):
        db_conn, _ = tmp_db
        seg = SessionSegment(
            session_id="kn-session",
            project_dir="proj",
            cwd="/test",
            git_branch="main",
            segment_index=0,
            start_time=1000,
            end_time=2000,
            user_prompts=["test"],
            message_count=1,
            source_file="/tmp/test.jsonl",
        )
        seg_id = insert_segment(db_conn, seg)

        result = EnrichmentResult(
            summary="Test summary",
            intent="testing",
            outcome="success",
            entities={
                "projects": ["test"],
                "tools": ["cargo"],
                "files": [],
                "services": [],
                "errors": [],
            },
            tags=["test"],
            embed_text="Test embed text for search",
            design_decisions=[
                {"considered": "manual review", "chosen": "tests", "reason": "repeatable"}
            ],
            key_decisions=["chose testing approach"],
            problems_encountered=[],
        )

        node_id = write_claude_knowledge_node(db_conn, result, [seg_id], "test-model")
        assert node_id > 0

        row = db_conn.execute(
            "SELECT embed_text, content FROM knowledge_nodes WHERE id = ?", (node_id,)
        ).fetchone()
        assert row[0] == "Test embed text for search"
        assert json.loads(row[1])["design_decisions"] == [
            {"considered": "manual review", "chosen": "tests", "reason": "repeatable"}
        ]
        assert (
            db_conn.execute(
                "SELECT name FROM entities WHERE type = 'project' AND canonical = 'test'"
            ).fetchone()
            is not None
        )

        link = db_conn.execute(
            "SELECT agentic_session_id FROM knowledge_node_agentic_sessions WHERE knowledge_node_id = ?",
            (node_id,),
        ).fetchone()
        assert link[0] == seg_id

        enriched = db_conn.execute(
            "SELECT enriched FROM agentic_sessions WHERE id = ?", (seg_id,)
        ).fetchone()
        assert enriched[0] == 1

        status = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()
        assert status[0] == "done"


class TestClaudeEligibilityFilter:
    def test_short_segment_no_tools_is_skipped(self, tmp_db):
        db_conn, _ = tmp_db
        seg = SessionSegment(
            session_id="noise-s",
            project_dir="p",
            cwd="/proj",
            git_branch=None,
            segment_index=0,
            start_time=1000,
            end_time=2000,
            user_prompts=["hi"],
            tool_calls=[],
            message_count=1,
            source_file="/tmp/test.jsonl",
        )
        insert_segment(db_conn, seg)

        batches = claim_pending_claude_segments(db_conn, "test-worker")
        assert batches == []

        row = db_conn.execute(
            "SELECT status, error_message FROM agentic_enrichment_queue"
        ).fetchone()
        assert row[0] == "skipped"
        assert "message_count=1" in row[1]

    def test_segment_with_tools_survives(self, tmp_db):
        db_conn, _ = tmp_db
        seg = SessionSegment(
            session_id="real-s",
            project_dir="p",
            cwd="/proj",
            git_branch=None,
            segment_index=0,
            start_time=1000,
            end_time=2000,
            user_prompts=["hi"],
            tool_calls=[{"name": "Edit", "summary": "foo.py"}],
            message_count=1,
            source_file="/tmp/test.jsonl",
        )
        insert_segment(db_conn, seg)

        batches = claim_pending_claude_segments(db_conn, "test-worker")
        assert len(batches) == 1


class TestContentHashPropagation:
    _RESULT = EnrichmentResult(
        summary="Summary",
        intent="testing",
        outcome="success",
        entities={"projects": [], "tools": [], "files": [], "services": [], "errors": []},
        tags=["test"],
        embed_text="embed text",
        key_decisions=[],
        problems_encountered=[],
    )

    def _make_seg(self, session_id, *, tool_calls=None):
        return SessionSegment(
            session_id=session_id,
            project_dir="p",
            cwd="/proj",
            git_branch=None,
            segment_index=0,
            start_time=1000,
            end_time=2000,
            user_prompts=["hi"],
            tool_calls=tool_calls or [{"name": "Read", "summary": "foo.py"}],
            message_count=5,
            source_file="/tmp/test.jsonl",
        )

    def test_enrichment_writes_last_enriched_content_hash(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-write-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("abc123", seg_id),
        )
        db_conn.commit()

        write_claude_knowledge_node(
            db_conn,
            self._RESULT,
            [seg_id],
            "test-model",
            content_hashes=["abc123"],
        )

        row = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()
        assert row[0] == "abc123"

    @pytest.mark.parametrize("claimed_hash", ["old", None])
    def test_changed_batch_is_reclaimed_without_publishing(self, tmp_db, claimed_hash):
        from hippo_brain.vector_store import open_conn

        _, db_path = tmp_db
        conn = open_conn(db_path)
        try:
            ids = [insert_segment(conn, self._make_seg(f"changed-{i}")) for i in range(2)]
            with conn:
                conn.execute("UPDATE agentic_sessions SET content_hash = ?", (claimed_hash,))
            previous_node = write_claude_knowledge_node(
                conn, self._RESULT, ids, "test-model", content_hashes=[claimed_hash] * 2
            )
            with conn:
                conn.execute(
                    "UPDATE agentic_enrichment_queue SET status = 'pending', retry_count = 2"
                )
                conn.execute("UPDATE agentic_sessions SET last_enriched_content_hash = NULL")
            batches = claim_pending_claude_segments(conn, "worker")
            segments = [segment for batch in batches for segment in batch]
            assert {
                segment["id"]: segment["content_hash"] for segment in segments
            } == dict.fromkeys(ids, claimed_hash)
            with conn:
                conn.execute(
                    "UPDATE agentic_sessions SET content_hash = 'new', summary_text = 'latest' "
                    "WHERE id = ?",
                    (ids[0],),
                )
            assert (
                write_claude_knowledge_node(
                    conn, self._RESULT, ids, "test-model", content_hashes=[claimed_hash] * 2
                )
                is None
            )
            assert conn.execute("SELECT id FROM knowledge_nodes").fetchall() == [(previous_node,)]
            assert (
                conn.execute(
                    "SELECT status, retry_count, locked_at, locked_by FROM agentic_enrichment_queue"
                ).fetchall()
                == [("pending", 2, None, None)] * 2
            )
            assert conn.execute(
                "SELECT last_enriched_content_hash FROM agentic_sessions"
            ).fetchall() == [(None,), (None,)]
            reclaimed = [s for b in claim_pending_claude_segments(conn, "worker") for s in b]
            latest = next(s for s in reclaimed if s["id"] == ids[0])
            assert latest["summary_text"] == "latest"
            assert latest["content_hash"] == "new"
            node_id = write_claude_knowledge_node(
                conn,
                self._RESULT,
                [s["id"] for s in reclaimed],
                "test-model",
                content_hashes=[s["content_hash"] for s in reclaimed],
            )
            assert node_id is not None
            assert conn.execute("SELECT count(*) FROM knowledge_nodes").fetchone()[0] == 1
            assert conn.execute(
                "SELECT status, retry_count FROM agentic_enrichment_queue"
            ).fetchall() == [("done", 2), ("done", 2)]
        finally:
            conn.close()

    def test_enrichment_failure_does_not_write_hash(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-fail-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ?, last_enriched_content_hash = ? WHERE id = ?",
            ("abc123", "old456", seg_id),
        )
        db_conn.commit()

        mark_claude_queue_failed(db_conn, [seg_id], "LLM timeout")
        assert db_conn.execute(
            "SELECT status, retry_count, error_message FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone() == ("pending", 1, "LLM timeout")

        row = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()
        assert row[0] == "old456", "failure path must not overwrite last_enriched_content_hash"

    def test_transient_failure_does_not_advance_watermark_from_null(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-transient-null-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("real-hash", seg_id),
        )
        db_conn.commit()

        mark_claude_queue_failed(db_conn, [seg_id], "transient error", content_hashes=["real-hash"])

        status = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert status == "pending", "a single failure with retries left stays pending"
        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh is None, "transient failure must NOT advance the watermark from NULL"

    def test_terminal_failure_advances_watermark(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-terminal-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("poison-hash", seg_id),
        )
        db_conn.execute(
            "UPDATE agentic_enrichment_queue "
            "SET retry_count = max_retries - 1 WHERE session_id = ?",
            (seg_id,),
        )
        db_conn.commit()

        mark_claude_queue_failed(
            db_conn, [seg_id], "JSONDecodeError", content_hashes=["poison-hash"]
        )

        status = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert status == "failed", "row should be terminal after exhausting retries"

        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh == "poison-hash", "terminal failure must advance the dedup watermark"

    def test_terminal_failure_null_content_hash_skips_watermark(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-terminal-null-s"))
        db_conn.execute(
            "UPDATE agentic_enrichment_queue "
            "SET retry_count = max_retries - 1 WHERE session_id = ?",
            (seg_id,),
        )
        db_conn.commit()

        mark_claude_queue_failed(db_conn, [seg_id], "JSONDecodeError", content_hashes=[None])

        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh is None, "NULL content_hash must not be propagated to the watermark"

    @pytest.mark.parametrize("attempted_hash", ["old-content", None])
    def test_terminal_failure_does_not_watermark_changed_content(self, tmp_db, attempted_hash):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-changed-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("new-content", seg_id),
        )
        db_conn.execute(
            "UPDATE agentic_enrichment_queue "
            "SET status = 'processing', locked_by = 'old-worker', locked_at = 123, "
            "retry_count = max_retries - 1 WHERE session_id = ?",
            (seg_id,),
        )
        db_conn.commit()

        mark_claude_queue_failed(
            db_conn, [seg_id], "JSONDecodeError", content_hashes=[attempted_hash]
        )

        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh is None, "must not watermark content that was never attempted"

        assert db_conn.execute(
            "SELECT status, retry_count, locked_at, locked_by, error_message "
            "FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone() == ("pending", 4, None, None, None)
        reclaimed = claim_pending_claude_segments(db_conn, "new-worker")
        assert reclaimed[0][0]["id"] == seg_id
        assert reclaimed[0][0]["content_hash"] == "new-content"

    def test_mark_failed_rejects_misaligned_content_hashes(self, tmp_db):
        db_conn, _ = tmp_db
        with pytest.raises(ValueError, match="does not match"):
            mark_claude_queue_failed(db_conn, [1, 2], "err", content_hashes=["only-one"])

    def test_write_node_rejects_misaligned_content_hashes(self, tmp_db):
        db_conn, _ = tmp_db
        with pytest.raises(ValueError, match="does not match"):
            write_claude_knowledge_node(
                db_conn, self._RESULT, [1], "test-model", content_hashes=["a", "b"]
            )

    def test_skip_ineligible_advances_watermark(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-skip-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("skip-hash", seg_id),
        )
        db_conn.commit()

        ineligible = {
            "id": seg_id,
            "content_hash": "skip-hash",
            "message_count": 1,
            "tool_calls_json": None,
        }
        kept = _skip_ineligible_claude_segments(db_conn, [ineligible])

        assert kept == [], "ineligible segment must not be returned for enrichment"
        status = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert status == "skipped"
        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh == "skip-hash", "skipped segment must advance the dedup watermark"

    def test_skip_ineligible_null_content_hash_skips_watermark(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-skip-null-s"))
        ineligible = {
            "id": seg_id,
            "content_hash": None,
            "message_count": 1,
            "tool_calls_json": None,
        }
        _skip_ineligible_claude_segments(db_conn, [ineligible])

        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh is None, "NULL content_hash must not be propagated to the watermark"

    def test_skip_ineligible_does_not_watermark_changed_content(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-skip-changed-s"))
        db_conn.execute(
            "UPDATE agentic_sessions SET content_hash = ? WHERE id = ?",
            ("new-content", seg_id),
        )
        db_conn.commit()

        ineligible = {
            "id": seg_id,
            "content_hash": "old-content",
            "message_count": 1,
            "tool_calls_json": None,
        }
        _skip_ineligible_claude_segments(db_conn, [ineligible])

        leh = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()[0]
        assert leh is None, "must not watermark a hash that no longer matches the row"

    def test_null_content_hash_skips_write(self, tmp_db):
        db_conn, _ = tmp_db
        seg_id = insert_segment(db_conn, self._make_seg("hash-null-s"))

        write_claude_knowledge_node(
            db_conn,
            self._RESULT,
            [seg_id],
            "test-model",
            content_hashes=[None],
        )

        row = db_conn.execute(
            "SELECT last_enriched_content_hash FROM agentic_sessions WHERE id = ?",
            (seg_id,),
        ).fetchone()
        assert row[0] is None, (
            "NULL content_hash must not write anything to last_enriched_content_hash"
        )

        status = db_conn.execute(
            "SELECT status FROM agentic_enrichment_queue WHERE session_id = ?",
            (seg_id,),
        ).fetchone()
        assert status[0] == "done"
