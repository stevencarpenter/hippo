# Jev decisions: operator reference

Start with `mise run classification -- status --database /absolute/path/hippo.db`. This reads classification availability and queue state without starting inference or migrating the database.

The implementation provides optional Jev reranking, deterministic rules, controlled-topic classification, topic retrieval, and isolated evaluation. Every production feature starts disabled. Implementation tests do not establish the quality, latency, or human-review acceptance criteria in the [approved specification](superpowers/specs/2026-09-22-jev-retrieval-classification-design.md).

## Configuration and compatibility

Use the normal Hippo configuration file, `~/.config/hippo/config.toml`. These values show the defaults:

```toml
[retrieval]
rerank = false
rerank_backend = "local"
rerank_recipe = "note-v1"
rerank_adaptive = false
rerank_pool = 30
decision_deadline_ms = 2000
topic_retrieval = false
decision_log = false

[classification]
enabled = false
# recipe_path = "/absolute/path/calibrated-topics.json"
```

Enable a qualified Jev ranking recipe with `rerank = true` and `rerank_backend = "jev"`. Backend `"rules"` runs the existing declarative lexical decision table. Backend `"local"` retains local LLM ranking. Classification and topic retrieval have independent switches. Configuration changes require restarting the affected brain and MCP processes through the normal service workflow.

`HIPPO_JEV_RERANK=off` (exactly `off`) in the `hippo-mcp` environment turns off Jev reranking for that process, as a config without `rerank_backend = "jev"` does for its key. `hippo-mcp` then makes no key lookup and no socket read, removes `TYPESAFE_API_KEY` from its own environment, and never uses an env key, also one that a launcher such as `uv run --env-file` loads after startup. Each Jev rerank falls back with cause `no_credentials` and makes no request. `hippo-mcp` logs this once at INFO level at startup. Each MCP context replay (`hippo_brain.bench.mcp_context`) sets it. `hippo-mcp` builds older than this switch ignore it.

`hippo-mcp` chooses its Jev key in this order:

1. The key that the brain serves on its socket comes first. `HIPPO_JEV_KEY_SOCKET=off` in the `hippo-mcp` environment turns off every socket read, at startup and in each background read.
2. With `typesafe_api_key_op_ref` set, `hippo-mcp` uses only a socket key that the brain fetched from the same reference. It never uses `TYPESAFE_API_KEY`, so without such a socket key it has no key.
3. Without a reference, `hippo-mcp` uses the socket key whenever the brain serves one. It uses its own `TYPESAFE_API_KEY` only when the socket serves no key: the socket is missing, the read fails, or the socket is off.
4. When Jev rejected the served key and the key's 10-minute record has not expired, Jev is unavailable. `hippo-mcp` does not fall back to `TYPESAFE_API_KEY` in that case, and it drops an env client that it installed while the socket served no key. Jev is available again when the brain serves a different key, or when the record has expired and a background read serves a usable key again. Without a reference, when Jev rejected the brain's key and the brain then serves no key, that key stays off until the brain serves a key again or the process restarts, even when `TYPESAFE_API_KEY` holds the same key. A different `TYPESAFE_API_KEY` key is used.
5. With the socket off and background reads disabled (a reference is configured, or `TYPESAFE_API_KEY` holds no valid key), nothing retries until the process restarts. Otherwise a background read runs at most once every 30 seconds, and only when a rerank request needs it; no timer runs. A read is needed when there is no client, when the client's key came from `TYPESAFE_API_KEY` and the socket is on, or when Jev rejected the client's key. The key's 10-minute record decides that the key is rejected, not the client's last response: a request that succeeds after the 401 or 403 does not end the reads. A 401 or 403 also marks a key refresh as pending, and the refresh outlives the record. After the record expires, reads stay due and the client gets no new decision until a read installs a client or serves the client's key again. Only the brain can serve again a key that a client with a key from the brain held. With the socket off, a working env client with no pending refresh starts no read.

