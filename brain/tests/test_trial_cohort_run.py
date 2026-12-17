"""Run admitted A/A cohorts through the real fixture relay and run_arm with an authored stdio peer.

The peer is an authored Python process, not Codex. It fabricates inventories, boundary
results and token usage. The upstream Responses endpoint is an authored mock.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import tracemalloc
import unicodedata
from pathlib import Path

import httpx
import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench import agent_benefit_trial_relay as integration
from hippo_brain.bench.agent_benefit_features import MAX_INPUT_BYTES, report_features
from hippo_brain.bench.agent_benefit_transport import ResponsesRelay
from hippo_brain.bench.claim_packets import create_directory
from hippo_brain.jev import digest
from tests.test_trial_cohort_admission import (  # noqa: F401
    ROUTE_MODEL,
    SHIPPED,
    TASKS,
    aa_schedule,
    aa_trial,
    approved_cohorts,
    commit_fixture_repo,
    isolate_paths,
    rebind,
)
from tests.test_trial_ledger import aa_registry
from tests.test_trial_transport_runtime import Body

_REAL_RUN_ARM = trial.run_arm
_REAL_GIT, _REAL_HARDENED_GIT = trial.git, trial._hardened_git
RUN_IDS = [entry["run_id"] for entry in aa_schedule()]

PEER = """
import http.client, json, os, shutil, sys, time, tomllib
from pathlib import Path
from urllib.parse import urlsplit

run = Path.cwd().parent.name
behavior = json.loads(Path(BEHAVIOR).read_text())
home = Path(os.environ["CODEX_HOME"])
config = tomllib.loads((home / "config.toml").read_text())
provider = config["model_providers"][config["model_provider"]]


def send(value):
    print(json.dumps(value), flush=True)


for line in sys.stdin:
    request = json.loads(line)
    method, ident = request["method"], request.get("id")
    if method == "thread/start" and behavior.get("thread_log"):
        with open(behavior["thread_log"], "a") as log:
            log.write(request["params"]["model"] + "\\n")
    if method == "turn/start" and behavior.get("prompt_log"):
        with open(behavior["prompt_log"], "a") as log:
            log.write(json.dumps([run, request["params"]["input"][0]["text"]]) + "\\n")
    if ident is None:
        continue
    result = {}
    if method == "thread/start":
        result = {"thread": {"id": "authored-" + run}}
    elif method == "mcpServerStatus/list":
        server = {"name": "hippo", "runtimeStatus": "connected", "tools": {"agent_query": {}}}
        result = {"data": [server] if run in behavior["mcp"] else []}
    elif method == "command/exec":
        result = {"exitCode": 0, "stdout": "boundaries_denied\\n"}
    send({"id": ident, "result": result})
    if method != "turn/start" or run in behavior["timeout"]:
        continue
    status = "completed"
    status = behavior["status"].get(run, status)
    url = urlsplit(provider["base_url"])
    journal = Path(behavior["settle"].get(run, [".", {}])[0])


    def settled():
        found = []
        for path in sorted(journal.glob("*.json")):
            try:
                if json.loads(path.read_text()).get("event") == "request_settled":
                    found.append(path)
            except ValueError:
                pass
        return found


    if behavior.get("startup_log"):
        calls = []


        def call(base, method, path, headers, body=None):
            target = urlsplit(base)
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=5)
            connection.request(method, target.path.rstrip("/") + path, body=body, headers=headers)
            response = connection.getresponse()
            response.read()
            connection.close()
            calls.append([method, path, response.status])


        call(provider["base_url"], "GET", "/models?client_version=0.0.0", provider["http_headers"])
        backend = {"authorization": "Bearer backend-sentinel"}
        call(config["chatgpt_base_url"], "GET", "/wham/usage", backend)
        call(config["chatgpt_base_url"], "POST", "/codex/analytics-events", backend, b"{}")
        with open(behavior["startup_log"], "a") as log:
            log.write(json.dumps([run, calls, config["analytics"]]) + "\\n")
    before = len(settled())
    for index in range(behavior["requests"].get(run, 1)):
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
        text = f"authored {run} {index}"
        body = {
            "model": config["model"],
            "stream": True,
            "store": False,
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}],
        }
        headers = {**provider["http_headers"], "content-type": "application/json"}
        if provider["requires_openai_auth"]:
            login = json.loads((home / "auth.json").read_text())["tokens"]
            headers["authorization"] = "Bearer " + login["access_token"]
            headers["chatgpt-account-id"] = login["account_id"]
        connection.request("POST", "/responses", body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        response.read()
        connection.close()
        if response.status != 200:
            status = "failed"
            break
    if run in behavior["settle"]:
        count = behavior["requests"].get(run, 1)
        for _ in range(500):
            if len(settled()) >= before + count:
                break
            time.sleep(0.01)
        for path in settled()[-count:]:
            entry = json.loads(path.read_text())
            entry["usage"].update(behavior["settle"][run][1])
            path.write_text(json.dumps(entry))
    if run in behavior["tamper"]:
        Path(behavior["tamper"][run]).write_text("# changed after admission\\n")
    if run in behavior["write"]:
        Path(behavior["write"][run]).write_text("[]")
    if run in behavior["remove"]:
        Path(behavior["remove"][run]).unlink()
    if run in behavior["fifo"]:
        os.unlink(behavior["fifo"][run])
        os.mkfifo(behavior["fifo"][run])
    if run in behavior["link"]:
        os.unlink(behavior["link"][run][0])
        os.symlink(behavior["link"][run][1], behavior["link"][run][0])
    if run in behavior["swap"]:
        path, target, form = behavior["swap"][run]
        os.rename(path, path + ".moved")
        if form == "symlink":
            os.symlink(target, path)
        else:
            shutil.copytree(target, path, symlinks=True)
    for path, size in behavior["grow"].get(run, []):
        os.truncate(path, size)
    for path, target in behavior["symlink"].get(run, []):
        os.symlink(target, path)
    for path, target in behavior.get("hardlink", {}).get(run, []):
        os.link(target, path)
    for path, mode in behavior.get("chmod", {}).get(run, []):
        os.chmod(path, mode)
    for path, text in behavior["plant"].get(run, []):
        Path(path).mkdir() if text is None else Path(path).write_text(text)
    total = behavior["reported_tokens"].get(run, 10)
    usage = {"totalTokens": total, "inputTokens": total, "cachedInputTokens": 0, "outputTokens": 0}
    usage.update(behavior["usage_fields"].get(run, {}))
    send({"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": usage}}})
    send({"method": "turn/completed", "params": {"turn": {"status": status}}})
"""

CHECKER = """
import json, sys
from pathlib import Path

run = Path(sys.argv[-1]).parent.name
with open(LOG, "a") as log:
    log.write(run + "\\n")
sys.exit(json.loads(Path(BEHAVIOR).read_text())["checker"].get(run, 0))
"""


class Cohort:
    def __init__(self, spec, contract, cohorts, tmp_path):
        self.spec, self.contract, self.cohorts = spec, contract, cohorts
        self.output = tmp_path / "output"
        self.behavior_path = tmp_path / "behavior.json"
        self.log = tmp_path / "checker.log"
        self.behavior = {
            "mcp": [],
            "timeout": [],
            "requests": {},
            "tamper": {},
            "write": {},
            "remove": {},
            "fifo": {},
            "link": {},
            "swap": {},
            "plant": {},
            "symlink": {},
            "grow": {},
            "settle": {},
            "status": {},
            "usage_fields": {},
            "reported_tokens": {},
            "checker": {},
            "usage": {},
        }

    def run(self, cohorts=None, output=None):
        self.behavior_path.write_text(json.dumps(self.behavior))
        return trial.run_cohort(
            self.spec, self.contract, cohorts or self.cohorts, output or self.output
        )

    def records(self):
        return {
            run_id: json.loads((self.output / f"{run_id}.run.json").read_text())
            for run_id in RUN_IDS
        }

    def journal(self):
        return [
            json.loads(path.read_text())
            for path in sorted((self.output / "request-budget").glob("*.json"))
        ]

    def reserved(self):
        return [event["run_id"] for event in self.journal() if event["event"] == "run_reserved"]

    def ledger(self):
        return json.loads((self.output / "ledger.json").read_text())

    def report(self):
        return report_features(self.registry, self.assignments, self.ledger())

    def row(self, task_id, arm):
        (row,) = [
            r for r in self.ledger()["attempts"] if r["task_id"] == task_id and r["arm"] == arm
        ]
        return row

    def checked(self):
        return self.log.read_text().split() if self.log.exists() else []


def checker_identity(spec, task):
    path = spec["checkers"][task]
    return digest([path, spec["external_hashes"][path]])


def task_identities(spec, task):
    """The input and rubric hashes a cohort task's rows carry, as the run record defines them."""
    entry = next(e for e in spec["schedule"] if e["task_id"] == task)
    definition = spec["arms"][entry["run_id"]]
    hashes = definition["hashes"]
    return (
        digest([hashes["original-task.txt"], hashes["prompt.txt"], definition["head"]]),
        checker_identity(spec, task),
    )


def write_ledger_inputs(h, tmp_path, assigned_at_ms=110, change=None, model=None):
    """Ledger inputs whose registry declares `model`, by default the route model."""
    registry = aa_registry()
    registry["bindings"]["model"] = model or ROUTE_MODEL
    assignments = {
        "version": "feature-study-assignments-v1",
        "registry_sha256": digest(registry),
        "tasks": [
            {
                "feature": "combined_policy",
                "task_id": f"{task}-r{repetition}",
                "family": task,
                "lineage": task,
                "split": "development",
                "assigned_at_ms": assigned_at_ms,
                "source_latest_ms": 60,
                "input_sha256": task_identities(h.spec, task)[0],
                "rubric_sha256": task_identities(h.spec, task)[1],
            }
            for task in TASKS
            for repetition in (1, 2)
        ],
    }
    if change:
        change(registry, assignments)
    h.registry, h.assignments = registry, assignments
    folder = tmp_path / "ledger-inputs"
    folder.mkdir(exist_ok=True)
    for name, value in (("registry", registry), ("assignments", assignments)):
        path = folder / f"{name}.json"
        path.write_text(json.dumps(value))
        h.spec["external_hashes"][str(path)] = trial.file_hash(path)
    h.spec["ledger"] = {
        "feature": "combined_policy",
        "registry": str(folder / "registry.json"),
        "assignments": str(folder / "assignments.json"),
    }


