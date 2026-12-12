"""Source/context and model-response boundaries on authored data only."""

import gzip
import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from hippo_brain.procedures import ProcedureDraft
from tests.test_procedure_service import setup as setup
from tests.test_procedures import draft as draft


@pytest.mark.asyncio
async def test_quote_matching_uses_source_text_not_json_escape_spelling(setup, draft):
    service, db, calls = setup
    command = 'cargo test -p "example"'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET command=?", (command,))
    draft["steps"][0]["evidence"][0]["quote"] = command
    result = await service.propose("example", "Check package", ["shell-1"])
    assert result["status"] == "procedure_candidate"
    assert len(calls) == 1


def test_condition_without_source_quote_must_remain_unknown(draft):
    draft["environment"] = [{"text": "Python 99 is required", "evidence": []}]
    with pytest.raises(ValueError):
        ProcedureDraft.model_validate(draft)


@pytest.mark.asyncio
async def test_source_cwd_symlink_outside_project_is_excluded_before_inference(setup):
    service, db, calls = setup
    root = service.projects["example"]
    outside = root.parent / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET cwd=?", (str(root / "link"),))
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])
    assert not calls


def test_recorded_cwd_is_visible_and_bound_to_source_snapshot(setup):
    service, db, calls = setup
    first = service._read("example", ["shell-1"])
    subdir = service.projects["example"] / "component"
    subdir.mkdir()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET cwd=?", (str(subdir),))
    changed = service._read("example", ["shell-1"])
    assert changed.snapshot_sha256 != first.snapshot_sha256
    assert first.records[0]["project_relative_cwd"] == "."
    assert changed.records[0]["project_relative_cwd"] == "component"


@pytest.mark.asyncio
async def test_compressed_model_body_is_refused_before_decompression(setup, draft):
    service, db, calls = setup
    data = json.dumps({"choices": [{"message": {"content": json.dumps(draft)}}]}).encode()

    def reply(request):
        calls.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "content-encoding": "gzip"},
            content=gzip.compress(data),
        )

    service.transport = httpx.MockTransport(reply)
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ordinary_source_and_identity_body_remain_supported(setup):
    service, db, calls = setup
    assert (await service.propose("example", "Check package", ["shell-1"]))[
        "status"
    ] == "procedure_candidate"
    assert len(calls) == 1