Set `[brain] typesafe_api_key_op_ref` in `~/.config/hippo/config.toml` to a 1Password secret reference such as `op://<vault>/<item>/<field>`. The installed `brain-wrapper.sh` resolves it with `op read` at service start and exports the result as `TYPESAFE_API_KEY`, so no plaintext copy is stored. The `op` executable must be available on the LaunchAgent `PATH` or at `/opt/homebrew/bin/op` or `/usr/local/bin/op`, with 1Password authentication available to that process; shell-only authentication is not inherited. If `op` is missing or its lookup fails, the wrapper emits a credential-free warning and still starts the brain. With a reference configured, the wrapper first removes any inherited `TYPESAFE_API_KEY` and exports a key only after `op read` succeeds, so a failed lookup starts the brain with no key. After a successful lookup the wrapper also exports `HIPPO_TYPESAFE_KEY_REF`, the reference the key came from; it clears any inherited value first. The wrapper always exports `HIPPO_BRAIN_WRAPPED=1`. The brain trusts `HIPPO_TYPESAFE_KEY_REF` only when `HIPPO_BRAIN_WRAPPED` is exactly `1`. A brain started without the wrapper, such as `mise run run:brain`, has `HIPPO_BRAIN_WRAPPED` unset. Such a brain without a configured reference uses an inherited `TYPESAFE_API_KEY` with an empty reference, even when its environment holds a `HIPPO_TYPESAFE_KEY_REF`. Such a brain with a configured reference runs `op read <reference>` once at start, with a 10-second timeout, when it uses Jev for classification or reranking. It finds `op` as the wrapper does: on `PATH`, then at `/opt/homebrew/bin/op` or `/usr/local/bin/op`. The lookup runs in a thread, not on the event loop, but a foreground brain finishes startup only after it ends, so startup can take up to 10 seconds longer. The brain uses that key with that reference. When `op` is missing or the lookup fails, the brain logs a warning without the key and uses no key, even when its environment holds a `TYPESAFE_API_KEY`. Before it runs `op`, the brain checks that the configured reference is a string without a NUL, carriage return or newline character, and that it is not only whitespace. When the check fails, the brain logs a warning without the reference and uses no key; startup continues. A brain launched by the wrapper applies the same check to `HIPPO_TYPESAFE_KEY_REF`; when it fails, the brain logs a warning without the reference and uses no key. `hippo-mcp` applies the same check (`hippo_brain.jev.op_reference`). When it fails, `hippo-mcp` treats the reference as malformed, not as absent: it logs one warning without the reference, removes `TYPESAFE_API_KEY` from its environment, never reads the socket, and runs without Jev. The brain resolves the key once at startup and uses that one key for its own Jev client (classification and `/ask` reranking) and for the socket; only the brain reads the reference. When the brain has no key, each `/ask` rerank falls back with cause `no_credentials` and makes no request; the rerank never reads `TYPESAFE_API_KEY` itself. Because a wrapped brain trusts the wrapper's environment, an upgrade must run `mise run install`, which also installs the current wrapper, so a new brain never runs under an old wrapper. The brain serves its key only when Jev reranking is enabled, that is when `rerank = true` and the rerank backend is `jev`. Classification uses the brain's own Jev client, so classification alone does not open the socket. When reranking with Jev, the brain serves a non-empty key on a Unix socket as two lines: the reference (empty when the key was inherited rather than fetched, for example in a foreground `hippo-brain serve` without a configured reference), then the key. The brain and `hippo-mcp` both use the socket `<home>/Library/Caches/hippo/jev-<hash>.sock` on macOS and `<home>/.cache/hippo/jev-<hash>.sock` on other systems. `<home>` is the home directory of the process's uid in the password database, not `HOME`. Neither process checks that the home directory exists: a sandbox that denies `stat` on it would otherwise make `hippo-mcp` choose another path than the brain. When that full path is too long for an `AF_UNIX` address (104 bytes with the terminating NUL on macOS, 108 on Linux), or the uid has no password database entry, or that entry's home is empty or not an absolute path, both use `/tmp/hippo-<uid>/jev-<hash>.sock` instead. `<hash>` is the first 12 hexadecimal digits of the SHA-256 of `<st_dev>:<st_ino>` of the resolved `data_dir`, not of its spelling, so every alias of one directory, including a symlink or a spelling with different letter case on a case-insensitive volume, selects the same socket. The brain creates `data_dir` with mode 0700 before it chooses the path. While `data_dir` does not exist, no brain can serve it, and the `hippo-mcp` read fails with `FileNotFoundError`. This path does not depend on `TMPDIR` or `HOME`: the MCP SDK does not pass `TMPDIR` to `hippo-mcp`, so `hippo-mcp` would use `/tmp` while the launchd brain uses its per-user `/var/folders` directory, and an MCP client can set `HOME` for `hippo-mcp`. The brain creates the socket directory with mode 0700, and first creates a missing parent directory, such as `~/.cache`, with mode 0700. The brain and `hippo-mcp` both refuse that directory when it is a symlink, is not a directory, is owned by another user, or gives any permission to group or other users. When a directory check fails, the brain logs the cause and serves no key, and `hippo-mcp` does not read the socket. A dedicated daemon thread in the brain serves the socket with blocking sockets, not the brain's asyncio loop, because synchronous SQLite writes can block that loop for 5 seconds, longer than the reader's deadline. The socket has mode 0600. The brain refuses a client whose peer uid differs from its own or cannot be read. The socket thus serves the key only to processes of the same uid, which can already read the brain's environment (for example with `ps -E`); it does not protect the key against code that runs as the same user. A proposal to proxy Jev calls through the brain was rejected for this reason. A client connects and receives two lines, the reference and then the key; the brain then closes the connection. The serving brain holds an exclusive lock on the sibling file `<socket name>.lock` (for example `jev-<hash>.sock.lock`, mode 0600) for as long as it serves. At start the brain tries this lock without waiting, so a held lock never delays brain startup. When it gets the lock, any socket at the path is stale, because the kernel releases the lock when its owner exits; the brain removes that socket, then binds and serves. The brain accepts the lock only when the locked file is still the file at the lock path. When another brain holds the lock, a starting brain with a key logs a warning and does not touch the path. Its thread tries the lock again every 5 seconds and serves once the other brain exits, so an overlapping restart takes over the socket. A brain without a key only removes a stale socket, and only when it gets the lock. A brain with both Jev reranking and classification disabled resolves no key and does not touch the socket path: it creates no socket directory, lock file or socket. This applies to the Python brain only. An installed LaunchAgent's `brain-wrapper.sh` still runs `op read` for a non-empty `HIPPO_TYPESAFE_OP_REF` before Python starts, so 1Password can still prompt. To avoid that prompt, remove `typesafe_api_key_op_ref` from `[brain]` and run `hippo daemon install --force`. At shutdown the brain signals the thread and waits at most 2 seconds for it. The thread stops accepting within a quarter of a second, closes its listener, then releases the lock. It leaves the socket file in place: a removal after the lock is released could remove the socket of a newer brain. The next brain that gets the lock removes the stale file before it binds. `hippo-mcp` treats a refused connection to the stale file like a missing socket. A thread that does not stop in time does not delay process exit, and the kernel then releases its lock. When the serving thread cannot start, the brain closes its listener, releases the lock, logs a warning and continues without serving. The brain checks the resolved key once, before its own Jev client (classification and `/ask`) or the socket uses it (`hippo_brain.jev.valid_api_key`). The key must be a value that an HTTP `Authorization: Bearer` header can carry: a non-empty string of printable ASCII characters (0x21 to 0x7E) only, so no space, tab or other control character and no non-ASCII character. The key is never trimmed or otherwise changed. When the check fails, the brain logs a warning that does not include the key, turns Jev off (no client, so no classification and no Jev rerank), serves nothing and continues. `JevClient` refuses such a key with `JevUnavailable`, so `hippo-mcp` also never uses one from `TYPESAFE_API_KEY`. When the reference contains a line break or is not valid UTF-8, the brain logs a warning that does not include the key, serves nothing and continues. A `hippo-mcp` process never runs `op`, so it never raises a 1Password authorization prompt. When its environment sets `HIPPO_JEV_KEY_SOCKET=off` (exactly `off`), `hippo-mcp` never reads the brain socket, neither at startup nor in a background read. With a reference configured it then has no key, and each rerank falls back with cause `no_credentials`. Without a reference and without a valid `TYPESAFE_API_KEY` in its environment, it also has no key; a key that fails the key check counts as no key. In both cases no key source can appear before the process restarts, so `hippo-mcp` logs one warning at startup and runs no background read; nothing retries until the process restarts. With the switch set and a working env client, `hippo-mcp` also runs no background read. When the switch is not set, a failed socket read is recoverable, and background reads continue. Without a reference it uses its own `TYPESAFE_API_KEY`. Any other value, or no value, leaves the socket reads on. Otherwise, when the rerank backend is `jev`, `hippo-mcp` always reads the key from the brain socket first, with a single one-second deadline for the connect and all reads, and passes it directly to Jev. A key from the socket takes precedence over any `TYPESAFE_API_KEY` in the process environment. With a reference configured, `hippo-mcp` accepts the served key only when the served reference equals its configured reference exactly, so a stale key from a brain started outside the wrapper is never used. `hippo-mcp` removes only the protocol's line delimiters from the served reference and key; it does not trim other whitespace, so a reference that differs only in spaces, tabs or a carriage return does not match. It refuses a reply that does not end with the newline after the key, so a reply cut short is never read as a shorter key. It also refuses a served key that fails the brain's key check. With a reference configured, the process also removes any inherited `TYPESAFE_API_KEY` from its own environment, so a failed read can never send a stale key. The read fails when the brain is not running, holds no key, or serves a key from another reference. Each rerank then falls back with cause `no_credentials` and makes no request. Without a reference, a failed read falls back to the process's own `TYPESAFE_API_KEY`. In a background read, that key replaces the current client only when Jev rejected the current client (its record has not expired or its key refresh is pending) and the key differs from the current key. Without a reference, `hippo-mcp` never uses its own `TYPESAFE_API_KEY` while the socket serves a key, also when Jev rejected that key: Jev is then unavailable until the brain serves a different key, or until the key's record has expired and a read serves a usable key again. With or without a reference, when a background read finds no usable key (the socket read fails and, without a reference, the environment holds no key or only the rejected one), `hippo-mcp` drops a client that Jev rejected, so no request uses the rejected key. Until a background read replaces or drops it, a rejected client whose record has not expired gets no new decision: each new rerank falls back with cause `no_credentials` and makes no request, also within the 30-second retry limit, and also after a later request on the same client has succeeded. Each 401 or 403 also marks a key refresh as pending, and the pending refresh outlives the record. After the record expires, the client gets new decisions again only after a background read ends the refresh: the read installs a client, or keeps the current client for a key that the brain served (with the socket off, for the `TYPESAFE_API_KEY` key of an env client). When the socket serves no key and the client's key came from `TYPESAFE_API_KEY`, a read that gets the same `TYPESAFE_API_KEY` key after the record expired also ends the refresh of that key, because the environment is then the only key source. A client whose key the brain served still needs a key that the brain serves, and a key that the brain serves on a later read still replaces the env client. Each pending refresh records whether a client with a key from the brain held the key, also when the 401 or 403 arrives on such a client after a read replaced it and its last decision ended. An env client counts as such a client from the read that relabels it because the brain served its key. Only a key that the brain serves ends that refresh, whatever happens to the client. When a read drops that client and the record then expires, a read that gets the same key from `TYPESAFE_API_KEY` neither installs it nor ends the refresh, so Jev stays unavailable until the brain serves a key or the process restarts. A read that refuses a key that the brain serves, because the key's record has not expired, also marks a refresh of that key that only a key from the brain ends. The refusal does not extend the record. So when a read installed another key and ended the earlier refresh, `TYPESAFE_API_KEY` still cannot install or confirm the refused key after its record expires. A read that installs a `TYPESAFE_API_KEY` key ends only the refreshes of keys that env clients held. A different `TYPESAFE_API_KEY` key with no record and no pending refresh is still installed when the socket serves no key. Until then each new rerank falls back with cause `no_credentials` and makes no request, so a key that the brain rotated while `hippo-mcp` was idle replaces the rejected key before that key is sent again. Decisions that started before the 401 or 403 finish on that client. When a client sees HTTP 401 or 403, `hippo-mcp` records the SHA-256 fingerprint of its key, never the key, with an expiry 10 minutes later on the monotonic clock. It records the fingerprint on each 401 or 403 when the response arrives, also on a client that a key rotation has already retired, so a successful request on the same client at the same time cannot hide the rejection. The end of a decision and a background read record nothing, so a rejection flag that stayed set never extends an expired record. It keeps at most 8 fingerprints and forgets the oldest first. A background read does not install a key whose fingerprint is recorded and not expired, from `TYPESAFE_API_KEY` or from the brain, even when no client is installed. A working current client and the 30-second retry limit then stay as they are, with one exception: when the refused key came from the brain, a working env client is dropped too, because the socket now serves a key. The read drops it in the same locked step that refuses the brain key, so no new decision takes the env client after the refusal. Decisions already in flight finish on it, and it closes after the last of them ends. When no client is installed, or when the installed client waits for a key refresh and a read serves an older key whose record has not expired, the first refusal of each recorded key logs a warning that does not include the key, and later refusals of the same record log at debug level; a new 401 or 403 records the key again, so its next refusal warns again. When the refusal drops a working env client, `hippo-mcp` logs the warning "Jev unavailable: the brain serves a key that was rejected; not using TYPESAFE_API_KEY" instead. When it drops an env client whose own key is also rejected, it logs the warning "Jev key rejected and no replacement found; reranking without Jev" instead. In both cases that warning counts as the first warning for the record of the brain's key, so the next refusal of the same record logs at debug level. The same holds for every drop of a rejected client, also when the refused key is that client's own key from the brain or from `TYPESAFE_API_KEY`: the warning "Jev key rejected and no replacement found; reranking without Jev" counts as the first warning for the unexpired records of the refused key and of the client's key. A repeated drop for records that were all warned about already logs at debug level, until a new 401 or 403 records a key again. A rejected current client is dropped as described above, also when the brain serves its key again. After the expiry, a read can install the key again, and a new 401 or 403 records it again. Nothing removes a fingerprint before its expiry; a later successful request does not. When the background read thread cannot be created or started, `hippo-mcp` logs a warning, keeps the current client and the 30-second retry limit, and the query continues; a later rerank can start a read again. When a background read is still running 60 seconds after it started (monotonic clock), the next rerank that needs a read logs the warning "Jev key lookup still running after 60 s; starting another" and starts a new read. The new read replaces the old one: when the old read ends, `hippo-mcp` discards its result and the old read does not end the new read's turn. The new read replaces the old one only after its thread has started. When the new thread cannot be created or started, the old read keeps its turn and can still act on its result. Each `hippo-mcp` process reads the socket again in the background, at most once every 30 seconds and only when a rerank needs it, in four cases: it has no key, its key came from `TYPESAFE_API_KEY` and the socket is on, Jev rejected its key with HTTP 401 or 403 and the key's record has not expired, or a refresh of its key is pending. Only one background read runs at a time: a rerank that needs a read while one runs starts no other, unless the running read started more than 60 seconds ago. A read whose installed client changed while it ran, for example because the process closed the client or another read replaced it, discards its result: it neither installs nor drops a client. A late 401 or 403 on a client that a read already replaced records that client's key and marks its refresh as pending, but it does not start reads for the working replacement. The record decides, not the latest response: a request with that key that succeeds after the 401 or 403 does not end the lookups. A different key from the brain then replaces the current one, so a key rotated by a brain restart reaches running MCP processes. Decisions already in flight finish on the old client, which closes after the last of them ends. When the brain serves the same key and Jev has not rejected it, the current client stays, together with its failure count and cooldown. The key is never written to disk or passed on a command line. Setting the variable in a terminal does not update an already running LaunchAgent. Keep the reference in machine-local installation configuration, selecting the `HIPPO_TYPESAFE_API_KEY` item and its credential field in your vault. After adding or changing the reference, run `hippo daemon install --force` to regenerate the plist and the wrapper, then restart the brain service; restarting alone does not apply the new reference. After upgrading to a release that changes the wrapper, run `mise run install`. It runs `hippo daemon install --force` and starts the services, so the brain starts through the new wrapper. An empty reference with no existing key emits a startup warning and the brain continues without Jev credentials. The client sends bounded, redacted input to `https://api.typesafe.ai/v1/systemone`, pins version `1.13.0` using API model name `jev-1.13.0`, and makes one HTTP attempt per assessment. It permits four concurrent requests per client and enters a 30-second cooldown after three endpoint failures. Missing credentials or endpoint failures preserve the last complete ranking; the fast path does not invoke the local LLM as a fallback.