@pytest.fixture
def cohort(aa_trial, tmp_path, monkeypatch):  # noqa: F811
    spec, contract, cohorts = aa_trial
    h = Cohort(spec, contract, cohorts, tmp_path)
    peer = tmp_path / "authored-appserver.py"
    peer.write_text(
        f"#!{sys.executable}\nBEHAVIOR = {str(h.behavior_path)!r}\n" + PEER.replace("\\\\", "\\")
    )
    peer.chmod(0o700)
    spec["codex"] = str(peer)
    folder = tmp_path / "checkers"
    folder.mkdir()
    spec["checkers"] = {}
    for task in ("canary", *TASKS):
        path = folder / f"{task}.py"
        path.write_text(
            f"#!{sys.executable}\n# {task}\nBEHAVIOR = {str(h.behavior_path)!r}\n"
            f"LOG = {str(h.log)!r}\n" + CHECKER.replace("\\\\", "\\")
        )
        path.chmod(0o700)
        spec["checkers"][task] = str(path)
        spec["external_hashes"][str(path)] = trial.file_hash(path)
    write_ledger_inputs(h, tmp_path)

    def version(spec, timeout=trial.CODEX_VERSION_SECONDS):
        assert spec["codex"] == str(peer)
        return "codex-cli " + contract["codex_version"]

    def upstream(request):
        text = json.loads(request.content)["input"][0]["content"][0]["text"]
        usage = h.behavior["usage"].get(text.split()[1], [8, 2, 3])
        h.upstream.append(text)
        response = {
            "id": f"fixture-{len(h.upstream)}",
            "status": "completed",
            "model": ROUTE_MODEL,
            "usage": {
                "input_tokens": usage[0],
                "output_tokens": usage[1],
                "total_tokens": usage[0] + usage[1],
                "input_tokens_details": {"cached_tokens": usage[2]},
            },
        }
        wire = (
            "event: response.completed\ndata: "
            + json.dumps({"type": "response.completed", "response": response})
            + "\n\n"
        ).encode()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Body(wire))

    h.upstream = []
    monkeypatch.setattr(
        integration,
        "ResponsesRelay",
        lambda *args, **kwargs: ResponsesRelay(
            *args, **kwargs, transport=httpx.MockTransport(upstream)
        ),
    )
    monkeypatch.setattr(trial, "codex_version", version)
    monkeypatch.setattr(trial, "create_directory", create_directory)
    monkeypatch.setattr(trial, "run_arm", _REAL_RUN_ARM)
    return h


@pytest.fixture(autouse=True)
def stop_signal_handlers_restored():
    """Expected: every run_cohort call, on every exit path, leaves the stop signal handlers as it found them."""
    before = [signal.getsignal(number) for number in trial.STOP_SIGNALS]
    yield
    assert [signal.getsignal(number) for number in trial.STOP_SIGNALS] == before


def child_sigterm():
    """The SIGTERM disposition a new child process inherits: 0 for the default, 1 for ignored."""
    code = "import signal; print(int(signal.getsignal(signal.SIGTERM)))"
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    ).stdout.strip()


def bench_files():
    root = trial.hippo_bench_root()
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_startup_model_and_backend_calls_get_404_and_spend_nothing(cohort, tmp_path):
    h = cohort
    log = tmp_path / "startup.log"
    h.behavior["startup_log"] = str(log)
    result = h.run()
    assert result["stop_reason"] is None
    assert result["runs_started"] == 18
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert [line[0] for line in lines] == RUN_IDS
    for _, calls, analytics in lines:
        assert calls == [
            ["GET", "/models?client_version=0.0.0", 404],
            ["GET", "/wham/usage", 404],
            ["POST", "/codex/analytics-events", 404],
        ]
        assert analytics == {"enabled": False}
    records = h.records().values()
    assert all(r["request_transport"]["completed"] is True for r in records)
    assert all(r["request_transport"]["requests_reserved"] == 1 for r in records)
    assert all(
        r["request_transport"]["configuration_scope"] == "provider_route_and_backend_sink"
        for r in records
    )
    relay = result["request_transport"]
    assert relay["backend_sink_requests"] == 36
    assert relay["state"]["transport_failure"] is None


def test_completed_cohort_writes_eighteen_records_and_a_sixteen_row_ledger(cohort, tmp_path):
    h = cohort
    h.behavior["thread_log"] = str(tmp_path / "threads.log")
    result = h.run()
    assert (tmp_path / "threads.log").read_text().split() == [ROUTE_MODEL] * 18
    assert result["stop_reason"] is None
    assert result["runs_started"] == 18
    assert h.reserved() == RUN_IDS
    assert h.checked() == RUN_IDS
    records = h.records()
    assert all(r["native"]["terminal"] == "completed" for r in records.values())
    assert all(r["request_transport"]["completed"] is True for r in records.values())
    assert all(r["check"]["exit_code"] == 0 for r in records.values())
    assert [(r["run_id"], r["phase"], r["task_id"], r["slot"]) for r in records.values()] == [
        (e["run_id"], e["phase"], e["task_id"], e["slot"]) for e in aa_schedule()
    ]
    ledger = h.ledger()
    assert len(ledger["attempts"]) == 16
    assert result["ledger_sha256"] == digest(ledger)
    route = {"mode": "fixture", "model": ROUTE_MODEL}
    assert ledger["route"] == route
    assert all(r["route"] == route for r in records.values())
    row = h.row("family-3-r2", "candidate")
    assert row["terminal"] == "completed" and row["scorer"] == "completed"
    assert row["lookup"] == "not_attempted"
    assert row["check"]["passed"] is True
    assert row["check"]["checker_sha256"] == checker_identity(h.spec, "family-3")
    assert row["check"]["record_sha256"] == digest(records["family-3-r2-b"]["check"])
    assert (row["input_sha256"], row["rubric_sha256"]) == task_identities(h.spec, "family-3")
    assert (
        row["resources"]["agent_input_tokens"],
        row["resources"]["agent_output_tokens"],
        row["resources"]["agent_cached_input_tokens"],
    ) == (8, 2, 3)
    assert row["started_at_ms"] <= row["ended_at_ms"]
    report = h.report()
    card = report["cards"]["combined_policy"]
    assert card["paired_executable_outcomes"]["no_hippo"] == {
        "wins": 0,
        "losses": 0,
        "ties": 8,
        "unresolved": 0,
    }
    assert report["ledger_sha256"] == digest(ledger)


def test_outputs_are_run_records_journal_ledger_and_the_reservation(cohort):
    h = cohort
    h.run()
    names = {p.name for p in h.output.iterdir()}
    native_logs = {
        f"{run_id}.{suffix}" for run_id in RUN_IDS for suffix in ("rpc.jsonl", "stderr.log")
    }
    assert names == {f"{run_id}.run.json" for run_id in RUN_IDS} | native_logs | {
        "request-budget",
        "ledger.json",
    }
    assert bench_files() == [
        "agent-benefit/authorization-HIPO-84-aa-test/reservation/reservation.json"
    ]


def test_timeout_on_run_five_leaves_the_rest_unstarted_and_spends_the_reservation(cohort, tmp_path):
    h = cohort
    h.behavior["timeout"] = ["family-2-r1-a"]
    limits = approved_cohorts(tmp_path, per_run_seconds=10, total_seconds=180)
    result = h.run(limits)
    assert result["stop_reason"] == "run_did_not_complete"
    assert result["runs_started"] == 5
    assert h.reserved() == RUN_IDS[:5]
    records = h.records()
    fifth = records["family-2-r1-a"]["native"]
    assert fifth["terminal"] == "timeout"
    assert fifth["elapsed_seconds"] < 30
    assert all(records[run_id]["native"] is None for run_id in RUN_IDS[5:])
    assert h.checked() == RUN_IDS[:4]
    assert h.row("family-2-r1", "no_hippo")["terminal"] == "timeout"
    assert h.row("family-2-r1", "no_hippo")["scorer"] == "not_run"
    ledger = h.ledger()
    assert len(ledger["attempts"]) == 16
    assert [r["terminal"] for r in ledger["attempts"]].count("unstarted") == 13
    h.report()
    journal = h.journal()
    for cohorts, output in (
        (limits, tmp_path / "second-output"),
        (approved_cohorts(tmp_path, per_run_seconds=11, total_seconds=198), tmp_path / "third"),
        (limits, h.output),
    ):
        with pytest.raises(FileExistsError):
            trial.run_cohort(h.spec, h.contract, cohorts, output)
        assert output == h.output or not output.exists()
    assert h.journal() == journal
    assert h.checked() == RUN_IDS[:4]


def test_failed_canary_check_starts_no_cohort_run(cohort):
    h = cohort
    h.behavior["checker"] = {"canary-a": 1}
    result = h.run()
    assert result["stop_reason"] == "canary_failed"
    assert h.reserved() == ["canary-a"]
    assert h.checked() == ["canary-a"]
    assert h.records()["canary-a"]["check"]["exit_code"] == 1
    attempts = h.ledger()["attempts"]
    assert len(attempts) == 16
    assert {r["terminal"] for r in attempts} == {"unstarted"}
    h.report()


def test_canary_without_a_completed_transport_record_starts_no_cohort_run(cohort):
    h = cohort
    h.behavior["requests"] = {"canary-a": 0}
    result = h.run()
    assert result["stop_reason"] == "canary_failed"
    assert h.records()["canary-a"]["native"]["terminal"] == "completed"
    assert h.records()["canary-a"]["request_transport"]["completed"] is False
    assert h.records()["canary-b"]["native"] is None
    assert {r["terminal"] for r in h.ledger()["attempts"]} == {"unstarted"}


def test_second_canary_must_pass_too(cohort):
    h = cohort
    h.behavior["checker"] = {"canary-b": 2}
    assert h.run()["stop_reason"] == "canary_failed"
    assert h.reserved() == ["canary-a", "canary-b"]
    assert {r["terminal"] for r in h.ledger()["attempts"]} == {"unstarted"}


def test_a_completed_turn_without_relay_requests_is_a_task_failure_row_that_ends_the_cohort(cohort):
    """Expected: the stop rule and the row agree that the run did not complete."""
    h = cohort
    h.behavior["requests"] = {"family-1-r1-a": 0}
    assert h.run()["stop_reason"] == "run_did_not_complete"
    record = h.records()["family-1-r1-a"]
    assert record["native"]["terminal"] == "completed"
    assert record["request_transport"]["completed"] is False
    assert h.row("family-1-r1", "no_hippo")["terminal"] == "task_failure"
    h.report()


def test_runtime_mcp_server_is_a_pre_task_failure_that_ends_the_cohort(cohort):
    h = cohort
    h.behavior["mcp"] = ["family-1-r1-a"]
    result = h.run()
    assert result["stop_reason"] == "run_did_not_complete"
    record = h.records()["family-1-r1-a"]
    assert record["native"]["terminal"] == "pre_thread_failure"
    assert record["native"]["inventory_verified"] is False
    assert record["check"]["status"] == "not_run"
    row = h.row("family-1-r1", "no_hippo")
    assert (row["terminal"], row["scorer"], row["lookup"]) == (
        "pre_task_failure",
        "not_run",
        "not_attempted",
    )
    assert row["check"] is None
    assert h.reserved() == RUN_IDS[:3]
    assert h.checked() == RUN_IDS[:2]
    assert [r["terminal"] for r in h.ledger()["attempts"]].count("unstarted") == 15
    h.report()


def test_checker_changed_after_admission_is_not_executed_and_stops_the_cohort(cohort):
    """Expected: the tampered check is not executed, and no entry starts after it."""
    h = cohort
    h.behavior["tamper"] = {"family-2-r1-a": h.spec["checkers"]["family-2"]}
    result = h.run()
    assert result["stop_reason"] == "checker_tampered"
    assert result["runs_started"] == 5
    assert h.reserved() == RUN_IDS[:5]
    assert h.checked() == RUN_IDS[:4]
    assert h.records()["family-2-r1-a"]["check"]["status"] == "tampered"
    row = h.row("family-2-r1", "no_hippo")
    assert (row["terminal"], row["scorer"], row["check"]) == ("completed", "tampered", None)
    assert h.row("family-1-r1", "no_hippo")["scorer"] == "completed"
    assert [r["terminal"] for r in h.ledger()["attempts"]].count("unstarted") == 13
    h.report()


