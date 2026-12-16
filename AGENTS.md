# AGENTS.md

`CLAUDE.md` is a symlink to this file. Edit `AGENTS.md` only. `mise run test` fails when a tracked `CLAUDE.md` is not a symlink to `AGENTS.md`.

Hippo is a local knowledge-capture system for macOS. A Rust daemon captures shell commands, browser visits, and coding-agent sessions (Claude Code, Codex, Cursor, opencode, Pi), redacts secrets, and writes them to SQLite. A Python brain enriches the captured events with a local OpenAI-compatible LLM (default oMLX), writes knowledge nodes and embeddings to the same database, and serves an HTTP API and the `hippo-mcp` MCP server. `README.md` covers install, usage, and the MCP setup. `CONTRIBUTING.md` covers the test layers, CI, and PR conventions.

## Commands

All workflows are `mise` tasks in `mise.toml`. `mise tasks` lists them.

    mise run build:all        # cargo build and uv sync --project brain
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

In a fresh worktree or clone, run `mise trust` first. Mise refuses an untrusted `mise.toml`.

`mise run test` is the check for a typical change. It needs no secrets. It takes several minutes: the CI Rust job alone takes 3 to 5 minutes with a warm cache. A fresh worktree has no `target/` or `brain/.venv/`, so the first run compiles the whole workspace and needs network for `cargo` and `uv` downloads. The daemon tests run `zsh`, so install it first on Linux. The A/A checker tests run task code under bubblewrap on Linux, so install `bubblewrap` and allow unprivileged user namespaces. Without Docker Compose, the OTel stack checks in `brain/tests/test_otel_stack.py` skip. Run them with Docker Compose for an `otel/` change.

`mise run test` is not the same as PR CI. To match the Rust job, run:

    cargo build --all-targets --locked --no-default-features
    cargo test --locked --no-fail-fast --no-default-features
    cargo clippy --all-targets --locked --no-deps -- -D warnings
    cargo clippy --locked --no-default-features --all-targets -p hippo-daemon -- -D warnings

PRs to `main` merge by squash only. The branch ruleset blocks other merge methods.

CI also runs `cargo audit`. `lefthook.yml` defines a pre-commit hook that runs `cargo fmt --check` and clippy after `lefthook install`. Do not bypass hooks with `--no-verify`.

The Firefox extension and the website have their own toolchains. These lines match the blocking steps of their CI jobs:

    cd extension/firefox && npm ci && npm run build && npm run package && python3 -m zipfile -t web-ext-artifacts/hippo-browser-capture.zip && npm test
    cd site && pnpm install --frozen-lockfile && pnpm run check && pnpm test && pnpm build

`npm test` needs Bun. The website needs Node.js 26.13.1 or later and pnpm 12.23.0. `pnpm build` also builds the Pagefind search index.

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

- The live install is real user data. Many `mise` tasks outside Commands read or write the live database in `~/.local/share/hippo/`, write to `~/.claude/`, or stop and start the LaunchAgents, oMLX, or the OTel stack. Examples are `install`, `install:skill`, `start`, `stop`, `nuke`, `re-enrich`, `re-embed`, `ingest:*`, `bench:*`, and `otel:up`. `hippo gc-event-payloads --confirm` deletes live data. Run these only when the task asks for it, and read a task's body in `mise.toml` before you run it.
- `mise run run:daemon` and `run:brain` use `~/.config/hippo/` and `~/.local/share/hippo/` by default. Set `XDG_DATA_HOME` and `XDG_CONFIG_HOME` to a temporary directory before you run them. Start the daemon first: it creates the database, and the brain refuses an uninitialized one. If the live brain is running, also set `[brain].port` in that config to a free port (default 9175). Unset `TYPESAFE_API_KEY` before you run the brain.
- Jev classification, Jev rerank, and claim-review assess send requests to the paid TypeSafe API with `TYPESAFE_API_KEY`. Do not call it unless the task asks for it. Verify with mocked or local inference.
- Tests must not read or write `~/.local/share/hippo/`. Point `XDG_DATA_HOME` and `XDG_CONFIG_HOME` at a temporary directory.
- A schema change bumps `EXPECTED_VERSION` in `crates/hippo-core/src/storage.rs`, `EXPECTED_SCHEMA_VERSION` in `brain/src/hippo_brain/schema_version.py`, and `PRAGMA user_version` in `crates/hippo-core/src/schema.sql` in the same PR. The daemon migrates an older database and refuses a newer one. The brain refuses a database version that it does not accept. Read the version from those source files. `docs/schema.md` has the migration playbook.
- Migrations must be idempotent: `CREATE ... IF NOT EXISTS`, `add_column_if_missing` for a new column, and `INSERT OR IGNORE` for seeds (not for derived rows, AP-12). A daemon that crashes mid-migration must finish cleanly on restart.
- Every user-facing query on `events`, `browser_events`, or `agentic_sessions` adds `AND probe_tag IS NULL`. `hippo probe` writes synthetic shell, Claude tool, and browser rows (AP-6).
- Capture write paths must not swallow errors. `.filter_map(Result::ok)` and `.ok().unwrap_or_default()` there block review (AP-11). Read `docs/capture/anti-patterns.md` (AP-1 to AP-14) before you change `crates/hippo-daemon/` capture code or the brain enrichment writers.
- `source_health` tracks capture health. The brain's `/health` endpoint tracks enrichment health. Do not couple them (AP-2).
- Read `crates/hippo-daemon/src/watchdog.rs` for the current watchdog invariants and thresholds. Its knowledge-store checks include aged nodes missing embeddings and duplicate knowledge nodes within an agentic session segment.
- A new config key goes in `config/config.default.toml` and in the loader of each component that reads it: `HippoConfig` in `crates/hippo-core/src/config.rs` for Rust, and the config reads in `brain/src/hippo_brain/__init__.py` and `mcp.py` for the brain.
- A new or changed MCP tool in `brain/src/hippo_brain/mcp.py` needs a matching update to `docs/mcp-reference.md`.
- A new capture source follows `docs/capture/adding-a-source.md`. It needs a migration, a `source_health` row, a watchdog invariant, and a doctor check.
- Releases and website deploys are maintainer-only. Do not dispatch `.github/workflows/site-deploy.yml`; it publishes to GitHub Pages. A release sets the same version in `Cargo.toml` and `brain/pyproject.toml`. See `docs/release.md`.
- Do not give an OTel score or count the unit `"1"`. The Prometheus exporter turns that unit into a `_ratio` suffix. Use a descriptive unit or none. `docs/observability.md` lists the dashboard metric contracts.

## Code style

- Timestamps are Unix epoch milliseconds (`i64` in Rust, `INTEGER` in SQLite).
- A new or changed read-write connection to the live database must set WAL mode, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, and `PRAGMA secure_delete=ON`. Some older writers set fewer.
- Rust errors use `anyhow`.
