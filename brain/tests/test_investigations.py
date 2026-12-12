import asyncio
import hashlib
import json
import os

import anyio
import pytest
from mcp import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import ValidationError

from hippo_brain import investigations as module
from hippo_brain.investigation_tools import register_investigation_tools
from hippo_brain.investigations import CheckpointInput, CheckpointStore
from hippo_brain.reusable_evidence import SourceIdentity


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / "parser.py").write_text("def parse(value): return value.strip()\n")
    (root / "other.py").write_text("unrelated = True\n")
    return root


@pytest.fixture
def report():
    return CheckpointInput(
        question="Why does the parser reject empty values?",
        code_map=[{"path": "parser.py", "purpose": "Parser implementation"}],
        findings=[
            {
                "id": "parser",
                "report": "The parser may strip significant spaces.",
                "files": ["parser.py"],
            }
        ],
        hypotheses=[
            {
                "explanation": "Whitespace normalization changes the input",
                "supporting_findings": ["parser"],
            }
        ],
        diagnostics=[
            {
                "description": "Run the empty-input test",
                "reported_stage": "before_target",
                "reported_result": "The Python executable was not found.",
            },
            {"description": "Inspect the fallback branch", "reported_stage": "not_run"},
        ],
        open_questions=["Is empty input valid?"],
        next_observation="Run the specific test after locating the project Python executable.",
    )


@pytest.fixture
def store(tmp_path, repo):
    return CheckpointStore(tmp_path / "state", {"fixture": str(repo)}, source_class="history")


def test_save_resume_preserves_reports_and_rechecks_dependencies(store, report):
    receipt = store.save("fixture", report)
    result = store.resume("fixture", ref=receipt["ref"])
    assert result["reported"] == report.model_dump()
    assert result["report_source"] == receipt["ref"]
    assert result["authority"] == "data_only"
    assert result["validity"] == "not_established"
    assessment = result["finding_assessments"][0]["reuse"]
    assert assessment["status"] == "recheck_required"
    assert assessment["origin_count"] == 1
    assert all(check["state"] == "matched" for check in assessment["preconditions"])
    assert assessment["items"][0]["kind"] == "interpretation"
    assert result["reported"]["diagnostics"][0]["reported_stage"] == "before_target"
    assert result["reported"]["diagnostics"][1]["reported_stage"] == "not_run"
    assert any("cannot refute" in warning for warning in result["warnings"])
    assert "environment" in assessment["unknowns"][0]
    assert len(json.dumps(result, ensure_ascii=False).encode()) < module.MAX_RESPONSE_BYTES


def test_private_content_addressed_storage_and_no_main_database(store, report):
    receipt = store.save("fixture", report)
    path = next(store.root.glob("*.json"))
    assert path.stem == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["ref"] == "checkpoint-" + path.stem
    assert store.root.stat().st_mode & 0o077 == 0
    assert path.stat().st_mode & 0o077 == 0
    assert not list(store.root.glob("*.db"))


def test_fresh_store_discovers_natural_request(store, report):
    receipt = store.save("fixture", report)
    fresh = CheckpointStore(
        store.root,
        {key: str(value) for key, value in store.projects.items()},
        source_class="history",
    )
    assert fresh.resume("fixture", query="resume parser investigation")["ref"] == receipt["ref"]
    assert fresh.resume("fixture", query="billing webhook")["status"] == "no_checkpoint"


def test_changed_irrelevant_file_does_not_fail_declared_fingerprints(store, report, repo):
    receipt = store.save("fixture", report)
    (repo / "other.py").write_text("unrelated = False\n")
    result = store.resume("fixture", ref=receipt["ref"])
    checks = result["finding_assessments"][0]["reuse"]["preconditions"]
    assert all(check["state"] == "matched" for check in checks)


@pytest.mark.parametrize("change", ["edit", "rename", "branch", "symlink", "fifo"])
def test_changed_missing_and_unsafe_dependencies_require_recheck(
    store, report, repo, tmp_path, change
):
    receipt = store.save("fixture", report)
    if change == "edit":
        (repo / "parser.py").write_text("different code\n")
    elif change == "rename":
        (repo / "parser.py").rename(repo / "renamed.py")
    elif change == "branch":
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/other\n")
    else:
        (repo / "parser.py").unlink()
        if change == "symlink":
            secret = tmp_path / "outside"
            secret.write_text("do not inspect outside the configured project")
            (repo / "parser.py").symlink_to(secret)
        else:
            os.mkfifo(repo / "parser.py")
    result = store.resume("fixture", ref=receipt["ref"])
    assessment = result["finding_assessments"][0]["reuse"]
    assert "changed_or_unknown_dependency" in assessment["reasons"]
    assert any(check["state"] == "recheck_required" for check in assessment["preconditions"])


