"""File-condition boundaries using authored temporary files and in-memory MCP."""

import errno
import os
import sqlite3
from contextlib import closing

import pytest

from hippo_brain import investigations, procedure_preflight, procedure_service
from hippo_brain.procedures import ProcedureDraft, canonical
from tests.test_procedure_file_prerequisites import digest, request
from tests.test_procedure_service import setup as setup
from tests.test_procedure_tools import client_for, server as server
from tests.test_procedures import draft as draft


def condition(path="dep", expected=digest(b"expected")):
    return {"path": path, "expected_sha256": expected}


def tool_args(args, draft, conditions):
    return {
        "project": args[0],
        "refs": args[1],
        "source_snapshot_sha256": args[2],
        "draft": draft,
        "bindings": args[4],
        "file_prerequisites": conditions,
    }


@pytest.mark.asyncio
async def test_one_failed_condition_withholds_every_step(setup, draft):
    service, db, calls = setup
    root = service.projects["example"]
    (root / "good").write_bytes(b"expected")
    (root / "bad").write_bytes(b"different")
    draft["steps"].append({**draft["steps"][0], "argv": ["cargo", "test", "--all"]})
    result = await service.bind(
        *request(setup, draft), file_prerequisites=[condition("good"), condition("bad")]
    )
    assert result["status"] == "procedure_recheck_required"
    assert "bound_argv" not in result
    checks = result["declared_file_identity_checks"]["checks"]
    assert [c["state"] for c in checks] == ["matched", "recheck_required"]
    assert checks[1]["reason"] == "identity_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["final_symlink", "parent_symlink", "directory", "fifo", "oversized", "permission"]
)
async def test_uncheckable_files_cannot_match(setup, draft, tmp_path, case):
    service, db, calls = setup
    root = service.projects["example"]
    target = root / "dep"
    relative = "dep"
    expected = digest(b"expected")
    if case == "final_symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(b"expected")
        target.symlink_to(outside)
    elif case == "parent_symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "child").write_bytes(b"expected")
        target.symlink_to(outside, target_is_directory=True)
        relative = "dep/child"
    elif case == "directory":
        target.mkdir()
    elif case == "fifo":
        os.mkfifo(target)
    elif case == "oversized":
        data = b"x" * (investigations.MAX_FILE_BYTES + 1)
        target.write_bytes(data)
        expected = digest(data)
    else:
        if os.geteuid() == 0:
            pytest.skip("Root bypasses this authored permissions control")
        target.write_bytes(b"expected")
        target.chmod(0)
    try:
        result = await service.bind(
            *request(setup, draft), file_prerequisites=[condition(relative, expected)]
        )
    finally:
        if case == "permission":
            target.chmod(0o600)
    assert "bound_argv" not in result
    check = result["declared_file_identity_checks"]["checks"][0]
    assert check["observed_sha256"] is None
    assert check["reason"] == "file_unavailable_or_uncheckable"


@pytest.mark.asyncio
async def test_mutation_during_file_read_requires_recheck(setup, draft, monkeypatch):
    service, db, calls = setup
    target = service.projects["example"] / "dep"
    target.write_bytes(b"expected")
    inode = target.stat().st_ino
    read = investigations.os.read
    changed = []

    def mutate(fd, size):
        block = read(fd, size)
        if not changed and os.fstat(fd).st_ino == inode:
            with target.open("ab") as f:
                f.write(b"changed during read")
            changed.append(True)
        return block

    monkeypatch.setattr(investigations.os, "read", mutate)
    result = await service.bind(*request(setup, draft), file_prerequisites=[condition()])
    assert changed == [True]
    assert "bound_argv" not in result
    assert result["declared_file_identity_checks"]["checks"][0]["observed_sha256"] is None


@pytest.mark.asyncio
async def test_file_check_follows_argument_binding_observations(setup, draft, monkeypatch):
    service, db, calls = setup
    target = service.projects["example"] / "dep"
    target.write_bytes(b"expected")
    bind = procedure_service.bind_arguments

    def mutate(*args, **kwargs):
        result = bind(*args, **kwargs)
        target.write_bytes(b"changed while binding")
        return result

    monkeypatch.setattr(procedure_service, "bind_arguments", mutate)
    result = await service.bind(*request(setup, draft), file_prerequisites=[condition()])
    assert result["status"] == "procedure_recheck_required"
    assert "bound_argv" not in result


