"""Run an admitted A/A cohort over the ChatGPT OAuth route with a mocked upstream.

The authored stdio peer stands in for Codex: it reads the login through the private
Codex home and sends it as its own authorization header. No request leaves the process.
"""

import json
import os
import secrets
import socket
import tomllib
from pathlib import Path

import httpx
import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench import agent_benefit_trial_relay as integration
from hippo_brain.bench.agent_benefit_transport import OAUTH_RESPONSES_URL, ResponsesRelay
from tests.test_trial_cohort_admission import (  # noqa: F401
    ROUTE_MODEL,
    aa_trial,
    isolate_paths,
    identity,
    oauth_transport,
    read_spy,
)
from tests.test_trial_cohort_run import (  # noqa: F401
    _REAL_HARDENED_GIT,
    RUN_IDS,
    cohort,
    real_git_repos,
    stop_signal_handlers_restored,
)
from tests.test_agent_benefit_transport import mock_upstream_client
from tests.test_trial_transport_runtime import Body


@pytest.fixture
def oauth(cohort, tmp_path, monkeypatch):  # noqa: F811
    h = cohort
    h.login = tmp_path / "login"
    oauth_transport(h.spec, h.login)
    h.token = "oauth-sentinel-" + secrets.token_hex(16)
    h.account = "account-sentinel-" + secrets.token_hex(8)
    h.auth = json.dumps({"tokens": {"access_token": h.token, "account_id": h.account}})
    (h.login / "auth.json").write_text(h.auth)
    h.model, h.sent, h.configs = ROUTE_MODEL, [], []

    def upstream(request):
        h.sent.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "account": request.headers.get("chatgpt-account-id"),
                "last_event": h.journal()[-1]["event"],
            }
        )
        response = {
            "id": f"oauth-{len(h.sent)}",
            "status": "completed",
            "model": h.model,
            "usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
        }
        wire = (
            "event: response.completed\ndata: "
            + json.dumps({"type": "response.completed", "response": response})
            + "\n\n"
        ).encode()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Body(wire))

    monkeypatch.setattr(integration, "ResponsesRelay", ResponsesRelay)
    mock_upstream_client(monkeypatch, upstream)
    configuration = integration._configuration

    def captured(*args):
        h.configs.append(configuration(*args))
        return h.configs[-1]

    monkeypatch.setattr(integration, "_configuration", captured)
    resolve = socket.getaddrinfo

    def loopback_only(host, *args, **kwargs):
        if host not in {"127.0.0.1", "localhost"}:
            raise OSError("network access is not available in this test")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", loopback_only)
    return h


def written_bytes(root, skip):
    """Every regular file under `root` except `skip`, read without following links."""
    for path in root.rglob("*"):
        if path.is_relative_to(skip) or path.is_symlink() or not path.is_file():
            continue
        yield path, path.read_bytes()


def test_cohort_forwards_the_client_login_to_the_fixed_url_and_writes_it_nowhere(
    oauth, tmp_path, capfd
):
    h = oauth
    startup = tmp_path / "startup.log"
    h.behavior["startup_log"] = str(startup)
    result = h.run()
    assert result["stop_reason"] is None
    assert result["runs_started"] == 18
    assert h.reserved() == RUN_IDS
    assert len(h.sent) == 18
    assert {json.dumps(json.loads(line)[1]) for line in startup.read_text().splitlines()} == {
        json.dumps(
            [
                ["GET", "/models?client_version=0.0.0", 404],
                ["GET", "/wham/usage", 404],
                ["POST", "/codex/analytics-events", 404],
            ]
        )
    }
    assert result["request_transport"]["backend_sink_requests"] == 36
    assert all(
        sent
        == {
            "url": OAUTH_RESPONSES_URL,
            "authorization": "Bearer " + h.token,
            "account": h.account,
            "last_event": "request_reserved",
        }
        for sent in h.sent
    )
    relay = result["request_transport"]
    assert relay["mode"] == "chatgpt_oauth"
    assert (relay["state"]["transport_mode"], relay["state"]["upstream"]) == (
        "chatgpt_oauth",
        OAUTH_RESPONSES_URL,
    )
    assert relay["state"]["settled_tokens"] == 180
    assert all(r["request_transport"]["settled_tokens"] == 10 for r in h.records().values())
    route = {"mode": "chatgpt_oauth", "model": ROUTE_MODEL}
    assert h.ledger()["route"] == route
    assert all(r["route"] == route for r in h.records().values())
    for raw in h.configs:
        config = tomllib.loads(raw.decode())
        provider = config["model_providers"][config["model_provider"]]
        assert provider["requires_openai_auth"] is True
        assert (provider["request_max_retries"], provider["stream_max_retries"]) == (0, 0)
        assert provider["base_url"].startswith("http://127.0.0.1:")
        backend = config["chatgpt_base_url"]
        assert backend.startswith("http://127.0.0.1:") and backend.endswith("/backend-api/")
        assert backend.split("/")[2] != provider["base_url"].split("/")[2]
        assert config["analytics"] == {"enabled": False}
        assert config["web_search"] == "disabled"
    assert (h.login / "auth.json").read_text() == h.auth
    for definition in h.spec["arms"].values():
        assert not list((Path(definition["root"]) / "request-transport").iterdir())
    captured = capfd.readouterr()
    for secret in (h.token, h.account):
        assert secret not in captured.out + captured.err
        for path, raw in written_bytes(tmp_path, h.login):
            assert secret.encode() not in raw, path


