"""Authored artifact identity checks, not diagnostic execution evidence."""

import asyncio
import hashlib
import json
import os
import time

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import ValidationError

from hippo_brain import investigations as module
from hippo_brain.investigation_tools import register_investigation_tools
from hippo_brain.investigations import CheckpointInput, CheckpointStore
from hippo_brain.reusable_evidence import ArtifactReference


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


@pytest.fixture
def workspace(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (repo / "parser.py").write_text("def parse(value): return value\n")
    (repo / "résumé output.txt").write_text("ARTIFACT_PAYLOAD_NOT_TO_RETURN\n")
    store = CheckpointStore(tmp_path / "state", {"fixture": str(repo)}, source_class="history")
    return repo, store


def legacy_report():
    return {
        "question": "Why did the parser check stop?",
        "next_observation": "Locate the project interpreter before trying the check.",
        "code_map": [{"path": "parser.py", "purpose": "Parser implementation"}],
        "findings": [
            {"id": "parser", "report": "The parser cause remains unknown.", "files": ["parser.py"]}
        ],
        "hypotheses": [
            {
                "explanation": "Input normalization may matter",
                "supporting_findings": [],
                "opposing_findings": [],
            }
        ],
        "diagnostics": [
            {
                "description": "Run the parser test",
                "reported_stage": "before_target",
                "reported_result": "Interpreter was not found.",
            }
        ],
        "open_questions": ["Did the target run?"],
    }


def artifact_report():
    report = legacy_report()
    report["code_map"].append(
        {"path": "résumé output.txt", "purpose": "Reported launcher output", "kind": "artifact"}
    )
    report["findings"][0]["files"].append("résumé output.txt")
    report["diagnostics"][0]["result_files"] = ["résumé output.txt"]
    return CheckpointInput.model_validate(report)


def publish_record(repo, store, report, version):
    now = int(time.time() * 1000)
    record = {
        "version": version,
        "project": "fixture",
        "source_class": "history",
        "created_at_ms": now,
        "expires_at_ms": now + 86_400_000,
        "report": report,
        "fingerprints": {
            "project-root": digest(os.fsencode(repo.resolve())),
            "branch": digest((repo / ".git/HEAD").read_bytes()),
            **{
                f"file:{item['path']}": digest((repo / item["path"]).read_bytes())
                for item in report["code_map"]
            },
        },
    }
    data = encoded(record)
    store.root.mkdir(mode=0o700)
    path = store.root / (digest(data) + ".json")
    path.write_bytes(data)
    path.chmod(0o600)
    return "checkpoint-" + path.stem, path, data


def test_diagnostic_artifact_identity_is_not_execution_proof(workspace):
    repo, store = workspace
    report = artifact_report()
    saved = store.save("fixture", report)
    result = store.resume("fixture", ref=saved["ref"])
    record = json.loads(next(store.root.glob("*.json")).read_bytes())
    assert record["version"] == 2
    assert result["reported"] == report.model_dump()
    assert result["reported"]["diagnostics"][0]["reported_stage"] == "before_target"
    artifact = result["artifact_references"][0]
    reference = ArtifactReference(**artifact["reference"])
    assert reference.content_sha256 == digest((repo / "résumé output.txt").read_bytes())
    assert reference.project == "fixture" and reference.access == "private"
    assert artifact["path"] == "résumé output.txt"
    assert artifact["source"] == saved["ref"]
    assert artifact["identity_state"] == "matched"
    assert result["validity"] == "not_established"
    assert "ARTIFACT_PAYLOAD_NOT_TO_RETURN" not in json.dumps(result)
    assert any("cannot refute" in warning for warning in result["warnings"])
    assert all(
        item["state"] == "matched"
        for item in result["finding_assessments"][0]["reuse"]["preconditions"]
    )


@pytest.mark.parametrize("change", ["edit", "rename", "symlink"])
def test_changed_artifact_keeps_original_reference_and_requires_recheck(workspace, change):
    repo, store = workspace
    saved = store.save("fixture", artifact_report())
    original = digest((repo / "résumé output.txt").read_bytes())
    path = repo / "résumé output.txt"
    if change == "edit":
        path.write_text("different result\n")
    elif change == "rename":
        path.rename(repo / "renamed.txt")
    else:
        path.unlink()
        path.symlink_to(repo / "parser.py")
    result = store.resume("fixture", ref=saved["ref"])
    artifact = result["artifact_references"][0]
    assert artifact["reference"]["content_sha256"] == original
    assert artifact["identity_state"] == "recheck_required"
    checks = result["finding_assessments"][0]["reuse"]["preconditions"]
    assert sum(item["state"] == "recheck_required" for item in checks) == 1
    assert result["reported"]["diagnostics"][0]["reported_stage"] == "before_target"


def test_missing_artifact_does_not_gain_an_original_identity_later(workspace):
    repo, store = workspace
    (repo / "résumé output.txt").unlink()
    saved = store.save("fixture", artifact_report())
    (repo / "résumé output.txt").write_text("newly created evidence is not the original\n")
    result = store.resume("fixture", ref=saved["ref"])
    artifact = result["artifact_references"][0]
    assert artifact["reference"] is None
    assert artifact["identity_state"] == "recheck_required"


@pytest.mark.parametrize("failure", ["unknown", "not_artifact", "duplicate", "not_run"])
def test_diagnostic_result_links_must_be_distinct_declared_artifacts(failure):
    report = legacy_report()
    report["code_map"].append(
        {"path": "result.txt", "purpose": "Reported result", "kind": "artifact"}
    )
    diagnostic = report["diagnostics"][0]
    diagnostic["result_files"] = ["result.txt"]
    if failure == "unknown":
        diagnostic["result_files"] = ["missing.txt"]
    elif failure == "not_artifact":
        diagnostic["result_files"] = ["parser.py"]
    elif failure == "duplicate":
        diagnostic["result_files"].append("result.txt")
    else:
        diagnostic["reported_stage"] = "not_run"
        diagnostic["reported_result"] = None
    with pytest.raises(ValidationError):
        CheckpointInput.model_validate(report)


def test_version_one_records_keep_their_bytes_reference_and_report(workspace):
    repo, store = workspace
    report = legacy_report()
    ref, path, before = publish_record(repo, store, report, 1)
    result = store.resume("fixture", ref=ref)
    assert result["ref"] == ref
    assert result["reported"] == report
    assert "artifact_references" not in result
    assert path.read_bytes() == before
    assert list(store.root.iterdir()) == [path]


def test_version_one_exact_response_budget_does_not_gain_metadata(workspace, monkeypatch):
    repo, store = workspace
    ref, _, _ = publish_record(repo, store, legacy_report(), 1)
    result = store.resume("fixture", ref=ref)
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", len(encoded(result)))
    assert store.resume("fixture", ref=ref)["status"] == "checkpoint"


def test_config_locations_are_fingerprinted_without_becoming_result_artifacts(workspace):
    repo, store = workspace
    (repo / "settings.toml").write_text("strict = true\n")
    report = legacy_report()
    report["code_map"].append(
        {"path": "settings.toml", "purpose": "Parser settings", "kind": "config"}
    )
    report["findings"][0]["files"].append("settings.toml")
    saved = store.save("fixture", CheckpointInput.model_validate(report))
    (repo / "settings.toml").write_text("strict = false\n")
    result = store.resume("fixture", ref=saved["ref"])
    assert result["artifact_references"] == []
    checks = result["finding_assessments"][0]["reuse"]["preconditions"]
    assert sum(item["state"] == "recheck_required" for item in checks) == 1


@pytest.mark.parametrize("failure", ["missing_field", "new_location_field", "new_diagnostic_field"])
def test_version_one_rejects_incomplete_or_new_format_fields(workspace, failure):
    repo, store = workspace
    report = legacy_report()
    if failure == "missing_field":
        del report["open_questions"]
    elif failure == "new_location_field":
        report["code_map"][0]["kind"] = "artifact"
    else:
        report["diagnostics"][0]["result_files"] = []
    ref, _, _ = publish_record(repo, store, report, 1)
    with pytest.raises(ValueError, match="invalid checkpoint record"):
        store.resume("fixture", ref=ref)


def test_version_two_rejects_missing_defaulted_fields(workspace):
    repo, store = workspace
    ref, _, _ = publish_record(repo, store, legacy_report(), 2)
    with pytest.raises(ValueError, match="invalid checkpoint record"):
        store.resume("fixture", ref=ref)


def test_mcp_round_trip_preserves_diagnostic_artifact_links(workspace, tmp_path):
    repo, _ = workspace
    server = MCPServer("checkpoint-artifact-test")
    register_investigation_tools(
        server,
        {"enabled": True, "source_class": "history", "projects": {"fixture": str(repo)}},
        str(tmp_path / "mcp-data"),
    )
    report = artifact_report()

    async def run():
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(
                    server._lowlevel_server.run,
                    *server_streams,
                    server._lowlevel_server.create_initialization_options(),
                )
                async with ClientSession(*client_streams) as client:
                    await client.initialize()
                    saved = await client.call_tool(
                        "save_investigation",
                        {"project": "fixture", "checkpoint": report.model_dump()},
                    )
                    assert not saved.is_error
                    resumed = await client.call_tool(
                        "resume_investigation",
                        {"project": "fixture", "ref": saved.structured_content["ref"]},
                    )
                    assert not resumed.is_error
                    assert resumed.structured_content["reported"] == report.model_dump()
                    assert (
                        resumed.structured_content["artifact_references"][0]["identity_state"]
                        == "matched"
                    )
                    assert (
                        len(resumed.model_dump_json(by_alias=True, exclude_none=True).encode())
                        <= 48_000
                    )
                tasks.cancel_scope.cancel()

    asyncio.run(run())
