"""Input checks of the source-backed recall research scripts, on authored temporary data."""

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

from hippo_brain.bench.agent_benefit_packets import file_hash

SCRIPTS = Path(__file__).resolve().parents[2] / "docs/research/source-backed-recall"


def load(name):
    spec = importlib.util.spec_from_file_location(
        f"source_backed_recall_{name}", SCRIPTS / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def study(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    root = tmp_path / "study"
    (root / "runs/census").mkdir(parents=True)
    (root / "frozen").mkdir()
    case = {
        "status": "verified_pair",
        "session": "authored-session",
        "call_id": "call-1",
        "question_ordinal": 0,
        "scopes": ["sand"],
        "cwd_name": "sand",
        "ref": "codex-7",
        "prompt_index": 0,
        "item_index": 0,
        "question": "Which cache?",
        "answer": "Keep it.",
    }
    audit = root / "runs/census/cases.jsonl"
    audit.write_text(json.dumps(case) + "\n")
    (root / "protocol.md").write_text("Authored protocol.\n")
    (root / "paraphrase-protocol.md").write_text("Authored wording protocol.\n")
    database = root / "frozen/hippo.db"
    database.write_bytes(b"authored frozen database bytes")
    (root / "frozen/identity.json").write_text(
        json.dumps({"sha256": file_hash(database), "protocol": file_hash(root / "protocol.md")})
    )
    (root / "runs/census/summary.json").write_text(
        json.dumps({"dataset_sha256": file_hash(audit), "snapshot_sha256": file_hash(database)})
    )
    # The scripts set a process-wide umask.
    previous = os.umask(0o077)
    yield root
    os.umask(previous)


def test_replay_refuses_a_changed_frozen_database(study):
    replay = load("replay")
    manifest, _ = replay.dataset(study, "decision_evidence", "original")
    assert [case["id"] for case in manifest["cases"]] == ["codex-7/0/0", "invented"]
    (study / "frozen/hippo.db").write_bytes(b"changed frozen database bytes")
    with pytest.raises(ValueError, match="study identity mismatch"):
        replay.dataset(study, "decision_evidence", "original")


def test_replay_refuses_a_changed_withheld_database(study, tmp_path, monkeypatch):
    replay = load("replay")
    withheld = study / "withheld"
    withheld.mkdir()
    (withheld / "hippo.db").write_bytes(b"authored withheld database bytes")
    (withheld / "identity.json").write_text(
        json.dumps(
            {
                "parent_sha256": file_hash(study / "frozen/hippo.db"),
                "source_audit_sha256": file_hash(study / "runs/census/cases.jsonl"),
                "sha256": file_hash(withheld / "hippo.db"),
            }
        )
    )
    source = tmp_path / "archive"
    (source / "hippo_brain").mkdir(parents=True)
    calls = []

    async def fake_replay(server, cases, wire, **kwargs):
        calls.append(cases)
        wire.mkdir()
        for index, _ in enumerate(json.loads(cases.read_text())["cases"]):
            (wire / f"call-0-{index}.json").write_text(
                json.dumps({"structuredContent": {"hits": []}})
            )

    monkeypatch.setattr(replay, "replay", fake_replay)

    def run(name):
        arguments = ["--study", str(study), "--source", str(source), "--name", name]
        arguments += ["--mode", "decision_evidence", "--embedding", "fixture", "--withheld"]
        monkeypatch.setattr(sys, "argv", ["replay", *arguments])
        asyncio.run(replay.main())

    run("first")
    assert len(calls) == 1
    (withheld / "hippo.db").write_bytes(b"changed withheld database bytes")
    with pytest.raises(ValueError, match="withheld fixture"):
        run("second")
    assert len(calls) == 1


def _message(content):
    return {"content": json.dumps(content)}


@pytest.mark.parametrize(
    ("message", "failure"),
    [
        (_message({"question": None}), "TypeError"),
        (_message({"question": 5}), "TypeError"),
        (_message(["Which cache now?"]), "TypeError"),
        (None, "AttributeError"),
        ("not an object", "AttributeError"),
    ],
)
def test_rephrase_records_an_invalid_reply_and_continues(study, monkeypatch, message, failure):
    rephrase = load("rephrase")

    class Response:
        status = 200

        def read(self):
            choice = {"finish_reason": "stop", "message": message}
            return json.dumps({"model": rephrase.MODEL, "choices": [choice]}).encode()

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(rephrase.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(sys, "argv", ["rephrase", "--study", str(study)])
    rephrase.main()
    wording = study / "runs/wording"
    assert list(json.loads((wording / "queries.json").read_text()).values()) == [None]
    (status,) = [json.loads(path.read_text()) for path in wording.glob("*/status.json")]
    assert status == {"http": 200, "failure": failure}
    assert json.loads((wording / "summary.json").read_text())["usable"] == 0