def test_rerouted_model_on_the_oauth_route_stops_the_cohort(oauth):
    h = oauth
    h.model = "another-model"
    result = h.run()
    assert result["stop_reason"] == "canary_failed"
    assert len(h.sent) == 1
    assert h.reserved() == ["canary-a"]
    assert result["request_transport"]["state"]["reason"] == "response_model_changed"
    assert h.records()["canary-b"]["native"] is None


def test_an_empty_login_token_sends_nothing_upstream(oauth):
    h = oauth
    (h.login / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "", "account_id": h.account}})
    )
    result = h.run()
    assert result["stop_reason"] == "canary_failed"
    assert h.sent == []
    assert result["request_transport"]["state"]["transport_failure"] == "oauth_header_required"


def test_a_changed_login_file_stops_the_cohort_before_the_next_dispatch(oauth):
    """Expected: the dispatch check compares the login file's lstat state with admission."""
    h = oauth
    h.behavior["remove"]["canary-b"] = str(h.login / "auth.json")
    result = h.run()
    records = h.records()
    assert result["stop_reason"] == "frozen_input_changed"
    assert records["canary-b"]["request_transport"]["completed"] is True
    assert records[RUN_IDS[2]]["unstarted_reason"] == "frozen_input_changed"
    assert records[RUN_IDS[2]]["native"] is None
    assert h.reserved() == ["canary-a", "canary-b"]
    assert len(h.sent) == 2


def test_a_login_file_replaced_during_admission_is_refused(oauth, monkeypatch):
    """Expected: admission keeps the login view it read first, so a replacement is refused."""
    h = oauth
    probe = trial.codex_version

    def replace_login(*args, **kwargs):
        replace(h.login / "auth.json")
        return probe(*args, **kwargs)

    monkeypatch.setattr(trial, "codex_version", replace_login)
    with pytest.raises(ValueError, match="the OAuth login changed during admission"):
        h.run()
    assert not trial.hippo_bench_root().exists() or not list(trial.hippo_bench_root().iterdir())
    assert not h.output.exists()


def test_a_login_file_replaced_after_admission_is_refused_before_the_reservation(
    oauth, monkeypatch
):
    """Expected: run_cohort uses the route that verify admitted and rechecks it before the
    reservation, so a file replaced while the ledger inputs are checked is refused."""
    h = oauth
    inputs = trial._cohort_ledger_inputs

    def replace_login(*args):
        replace(h.login / "auth.json")
        return inputs(*args)

    monkeypatch.setattr(trial, "_cohort_ledger_inputs", replace_login)
    with pytest.raises(ValueError, match="the OAuth login changed after admission"):
        h.run()
    assert not list(trial.hippo_bench_root().iterdir())
    assert not h.output.exists()
    assert h.sent == []


def test_a_login_file_replaced_during_the_version_probe_is_not_dispatched(oauth, monkeypatch):
    """Expected: the login is checked after the Codex version probe, just before dispatch."""
    h = oauth
    probe, calls = trial.codex_version, []

    def replace_during_third_dispatch_probe(*args, **kwargs):
        calls.append(None)
        if len(calls) == 4:
            replace(h.login / "auth.json")
        return probe(*args, **kwargs)

    monkeypatch.setattr(trial, "codex_version", replace_during_third_dispatch_probe)
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert h.records()[RUN_IDS[2]]["unstarted_reason"] == "frozen_input_changed"
    assert h.reserved() == RUN_IDS[:2]


@pytest.mark.parametrize(
    "behavior,change",
    [
        (
            "hardlink",
            lambda login: [[str(login.with_name("second-name.json")), str(login / "auth.json")]],
        ),
        ("chmod", lambda login: [[str(login), 0o750]]),
        ("chmod", lambda login: [[str(login / "auth.json"), 0o640]]),
        ("swap", lambda login: [str(login), str(login) + ".moved", "symlink"]),
    ],
)
def test_a_login_home_or_file_changed_by_a_run_stops_the_cohort(oauth, behavior, change):
    """Expected: each dispatch revalidates the login home and file, not only the file."""
    h = oauth
    h.behavior.setdefault(behavior, {})["canary-b"] = change(h.login)
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert h.records()[RUN_IDS[2]]["unstarted_reason"] == "frozen_input_changed"
    assert h.reserved() == RUN_IDS[:2]


