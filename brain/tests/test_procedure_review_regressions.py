"""Review regressions using only authored temporary sources and mock HTTP."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import httpx
import pytest

from hippo_brain.procedures import ProcedureDraft
from tests.test_procedure_service import NOW, setup as setup
from tests.test_procedures import draft as draft


@pytest.mark.asyncio
async def test_retargeted_project_root_cannot_authorize_new_source_scope(setup):
    service, db, calls = setup
    root = service.projects["example"]
    outside = root.parent / "outside"
    outside.mkdir()
    root.rename(root.parent / "original-repo")
    root.symlink_to(outside, target_is_directory=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET cwd=?", (str(outside),))
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["modify", "delete", "archive", "expire"])
async def test_source_is_rechecked_after_binding_filesystem_observations(
    setup, monkeypatch, change
):
    from hippo_brain import procedure_service

    service, db, calls = setup
    proposed = await service.propose("example", "Check package", ["shell-1"])
    original = procedure_service.bind_arguments
    changed = []

    def bind_then_change(*args, **kwargs):
        value = original(*args, **kwargs)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                {
                    "modify": "UPDATE events SET exit_code=1",
                    "delete": "DELETE FROM events",
                    "archive": "UPDATE events SET archived_at=1",
                    "expire": f"UPDATE events SET payload_expiry={NOW}",
                }[change]
            )
        changed.append(True)
        return value

    monkeypatch.setattr(procedure_service, "bind_arguments", bind_then_change)
    request = (
        "example",
        ["shell-1"],
        proposed["source_snapshot_sha256"],
        ProcedureDraft.model_validate(proposed["draft"]),
        {"package": "example"},
    )
    if change == "modify":
        result = await service.bind(*request)
        assert result == {
            "status": "abstained",
            "reason": "source_changed_during_binding",
            "execution_authorized": False,
        }
    else:
        with pytest.raises(ValueError, match="procedure source is unavailable"):
            await service.bind(*request)
    assert changed == [True]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_json_field_name_is_not_a_quote_from_captured_text(setup, draft):
    service, db, calls = setup
    draft["steps"][0]["evidence"][0]["quote"] = "captured_command"
    with pytest.raises(ValueError, match="procedure quote"):
        await service.propose("example", "Check package", ["shell-1"])


def test_one_quoted_step_cannot_support_an_extra_unquoted_step(draft):
    step = deepcopy(draft["steps"][0])
    step["evidence"] = []
    step["description"] = "An entirely unsupported additional step"
    draft["steps"].append(step)
    with pytest.raises(ValueError):
        ProcedureDraft.model_validate(draft)


@pytest.mark.asyncio
async def test_quote_receipt_identifies_the_matching_source_field(setup):
    service, db, calls = setup
    result = await service.propose("example", "Check package", ["shell-1"])
    assert result["quote_matches"] == [
        {"ref": "shell-1", "quote": "cargo test -p example", "fields": ["captured_command"]}
    ]
    assert calls[0].headers["accept-encoding"] == "identity"


@pytest.mark.asyncio
async def test_compressed_response_body_is_never_iterated(setup):
    service, db, calls = setup
    read = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            read.append(True)
            yield b"not an actual compressed body"

    service.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json", "content-encoding": "gzip"},
            stream=Body(),
        )
    )
    with pytest.raises(ValueError):
        await service.propose("example", "Check package", ["shell-1"])
    assert not read


@pytest.mark.asyncio
async def test_identity_stream_positive_control(setup, draft):
    service, db, calls = setup
    body = json.dumps({"choices": [{"message": {"content": json.dumps(draft)}}]}).encode()
    service.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(body)
        )
    )
    assert (await service.propose("example", "Check package", ["shell-1"]))[
        "status"
    ] == "procedure_candidate"
