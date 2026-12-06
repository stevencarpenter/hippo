import logging
import sqlite3
import tempfile
from pathlib import Path

from hippo_brain.entity_resolver import (
    _cached_fallback_roots,
    _resolve_project_roots,
    canonicalize,
    strip_worktree_prefix,
)

SCHEMA_PATH = Path(__file__).parent.parent.parent / "crates" / "hippo-core" / "src" / "schema.sql"


class TestCanonicalizeNonPath:
    def test_lowercase(self):
        assert canonicalize("tool", "Cargo") == "cargo"

    def test_strip_whitespace(self):
        assert canonicalize("concept", "  SQL  ") == "sql"

    def test_collapse_internal_whitespace(self):
        assert canonicalize("project", "my  project") == "my project"

    def test_trailing_slash_stripped(self):
        assert canonicalize("service", "postgres/") == "postgres"

    def test_non_path_type_unaffected_by_path_logic(self):
        roots = ["/users/carpenter/projects/hippo"]
        result = canonicalize("tool", "/users/carpenter/projects/hippo/foo", project_roots=roots)
        assert result == "/users/carpenter/projects/hippo/foo"


class TestCanonicalizePathType:
    def test_project_type_treated_as_path(self):
        roots = ["/users/carpenter/projects/hippo"]
        polluted = "/users/carpenter/projects/hippo/.claude/worktrees/agent-x"
        clean = "/users/carpenter/projects/hippo"
        assert canonicalize("project", polluted, project_roots=roots) == "hippo"
        assert canonicalize("project", clean, project_roots=roots) == "hippo"

    def test_project_type_strips_worktree_even_without_root_match(self):
        polluted = "/users/test/projects/kafka-s3/.claude/worktrees/vibrant-satoshi"
        result = canonicalize("project", polluted, project_roots=[])
        assert ".claude/worktrees/" not in result
        assert result == "/users/test/projects/kafka-s3"

    def test_project_type_does_not_merge_cross_project_subpaths(self):
        roots = [
            "/users/me/projects/hippo",
            "/users/me/projects/hippo-eval",
        ]
        a = canonicalize("project", "/users/me/projects/hippo/brain", project_roots=roots)
        b = canonicalize("project", "/users/me/projects/hippo-eval/brain", project_roots=roots)
        assert a != b, f"sub-paths from different project roots merged: {a!r} == {b!r}"
        assert a == "/users/me/projects/hippo/brain"
        assert b == "/users/me/projects/hippo-eval/brain"

    def test_file_subpath_dedup_still_works(self):
        roots = [
            "/users/me/projects/hippo",
            "/users/me/projects/hippo-postgres",
        ]
        a = canonicalize("file", "/users/me/projects/hippo/src/foo.rs", project_roots=roots)
        b = canonicalize(
            "file", "/users/me/projects/hippo-postgres/src/foo.rs", project_roots=roots
        )
        assert a == b == "src/foo.rs"

    def test_trailing_slash_on_directory(self):
        roots = ["/users/carpenter/projects/hippo"]
        result = canonicalize(
            "directory", "/users/carpenter/projects/hippo/crates/", project_roots=roots
        )
        assert result == "crates"

    def test_tilde_expansion(self, monkeypatch):
        monkeypatch.setenv("HOME", "/users/carpenter")
        roots = ["~/projects/hippo"]
        result = canonicalize("file", "~/projects/hippo/src/main.rs", project_roots=roots)
        assert result == "src/main.rs"

    def test_path_without_matching_root_unchanged(self):
        roots = ["/users/carpenter/projects/hippo"]
        result = canonicalize("file", "/other/path/file.rs", project_roots=roots)
        assert result == "/other/path/file.rs"

    def test_empty_project_roots_leaves_path_as_is(self):
        result = canonicalize("file", "/some/absolute/path.rs", project_roots=[])
        assert result == "/some/absolute/path.rs"

    def test_case_folded_before_prefix_match(self):
        roots = ["/Users/Carpenter/Projects/Hippo"]
        result = canonicalize(
            "file", "/Users/Carpenter/Projects/Hippo/src/lib.rs", project_roots=roots
        )
        assert result == "src/lib.rs"


def _make_db() -> tuple[sqlite3.Connection, Path]:
    schema = SCHEMA_PATH.read_text()
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    db_path = Path(tmp.name)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(schema)
    conn.commit()
    return conn, db_path