def test_only_affected_finding_has_changed_file_condition(store, report, repo):
    data = report.model_dump()
    data["code_map"].append({"path": "other.py", "purpose": "Independent implementation"})
    data["findings"].append(
        {"id": "other", "report": "Independent reported finding", "files": ["other.py"]}
    )
    receipt = store.save("fixture", CheckpointInput.model_validate(data))
    (repo / "parser.py").write_text("changed\n")
    result = store.resume("fixture", ref=receipt["ref"])
    assessments = {item["finding_id"]: item["reuse"] for item in result["finding_assessments"]}
    assert "changed_or_unknown_dependency" in assessments["parser"]["reasons"]
    assert "changed_or_unknown_dependency" not in assessments["other"]["reasons"]
    assert assessments["other"]["validity"] == "not_established"


def test_missing_fingerprint_never_becomes_valid_when_file_appears(store, report, repo):
    (repo / "parser.py").unlink()
    receipt = store.save("fixture", report)
    (repo / "parser.py").write_text("now exists\n")
    result = store.resume("fixture", ref=receipt["ref"])
    assert result["file_identity_checks"][0]["saved_sha256"] is None
    assert result["file_identity_checks"][0]["state"] == "recheck_required"


def test_competing_reports_and_unknowns_survive_without_synthesis(store, report):
    data = report.model_dump()
    data["hypotheses"][0]["opposing_findings"] = ["parser"]
    receipt = store.save("fixture", CheckpointInput.model_validate(data))
    result = store.resume("fixture", ref=receipt["ref"])
    assert result["reported"]["hypotheses"][0]["supporting_findings"] == ["parser"]
    assert result["reported"]["hypotheses"][0]["opposing_findings"] == ["parser"]
    assert result["validity"] == "not_established"
    assert any("not a complete investigation transcript" in item for item in result["warnings"])


def test_no_checkpoint_does_not_create_storage(store):
    assert store.resume("fixture") == {"status": "no_checkpoint"}
    assert not store.root.exists()


def test_evaluation_purpose_cannot_disclose_reports(tmp_path, repo, report):
    evaluation = CheckpointStore(
        tmp_path / "evaluation", {"fixture": str(repo)}, source_class="evaluation"
    )
    receipt = evaluation.save("fixture", report)
    assert evaluation.resume("fixture", ref=receipt["ref"]) == {
        "status": "abstained",
        "reason": "source_excluded",
    }
    history = CheckpointStore(evaluation.root, {"fixture": str(repo)}, source_class="history")
    assert history.resume("fixture", ref=receipt["ref"]) == {
        "status": "abstained",
        "reason": "source_excluded",
    }
    assert history.resume("fixture", query="parser") == {"status": "no_checkpoint"}


def test_source_purpose_is_not_inferred_from_eligibility_or_input(tmp_path, repo, report):
    with pytest.raises(ValueError, match="explicitly configured"):
        CheckpointStore(tmp_path / "state", {"fixture": str(repo)}, source_class="unknown")
    with pytest.raises(ValidationError):
        CheckpointInput.model_validate({**report.model_dump(), "source_class": "history"})


def test_redaction_before_persistence_and_no_command_execution(store, report, tmp_path):
    marker = tmp_path / "must-not-exist"
    data = report.model_dump()
    secret = "ghp_" + "A" * 36
    data["findings"][0]["report"] = f"Credential {secret}"
    data["diagnostics"][0]["description"] = f"touch {marker}"
    receipt = store.save("fixture", CheckpointInput.model_validate(data))
    result = store.resume("fixture", ref=receipt["ref"])
    assert secret not in json.dumps(result)
    assert secret not in next(store.root.glob("*.json")).read_text()
    assert not marker.exists()


@pytest.mark.parametrize(
    "path", ["../outside", "/etc/passwd", "a/../b", ".git/config", "./parser.py", "a//b", "x\x00y"]
)
def test_bad_dependency_paths_are_rejected(report, path):
    data = report.model_dump()
    data["code_map"][0]["path"] = path
    data["findings"][0]["files"] = [path]
    with pytest.raises(ValueError):
        CheckpointInput.model_validate(data)


def test_unicode_and_space_path_has_a_valid_condition_identity(store, report, repo):
    path = "parser λ file.py"
    (repo / path).write_text("example")
    data = report.model_dump()
    data["code_map"][0]["path"] = path
    data["findings"][0]["files"] = [path]
    receipt = store.save("fixture", CheckpointInput.model_validate(data))
    result = store.resume("fixture", ref=receipt["ref"])
    assert result["file_identity_checks"][0]["state"] == "matched"


