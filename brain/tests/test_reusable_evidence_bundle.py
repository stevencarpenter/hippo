import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest

from hippo_brain.bench.reusable_evidence_bundle import MAX_BUNDLE_BYTES, load_bundle, save_bundle
from hippo_brain.jev import canonical
from hippo_brain.reusable_evidence import (
    ArtifactReference,
    EvidenceItem,
    EvidenceLink,
    SourceIdentity,
)

SHA = "a" * 64


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def record(**kwargs):
    return EvidenceItem(
        **(
            dict(
                id="one",
                kind="observation",
                text="Authored fixture.",
                created_at_ms=100,
                source=SourceIdentity("shell-1", SHA, SHA, "hippo", 90),
            )
            | kwargs
        )
    )


def save(root, records=None, **kwargs):
    return save_bundle(
        root, records or [record()], **(dict(created_at_ms=150, expires_at_ms=300) | kwargs)
    )


def load(path, **kwargs):
    return load_bundle(path, **(dict(now_ms=200, revoked_source_keys=frozenset()) | kwargs))


def forge(root, value):
    body = (canonical(value) + "\n").encode()
    path = root / (hashlib.sha256(body).hexdigest() + ".json")
    path.write_bytes(body)
    path.chmod(0o600)
    return path


def test_private_immutable_round_trip_preserves_source_links_and_artifacts(tmp_path):
    a = record()
    b = record(
        id="revision",
        kind="artifact",
        artifact=ArtifactReference("reproducer", SHA, "hippo", 300),
        links=(EvidenceLink(a.id, "revises", "observed"),),
        unknowns=("Not validated against current code.",),
    )
    path = save(tmp_path / "packets", [a, b])
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.name == hashlib.sha256(path.read_bytes()).hexdigest() + ".json"
    assert load(path) == (a, b)
    assert a.source.data_class == "unknown"
    assert not list(path.parent.glob(".claim-*"))
    with pytest.raises(FileExistsError):
        save(path.parent, [a, b])
    assert load(path) == (a, b)


def test_new_revision_does_not_overwrite_old_bundle(tmp_path):
    root = tmp_path / "packets"
    old = save(root)
    old_bytes = old.read_bytes()
    new = save(root, [record(text="Revised fixture.")])
    assert new != old
    assert old.read_bytes() == old_bytes
    assert load(old)[0].text != load(new)[0].text


def test_secrets_are_redacted_before_persistence(tmp_path):
    secret = "ghp_" + "X" * 36
    original = record(text=f"Never retain {secret}", unknowns=(f"API_KEY={secret}",))
    path = save(tmp_path / "packets", [original])
    assert secret.encode() not in path.read_bytes()
    assert load(path) == (original,)


def test_unredacted_import_is_rejected_even_with_matching_file_hash(tmp_path):
    path = save(tmp_path / "packets")
    value = json.loads(path.read_bytes())
    value["items"][0]["text"] = "API_KEY=canary-secret-value"
    forged = forge(path.parent, value)
    with pytest.raises(ValueError, match="noncanonical"):
        load(forged)


def test_current_source_revocation_blocks_entire_bundle(tmp_path):
    a = record()
    derived = record(id="copy", source=None, links=(EvidenceLink(a.id, "copied_from", "observed"),))
    path = save(tmp_path / "packets", [a, derived])
    with pytest.raises(ValueError, match="revoked"):
        load(path, revoked_source_keys=frozenset({a.source.key}))


@pytest.mark.parametrize("now", [149, 300, 301, True, -1])
def test_retention_and_future_checks_do_not_return_or_delete_data(tmp_path, now):
    path = save(tmp_path / "packets")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        load(path, now_ms=now)
    assert path.read_bytes() == before


def test_content_tampering_fails_identity_check(tmp_path):
    path = save(tmp_path / "packets")
    path.write_bytes(path.read_bytes().replace(b"fixture", b"changed"))
    with pytest.raises(ValueError, match="identity"):
        load(path)


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"purpose": "production"},
        {"unexpected": "field"},
        {"created_at_ms": 99},
        {"expires_at_ms": "300"},
        {"items": []},
        {"items": [asdict(record())] * 65},
    ],
)
def test_invalid_envelopes_fail_closed(tmp_path, change):
    path = save(tmp_path / "packets")
    value = json.loads(path.read_bytes()) | change
    with pytest.raises(ValueError):
        load(forge(path.parent, value))