def test_dedup_merges_worktree_fragments(monkeypatch):
    monkeypatch.setenv(
        "HIPPO_PROJECT_ROOTS",
        "/users/carpenter/projects/hippo:/users/carpenter/projects/hippo-postgres",
    )

    conn, db_path = _make_db()

    now_ms = 1_700_000_000_000
    conn.execute(
        "INSERT INTO entities (type, name, canonical, first_seen, last_seen, created_at) VALUES (?,?,?,?,?,?)",
        (
            "file",
            "/users/carpenter/projects/hippo/src/storage.rs",
            "/users/carpenter/projects/hippo/src/storage.rs",
            now_ms,
            now_ms,
            now_ms,
        ),
    )
    conn.execute(
        "INSERT INTO entities (type, name, canonical, first_seen, last_seen, created_at) VALUES (?,?,?,?,?,?)",
        (
            "file",
            "/users/carpenter/projects/hippo-postgres/src/storage.rs",
            "/users/carpenter/projects/hippo-postgres/src/storage.rs",
            now_ms + 1,
            now_ms + 1,
            now_ms + 1,
        ),
    )
    conn.commit()

    import importlib.util
    import sys

    scripts_root = Path(__file__).parent.parent / "scripts"
    spec = importlib.util.spec_from_file_location(
        "dedup_entities", scripts_root / "dedup-entities.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dedup_entities"] = mod
    spec.loader.exec_module(mod)

    stats = mod.run(conn, dry_run=False)

    rows = conn.execute("SELECT id, type, canonical FROM entities").fetchall()
    assert len(rows) == 1, f"Expected 1 entity, got {len(rows)}: {[dict(r) for r in rows]}"
    assert rows[0]["canonical"] == "src/storage.rs"
    assert stats["deleted"] == 1

    conn.close()
    db_path.unlink(missing_ok=True)
    db_path.with_suffix(".db-wal").unlink(missing_ok=True)
    db_path.with_suffix(".db-shm").unlink(missing_ok=True)


