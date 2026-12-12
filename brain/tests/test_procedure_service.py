"""Temporary authored sources and MockTransport only. No inference or command execution."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import httpx
import pytest

from hippo_brain.procedure_service import ProcedureService
from hippo_brain.procedures import ProcedureDraft, canonical
from tests.test_procedures import draft as draft

NOW = 1_000_000


@pytest.fixture
def setup(tmp_path, monkeypatch, draft):
    from hippo_brain import procedure_service

    monkeypatch.setattr(procedure_service, "_now", lambda: NOW)
    root = tmp_path / "repo"
    root.mkdir()
    db = tmp_path / "sources.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY, timestamp INTEGER, command TEXT, cwd TEXT,
                exit_code INTEGER, duration_ms INTEGER, stdout TEXT, stderr TEXT,
                stdout_truncated INTEGER DEFAULT 0, stderr_truncated INTEGER DEFAULT 0,
                source_kind TEXT DEFAULT 'shell', probe_tag TEXT, archived_at INTEGER,
                payload_expiry INTEGER, created_at INTEGER
            );
        """)
        conn.execute(
            "INSERT INTO events(id,timestamp,command,cwd,exit_code,duration_ms,created_at) VALUES(1,?,?,?,?,?,?)",
            (NOW - 100, "cargo test -p example", str(root), 0, 25, NOW - 100),
        )
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(draft)}}]})

    service = ProcedureService(
        {"example": str(root)},
        source_class="history",
        base_url="http://127.0.0.1:1/v1",
        model="authored-model",
        connection_factory=lambda: sqlite3.connect(db),
        transport=httpx.MockTransport(reply),
    )
    return service, db, calls


@pytest.mark.asyncio
async def test_propose_and_bind_preserve_source_outcome_and_candidate_status(setup):
    service, db, calls = setup
    before = db.read_bytes()
    result = await service.propose("example", "Check this package", ["shell-1"])
    assert result["status"] == "procedure_candidate"
    assert result["validation_state"] == "candidate"
    assert result["last_validated_identity"] is None
    assert result["execution_authorized"] is False
    assert result["reuse"]["validity"] == "not_established"
    assert result["reuse"]["status"] == "recheck_required"
    source = next(i for i in result["reuse"]["items"] if i["source"])
    assert json.loads(source["text"])["recorded_exit_code"] == 0
    assert json.loads(source["text"])["captured_stdout"] is None
    assert len(calls) == 1
    request = json.loads(calls[0].content)
    assert request["model"] == "authored-model"
    assert request["response_format"]["type"] == "json_schema"
    assert "authorization" not in calls[0].headers
    bound = await service.bind(
        "example",
        result["source_refs"],
        result["source_snapshot_sha256"],
        ProcedureDraft.model_validate(result["draft"]),
        {"package": "other"},
    )
    assert bound["bound_argv"] == [["cargo", "test", "-p", "other"]]
    assert bound["binding_input_origin"] == "caller_submission_unverified"
    assert bound["prerequisites_verified"] is False
    assert bound["validation_state"] == "candidate"
    assert bound["execution_authorized"] is False
    assert len(calls) == 1
    assert db.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,value",
    [
        ("probe_tag", "probe"),
        ("archived_at", 1),
        ("payload_expiry", 1),
        ("source_kind", "claude-tool"),
        ("cwd", "/outside"),
        ("timestamp", NOW + 1),
        ("created_at", NOW + 1),
    ],
)
async def test_ineligible_source_stops_before_inference(setup, monkeypatch, column, value):
    service, db, calls = setup
    monkeypatch.setenv("HIPPO_RETRIEVAL_INCLUDE_EXCLUDED", "1")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"UPDATE events SET {column}=?", (value,))
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])
    assert not calls