@pytest.mark.parametrize("name", ["original-task.txt", "prompt.txt", "codex-home/config.toml"])
def test_a_frozen_input_changed_by_an_earlier_run_stops_the_cohort_before_dispatch(cohort, name):
    """Expected: run 4 is not dispatched, stays unstarted with its reason, and the cohort stops."""
    h = cohort
    changed = Path(h.spec["arms"]["family-1-r1-b"]["root"]) / name
    h.behavior["write"] = {"family-1-r1-a": str(changed)}
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert result["runs_started"] == 3
    assert h.reserved() == RUN_IDS[:3]
    assert not any("family-1-r1-b" in text for text in h.upstream)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["started_at_ms"], record["unstarted_reason"]) == (
        None,
        None,
        "frozen_input_changed",
    )
    assert h.row("family-1-r1", "candidate")["terminal"] == "unstarted"
    assert [r["terminal"] for r in h.ledger()["attempts"]].count("unstarted") == 15
    h.report()


def test_reservation_and_summary_record_the_installed_codex_build(cohort, monkeypatch):
    """Expected: a build other than the contract pin runs the whole cohort and is recorded."""
    h = cohort
    line = "codex-cli 0.0.0-runtime"
    assert line != "codex-cli " + h.contract["codex_version"]
    monkeypatch.setattr(trial, "codex_version", lambda spec, timeout=None: line)
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == (None, 18)
    assert result["codex_version"] == line
    reservation = json.loads((reservation_dir() / "reservation.json").read_text())
    assert reservation["codex_version"] == line


@pytest.mark.parametrize("change", ["other_build", "version_fails"])
def test_a_codex_build_changed_after_an_earlier_run_stops_the_cohort_before_dispatch(
    cohort, monkeypatch, change
):
    """Expected: run 4 is not dispatched, stays unstarted with its reason, and nothing later starts."""
    h = cohort
    admitted = "codex-cli 0.0.0-runtime"

    def version(spec, timeout=trial.CODEX_VERSION_SECONDS):
        assert spec["codex"] == h.spec["codex"]
        assert 0 < timeout <= trial.CODEX_VERSION_SECONDS
        if not any("family-1-r1-a" in text for text in h.upstream):
            return admitted
        if change == "version_fails":
            raise subprocess.TimeoutExpired([spec["codex"], "--version"], timeout)
        return "codex-cli 0.0.0-other"

    monkeypatch.setattr(trial, "codex_version", version)
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("codex_build_changed", 3)
    assert result["codex_version"] == admitted
    assert h.reserved() == RUN_IDS[:3]
    assert not any("family-1-r1-b" in text for text in h.upstream)
    records = h.records()
    record = records["family-1-r1-b"]
    assert (record["native"], record["started_at_ms"], record["unstarted_reason"]) == (
        None,
        None,
        "codex_build_changed",
    )
    assert all(records[run_id]["native"] is None for run_id in RUN_IDS[4:])
    assert all(records[run_id]["unstarted_reason"] is None for run_id in RUN_IDS[4:])
    assert [r["terminal"] for r in h.ledger()["attempts"]].count("unstarted") == 15
    h.report()


def test_a_version_probe_that_ends_past_the_run_deadline_dispatches_nothing(cohort, monkeypatch):
    """Expected: run 4 is not dispatched once its deadline passes during the probe."""
    h = cohort
    admitted = "codex-cli " + h.contract["codex_version"]

    class Later:
        """The trial module's clock, moved past every deadline."""

        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def monotonic():
            return time.monotonic() + 10**9

    def version(spec, timeout=trial.CODEX_VERSION_SECONDS):
        if any("family-1-r1-a" in text for text in h.upstream):
            monkeypatch.setattr(trial, "time", Later())
        return admitted

    monkeypatch.setattr(trial, "codex_version", version)
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("wall_budget_exhausted", 3)
    assert not any("family-1-r1-b" in text for text in h.upstream)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, None)


def _launcher(path: Path, body: str) -> dict:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o700)
    return {"codex": str(path)}


def test_codex_version_reads_the_line_of_the_executable(tmp_path):
    spec = _launcher(tmp_path / "codex", 'echo "codex-cli 1.2.3"\n')
    assert trial.codex_version(spec) == "codex-cli 1.2.3"


def test_codex_version_refuses_a_failed_probe(tmp_path):
    spec = _launcher(tmp_path / "codex", "echo codex-cli 1.2.3\nexit 3\n")
    with pytest.raises(subprocess.CalledProcessError):
        trial.codex_version(spec)


@pytest.mark.parametrize("ending", ["timeout", "exit"])
def test_codex_version_leaves_no_launcher_child_running(tmp_path, ending):
    """Expected: a child of the probe cannot outlive it, at the bound or after a normal exit."""
    marker = tmp_path / "marker"
    child = f'(sleep 0.5; touch "{marker}") >/dev/null 2>&1 &\n'
    if ending == "timeout":
        spec = _launcher(tmp_path / "codex", child + "sleep 5\n")
        with pytest.raises(subprocess.TimeoutExpired):
            trial.codex_version(spec, timeout=0.2)
    else:
        spec = _launcher(tmp_path / "codex", child + "echo codex-cli 1.2.3\n")
        assert trial.codex_version(spec) == "codex-cli 1.2.3"
    time.sleep(1.0)
    assert not marker.exists()


@pytest.mark.parametrize("form", ["file", "directory"])
def test_a_frozen_input_linked_by_an_earlier_run_to_the_same_bytes_stops_the_cohort(
    cohort, tmp_path, form
):
    """Expected: a symbolic link to identical bytes outside the run root is not a frozen input,
    so run 4 is not dispatched and the cohort stops."""
    h = cohort
    root = Path(h.spec["arms"]["family-1-r1-b"]["root"])
    outside = tmp_path / "outside"
    if form == "file":
        outside.mkdir()
        (outside / "prompt.txt").write_bytes((root / "prompt.txt").read_bytes())
        h.behavior["link"] = {
            "family-1-r1-a": [str(root / "prompt.txt"), str(outside / "prompt.txt")]
        }
    else:
        shutil.copytree(root / "codex-home", outside)
        h.behavior["swap"] = {"family-1-r1-a": [str(root / "codex-home"), str(outside), "symlink"]}
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("frozen_input_changed", 3)
    assert not any("family-1-r1-b" in text for text in h.upstream)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    h.report()


def hashed(h, path, text):
    path.write_text(text)
    h.spec["external_hashes"][str(path)] = trial.file_hash(path)
    return str(path)


def fifo_writer_opened(path, opened):
    """Block in a write open of the FIFO at `path`, which returns only once a reader opens it."""
    while not path.exists() or path.is_file():
        time.sleep(0.01)
    os.close(os.open(path, os.O_WRONLY))
    opened.append(True)


def test_a_fifo_in_place_of_the_checker_is_tampered_at_once_and_never_opened(cohort):
    """Expected: the runner neither blocks on nor opens the FIFO, and the check is tampered."""
    h = cohort
    checker = Path(h.spec["checkers"]["family-2"])
    h.behavior["fifo"] = {"family-2-r1-a": str(checker)}
    opened, result = [], []
    writer = threading.Thread(target=fifo_writer_opened, args=(checker, opened), daemon=True)
    writer.start()
    runner = threading.Thread(target=lambda: result.append(h.run()), daemon=True)
    runner.start()
    runner.join(120)
    blocked, opened_by_runner = runner.is_alive(), bool(opened)
    os.close(os.open(checker, os.O_RDONLY | os.O_NONBLOCK))
    writer.join(5)
    runner.join(60)
    assert not blocked
    assert not opened_by_runner
    assert result[0]["stop_reason"] == "checker_tampered"
    assert h.records()["family-2-r1-a"]["check"]["status"] == "tampered"
    assert "family-2-r1-a" not in h.checked()
    assert h.row("family-2-r1", "no_hippo")["scorer"] == "tampered"


def test_a_checker_whose_copy_uses_the_rest_of_the_deadline_is_not_started(
    cohort, tmp_path, monkeypatch
):
    """Expected: when preparing the private copy uses the rest of the run deadline, the checker
    does not start, and its check is not_run with the reason."""
    h = cohort
    h.behavior_path.write_text(json.dumps(h.behavior))
    budget = trial.cohort_budget(h.cohorts, h.contract, "aa_calibration")
    slots = frozenset(trial.AA_CALIBRATION.slots)
    entry = trial.cohort_schedule(h.spec["schedule"], budget, slots)[0]
    check = {"status": "not_run", "checker_sha256": "c" * 64, "exit_code": None}
    record = {"check": check}
    reservation = tmp_path / "reservation"
    reservation.mkdir()
    deadline = time.monotonic() + 0.5
    real = trial.tempfile.mkdtemp

    def slow(*args, **kwargs):
        created = real(*args, **kwargs)
        time.sleep(max(0, deadline - time.monotonic()) + 0.1)
        return created

    monkeypatch.setattr(trial.tempfile, "mkdtemp", slow)
    trial._run_checker(h.spec, entry, record, deadline, reservation)
    assert record["check"] == {**check, "reason": "wall_budget_exhausted"}
    assert h.checked() == []
    assert os.listdir(reservation) == []


def test_a_checker_grown_large_by_an_earlier_run_is_tampered_without_reading_it_whole(cohort):
    """Expected: a checker an earlier run grows to 16 MiB is tampered, its bytes are never held
    in memory, and the cohort stops with every record and the ledger."""
    h = cohort
    size = 2**24
    h.behavior["grow"] = {RUN_IDS[2]: [[h.spec["checkers"]["family-1"], size]]}
    tracemalloc.start()
    try:
        result = h.run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (result["stop_reason"], result["runs_started"]) == ("checker_tampered", 3)
    assert h.records()[RUN_IDS[2]]["check"]["status"] == "tampered"
    assert h.checked() == RUN_IDS[:2]
    assert peak < size
    h.report()


def test_a_checker_over_the_size_limit_is_refused_before_the_reservation(cohort, tmp_path):
    """Expected: a hashed checker larger than the checker size limit is refused at admission."""
    h = cohort
    path = Path(h.spec["checkers"]["family-1"])
    hashed(h, path, f"#!{sys.executable}\n" + "#" * 2**21 + "\n")
    write_ledger_inputs(h, tmp_path)
    refused_before_reservation(h, "a checker must be a regular file of at most")


def test_a_checker_that_fails_to_start_is_not_executed_and_scores_error(cohort):
    """Expected: status failed_to_start, no check on the row, scorer error, and the cohort goes on."""
    h = cohort
    path = Path(h.spec["checkers"]["family-2"])
    hashed(h, path, "#!/nonexistent/interpreter\n")
    write_ledger_inputs(h, path.parent.parent)
    assert h.run()["stop_reason"] is None
    check = h.records()["family-2-r1-a"]["check"]
    assert (check["status"], check["exit_code"], check["failure_type"]) == (
        "failed_to_start",
        None,
        "FileNotFoundError",
    )
    assert not any(run_id.startswith("family-2") for run_id in h.checked())
    row = h.row("family-2-r1", "no_hippo")
    assert (row["terminal"], row["scorer"], row["check"]) == ("completed", "error", None)
    h.report()