class TestProjectRootFallbackChain:
    def setup_method(self):
        _cached_fallback_roots.cache_clear()

    def teardown_method(self):
        _cached_fallback_roots.cache_clear()

    def test_override_bypasses_env_and_config(self, monkeypatch):
        monkeypatch.setenv("HIPPO_PROJECT_ROOTS", "/env/root")
        roots = _resolve_project_roots(["/override/root"])
        assert roots == ["/override/root"]

    def test_env_var_takes_precedence_over_config_and_auto(self, monkeypatch):
        monkeypatch.setenv("HIPPO_PROJECT_ROOTS", "/env/root")
        monkeypatch.setattr(
            "hippo_brain.entity_resolver._load_config_roots", lambda: ["/config/root"]
        )
        roots = _resolve_project_roots(None)
        assert roots == ["/env/root"]

    def test_config_takes_precedence_over_auto_detect(self, monkeypatch):
        monkeypatch.delenv("HIPPO_PROJECT_ROOTS", raising=False)
        monkeypatch.setattr(
            "hippo_brain.entity_resolver._load_config_roots", lambda: ["/config/root"]
        )
        monkeypatch.setattr(
            "hippo_brain.entity_resolver._auto_detect_roots", lambda: ["/auto/root"]
        )
        roots = _resolve_project_roots(None)
        assert roots == ["/config/root"]

    def test_auto_detect_fallback_finds_git_dirs(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HIPPO_PROJECT_ROOTS", raising=False)
        monkeypatch.setattr("hippo_brain.entity_resolver._load_config_roots", list)
        monkeypatch.setenv("HOME", str(tmp_path))
        projects = tmp_path / "projects"
        repos = [projects / "repo", projects / "second-repo"]
        for repo in repos:
            (repo / ".git").mkdir(parents=True)
        (projects / "ordinary-directory").mkdir()
        assert sorted(_resolve_project_roots(None)) == [str(repo) for repo in repos]

    def test_warning_logged_when_all_sources_empty(self, monkeypatch, caplog):
        monkeypatch.delenv("HIPPO_PROJECT_ROOTS", raising=False)
        monkeypatch.setattr("hippo_brain.entity_resolver._load_config_roots", list)
        monkeypatch.setattr("hippo_brain.entity_resolver._auto_detect_roots", list)
        with caplog.at_level(logging.WARNING, logger="hippo_brain.entity_resolver"):
            roots = _resolve_project_roots(None)
        assert roots == []
        assert any("inactive" in r.message for r in caplog.records)


class TestExactRootMatchBasename:
    def test_no_unique_constraint_violation_on_same_type(self):
        roots = ["/users/carpenter/projects/hippo"]
        r1 = canonicalize("file", "/users/carpenter/projects/hippo", project_roots=roots)
        r2 = canonicalize("directory", "/users/carpenter/projects/hippo", project_roots=roots)
        assert r1 == r2 == "hippo"
        assert r1 != ""


class TestStripWorktreePrefix:
    def test_strip_noop_on_non_worktree_path(self):
        assert (
            strip_worktree_prefix("/users/carpenter/projects/hippo/src/foo.rs")
            == "/users/carpenter/projects/hippo/src/foo.rs"
        )

    def test_strip_handles_relative_path(self):
        assert (
            strip_worktree_prefix(".claude/worktrees/agent-XX/crates/hippo-daemon/src/foo.rs")
            == "crates/hippo-daemon/src/foo.rs"
        )

    def test_strip_only_one_segment(self):
        assert (
            strip_worktree_prefix(
                "/repo/.claude/worktrees/agent-XX/.claude/worktrees/agent-YY/file.txt"
            )
            == "/repo/file.txt"
        )

    def test_strip_leaf_worktree_directory(self):
        assert strip_worktree_prefix("/repo/.claude/worktrees/agent-XX") == "/repo"


class TestCanonicalizeStripsWorktreeBeforeProjectRoot:
    def test_canonical_path_and_worktree_path_resolve_same(self):
        roots = ["/users/carpenter/projects/hippo"]
        canonical_input = (
            "/users/carpenter/projects/hippo/crates/hippo-daemon/src/schema_handshake.rs"
        )
        worktree_input = "/users/carpenter/projects/hippo/.claude/worktrees/agent-ac83d4d3/crates/hippo-daemon/src/schema_handshake.rs"
        a = canonicalize("file", canonical_input, project_roots=roots)
        b = canonicalize("file", worktree_input, project_roots=roots)
        assert a == b == "crates/hippo-daemon/src/schema_handshake.rs"

    def test_three_different_worktree_styles_all_collapse(self):
        roots = ["/users/carpenter/projects/hippo"]
        paths = [
            "/users/carpenter/projects/hippo/.claude/worktrees/agent-ac83d4d3/src/foo.rs",
            "/users/carpenter/projects/hippo/.claude/worktrees/feat-p1.1a-watchdog/src/foo.rs",
            "/users/carpenter/projects/hippo/.claude/worktrees/gracious-williamson-8c3e1f/src/foo.rs",
        ]
        results = {canonicalize("file", p, project_roots=roots) for p in paths}
        assert results == {"src/foo.rs"}

    def test_dedup_collapses_worktree_polluted_entities(self, monkeypatch):
        monkeypatch.setenv("HIPPO_PROJECT_ROOTS", "/users/carpenter/projects/hippo")

        conn, db_path = _make_db()
        try:
            now_ms = 1_700_000_000_000
            conn.execute(
                "INSERT INTO entities (type, name, canonical, first_seen, last_seen, created_at) VALUES (?,?,?,?,?,?)",
                (
                    "file",
                    "/users/carpenter/projects/hippo/crates/hippo-daemon/src/schema_handshake.rs",
                    "/users/carpenter/projects/hippo/crates/hippo-daemon/src/schema_handshake.rs",
                    now_ms,
                    now_ms,
                    now_ms,
                ),
            )
            for i, wt in enumerate(
                [
                    "agent-ac83d4d3",
                    "agent-a5642c4b",
                    "feat-p1.1a-watchdog",
                ],
                start=1,
            ):
                conn.execute(
                    "INSERT INTO entities (type, name, canonical, first_seen, last_seen, created_at) VALUES (?,?,?,?,?,?)",
                    (
                        "file",
                        f"/users/carpenter/projects/hippo/.claude/worktrees/{wt}/crates/hippo-daemon/src/schema_handshake.rs",
                        f"/users/carpenter/projects/hippo/.claude/worktrees/{wt}/crates/hippo-daemon/src/schema_handshake.rs",
                        now_ms + i,
                        now_ms + i,
                        now_ms + i,
                    ),
                )
            conn.commit()

            import importlib.util
            import sys

            scripts_root = Path(__file__).parent.parent / "scripts"
            spec = importlib.util.spec_from_file_location(
                "dedup_entities_worktree", scripts_root / "dedup-entities.py"
            )
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules["dedup_entities_worktree"] = mod
            spec.loader.exec_module(mod)

            stats = mod.run(conn, dry_run=False)

            rows = conn.execute("SELECT canonical FROM entities").fetchall()
            assert len(rows) == 1
            assert rows[0]["canonical"] == "crates/hippo-daemon/src/schema_handshake.rs"
            assert stats["deleted"] == 3
        finally:
            conn.close()
            db_path.unlink(missing_ok=True)
            db_path.with_suffix(".db-wal").unlink(missing_ok=True)
            db_path.with_suffix(".db-shm").unlink(missing_ok=True)