@pytest.mark.asyncio
async def test_source_is_rechecked_after_file_observation(setup, draft, monkeypatch):
    service, db, calls = setup
    (service.projects["example"] / "dep").write_bytes(b"expected")
    observe = procedure_preflight._file_hash

    def mutate(*args, **kwargs):
        result = observe(*args, **kwargs)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE events SET command = 'changed source' WHERE id = 1")
        return result

    monkeypatch.setattr(procedure_preflight, "_file_hash", mutate)
    result = await service.bind(*request(setup, draft), file_prerequisites=[condition()])
    assert result == {
        "status": "abstained",
        "reason": "source_changed_during_binding",
        "execution_authorized": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("conditions", [None, [], [condition(expected=None)]])
async def test_absent_or_unknown_expectation_does_not_read_files(
    setup, draft, monkeypatch, conditions
):
    service, db, calls = setup
    monkeypatch.setattr(
        procedure_preflight, "_file_hash", lambda *args: pytest.fail("unexpected file read")
    )
    result = await service.bind(*request(setup, draft), file_prerequisites=conditions)
    checks = result["declared_file_identity_checks"]
    if conditions:
        assert checks["checks"][0]["reason"] == "expected_identity_unknown"
        assert "bound_argv" not in result
    else:
        assert checks["status"] == "not_requested"
        assert "bound_argv" in result


@pytest.mark.asyncio
async def test_literal_filename_is_not_a_command(setup, draft):
    service, db, calls = setup
    path = "literal;not-a-command"
    (service.projects["example"] / path).write_bytes(b"expected")
    result = await service.bind(*request(setup, draft), file_prerequisites=[condition(path)])
    assert result["declared_file_identity_checks"]["status"] == "matched"
    assert not calls


INVALID = [
    [condition("../escape")],
    [condition("/absolute")],
    [condition("./dep")],
    [condition("a//b")],
    [condition(".git/config")],
    [condition(".GIT/config")],
    [condition("a\\b")],
    [condition("a\x00b")],
    [condition("x" * 181)],
    [condition(expected=True)],
    [condition(expected=0)],
    [condition(expected="A" * 64)],
    [condition(expected="0" * 63)],
    [condition(expected="0" * 65)],
    [{"path": "dep"}],
    [condition(), condition()],
    [condition(str(i)) for i in range(9)],
    [{**condition(), "validation_state": "deployment-validated"}],
    {"path": "dep", "expected_sha256": digest(b"expected")},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("conditions", INVALID)
async def test_invalid_conditions_fail_before_source_or_file_reads(
    setup, draft, monkeypatch, conditions
):
    service, db, calls = setup
    args = request(setup, draft)
    monkeypatch.setattr(service, "_read", lambda *args: pytest.fail("unexpected source read"))
    monkeypatch.setattr(
        procedure_preflight, "_file_hash", lambda *args: pytest.fail("unexpected file read")
    )
    with pytest.raises(ValueError):
        await service.bind(*args, file_prerequisites=conditions)


@pytest.mark.asyncio
async def test_mcp_rejects_secret_condition_without_echo(server, setup, draft):
    secret = "ghp_" + "A" * 36
    args = request(setup, draft)
    async with client_for(server) as client:
        result = await client.call_tool(
            "bind_procedure", tool_args(args, draft, [condition(secret)])
        )
    assert result.is_error
    body = result.model_dump_json()
    assert secret not in body
    assert len(body.encode()) < 2000


@pytest.mark.asyncio
async def test_unexpected_io_error_is_sanitized_not_reported_as_mismatch(
    server, setup, draft, monkeypatch
):
    args = request(setup, draft)

    def fail(*args):
        raise OSError(errno.EIO, "PRIVATE_IO_DETAIL")

    monkeypatch.setattr(procedure_preflight, "_file_hash", fail)
    async with client_for(server) as client:
        result = await client.call_tool("bind_procedure", tool_args(args, draft, [condition()]))
    assert result.is_error
    body = result.model_dump_json()
    assert "PRIVATE_IO_DETAIL" not in body
    assert "Procedure operation failed" in body
    assert "bound_argv" not in body


@pytest.mark.asyncio
async def test_complete_response_bound_still_abstains(setup, draft, monkeypatch):
    service, db, calls = setup
    (service.projects["example"] / "dep").write_bytes(b"expected")
    monkeypatch.setattr(procedure_service, "MAX_RESULT_BYTES", 1)
    result = await service.bind(*request(setup, draft), file_prerequisites=[condition()])
    assert result == {
        "status": "abstained",
        "reason": "response_budget_exceeded",
        "execution_authorized": False,
    }


@pytest.mark.asyncio
async def test_proposal_does_not_infer_file_prerequisites(setup, draft):
    service, db, calls = setup
    result = await service.propose("example", "Check a package", ["shell-1"])
    assert "declared_file_identity_checks" not in result
    assert "file_prerequisites" not in canonical(ProcedureDraft.model_json_schema()).decode()
    assert "file_prerequisites" not in calls[0].content.decode()
