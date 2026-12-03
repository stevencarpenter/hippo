# AGENTS.md

`CLAUDE.md` is a symlink to this file. Edit `AGENTS.md` only. `mise run test` fails when the symlink is missing or wrong.

Hippo is a local knowledge-capture system for macOS. A Rust daemon captures shell commands, browser visits, and coding-agent sessions (Claude Code, Codex, Cursor, opencode, Pi), redacts secrets, and writes them to SQLite. A Python brain enriches the captured events with a local OpenAI-compatible LLM (default oMLX), writes knowledge nodes and embeddings to the same database, and serves an HTTP API and the `hippo-mcp` MCP server. `README.md` covers install, usage, and the MCP setup. `CONTRIBUTING.md` covers the test layers, CI, and PR conventions.

## Commands

All workflows are `mise` tasks in `mise.toml`. `mise tasks` lists them.

    mise run build:all        # cargo build, then uv sync --project brain
    mise run test             # Rust and Python tests, clippy, rustfmt, ruff, installer tests
    mise run lint             # clippy and ruff check
    mise run fix              # clippy --fix, rustfmt, ruff --fix, ruff format, sqlfluff on schema.sql
    mise run run:daemon       # daemon in the foreground
    mise run run:brain        # brain server in the foreground

To run one crate or one test file:

    cargo test -p hippo-core
    cargo test -p hippo-daemon --test <name>
    uv run --project brain pytest brain/tests/test_<name>.py -v
    bash scripts/check-claude-skills.sh                  # validates extension/claude-skill/

`mise run test` is not the same as CI. CI adds `--locked` to every cargo command and `--no-fail-fast` to `cargo test`, and runs `cargo audit`. To match CI on the Rust side, run `cargo test --locked --no-fail-fast` and `cargo clippy --all-targets --locked --no-deps -- -D warnings`.

The Firefox extension and the website have their own toolchains:

    cd extension/firefox && npm ci && npm run build && npm test
    cd site && pnpm install && pnpm run check && pnpm test

Semgrep is not in CI. Run it before you push a capture-layer change:

    semgrep --config .semgrep.yml crates/ brain/

## Layout

- `crates/hippo-core/`: shared types, config, redaction, storage, and the migration runner. `src/schema.sql` is the schema for fresh installs.
- `crates/hippo-daemon/`: the `hippo` binary (daemon, CLI, native messaging host, watchdog, probe, backup). Agentic-session capture is in `watch_claude_sessions.rs` and the `*_session.rs` modules.
- `brain/`: the `hippo_brain` Python package (enrichment, embeddings, retrieval, RAG, HTTP server, `mcp.py`). `brain/src/hippo_brain/bench/` is the `hippo-bench` CLI.
- `shell/`: zsh hooks and the Claude Code SessionStart hook.
- `extension/firefox/`: browser-capture WebExtension. `extension/claude-skill/`: Claude Code skills that `mise run install:skill` installs.
- `config/`: `config.default.toml` and `redact.default.toml`, the templates for `~/.config/hippo/`. `launchd/`: one LaunchAgent plist per job.
- `otel/`: local OTel, Prometheus, Loki, Tempo, and Grafana stack (`mise run otel:up`).
- `site/`: the Astro project website.
- `docs/`: live reference. `docs/capture/` is the capture-reliability stack. `docs/superpowers/` holds in-flight plans. `docs/archive/` holds retired designs.

## Rules

- The live install is real user data. `mise run install`, `start`, `stop`, `restart`, `nuke`, `re-enrich`, `re-embed`, and `hippo gc-event-payloads --confirm` act on `~/.local/share/hippo/` and the running LaunchAgents. Run them only when the task asks for it.
- Tests must not read or write `~/.local/share/hippo/`. Point `XDG_DATA_HOME` and `XDG_CONFIG_HOME` at a temporary directory.
- A schema change bumps `EXPECTED_VERSION` in `crates/hippo-core/src/storage.rs`, `EXPECTED_SCHEMA_VERSION` in `brain/src/hippo_brain/schema_version.py`, and `PRAGMA user_version` in `crates/hippo-core/src/schema.sql` in the same PR. The daemon and the brain check these versions against the database at startup. All three are 29 now. `docs/schema.md` has the migration playbook.
- Migrations must be idempotent: `CREATE ... IF NOT EXISTS`, `add_column_if_missing` for every `ALTER`, and `INSERT OR IGNORE` for seeds. A daemon that crashes mid-migration must finish cleanly on restart.
- Every user-facing query on `events`, `browser_events`, or `agentic_sessions` adds `AND probe_tag IS NULL`. `hippo probe` writes synthetic rows to those tables (AP-6).
- Capture write paths must not swallow errors. `.filter_map(Result::ok)` and `.ok().unwrap_or_default()` there block review (AP-11). Read `docs/capture/anti-patterns.md` (AP-1 to AP-14) before you change `crates/hippo-daemon/` capture code or the brain enrichment writers.
- `source_health` tracks capture health. The brain's `/health` endpoint tracks enrichment health. Do not couple them (AP-2).
- A new config key goes in `config/config.default.toml`, `HippoConfig` in `crates/hippo-core/src/config.rs`, and `_load_runtime_settings` in `brain/src/hippo_brain/__init__.py`.
- A new or changed MCP tool in `brain/src/hippo_brain/mcp.py` needs a matching update to `docs/mcp-reference.md`.
- A new capture source follows `docs/capture/adding-a-source.md`. It needs a migration, a `source_health` row, a watchdog invariant, and a doctor check.
- Releases are maintainer-only. The version in `Cargo.toml` and `brain/pyproject.toml` moves together in a separate `chore(release)` PR. See `docs/release.md`.
- Do not give an OTel score or count the unit `"1"`. The Prometheus exporter turns that unit into a `_ratio` suffix. Use a descriptive unit or none. `docs/observability.md` lists the dashboard metric contracts.

## Code style

- Timestamps are Unix epoch milliseconds (`i64` in Rust, `INTEGER` in SQLite).
- Every SQLite connection sets WAL mode, `PRAGMA foreign_keys=ON`, and `PRAGMA busy_timeout=5000`.
- Rust errors use `anyhow`.
