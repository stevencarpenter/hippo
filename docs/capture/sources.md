# Capture Sources

Per-source coverage map: what each source captures, the entry point that writes it, the tables it lands in, and what fires when it stops landing. Companion to [`architecture.md`](architecture.md) (the system reference) and [`test-matrix.md`](test-matrix.md) (failure-mode-to-test mapping).

For the rules every contributor must follow when adding a new source, see [`anti-patterns.md`](anti-patterns.md). For first-aid when one of these sources stops working, see [`operator-runbook.md`](operator-runbook.md).

## Source matrix

| # | Source | Entry point | Tables | Invariant | Probe | Status |
|---|---|---|---|---|---|---|
| 1 | **Shell commands** (zsh hook) | `hippo.zsh::preexec/precmd` → unix socket → `commands.rs::handle_send_event_shell` → `daemon.rs::flush_events` → `storage.rs::insert_event_at` | `events` (`source_kind='shell'`) | I-1 | Yes (synthetic command via `hippo probe --source shell`) | healthy |
| 2 | **Claude tool events** | Derived during Claude-session ingest. `claude_session.rs::build_envelope` → same `flush_events` path; `storage.rs` derives `source_kind='claude-tool'` when `tool_name.is_some()` | `events` (`source_kind='claude-tool'`, `tool_name` set) | I-3 | Indirect (rides on claude-session probe). Freshness covered by `check_source_staleness` via `source_health`; excluded from `source_freshness_probes` because probe events inflate raw row counts and mask real capture health. | healthy |
| 3 | **Claude session segments** (FS watcher) | `com.hippo.claude-session-watcher` LaunchAgent → FSEvents on `~/.claude/projects/**/*.jsonl` → `watch_agentic_sessions.rs::process_file` → `claude_session.rs::ingest_session_file` → `insert_segments_with_facts` | `agentic_sessions` (incl. `title`, `model`, `requested_model`, `effort`, `launcher` from `entrypoint`, per-segment token columns, and per-segment hook outcomes and permission decisions from `stop_hook_summary` and `permissionDecision`, hook names redacted and never hook output; see [schema](../schema.md#agent-evaluation-columns-v28)), `agentic_session_facts` (cost, durations, line counts, title, CLI version, PR links from the `cost-state`, `pr-link`, and `ai-title` records; one row per session, upserted in the segment transaction), `agentic_enrichment_queue` (capture-health key `agentic-session-claude`) | I-2 | Yes (synthetic JSONL append) | healthy |
| 4 | **Claude subagent sessions** (`agent-*.jsonl`) | Same FS-watcher path; `SessionFile::from_path` finds the nearest `subagents` ancestor (`<project>/<parent-uuid>/subagents/<id>.jsonl` or `.../subagents/workflows/<wf>/<id>.jsonl`, excluding workflow `journal.jsonl`) and sets `is_subagent=true` with the `<parent-uuid>` as parent. The upsert refreshes `is_subagent`, `parent_session_id`, and `project_dir` on conflict. `read_subagent_meta` reads the sibling `<id>.meta.json`; a missing or malformed file logs one `warn` and leaves the fields NULL | `agentic_sessions` with `is_subagent=1`, `parent_session_id`, `agent` (`agentType`), `spawn_depth`, `parent_tool_use_id` (`toolUseId`), `subagent_finished` | I-2 | (rides on parent) | healthy |
| 5 | **Browser visits** (Firefox extension) | `extension/firefox` content script → background → native messaging stdio → `native_messaging.rs::run` → `send_event_fire_and_forget` → `flush_events` → `storage.rs::insert_browser_event` | `browser_events`, `browser_enrichment_queue` | I-4 | Yes (synthetic NM frame) | healthy |
| 6 | **GitHub workflow runs** | `gh_poll.rs::run_once` (poller) → `storage.rs::workflow_store::*` | `workflow_runs`, `workflow_jobs`, `workflow_annotations`, `workflow_log_excerpts`, `workflow_enrichment_queue` | (no real-time invariant; doctor checks freshness) | No | healthy; opt-in via `[github] enabled = true` |
| 7 | **Xcode ClaudeAgentConfig sessions** | `com.hippo.xcode-claude-ingest` LaunchAgent → `scripts/hippo-ingest-claude.py` → Python `insert_segment` (same `agentic_sessions` schema) | `agentic_sessions`, `agentic_enrichment_queue` | I-2 (shared) | Indirect | healthy |
| 8 | **Codex sessions** | `com.hippo.codex-session` LaunchAgent (scheduled poller) → `hippo codex-poll` → `codex_session::poll_tick` (Rust) walks `~/.codex/sessions` (+ archived + Xcode `CodingAssistant/codex/sessions` as secondary) for `rollout-*.jsonl`, upserts segmented rows into `agentic_sessions` via `(session_id, segment_index)` ON CONFLICT; capture-health key `agentic-session-codex` | `agentic_sessions` (shared; `model`, `effort`, and token columns from `turn_context` and `token_count` events, `launcher` from the `session_meta` `originator`, no `requested_model`), `agentic_enrichment_queue` | I-2 (shared) | Yes (assertion-only: settled `rollout-*.jsonl` → matching `agentic_sessions` row) | healthy — Rust poller, same source-audit coverage as other `agentic_sessions` sources |
| 9 | **Cursor Agent sessions** | `com.hippo.cursor-session` LaunchAgent (scheduled poller) → `hippo cursor-poll` → `cursor_session::poll_tick` (Rust) walks `~/.cursor/projects/**/agent-transcripts/**/*.jsonl`, parses char-bounded segments stamped from file mtime, upserts segmented rows into `agentic_sessions` via `(session_id, segment_index)` ON CONFLICT; capture-health key `agentic-session-cursor` | `agentic_sessions` (shared), `agentic_enrichment_queue` | I-15 | Assertion-only (settled transcripts present → matching `agentic_sessions` row) | healthy — Rust poller, same source-audit coverage as other `agentic_sessions` sources |
| 10 | **Probe events** | `com.hippo.probe` LaunchAgent → `crates/hippo-daemon/src/probe.rs` → per-source synthetic-event path | `events` / `browser_events` / `agentic_sessions` with `probe_tag IS NOT NULL` | I-8 | (drives the others' probes) | healthy |
| 11 | **Watchdog heartbeat** | `com.hippo.watchdog` → `crates/hippo-daemon/src/watchdog.rs` → `source_health WHERE source='watchdog'` UPDATE every cycle | `source_health` only | I-7 | n/a | healthy |
| 12 | **Opencode sessions** | `com.hippo.opencode-poll` LaunchAgent (every `[opencode] poll_interval_secs`) → `hippo opencode-poll` → `opencode_session.rs::poll_tick` reads opencode's own SQLite → upserts `agentic_sessions` + enqueues `agentic_enrichment_queue` | `agentic_sessions` (harness='opencode'), `agentic_enrichment_queue`, `knowledge_node_agentic_sessions` | I-11 | Yes (assertion-only: opencode `session.time_updated` in window → matching `agentic_sessions` row) | new in v14 |
| 13 | **Claude auto-memory** | `com.hippo.auto-memory-watcher` + `com.hippo.auto-memory` → `hippo-auto-memory-reconcile` / `hippo-auto-memory-poll` (Python) | `memory_documents`, `memory_revisions`, `memory_enrichment_queue`, `knowledge_node_memory_chunks` | I-17–I-20 | Yes (`hippo probe claude-auto-memory`; fixture `hippo/__hippo_probe__` excluded from retrieval) | healthy — SNUG-138 |
| 14 | **Pi agent sessions** | `com.hippo.pi-session` LaunchAgent (scheduled poller) → `hippo pi-poll` → `pi_session::poll_tick` (Rust) walks `~/.pi/agent/sessions/<slug>/` for main-session and subagent `session.jsonl` transcripts plus reviewer transcripts, upserts segmented rows into `agentic_sessions` (harness `'pi'`) via `(session_id, segment_index)` ON CONFLICT; capture-health key `agentic-session-pi` | `agentic_sessions` (shared), `agentic_enrichment_queue` | I-2 (shared) | Yes (assertion-only: settled transcripts → matching `agentic_sessions` row, `hippo probe agentic-session-pi`) | healthy — Rust poller, same source-audit coverage as other `agentic_sessions` sources |
| 15 | **Agent-eval records** (manual import, not a capture source) | `hippo ingest agent-eval <file.jsonl>` → `agent_eval::ingest` validates each v1 record, redacts `claim`, `line_text`, and `note`, and writes in `BEGIN IMMEDIATE` batches of at most 100 lines; an existing id with equal fields is skipped, a differing one is rejected as `id_conflict` | `eval_review_runs`, `eval_findings`, `eval_verdicts`, `eval_escapes`, `eval_bench_runs` | None: writes no `source_health` row and enqueues nothing (AP-14) | No | new in v29; the producer's ledger is the durable copy, and a rerun recovers missed records |

## Per-source notes

### Shell

The shell hook runs in the user's interactive prompt critical path. The capture path is fire-and-forget at the socket boundary:

- `hippo.zsh::preexec` records command start.
- `hippo.zsh::precmd` records exit code and duration, then starts a disowned background `hippo send-event shell` invocation that writes to the daemon socket.
- The hook never touches SQLite directly. (See [`anti-patterns.md`](anti-patterns.md) AP-1.)
- Daemon's `flush_events` batches socket frames every `flush_interval_ms` and writes events + `source_health` in the same transaction.

Captures: command, exit_code, duration_ms, cwd, hostname, shell, git_branch, git_commit, git_repo. For opt-in output capture, supported execution contexts, per-stream truncation, and redaction, see the [shell lifecycle](../lifecycle.md#shell-command).

### Claude session segments

Two distinct sources write to `agentic_sessions`:

1. The **FS watcher** (`com.hippo.claude-session-watcher`, KeepAlive=true) is the canonical real-time path. FSEvents on `~/.claude/projects/**/*.jsonl` triggers `extract_segments`; segments are upserted via `(session_id, segment_index)` ON CONFLICT. The legacy per-session tmux tailer was deleted in T-8 (PR #89); the `SessionStart` hook is now a no-op debug log.
2. **Manual recovery** via `hippo ingest claude-session <path>` does a one-shot batch import. Useful when the watcher is wedged or for backfilling a single file.

**Lock contention.** `insert_segments_with_facts` runs in one `BEGIN IMMEDIATE` transaction per file, so it waits up to `busy_timeout` (5 s) for the write lock instead of failing at once. If the wait still fails, `with_busy_retry` retries once after 100 ms, the watcher saves no offset and sets a 60 s cooldown, and the next reconcile re-extracts the whole file. The `after SQLITE_BUSY retry` ERROR now means a real 5 s lock.

The watcher's resume state lives in `agentic_session_offsets` per file. Content-hash dedup gates re-enrichment: a segment whose content hasn't changed since last enrichment is not re-enqueued. (See [`anti-patterns.md`](anti-patterns.md) AP-12 for the historical bug class that motivated content-hash dedup.)

**Forked sessions.** T3 Code forks a session when it continues one: Claude Code writes a new transcript with a new session ID, copies the conversation into it, and sets `forkedFrom` on each copied record. `extract_session` skips those records, because the source transcript already supplies them, and keeps the new work that follows. Copies still count toward segment boundaries, so `segment_index` can start above 0 in a fork. Rows stored before this filter existed stay in the database.

### Browser

The Firefox extension is a TypeScript build (`extension/firefox/`); the daemon-side adapter is `native_messaging.rs`. The extension only captures from allow-listed domains (`[browser.allowlist]` in `config.toml`). Page content is extracted via Mozilla Readability on page departure — full readable article text plus URL, title, dwell time, and scroll depth. URL query parameters listed in `[browser.url_redaction]` are stripped before storage.

**Permanent install (survives Firefox restarts):** `mise run install:ext` builds the extension, packages it as an unsigned `.xpi`, and side-loads it into the Firefox Developer Edition profile at `~/Library/Application Support/Firefox/Profiles/*.dev-edition-default/extensions/hippo-browser@local.xpi`. Requires `xpinstall.signatures.required = false` in `about:config` (Dev Edition only). `mise run install` invokes this automatically. `hippo doctor` verifies the `.xpi` is present when a Dev Edition profile exists. Use `about:debugging → Load Temporary Add-on` only for active extension development — those loads are cleared on restart.

The native messaging manifest at `~/Library/Application Support/Mozilla/NativeMessagingHosts/hippo_daemon.json` is installed by `hippo daemon install --force`.

### Workflow runs (GitHub Actions)

Opt-in via `[github] enabled = true` and a token in `HIPPO_GITHUB_TOKEN` (env var, `~/.config/zsh/.env`, or `gh auth token`; see `config/config.default.toml` for full token-scope guidance). Polls the Actions API every `[github] poll_interval_secs` (default 60), upserts runs/jobs/annotations/log excerpts, and enqueues for enrichment.

There is no real-time invariant — doctor's source-freshness probe (`crates/hippo-daemon/src/commands.rs::source_freshness_probes`) checks `MAX(workflow_runs.started_at)` against soft (3 d) and hard (30 d) thresholds.

### Xcode-side sources (ClaudeAgentConfig + Codex)

Two LaunchAgents write into the shared `agentic_sessions` table. The ClaudeAgentConfig path (`com.hippo.xcode-claude-ingest`) still uses the Python script `scripts/hippo-ingest-claude.py`. The Codex rollout path (`com.hippo.codex-session`) is a Rust poller: `hippo codex-poll` runs `codex_session::poll_tick`, which walks `~/.codex/sessions` (+ archived + the Xcode CodingAssistant directory) for `rollout-*.jsonl` files, parses their distinct JSONL envelope (`session_meta`, `response_item/function_call`) natively in Rust, and upserts segments into `agentic_sessions`. Both paths share the `agentic_enrichment_queue` enrichment path.

### Cursor Agent sessions

The Cursor poller (`com.hippo.cursor-session`) is a Rust poller: `hippo cursor-poll` runs `cursor_session::poll_tick`, which walks `~/.cursor/projects` recursively for `agent-transcripts/**/*.jsonl` files (main sessions and subagents). Cursor transcripts carry no per-line timestamps; segments are bounded by accumulated character count and time-stamped from the file mtime. Subagents are ingested as their own `agentic_sessions` rows with `is_subagent=1` and `parent_session_id` set. The poller shares the `agentic_enrichment_queue` enrichment path with Claude Code, Codex, and other `agentic_sessions` sources. Capture-health key is `agentic-session-cursor`; watchdog invariant I-15 gates on `consecutive_failures > 3`.

### Opencode sessions

Polled (not watched) — opencode owns its SQLite DB and we open it read-only, so we cannot subscribe to writes the way the Claude FS watcher does for JSONL files. `hippo opencode-poll` runs every `[opencode] poll_interval_secs` (default 30 s) under `com.hippo.opencode-poll`.

Schema-wise this source is harness-agnostic by design: `agentic_sessions` carries a `harness` column (`'claude-code'`, `'opencode'`, `'codex'`) and is the destination for any future agentic-harness poller. v14 only wires opencode; codex/claude-code rows in this table are aspirational.

Change detection is a **per-session watermark**, not a global cursor. Each tick full-scans opencode's `session` table and compares every row's `time_updated` against the `end_time` Hippo already stored for that same session in `agentic_sessions` — the row keyed by `(session_id, harness='opencode')` (a session with no such row is new; one whose source `time_updated` exceeds its stored `end_time` has grown). `INSERT … ON CONFLICT DO UPDATE` keeps the destination row idempotent across re-reads. Because each session is its own watermark, this is gap-free and duplicate-free under partial failure: a failed upsert rolls back, leaving `end_time` behind, so that one session is retried next tick while unchanged siblings — including same-millisecond ones — are left alone. (Opencode does **not** use `agentic_cursor`; that table now serves only the codex per-file cursor. The earlier global-cursor design produced an unbounded duplicate-node "loop of sadness" at the watermark boundary and a partial-failure lost-update — both eliminated by going per-session.)

`agentic_sessions.summary_text` is built at write time from the opencode columns we have (`title`, `agent`, `model`, snapshot diff stats). The brain's `_enrich_opencode_batches` reads this column verbatim as the LLM prompt body, so any future enrichment quality work flows through `build_summary_text` in `opencode_session.rs`.

The brain side mirrors `agentic_sessions.py`: `claim_pending_opencode_segments` flips queue rows to `processing`, the LLM call produces a `knowledge_nodes` row, `write_opencode_knowledge_node` links via `knowledge_node_agentic_sessions` and closes out the queue entry. Eligibility filter (in `enrichment.py::is_enrichment_eligible`) skips sessions with `<3` messages and no diffs/commits.

No production probe yet — `hippo probe --source agentic-session-opencode` and `agentic-session-codex` run assertion-only canaries (see rows 8 and 12). The doctor freshness check uses the opencode DB's own mtime as a suppression signal so an idle day in opencode doesn't fail the run.

### Agent-eval records

`hippo ingest agent-eval <file.jsonl>` imports review runs, findings, verdicts, escaped defects, and benchmark runs written by the blind-review producers. It is not a capture source: no daemon, watcher, or poller runs it, it writes no `source_health` row, adds no watchdog invariant, writes no fallback JSONL, and enqueues no enrichment. The producer runs it on its whole ledger after every write; known ids are skipped, so the rerun is cheap and idempotent. The command prints `written W, skipped S, rejected R` and exits 1 when no line was written or skipped. Rows never reach a derived index or an outbound flow (AP-14). Their free text expires after 90 days through `hippo gc-event-payloads --confirm`, except for accepted findings and all escapes. Contract and record format: [`docs/superpowers/specs/2026-10-25-agent-eval-schema-design.md`](../superpowers/specs/2026-10-25-agent-eval-schema-design.md); tables: [`docs/schema.md`](../schema.md#agent-evaluation-records-v29).

### Probes

Synthetic events sent through each path every 5 minutes. Probe rows are tagged with a per-run UUID in `probe_tag IS NOT NULL` and are filtered out of every user-facing query. The filter is enforced both upstream (the daemon never enqueues probe events for enrichment) and downstream (every query in `commands.rs`, `mcp.py`, `retrieval.py` adds `AND probe_tag IS NULL`). A Semgrep rule blocks new query call-sites that omit the filter. (See [`anti-patterns.md`](anti-patterns.md) AP-6.)

## Adding a new source

The full contract for a new capture source is documented in [`adding-a-source.md`](adding-a-source.md). It covers the eleven required pieces: source identity, schema migration, capture path, redaction, probes, eligibility predicate, brain enrichment path, watchdog invariant, doctor check, test matrix, and documentation. A worked example (hypothetical `bash` source) walks through every step with concrete file references.