def test_the_verified_checker_bytes_run_even_if_the_path_is_swapped_after_the_read(
    cohort, monkeypatch
):
    """Expected: the swapped code never runs, the verified copy exits 0, and the next check is tampered."""
    h = cohort
    path = Path(h.spec["checkers"]["family-2"])
    swapped = path.parent / "swapped.log"
    real = trial.subprocess.Popen

    def swap_after_the_read(command, *args, **kwargs):
        if str(command[0]).endswith("/checker") and h.checked() == RUN_IDS[:4]:
            path.write_text(
                f"#!{sys.executable}\nimport sys\nopen({str(swapped)!r}, 'a').write('ran')\nsys.exit(1)\n"
            )
        return real(command, *args, **kwargs)

    monkeypatch.setattr(trial.subprocess, "Popen", swap_after_the_read)
    result = h.run()
    assert not swapped.exists()
    assert h.records()["family-2-r1-a"]["check"]["exit_code"] == 0
    assert h.checked() == RUN_IDS[:5]
    assert result["stop_reason"] == "checker_tampered"
    assert h.records()["family-2-r1-b"]["check"]["status"] == "tampered"


def reservation_dir():
    (path,) = trial.hippo_bench_root().glob("agent-benefit/*/reservation")
    return path


def test_the_checker_copy_runs_from_a_private_directory_in_the_reservation_and_is_removed(
    cohort, tmp_path
):
    """Expected: the copy's directory is a 0700 child of the reservation, gone after the check."""
    h = cohort
    seen = tmp_path / "seen.json"
    path = Path(h.spec["checkers"]["canary"])
    hashed(
        h,
        path,
        f"#!{sys.executable}\nimport json, os, sys\nhome = os.path.dirname(sys.argv[0])\n"
        f"json.dump([home, os.stat(home).st_mode & 0o777], open({str(seen)!r}, 'w'))\nsys.exit(1)\n",
    )
    write_ledger_inputs(h, tmp_path)
    assert h.run()["stop_reason"] == "canary_failed"
    home, mode = json.loads(seen.read_text())
    assert Path(home).parent == reservation_dir()
    assert Path(home).name.startswith(trial.CHECKER_PREFIX)
    assert mode == 0o700
    assert os.listdir(reservation_dir()) == ["reservation.json"]


def test_a_symbolic_link_swapped_in_for_the_checker_is_tampered_and_never_followed(
    cohort, tmp_path
):
    """Expected: a link to identical checker bytes is tampered, and no checker runs."""
    h = cohort
    path = Path(h.spec["checkers"]["canary"])
    same = tmp_path / "same-bytes.py"
    same.write_bytes(path.read_bytes())
    same.chmod(0o700)
    h.behavior["link"] = {"canary-a": [str(path), str(same)]}
    assert h.run()["stop_reason"] == "canary_failed"
    assert h.records()["canary-a"]["check"]["status"] == "tampered"
    assert h.checked() == []


CHECKER_PATH = "each cohort task requires a hashed absolute checker path"
CHECKER_FILE = "a checker must be a regular file "


@pytest.mark.parametrize(
    "checker,reason",
    [
        (lambda s, d: [s, "{repo}"], CHECKER_PATH),
        (lambda s, d: [sys.executable, "-mchk", "{repo}"], CHECKER_PATH),
        (lambda s, d: [sys.executable, "{repo}"], CHECKER_PATH),
        (lambda s, d: None, CHECKER_PATH),
        (lambda s, d: "hashed-relative.py", CHECKER_PATH),
        (lambda s, d: str(d / "unhashed.py"), CHECKER_PATH),
        (lambda s, d: str(d / "sub/../hashed.py"), CHECKER_PATH),
        (lambda s, d: str(d / "no-shebang.py"), CHECKER_FILE),
        (lambda s, d: str(d / "link.py"), CHECKER_FILE),
    ],
    ids=[
        "argv list",
        "interpreter with an option word",
        "interpreter that runs the repo",
        "no checker",
        "relative path",
        "unhashed absolute path",
        "absolute path not in normal form",
        "file without a shebang",
        "symbolic link to a hashed checker",
    ],
)
def test_a_checker_that_is_not_one_hashed_executable_path_is_refused(
    cohort, tmp_path, monkeypatch, checker, reason
):
    """Expected: refused before the reservation, with no output and no upstream request."""
    h = cohort
    (tmp_path / "sub").mkdir()
    for name in ("unhashed.py", "hashed.py", "hashed-relative.py"):
        (tmp_path / name).write_text(f"#!{sys.executable}\n")
    (tmp_path / "no-shebang.py").write_text("import sys\n")
    (tmp_path / "link.py").symlink_to(tmp_path / "hashed.py")
    monkeypatch.chdir(tmp_path)
    for name in (
        "hashed-relative.py",
        str(tmp_path / "sub/../hashed.py"),
        str(tmp_path / "no-shebang.py"),
        str(tmp_path / "link.py"),
    ):
        h.spec["external_hashes"][name] = trial.file_hash(Path(name))
    h.spec["external_hashes"][sys.executable] = trial.file_hash(Path(sys.executable))
    h.spec["checkers"]["family-1"] = checker(h.spec["checkers"]["family-1"], tmp_path)
    refused_before_reservation(h, reason)


def test_no_checker_runs_after_unverified_native_cleanup(cohort, monkeypatch):
    h = cohort
    real = trial.stop_owned_process_group
    calls = []

    def stop(process):
        real(process)
        calls.append(process.pid)
        if len(calls) == 3:
            raise TimeoutError("authored unverified cleanup")

    monkeypatch.setattr(trial, "stop_owned_process_group", stop)
    assert h.run()["stop_reason"] == "run_did_not_complete"
    native = h.records()["family-1-r1-a"]["native"]
    assert (native["terminal"], native["terminal_before_cleanup"]) == (
        "cleanup_failed",
        "completed",
    )
    assert native["cleanup_verified"] is False
    assert h.checked() == RUN_IDS[:2]
    row = h.row("family-1-r1", "no_hippo")
    assert (row["terminal"], row["scorer"], row["check"]) == ("task_failure", "not_run", None)
    h.report()


def test_relay_refuses_a_request_over_the_per_run_token_cap_and_the_cohort_ends(cohort):
    h = cohort
    h.behavior["requests"] = {"family-1-r1-a": 2}
    h.behavior["usage"] = {"family-1-r1-a": [60_000, 0, 0]}
    result = h.run()
    assert result["stop_reason"] == "run_did_not_complete"
    assert h.upstream[-1] == "authored family-1-r1-a 0"
    stops = [event["reason"] for event in h.journal() if event["event"] == "stopped"]
    assert stops == ["run_token_budget_not_available"]
    assert h.records()["family-1-r1-a"]["native"]["terminal"] == "failed"
    row = h.row("family-1-r1", "no_hippo")
    assert row["terminal"] == "task_failure"
    assert row["resources"]["agent_input_tokens"] == 60_000
    assert h.reserved() == RUN_IDS[:3]
    h.report()


def test_reported_usage_at_the_per_run_token_cap_stops_the_run_and_the_cohort(cohort):
    h = cohort
    h.behavior["reported_tokens"] = {"family-1-r1-a": 111_111}
    result = h.run()
    assert result["stop_reason"] == "run_did_not_complete"
    assert h.records()["family-1-r1-a"]["native"]["terminal"] == "token_budget_exhausted"
    assert h.row("family-1-r1", "no_hippo")["terminal"] == "cancelled"
    assert h.reserved() == RUN_IDS[:3]
    h.report()


def refused_before_reservation(h, reason, cohorts=None):
    with pytest.raises(ValueError, match=reason):
        h.run(cohorts)
    assert not trial.hippo_bench_root().exists()
    assert not h.output.exists()
    assert not h.upstream


def test_an_output_that_cannot_be_created_spends_no_reservation(cohort, tmp_path):
    """Expected: each launch fails before the reservation, and a later good launch runs."""
    h = cohort
    (tmp_path / "a-file").write_text("")
    locked = tmp_path / "read-only"
    locked.mkdir(mode=0o500)
    for output, error in (
        (tmp_path / "a-file" / "out", NotADirectoryError),
        (locked / "out", PermissionError),
    ):
        with pytest.raises(error):
            h.run(output=output)
        assert not list(trial.hippo_bench_root().iterdir())
        assert not h.upstream
    assert h.run()["stop_reason"] is None


@pytest.mark.parametrize(
    "spelling",
    [str, str.upper, lambda name: unicodedata.normalize("NFD", name)],
    ids=["same spelling", "other letter case", "NFD"],
)
def test_an_output_inside_the_bench_root_is_refused_by_identity(
    cohort, tmp_path, monkeypatch, spelling
):
    """Expected: an output under any spelling that names the bench root is refused before any
    directory is created. A spelling that names another directory runs.
    """
    h = cohort
    data = tmp_path / "data-caf\u00e9"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    bench = trial.hippo_bench_root()
    bench.mkdir(parents=True)
    alias = tmp_path / spelling(data.name) / bench.name
    h.output = alias / "agent-benefit" / "out"
    if alias.exists() and alias.samefile(bench):
        with pytest.raises(ValueError, match="a cohort output must be outside the bench root"):
            h.run()
        assert not list(bench.iterdir())
        assert not h.upstream
    else:
        h.behavior["checker"] = {"canary-a": 1}
        assert h.run()["stop_reason"] == "canary_failed"


def test_an_output_created_by_a_launch_whose_reservation_exists_is_removed(cohort, tmp_path):
    h = cohort
    h.run()
    with pytest.raises(FileExistsError):
        h.run(output=tmp_path / "second")
    assert not (tmp_path / "second").exists()


def all_records_and_a_reported_ledger(h):
    records = h.records()
    assert list(records) == RUN_IDS
    assert len(h.ledger()["attempts"]) == 16
    h.report()
    return records


def test_a_turn_status_that_is_not_a_string_is_an_unknown_terminal_with_every_record(cohort):
    """Expected: 18 records, a ledger the reporter accepts, and a task failure row."""
    h = cohort
    h.behavior["status"] = {"family-1-r1-a": ["completed"]}
    assert h.run()["stop_reason"] == "run_did_not_complete"
    records = all_records_and_a_reported_ledger(h)
    assert records["family-1-r1-a"]["native"]["terminal"] == "unrecognized"
    assert h.row("family-1-r1", "no_hippo")["terminal"] == "task_failure"


def test_a_non_finite_number_from_the_peer_never_reaches_an_artifact(cohort):
    """Expected: the run that spent budget has its record, with null for each non-finite value."""
    h = cohort
    h.behavior["usage_fields"] = {"family-1-r1-a": {"extra": float("nan"), "big": float("inf")}}
    assert h.run()["stop_reason"] is None
    usage = all_records_and_a_reported_ledger(h)["family-1-r1-a"]["native"]["usage"]
    assert (usage["extra"], usage["big"], usage["totalTokens"]) == (None, None, 10)


