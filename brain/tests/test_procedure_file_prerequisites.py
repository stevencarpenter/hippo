"""Declared file-byte checks on authored files, not procedure execution qualification."""

import hashlib

import pytest

from hippo_brain.procedures import ProcedureDraft
from tests.test_procedure_service import setup as setup
from tests.test_procedure_tools import client_for, server as server
from tests.test_procedures import draft as draft


def digest(data):
    return hashlib.sha256(data).hexdigest()


def request(setup, draft):
    service, db, calls = setup
    sources = service._read("example", ["shell-1"])
    return (
        "example",
        ["shell-1"],
        sources.snapshot_sha256,
        ProcedureDraft.model_validate(draft),
        {"package": "sample"},
    )


@pytest.mark.asyncio
async def test_matching_declared_identity_returns_data_without_authority(setup, draft):
    service, db, calls = setup
    lock = service.projects["example"] / "Cargo.lock"
    lock.write_bytes(b"authored dependency bytes")
    args = request(setup, draft)
    result = await service.bind(
        *args,
        file_prerequisites=[{"path": "Cargo.lock", "expected_sha256": digest(lock.read_bytes())}],
    )
    assert result["bound_argv"] == [["cargo", "test", "-p", "sample"]]
    assert result["declared_file_identity_checks"]["status"] == "matched"
    assert (
        result["declared_file_identity_checks"]["expectation_origin"]
        == "caller_declared_unverified"
    )
    assert result["reuse"]["preconditions"][0]["state"] == "matched"
    assert result["reuse"]["status"] == "recheck_required"
    assert result["prerequisites_verified"] is False
    assert result["execution_authorized"] is False
    assert result["validation_state"] == "candidate"
    assert result["last_validated_identity"] is None
    assert b"authored dependency bytes" not in str(result).encode()
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["changed", "deleted", "unknown", "appeared"])
async def test_unmatched_file_withholds_all_argv_without_source_change(setup, draft, case):
    service, db, calls = setup
    root = service.projects["example"]
    lock = root / "Cargo.lock"
    lock.write_bytes(b"before")
    expected = digest(b"before") if case in {"changed", "deleted"} else None
    args = request(setup, draft)
    if case == "deleted":
        lock.unlink()
    elif case == "changed":
        lock.write_bytes(b"after")
    elif case == "appeared":
        (root / "new.lock").write_bytes(b"new file, no original baseline")
    path = "new.lock" if case == "appeared" else "Cargo.lock"
    assert service._read("example", ["shell-1"]).snapshot_sha256 == args[2]
    result = await service.bind(
        *args, file_prerequisites=[{"path": path, "expected_sha256": expected}]
    )
    assert result["status"] == "procedure_recheck_required"
    assert "bound_argv" not in result
    assert result["declared_file_identity_checks"]["status"] == "recheck_required"
    assert result["execution_authorized"] is False
    assert result["prerequisites_verified"] is False
    assert not calls


@pytest.mark.asyncio
async def test_undeclared_file_change_does_not_fail_declared_identity(setup, draft):
    service, db, calls = setup
    root = service.projects["example"]
    (root / "Cargo.lock").write_bytes(b"stable")
    args = request(setup, draft)
    (root / "other.txt").write_bytes(b"not declared")
    result = await service.bind(
        *args, file_prerequisites=[{"path": "Cargo.lock", "expected_sha256": digest(b"stable")}]
    )
    assert result["declared_file_identity_checks"]["status"] == "matched"
    assert "bound_argv" in result


@pytest.mark.asyncio
async def test_no_conditions_preserves_binding_and_reports_unchecked_subset(setup, draft):
    service, db, calls = setup
    result = await service.bind(*request(setup, draft))
    assert result["bound_argv"] == [["cargo", "test", "-p", "sample"]]
    assert result["declared_file_identity_checks"]["status"] == "not_requested"
    assert result["prerequisites_verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_actual_mcp_declared_file_check_controls_bound_sequence(
    server, setup, draft, changed
):
    service, db, calls = setup
    root = service.projects["example"]
    lock = root / "Cargo.lock"
    lock.write_bytes(b"expected")
    args = request(setup, draft)
    if changed:
        lock.write_bytes(b"different")
    async with client_for(server) as client:
        result = await client.call_tool(
            "bind_procedure",
            {
                "project": "example",
                "refs": ["shell-1"],
                "source_snapshot_sha256": args[2],
                "draft": draft,
                "bindings": {"package": "sample"},
                "file_prerequisites": [
                    {"path": "Cargo.lock", "expected_sha256": digest(b"expected")}
                ],
            },
        )
    assert not result.is_error
    value = result.structured_content
    assert ("bound_argv" in value) is not changed
    assert value["execution_authorized"] is False
    assert value["prerequisites_verified"] is False
    assert not calls


@pytest.mark.asyncio
async def test_existing_binding_data_positive_control(setup, draft):
    service, db, calls = setup
    result = await service.bind(*request(setup, draft))
    assert result["bound_argv"] == [["cargo", "test", "-p", "sample"]]
    assert result["execution_authorized"] is False
    assert not calls
