"""Authored transport admission cases. No native client, listener or inference."""

import copy
import json
import tomllib
from pathlib import Path

import pytest

from hippo_brain.bench import agent_benefit_trial as trial
from hippo_brain.bench import agent_benefit_trial_relay as relay
from tests import test_trial_admission as admission

frozen_trial = admission.frozen_trial


def configured_transport(spec):
    spec["request_transport"] = {
        "version": "fixture-request-transport-v1",
        "mode": "fixture",
        "upstream": "http://127.0.0.1:1/responses",
        "request_token_bound": 100,
        "bound_evidence_hash": "f" * 64,
    }
    for definition in spec["arms"].values():
        root = Path(definition["root"])
        private = root / "request-transport"
        private.mkdir(mode=0o700)
        config = root / "codex-home/config.toml"
        header = "[permissions.trial.filesystem]\n"
        config.write_text(
            config.read_text().replace(header, header + f'{json.dumps(str(private))} = "deny"\n')
        )
        definition["required_denials"].append(str(private))
        definition["hashes"]["codex-home/config.toml"] = trial.file_hash(config)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", "unknown"),
        ("mode", "chatgpt_oauth"),
        ("mode", "unknown"),
        ("upstream", "https://127.0.0.1:1/responses"),
        ("upstream", "http://localhost:1/responses"),
        ("upstream", "http://example.test/responses"),
        ("upstream", "http://127.0.0.1:1/responses?extra=1"),
        ("upstream", "http://127.0.0.1:1/responses#fragment"),
        ("upstream", "http://user:password@127.0.0.1:1/responses"),
        ("upstream", "http://127.0.0.1:1/v1/responses"),
        ("request_token_bound", True),
        ("request_token_bound", 0),
        ("request_token_bound", -1),
        ("request_token_bound", "100"),
        ("request_token_bound", 2**63),
        ("request_token_bound", 2_000_001),
        ("bound_evidence_hash", "not-a-digest"),
        ("authorization_header", "Bearer authored-not-a-credential"),
    ],
)
def test_invalid_transport_rejects_before_reservation(frozen_trial, tmp_path, field, value):
    spec, contract = frozen_trial
    configured_transport(spec)
    spec["request_transport"][field] = value
    before = copy.deepcopy(spec)
    with pytest.raises(ValueError, match="invalid trial request transport"):
        trial.run_pair(spec, contract, tmp_path / "output")
    assert spec == before
    assert not (tmp_path / "bench").exists()
    assert not (tmp_path / "output").exists()


def test_a_guided_transport_that_declares_a_model_is_refused(frozen_trial, tmp_path):
    """The guided pair runs the contract model, so its route declares none, not even that one."""
    spec, contract = frozen_trial
    configured_transport(spec)
    spec["request_transport"]["model"] = contract["model"]
    with pytest.raises(ValueError, match="invalid trial request transport"):
        trial.run_pair(spec, contract, tmp_path / "output")
    assert not (tmp_path / "bench").exists()
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("value", [None, False, [], {}, {"mode": "fixture"}])
def test_explicit_incomplete_transport_cannot_disable_admission(frozen_trial, tmp_path, value):
    spec, contract = frozen_trial
    spec["request_transport"] = value
    with pytest.raises(ValueError, match="invalid trial request transport"):
        trial.run_pair(spec, contract, tmp_path / "output")
    assert not (tmp_path / "bench").exists()


def test_transport_requires_declared_private_runtime_roots(frozen_trial, tmp_path):
    spec, contract = frozen_trial
    configured_transport(spec)
    for definition in spec["arms"].values():
        private = str(Path(definition["root"]) / "request-transport")
        config = Path(definition["root"]) / "codex-home/config.toml"
        config.write_text(config.read_text().replace(f'{json.dumps(private)} = "deny"\n', ""))
        definition["required_denials"].remove(private)
        definition["hashes"]["codex-home/config.toml"] = trial.file_hash(config)
    with pytest.raises(ValueError, match="invalid trial request transport"):
        trial.run_pair(spec, contract, tmp_path / "output")


def test_legacy_admission_without_transport_remains_available(frozen_trial):
    spec, contract = frozen_trial
    before = copy.deepcopy(spec)
    trial.verify(spec, contract)
    assert spec == before


def test_declared_fixture_route_is_not_runtime_or_bound_qualification(frozen_trial):
    spec, contract = frozen_trial
    configured_transport(spec)
    before = copy.deepcopy(spec)
    trial.verify(spec, contract)
    assert spec == before


def test_cohort_only_oauth_route_is_refused_by_the_pair_runner(frozen_trial, tmp_path):
    spec, contract = frozen_trial
    configured_transport(spec)
    login = tmp_path / "login"
    login.mkdir(mode=0o700)
    (login / "auth.json").write_text("{}")
    (login / "auth.json").chmod(0o600)
    header = "[permissions.trial.filesystem]\n"
    for definition in spec["arms"].values():
        config = Path(definition["root"]) / "codex-home/config.toml"
        config.write_text(
            config.read_text().replace(header, header + f'{json.dumps(str(login))} = "deny"\n')
        )
        definition["required_denials"].append(str(login))
        definition["hashes"]["codex-home/config.toml"] = trial.file_hash(config)
    spec["request_transport"].update(
        version="chatgpt-oauth-request-transport-v1",
        mode="chatgpt_oauth",
        upstream="https://chatgpt.com/backend-api/codex/responses",
        login_home=str(login),
    )
    with pytest.raises(ValueError, match="invalid trial request transport"):
        trial.run_pair(spec, contract, tmp_path / "output")
    assert not (tmp_path / "bench").exists()
    assert not (tmp_path / "output").exists()


def test_runtime_configuration_trusts_the_run_repo_before_codex_does(tmp_path):
    """Codex appends a trust entry for an untrusted thread repo, and the relay refuses a
    run whose runtime configuration changed, so the entry is written at launch."""
    raw = b'model = "m"\n'
    repo = tmp_path / "runs/canary-a/repo"
    derived = relay._configuration(
        raw, tomllib.loads(raw.decode()), "http://127.0.0.1:1", "s" * 64, "fixture", None, repo
    )
    assert tomllib.loads(derived.decode())["projects"] == {str(repo): {"trust_level": "trusted"}}