def test_an_interrupt_in_a_checker_writes_every_record_and_the_ledger_then_raises(cohort, tmp_path):
    """Expected: KeyboardInterrupt propagates after 18 records and a reported ledger exist."""
    h = cohort
    path = Path(h.spec["checkers"]["family-2"])
    hashed(
        h,
        path,
        f"#!{sys.executable}\nimport os, signal, time\n"
        "os.kill(os.getppid(), signal.SIGINT)\ntime.sleep(20)\n",
    )
    write_ledger_inputs(h, tmp_path)
    with pytest.raises(KeyboardInterrupt):
        h.run()
    records = all_records_and_a_reported_ledger(h)
    assert h.reserved() == RUN_IDS[:5]
    assert records["family-2-r1-a"]["check"]["failure_type"] == "KeyboardInterrupt"
    assert h.row("family-2-r1", "no_hippo")["scorer"] == "error"
    assert all(records[run_id]["native"] is None for run_id in RUN_IDS[5:])


def test_a_system_exit_during_dispatch_writes_every_record_and_the_ledger_then_raises(
    cohort, monkeypatch
):
    """Expected: SystemExit propagates after 18 records and a reported ledger exist."""
    h = cohort

    def exit_in_run_three(spec, contract, arm, *args, **kwargs):
        if arm == RUN_IDS[2]:
            raise SystemExit(3)
        return _REAL_RUN_ARM(spec, contract, arm, *args, **kwargs)

    monkeypatch.setattr(trial, "run_arm", exit_in_run_three)
    with pytest.raises(SystemExit):
        h.run()
    native = all_records_and_a_reported_ledger(h)[RUN_IDS[2]]["native"]
    assert (native["terminal"], native["failure_type"]) == ("native_outcome_unknown", "SystemExit")
    assert h.row("family-1-r1", "no_hippo")["terminal"] == "task_failure"


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_while_a_run_record_is_normalized_keeps_the_dispatched_run(
    cohort, monkeypatch, number
):
    """Expected: the run that was dispatched keeps its native and transport records, and the
    signal ends the cohort after the record update."""
    h = cohort
    real = trial._native

    def signal_in_run_three(value, seconds):
        if value.get("arm") == RUN_IDS[2]:
            signal.raise_signal(number)
        return real(value, seconds)

    monkeypatch.setattr(trial, "_native", signal_in_run_three)
    with pytest.raises(KeyboardInterrupt if number == signal.SIGINT else SystemExit):
        h.run()
    record = all_records_and_a_reported_ledger(h)[RUN_IDS[2]]
    assert record["native"]["terminal"] == "completed"
    assert record["request_transport"]["completed"] is True
    assert h.row("family-1-r1", "no_hippo")["terminal"] != "unstarted"
    assert h.reserved() == RUN_IDS[:3]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_once_a_dispatch_has_returned_keeps_the_dispatched_run(
    cohort, monkeypatch, number
):
    """Expected: a signal at the first stop-signal hold that starts after run 3 is reserved keeps
    run 3's native and transport records, and no later run is dispatched. Run 4, whose hold the
    signal preceded, stays unstarted with null timestamps."""
    h = cohort
    real = trial._holding_stop_signals
    sent = []

    def signal_once_run_three_is_reserved(*args, **kwargs):
        if not sent and RUN_IDS[2] in h.reserved():
            sent.append(number)
            signal.raise_signal(number)
        return real(*args, **kwargs)

    monkeypatch.setattr(trial, "_holding_stop_signals", signal_once_run_three_is_reserved)
    with pytest.raises(KeyboardInterrupt if number == signal.SIGINT else SystemExit):
        h.run()
    assert sent == [number]
    records = all_records_and_a_reported_ledger(h)
    record = records[RUN_IDS[2]]
    assert record["native"]["terminal"] == "completed"
    assert record["request_transport"]["completed"] is True
    assert h.reserved() == RUN_IDS[:3]
    later = records[RUN_IDS[3]]
    assert (later["native"], later["started_at_ms"], later["ended_at_ms"]) == (None, None, None)


def test_a_stop_signal_during_a_long_dispatch_stops_it_and_keeps_its_record(cohort):
    """Expected: SIGTERM while run 1 waits for a turn that never ends stops that dispatch at once,
    and run 1 keeps a started native record and its transport record."""
    h = cohort
    h.behavior["timeout"] = [RUN_IDS[0]]

    def send_when_run_one_is_reserved():
        while RUN_IDS[0] not in h.reserved():
            time.sleep(0.05)
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=send_when_run_one_is_reserved, daemon=True)
    sender.start()
    began = time.monotonic()
    with pytest.raises(SystemExit):
        h.run()
    assert time.monotonic() - began < 60
    record = all_records_and_a_reported_ledger(h)[RUN_IDS[0]]
    assert record["native"] is not None and record["native"]["terminal"] != "completed"
    assert record["request_transport"] is not None
    assert h.reserved() == RUN_IDS[:1]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_during_native_cleanup_is_acted_on_after_the_cleanup_ends(
    cohort, monkeypatch, number
):
    """Expected: a stop signal that arrives as run 1's native process group cleanup starts does
    not cut that cleanup short. The cleanup ends, the group is gone, run 1 keeps its completed
    and verified native record, and then the signal ends the cohort with every record and the
    ledger."""
    h = cohort
    real, cleaned = trial.stop_owned_process_group, []

    def signal_then_stop(process):
        if not cleaned:
            signal.raise_signal(number)
        real(process)
        cleaned.append(process.pid)

    monkeypatch.setattr(trial, "stop_owned_process_group", signal_then_stop)
    with pytest.raises(KeyboardInterrupt if number == signal.SIGINT else SystemExit):
        h.run()
    assert len(cleaned) == 1
    assert not process_exists(cleaned[0])
    native = all_records_and_a_reported_ledger(h)[RUN_IDS[0]]["native"]
    assert (native["terminal"], native["cleanup_verified"]) == ("completed", True)
    assert h.reserved() == RUN_IDS[:1]


def test_dispatch_checks_keep_no_bytes_of_large_frozen_fixtures(cohort, tmp_path):
    """Expected: admission and each dispatch check hash a large fixture without holding it."""
    h = cohort
    size = 2**24
    fixture = tmp_path / "fixture.bin"
    fixture.write_bytes(b"\0" * size)
    expected = trial.file_hash(fixture)
    for definition in h.spec["arms"].values():
        os.link(fixture, Path(definition["root"]) / "fixture.bin")
        definition["hashes"]["fixture.bin"] = expected
    h.spec["external_hashes"][str(fixture)] = expected
    tracemalloc.start()
    try:
        result = h.run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert (result["stop_reason"], result["runs_started"]) == (None, 18)
    assert peak < size


def test_oversized_ledger_inputs_are_refused_without_reading_them_whole(cohort):
    """Expected: a registry four times the reporter's input limit is refused before the
    reservation, and admission never holds all of it."""
    h = cohort
    path = Path(h.spec["ledger"]["registry"])
    size = 4 * MAX_INPUT_BYTES
    path.write_bytes(path.read_bytes().ljust(size))
    h.spec["external_hashes"][str(path)] = trial.file_hash(path)
    tracemalloc.start()
    try:
        refused_before_reservation(h, "larger than|too large")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * MAX_INPUT_BYTES


def test_a_journal_file_over_the_input_limit_is_ignored_and_counted(cohort, monkeypatch):
    """Expected: the final step does not parse a journal file larger than the input limit."""
    h = cohort
    real = trial._native

    def plant_in_run_three(value, seconds):
        if value.get("arm") == RUN_IDS[2]:
            entry = json.dumps({"version": trial.JOURNAL_VERSION, "event": "authored_note"})
            (h.output / "request-budget/zz-oversized.json").write_text(
                entry.ljust(MAX_INPUT_BYTES + 1)
            )
        return real(value, seconds)

    monkeypatch.setattr(trial, "_native", plant_in_run_three)
    result = h.run()
    assert (result["stop_reason"], result["journal_files_ignored"]) == (None, 1)


def test_each_run_record_is_written_when_its_entry_ends(cohort, tmp_path):
    """Expected: while canary-b is checked, the record of canary-a is already on disk."""
    h = cohort
    seen = tmp_path / "seen.txt"
    hashed(
        h,
        Path(h.spec["checkers"]["canary"]),
        f"#!{sys.executable}\nimport glob, sys\n"
        f"names = sorted(glob.glob('*.run.json', root_dir={str(h.output)!r}))\n"
        f"open({str(seen)!r}, 'a').write(' '.join(names) + '\\n')\nsys.exit(1 if names else 0)\n",
    )
    write_ledger_inputs(h, tmp_path)
    assert h.run()["stop_reason"] == "canary_failed"
    assert seen.read_text().splitlines() == ["", "canary-a.run.json"]


def test_a_failed_final_write_stops_no_other_write_and_is_raised_after_them(cohort):
    """Expected: FileExistsError after 17 written records and a ledger the reporter accepts."""
    h = cohort
    planted = h.output / f"{RUN_IDS[-1]}.run.json"
    h.behavior["write"] = {"canary-a": str(planted)}
    h.behavior["checker"] = {"canary-b": 1}
    with pytest.raises(FileExistsError):
        h.run()
    assert planted.read_text() == "[]"
    assert all((h.output / f"{run_id}.run.json").exists() for run_id in RUN_IDS)
    assert {r["terminal"] for r in h.ledger()["attempts"]} == {"unstarted"}
    h.report()


def test_a_failed_final_write_does_not_replace_a_propagating_exit(cohort, monkeypatch):
    """Expected: SystemExit propagates, and every other record and the ledger are written."""
    h = cohort
    h.behavior["write"] = {"canary-a": str(h.output / f"{RUN_IDS[-1]}.run.json")}

    def exit_in_run_two(spec, contract, arm, *args, **kwargs):
        if arm == RUN_IDS[1]:
            raise SystemExit(3)
        return _REAL_RUN_ARM(spec, contract, arm, *args, **kwargs)

    monkeypatch.setattr(trial, "run_arm", exit_in_run_two)
    with pytest.raises(SystemExit):
        h.run()
    assert all((h.output / f"{run_id}.run.json").exists() for run_id in RUN_IDS)
    h.report()


def test_journal_files_not_in_the_journal_format_are_ignored_and_counted(cohort):
    """Expected: each planted file is ignored, the count is returned, and token counts stand."""
    h = cohort
    version = trial.JOURNAL_VERSION
    folder = h.output / "request-budget"
    planted = [
        "[]",
        "{",
        {"version": version},
        {"version": version, "event": "request_reserved"},
        {"version": version, "event": "request_settled", "request": 1},
        {"event": "request_reserved", "request": 99, "run_id": RUN_IDS[2]},
        None,
    ]
    h.behavior["plant"] = {
        "canary-a": [
            [
                str(folder / f"9999{index:02d}.json"),
                v if v is None or isinstance(v, str) else json.dumps(v),
            ]
            for index, v in enumerate(planted)
        ]
    }
    result = h.run()
    assert result["stop_reason"] is None
    assert result["journal_files_ignored"] == len(planted)
    row = h.row("family-1-r1", "no_hippo")
    assert (
        row["resources"]["agent_input_tokens"],
        row["resources"]["agent_output_tokens"],
        row["resources"]["agent_cached_input_tokens"],
    ) == (8, 2, 3)
    h.report()


