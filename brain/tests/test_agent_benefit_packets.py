import copy
import json
import subprocess
from pathlib import Path

import pytest

from hippo_brain.bench.agent_benefit_packets import adjudicate, audit, file_hash, prepare
from hippo_brain.jev import digest


@pytest.fixture
def packet_reviews(tmp_path: Path) -> tuple[Path, list[dict], dict, dict]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.rs").write_text("serve(DenyAllAttestor);\n")
    (repo / "README.md").write_text("pre-implementation\n")
    (repo / "redacted.txt").write_text("password=synthetic-fixture-value\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Fixture",
        ],
        check=True,
    )
    commit = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    task = tmp_path / "task.txt"
    task.write_text("Inspect implementation and distinguish deployment.\n")
    private_input = tmp_path / "private.txt"
    private_input.write_text("password=synthetic-fixture-value\n")
    answers = {}
    for name in ("control", "treatment"):
        p = tmp_path / (name + ".txt")
        p.write_text("Source implements serving; deployment is unverified.\n")
        answers[name] = p
    rubric = {
        "version": "v2",
        "items": [{"id": "implementation"}],
        "source_assertions": [
            {"path": "main.rs", "contains": "DenyAllAttestor"},
            {"path": "redacted.txt", "contains": "[REDACTED]"},
        ],
    }
    out = tmp_path / "packet"
    kwargs = dict(
        inputs={"task.txt": task, "private.txt": private_input},
        expected_hashes={"task.txt": file_hash(task), "private.txt": file_hash(private_input)},
        submissions=answers,
        rubric=rubric,
        required_files=["main.rs"],
        missing=[],
        key_path=tmp_path / "key.json",
        seed="one",
    )
    evidence = prepare(repo, commit, out, **kwargs)
    assert evidence["complete_for_adjudication"]
    manifest = json.loads((out / "manifest.json").read_text())
    identity = digest(
        [manifest["packet_hash"], manifest["rubric_hash"], "task-adjudication-v2", "A"]
    )
    registry = {
        name: {
            "kind": "AI",
            "independent": True,
            "prior_exposure": False,
            "arm_access": False,
            "provenance_file": str(task),
            "provenance_sha256": file_hash(task),
        }
        for name in ("bob", "carlos")
    }
    labels = [
        {
            "reviewer_id": name,
            "submission": "A",
            "reviewer_kind": "AI",
            "evaluation_id": identity,
            "judgments": {
                "implementation": {
                    "status": "pass",
                    "rationale": "Frozen source implements serving despite README",
                    "citations": ["source/main.rs"],
                }
            },
        }
        for name in registry
    ]
    return out, labels, registry, kwargs


def test_packet_and_labels_fail_closed_on_real_evidence_defects(
    packet_reviews: tuple[Path, list[dict], dict, dict], tmp_path: Path
) -> None:
    out, labels, registry, kwargs = packet_reviews
    commit = json.loads((out / "manifest.json").read_text())["source_commit"]
    result = adjudicate(out, labels, registry, acceptance=True)
    assert result["task_success"] is True
    assert result["human_qualified"] is False
    assert result["acceptance_qualified"] is False
    mislabeled = copy.deepcopy(labels)
    mislabeled[0]["reviewer_kind"] = "human"
    with pytest.raises(ValueError, match="external registry"):
        adjudicate(out, mislabeled, registry)
    defective = copy.deepcopy(labels)
    for label in defective:
        label["judgments"]["implementation"]["status"] = "contradiction"
    assert adjudicate(out, defective, registry)["task_success"] is False
    labels[0]["judgments"]["implementation"]["status"] = "missing_evidence"
    assert adjudicate(out, labels, registry)["task_success"] is None
    labels[0]["evaluation_id"] = "old"
    with pytest.raises(ValueError, match="changed evidence"):
        adjudicate(out, labels, registry)
    (out / "source/main.rs").write_text("broken\n")
    with pytest.raises(ValueError, match="modified evidence"):
        audit(out)
    (out / "source/main.rs").unlink()
    with pytest.raises(ValueError, match="omitted"):
        audit(out)
    kwargs["inputs"]["task.txt"].write_text("truncated")
    with pytest.raises(ValueError, match="truncated"):
        prepare(tmp_path / "repo", commit, tmp_path / "other", **kwargs)