@pytest.mark.parametrize(
    "change",
    [
        {"id": "../escape"},
        {"kind": "approval"},
        {"created_at_ms": True},
        {"source": {"ref": "shell-1"}},
        {"links": [{"target": "one", "relation": "authorizes", "basis": "observed"}]},
        {"unrecognized": "field"},
        {"text": ""},
    ],
)
def test_invalid_nested_record_is_not_trusted_on_load(tmp_path, change):
    path = save(tmp_path / "packets")
    value = json.loads(path.read_bytes())
    value["items"][0].update(change)
    with pytest.raises(ValueError):
        load(forge(path.parent, value))


def test_rejects_noncanonical_json_and_duplicate_keys(tmp_path):
    path = save(tmp_path / "packets")
    value = json.loads(path.read_bytes())
    for body in (
        json.dumps(value, indent=2).encode(),
        path.read_bytes().replace(b'"schema_version":1', b'"schema_version":1,"schema_version":1'),
    ):
        forged = path.parent / (hashlib.sha256(body).hexdigest() + ".json")
        forged.write_bytes(body)
        forged.chmod(0o600)
        with pytest.raises(ValueError):
            load(forged)


def test_file_permissions_symlinks_fifo_and_size_are_checked(tmp_path):
    path = save(tmp_path / "packets")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-private"):
        load(path)
    path.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="symlink"):
        load(link)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ValueError, match="regular file"):
        load(fifo)
    big = tmp_path / "big.json"
    big.write_bytes(b"x" * (MAX_BUNDLE_BYTES + 1))
    big.chmod(0o600)
    with pytest.raises(ValueError, match="byte limit"):
        load(big)


def test_writer_refuses_shared_root_symlink_git_and_live_paths(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    with pytest.raises(ValueError, match="owner-private"):
        save(shared)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    link = tmp_path / "linked-root"
    link.symlink_to(private)
    with pytest.raises(ValueError, match="symlink"):
        save(link)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for blocked in (repo / "out", tmp_path / "data" / "hippo" / "out"):
        with pytest.raises(ValueError):
            save(blocked)
        assert not blocked.exists()


def test_writer_refuses_oversize_duplicate_and_late_items_before_creating_root(tmp_path):
    root = tmp_path / "packets"
    for records, kwargs in [
        ([record(), record()], {}),
        ([record()], {"created_at_ms": 99}),
        ([record()], {"expires_at_ms": 150}),
        ([record(id=str(i), unknowns=("x" * 4096,) * 16) for i in range(64)], {}),
    ]:
        with pytest.raises(ValueError):
            save(root, records, **kwargs)
        assert not root.exists()


@pytest.mark.parametrize("operation", ["save", "load"])
def test_xdg_configured_live_root_is_rejected(tmp_path, operation):
    live = tmp_path / "custom-live"
    path = save(live / "packets") if operation == "load" else None
    config = tmp_path / "config" / "hippo" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[storage]\ndata_dir = " + json.dumps(str(live)) + "\n")
    with pytest.raises(ValueError, match="production"):
        save(live / "packets") if operation == "save" else load(path)


@pytest.mark.parametrize("operation", ["save", "load"])
def test_tilde_expansion_cannot_hide_leaf_symlink(tmp_path, operation):
    home = tmp_path / "home"
    home.mkdir()
    path = save(tmp_path / "packets")
    alias = home / "alias"
    alias.symlink_to(path if operation == "load" else path.parent)
    with pytest.raises(ValueError, match="symlink"):
        save(Path("~/alias"), [record(text="Other fixture.")]) if operation == "save" else load(
            Path("~/alias")
        )


def test_existing_destination_symlink_cannot_redirect_publication(tmp_path):
    root = tmp_path / "packets"
    original = save(root)
    name = original.name
    original.unlink()
    destination = tmp_path / "unrelated"
    (root / name).symlink_to(destination)
    with pytest.raises(FileExistsError):
        save(root)
    assert not destination.exists()


def test_text_that_redaction_lengthens_within_the_limit_reloads(tmp_path):
    stored = record(text='{"password":"x","pad":"' + "p" * 3000 + '"}')
    assert '"x"' not in stored.text
    assert load(save(tmp_path / "bundle", [stored])) == (stored,)


def test_revocations_must_be_a_set(tmp_path):
    path = save(tmp_path / "bundle")
    with pytest.raises(ValueError, match="invalid revocation set"):
        load(path, revoked_source_keys=record().source.key)