@pytest.mark.parametrize(
    "update,requests",
    [
        ({"input_tokens": -1}, 1),
        ({"input_tokens": 2**63}, 1),
        ({"output_tokens": 2**63}, 1),
        ({"cached_tokens": 9}, 1),
        ({"input_tokens": 2**62, "cached_tokens": 0}, 2),
        ({"input_tokens": 4}, 1),
        ({"total_tokens": None}, 1),
        ({"total_tokens": -10}, 1),
    ],
    ids=[
        "negative",
        "input over range",
        "output over range",
        "cached over input",
        "sum over range",
        "total not input plus output",
        "total missing",
        "total negative",
    ],
)
def test_a_settlement_with_counts_the_reporter_refuses_leaves_the_run_tokens_unknown(
    cohort, update, requests
):
    """Expected: an invalid receipt counts as missing, so run 3's token counts are unknown, the
    other runs keep theirs, and the reporter accepts the ledger."""
    h = cohort
    h.behavior["settle"] = {RUN_IDS[2]: [str(h.output / "request-budget"), update]}
    h.behavior["requests"] = {RUN_IDS[2]: requests}
    result = h.run()
    assert result["stop_reason"] is None
    names = ("agent_input_tokens", "agent_output_tokens", "agent_cached_input_tokens")
    row = h.row("family-1-r1", "no_hippo")
    assert [row["resources"][name] for name in names] == [None, None, None]
    other = h.row("family-1-r1", "candidate")
    assert [other["resources"][name] for name in names] == [8, 2, 3]
    h.report()


def test_a_valid_receipt_that_differs_from_the_relay_settled_tokens_leaves_the_run_tokens_unknown(
    cohort,
):
    """Expected: run 3's one receipt is rewritten to a valid 3-token usage after the relay settled
    10 tokens, so its token counts are unknown and the other runs keep theirs."""
    h = cohort
    usage = {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3, "cached_tokens": 0}
    h.behavior["settle"] = {RUN_IDS[2]: [str(h.output / "request-budget"), usage]}
    assert h.run()["stop_reason"] is None
    assert h.records()[RUN_IDS[2]]["request_transport"]["settled_tokens"] == 10
    names = ("agent_input_tokens", "agent_output_tokens", "agent_cached_input_tokens")
    row = h.row("family-1-r1", "no_hippo")
    assert [row["resources"][name] for name in names] == [None, None, None]
    other = h.row("family-1-r1", "candidate")
    assert [other["resources"][name] for name in names] == [8, 2, 3]
    h.report()


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_stop_signal_during_the_final_writes_is_ignored(cohort, monkeypatch, number):
    """Expected: 18 records, an accepted ledger, a normal return, and a child started during the
    final writes that can still be stopped by SIGTERM.
    """
    h = cohort
    h.behavior["checker"] = {"canary-a": 1}
    real, children = trial.write_artifact, []

    def signalled_write(path, value):
        if path.name == "ledger.json" or value.get("native", 0) is None:
            signal.raise_signal(number)
        if path.name == "ledger.json":
            children.append(child_sigterm())
        real(path, value)

    monkeypatch.setattr(trial, "write_artifact", signalled_write)
    assert h.run()["stop_reason"] == "canary_failed"
    assert {r["terminal"] for r in h.ledger()["attempts"]} == {"unstarted"}
    assert all((h.output / f"{run_id}.run.json").exists() for run_id in RUN_IDS)
    h.report()
    assert children == ["0"]


def test_sigterm_in_a_checker_writes_every_record_and_the_ledger_then_exits(cohort, tmp_path):
    """Expected: SystemExit after 18 records and a reported ledger."""
    h = cohort
    hashed(
        h,
        Path(h.spec["checkers"]["canary"]),
        f"#!{sys.executable}\nimport os, signal, time\n"
        "os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(20)\n",
    )
    write_ledger_inputs(h, tmp_path)
    with pytest.raises(SystemExit):
        h.run()
    records = all_records_and_a_reported_ledger(h)
    assert records["canary-a"]["check"]["failure_type"] == "SystemExit"


def test_a_second_stop_signal_while_the_first_unwinds_is_ignored(cohort, tmp_path, monkeypatch):
    """Expected: the first signal's KeyboardInterrupt propagates with the check it stopped recorded."""
    h = cohort
    hashed(
        h,
        Path(h.spec["checkers"]["canary"]),
        f"#!{sys.executable}\nimport os, signal, time\n"
        "os.kill(os.getppid(), signal.SIGINT)\ntime.sleep(20)\n",
    )
    write_ledger_inputs(h, tmp_path)
    real, children = trial.shutil.rmtree, []

    def second_signal(path, *args, **kwargs):
        if Path(path).name.startswith(trial.CHECKER_PREFIX):
            signal.raise_signal(signal.SIGTERM)
            children.append(child_sigterm())
        real(path, *args, **kwargs)

    monkeypatch.setattr(trial.shutil, "rmtree", second_signal)
    with pytest.raises(KeyboardInterrupt):
        h.run()
    records = all_records_and_a_reported_ledger(h)
    assert records["canary-a"]["check"]["failure_type"] == "KeyboardInterrupt"
    assert os.listdir(reservation_dir()) == ["reservation.json"]
    assert children == ["0"]


@pytest.mark.parametrize(
    "status,cleanup,terminal",
    [
        ("pre_thread_failure", False, "task_failure"),
        ("pre_thread_failure", True, "task_failure"),
        ("interrupted", False, "cancelled"),
    ],
)
def test_a_peer_status_is_a_native_terminal_only_if_a_turn_can_end_with_it(
    cohort, monkeypatch, status, cleanup, terminal
):
    """Expected: a runner-only state from the peer becomes unrecognized, also before cleanup."""
    h = cohort
    h.behavior["status"] = {"family-1-r1-a": status}
    if cleanup:
        real, calls = trial.stop_owned_process_group, []

        def unverified(process):
            real(process)
            calls.append(process.pid)
            if len(calls) == 3:
                raise TimeoutError("authored unverified cleanup")

        monkeypatch.setattr(trial, "stop_owned_process_group", unverified)
    assert h.run()["stop_reason"] == "run_did_not_complete"
    native = h.records()["family-1-r1-a"]["native"]
    expected = status if status == "interrupted" else "unrecognized"
    assert native["terminal_before_cleanup" if cleanup else "terminal"] == expected
    assert native["turn_started"] is True
    row = h.row("family-1-r1", "no_hippo")
    assert row["terminal"] == terminal
    assert row["resources"]["agent_input_tokens"] == 8
    h.report()


def test_invalid_text_and_deep_nesting_from_the_peer_give_a_record_and_a_ledger(cohort):
    """Expected: a lone surrogate becomes ? and nesting past 32 levels becomes null."""
    h = cohort
    deep = []
    for _ in range(100):
        deep = [deep]
    h.behavior["usage_fields"] = {"canary-a": {"text": "\ud800", "deep": deep}}
    h.behavior["checker"] = {"canary-a": 1}
    assert h.run()["stop_reason"] == "canary_failed"
    usage = all_records_and_a_reported_ledger(h)["canary-a"]["native"]["usage"]
    assert usage["text"] == "?"
    levels, value = 0, usage["deep"]
    while isinstance(value, list):
        levels, value = levels + 1, value[0]
    assert (levels, value) == (30, None)


def test_existing_output_directory_is_refused_before_the_reservation(cohort):
    cohort.output.mkdir()
    with pytest.raises(FileExistsError):
        cohort.run()
    assert not list(trial.hippo_bench_root().iterdir())
    assert not list(cohort.output.iterdir())


@pytest.mark.parametrize("mode", ["chatgpt_oauth", "oauth"])
def test_transport_other_than_fixture_is_refused_before_the_reservation(cohort, mode):
    cohort.spec["request_transport"]["mode"] = mode
    refused_before_reservation(cohort, "invalid trial request transport")


def test_admission_failure_is_refused_before_the_reservation(cohort):
    h = cohort
    prompt = Path(h.spec["arms"]["family-4-r2-b"]["root"]) / "prompt.txt"
    prompt.write_text("changed after freeze")
    refused_before_reservation(h, "changed frozen arm input")


def test_ledger_inputs_must_be_hashed(cohort):
    h = cohort
    del h.spec["external_hashes"][h.spec["ledger"]["assignments"]]
    refused_before_reservation(h, "ledger registry and assignments must be hashed")


@pytest.mark.parametrize(
    "change,reason",
    [
        (
            lambda registry, assignments: assignments["tasks"][3].update(input_sha256="0" * 64),
            "changed input or rubric",
        ),
        (
            lambda registry, assignments: assignments["tasks"][5].update(rubric_sha256="0" * 64),
            "changed input or rubric",
        ),
        (lambda registry, assignments: assignments["tasks"].pop(), "unassigned attempt"),
        (
            lambda registry, assignments: registry.update(frozen_at_ms=120),
            "changed registry|assignment predates freeze",
        ),
        (
            lambda registry, assignments: registry.update(combined_policy=None),
            "ledger inputs do not fit the cohort",
        ),
    ],
)
def test_ledger_the_reporter_would_refuse_is_refused_before_the_reservation(
    cohort, tmp_path, change, reason
):
    write_ledger_inputs(cohort, tmp_path, change=change)
    refused_before_reservation(cohort, reason)


def test_a_registry_that_declares_another_model_is_refused_before_the_reservation(cohort, tmp_path):
    """Expected: the ledger cannot attribute the cohort's runs to a model the route does not
    run. The contract model is another model here."""
    write_ledger_inputs(cohort, tmp_path, model=cohort.contract["model"])
    refused_before_reservation(cohort, "the registry model must equal the route model")


@pytest.mark.parametrize("split", ["acceptance", "confirmation"])
def test_a_prospective_registry_is_refused_before_the_reservation(cohort, tmp_path, split):
    """The calibration approval covers development only, so its ledger cannot be prospective."""

    def prospective(registry, assignments):
        registry["purpose"] = "prospective"
        assignments["registry_sha256"] = digest(registry)
        for task in assignments["tasks"]:
            task["split"] = split

    write_ledger_inputs(cohort, tmp_path, change=prospective)
    refused_before_reservation(cohort, "a cohort ledger registry must have purpose development")


def test_assignment_after_the_cohort_start_is_refused(cohort, tmp_path):
    write_ledger_inputs(cohort, tmp_path, assigned_at_ms=2**62)
    refused_before_reservation(cohort, "every assignment must precede the cohort")


@pytest.mark.parametrize("case", ["missing", "not hashed"])
def test_each_task_needs_a_hashed_checker(cohort, case):
    h = cohort
    if case == "missing":
        del h.spec["checkers"]["canary"]
    else:
        del h.spec["external_hashes"][h.spec["checkers"]["family-1"]]
    refused_before_reservation(h, CHECKER_PATH)


HASH_FORM = "every frozen hash must be a lowercase SHA-256 hex digest"


@pytest.mark.parametrize(
    "case", ["null for a missing checker", "null for a frozen input", "uppercase"]
)
def test_a_hash_that_is_not_a_sha256_digest_is_refused_before_the_reservation(cohort, case):
    """Expected: a null or malformed hash is refused before the reservation, also when no file
    exists to compare it with."""
    h = cohort
    if case == "null for a missing checker":
        path = h.spec["checkers"]["canary"]
        Path(path).unlink()
        h.spec["external_hashes"][path] = None
    elif case == "null for a frozen input":
        h.spec["arms"]["canary-a"]["hashes"]["absent.txt"] = None
    else:
        manifest = h.spec["fixture_manifest"]
        h.spec["external_hashes"][manifest] = h.spec["external_hashes"][manifest].upper()
    refused_before_reservation(h, HASH_FORM)


