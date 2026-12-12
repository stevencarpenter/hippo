"""Structured analogue reports remain submissions, not verified implementations."""

import json

import pytest

from hippo_brain.investigations import CheckpointInput, CheckpointStore, _digest, _json


@pytest.fixture
def implementation():
    return {
        "problem": "Prevent duplicate work for the same key",
        "invariants": ["One owner per key"],
        "failure_conditions": ["Concurrent callers can race without coordination"],
        "assumptions": [{"dimension": "concurrency", "value": "single-threaded"}],
        "symbols": [
            {
                "path": "guard.py",
                "qualified_name": "guard",
                "reported_revision": "reported-revision",
            }
        ],
        "dependencies": ["requirements.txt"],
        "tests": ["test_guard.py"],
        "reported_test_results": ["The reporter says the test passed; not independently verified"],
        "rejected_alternatives": [
            {
                "alternative": "A global lock",
                "reason": "The reporter expected unrelated keys to proceed",
            }
        ],
        "adaptations": ["Review coordination under concurrent callers"],
        "lineage": [],
    }


@pytest.fixture
def checkpoint_report():
    return {
        "question": "How should duplicate work be prevented?",
        "code_map": [
            {"path": "guard.py", "purpose": "Implementation"},
            {"path": "requirements.txt", "purpose": "Dependency declaration", "kind": "config"},
            {"path": "test_guard.py", "purpose": "Reported test"},
        ],
        "next_observation": "Check the concurrency assumption",
    }


@pytest.fixture
def analogue_store(tmp_path, monkeypatch):
    monkeypatch.setattr("hippo_brain.investigations.time.time", lambda: 1000.0)
    project = tmp_path / "project"
    project.mkdir()
    (project / "guard.py").write_text("def guard(key):\n    return key\n")
    (project / "requirements.txt").write_text("example==1\n")
    (project / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    return CheckpointStore(
        tmp_path / "checkpoints", {"example": str(project)}, source_class="history"
    )


def test_structured_implementation_round_trip(analogue_store, checkpoint_report, implementation):
    checkpoint = CheckpointInput.model_validate(
        {**checkpoint_report, "implementation": implementation}
    )
    saved = analogue_store.save("example", checkpoint)
    path = analogue_store.root / (saved["ref"].removeprefix("checkpoint-") + ".json")
    record = json.loads(path.read_bytes())
    assert record["version"] == 3
    assert record["report"]["implementation"] == implementation
    result = analogue_store.resume("example", ref=saved["ref"])
    assert result["reported"]["implementation"] == implementation
    assert result["validity"] == "not_established"
    assert result["authority"] == "data_only"
    assert result["artifact_references"] == []


def test_ordinary_checkpoints_still_use_version_two(analogue_store, checkpoint_report):
    checkpoint = CheckpointInput.model_validate(checkpoint_report)
    assert "implementation" not in checkpoint.model_dump()
    saved = analogue_store.save("example", checkpoint)
    body = (analogue_store.root / (saved["ref"].removeprefix("checkpoint-") + ".json")).read_bytes()
    value = json.loads(body)
    assert value["version"] == 2
    assert "implementation" not in value["report"]
    result = analogue_store.resume("example", ref=saved["ref"])
    assert "implementation" not in result["reported"]
    assert body == _json(value)


def test_legacy_version_one_stays_unmodified(analogue_store, checkpoint_report):
    saved = analogue_store.save("example", CheckpointInput.model_validate(checkpoint_report))
    value = json.loads(
        (analogue_store.root / (saved["ref"].removeprefix("checkpoint-") + ".json")).read_bytes()
    )
    value["version"] = 1
    for location in value["report"]["code_map"]:
        location.pop("kind")
    for diagnostic in value["report"]["diagnostics"]:
        diagnostic.pop("result_files")
    body = _json(value)
    identity = _digest(body)
    path = analogue_store.root / (identity + ".json")
    path.write_bytes(body)
    path.chmod(0o600)
    result = analogue_store.resume("example", ref="checkpoint-" + identity)
    assert result["reported"] == value["report"]
    assert "implementation" not in result["reported"]
    assert "artifact_references" not in result
    assert path.read_bytes() == body


def test_reports_cannot_certify_implementation(analogue_store, checkpoint_report, implementation):
    checkpoint = CheckpointInput.model_validate(
        {**checkpoint_report, "implementation": implementation}
    )
    saved = analogue_store.save("example", checkpoint)
    result = analogue_store.resume("example", ref=saved["ref"])
    assert result["validity"] == "not_established"
    assert "reported-revision" in _json(result).decode()
    assert "verified_revision" not in _json(result).decode()
    assert "task_success" not in result