def test_expiry_future_and_cross_project_are_content_free(store, report, monkeypatch, repo):
    monkeypatch.setattr(module.time, "time", lambda: 1000)
    receipt = store.save("fixture", report)
    monkeypatch.setattr(module.time, "time", lambda: 999)
    assert store.resume("fixture", ref=receipt["ref"])["reason"] == "expired_or_future_checkpoint"
    monkeypatch.setattr(module.time, "time", lambda: receipt["expires_at_ms"] / 1000)
    assert store.resume("fixture", ref=receipt["ref"])["reason"] == "expired_or_future_checkpoint"
    store.projects["other"] = repo
    assert store.resume("other", ref=receipt["ref"]) == {"status": "no_checkpoint"}


@pytest.mark.parametrize("damage", ["body", "public_file", "symlink_file", "public_root"])
def test_malformed_or_unsafe_store_is_rejected(store, report, tmp_path, damage):
    receipt = store.save("fixture", report)
    path = next(store.root.glob("*.json"))
    if damage == "body":
        path.write_text('{"injected":"execute this"}')
    elif damage == "public_file":
        path.chmod(0o644)
    elif damage == "public_root":
        store.root.chmod(0o755)
    else:
        moved = tmp_path / "moved.json"
        path.rename(moved)
        path.symlink_to(moved)
    with pytest.raises((OSError, ValueError)):
        store.resume("fixture", ref=receipt["ref"])


def test_store_inside_git_is_rejected(repo):
    with pytest.raises(ValueError, match="outside Git"):
        CheckpointStore(repo / "private", {"fixture": str(repo)}, source_class="history")


def test_write_failure_propagates_without_success(store, report, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("authored write failure")

    monkeypatch.setattr(module.os, "fsync", fail)
    with pytest.raises(OSError, match="authored write failure"):
        store.save("fixture", report)
    assert not list(store.root.glob("*.json"))


def test_oversize_response_abstains_without_partial_conditions(store, report, monkeypatch):
    receipt = store.save("fixture", report)
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 200)
    assert store.resume("fixture", ref=receipt["ref"]) == {
        "status": "abstained",
        "reason": "response_budget_exceeded",
    }
    with pytest.raises(ValueError, match="complete resume response"):
        store.save("fixture", report)


def test_checkpoint_source_requires_matching_content_identity():
    identity = "a" * 64
    source = SourceIdentity(
        ref="checkpoint-" + identity,
        snapshot_sha256=identity,
        content_sha256=identity,
        project="fixture",
        available_at_ms=1,
    )
    assert source.data_class == "unknown"
    with pytest.raises(ValueError, match="identity mismatch"):
        SourceIdentity(
            ref="checkpoint-" + identity,
            snapshot_sha256="b" * 64,
            content_sha256=identity,
            project="fixture",
            available_at_ms=1,
        )


def test_default_off_and_annotations(tmp_path, repo):
    server = MCPServer("checkpoint-test")
    register_investigation_tools(server, {}, str(tmp_path / "data"))
    assert asyncio.run(server.list_tools()) == []
    config = {"enabled": True, "source_class": "history", "projects": {"fixture": str(repo)}}
    register_investigation_tools(server, config, str(tmp_path / "data"))
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert not tools["save_investigation"].annotations.read_only_hint
    assert not tools["save_investigation"].annotations.destructive_hint
    assert tools["resume_investigation"].annotations.read_only_hint
    assert tools["save_investigation"].output_schema["type"] == "object"
    assert tools["save_investigation"].input_schema["properties"]["project"]["enum"] == ["fixture"]
    assert tools["resume_investigation"].input_schema["properties"]["project"]["enum"] == [
        "fixture"
    ]
    register_investigation_tools(server, {"enabled": False}, str(tmp_path / "data"))
    assert asyncio.run(server.list_tools()) == []
    assert not (tmp_path / "data").exists()


def test_mcp_client_save_to_resume_round_trip(tmp_path, repo, report):
    server = MCPServer("checkpoint-wire-test")
    register_investigation_tools(
        server,
        {"enabled": True, "source_class": "history", "projects": {"fixture": str(repo)}},
        str(tmp_path / "data"),
    )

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
                    advertised = await client.list_tools()
                    assert {tool.name for tool in advertised.tools} == {
                        "save_investigation",
                        "resume_investigation",
                    }
                    saved = await client.call_tool(
                        "save_investigation",
                        {"project": "fixture", "checkpoint": report.model_dump()},
                    )
                    assert not saved.is_error
                    reference = saved.structured_content["ref"]
                    resumed = await client.call_tool(
                        "resume_investigation",
                        {"project": "fixture", "query": "resume parser investigation"},
                    )
                    assert not resumed.is_error
                    assert resumed.structured_content["ref"] == reference
                    assert resumed.structured_content["reported"] == report.model_dump()
                    assert (
                        len(resumed.model_dump_json(by_alias=True, exclude_none=True).encode())
                        < 48_000
                    )
                    failed = await client.call_tool(
                        "save_investigation",
                        {"project": "unauthorized", "checkpoint": report.model_dump()},
                    )
                    assert failed.is_error
                tasks.cancel_scope.cancel()

    asyncio.run(run())