def replace(path):
    """Put an authored dummy with a new inode at `path`, with the same mode and owner.

    The new file exists before the old one goes, so its inode cannot be the old one.
    """
    new = path.with_name(path.name + ".new")
    new.write_text("{}")
    new.chmod(0o600)
    os.replace(new, path)


def link_in_place(path, target):
    """Replace `path` with a symbolic link to `target` in one rename."""
    link = path.with_name(path.name + ".link")
    link.symlink_to(target)
    os.replace(link, path)


def test_a_checker_swapped_for_a_link_to_the_login_during_the_probe_is_not_read(oauth, monkeypatch):
    """Expected: the shared reader refuses the login file at the point of use."""
    h = oauth
    reads = read_spy(monkeypatch)
    probe = trial.codex_version

    def swap_during_probe(*args, **kwargs):
        link_in_place(Path(h.spec["checkers"]["family-1"]), h.login / "auth.json")
        return probe(*args, **kwargs)

    monkeypatch.setattr(trial, "codex_version", swap_during_probe)
    with pytest.raises(ValueError, match="changed checker or source proof"):
        h.run()
    assert identity(h.login / "auth.json") not in reads
    assert not h.output.exists()


def test_a_ledger_input_swapped_for_a_link_after_admission_is_not_read(oauth, monkeypatch):
    h = oauth
    reads = read_spy(monkeypatch)
    admit = trial._admit

    def swap_after_admission(*args):
        admitted = admit(*args)
        link_in_place(Path(h.spec["ledger"]["registry"]), h.login / "auth.json")
        return admitted

    monkeypatch.setattr(trial, "_admit", swap_after_admission)
    with pytest.raises(ValueError, match="changed ledger registry or assignments"):
        h.run()
    assert identity(h.login / "auth.json") not in reads
    assert not h.output.exists()


def test_a_hard_link_to_the_login_at_a_frozen_input_is_not_read_at_dispatch(oauth, monkeypatch):
    """Expected: run 3's dispatch check refuses a prompt that a run replaced with a hard link
    to the login file, without reading it, and the cohort stops."""
    h = oauth
    reads = read_spy(monkeypatch)
    prompt = Path(h.spec["arms"][RUN_IDS[2]]["root"]) / "prompt.txt"
    h.behavior["remove"]["canary-b"] = str(prompt)
    h.behavior["hardlink"] = {"canary-b": [[str(prompt), str(h.login / "auth.json")]]}
    login = identity(h.login / "auth.json")
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert h.records()[RUN_IDS[2]]["unstarted_reason"] == "frozen_input_changed"
    assert login not in reads


def test_a_login_linked_into_a_later_git_directory_stops_the_cohort_before_git_runs(
    oauth, tmp_path, monkeypatch
):
    """Expected: an earlier run that hard-links the login into a later checkout's
    .git/info/exclude stops the cohort at that entry's first check, before any Git call on
    its repo, and the login is never read."""
    h = oauth
    real_git_repos(h, tmp_path, monkeypatch)
    repo = Path(h.spec["arms"][RUN_IDS[2]]["root"]) / "repo"
    exclude = repo / ".git/info/exclude"
    h.behavior["remove"]["canary-b"] = str(exclude)
    h.behavior["hardlink"] = {"canary-b": [[str(exclude), str(h.login / "auth.json")]]}
    login = identity(h.login / "auth.json")
    reads, after_link = read_spy(monkeypatch), []

    def git(path, *args, **kwargs):
        if path == repo and exclude.exists() and identity(exclude) == login:
            after_link.append(args)
        return _REAL_HARDENED_GIT(path, *args, **kwargs)

    monkeypatch.setattr(trial, "_hardened_git", git)
    result = h.run()
    assert result["stop_reason"] == "frozen_input_changed"
    assert h.records()[RUN_IDS[2]]["unstarted_reason"] == "frozen_input_changed"
    assert h.reserved() == RUN_IDS[:2]
    assert after_link == []
    assert login not in reads


def test_a_login_replaced_while_the_runtime_is_prepared_leaves_the_entry_unstarted(
    oauth, monkeypatch
):
    """Expected: the login is checked again after the private home and its link exist,
    immediately before the native client starts."""
    h = oauth
    configuration, calls = integration._configuration, []

    def replace_for_run_three(*args):
        calls.append(None)
        if len(calls) == 3:
            replace(h.login / "auth.json")
        return configuration(*args)

    monkeypatch.setattr(integration, "_configuration", replace_for_run_three)
    result = h.run()
    record = h.records()[RUN_IDS[2]]
    assert result["stop_reason"] == "frozen_input_changed"
    assert (record["native"], record["unstarted_reason"]) == (None, "frozen_input_changed")
    assert record["request_transport"]["native_call_attempted"] is False
    assert len(h.sent) == 2