@pytest.mark.parametrize("rationale", [None, "", " \t\n", True, 1, ["explanation"], {"why": "yes"}])
def test_adjudication_requires_nonempty_string_rationale(
    packet_reviews: tuple[Path, list[dict], dict, dict], rationale: object
) -> None:
    out, labels, registry, _ = packet_reviews
    labels[0]["judgments"]["implementation"]["rationale"] = rationale
    with pytest.raises(ValueError, match="source-backed rationale required"):
        adjudicate(out, labels, registry)


@pytest.mark.parametrize(
    "citations",
    [None, "source/main.rs", {}, {"source/main.rs": 1}, [None], [1], [""], [" \t"]],
)
def test_adjudication_requires_citation_array_of_nonempty_strings(
    packet_reviews: tuple[Path, list[dict], dict, dict], citations: object
) -> None:
    out, labels, registry, _ = packet_reviews
    labels[0]["judgments"]["implementation"]["citations"] = citations
    with pytest.raises(ValueError, match="citations must be an array of nonempty strings"):
        adjudicate(out, labels, registry)


@pytest.mark.parametrize(
    "citations",
    [
        [],
        ["source/redacted.txt:1"],
        ["inputs/private.txt:1"],
        ["source/redacted.txt", "inputs/private.txt", "manifest.json", "answers/A.txt"],
    ],
)
def test_pass_requires_unredacted_source_or_input_support(
    packet_reviews: tuple[Path, list[dict], dict, dict], citations: list[str]
) -> None:
    out, labels, registry, _ = packet_reviews
    manifest = json.loads((out / "manifest.json").read_text())
    entries = {entry["path"]: entry for entry in manifest["files"]}
    assert entries["source/redacted.txt"]["redacted"] is True
    assert entries["inputs/private.txt"]["redacted"] is True
    labels[0]["judgments"]["implementation"]["citations"] = citations
    with pytest.raises(ValueError, match="pass requires unredacted source/input citations"):
        adjudicate(out, labels, registry)


@pytest.mark.parametrize("support", ["source/main.rs:1", "inputs/task.txt:1"])
def test_pass_allows_unredacted_support_alongside_redacted_citations(
    packet_reviews: tuple[Path, list[dict], dict, dict], support: str
) -> None:
    out, labels, registry, _ = packet_reviews
    for label in labels:
        label["judgments"]["implementation"]["citations"] = [
            "source/redacted.txt:1",
            "inputs/private.txt:1",
            "manifest.json",
            support,
        ]
    result = adjudicate(out, labels, registry, acceptance=True)
    assert result["task_success"] is True
    assert result["human_qualified"] is False
    assert result["acceptance_qualified"] is False


@pytest.mark.parametrize("status", ["fail", "missing_evidence"])
def test_nonpassing_judgments_can_explain_redacted_evidence(
    packet_reviews: tuple[Path, list[dict], dict, dict], status: str
) -> None:
    out, labels, registry, _ = packet_reviews
    for label in labels:
        label["judgments"]["implementation"] = {
            "status": status,
            "rationale": "Redaction prevents establishing this claim.",
            "citations": ["source/redacted.txt:1", "inputs/private.txt:1"],
        }
    result = adjudicate(out, labels, registry)
    assert result["task_success"] is (None if status == "missing_evidence" else False)
    assert result["unresolved"] is (status == "missing_evidence")


INEFFECTIVE_ITEMS = [
    [],
    [{"id": "implementation"}, {"id": "implementation", "criterion": "A different requirement"}],
    [{"id": ""}],
    [{"id": " \t\n"}],
]