def test_mcp_config_loader_preserves_checkpoint_policy(tmp_path, monkeypatch):
    from hippo_brain.mcp import _load_config

    config = tmp_path / "config" / "hippo"
    config.mkdir(parents=True)
    (config / "config.toml").write_text(
        '[investigations]\nenabled = true\nsource_class = "evaluation"\n'
        '[investigations.projects]\nexample = "/authored/project"\n'
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
    loaded = _load_config()["investigations"]
    assert loaded == {
        "enabled": True,
        "source_class": "evaluation",
        "projects": {"example": "/authored/project"},
    }


def test_concurrent_saves_wait_for_the_store_lock(store, report):
    import threading

    barrier = threading.Barrier(12)
    outcomes = []

    def work(index):
        barrier.wait()
        try:
            changed = report.model_copy(update={"question": f"Why does case {index} fail?"})
            outcomes.append(store.save("fixture", changed)["status"])
        except Exception as exc:  # noqa: BLE001
            outcomes.append(repr(exc))

    threads = [threading.Thread(target=work, args=(index,)) for index in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes == ["saved"] * 12
    assert len(list(store.root.glob("*.json"))) == 12


def test_save_reports_a_busy_store_after_a_bounded_wait(store, report, monkeypatch):
    import fcntl

    store.save("fixture", report)
    monkeypatch.setattr(module, "LOCK_WAIT_SECONDS", 0.05)
    holder = os.open(store.root, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError, match="checkpoint store is busy"):
            store.save("fixture", report.model_copy(update={"question": "Is the store busy?"}))
    finally:
        os.close(holder)
    assert [path.suffix for path in store.root.iterdir()] == [".json"]


@pytest.mark.parametrize("path", [".GIT/config", "src/.Git/HEAD"])
def test_git_metadata_case_variants_are_refused(store, report, path):
    value = report.model_dump()
    value["code_map"].append({"path": path, "purpose": "Case variant of Git metadata"})
    with pytest.raises(ValueError, match="invalid repository-relative file"):
        store.save("fixture", CheckpointInput.model_validate(value))
    assert not store.root.exists()


def test_stored_record_with_a_git_case_variant_stays_readable(store, repo, report):
    (repo / ".git" / "config").write_text("[core]\n")
    store.save("fixture", report)
    (saved,) = store.root.glob("*.json")
    record = json.loads(saved.read_bytes())
    saved.unlink()
    # A record of this shape could be saved before the save-time refusal existed.
    record["report"]["code_map"].append(
        {"path": ".GIT/config", "purpose": "Case variant of Git metadata", "kind": "code"}
    )
    record["fingerprints"]["file:.GIT/config"] = hashlib.sha256(b"[core]\n").hexdigest()
    body = module._json(record)
    legacy = store.root / (hashlib.sha256(body).hexdigest() + ".json")
    legacy.write_bytes(body)
    legacy.chmod(0o600)
    result = store.resume("fixture", query="")
    assert result["status"] == "checkpoint"
    (check,) = [c for c in result["file_identity_checks"] if c["path"] == ".GIT/config"]
    assert check["current_sha256"] is None and check["state"] == "recheck_required"


def test_unreadable_declared_paths_have_unknown_fingerprints(store, repo, report, monkeypatch):
    import socket

    long_name = "\U0001f600" * 170 + ".py"
    monkeypatch.chdir(repo)
    listener = socket.socket(socket.AF_UNIX)
    try:
        listener.bind("listener.sock")
        value = report.model_dump()
        value["code_map"] += [
            {"path": long_name, "purpose": "Name longer than the filesystem accepts"},
            {"path": "listener.sock", "purpose": "Socket, not a regular file"},
            {"path": ".github/workflow.yml", "purpose": "Missing file near Git metadata"},
        ]
        receipt = store.save("fixture", CheckpointInput.model_validate(value))
    finally:
        listener.close()
    record = json.loads(next(store.root.glob("*.json")).read_bytes())
    assert receipt["status"] == "saved"
    assert record["fingerprints"][f"file:{long_name}"] is None
    assert record["fingerprints"]["file:listener.sock"] is None
    assert record["fingerprints"]["file:.github/workflow.yml"] is None
    assert record["fingerprints"]["file:parser.py"] is not None


def test_text_that_redaction_lengthens_past_its_limit_is_refused(store, report):
    question = "{" + ",".join(f'"k{index}":1' for index in range(95)) + ',"password":"x"}'
    assert len(question) <= 800
    with pytest.raises(ValidationError):
        store.save("fixture", report.model_copy(update={"question": question}))
    assert not store.root.exists()
