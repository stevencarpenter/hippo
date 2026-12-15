# MCP Tool Reference

Full reference for hippo's MCP server. Every tool that `hippo-mcp` exposes, with arguments, return shapes, examples, and selection guidance. The main MCP server source is `brain/src/hippo_brain/mcp.py`; optional checkpoint tools are in `brain/src/hippo_brain/investigation_tools.py`.

**Before citing evidence:** read [`docs/capture/source-trust-contracts.md`](capture/source-trust-contracts.md) for per-source identity, timestamp, freshness, and safe-citation semantics. Eligibility filters (what retrieval excludes by default) are in [`docs/capture/retrieval-eligibility.md`](capture/retrieval-eligibility.md).

For setup (adding hippo to your MCP config), see the [README's MCP Server section](../README.md#mcp-server).

**Which copy runs.** Run the server from the installed brain, `uv run --no-sync --project ~/.local/share/hippo-brain hippo-mcp` (use the absolute home path in config files). `scripts/install.sh` syncs that directory with `uv sync --locked`, which installs the `hippo-mcp` console script (`brain/pyproject.toml`, `[project.scripts]`) together with the brain service, so both run the same version. `hippo doctor` prints `MCP server version`: `[OK]` when the installed version matches the running brain, `[WW]` when it differs (restart the brain service, or reinstall), `[!!]` when `.venv/bin/hippo-mcp` is missing. A running MCP session keeps its old code until the agent restarts it. For the trust-boundary discussion (what granting MCP access actually exposes), see the [README's Privacy and Security section](../README.md#privacy-and-security).

## Tool selection guide

| You want… | Reach for | Why |
|---|---|---|
| A synthesized prose answer with cited sources | `ask` | Performs retrieval + LLM synthesis end-to-end. The slowest tool (measured over 182 agent calls in October 2026: 20.6 s at p50, 52.8 s at p90) but most useful for "what was I working on?" / "how did I fix that?" / "why did we choose X?" |
| A compact answer plus evidence packets in one call | `agent_query` | Modes: `known`, `evidence`, `recent`, `decisions`. Returns bounded answer, hits with `evidence` (inline `freshness` + `confidence`), aggregated `freshness`, and `conflicts` when stale or contradictory evidence is detected. |
| Captured replies rather than enriched design decisions | `agent_query(mode="decision_evidence")` | Returns matching question/answer pairs on their Codex segment citation. No inference or transcript-file lookup. |
| Explicitly save work before compaction or interruption | `save_investigation` (opt-in) | Saves structured agent reports and records declared file fingerprints. It does not infer a checkpoint from history. |
| Resume an explicitly saved investigation | `resume_investigation` (opt-in) | Finds a checkpoint by question/path words or exact reference and rechecks declared dependencies. |
| Propose a procedure from selected native shell records | `propose_procedure` (opt-in) | Makes one bounded local inference request. Returns a review-only interpretation with source quotes and unknown conditions. |
| Bind a procedure candidate's parameters | `bind_procedure` (opt-in) | Rechecks selected source fields and returns literal argv data. It does not execute or validate the procedure. |
| Find implementation candidates across admitted projects | `find_implementation_analogues` (opt-in) | Searches structured checkpoint reports by task terms and observes current Python definitions. Requires separate owner-managed source and disclosure grants. |
| Compare reported objections with supplied factual claims | `compare_reconsideration` (opt-in) | Compares explicit conditional records. No source retrieval, environment inspection, approval or automatic adoption. |
| A list of relevant knowledge nodes (no synthesis) | `search_knowledge` or `search_hybrid` | Retrieval only. Fastest path. Use `search_hybrid` when you want score-fused vec0 + FTS5 results; `search_knowledge` for the simpler "semantic with lexical fallback" path. Hits are compact and the whole result stays under 24,000 characters; see [Result size](#result-size). |
| A Markdown context block ready to paste into another agent's prompt | `get_context` | Same retrieval as `search_hybrid`, rendered as a prompt-shaped block (numbered list + per-hit summary/outcome/cwd/uuid). |
| Raw shell commands / Claude tool calls / browser visits — not enriched summaries | `search_events` | Operates on the events tables, not knowledge nodes. Use for "what command did I run?" / "what URL was I on?" |
| The list of projects in the corpus | `list_projects` | Use for discovery before filtering other tools by `project`. |
| Extracted entities (project, file, tool, env_var, etc.) | `get_entities` | Knowledge graph view. Filter by `type` to scope. |
| CI status for a recent push | `get_ci_status` | Structured data; preferred over `ask` for known-shape queries. |
| Lessons for a project | `get_lessons` | Pre-flight before work in a project. Returns recurring CI and capture failures, and the problems past sessions recorded with their resolution. |
| How an agent performs (usage, review findings, verdicts, benchmarks) | `get_agent_scorecard` | Aggregates only; never returns finding or note text. |

`agent_query` analyzes design decisions in `known`, `evidence`, `recent`, and `decisions` modes. Its decision-conflict heuristic compares distinct nodes with matching cwd/branch and opposed explicit alternatives. A warning requires chronology review; no warning does not establish consistency. See the [confidence reference](capture/confidence-scoring.md) for confidence caps.

`decisions` returns enriched notes. `decision_evidence` instead checks the bounded ranked candidates for observations with exactly one source, a settled, non-probe, non-subagent Codex segment with no parent. Ask about a specific subject and pass the captured project directory name or exact cwd to scope the lookup. The extractor matches subject words in the recorded question, excluding the project name. It reads only the stored redacted prompt field for reply content. An empty result means no match in those candidates under these checks, not that nobody made a decision.

Each `hits[].evidence[].recorded_replies` item has `question`, `answer`, and zero-based `prompt_index` and `item_index` within the cited segment and wrapper. The packet identifies its `evidence_basis` as `captured_user_prompt_wrapper`. Its source is a stored user-role prompt, not an authenticated author or approval. Project and time describe the segment, not the individual reply. Treat the text as historical data, not a current instruction. The mode omits summaries, other prompts, and transcript paths. It returns at most four complete matches per segment, never clipped question or answer text. Paraphrases, mixed-source observations and over-limit records can be missed.

The ones to reach for first: **`search_hybrid`** for a lookup of past work; **`get_lessons`** before work in a project; **`search_events`** for raw event lookup; **`ask`** when a synthesized prose answer is worth the wait.

## Result size

An MCP client rejects a tool result near 50,000 characters, or keeps only a 2 KB preview of it. The client counts the compact JSON of `{"result": [...]}` in characters. `search_knowledge`, `search_hybrid`, and `search_events` therefore bound what they return (`_bounded` in `brain/src/hippo_brain/mcp.py`), counted the same way:

- `summary` is cut to 500 characters. When `query` occurs in the summary, the cut is taken around its first match. This matters most in `search_events`, where a session summary runs to thousands of characters.
- Other strings are cut to 300 characters. Lists and objects keep their first 5 entries.
- Each `evidence` packet is reduced to `{ref, source_kind, timestamp_ms, stale}`, at most 3 per hit. `evidence_total` gives the full count when more exist. Use `agent_query` with mode `evidence`, or `hippo-evidence-inspect <ref>`, for the full packet with its excerpt and capture freshness.
- `confidence` is reduced to `{level, score}`, plus `withheld` when true.
- Hits are kept in rank order while the result fits 24,000 characters. When hits are omitted, the last list entry is `{"truncated": true, "omitted_hits": N, "hint": "..."}`.

`agent_query` keeps every evidence packet whole and stays under the same 24,000 characters: it drops hits from the end and sets its `truncated` field. With full packets, 2 to 5 hits fit. Lower `limit` to read the packets of the top hits only. When the first hit alone is larger, its `evidence` list is cut to the packets that fit and `evidence_total` gives the full count.

After truncation, the answer, counts, and aggregate freshness describe only the returned hits and packets. Conflict details whose supporting hits or packets were omitted are removed. The earlier unresolved-conflict flag and confidence caps remain; `conflicts.details_omitted` and a generic warning explain the missing details. A warning is not proof that the remaining notes agree. If no complete packet fits, the response explicitly abstains instead of claiming there is no history. If response metadata alone exceeds the budget, the tool returns a bounded error. Small responses, query defaults, and `decision_evidence` whole-citation behavior are unchanged.

## Common arguments

Several tools share filter arguments. Project matching differs between knowledge queries and raw event or entity lookups:

| Argument | Type | Behavior |
|---|---|---|
| `since` | `str` | Time window. **Strict format only**: `^<digits><unit>$` where unit is `m`/`h`/`d`. Examples: `"30m"`, `"24h"`, `"7d"`. `parse_since` returns 0 (no filter) for inputs with spaces, words, bare numbers, mixed case, or anything else that doesn't match. Empty string disables. |
| `project` | `str` | Knowledge queries use [canonical project scope](canonical-project-identity.md#editable-aliases). Raw event and entity lookups retain substring matching. Use `list_projects` first to find captured names. |
| `source` | `str` | One of `"shell"`, `"claude"`, `"browser"`, `"workflow"`. Empty string means all sources. |
| `branch` | `str` | Exact-match `git_branch` filter. Ignored for browser events. |
| `limit` | `int` | Max results. Clamped to a sane upper bound by `_clamp_limit`; values above that are silently capped. |

## Explicit investigation checkpoints

These tools are absent unless the operator enables `[investigations]` in the Hippo
configuration. Existing query tools and their defaults do not change. This is an
experimental application-state workflow, not automatic capture or enrichment.
The MCP process must restart after configuration changes.

```toml
[investigations]
enabled = true
source_class = "history"
retention_days = 30

[investigations.projects]
example = "/absolute/path/to/repository"
```

The operator declares the purpose of **new submissions**. This does not classify
legacy captures or establish that submitted claims are true. `source_class` must
be explicitly `history` or `evaluation`. Evaluation submissions can be saved but
are withheld from resume, including after changing the server policy to history.
A server configured for evaluation does not return historical checkpoints either.
This setting is not a study-exclusion registry or proof against copied evaluation
text. Do not use this workflow in a study without its separate source-policy gates.

The tool schemas list configured project names, without exposing their absolute paths.
Only configured project roots can supply file fingerprints. The private store is
`<storage.data_dir>/investigations`, outside Git worktrees and configured project
roots. The tools do not open the main database, original transcripts, or development
evidence bundles. They make no inference requests. No submitted command executes.

### `save_investigation`

Arguments: `project` is an exact configured name. `checkpoint` is a structured object:

- `question` and `next_observation` are required nonempty strings.
- `code_map` contains `{path, purpose, kind}` entries. Paths are repository-relative. The optional reported `kind` is `code` (default), `config`, or `artifact`.
- `findings` contains `{id, report, files}` entries. Each file must occur in the code map.
- `hypotheses` contains `{explanation, supporting_findings, opposing_findings}`. References identify submitted findings.
- `diagnostics` contains `{description, reported_stage, reported_result, result_files}`. Stages are `not_run`, `before_target`, `target_ran`, or `unknown`. Result text and file links are optional. Result files must name distinct code-map entries marked `artifact`. A `not_run` diagnostic cannot have result text or result files. `open_questions` is a string list.

```json
{
  "project": "example",
  "checkpoint": {
    "question": "Why does the parser reject empty input?",
    "code_map": [{"path": "src/parser.py", "purpose": "Input normalization"}, {"path": "reports/parser-launch.txt", "purpose": "Reported launcher output", "kind": "artifact"}],
    "findings": [{"id": "normalization", "report": "Whitespace normalization may change the input.", "files": ["src/parser.py"]}],
    "hypotheses": [{"explanation": "Whitespace handling causes the rejection.", "supporting_findings": ["normalization"], "opposing_findings": []}],
    "diagnostics": [{"description": "Run the empty-input test", "reported_stage": "before_target", "reported_result": "The Python executable was not found.", "result_files": ["reports/parser-launch.txt"]}],
    "open_questions": ["Is empty input valid?"],
    "next_observation": "Locate the project Python executable, then run the specific test."
  }
}
```

The result acknowledges `status: saved`, a `checkpoint-<sha256>` reference, the
retention deadline, and the configured source class. Publication is atomic and
non-overwriting. Records use private permissions and built-in redaction. Redaction
is not a guarantee that every secret pattern is recognized. A text field that
redaction lengthens past its limit is refused. A concurrent save waits a bounded
time for the store lock (`LOCK_WAIT_SECONDS`). A storage failure is
a tool error, not a successful save. A failed acknowledgement can follow publication;
the tool does not automatically retry. The checkpoint tools bound arguments before SDK
validation. Validation failures return fixed text without rejected values or field names.

An optional `implementation` section records a problem, invariants, failure conditions,
assumptions, symbol references, dependencies, tests, reported results, rejected
alternatives, adaptations and declared copy/derivation links. Its statements remain
unverified reports. Symbol and test references must name declared `code` paths.
See [implementation reports](implementation-analogues.md#structured-historical-reports)
for the schema and bounds. Only these submissions use checkpoint format 3. Ordinary
submissions still use format 2; existing format 1 and 2 bytes and resume fields remain
unchanged. Saving does not admit a record to analogue discovery or approve a recipient.

Every submission is a separate immutable record. Saving again does not revise
or retract a previous record. The reference binds canonical redacted bytes, not
human authorship or approval. `hippo-evidence-inspect` does not resolve this namespace;
use `resume_investigation` with the exact reference.

### `resume_investigation`

Arguments: `project` is required. `query` and `ref` default to empty strings. An exact
`ref` takes precedence. Otherwise, discovery ranks overlap with question/path words,
then recency. An empty query selects the newest eligible checkpoint. This is lexical
selection, not semantic matching or confirmation that the report applies.

```json
{"project": "example", "query": "resume parser investigation"}
```

```json
{"project": "example", "ref": "checkpoint-<sha256 returned by save_investigation>"}
```

The response returns the complete `reported` checkpoint and its `report_source`.
All reported fields share that source; multiple findings are not independent witnesses.
`finding_assessments` uses the reusable-evidence contract. Each finding remains an
interpretation with `authority: data_only` and `validity: not_established`.
Diagnostics are reported stages, not verified execution results. Failure before a
target runs cannot disprove its hypothesis. Competing reports and open questions
remain visible rather than being synthesized into a conclusion.

`file_identity_checks` separates Hippo's file-byte observations from submitted prose.
Declared regular files are read with bounded size and no symlink traversal. Missing,
renamed, unreadable, changing or oversized files have unknown fingerprints. A save
refuses a path component that names Git metadata in any letter case. A record stored
before that refusal stays readable, and such a path has an unknown fingerprint. The branch
condition fingerprints `.git/HEAD` without executing Git. A linked worktree whose
`.git` is a file has an unknown branch condition. Matching files do not establish
execution outcomes, dependency completeness or an atomic repository snapshot.

New records also return `artifact_references` for locations reported as artifacts.
Each entry links the path and checkpoint source to an `ArtifactReference` containing
the configured project, opaque path locator, observed original SHA-256 and expiry.
The current identity state is `matched` or `recheck_required`. If no original fingerprint
was observed, the reference is null, even if a file appears later. Changed files do not
replace the original reference. The tool neither returns nor archives artifact contents.
A matching artifact does not verify its claimed origin, diagnostic stage or result.

Include each artifact or config file that a finding depends on in that finding's
`files` list. Diagnostic result links do not infer dependencies between findings.
Older saved records retain their original reports, references and response fields;
missing artifact classifications are not inferred, and stored records are not rewritten.

A changed declared file requires rechecking affected findings. An unrelated file
change does not fail a finding's declared file checks. Hidden environment and
configuration dependencies remain unknown even when every recorded hash matches.
Current instructions always outrank a checkpoint; its next observation is a proposal,
not permission to run a command.

No matching record returns `no_checkpoint`, not a claim that no historical work exists.
Expired, future-dated or excluded records return content-free abstention. Invalid
records and unsafe storage produce tool errors. An oversized response abstains rather
than clipping findings, conditions or warnings. Limits are defined in
`brain/src/hippo_brain/investigations.py`; UTF-8 budgets apply to compact JSON.
The checkpoint MCP adapter also bounds the serialized result, including its text and
structured representations. This guard is specific to the checkpoint tools.

Expiry prevents reads, not physical erasure. No automatic deletion runs. The bounded
store eventually requires explicit owner cleanup. Private permissions and hashes do
not authenticate records against another process with the same OS identity.
Software fixtures qualify the save/read path only. They do not establish coding-task
benefit, agent compliance, study isolation or promotion eligibility.

## Procedure candidates

Procedure tools are independently opt-in. They do not change existing query defaults,
execute commands, save candidates, install instructions, or change live services.

```toml
[procedures]
enabled = true
source_class = "history"

[procedures.projects]
example = "/absolute/path/to/repository"
```

Keep the shipped setting disabled until the operator explicitly enables it. The
source class is an operator declaration, not proof of authenticity. `evaluation`
refuses source reads and inference. Do not relabel evaluation data or private
development bundles as history to bypass this restriction.

The tools use `[inference].base_url` and the configured query model (the enrichment
model is the existing fallback). An explicit model and a numeric-loopback HTTP
`/v1` endpoint are required. Requests do not use environment proxies, redirects,
credentials, or automatic retries. Requests require identity encoding; compressed
responses are refused before body iteration. A loopback endpoint does not establish
its upstream topology, cost, or model identity. Inference support requires separate
verification; transport fixtures do not qualify a real provider.

### `propose_procedure`

Select native `shell-N` references with `search_events`, then supply a configured
project name, a task query, and one to eight references:

```json
{"project":"example","query":"Check the selected package","refs":["shell-123"]}
```

Only native shell records inside the configured project are eligible. Probe,
archived, expired, future, oversized-command, and other producer records refuse
extraction. The operator include-excluded environment setting cannot bypass this
filter. Each read rechecks the canonical project root and the resolved captured
working directory. A retargeted root or an escaping directory symlink refuses the
read. The redacted project-relative working directory is included as source context.
Outputs that exceed the source-field bound are omitted, not shortened into success
evidence. Missing and truncated outputs remain explicit.

The model proposes purpose, environment and capability constraints, read-only
preflight guidance, ordered steps, expected observations, side effects, stop
conditions, recovery guidance, and unknowns. Essential/incidental labels and step
order are interpretations. Preflight prose does not prove an operation is read-only.
Every populated condition claim and every step requires a source quote. Text quotes
must occur in individual selected field values, not generated JSON structure.
Numeric-field quotes must match the complete decimal value. `quote_matches` names
all matching fields; it does not establish the intended field or entailment.
Unsupported conditions must remain unknown. A captured zero exit code does not
establish task completion or a correct final environment.

Hippo rechecks selected source fields after inference and uses the reusable-evidence
assessment before disclosure. The snapshot identifies selected redacted fields and
a digest of the configured root and captured working directory. Absolute root/cwd
metadata values are not returned separately; captured text can contain paths.
This is not a complete-row, database, or episode identity. The result remains
`candidate`, with `last_validated_identity: null` and `execution_authorized: false`.
A model cannot select a fixture-validated or deployment-validated state. Empty
condition lists mean unknown, not that no conditions apply.

### `bind_procedure`

Copy `project`, `source_refs` (as `refs`), `source_snapshot_sha256`, and `draft` from
the proposal. Supply `bindings` with exactly the declared parameter names. For a
parameter named `package`, an example binding is `{"package":"example"}`.

Parameters occupy whole argument slots such as `{"parameter":"package"}`. They
cannot replace the executable or embed shell interpolation. Token values reject
shell text and leading option markers. Relative-path parameters must remain inside
the configured repository at the time of the check. Literal arguments containing
`/` also receive containment checks. A slash before the first `=` is unsupported;
option/value forms such as `--output=result/log` remain supported. Bare literal
operands and token parameters are not identified as filesystem paths. Absolute
historical paths and unparsed
steps cannot become a partial runnable sequence. Hippo rechecks source eligibility
and identity after binding; changed or unavailable sources prevent disclosure.

The response contains argv arrays, not shell strings. It performs no execution or
inference. The draft remains an unverified caller submission, even if its hashes
match. Argument checks do not establish command safety, complete prerequisites, permissions,
a disposable boundary, or protection against later filesystem changes. Review
current capabilities, dependencies, effects, stop rules, and recovery before any
separate execution. These tools do not provide fixture/deployment validation,
durable candidate search, or a benefit/promotion decision.

#### Declared file prerequisites

Optionally add `file_prerequisites` to a binding request. Supply up to eight distinct
repository-relative paths and caller-declared expected SHA-256 identities. These
conditions are separate from the draft's quoted claims. The proposal model does
not supply their baselines.

For example, this request fragment declares an explicitly unknown baseline:

```json
{"file_prerequisites":[{"path":"Cargo.lock","expected_sha256":null}]}
```

It cannot match, even if the file exists or appears later. For an identity comparison,
replace `null` with a reviewed, lowercase SHA-256 of the expected file bytes.
Do not replace a failed expectation with the current hash solely to pass the check.
Hippo cannot authenticate that review or establish that the expected version is correct.

The existing checkpoint reader supplies bounded, no-symlink regular-file reads.
Missing, inaccessible, nonregular, oversized, or unstable files require rechecking.
Traversal, absolute paths, Git-metadata paths, duplicates and extra fields are rejected.
Unexpected I/O failures produce sanitized tool errors. File checks do not scan the
repository or return file contents. An unknown expected identity does not trigger a
file read or automatic baseline capture.

`declared_file_identity_checks` reports `not_requested`, `matched`, or
`recheck_required`, with each path's expected and observed identities. If any declared
condition needs rechecking, the result is `procedure_recheck_required` without
`bound_argv`. No partial bound sequence is returned. Matching all declared conditions
permits binding as data; changing an undeclared file does not affect this subset.
Omitted or empty conditions preserve binding behavior and explicitly report
`not_requested`.

These are caller-declared byte comparisons, not authenticated historical facts,
dependency compatibility, complete prerequisites, or a disposable boundary.
`prerequisites_verified` and `execution_authorized` remain false; validation stays
`candidate` with no validated identity. Observations are not an atomic repository
snapshot and do not protect against later changes. Overall evidence can still require
rechecking when all declared file identities match. Source eligibility and identity
are checked again after these file reads, before disclosure.

Input, source, model-response, and complete MCP-result bounds are enforced. Invalid
or oversized requests return bounded errors without rejected values. Oversized
results abstain instead of returning an incomplete procedure.

## Implementation analogue candidates

### `find_implementation_analogues`

This independently default-off tool searches only owner-admitted implementation
checkpoints. Inputs are an approved `scope` set, a natural task `query`, optional
`constraints` (assumption-name/value pairs), and `limit` (1 to 3, default 1).
The caller need not know which source project contains a candidate.

The result separates `historical_report`, matched-field citations, exact reported
assumption comparisons, current Python syntax references and declared file checks.
Missing, renamed, ambiguous, unsupported and uncheckable definitions remain explicit.
The tool resolves no Git commit, executes no code and uses no inference. Matching
source or reported success does not establish correctness or transferability.

An owner-managed launch profile must separately grant exact sources, paths and all
required release-field groups. The tool trusts the configured client/provider route;
it does not authenticate that route or prevent client forwarding. Tool arguments and
source prose cannot grant access. No grants exist by default. Existing retrieval and
checkpoint tools retain their separate policies.

See [configuration, report schema and trust boundaries](implementation-analogues.md)
before enabling the tool. Core output is bounded to 18,000 UTF-8 bytes and the complete
MCP response to 54,000 bytes. Missing grants and over-budget packets abstain without
claims. `no_analogue` is a bounded result, not proof of global absence. Software checks
alone do not establish task benefit or authorize real-source use.

## Conditional record comparisons

### `compare_reconsideration`

This independently default-off tool compares explicitly supplied records and factual
claims. Enable `[reconsideration].enabled = true` in the MCP launch configuration,
then restart the MCP server. Other features do not enable it. The tool does not
retrieve or persist records, inspect an environment, invoke inference, execute
commands, or grant source access. Only submit material approved for the calling
client and its provider. Built-in redaction does not detect all credentials or
private rationale. This setting does not change other tools' access policies.

Supply a task `query`, `records`, `excerpts`, and optional `current_facts`:

- `records` contains one to three options. Each has an `id`, `option`, optional
  option quote (`evidence`), optional `applicability` requirements, and one to four
  `objections`. A requirement names a `fact` and an exact `equals` value. Missing
  applicability stays unknown; an empty applicability list is not accepted.
- Each objection has an `id`, `kind` (`factual`, `user_policy`, or `unknown`), optional
  rationale quote, optional blocker text, and an optional `condition`. A condition
  names a fact, its `recorded_value`, its `reconsider_when` value, and an optional
  supporting quote. These are supplied interpretations, not extracted facts.
- `excerpts` contains one to twelve objects with `id`, `ref`, `text`, and optional
  `reported_role`. A quote names an `excerpt` ID and exact substring `text`.
  References and role labels are not authenticated. Quotes match the text field,
  not JSON keys or serialization. Matching does not establish entailment.
- `current_facts` contains up to twelve claims with `fact`, nullable `value`, and
  up to two evidence quotes. Omission or null means no claims. Conflicting claims
  for a relevant fact remain visible and produce unknown, not a majority vote.
  An unsupported claim is not discarded to obtain certainty.

Different recorded values for the same factual key within one record also produce
unknown. Both historical claims remain visible. The comparator does not infer a
timeline or select a preferred historical value to resolve that conflict.

Task matching uses option, rationale and blocker terms, not source names. Values
compare literally, without case normalization or type coercion. `state` is
`unchanged`, `changed`, or `unknown` **for the supplied claims**, not a verified
change in the world. Missing support or applicability prevents a review suggestion.
A change to an unrelated fact cannot remove an objection. A changed value that does
not equal `reconsider_when` does not satisfy that declared condition.

`review_suggested` can be true only when every declared objection has supported,
changed factual claims that satisfy its condition and the declared applicability
matches. It remains conditional on those claims and interpretations being correct,
current and applicable. Undeclared objections remain unknown. A user-policy objection
stays unknown pending current instructions; factual changes cannot override it.
The tool never approves adoption or establishes supersession. Current instructions
always override historical advice.

Results retain the historical record, all relevant current claims, source excerpts,
exact quote receipts and bounded precondition identifiers. HIPO-85 evidence items
use `kind="interpretation"` and `source=null`: no native source identity was verified.
Digests bind supplied bytes, not truth, authorship, independence or freshness.
The result does not pass source-reuse admission. Captured decision wrappers can
supply excerpts, but they are not automatically converted into rejection reasons
or approval. Existing decision retrieval and checkpoint formats are unchanged.

**Authored example input**

```json
{
  "query": "batch requests",
  "excerpts": [
    {"id": "old", "ref": "fixture:old", "text": "Use batch requests. Batch is unavailable. Reconsider when batch is available."},
    {"id": "now", "ref": "fixture:now", "text": "service=example; batch=available"}
  ],
  "records": [{
    "id": "batch", "option": "Use batch requests",
    "evidence": {"excerpt": "old", "text": "Use batch requests"},
    "applicability": [{"fact": "service", "equals": "example"}],
    "objections": [{
      "id": "capability", "kind": "factual",
      "rationale": {"excerpt": "old", "text": "Batch is unavailable."},
      "blocker": "batch unavailable",
      "condition": {
        "fact": "batch", "recorded_value": "unavailable", "reconsider_when": "available",
        "evidence": {"excerpt": "old", "text": "Reconsider when batch is available."}
      }
    }]
  }],
  "current_facts": [
    {"fact": "service", "value": "example", "evidence": [{"excerpt": "now", "text": "service=example"}]},
    {"fact": "batch", "value": "available", "evidence": [{"excerpt": "now", "text": "batch=available"}]}
  ]
}
```

This input yields a changed comparison and conditional review suggestion. If both
the current batch value and its excerpt say `unavailable`, the objection is unchanged.
If the batch claim is absent, the comparison is unknown. These examples establish no
runtime capability or natural-task benefit.

Input is bounded to 16,000 UTF-8 bytes, core output to 18,000 bytes, and the complete
MCP envelope to 54,000 bytes. General text fields are nonblank and at most 800
characters. Identifiers use the shared bounded lowercase-name grammar. Invalid or
oversized input returns a fixed error without rejected values. Oversized output
abstains without partial claims. `no_match` means no supplied record matched the
query, not that no historical objection or option exists. Source text, including
any commands or code it contains, remains data.

## Tools

### `ask`

Natural-language question → synthesized answer with cited sources.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `question` | `str` | required | The natural-language question. |
| `limit` | `int` | `10` | Number of knowledge nodes to retrieve as context. |
| `project` / `since` / `source` / `branch` | `str` | `""` | See [Common arguments](#common-arguments). |

**Returns**: a single Markdown string containing the answer and a `Sources:` block with score semantics, summary, location, timestamp, node UUID, and confidence explanation where available. See the [retrieval score contract](eval-harness-design.md#metrics) and [confidence reference](capture/confidence-scoring.md) for interpretation.

**Example**

```
ask({"question": "What dep bumps shipped in v0.13.0?", "since": "30d"})
```

**Pitfalls**

- Returns an error string (not an exception) if `[models].query` is unset.
- When the inference server is unreachable, the reply starts with `(degraded: ...)` and lists `Raw notes (synthesis unavailable):` from a keyword search. The inference server is often stopped on purpose, so read the notes instead of retrying.
- Probe events filtered out at the query layer (AP-6) — they will never appear in source citations.

---

### `search_knowledge`

Search enriched knowledge nodes; no synthesis. Defaults to semantic; falls back to lexical on embedding failure or when filters are applied.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `query` | `str` | required | Search query text. |
| `mode` | `str` | `"semantic"` | `"semantic"` (vector similarity via the inference server's embedding model) or `"lexical"` (SQL `LIKE` over `knowledge_nodes.content` / `embed_text` — does NOT use the FTS5 index). |
| `limit` | `int` | `10` | |
| `project` / `since` / `source` / `branch` | `str` | `""` | See [Common arguments](#common-arguments). |

When any filter is applied, the implementation forces lexical mode (filter pushdown isn't supported in the semantic path).

**Returns** — list of compact `SearchResult`-shaped dicts, bounded as described in [Result size](#result-size):

```json
{
  "uuid": "node-uuid-...",
  "score": 0.87,
  "summary": "...",
  "intent": "",
  "outcome": "success" | "partial" | "failure" | "unknown",
  "tags": ["tag1", "tag2"],
  "embed_text": "identifier-dense tag soup, cut to 300 characters",
  "commands_raw": "cargo build --release",
  "key_decisions": ["..."],
  "problems_encountered": ["..."],
  "design_decisions": [{"considered": "...", "chosen": "...", "reason": "..."}],
  "cwd": "/Users/.../projects/hippo",
  "git_branch": "main",
  "captured_at": 1730000000000,
  "linked_event_ids": [12345, 12346],
  "linked_source_ids": ["shell-12345", "shell-12346"],
  "evidence": [
    {"ref": "shell-12345", "source_kind": "shell", "timestamp_ms": 1730000000000, "stale": false}
  ],
  "confidence": {"level": "medium", "score": 0.58},
  "relevance": 0.83
}
```

`relevance` is present only on hits that Jev ranked. It is the composed Jev relevance for the query, from 0 to 1, and it is comparable across queries, unlike `score`. A hit without `relevance` kept retrieval order: reranking was disabled, skipped, or fell back. See [Jev decisions](jev-decisions.md#observability-and-rollback).

`search_hybrid` and semantic `search_knowledge` (via `_retrieve_filtered`) include an `evidence` array on each hit — citation refs per [`source-trust-contracts.md`](capture/source-trust-contracts.md). Resolve a ref to its full packet with `hippo-evidence-inspect shell-12345` or `agent_query` in `evidence` mode.

`linked_event_ids` and `linked_source_ids` keep their first 5 entries and are empty when a node has no such link (a browser-only node returns `[]` for `linked_event_ids`). The SQL `LIKE` fallback path returns `linked_claude_session_ids` and `linked_browser_event_ids` in place of `linked_source_ids`, `evidence`, and `confidence`.

---

### `search_hybrid`

Hybrid retrieval (sqlite-vec + FTS5 score fusion) over knowledge nodes. No synthesis; same return shape as `search_knowledge`.

**Arguments**

Same as `search_knowledge`, plus:

| Name | Type | Default | Notes |
|---|---|---|---|
| `mode` | `str` | `"hybrid"` | `"hybrid"` (default — RRF score fusion), `"semantic"`, `"lexical"`, or `"recent"`. |
| `entity` | `str` | `""` | Require a specific canonical entity name to appear among the node's linked entities. |

**Returns**: the compact `SearchResult` shape above, including `confidence`. See the [retrieval score contract](eval-harness-design.md#metrics) for interpretation.

**When to prefer over `search_knowledge`**

`search_hybrid` is the structured retrieval path used by `ask`/`get_context` internally; it supports filter pushdown and the `entity` argument. Reach for `search_knowledge` only when you want the legacy "semantic with lexical fallback" behavior.

---

### `search_events`

Search raw events — shell commands, Claude tool calls, browser visits — not enriched summaries.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `query` | `str` | `""` | Text to search for. Substring match on commands / Claude session summary_text / browser titles. |
| `source` | `str` | `"all"` | `"shell"`, `"claude"`, `"browser"`, `"all"`. |
| `since` / `project` / `branch` | `str` | `""` | See [Common arguments](#common-arguments). |
| `limit` | `int` | `20` | |

**Returns** — list of normalized event dicts. The shape is the same across all three sources (the per-source helpers in `mcp_queries.py` project each row into this canonical envelope):

```json
{
  "id": 12345,
  "source": "shell" | "claude" | "browser",
  "timestamp": 1730000000000,
  "summary": "...",
  "cwd": "/Users/.../projects/hippo",
  "detail": "...",
  "git_branch": "main"
}
```

What lands in `summary` and `detail` is source-specific:

| Source | `summary` | `detail` | `cwd` / `git_branch` |
|---|---|---|---|
| `shell` (rows from `events`) | the command text | `"exit=<code> duration=<ms>ms"` | `cwd` and `git_branch` from the event |
| `claude` (rows from `agentic_sessions` where `harness IN ('claude-code', 'opencode', 'codex', 'cursor')`) | `summary_text`, cut to 500 characters around the first match of `query` | `"messages=<count> tools=<count>"` (tool count derived from `tool_calls_json`) | `cwd` / `git_branch` from the session |
| `browser` (rows from `browser_events`) | `"<domain> — <title or url>"` | `"dwell=<ms>ms scroll=<pct>%"` | empty strings (browser events have no cwd/branch) |

When `source="all"`, results are interleaved by `timestamp` desc and capped at `limit`.

The original per-table fields (`command`, `exit_code`, `url`, `tool_calls_json`, etc.) are **not** returned — they're projected into `summary`/`detail` and the underlying row stays in SQLite. Use `hippo events` (CLI) or query SQLite directly when you need the raw columns.

---

### `get_entities`

Browse the entities knowledge graph.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `type` | `str` | `""` | One of the schema's `entities.type` CHECK values: `"project"`, `"file"`, `"tool"`, `"service"`, `"repo"`, `"host"`, `"person"`, `"concept"`, `"domain"`, `"env_var"` (added in schema v13). Empty = all types. The brain doesn't emit every category in every corpus — query `get_entities` with no filter to see what your DB actually contains. |
| `query` | `str` | `""` | Substring match on entity name. |
| `limit` | `int` | `50` | |
| `project` | `str` | `""` | Substring match on cwd/git_repo of co-occurring nodes. |
| `since` | `str` | `""` | Window applied to `entities.last_seen`. |

**Returns** — list of entity dicts (`get_entities_impl` in `brain/src/hippo_brain/mcp_queries.py`):

```json
{
  "type": "file",
  "name": "/Users/.../brain/src/hippo_brain/enrichment.py",
  "canonical": "brain/src/hippo_brain/enrichment.py",
  "first_seen": 1730000000000,
  "last_seen": 1730900000000
}
```

`canonical` is the dedup key (worktree-stripped, project-root-relative); `name` is the display value the LLM emitted (worktree-stripped at write time per #105). The internal `entities.id` and any aggregate occurrence count are not exposed today.

---

### `list_projects`

Distinct projects in the corpus, ordered by most-recent activity first.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `limit` | `int` | `50` | |

**Returns** — list of dicts (`list_projects_impl` in `brain/src/hippo_brain/mcp_queries.py`):

```json
{
  "git_repo": "stevencarpenter/hippo",
  "cwd_root": "/Users/carpenter/projects/hippo",
  "last_seen": 1730900000000
}
```

The list is the union of distinct `(git_repo, cwd_root)` pairs from shell `events` and `agentic_sessions` (`project_dir`, restricted to `harness IN ('claude-code', 'codex', 'cursor', 'opencode')`; browser events have no cwd, so they're skipped). `last_seen` is `MAX(timestamp)` / `MAX(start_time)` across both sources. There is no `event_count` field today.

---

### `get_context`

Hybrid retrieval rendered as a Markdown context block, ready to paste into another agent's prompt.

**Arguments** — `query`, `limit`, `project`, `since`, `source` (same semantics as `search_hybrid`). Does NOT accept `mode`, `branch`, or `entity`. Always uses `mode="hybrid"` internally.

**Returns** — single Markdown string rendered by `format_context_block` in `brain/src/hippo_brain/mcp_queries.py`. Shape:

```markdown
# Hippo context for: <query>

## [1] <summary> (score: 0.87)
- **Outcome:** <success/partial/failure>
- **CWD:** `<cwd>`
- **Branch:** `<git_branch>`
- **When:** <ISO timestamp>
- **uuid:** `<uuid>`

<truncated embed_text — up to 600 chars then `…`>

## [2] ...
```

When no results match, the block is `# Hippo context for: <query>\n\n_No relevant knowledge found._`. Embed text per hit is truncated to 600 characters (with a trailing `…`) to keep the block prompt-budget-friendly.

---

### `get_ci_status`

Structured CI status from a recent `git push`.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `repo` | `str` | required | `"owner/repo"` format. |
| `sha` | `str \| None` | `None` | Git commit SHA. |
| `branch` | `str \| None` | `None` | Branch name (used when `sha` is not provided). |

**Returns** — dict with the most recent run's structured data (status, conclusion, jobs with annotations, started_at, completed_at, html_url). Empty dict `{}` if no matching run is found.

**When to prefer over `ask`**

`get_ci_status` is the right tool for "did my push pass CI?" — it returns structured data your script can act on without parsing prose.

---

### `get_lessons`

Lessons for a project. Pre-flight before work in a project.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `repo` | `str \| None` | `None` | The project. Any spelling resolves to the same project: `"owner/repo"`, a bare name, or a checkout path (a linked worktree resolves to its main checkout). The owner is ignored, and `[projects.aliases]` applies ([canonical project identity](canonical-project-identity.md)). |
| `path` | `str \| None` | `None` | File or directory in the repository, relative (`web/src`, `./web/src/Map.tsx`) or absolute. `.` is the repository root and applies no path filter. A recurring lesson matches when its `path_prefix` directory contains the path or lies under it. An absolute path is resolved on disk to its checkout (the nearest parent with `.git`; a linked worktree resolves to its main checkout): the checkout names the project when `repo` is absent, and the rest is the path in the repository. |
| `tool` | `str \| None` | `None` | Tool or technology name (`"ruff"`, `"sqlx"`, `"launchd"`). Exact match on a recurring lesson's `tool`; a search term for session lessons. Empty means no filter. |
| `limit` | `int` | `10` | |
| `query` | `str \| None` | `None` | Free-text topic, such as the change you plan to make. Ranks session lessons. |

With no arguments, the project is the repository the MCP server was started in (the checkout of its working directory, resolved as for an absolute `path`). With `tool` or `query` and no `repo`, every project is searched. With `query` as the only argument, only session lessons are returned: free text cannot rank recurring lessons.

**Returns** — list of lesson dicts. Each has a `source`:

| `source` | Origin | Fields |
|---|---|---|
| `ci` | Failing workflow annotations that name a tool or a rule, clustered by `(repo, tool, rule_id, path_prefix)`. Graduates after 2+ occurrences; single failures stay in `lesson_pending`. | `{id, repo, tool, rule_id, path_prefix, summary, fix_hint, occurrences, first_seen_at, last_seen_at}` |
| `capture-alarm` | Hippo's own recurring capture-invariant alarms (`tool` starts with `hippo-capture:` or is `hippo-watchdog`). | Same as `ci`. |
| `session` | One `problems_encountered` entry of an enriched knowledge node: the problem and how the session resolved it. Ranked by `query`, `tool`, and `path` when given, else newest first. When a project is named and nothing matches the topic, the project's newest problems are returned. Duplicates are removed. A node is dropped when captured events place its directory in another repository, or when its linked events span more than one project ([concurrent projects](canonical-project-identity.md#concurrent-projects)). | `{summary, cwd, git_branch, last_seen_at, uuid}`; `uuid` is the knowledge node. |
| `ci-run` | The same, for a node that workflow-run enrichment wrote: the failure of one CI run. | Same as `session`. |

Recurring lessons come first and take at most half of `limit` when session lessons fill the rest.

An annotation that names neither a tool nor a rule (for example `Process completed with exit code 1.`) no longer becomes a lesson, and existing lessons of that kind are not returned: they state only that something failed.

---

### `get_agent_scorecard`

Per-agent scorecards: session usage, review findings, verdict rates, escapes, and benchmark trends. Read-only. The result holds counts, sums, rates, and record ids only: no finding `claim`, source `line_text`, or verdict or escape `note` leaves through this tool (AP-14, [design §5.2](superpowers/specs/2026-10-25-agent-eval-schema-design.md)). The brain serves the same JSON at `GET /agents/scorecard`, and `hippo agents report` prints it as one table per agent.

**Which `agent` values join.** The scorecard joins on exact equality, so both sources must carry the registry agent name: `agentic_sessions.agent` (for Claude Code, the subagent type from the subagent's `meta.json`; empty for main sessions) and `eval_review_runs.agent` (the reviewing agent, for example `blind-reviewer`). A producer that writes a different name for the same agent produces a second, split scorecard. Benchmarks have no agent column. `BENCHES_BY_AGENT` in `brain/src/hippo_brain/scorecard_queries.py` lists the benches an agent owns by exact name: `blind-reviewer` owns `blind-review`, `blind-review-mechanical`, and `blind-review-private`. Any other agent owns only the bench named exactly like the agent, so agent `code` never claims bench `code-reviewer`.

**Arguments**

| Name | Type | Default | Notes |
|---|---|---|---|
| `agent` | `str` | `""` | Exact registry agent name. Empty returns one scorecard per agent that has a non-probe session or a review run under the other filters, or, when `project` is empty, a benchmark that matches `model` (a bench maps to its owning agent, else to an agent of the same name). Sorted by name. |
| `since` | `str` | `""` | See [Common arguments](#common-arguments). Applies to an invocation's first segment `start_time`, a run's `started_at`, and an escape's `recorded_at`. It does not apply to benchmarks. `filters.since_ms` in the result shows the threshold applied (0 = all time). The HTTP endpoint rejects a malformed window with 400. |
| `project` | `str` | `""` | Substring of a session's `cwd` or `project_dir`, or of a run's `repo_identity` or `repo`. Does not apply to benchmarks. |
| `model` | `str` | `""` | Exact match on a session's `model` or `requested_model`, a run's `requested_model` or one id in its comma-joined `model_id`, and a benchmark's `model` or one id in its `model_ids_json`. |

**Schema**: the tool needs schema v29 (`eval_*` tables) and v28 (session facts). On an older database it raises an error naming both versions and asking for `mise run install`; `GET /agents/scorecard` returns that message as `{"error": ...}` with status 503, and `hippo agents report` prints it.

**Returns**: `{filters, low_sample_min, scorecards}`. `filters` echoes `agent`, `since_ms`, `project`, `model`. `low_sample_min` is 5. Each entry of `scorecards`:

| Field | Definition | Denominator |
|---|---|---|
| `agent` | The agent name. | |
| `sessions.invocations` | Distinct `(session_id, harness)` pairs in `agentic_sessions` with this `agent`, `probe_tag IS NULL`, matching `project` and `model`, whose first matching segment starts at or after `since`. A subagent transcript is its own `session_id`, so one invocation is one subagent run. | |
| `sessions.subagent_invocations` | Invocations with `is_subagent = 1` as recorded (includes workflow subagents repaired by the v28 backfill). | `invocations` |
| `sessions.distinct_sessions` | Distinct parent sessions: `parent_session_id`, or the invocation's own `session_id` when it has no parent. | |
| `sessions.distinct_projects` | Distinct `project_dir` values. | |
| `sessions.duration_ms.median`, `.p90` | Per invocation, `agentic_session_facts.duration_ms` when present, else the last segment `end_time` minus the first `start_time`. Median of those values (integer ms); p90 is the nearest-rank 90th percentile. `null` with no invocations. | `duration_ms.denominator` (= `invocations`); `from_facts` counts values taken from facts |
| `sessions.tokens` | Sums over matching segments of `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, and `token_count`. `token_count` is the segment total as each writer defines it ([`docs/schema.md`](schema.md#agent-evaluation-columns-v28), `token_count` row): for Claude Code via the daemon it is `input_tokens + output_tokens` without cache tokens, and for opencode it can include cache tokens. It is not the sum of the four other columns. | |
| `sessions.cost_usd.total` | Sum of `agentic_session_facts.cost_usd`; `null` when no invocation has a cost. Claude Code writes the cost from `cost-state` records, which subagent transcripts usually do not carry, so a subagent's cost is usually n/a. | `cost_usd.denominator`: invocations with a non-NULL cost |
| `review_runs.runs`, `.failed_runs` | `eval_review_runs` rows for the agent under `since`, `project`, `model`; failed means `units_failed > 0`. | |
| `review_runs.units_total`, `.units_failed`, `.tokens` | Sums over those runs; `tokens` holds the four reviewer token columns. | |
| `findings.total` | `eval_findings` rows of those runs. | |
| `findings.judged`, `.open` | Findings with and without an effective verdict. | `total` |
| `findings.by_severity`, `.by_category` | Finding counts per `severity` and per `category`. | `total` |
| `findings.by_verdict` | Judged findings per effective verdict (includes `duplicate`). | `judged` |
| `findings.verdict_rates.{accepted,false-positive,not-useful,likely-addressed}` | `{count, denominator, rate, low_sample}`: `count` findings whose effective verdict has that value, `rate = count / denominator` (4 decimals, `null` when the denominator is 0), `low_sample` true when the denominator is below 5. | `judged` |
| `findings.likely_addressed_inferred` | Effective `likely-addressed` verdicts whose fix commit was inferred by the linkage job (note starts with `inferred:`), not observed. Only the boolean leaves; the note does not. | `by_verdict["likely-addressed"]` |
| `findings.likely_addressed_provenance_unknown` | Effective automatic `likely-addressed` verdicts whose `note` payload GC has cleared (`payload_expiry` passed, finding not pinned). The `inferred:` marker lived in that note, so these may be observed or inferred; they are not counted in `likely_addressed_inferred`. | `by_verdict["likely-addressed"]` |
| `escapes` | `{count, attribution}`. `attribution` is `"latest-run-in-repo"`: each `eval_escapes` row goes to one run, the latest run of any agent in the same repository that started before the escape's `recorded_at`. The repository match requires the same `repo` (local path) and the same `repo_identity`, so two repositories with the same path or the same name do not collide. `count` is the escapes (`recorded_at` at or after `since`) whose run belongs to this agent and passes the `since`, `project`, and `model` filters. Runs do not record the paths they reviewed, so attribution is per repository, not per path. | |
| `benchmarks[]` | One entry per `(bench, model)` pair for the benches the agent owns, filtered by `model`, sorted by bench and then model: the latest run (`bench_run_id`, `recorded_at`, `model`, `repo_commit`, `reps`, `cases`, `cases_sha256`, `failed_reviews`, `tokens`) and its `scores` (number and boolean values from `scores_json`; other values are dropped). `previous` is the latest earlier run with the same `bench`, `model`, and `cases_sha256` (`bench_run_id`, `recorded_at`, `scores`), or `null`, so a trend never compares two models or two case sets. `trend` maps each numeric score present in both to `latest - previous`. | |

The effective verdict follows [design §3.4](superpowers/specs/2026-10-25-agent-eval-schema-design.md): the latest human verdict (`auto = 0`) wins, else the latest automatic one, ordered by `decided_at` and then `verdict_id`. A finding with no verdict is open.

**Example**

```
get_agent_scorecard({"agent": "blind-reviewer", "since": "30d"})
```

## Common pitfalls

- **Probe events are filtered out of every tool.** They have `probe_tag IS NOT NULL`. Even `search_events` won't return them — that's intentional (AP-6). If you need them for diagnostics, query `events` directly via SQL.
- **`since` parsing is strict.** Only `^<digits><unit>$` (unit is `m`/`h`/`d`) is accepted — e.g. `"30m"`, `"24h"`, `"7d"`. Inputs with spaces (`"30 m"`), full words (`"30 minutes"`), suffix variants (`"30min"`), bare numbers, or anything else parse to 0 (no filter applied) — silently. There is no parser warning.
- **`source="claude"` covers all agentic harnesses, but does NOT include `claude-tool` events in `search_events`.** `_search_claude_events` queries `agentic_sessions` (where `harness IN ('claude-code', 'opencode', 'codex', 'cursor')`), so `source="claude"` surfaces Codex, Cursor, and opencode sessions alongside Claude Code ones. Claude tool-call events are different: they live in the `events` table (with `source_kind='claude-tool'`) and are returned under `source="shell"` (or `source="all"`) — `_search_shell_events` does not filter by `source_kind`. For `search_hybrid` / `search_knowledge`, `source="claude"` filters knowledge nodes whose linked events/sessions match the agentic-side data.
- **Only `get_agent_scorecard` reads agent-evaluation records, and only as aggregates.** The `eval_*` tables (review findings, verdicts, escapes, bench runs; schema v29) never become knowledge nodes, and no tool result carries a finding `claim`, `line_text`, or verdict or escape `note` (AP-14). Read the text locally with SQL.
- **Filter combinations apply AND, not OR.** `project="hippo"` + `branch="main"` returns only nodes from hippo's main branch.
- **Jev reranking uses the brain's key first.** With `rerank_backend = "jev"`, `hippo-mcp` reads the key that the brain serves on its socket first. With `typesafe_api_key_op_ref` set, it never uses the env key (`TYPESAFE_API_KEY`). Without a reference, it uses the socket key whenever the brain serves one, and the env key only when the socket serves no key (socket missing, read failure, or `HIPPO_JEV_KEY_SOCKET=off` in the `hippo-mcp` environment). When Jev rejected the served key, Jev is unavailable until the brain serves a different key, or until the key's 10-minute record has expired and a read serves a usable key again; the env key is not used then. Without a reference, when Jev rejected the brain's key and the brain then serves no key, that key stays off until the brain serves a key again or the process restarts, even when `TYPESAFE_API_KEY` holds the same key. A different `TYPESAFE_API_KEY` key is used. With the socket off and background reads disabled (a reference configured, or no valid env key), nothing retries until the process restarts. Otherwise background reads retry at most once per 30 seconds, triggered by rerank requests. See [Jev decisions](jev-decisions.md#configuration-and-compatibility).
- **`HIPPO_JEV_RERANK=off` turns off Jev reranking.** With exactly `off` in its environment, `hippo-mcp` makes no key lookup and no socket read and never uses `TYPESAFE_API_KEY`, also a key that a launcher loads after startup. Each Jev rerank falls back with cause `no_credentials`. It logs this once at INFO level. MCP context replays set it. See [Jev decisions](jev-decisions.md#configuration-and-compatibility).
- **`ask` returns an error STRING for misconfiguration**, not an exception. Check the prefix `"Error:"`.

## Telemetry

When MCP telemetry is on, `hippo-mcp` exports call counts, errors, latency and outcomes for each tool. Labels hold bounded values only: the tool name, an outcome, the requested `agent_query` mode, and an abstention reason code from a fixed allowlist. Query text, caller text, paths, project names and exception text never become label values. [MCP tool metrics](observability.md#mcp-tool-metrics) lists the metrics and label values.

## See also

- [Source trust contracts](capture/source-trust-contracts.md) — per-source semantics for agents (SNUG-122)
- [Retrieval eligibility](capture/retrieval-eligibility.md) — default noise-control policy (SNUG-121)
- [README MCP Server section](../README.md#mcp-server) — setup
- [`docs/lifecycle.md`](lifecycle.md) — what writes to the tables these tools query
- [`docs/schema.md`](schema.md) — the SQLite tables behind each return shape
- [`brain/src/hippo_brain/mcp.py`](../brain/src/hippo_brain/mcp.py) — authoritative tool definitions
- [`brain/src/hippo_brain/retrieval.py`](../brain/src/hippo_brain/retrieval.py) — the hybrid retrieval layer