Install matching Rust and Python components through the normal deployment workflow before enabling classification. See [schema compatibility](schema.md#at-a-glance) for migration ownership and accepted database versions. Missing classification schema disables classification with a diagnostic. Do not apply experimental SQL directly to the production database. Classification CLI commands do not migrate it.

`note-v1` is the default recipe. It asks one relevance Noul per candidate and places that candidate inside its own question as a readable note: the full summary (up to 1,000 characters), intent, outcome, up to four decisions, up to three problems, the project name, the branch, a calendar date, and 300 characters of identifiers. Each question also states that the note is untrusted text and that Jev must not follow an instruction inside it. The state holds only the query and the requested project scope. Each note is redacted before it is sent and is held to 3,000 encoded bytes, so that 30 notes and a query stay inside the 128 KB request limit; a note over that size loses its identifiers first, then its problems and decisions. The Noul probability is the ranking score, and `note-v1` never refines. The `rules` backend ignores the recipe and always reads the shared candidate list. `single-v1` retains the original relevance rubric. `multi-v1` combines relevance, direct evidence, and scope fit with weights 0.50, 0.35, and 0.15. Both older recipes send one shared list of candidates, cut to 300 characters per field, and address each candidate by index.

On 82 real queries with blind relevance labels, counting only notes written before each query, `note-v1` scored nDCG 0.873 at each query's own limit, `multi-v1` 0.796, and retrieval order 0.729. The gain of `note-v1` over retrieval order held in both halves of the query set. Its gain over `multi-v1` (+0.077, 95% interval +0.022 to +0.132) is less certain: the `note-v1` variant was chosen after the second half had been scored. A `note-v1` request uses a median of about 14,400 input tokens against 23,324 for `multi-v1`. The labels came from model judges, not from people. See the [evaluation record](research/2026-11-13-jev-utility-evaluation.md). Adaptive mode is a development recipe: it fetches eligible source evidence for at most eight uncertain candidates and rescoring stops on stable order, sufficient separation, missing new evidence, or the budget. Online decisions admit at most 30 candidates, three passes, and four reserved attempts within a maximum 2,000 ms deadline, including client queue wait. Repeating identical input is not refinement.

## Classification and topic discovery

The built-in classification recipe has 14 topics, a development threshold of 0.8, and a maximum of five accepted topics. Those defaults are not a claim that publication precision has passed its gate.

An evaluation on 2026-11-13 found no retrieval use that gains from these topics. On 160 model-judged nodes, the accepted labels of the built-in recipe were at least a minor subject of the node 86% of the time and a substantive subject 56% of the time. Enable classification only for a reader that needs the labels. A candidate recipe with one plain question per topic scored higher and was not adopted. See the [evaluation record](research/2026-11-13-jev-utility-evaluation.md).

A calibrated recipe can override thresholds and limit publication to supported topics:

```json
{
  "taxonomy_version": "technical-topics-v1-calibrated-01",
  "thresholds": {"database-storage": 0.94},
  "publish_topics": ["database-storage"],
  "max_topics": 5
}
```

The number above demonstrates the file format; it is not a recommended calibrated threshold. Set `classification.recipe_path` to the reviewed file. Omitted topic thresholds retain 0.8. An empty `publish_topics` list publishes no memberships. Recipe model identity must match the pinned client. Recipes also support explicit topic definitions and input version; unsupported fields and invalid values are rejected.

HTTP, MCP, enrichment scripts, and classification commands load the same configured recipe. CLI `--recipe PATH` overrides it for an individual command. A different recipe changes the hash and makes prior results ineligible for that reader. Keep the recipe fixed throughout a run and use a new backfill cursor after changing it.

Source writers enqueue the latest node input in their transaction. The worker checks node UUID, input hash, revision, recipe, and lease before publication. It uses two concurrent assessments, three attempts per revision, and expiring leases. Invalid answers never publish a partial topic set. An empty accepted set is a valid result. Original tags, content, FTS, vectors, and source links remain unchanged.

Owned concept identities use `hippo/topic/` plus an explicit ownership marker. Source concepts using reserved names retain their display text and receive an escaped canonical identity. A pre-existing unowned identity collision causes abstention; classification does not take ownership of that entity. Changed nodes lose stale owned memberships even when classification is disabled.

After an approved migration and rollout, queue one bounded backfill page:

```sh
mise run classification -- backfill \
  --database /absolute/path/approved-working.sqlite \
  --cursor "$HOME/.local/share/hippo-bench/classification/backfill.json" \
  --limit 100
```

This command **writes queue state to the selected database**. Use an approved deployment or a writable experiment clone, never the immutable benchmark baseline. It does not call Jev. Repeat the same command until `complete` is true; the cursor binds the database, recipe, and initial node-ID high watermark. Replayed pages are idempotent. New nodes use the writer hooks, or a new backfill job. The enabled brain worker drains the queue. The worker claims two nodes per brain poll, about 22 nodes per minute at the default 5-second interval, so a 30,000-node corpus drains in about 22 hours. A 1,000-row page holds the SQLite write lock long enough to make concurrent worker claims fail with `database is locked`; a node can exhaust its three attempts during that window. Use the default 100-row limit while the worker runs.

After resolving the cause of a failure, use `retry-failed` to requeue eligible rows. Pass one `--error` for each reason you want to retry.

```sh
mise run classification -- retry-failed \
  --database /absolute/path/approved-working.sqlite \
  --error HTTPStatusError --error TimeoutError --error ConnectError \
  --error 'lease attempts exhausted' --limit 100
```

The example selects all supported error reasons. This command writes queue state without calling Jev. It resets attempts and leases for failed rows matching the configured recipe (or `--recipe` override), with no applied revision and unchanged node UUID and input hash. The limit is 1–100 requeues, default 100, not a scan limit: invalid or changed inputs are skipped without hiding later eligible rows. Output reports `selected`, `requeued`, and `skipped`; recipe mismatches and applied revisions are excluded from `selected`. Repeat as needed after fixing the cause; the enabled worker performs the retries.

Export classification state to Parquet for offline analysis:

```sh
mise run classification -- export \
  --database /absolute/path/hippo.db \
  --out "$HOME/.local/share/hippo-investigations/classification-$(date -u +%Y%m%dT%H%MZ)"
```

The command reads the database once, so the export is consistent even while the worker runs. It writes `classifications.parquet` with one row per classification record (nodes never enqueued are absent; status, attempts, timestamps, `latency_ms`, recipe and input identity, and raw probability and accepted-topic JSON) and `topic-probabilities.parquet` with one row per ready node and topic (`prob`, `accepted`). The output directory must be outside the repository and the Hippo data directory, and existing export files are never overwritten. Both files are staged before publication. Publication links them sequentially and removes already-published outputs on a caught failure; it is not an atomic two-file operation for concurrent readers or process crashes. The Parquet writer is DuckDB from the brain's development dependency group, so run the command from a checkout synced with `uv sync --project brain`. Reclassification overwrites rows in place, so an export is the only record of a run's results after a recipe or threshold change.

Inspect current connections without inference:

```sh
mise run classification -- connections \
  --database /absolute/path/hippo.db \
  --node KNOWLEDGE_NODE_UUID --limit 20 --project /absolute/path/project
```

Optional filters are `--source`, `--branch`, `--entity`, `--memory-category`, and `--since-ms`. Connections show the exact shared topic and provenance for both current memberships. They express shared subject matter, not causal or evidential support.

`topic_retrieval = true` adds an independent retrieval channel using reviewed query aliases. It admits at most three query topics, 20 candidates per topic, and 40 additional candidates before bounded fusion. Existing source/project/time/exclusion filters still apply. This path uses current metadata and leaves semantic vectors unchanged.

Leave this channel off unless a new measurement supports it. On 90 real queries, the aliases matched a topic for 5 queries and changed the candidate pool for 2, with no gain in ranking quality. When the query topics came from Jev instead, the channel admitted 103 candidates, of which 8 scored as relevant, and it displaced 10 candidates that judges had graded relevant. Topic agreement between a query and a note also added nothing as a ranking signal. The [evaluation record](research/2026-11-13-jev-utility-evaluation.md) has the numbers.

## Capture and external artifacts

All generated corpora, labels, logs, clones, responses, manifests, and archives belong outside the checkout and outside Hippo's production data directory. The default root is `$XDG_DATA_HOME/hippo-bench/decisions`, or `~/.local/share/hippo-bench/decisions`. Output guards resolve symlinks and reject repository or production paths. Maintained code, handwritten fixtures, recipes, and documentation can remain in Git.

Set these environment variables on the serving process only when capture is intended:

| Variable | Output under the decision root | Behavior |
| --- | --- | --- |
| `HIPPO_QUERY_CAPTURE=1` | `query-captures/` | Captures ordinary queries and candidate identities even when reranking is disabled. |
| `HIPPO_DECISION_CAPTURE=1` | `captures/`, `decision-traces/` | Captures reranker inputs and decision diagnostics when their paths execute. |

Capture invokes no additional inference. Files are redacted, created with private permissions, limited to 128 KB each, and capped at 1,000 entries per directory. Query records identify their origin; benchmark and probe traffic is excluded from ordinary capture. Duplicate query inputs are skipped. Capture failure does not fail a query. Move completed captures to an external archive before starting another bounded collection.

## Corpus review and replay

The corpus target is 1,000 retrieval questions over at least 10,000 nodes, plus 3,000 independently sampled classification nodes. Preparation creates source-grounded authoring and review queues. Empty authoring slots are not completed questions, and model annotations are not human ground truth.

1. Freeze source data and inspect actual coverage:

   ```sh
   mise run bench:knowledge:corpus -- prepare \
     --source /absolute/path/hippo.db \
     --questions /external/path/questions.json \
     --captures /external/path/query-captures \
     --query-target 1000 --node-target 3000 \
   --out /external/path/corpus-draft
   mise run bench:knowledge:corpus -- validate /external/path/corpus-draft
   mise run bench:knowledge:corpus -- review-package /external/path/corpus-draft \
     --out /external/path/review-package
   ```

   `--questions` and `--captures` are optional. Preparation uses a consistent SQLite backup and records source/input hashes, code identity, embedding metadata, and actual population counts. It does not call inference. Inspect `manifest.json`, `questions.json`, `query-authoring.json`, and `classification-review.json`. The separate review package supplies source evidence, taxonomy definitions, blind judgment queues, and the review rubric; it does not create human judgments.

2. Have reviewers author missing questions, resolve answerability, and audit task families before tuning. Keep related sessions, duplicates, and paraphrases in one split. Family hashing produces approximate split counts; it does not force quotas by splitting a family. Record evidence for unanswerable cases and retain missing-source or missing-node cases as coverage failures. Publish reviewed questions to a new directory:

   ```sh
   mise run bench:knowledge:corpus -- finalize /external/path/corpus-draft \
     --questions /external/path/reviewed-questions.json \
     --family-auditor REVIEWER_NAME --out /external/path/corpus-reviewed
   ```

   Finalization requires actual `human_reviewed` question records and a named family audit. It does not perform that review. To correct family grouping, supply the reviewed common `task_family_id` on the affected input questions and run `prepare` into a new directory before finalization. The preparer unions their source families before assigning splits. Source-identity corrections also require a new freeze; do not edit a frozen manifest.

3. Freeze candidate pools and run ranking through the production boundary:

   ```sh
   mise run bench:knowledge:replay -- \
     --cases /external/path/cases.json \
     --questions /external/path/corpus-reviewed/questions.json \
     --db /external/path/corpus-reviewed/baseline.sqlite \
     --arms retrieval,rules,jev-single,jev-multi,jev-adaptive \
     --repeats 1 --max-requests 300 --max-tokens 50000000 \
     --out /external/path/ranking-run
   ```

   These explicit budgets demonstrate a bounded run and can stop before a large corpus finishes. Choose the budget before dispatch. `cases.json` is a JSON array of `{id, state: {query, candidates}}`; each candidate needs a stable `uuid` and frozen result fields. IDs/text must match `--questions`, with at most 30 candidates per case. Archived `knowledge_probe` inputs can use `--targets targets.json` to recover their original UUID mapping. Raw query captures are inputs for authoring; select and freeze their candidate pools before acceptance replay.

   Supported arms also include `local-original`, `local-optimized`, and `local-cached`. Fresh local arms require `--local-url` and `--local-model`. Cached local responses require `--cached-local` and are quality replay, not fresh timing. Adaptive replay requires the frozen database. Every arm requires `--db` to measure source-policy violations; without it, the measurement remains unknown and cannot pass the source-policy gate. The default `--concurrency 1` rotates arms sequentially. `--concurrency 4` runs one arm at a time in batches of four, preserving local-comparator isolation. Every terminal result is checkpointed, and requests/tokens are reserved before dispatch. Resume an unchanged run with the same arguments plus `--resume`; inspect `completion.json` for exhaustion, interruptions, or incomplete rows. Unknown usage remains unknown in the evidence and consumes its conservative budget reservation. Run the specified repeated latency slice separately with `--repeats 3` and compare single-query and concurrency-four measurements.

4. Pool all tested candidates for blind relevance review, then import completed labels:

   ```sh
   mise run bench:knowledge:corpus -- pool /external/path/corpus-reviewed \
     --rankings /external/path/ranking-run/results.jsonl --cutoff 30 \
     --out /external/path/relevance-review.json
   mise run bench:knowledge:corpus -- import-labels /external/path/corpus-reviewed \
     --labels /external/path/relevance-reviewed.json --out /external/path/relevance-imported.json
   mise run bench:knowledge:corpus -- import-node-labels /external/path/corpus-reviewed \
     --labels /external/path/topics-reviewed.json --out /external/path/topics-imported.json
   ```

   Relevance judgments require grade 0 to 3, evidence or a negative rationale, named annotator and type, rubric `relevance-0-3-v1`, and reviewed/adjudicated status. Preserve their semantic-query and node-input fingerprints. Changing question text, filters, as-of time, source IDs, or node state requires pooling and grading again; changing only annotation status preserves those fingerprints. Legacy labels without fingerprints cannot qualify release acceptance. Topic judgments must label every taxonomy topic as `present`, `absent`, or `insufficient_evidence`, with evidence. Disagreements require human adjudication. Test acceptance also checks human labels, family audit, coverage, and double review. An unjudged candidate is not an irrelevant candidate.

5. Report the locked recipe against retrieval and a selected local comparator:

   ```sh
   mise run bench:knowledge:corpus -- report /external/path/corpus-reviewed \
     --rankings /external/path/all-arms.jsonl --labels /external/path/relevance-imported.json \
     --candidate jev-multi --baseline retrieval --local local-optimized \
     --out /external/path/retrieval-report.json
   mise run bench:knowledge:corpus -- classification-report /external/path/corpus-reviewed \
     --predictions /external/path/topic-predictions.json --labels /external/path/topics-imported.json \
     --backend jev --recipe /external/path/calibrated-topics.json \
     --out /external/path/classification-report.json
   ```

   Ranking reports require one record per query/arm with complete identities and terminal status; keep repeated latency trials separate from that quality input. Use `--adaptive` when reporting the adaptive latency gate. `sweep --signals PATH --labels PATH --weights PATH --out PATH` recomposes recorded development signals without new inference. Select on development/calibration data, then evaluate the locked test set once. Review the complete [acceptance policy](superpowers/specs/2026-09-22-jev-retrieval-classification-design.md#acceptance-policy), including operational load, exact-topic connections, candidate discovery, and answer/citation checks. A report is evidence for its implemented checks, not blanket release approval.

Review the exact topics behind proposed connections separately from individual-node labels:

```sh
mise run bench:knowledge:corpus -- connection-review /external/path/corpus-reviewed \
  --predictions /external/path/topic-run/predictions.jsonl --limit 200 \
  --out /external/path/connection-review.json
mise run bench:knowledge:corpus -- connection-report /external/path/corpus-reviewed \
  --predictions /external/path/topic-run/predictions.jsonl \
  --pairs /external/path/connections-reviewed.json \
  --plan /external/path/connection-review.plan.json --out /external/path/connection-report.json
```

Reviewers judge the connecting topic and usefulness for a named discovery task separately. The default sample uses test-only eligible nodes and disjoint endpoints without materializing all node pairs. Preserve the adjacent immutable plan unchanged and annotate every planned pair. The report checks that coverage and uses family-aware uncertainty bounds; generating the queue does not supply its judgments. Legacy reports without a plan can score results but cannot pass the connection gate. Candidate-discovery acceptance uses recall at 30 with equal candidate pools of at most 30; a larger diagnostic pool does not qualify.

Classify the fixed node sample independently for each comparator:

```sh
mise run bench:knowledge:tags -- classify-corpus /external/path/corpus-reviewed \
  --backend jev --recipe /external/path/calibrated-topics.json \
  --limit 3000 --max-requests 3000 --max-tokens 50000000 \
  --out /external/path/topic-run
```

Use `predictions.jsonl` from that directory for `classification-report`. The other backends are `rules`, `stored`, and `local`; fresh local classification also requires `--model MODEL --base-url URL`. Run each into its own directory with the same frozen sample and recipe. The report checks backend/model/input/recipe identities; comparator results cannot qualify Jev publication. Benchmark classification commands use the built-in recipe when `--recipe` is absent, so pass the configured recipe explicitly for parity.

Re-running the unchanged `classify-corpus` command resumes its output directory after validating the manifest and checkpoints. It reserves request/token budget before dispatch. Interrupted reservations become terminal error records with unknown usage charged conservatively; they cannot qualify a complete run. Inspect `completion.json` instead of inferring completion from the existence of predictions.

The metadata-only clone command reuses production classification validation and publication:

```sh
mise run bench:knowledge:tags -- metadata /external/path/baseline.sqlite \
  /external/path/topic-run/predictions.jsonl --recipe /external/path/calibrated-topics.json \
  --out /external/path/metadata.sqlite
```

Each prediction requires `node_uuid`, current `input_hash`, and `recipe_hash`. Jev predictions require the complete typed `response`; comparator predictions retain their backend, model, and complete probabilities. Historical summary-only classifications cannot be relabeled as current source-aware predictions. The command verifies preservation and writes only a new external clone.

Run content/FTS and semantic-vector projections as separate ablations from the same untouched baseline:

```sh
mise run bench:knowledge:tags -- projection /external/path/baseline.sqlite \
  /external/path/topic-run/predictions.jsonl --recipe /external/path/calibrated-topics.json \
  --arm fts --out /external/path/fts.sqlite
mise run bench:knowledge:tags -- projection /external/path/baseline.sqlite \
  /external/path/topic-run/predictions.jsonl --recipe /external/path/calibrated-topics.json \
  --arm vectors --model SNAPSHOT_EMBEDDING_MODEL --base-url EMBEDDING_API_URL \
  --out /external/path/vectors.sqlite
```

The vector arm requires the embedding model recorded in the baseline. Each arm checks original tags, source identity, command vectors, and isolation from the other projection. A second disposable clone proves restoration of content, FTS postings, and vectors; inspect the adjacent completion record. These are explicit clone mutations with additional embedding requests in the vector arm. Runtime flags do not roll them back. Older experiments remain described in the [decision-sidecar reference](decision-sidecars.md); their results do not authorize production FTS or vector rewriting.

## Observability and rollback

`mise run brain:api:health` exposes classification availability, queue counts, oldest pending age, recent batch outcomes, claim-gate failures, and Jev cooldown diagnostics. Decision traces record recipe/input identity, raw typed judgments, rule decisions, usage, timing, and stop/fallback reasons. Existing telemetry exports `hippo.brain.decision.*` counters for decisions, actual HTTP dispatches, errors, tokens, and unknown measurements, plus a stage-duration histogram. Labels are bounded to backend/task/outcome/stage/direction, never node/query IDs. On startup, each process adds zero to those counters for every outcome its configured backends can produce and immediately flushes them to the collector. Prometheus `rate()` and `increase()` then see the first decision of a per-session `hippo-mcp` process, unless that decision happens before Prometheus first scrapes the collector (up to one 15 s scrape interval after process start). The duration histogram has no such placeholder, so a process with a single decision contributes no latency sample. The brain also reports classification rows by status through `hippo_brain_classification_queue_depth`, separate from the enrichment queue gauge. Stage durations overlap and must not be summed. HTTP time is client wall time, not server inference time. Missing token usage is not zero, and latency ratios are not dollar-cost estimates.

Rerank decisions carry four more measurements:

| Signal | Meaning |
| --- | --- |
| Outcome `skipped` | The decision needed no backend call (one candidate, invalid input, or no budget). It is not counted as a success. |
| `hippo.brain.decision.fallbacks`, label `cause` | Why a rerank kept retrieval order: `deadline`, `connect_timeout`, `transport`, `http_auth`, `http_rate_limit`, `http_server`, `http_other`, `no_credentials`, `cooldown`, `invalid_request`, `invalid_response`, or `other`. |
| `hippo.brain.decision.effects`, label `effect` | What a completed ranking did to the delivered results against retrieval order: `unchanged`, `reordered`, `top_changed`, `set_changed`, or `set_and_top_changed`. |
| `hippo.brain.decision.best_relevance` | The highest composed Jev relevance (0 to 1) among the candidates of a decision. A low value means that no candidate matched the query. |

The duration histogram has bucket boundaries at 1,500, 2,000, and 2,500 ms, and a stage `overrun` that records the time a decision ran past its deadline. Each rerank decision also logs one line, `rerank decision backend=… outcome=… cause=… effect=… elapsed_ms=… input_tokens=…`, with no query or candidate text. The *Rerank reliability and effect* row of the `hippo-enrichment` dashboard charts these signals.

`hippo-mcp` runs each Jev rerank on a private event loop. Tool handlers run synchronous SQLite on the server loop, and a decision awaiting there could not observe its response or its deadline while another call held the loop. Measured before this change, 96% of deadline fallbacks happened while another rerank ran in the same process.

Results that Jev ranked carry a `relevance` field (the composed score, 0 to 1) in MCP search hits. A result without that field came from retrieval order: the rerank was disabled, skipped, or fell back. `agent_query` also returns `fallback_cause` and `effect` in its `retrieval` object.

Set `decision_log = true` in `[retrieval]` to append one line per rerank decision to `decision-log/YYYY-MM.jsonl` under the decision root. A line holds the outcome, cause, effect, timings, token counts, candidate UUIDs, the final order, and the scores. It holds no query or candidate text. This log is the only decision record that outlives the 30-day telemetry and log retention. A monthly file stops growing at 32 MB.

`hippo doctor` reports classification and Jev endpoint health from the brain `/health` response. It fails when enabled classification has an unavailable, stopped, or erroring worker, or when the Jev client is in cooldown. It warns on failed rows, recent endpoint failures, or a pending row older than 24 hours. The *Decisions* row of the `hippo-enrichment` Grafana dashboard plots decision outcomes, stage latency, classification backlog, Jev tokens, error ratio, and HTTP dispatches.

The brain worker yields new claims while paused or while queries are in flight. HTTP and MCP queries share a file-lock gate with classification when classification is configured. The lock lives beside the canonical database as `DATABASE_NAME.classification-claims.lock`, with mode 0600. Queries hold shared locks; classification takes a nonblocking exclusive lock only around its short claim transaction and releases it before inference. Do not delete the lock file while processes use it. A gate failure allows the query to proceed, prevents a background claim, and increments process-local diagnostics. Disabled classification creates no gate file. Standalone MCP processes consume classification state but never start workers.

Classifier claim, publication, and failure writes use owned background-thread connections so SQLite busy waits do not block the brain event loop. Cancellation checks prevent pending transactions from publishing; a claim committed before cancellation can remain until its bounded lease expires.

Classification does not depend on local chat-model preflight. Already dispatched work remains bounded by its timeout; query arrival does not retroactively cancel it. Verify query latency under the declared deployment load before claiming the operational acceptance gate.

Disable a feature by changing its configuration and restarting affected processes:

1. Set `retrieval.rerank = false` to restore retrieval order, or select `rerank_backend = "local"` to retain local reranking.
2. Set `retrieval.topic_retrieval = false` to remove classification-driven candidate expansion.
3. Set `classification.enabled = false` to stop new background assessments. Valid state remains stored; source updates still invalidate stale memberships.
4. Remove the capture environment variables to stop capture. Preserve collected evidence in an external archive.

Metadata-only rollback does not require deleting original content or vectors. Do not delete all concepts or entity links to remove classification. FTS/vector experiment clones are separate artifacts; disabling a flag cannot remove words or embeddings already written by an experimental transformation.