@pytest.mark.parametrize("items", INEFFECTIVE_ITEMS)
def test_prepare_rejects_ineffective_rubrics_before_publishing(packet_reviews, tmp_path, items):
    out, _, _, original = packet_reviews
    commit = json.loads((out / "manifest.json").read_text())["source_commit"]
    kwargs = copy.deepcopy(original)
    kwargs["rubric"]["items"] = items
    kwargs["key_path"] = tmp_path / "invalid-key.json"
    target = tmp_path / "invalid-packet"
    with pytest.raises(ValueError, match="invalid rubric items"):
        result = prepare(tmp_path / "repo", commit, target, **kwargs)
        print("Unexpected accepted rubric:", result)
    assert not target.exists()
    assert not kwargs["key_path"].exists()


@pytest.mark.parametrize("items", INEFFECTIVE_ITEMS)
def test_existing_ineffective_rubric_cannot_produce_vacuous_success(packet_reviews, items):
    out, labels, registry, _ = packet_reviews
    path = out / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["rubric"]["items"] = items
    manifest["rubric_hash"] = digest(manifest["rubric"])
    if not items:
        # This authored packet contains empty submissions and no criteria.
        for entry in manifest["files"]:
            if entry["path"].startswith("answers/"):
                answer = out / entry["path"]
                answer.write_text("")
                entry.update(
                    bytes=0,
                    original_bytes=0,
                    sha256=file_hash(answer),
                    original_sha256=file_hash(answer),
                )
    manifest["packet_hash"] = digest(
        {key: value for key, value in manifest.items() if key != "packet_hash"}
    )
    path.write_text(json.dumps(manifest))
    expected = digest(
        [manifest["packet_hash"], manifest["rubric_hash"], "task-adjudication-v2", "A"]
    )
    for label in labels:
        judgment = copy.deepcopy(label["judgments"]["implementation"])
        label["evaluation_id"] = expected
        label["judgments"] = {item["id"]: copy.deepcopy(judgment) for item in items}
    original_bytes = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="invalid rubric items"):
        result = adjudicate(out, labels, registry)
        print("Unexpected adjudication:", result)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == original_bytes


@pytest.mark.parametrize("items", [None, {}, True, [None], [{}], [{"id": 7}], [{"id": []}]])
def test_malformed_rubric_items_fail_before_packet_creation(packet_reviews, tmp_path, items):
    out, _, _, original = packet_reviews
    commit = json.loads((out / "manifest.json").read_text())["source_commit"]
    kwargs = copy.deepcopy(original)
    kwargs["rubric"]["items"] = items
    kwargs["key_path"] = tmp_path / "malformed-key.json"
    target = tmp_path / "malformed-packet"
    with pytest.raises(ValueError, match="invalid rubric items"):
        prepare(tmp_path / "repo", commit, target, **kwargs)
    assert not target.exists() and not kwargs["key_path"].exists()


def test_valid_packet_replay_preserves_bytes_and_existing_evaluation_identity(packet_reviews):
    out, labels, registry, _ = packet_reviews
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    result = adjudicate(out, labels, registry)
    assert result["task_success"] is True
    assert result["evaluation_id"] == labels[0]["evaluation_id"]
    assert result["human_qualified"] is result["acceptance_qualified"] is False
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before


def test_agreement_cannot_override_a_wrong_frozen_source_premise(packet_reviews, tmp_path):
    out, labels, registry, original = packet_reviews
    commit = json.loads((out / "manifest.json").read_text())["source_commit"]
    kwargs = copy.deepcopy(original)
    kwargs["rubric"]["source_assertions"].append(
        {"path": "main.rs", "contains": "UnimplementedAttestor"}
    )
    kwargs["key_path"] = tmp_path / "wrong-premise-key.json"
    target = tmp_path / "wrong-premise-packet"
    evidence = prepare(tmp_path / "repo", commit, target, **kwargs)
    assert "rubric_source_contradiction:main.rs" in evidence["missing_evidence"]
    expected = digest(
        [evidence["packet_hash"], evidence["rubric_hash"], "task-adjudication-v2", "A"]
    )
    for label in labels:
        label["evaluation_id"] = expected
    result = adjudicate(target, labels, registry)
    assert result["task_success"] is None and result["unresolved"] is True
    assert result["acceptance_qualified"] is False