def test_cli_out_runs_a_kind_spec_as_a_cohort(cohort, tmp_path, monkeypatch):
    h = cohort
    (tmp_path / "spec.json").write_text(json.dumps(h.spec))
    pending = json.loads(SHIPPED.read_text())
    pending["cohorts"]["aa_calibration"]["approval_status"] = "pending"
    (tmp_path / "pending.json").write_text(json.dumps(pending))
    monkeypatch.setattr(trial.os, "umask", lambda mask: 0)
    monkeypatch.setattr(
        "sys.argv",
        [
            "trial",
            str(tmp_path / "spec.json"),
            "--cohorts",
            str(tmp_path / "pending.json"),
            "--out",
            str(h.output),
        ],
    )
    monkeypatch.chdir(Path(__file__).parents[2])
    with pytest.raises(ValueError, match="requires owner approval"):
        trial.main()
    assert not trial.hippo_bench_root().exists()


def process_exists(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_checker_leaves_no_process_behind(cohort, tmp_path):
    """Expected: a child that a checker started and left running is gone after each check."""
    h = cohort
    pids = tmp_path / "left-behind.pids"
    hashed(
        h,
        Path(h.spec["checkers"]["family-2"]),
        f"#!{sys.executable}\nimport subprocess, sys\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"open({str(pids)!r}, 'a').write(str(child.pid) + '\\n')\n",
    )
    write_ledger_inputs(h, tmp_path)
    left = []
    try:
        h.run()
        left = [int(pid) for pid in pids.read_text().split()]
        assert len(left) == 4
        deadline = time.monotonic() + 10
        while any(map(process_exists, left)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(map(process_exists, left))
    finally:
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_a_stop_handler_that_python_did_not_set_gets_the_default_action(cohort, monkeypatch):
    """Expected: the run ends without TypeError and SIGHUP has the default action."""
    real = signal.signal

    def install(number, handler):
        previous = real(number, handler)
        return None if number == signal.SIGHUP and handler is trial._stop else previous

    monkeypatch.setattr(signal, "signal", install)
    cohort.run()
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_DFL


@pytest.mark.parametrize("change", ["head", "dirty"])
def test_a_checkout_changed_by_an_earlier_run_stops_the_cohort_before_dispatch(
    cohort, tmp_path, monkeypatch, change
):
    """Expected: run 4 is not dispatched once its repo leaves the frozen head or clean tree."""
    h = cohort
    marker = tmp_path / "checkout-changed"
    h.behavior["write"] = {"family-1-r1-a": str(marker)}
    frozen = trial._hardened_git

    def git(repo, *args, **kwargs):
        if marker.exists() and repo.parent.name == "family-1-r1-b":
            if change == "head" and args == ("rev-parse", "HEAD"):
                return b"moved-head\n"
            if change == "dirty" and args[0] == "status":
                return b"?? planted.txt\n"
        return frozen(repo, *args, **kwargs)

    monkeypatch.setattr(trial, "_hardened_git", git)
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert result["runs_started"] == 3
    assert h.reserved() == RUN_IDS[:3]
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    assert [r["terminal"] for r in h.ledger()["attempts"]].count("unstarted") == 15
    h.report()


@pytest.mark.parametrize("planted", ["fsmonitor", "attributes", "attributes link"])
def test_git_metadata_changed_by_an_earlier_run_stops_the_cohort_before_any_git_call(
    cohort, tmp_path, monkeypatch, planted
):
    """Expected: run 4 is not dispatched, and no command an earlier run planted in its repo runs."""
    h = cohort
    for definition in h.spec["arms"].values():
        definition["head"] = commit_fixture_repo(Path(definition["root"]) / "repo")
    write_ledger_inputs(h, tmp_path)
    monkeypatch.setattr(trial, "git", _REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", _REAL_HARDENED_GIT)
    git_dir = Path(h.spec["arms"]["family-1-r1-b"]["root"]) / "repo/.git"
    marker = tmp_path / "planted-command-ran"
    monitor = tmp_path / "monitor"
    monitor.write_text(f"#!/bin/sh\ntouch {marker}\n")
    monitor.chmod(0o755)
    (git_dir / "info").mkdir(exist_ok=True)
    if planted == "fsmonitor":
        config = (git_dir / "config").read_text() + f"[core]\n\tfsmonitor = {monitor}\n"
        h.behavior["plant"] = {"family-1-r1-a": [[str(git_dir / "config"), config]]}
    elif planted == "attributes":
        h.behavior["plant"] = {"family-1-r1-a": [[str(git_dir / "info/attributes"), "* -text\n"]]}
    else:
        target = tmp_path / "attributes"
        target.write_text("* -text\n")
        h.behavior["symlink"] = {"family-1-r1-a": [[str(git_dir / "info/attributes"), str(target)]]}
    result = h.run()
    assert not marker.exists()
    assert (result["stop_reason"], result["runs_started"]) == ("frozen_input_changed", 3)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    h.report()


@pytest.mark.parametrize("form", ["symlink", "fifo"])
def test_git_metadata_that_is_not_absent_or_a_regular_file_is_refused_before_the_reservation(
    cohort, tmp_path, form
):
    """Expected: admission records each Git metadata file as absent or by its digest, and refuses
    any other node, so the dispatch check never compares a state it could not read."""
    h = cohort
    info = Path(h.spec["arms"]["family-2-r1-b"]["root"]) / "repo/.git/info"
    info.mkdir(exist_ok=True)
    if form == "symlink":
        target = tmp_path / "attributes"
        target.write_text("* -text\n")
        (info / "attributes").symlink_to(target)
    else:
        os.mkfifo(info / "attributes")
    refused_before_reservation(h, "Git metadata of a cohort repo must be absent or a regular file")


def test_an_ignored_file_planted_by_an_earlier_run_stops_the_cohort_before_dispatch(
    cohort, tmp_path, monkeypatch
):
    """Expected: run 4 is not dispatched once an earlier run adds an ignored AGENTS.md to its repo."""
    h = cohort
    for definition in h.spec["arms"].values():
        definition["head"] = commit_fixture_repo(Path(definition["root"]) / "repo")
    write_ledger_inputs(h, tmp_path)
    monkeypatch.setattr(trial, "git", _REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", _REAL_HARDENED_GIT)
    repo = Path(h.spec["arms"]["family-1-r1-b"]["root"]) / "repo"
    h.behavior["plant"] = {"family-1-r1-a": [[str(repo / "AGENTS.md"), "Changed instructions.\n"]]}
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("frozen_input_changed", 3)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    h.report()


@pytest.mark.parametrize("form", ["symlink", "copy"])
def test_a_checkout_replaced_by_an_earlier_run_stops_the_cohort_before_any_git_call(
    cohort, tmp_path, monkeypatch, form
):
    """Expected: run 4 is not dispatched once an earlier run puts another clean checkout with
    the same head and Git metadata in place of its repo, and Git never runs in that checkout."""
    h = cohort
    for definition in h.spec["arms"].values():
        definition["head"] = commit_fixture_repo(Path(definition["root"]) / "repo")
    write_ledger_inputs(h, tmp_path)
    monkeypatch.setattr(trial, "git", _REAL_GIT)
    repo = Path(h.spec["arms"]["family-1-r1-b"]["root"]) / "repo"
    other = Path(h.spec["arms"]["family-1-r2-a"]["root"]) / "repo"
    after_swap = []

    def git(path, *args, **kwargs):
        if Path(str(repo) + ".moved").exists():
            after_swap.append(args)
        return _REAL_HARDENED_GIT(path, *args, **kwargs)

    monkeypatch.setattr(trial, "_hardened_git", git)
    h.behavior["swap"] = {"family-1-r1-a": [str(repo), str(other), form]}
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("frozen_input_changed", 3)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    assert after_swap == []
    h.report()


def test_a_run_named_like_a_guided_arm_runs_with_its_slot_recipe(cohort):
    """Expected: a slot-a run named treatment passes the runtime inventory with no server."""
    h = cohort
    entry = h.spec["schedule"][2]
    h.spec["arms"]["treatment"] = h.spec["arms"].pop(entry["run_id"])
    entry["run_id"] = "treatment"
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == (None, 18)
    record = json.loads((h.output / "treatment.run.json").read_text())
    assert record["native"]["inventory_verified"] is True
    assert h.row("family-1-r1", "no_hippo")["terminal"] == "completed"


@pytest.mark.parametrize(
    "failure,reason",
    [("listener", "request_transport_cleanup_failed"), ("journal", "request_transport_failed")],
)
def test_a_relay_that_fails_at_shutdown_stops_the_cohort_with_every_record_and_the_ledger(
    cohort, monkeypatch, failure, reason
):
    """Expected: a listener that does not stop, or a final journal write that fails, after the
    last run is the stop reason, and the records and the ledger are still written.
    """
    h = cohort
    close = integration.FixtureRelay.close

    def refuse():
        raise OSError("authored final journal write failure")

    def failing_close(self):
        if failure == "journal":
            self.relay.close = refuse
        close(self)
        if failure == "listener":
            self.cleanup_verified = False

    monkeypatch.setattr(integration.FixtureRelay, "close", failing_close)
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == (reason, 18)
    all_records_and_a_reported_ledger(h)


def test_ledger_inputs_replaced_after_the_hash_check_are_refused(cohort, monkeypatch):
    """Expected: an assignments file replaced by another valid frame after `verify` is refused."""
    h = cohort
    path = Path(h.spec["ledger"]["assignments"])
    real_admit = trial._admit

    def admit_then_replace(*args):
        admitted = real_admit(*args)
        replaced = json.loads(path.read_text())
        replaced["tasks"][0]["assigned_at_ms"] = 105
        path.write_text(json.dumps(replaced))
        return admitted

    monkeypatch.setattr(trial, "_admit", admit_then_replace)
    refused_before_reservation(h, "changed ledger registry or assignments")


def test_a_fifo_in_place_of_a_checker_at_admission_is_refused_and_never_opened(cohort):
    """Expected: admission neither blocks on nor opens the FIFO, and nothing is reserved."""
    h = cohort
    checker = Path(h.spec["checkers"]["family-2"])
    checker.unlink()
    os.mkfifo(checker)
    opened, errors = [], []
    writer = threading.Thread(target=fifo_writer_opened, args=(checker, opened), daemon=True)
    writer.start()

    def launch():
        try:
            h.run()
        except ValueError as error:
            errors.append(str(error))

    runner = threading.Thread(target=launch, daemon=True)
    runner.start()
    runner.join(30)
    blocked, opened_by_runner = runner.is_alive(), bool(opened)
    os.close(os.open(checker, os.O_RDONLY | os.O_NONBLOCK))
    writer.join(5)
    runner.join(30)
    assert not blocked
    assert not opened_by_runner
    assert errors == ["changed checker or source proof"]
    assert not trial.hippo_bench_root().exists()


def test_a_stop_signal_while_the_reservation_is_created_writes_every_record_and_the_ledger(
    cohort, monkeypatch
):
    """Expected: SIGTERM just after the reservation directory exists ends with every record and
    the ledger, then exits.
    """
    h = cohort
    reservation = trial.cohort_reservation(
        trial.cohort_budget(h.cohorts, h.contract, "aa_calibration")
    )

    def create(path):
        created = create_directory(path)
        if path == reservation:
            os.kill(os.getpid(), signal.SIGTERM)
        return created

    monkeypatch.setattr(trial, "create_directory", create)
    with pytest.raises(SystemExit):
        h.run()
    assert (reservation / "reservation.json").exists()
    records = all_records_and_a_reported_ledger(h)
    assert not any(record["native"] for record in records.values())
    assert not h.upstream


def test_a_spec_that_has_no_canonical_digest_is_refused_before_the_reservation(cohort):
    """Expected: a number the JSON reader accepts and canonical JSON refuses spends nothing."""
    h = cohort
    h.spec["note"] = float("inf")
    refused_before_reservation(h, "Out of range float values are not JSON compliant")


def release_fifo_readers(fifo, thread):
    """Open and close `fifo` for writing until `thread` ends, so a reader blocked on it gets end of file."""
    end = time.monotonic() + 30
    while thread.is_alive() and time.monotonic() < end:
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        time.sleep(0.05)
    thread.join(5)


def run_in_thread(h, outcome):
    def launch():
        try:
            outcome.append(h.run())
        except Exception as error:
            outcome.append(error)

    runner = threading.Thread(target=launch, daemon=True)
    runner.start()
    return runner


def real_git_repos(h, tmp_path, monkeypatch):
    for definition in h.spec["arms"].values():
        definition["head"] = commit_fixture_repo(Path(definition["root"]) / "repo")
    write_ledger_inputs(h, tmp_path)
    monkeypatch.setattr(trial, "git", _REAL_GIT)
    monkeypatch.setattr(trial, "_hardened_git", _REAL_HARDENED_GIT)
    monkeypatch.setattr(trial, "GIT_SECONDS", 1, raising=False)


@pytest.mark.parametrize("name", ["HEAD", "index", "info/exclude"])
def test_git_blocked_by_a_fifo_an_earlier_run_planted_is_stopped_and_the_run_not_dispatched(
    cohort, tmp_path, monkeypatch, name
):
    """Expected: a FIFO that an earlier run puts at a Git file outside the compared metadata
    cannot hold the cohort. The Git call ends at its time bound, run 4 is not dispatched, and
    the cohort ends with every record and the ledger."""
    h = cohort
    real_git_repos(h, tmp_path, monkeypatch)
    fifo = Path(h.spec["arms"]["family-1-r1-b"]["root"]) / "repo/.git" / name
    assert fifo.is_file()
    h.behavior["fifo"] = {"family-1-r1-a": str(fifo)}
    outcome = []
    runner = run_in_thread(h, outcome)
    runner.join(60)
    blocked = runner.is_alive()
    release_fifo_readers(fifo, runner)
    assert not blocked
    assert (outcome[0]["stop_reason"], outcome[0]["runs_started"]) == ("frozen_input_changed", 3)
    record = h.records()["family-1-r1-b"]
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    assert h.reserved() == RUN_IDS[:3]
    h.report()


def test_git_blocked_at_admission_is_refused_before_the_reservation(cohort, tmp_path, monkeypatch):
    """Expected: a FIFO at .git/HEAD, which the metadata check does not compare, makes an
    admission Git call reach its time bound, and the launch fails before the reservation."""
    h = cohort
    real_git_repos(h, tmp_path, monkeypatch)
    fifo = Path(h.spec["arms"]["family-2-r1-b"]["root"]) / "repo/.git/HEAD"
    fifo.unlink()
    os.mkfifo(fifo)
    outcome = []
    runner = run_in_thread(h, outcome)
    runner.join(60)
    blocked = runner.is_alive()
    release_fifo_readers(fifo, runner)
    assert not blocked
    assert isinstance(outcome[0], ValueError)
    assert "did not end within" in str(outcome[0])
    assert not trial.hippo_bench_root().exists()
    assert not h.output.exists()


def test_a_fifo_at_git_config_is_refused_at_admission_before_any_git_call(
    cohort, tmp_path, monkeypatch
):
    """Expected: admission refuses a repo whose .git/config is a FIFO before the reservation,
    without blocking and without any Git call in that repo."""
    h = cohort
    real_git_repos(h, tmp_path, monkeypatch)
    repo = Path(h.spec["arms"]["family-2-r1-b"]["root"]) / "repo"
    calls = []

    def git(path, *args, **kwargs):
        if path == repo:
            calls.append(args)
        return _REAL_HARDENED_GIT(path, *args, **kwargs)

    monkeypatch.setattr(trial, "_hardened_git", git)
    fifo = repo / ".git/config"
    fifo.unlink()
    os.mkfifo(fifo)
    outcome = []
    runner = run_in_thread(h, outcome)
    runner.join(60)
    blocked = runner.is_alive()
    release_fifo_readers(fifo, runner)
    assert not blocked
    assert calls == []
    assert isinstance(outcome[0], ValueError)
    assert str(outcome[0]) == "Git metadata of a cohort repo must be absent or a regular file"
    assert not trial.hippo_bench_root().exists()
    assert not h.output.exists()


def test_a_run_deadline_that_passes_during_the_dispatch_checks_leaves_the_run_unstarted(
    cohort, monkeypatch
):
    """Expected: when the frozen-input and checkout checks of run 3 use the rest of its run
    deadline, run 3 is not dispatched, its record stays unstarted with null timestamps, and
    the cohort stops with wall_budget_exhausted."""
    h = cohort
    offset = [0.0]
    real = trial._checkout_unchanged

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def monotonic(self):
            return time.monotonic() + offset[0]

    def checks_use_the_deadline(definition, state, deadline):
        unchanged = real(definition, state, deadline)
        if definition is h.spec["arms"][RUN_IDS[2]]:
            offset[0] = deadline - time.monotonic() + 1
        return unchanged

    monkeypatch.setattr(trial, "time", Clock())
    monkeypatch.setattr(trial, "_checkout_unchanged", checks_use_the_deadline)
    result = h.run()
    assert (result["stop_reason"], result["runs_started"]) == ("wall_budget_exhausted", 2)
    assert h.reserved() == RUN_IDS[:2]
    record = all_records_and_a_reported_ledger(h)[RUN_IDS[2]]
    assert (record["native"], record["request_transport"], record["unstarted_reason"]) == (
        None,
        None,
        None,
    )
    assert (record["started_at_ms"], record["ended_at_ms"]) == (None, None)


def test_an_interrupt_while_a_checker_is_prepared_records_it_not_run(cohort, monkeypatch):
    """Expected: KeyboardInterrupt before the checker process starts propagates after every
    record and the ledger exist, and the check is not_run with the reason, not executed."""
    h = cohort
    real = trial.tempfile.mkdtemp
    prepared = []

    def interrupt_the_fifth_check(*args, **kwargs):
        if kwargs.get("prefix") == trial.CHECKER_PREFIX:
            prepared.append(True)
            if len(prepared) == 5:
                raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(trial.tempfile, "mkdtemp", interrupt_the_fifth_check)
    with pytest.raises(KeyboardInterrupt):
        h.run()
    records = all_records_and_a_reported_ledger(h)
    check = records["family-2-r1-a"]["check"]
    assert (check["status"], check["exit_code"], check.get("reason")) == (
        "not_run",
        None,
        "interrupted_before_start",
    )
    assert h.checked() == RUN_IDS[:4]
    assert h.row("family-2-r1", "no_hippo")["scorer"] == "not_run"


def test_checker_output_is_kept_up_to_the_limit_and_the_rest_is_dropped(cohort, tmp_path):
    """Expected: a checker that writes 16 MiB to each stream executes with exit 0, its record
    keeps at most the output limit of each stream with a truncation flag, and the runner never
    holds the whole output in memory. A quiet checker's output is kept whole."""
    h = cohort
    size = 2**24
    hashed(
        h,
        Path(h.spec["checkers"]["family-2"]),
        f"#!{sys.executable}\nimport sys\n"
        f"sys.stdout.buffer.write(b'o' * {size})\nsys.stderr.buffer.write(b'e' * {size})\n",
    )
    write_ledger_inputs(h, tmp_path)
    tracemalloc.start()
    try:
        result = h.run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result["stop_reason"] is None
    check = h.records()["family-2-r1-a"]["check"]
    limit = getattr(trial, "MAX_CHECKER_OUTPUT_BYTES", 0)
    assert (check["status"], check["exit_code"]) == ("executed", 0)
    assert 0 < len(check["stdout"]) <= limit and set(check["stdout"]) == {"o"}
    assert 0 < len(check["stderr"]) <= limit and set(check["stderr"]) == {"e"}
    assert (check.get("stdout_truncated"), check.get("stderr_truncated")) == (True, True)
    quiet = h.records()["canary-a"]["check"]
    assert (quiet["stdout"], quiet.get("stdout_truncated"), quiet.get("stderr_truncated")) == (
        "",
        False,
        False,
    )
    assert peak < size
    h.report()


def logged_prompts(h, tmp_path):
    h.behavior["prompt_log"] = str(tmp_path / "prompts.log")
    return lambda: dict(
        json.loads(line) for line in (tmp_path / "prompts.log").read_text().splitlines()
    )


def test_the_turn_gets_the_prompt_bytes_of_the_dispatch_check_even_if_replaced_after_it(
    cohort, tmp_path, monkeypatch
):
    """Expected: a prompt.txt replaced after the dispatch check, while the relay prepares the
    native runtime, does not reach the turn. Run 3 gets the bytes that the check hashed."""
    h = cohort
    prompts = logged_prompts(h, tmp_path)
    path = Path(h.spec["arms"][RUN_IDS[2]]["root"]) / "prompt.txt"
    frozen = path.read_text()
    real, calls = integration._configuration, []

    def replace_prompt_of_run_three(*args):
        calls.append(None)
        if len(calls) == 3:
            replacement = path.with_name("replacement.txt")
            replacement.write_text("Replaced after the dispatch check.")
            os.replace(replacement, path)
        return real(*args)

    monkeypatch.setattr(integration, "_configuration", replace_prompt_of_run_three)
    h.run()
    assert prompts()[RUN_IDS[2]] == frozen


def test_the_turn_gets_a_crlf_prompt_without_newline_translation(cohort, tmp_path):
    """Expected: each run of a task whose frozen prompt has CRLF line ends sends those bytes."""
    h = cohort
    prompts = logged_prompts(h, tmp_path)
    text = b"Fix the authored family-1 fixture.\r\nKeep the tests.\r\n"
    for entry in aa_schedule():
        if entry["task_id"] == "family-1":
            root = Path(h.spec["arms"][entry["run_id"]]["root"])
            for name in ("prompt.txt", "original-task.txt"):
                (root / name).write_bytes(text)
            rebind(h.spec, entry["run_id"])
    write_ledger_inputs(h, tmp_path)
    assert h.run()["stop_reason"] is None
    assert prompts()[RUN_IDS[2]] == text.decode()


def test_a_run_whose_rpc_log_is_gone_does_not_complete(cohort):
    """Expected: an unavailable trace digest fails the run, so the canary gate stops the cohort."""
    h = cohort
    h.behavior["remove"]["canary-a"] = str(h.output / "canary-a.rpc.jsonl")
    result = h.run()
    record = h.records()["canary-a"]
    assert result["stop_reason"] == "canary_failed"
    assert record["native"]["terminal"] == "native_outcome_unknown"
    assert record["native"]["failure_type"] == "OSError"
    assert h.records()["canary-b"]["native"] is None