@pytest.mark.asyncio
async def test_changed_source_cannot_bind_old_candidate(setup):
    service, db, calls = setup
    result = await service.propose("example", "Check package", ["shell-1"])
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET exit_code=1")
    bound = await service.bind(
        "example",
        ["shell-1"],
        result["source_snapshot_sha256"],
        ProcedureDraft.model_validate(result["draft"]),
        {"package": "other"},
    )
    assert bound == {
        "status": "abstained",
        "reason": "source_changed_or_binding_mismatch",
        "execution_authorized": False,
    }
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_source_changed_during_model_call_is_not_returned(setup, draft):
    service, db, calls = setup

    def reply(request):
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE events SET exit_code=1")
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(draft)}}]})

    service.transport = httpx.MockTransport(reply)
    assert (await service.propose("example", "Check package", ["shell-1"]))[
        "reason"
    ] == "source_changed_during_derivation"


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["ref", "quote", "validation"])
async def test_invented_quote_or_validation_is_rejected(setup, draft, mutation):
    service, db, calls = setup
    changed = deepcopy(draft)
    if mutation == "validation":
        changed["validation_state"] = "deployment-validated"
    else:
        changed["steps"][0]["evidence"][0][mutation] = (
            "shell-99" if mutation == "ref" else "All tests passed."
        )
    service.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(changed)}}]}
        )
    )
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])


@pytest.mark.asyncio
async def test_evaluation_purpose_refuses_reads_and_model_requests(setup):
    service, db, calls = setup
    service.source_class = "evaluation"
    service.connection_factory = lambda: pytest.fail("must not read source database")
    assert (await service.propose("example", "Check package", ["shell-1"]))[
        "reason"
    ] == "source_excluded"
    assert not calls


@pytest.mark.asyncio
async def test_http_failure_is_not_retried(setup):
    service, db, calls = setup

    def fail(request):
        calls.append(request)
        return httpx.Response(503, text="PRIVATE_MODEL_ERROR")

    service.transport = httpx.MockTransport(fail)
    with pytest.raises(ValueError) as caught:
        await service.propose("example", "Check package", ["shell-1"])
    assert len(calls) == 1
    assert "PRIVATE_MODEL_ERROR" not in str(caught.value)


@pytest.mark.asyncio
async def test_inference_response_bound_does_not_accept_oversize_body(setup):
    service, db, calls = setup
    service.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200, headers={"content-type": "application/json"}, content=b" " * 64_001
        )
    )
    with pytest.raises(ValueError, match="byte limit"):
        await service.propose("example", "Check package", ["shell-1"])


@pytest.mark.asyncio
async def test_duplicate_model_keys_are_rejected(setup):
    service, db, calls = setup
    service.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": '{"purpose":"one","purpose":"two"}'}}]}
        )
    )
    with pytest.raises(ValueError, match="invalid procedure inference result"):
        await service.propose("example", "Check package", ["shell-1"])


def test_source_redaction_and_missing_output_are_explicit(setup):
    service, db, calls = setup
    secret = "ghp_" + "A" * 36
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE events SET command=?,stdout=?,stderr='partial',stderr_truncated=1",
            ("echo " + secret, "x" * 513),
        )
    sources = service._read("example", ["shell-1"])
    assert secret.encode() not in canonical(sources.records)
    assert sources.records[0]["captured_stdout"] is None
    assert not sources.records[0]["stdout_complete"]
    assert not sources.records[0]["stderr_complete"]


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://example.com/v1",
        "http://localhost/v1",
        "http://127.0.0.1:1/v1?key=secret",
        "http://user:pass@127.0.0.1/v1",
        "http://127.0.0.1/v1#fragment",
    ],
)
def test_inference_route_cannot_silently_change_to_remote_or_credentials(setup, endpoint):
    service, db, calls = setup
    with pytest.raises(ValueError):
        ProcedureService(
            {"example": str(service.projects["example"])},
            source_class="history",
            base_url=endpoint,
            model="model",
            connection_factory=lambda: sqlite3.connect(db),
        )
