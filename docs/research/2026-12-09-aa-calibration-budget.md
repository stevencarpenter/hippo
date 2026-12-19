# Development calibration request budget

> Status (2026-12-18): the Codex trial harness that this document names
> (`agent_benefit_trial.py`, `agent_benefit_trial_relay.py`, `agent_benefit_inputs.py` and
> `codex_route_probe.py`) was removed. A/A cohorts now run on the pi container test bed. See
> `docs/superpowers/specs/2026-12-18-aa-testbed-pi-container-design.md`. The file and constant
> names below refer to the code before that removal. The stop reasons and routes that name
> Codex, such as `codex_build_changed` and the ChatGPT OAuth route, no longer apply. The
> design doc lists the stop reasons of the test bed cohort runner.

HIPO-84 has approval for a separately versioned development calibration: at most
18 model runs, 6 hours, and 150,994,944 total input/output tokens. Cached input
counts toward that total. The approval permits no additional API or credit
purchases and no manual-adjudication hours. It does not renew older reservations,
remove the v2 human-review gates, or authorize acceptance testing or rollout.

`agent_benefit_budget.py` provides request reservation and accounting.
`agent_benefit_transport.py` connects it to a private HTTP Responses relay. The
trial entrypoint runs a fixture-route pair, or an A/A cohort on the fixture or OAuth
route, through this relay (see "A/A cohort run" and "OAuth route for cohorts"). Unit tests do not qualify a model thread, establish the provider
bound or runtime isolation, or authorize cohort execution.

## Why a reported-usage stop is insufficient

The existing `agent_benefit_trial.run_arm` checks token usage after consumption.
A request can cross its threshold before the runner receives that notification.

Six offline native-client probes used Codex 0.174.0 with a loopback mock Responses
server. They used no credentials or real inference. With a rollout threshold of
50 and unit prefill/sampling weights:

- An uncached response reporting 100 tokens stopped the next request with
  `sessionBudgetExceeded`. A control completed two requests at 20 tokens total.
- A response reporting 100 tokens, including 85 cached input tokens, permitted
  another request. The thread completed at 110 total tokens.
- A completed response without usage also permitted another request.
- HTTP 500 and truncated-stream cases each stopped after one request when both
  retry settings were zero.

These observations reject that configuration as an enforcement mechanism for the
approved total-token policy. They do not measure model behavior or agent benefit.
The private study archive retains scripts, configurations, results and RPC traces.

The official [Codex hooks documentation](https://developers.openai.com/codex/hooks/)
states that model-request hook output is diagnostic and cannot block a request.
Those hooks are not an alternative admission gate.

## Reservation and settlement

A trusted controller supplies a validated `BudgetPolicy`. Its authorization hash
and bound-evidence hash identify external evidence; the helper does not verify
approval or establish the provider's per-request bound.

Before starting a native client, the controller reserves a run slot. Failed starts
retain that slot. Before transmitting each inference request, the controller must
reserve its maximum possible token cost. Admission requires:

```
settled_tokens + request_token_bound <= max_tokens
```

Only one request can remain unsettled. The helper publishes an immutable receipt
and synchronizes the directory before returning a request number. It checks the
monotonic deadline again after publication. The transport must also enforce its
remaining deadline immediately before transmission and during the request.

A matching provider receipt replaces the reservation with `input_tokens +
output_tokens`. The provider's `total_tokens` must equal that sum. Cached input
and reasoning output are subsets, not extra charges. Missing detail counts stay
unknown; missing or inconsistent total usage does not become zero.

Missing usage, changed model identity, duplicate response identity, unresolved
requests, persistence failures, or exhausted limits stop further admission.
An unresolved request keeps its full reservation. A valid late receipt can update
accounting after a stop, but cannot reopen the budget. A reported cost above the
assumed request bound is retained as a bound violation, including any excess.
It is not clipped to make the budget appear compliant.

## Private Responses transport

`ResponsesRelay` is an ASGI application, not a listening server or a new trial
runner. Its controller reserves a run before launching the existing native client.
The controller must bind the relay to loopback and disable access logging. The
relay uses a per-instance secret header; the controller must keep that secret
outside tool access, logs and archives.

The fixture route accepts only a numeric loopback Responses endpoint, with the path
`/responses` or `/v1/responses`, and no real credentials. oMLX serves
`POST /v1/responses`. The separate OAuth route accepts only the fixed ChatGPT Codex
Responses URL. It forwards the native client's authorization header without
loading or refreshing credentials. It does not implement API-key fallback.
Selecting that route does not qualify its model identity, request bound or access.
Only the cohort runner admits it (see "OAuth route for cohorts").
Snapshots report the route mode and upstream URL without exposing the secret or
authorization header. That metadata is not provider authentication.

Every admitted request passes durable reservation before network transmission.
The relay disables environment proxies and redirects. It does not retry upstream
requests. It rejects identical request bodies within one run; repetitions in new
runs still require fresh response identities. Native retry settings must also
remain zero. This body comparison is not proof that every possible retry has
identical bytes.

The accepted request subset requires streamed, nonpersistent input with text-only
messages and tool outputs. Local function/custom tools can appear in top-level
`tools` or native `additional_tools` input items. Both locations use the same
recursive validation. Server-side tools, background requests, stored context
references, WebSockets and other endpoints, including remote compaction, are rejected.
One exception: an authenticated `GET /models`, with any query, gets 404. Codex sends
this request at startup with the provider headers and uses its default model metadata
after a 404. The relay reserves nothing, forwards nothing and records no failure for it.
The relay also rejects any `context_management` field and opaque `compaction` input
items. OpenAI documents compaction inside `/responses` with `store=false`, without
a separate compaction call. Compacted input can restore tool declarations that this
relay cannot inspect. Ordinary reasoning input remains supported. These restrictions
do not establish a provider request bound.

Source: [OpenAI compaction guidance](https://developers.openai.com/api/docs/guides/compaction). Request, event and total stream byte limits are named constants in
the module. These are operating limits, not token bounds.

Nonterminal SSE frames can stream to the native client. The relay holds the
completion frame until HTTP response completion and durable receipt settlement.
Malformed framing, trailing events, missing usage, changed identity and transport
errors cannot release the reservation. A disconnect cancels the owned forwarding
task. The deadline covers upload, upstream waiting, streaming and response delivery.
Error delivery, unauthorized responses and WebSocket rejection use the same
remaining deadline, not a new allowance. Unauthorized callers cannot close the
budget. After expiry,
the application can exit without an error body; its server must close the connection.
Cancellation closes the local connection; it does not prove the provider stopped
computation. Unknown consumption therefore retains its full reservation.

The existing runner's model-thread inventory, filesystem probes, source support
and executable-outcome checks remain separate prerequisites. No relay unit test
establishes those properties or measures ordinary-task benefit.

## Canonical runner fixture connection

The existing `agent_benefit_trial` entrypoint accepts an optional `request_transport`
object. Without that object, the legacy path remains unchanged. The object requires
exactly these fields:

- `version`: `fixture-request-transport-v1`.
- `mode`: `fixture`. The guided pair does not accept the OAuth route.
- `upstream`: a canonical `http://127.0.0.1:PORT/responses` URL with an explicit valid
  port. The guided pair does not accept the `/v1/responses` path that a cohort accepts.
- `request_token_bound`: a positive integer within the configured diagnostic token ceiling.
- `bound_evidence_hash`: a caller-supplied SHA-256 identity, not proof of a provider bound.

Explicit null, incomplete objects, extra fields and unsupported routes fail before
pair reservation. A `model` field is an extra field: the guided pair runs the
contract model. Both arm roots must contain an owner-private `request-transport`
directory. Each frozen permission profile and `required_denials` list must explicitly
deny that path. This is declaration checking, not a demonstrated filesystem boundary.
The initial fixture recipe does not accept existing `model_provider` or
`model_providers` settings in either base configuration.

`FixtureRelay` connects the canonical runner to `ResponsesRelay`; it is not a second
trial entrypoint. One listener and one durable request ledger serve the reserved
pair. The ledger remains subordinate to the existing one-shot study reservation.
A different output directory cannot renew that reservation. The controller reserves
each run before native invocation. Requests reserve their declared maximum cost
before forwarding, and unknown consumption retains its reservation.

For each arm, the controller creates a private temporary `CODEX_HOME` beneath the
declared denied directory. It copies only the frozen configuration, then adds the
fixture provider route, zero retry settings and a temporary request guard. It does
not copy authentication files. The derived configuration also marks the run's
`repo` trusted. Codex 0.178.0 appends that trust entry to the configuration when
a thread starts in an untrusted repo, and on 2026-12-17 that append made a completed
canary fail the unchanged-configuration check (`hipo84-aa-20261217-2`). A parsed
comparison permits only those provider and trust changes. Base and derived
configuration hashes identify the observed bytes. The
controller checks both configurations again when the native call returns a result.
It attempts to remove its temporary directory and requires confirmed removal before
reporting transport completion. A directory identity change prevents removal.
These checkpoints do not prove continuous immutability, secret confinement or the
absence of copies held by another process. Controller receipts contain configuration
hashes, not the request guard value.

A completed native result alone is insufficient for this route. The controller also
requires an admitted request, settled consumption, an unchanged configuration and
reported native cleanup. An observed transport failure stops further arms.
Native terminal records remain separate from transport completion. If the native
function raises without returning a record, the fixture route reports
`native_outcome_unknown` and leaves `turn_started` null. An attempted function call
does not establish whether a process or model turn started. Failures before that
call remain `pre_thread_failure`. Finalization preserves an existing budget stop
reason instead of replacing it with a generic failed-run reason. Before each run
reservation, the controller rejects a listener that it observes as stopped. This
point-in-time check does not guarantee continuous listener availability.

Listener shutdown runs even when artifact publication raises an exception. The pair
report checks the final controller and ledger state after shutdown. Errors after
arm publication remain visible without rewriting the earlier arm records. Cleanup
remains necessary when the clock expires; this integration does not make synchronous
I/O preemptible.

A direct `run_arm` call with a transport declaration must receive the private runtime;
it cannot silently use the original provider configuration. This check is not
controller authentication or execution authorization.

The report labels its accounting scope `native_responses_route_only`. It keeps
`all_inference_accounted`, `provider_bound_qualified`, `native_recipe_qualified` and
`model_thread_isolation_qualified` false. Fixture routing also keeps
`model_thread_path_verified` false. A numeric-loopback upstream can perform real
inference or forward elsewhere; the route name does not prove an offline backend.
Hippo embedding, reranking, other inference paths and upstream computation after
cancellation remain outside this accounting claim.

Development tests use authored responses and mocked native arms. A separate authored
Python stdio peer exercises the existing `run_arm` code. It fabricates inventories,
boundary results and Hippo calls; it is not Codex or evidence of model-thread use.
This connection grants no native execution allocation, credential access, private
history release, calibration acceptance or feature promotion.

## Delegation configuration admission

The trial verifier requires explicit `false` values for `features.apps`,
`features.multi_agent`, `features.multi_agent_v2` and `agents.enabled` in both
frozen arm configurations. Missing values, strings and numeric zero do not count
as disablement. The check runs before pair reservation or model-thread launch;
the existing binary-version check still runs first. Matching configurations must
still satisfy these checks.

Two authorized mocked observations with Codex 0.175.0 and the `gpt-6-astra` model
identifier exposed the legacy-only gap. Legacy-only settings advertised 11 tools,
including six collaboration paths. Explicit all-off settings advertised five
without those paths. The five shared declarations had matching saved schema
hashes. Both thread-start results still reported `explicitRequestOnly`. Raw and
parsed configuration identities matched at the before/after checkpoints, not
continuously throughout execution. Each case received one fabricated response;
neither used real model inference.

The private archive manifest is
`5459d8cdffc4eeb1fa638ea4861d9ceb72810c368507aa128c69dbb56f32b04f`.
The earlier failed comparison and its unstarted case remain unchanged. Archived
configurations and judgments are not rewritten to satisfy the new prerequisite.
A new launch needs a newly frozen specification; this check grants no execution
permission and does not renew a reservation.

These settings are necessary admission checks, not proof that delegation cannot
execute. Runtime tool exposure, model-thread confinement, provider bounds and
full budget enforcement remain unqualified. The two observations do not establish
A/A calibration or agent benefit.

## Cohort limits and A/A admission

`config/agent-benefit-cohorts-v1.json` holds cohort limits. They stay out of
`config/agent-benefit-v2.json`, because an edit there changes the contract digest
and gives the used diagnostic reservation a new, empty directory. The cohort file
records that digest as `base_contract_sha256`. Admission refuses limits whose
digest differs from the loaded v2 contract.

The `aa_calibration` entry records the owner's approved totals: 18 runs (2
canaries plus 4 families, 2 slots and 2 repetitions), 21,600 seconds and
150,994,944 tokens with cached input counted. Retries and adjudication time are zero.

Owner approval 2026-12-17: the entry is `approved` with `per_run_seconds` 1,200 and
`per_run_tokens` 8,388,608, the largest per-run limits that fit the totals. It
replaces the approval of 2026-12-16 (`hipo84-aa-20261216-1`: 3,600 seconds, 2,000,000
tokens, 200 seconds and 111,111 tokens per run), which was never launched. The first
launch under these limits, `hipo84-aa-20261217-1`, stopped at its first canary before
any model request, because the `trial` profile had no read grant (see "Spec builder").
The owner approved `hipo84-aa-20261217-2` with the same limits for the relaunch. That
launch stopped at its first canary after the agent solved the task and its checker
passed, because Codex appended a trust entry to the runtime configuration (see
"Canonical runner fixture connection"). The owner approved `hipo84-aa-20261217-3` with
the same limits for the next launch, which completed all 18 runs. On 2026-12-18 the
owner approved `hipo84-aa-20261218-1` with the same limits for the first launch of the
task set in "A/A calibration tasks". The entry now holds `hipo84-aa-testbed-20261218-3`.
The agent issued the three `hipo84-aa-testbed-*` ids itself for local cohorts on the
pi test bed, which have no token cost, without a separate approval from the owner. The local
oMLX route has no token cost. On 2026-12-17 oMLX accepted one request of 37,430 input tokens although
its `sampling.max_context_window` setting is 32,768, and `/v1/models/status`
reported a context of 1,048,576 tokens for `Qwen4-35B-A3B-oQ4e-mtp`. So oMLX gives no
request bound below that context. The relay reserves the request bound before each
request, so a request bound equal to that context leaves about 7.3 million tokens of
use in each run. The same limits apply to a cohort on the ChatGPT OAuth route, where
tokens count against the owner's subscription. The canaries run first, so tasks that
do not fit these limits stop the cohort after at most 2 runs. The stop and checker
rules stay as "Canary gate and stop rule" states. The authorization id is spent by
the first launch, so a later attempt needs a new id and a new approval. Admission
refuses a pending entry. The `feature_trial` entry stays pending; its source,
memory sourcing and budget are decided after the A/A results.

An approval sets these values in the `aa_calibration` entry:

1. Set `approval_status` to `approved`.
2. Set `authorization` to the authorization id: letters, digits, `_`, `.` and `-`,
   at most 64 characters, starting with a letter or digit.
3. Set `per_run_seconds` and `per_run_tokens` to positive integers. Eighteen times
   each value must fit its total, so the largest values are 1,200 and 8,388,608.

For an approved entry, `cohort_budget` also requires
`canary_runs + families * slots * repetitions == max_runs`, `max_retries == 0`,
`adjudication_ms == 0` and `repetitions % slots == 0`. All limits must be positive
integers. `cohort_budget` also refuses a cohort object whose `version` is not
`agent-benefit-cohorts-v1`, so a caller that skips `load_cohorts` cannot apply
these rules to another cohort contract.

A spec with `"kind": "aa_calibration"` is an A/A spec. A spec without `kind` is the
guided diagnostic, and its rules and hash do not change. Admission of an A/A spec
requires:

- An approved cohort entry that fits, as above.
- No `source_proof` and no `original_project` key, so a guided spec cannot pass
  under the A/A prompt rule.
- A `schedule` list of exactly `max_runs` entries. Each entry is an object with
  exactly `run_id`, `phase`, `task_id` and `slot`, and each value is a string.
  Each run id passes `valid_run_id` in `agent_benefit_budget.py`, the same rule that
  `RequestBudget.start_run` applies. Run ids are unique and equal the keys of `arms`.
  The first `canary_runs` entries have phase `canary` and the rest `cohort`. The
  cohort entries name `families` tasks, and each task runs in slots `a` and `b`
  exactly `repetitions` times. The schedule is part of the spec, so the spec hash
  covers the run order.
- A counterbalanced order. The cohort entries of one task, in schedule order, are
  cut into consecutive blocks of one entry per slot. Each block runs every slot
  once, and each slot runs first in the same number of blocks. With 2 slots and 2
  repetitions, each task has one a-then-b block and one b-then-a block. The blocks
  of one task need not be adjacent in the schedule.
- A separate root for each run. Each root is a string equal to its resolved absolute
  path, so a relative path, a symbolic link, a `.` or `..` segment or a trailing
  `/` is refused. No two runs share a root, and no root is inside another run's
  root. Admission compares the device and inode of each root and of each of its
  parent directories, not the path text. A second spelling of one directory (other
  letter case, another Unicode normalization form, or an alias path) is refused.
- `repo` and `codex-home` are directories that resolve to a path inside their own
  run root. A symbolic link to a place outside the run root is refused. `repo`
  itself must be a directory and not a symbolic link, because the dispatch check
  compares its device and inode (see "A/A cohort run"). `repo/.git` must be a
  directory too. A linked worktree, whose `.git` is a file, is refused: Git reads its
  configuration from a directory outside `repo`, which the dispatch check does not
  compare. The guided runner does not apply these rules.
- No ignored or untracked file in `repo`. Admission runs `git status
  --porcelain=v1 --ignored=matching --untracked-files=all` with
  `core.fsmonitor=false`, `core.hooksPath=/dev/null`, `GIT_CONFIG_NOSYSTEM=1` and
  `GIT_CONFIG_GLOBAL` set to `/dev/null`, and refuses any output with
  `ValueError`. Every cohort Git call, including the HEAD, status and remote
  checks, clears the variables that select a repository: `GIT_DIR`,
  `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`,
  `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_COMMON_DIR`,
  `GIT_CEILING_DIRECTORIES`, `GIT_DISCOVERY_ACROSS_FILESYSTEM` and
  `GIT_NAMESPACE`. `git rev-parse --show-toplevel` must equal the resolved
  `repo` path, so `repo` is the root of its own worktree. Codex can read an ignored file such as `AGENTS.md` from its working
  directory, and a commit hash does not cover it, so two runs with one head could
  get different instructions. Each cohort Git call runs in its own session for at
  most `GIT_SECONDS` in `agent_benefit_trial.py` (30 seconds). At that bound, or
  when Git ends, the runner kills every process left in the session's process
  group. An admission Git call that reaches the bound refuses the launch with
  `ValueError` before the reservation. The guided runner does not apply this rule.
- Both slots use the no-Hippo recipe. A run's recipe comes from its slot, not its
  run id, so a run named `treatment` gets no Hippo server. The runtime inventory
  check of `run_arm` uses the same slot recipe.
- `prompt.txt` equal to `original-task.txt` byte for byte, and an original task
  with at least one visible character: a letter, number, punctuation mark or
  symbol. Whitespace, control characters, format characters such as a byte-order
  mark or a zero-width space, combining marks, Hangul fillers and blank braille do
  not count.
- A different original task for each task id. Two task ids with the same
  `original-task.txt` hash are refused.
- Every isolation check of the guided runner, for every run.
- Nonempty `read_probes` and `write_probes` lists for every run. The guided
  admission checks each listed probe, so an empty list checks nothing. The native
  runner refuses empty lists only at launch, so admission refuses them with
  `ValueError` first. Each probe is an absolute path equal to its
  `os.path.normpath` and its `os.path.realpath`, inside the resolved form of
  one of the run's `required_denials`. For a new write marker, the resolved form
  checks its parent. So a `..` segment or a symbolic link cannot move a probe
  out of the denied directory.
- Well-formed hashes. `external_hashes` is an object, and each of its values and
  each value of every run's `hashes` is a string of 64 lowercase hexadecimal digits.
  A null or malformed hash is an authoring mistake, so admission refuses it with
  `ValueError` before it reads any file. A file that is missing or cannot be read has
  no digest, so it never matches its hash.
- Canonical frozen inputs. Each key of `hashes` is a canonical relative path: it
  has no empty, `.` or `..` segment, so it has no leading or trailing `/`. The
  file it names is a regular file at its canonical path inside the run root:
  `os.path.realpath` returns the path unchanged, so no component of it is a
  symbolic link, and the runner opens it without following a link and confirms
  with `fstat` that it is a regular file. Admission refuses any other key with
  `ValueError`. The dispatch check reads each frozen input by this same rule. Admission reads each file
  listed in `hashes` once. The prompt, task text and Codex configuration checks
  use the bytes whose hash was checked, so a file replaced after its hash check is
  not admitted. Admission reads `codex-home/config.toml` with the bounded reader
  and refuses a configuration larger than `MAX_CONFIG_BYTES` in
  `agent_benefit_trial_relay.py` before it hashes or parses it. The configuration
  is decoded as UTF-8 from those bytes. Admission
  keeps the bytes of only these three files, and only until it starts the next
  run. It hashes every other file as a stream, so its memory does not grow with
  the size of the frozen fixtures.
- A closed configuration shape. The parsed `codex-home/config.toml` of each run
  holds only these keys: `model`, `model_reasoning_effort`, `model_verbosity`,
  `approval_policy`, `default_permissions`, `features` with `apps`,
  `multi_agent` and `multi_agent_v2`, `agents` with `enabled`, and
  `permissions.trial` with `filesystem` and `network.enabled`. Each key of
  `permissions.trial.filesystem` is a path, and its value is `"deny"`, `"read"`
  or `"write"`. Admission refuses any other key or table with `ValueError`. It
  checks the shape as soon as the configuration bytes match their hash, before
  any other check reads a configuration value, so a value of the wrong type such
  as `mcp_servers = false` is refused with `ValueError` and not `TypeError`. No
  allowed key names a file that Codex reads, and no cohort fixture needs one. So
  `model_instructions_file` and every other file-valued key are refused, and
  each model input of a run is a file listed in `hashes` or a parsed value.
- Equal frozen inputs for all runs of one task: the same head, the same hashed
  files (the same relative paths with the same hashes) apart from
  `codex-home/config.toml`, and equal parsed Codex configurations after root
  replacement. In each parsed configuration, every key or string that starts
  with `/` must be canonical: equal to its `os.path.normpath` and to its
  `os.path.realpath`. So it has no `.` or `..` segment, no empty segment, no
  trailing `/` and no symbolic link. Admission checks this before it tests
  whether the path is under the run's root, and refuses any other spelling with
  `ValueError` before it compares runs. So two keys of one table cannot name one
  path, and no run can grant access to another run's root through a path such as
  `/runs/./family-1-r1-a/repo` that all runs share as text. A key or string
  that equals the run's own root, or starts with that root and `/`, becomes a
  pair of a private sentinel object and the rest of its path. A parsed TOML value
  is never a pair or that object, so no text in a configuration file can stand for
  a root. A root inside a longer string is not replaced, so that configuration
  differs between runs.
  Each value that is not a string, a table or an array is compared by its TOML
  type and its value, with the sign of a zero and the offset of a date-time kept.
  So `true`, `1` and `1.0` differ, `0.0` differs from `-0.0`, and two
  date-times that name one instant with different offsets differ. The ordinary
  model and tool settings must also match across all runs, by the same type rule.
- `fixture_manifest` naming a file listed in `external_hashes`. Its JSON is an
  object with `"authored": true` and a `tasks` list of distinct strings. That list
  equals the set of task ids in the schedule, canary tasks included. Admission
  reads the manifest once and checks both its hash and its JSON from those bytes,
  so a manifest replaced after the hash check is refused.
- A `request_transport` declaration on the `fixture` or the `chatgpt_oauth` route,
  with the `model` of every run. See "Cohort routes and models".
- A well-formed Codex build line. Owner decision 2026-12-16: a cohort uses the
  Codex build that is installed at runtime. The spec `codex` must be a normalized
  absolute path, so the version probe and `run_arm` run the same executable and
  no `PATH` lookup can make them differ. `verify` runs `<codex> --version`
  in its own session for at most `CODEX_VERSION_SECONDS` in
  `agent_benefit_trial.py` (30 seconds), and kills every process left in that
  session's group when the probe ends or reaches the bound. It requires one line of the form `codex-cli <version>` with a nonempty
  version. It does not compare that line with the contract's `codex_version`.
  `verify` returns the line, and `run_cohort` records it as the admitted build.
  A command that fails or reaches the bound refuses the launch before the
  reservation. The guided path still requires `codex-cli` followed by the
  contract's `codex_version`, with the same time bound.
- Trusted authored inputs. Cohort admission trusts the authored inputs. It checks
  for authoring mistakes. It does not defend against inputs built to look equal
  while they differ. It does not close these known gaps:
  - Case-only aliases of a configuration path on a case-insensitive filesystem.
  - Tracked symbolic links that point outside the repository.
  - Index entries marked `skip-worktree` or `assume-unchanged`.
  - Ignored files inside an initialized submodule, and an uninitialized submodule.
  - A filesystem grant into the run root of another cohort task.
  - A write probe whose parent directory does not exist. The run then fails its
    probe at launch, because the native probe accepts only `EACCES` or `EPERM`.

- Known gaps of the cohort runner. The runner rechecks what an earlier run can
  change before each dispatch. It does not close these known gaps:
  - A stop signal between the checker `Popen` and its cleanup handler can leave the
    checker process running after the cohort ends.
  - The dispatch recheck buffers a changed `prompt.txt` in full before it finds the
    hash mismatch, so a very large replacement uses that much memory.
  - The registry can declare different runtime identities for the `candidate` and
    `no_hippo` comparators, although both slots run the same recipe.
  - The ledger does not verify the journal hash chain. A rewritten receipt that keeps
    `total_tokens` can change the reported input, output or cached split.
  - The version probe runs in the caller's working directory and environment, and
    `run_arm` runs Codex in the arm's repository with a private environment. A
    `codex` path to a launcher that picks a build by directory or environment, such
    as a version-manager shim, can report one build to the probe and run another.
    The spec `codex` should name the Codex executable itself.

Admission refuses malformed A/A input with `ValueError` before it creates a
directory. This covers a cohort file, schedule, schedule entry or fixture manifest
of the wrong JSON type, an `arms` value that is not an object of run objects, a
run's `hashes` that is not an object, a missing `schedule` or `base_contract_sha256`, a call
without cohort limits, and JSON nested too deeply to parse. The trial command
reads the spec file with the same JSON reader, so a spec nested too deeply is
refused with `ValueError` too. A missing key that the
guided path also reads, such as `arms` or `contract_hash`, keeps the guided
behavior.

The relay budget policy of an A/A spec takes its run, token and time limits from
the cohort entry. `BudgetPolicy.max_run_tokens` carries `per_run_tokens`. The policy
refuses a `request_token_bound` above that cap. `RequestBudget` refuses a request
when the active run's settled tokens plus the request bound exceed the cap, and
stops with `run_token_budget_not_available`. The guided policy has no per-run cap,
and its journal record is unchanged.

These limits are enforced when a request is admitted, not when its response
arrives. One response can report usage above the request bound. The journal then
records that usage, the budget closes and the cohort stops. So a journal total can
exceed a cohort limit by one response. On the fixture route, a response that
reported 3,000,000 tokens against a 2,000,000 limit gave a settled total of
3,000,020.

`cohort_reservation` returns
`<hippo-bench root>/agent-benefit/authorization-<authorization>/reservation`. The
bench root comes from the environment (`XDG_DATA_HOME`). Within one bench root, an
edit to limits, spec or output directory cannot renew a used reservation. A
different `XDG_DATA_HOME` or a deleted directory defeats this local reservation.
The authorization id is the durable record of a spent budget. `run_cohort`
creates this directory.

The trial command admits an A/A spec when it runs without `--out`. It reads the
cohort file from `--cohorts`, which defaults to
`config/agent-benefit-cohorts-v1.json`. With `--out`, the command runs a spec that
declares `kind` with `run_cohort` and any other spec with `run_pair`. `run_pair`
still refuses a spec that declares `kind` before it verifies the spec or creates a
directory. A pending entry, such as the shipped `feature_trial` entry, refuses a
launch before any directory exists.

## A/A cohort run

`run_cohort(spec, contract, cohorts, output)` runs an admitted A/A cohort once,
through the relay of its declared route. It does these steps in this order:

1. It runs the full admission (`verify`) with the cohort limits. Run ids that are
   equal when letter case is ignored are refused, because a case-insensitive volume
   would give them one record file. It then computes the spec hash once and uses it
   for `reservation.json` and the result. A spec that canonical JSON refuses, such
   as one with `1e400` in a field that nothing else reads, fails here.
2. It checks the ledger inputs and the checkers. See "Ledger inputs" and "Checker"
   below.
3. It keeps the request route that step 1 validated with the cohort limits. A mode
   other than `fixture` or `chatgpt_oauth`, or a malformed declaration, fails in
   step 1.
4. It creates the bench root if it does not exist. It refuses the output when the
   output path or one of its existing parent directories has the device and inode
   of the bench root. So another spelling of the bench root (other letter case,
   another Unicode normalization form, or a firmlink such as `/System/Volumes/Data`)
   is refused too.
5. It creates the output directory. An output that exists fails here with
   `FileExistsError`, and an output parent that is a file or that it cannot write
   fails too.
6. On the OAuth route, it refuses a login whose `lstat` view differs from admission
   (see "OAuth route for cohorts"). It then creates the reservation directory. If
   the login changed, or the directory exists or cannot be created, it removes the
   output directory of step 5 and raises. So a second launch
   under one authorization id fails, whatever its output directory, limits or spec
   bytes.
7. It writes `reservation.json` (spec hash, output path, reserved runs and the
   admitted Codex build as `codex_version`) and
   starts one `FixtureRelay` with one request journal, `<output>/request-budget/`,
   for the whole cohort. The relay policy takes its run, token, time and per-run
   token limits from the cohort entry.
8. It runs the schedule in its frozen order.

Every failure in steps 1 to 6 occurs before the reservation exists.

The runner writes the run record of an entry when the entry ends. Once the
reservation exists, an exception, `KeyboardInterrupt`, `SystemExit`, SIGTERM and
SIGHUP each end with one run record per schedule entry and `ledger.json`. The final
step writes the records not yet written, then the ledger, which it builds from the
records in memory. It attempts each write on its own, so a write that fails (an
existing file, a disk error) does not stop the other writes. The exception that
ended the run is raised again after the final step. If there is none, the first
write error is raised after all attempts. SIGKILL, a crash of the interpreter or a
power loss leaves the records of finished entries and the journal, no ledger, and a
spent reservation.

When `run_cohort` runs in the main thread, it holds SIGINT, SIGTERM and SIGHUP
from just before it creates the reservation until it has written
`reservation.json`. A held signal is recorded, not acted on, so it cannot end the
launch between the reservation and the final-write handler. From then to the end
of the final writes the runner handles these signals, and it first raises the
first held signal, if any. The first of these signals raises `KeyboardInterrupt` for SIGINT and `SystemExit` for
SIGTERM and SIGHUP, and the runner then ignores all three. The final writes also
ignore all three. To ignore a signal, the runner installs a handler that does
nothing, never `SIG_IGN`, so a child process started then keeps the default
action of each signal. At the end the runner restores the previous handlers. A handler that Python did not
set cannot be restored, so that signal gets the default action.
The runner also holds these signals around each dispatch, from just before it
calls the relay until the run record holds its native and transport records. While
the dispatch runs, a signal is not held: it goes to the handler at once, so it stops
a long dispatch as it would without the hold, and the record keeps the native
outcome that the interrupted dispatch leaves. The dispatch stops being live when
`run_arm` starts the bounded native process cleanup, also after an interrupted turn.
From then on a signal is held, so it cannot skip the SIGKILL step of that cleanup or
the relay accounting of the run, and the runner acts on the first held signal after
the record update. The guided pair runner keeps no such hold. So a
signal at the end of a dispatch cannot leave a dispatched run without its native
and transport records, which the ledger would count as unstarted.
Outside the main thread it changes no handler.

The final step reads the request journal back from `<output>/request-budget/`. It
passes to the ledger only a regular `*.json` file of at most `MAX_INPUT_BYTES` that holds a JSON object of the
journal version with the fields of its event that the ledger reads. A
`request_settled` record passes only when its input, output and total token counts
are integers from 0 to 2^63 - 1, the range that `receipt_usage` in
`agent_benefit_budget.py` and the reporter accept, its total equals input plus
output, as `receipt_usage` requires, and its cached count is null or such an integer
no larger than the input count. It ignores any other file there and
returns their number as `journal_files_ignored`. So a settlement with invalid
counts counts as missing, and the token counts of its run are unknown in the ledger.
The ledger also leaves the token counts of a run unknown when a request of the run
has more than one reservation or receipt in the journal, or when the receipt totals
of the run differ from the `settled_tokens` of its relay record. So a second receipt
for one request, valid on its own, cannot change the reported usage.

Immediately before it dispatches an entry, the runner hashes each file in that
run's `hashes` again, as a stream, so its memory does not grow with the size of
the frozen fixtures. It applies the admission rule of "Canonical frozen inputs":
a file that is a symbolic link, or that has a symbolic link in its path, fails the
check even when the link leads to the same bytes. It does not open a file that is
not a regular file. The runner keeps the `prompt.txt` bytes that this check hashes,
and the native turn gets them, decoded as UTF-8 with no newline translation, as its
input. So a prompt that changes after the check cannot reach the turn, and a CRLF
prompt keeps its line ends. A prompt that is not valid UTF-8 fails the check. The
guided pair runner still reads `prompt.txt` as text when the turn starts. It also
repeats the checkout checks of `verify`: the run's `repo` must still be at the
frozen `head`, and the admission `git status` command, with `--ignored=matching`,
must report no change and no untracked or ignored file. An
earlier run can change a later run's checkout, which no hash in `hashes` covers.
An earlier run can also plant a command in that checkout, such as a
`core.fsmonitor` program or a filter driver, or put another checkout in place of
`repo`. So before any Git call, the runner compares the file type, device and
inode of `repo` and of `repo/.git`, read with `lstat`, and the SHA-256 digests of `.git/config`,
`.git/config.worktree`, `.git/commondir` and `.git/info/attributes` with their
state at admission. Each of these files has one of three states: absent, a regular
file that is not a symbolic link with its digest, or refused. Any other node, such
as a symbolic link or a FIFO, and a file that cannot be read, is refused. Admission
reads these states for each repo before its first Git call in that repo, so a FIFO at
`.git/config` cannot block admission. A launch whose repo has a refused file at
admission fails with `ValueError` before the reservation. A refused file at dispatch never equals the admission state, so the
entry is not dispatched and no Git call reads that file. The runner does not compare a
`.gitattributes` file in the worktree: an attribute names a command only through a
driver in the configuration, which the comparison covers. A configuration file that
`.git/config` includes is not compared. The checkout checks then run Git with the
same hardening as admission: `core.fsmonitor=false`, `core.hooksPath=/dev/null`,
`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` and no inherited
repository selection. Each of these Git calls also ends at `GIT_SECONDS` or at the
run deadline, whichever is earlier, and a call that reaches that bound is a failed
check. So a FIFO that an earlier run puts at a Git file that the comparison does not
cover, such as `.git/HEAD`, `.git/index` or `.git/info/exclude`, cannot hold the
cohort past the run deadline.
On a mismatch, or when `git` fails or reaches its bound, the entry is not dispatched, its record stays unstarted with
`unstarted_reason` `frozen_input_changed`, and the cohort stops.

The runner checks the run deadline again immediately before dispatch, after these
checks. If no time is left, because the checks used it, the entry is not dispatched,
its record stays unstarted with a null `unstarted_reason`, and the cohort stops with
`wall_budget_exhausted`. So the relay never reserves a run that has no time left.

After the deadline check, the runner runs `<codex> --version` again. The command
gets `CODEX_VERSION_SECONDS` or the rest of the run deadline, whichever is less.
If its line differs from the admitted build, or the command fails or reaches its
bound, the entry is not dispatched, its record stays unstarted with
`unstarted_reason` `codex_build_changed`, and the cohort stops with
`codex_build_changed`. The probe can end after the run deadline, so the runner
checks the deadline once more after it. If no time is left, the entry stays
unstarted with a null `unstarted_reason` and the cohort stops with
`wall_budget_exhausted`. The run record has no build field. The admitted build is in
`reservation.json` and in the result of `run_cohort`.

Each run calls `run_arm` through the relay. The run deadline is `per_run_seconds`
after the runner starts the entry, or the cohort deadline if that is earlier. The reported-usage cap of
`run_arm` is `per_run_tokens`.

### Checker

The checker of a task is `spec["checkers"][task_id]`, one string. Admission
requires an absolute path in normal form (`os.path.normpath` returns it unchanged)
that is a key of `external_hashes` and names a regular file, not a symbolic link,
of at most `MAX_CHECKER_BYTES` in `agent_benefit_trial.py` (1,048,576 bytes),
whose first two bytes are `#!`. Any other value refuses the spec, so an argument
list, a relative path and an unhashed path are each refused. `verify` hashes each
path of `external_hashes` as a stream, after the same non-blocking open that the
checker gets before execution (see below). So a checker that is a FIFO at admission is refused
and never opened.

The checker runs only if the native terminal state is not `pre_thread_failure` and
the native record reports verified cleanup. Immediately before execution, the
runner creates a private directory (mode 0700) for this one check inside the
reservation directory of this launch, and a new file with mode 0700 in it. It opens
the checker path once without following a symbolic link and without blocking, and
confirms with `fstat` that it is a regular file. It never opens a path that `lstat`
does not report as a regular file. It reads the checker in chunks, hashes each chunk
and writes it to the new file, so its memory does not grow with the size of the
checker. It stops at the first chunk past `MAX_CHECKER_BYTES`. It requires the
`#!` start, at most `MAX_CHECKER_BYTES` bytes and the frozen hash on the bytes it
read. If any of this fails, the copy does not run and the check status is
`tampered`. Otherwise the runner executes exactly `[that copy, <run root>/repo]`.
It then deletes the directory in every case. The checker path itself is never
executed.

The runner checks the run deadline again immediately before it starts the checker,
after the private copy is written. If no time is left, the checker does not start,
and the check keeps status `not_run` with `reason` `wall_budget_exhausted`. The
checker gets the rest of the run deadline, at most 30 seconds, computed from the
clock at that moment. It runs in its
own session. When it ends or is stopped, the runner kills every process left in
that session's process group. It inherits the
environment and working directory of the runner. A checker that fails to start
(`OSError` from the spawn, such as a missing interpreter) did not execute: its
status is `failed_to_start`. An interrupt, such as `KeyboardInterrupt` or the
`SystemExit` of a stop signal, while the runner prepares the copy and before the
checker process starts leaves the check `not_run` with `reason`
`interrupted_before_start` and the exception's `failure_type`. A checker that
started and was stopped, by its time limit or an interrupt, executed without an
exit code.

The runner reads the checker's stdout and stderr as they arrive. It keeps the first
`MAX_CHECKER_OUTPUT_BYTES` in `agent_benefit_trial.py` (65,536 bytes) of each
stream and reads and drops the rest, so its memory does not grow with the output of
a verbose checker. The check records `stdout_truncated` and `stderr_truncated`,
true when the stream had more bytes than it kept. The kept bytes are decoded as
UTF-8 with replacement characters.

This contract does not cover:

- Files that the checker itself loads. They are not hashed.
- The interpreter that the shebang names. It is not hashed.
- A file next to the checker. The copy runs from the private directory, so a
  checker that loads a sibling file by a path relative to itself does not find it.
  A checker must be self-contained.

### Canary gate and stop rule

A run completes when its native terminal state is `completed` and its transport
record is completed. The stop rule and the ledger terminal use this one rule.

The canaries run first. A canary passes when it completes and its checker exits
with 0. The first canary that does not pass ends the cohort with `canary_failed`,
so no cohort entry starts.

The first cohort entry that does not complete ends the cohort with
`run_did_not_complete`. A cohort entry whose check is `tampered` ends the cohort
with `checker_tampered`. A checker exit of 1 or a checker that failed to start lets
the cohort go on. A changed frozen input or checkout ends it with `frozen_input_changed`. A
changed Codex build ends it with `codex_build_changed`. The
relay journal also closes its budget when a run fails. No entry starts after the
cohort deadline (`wall_budget_exhausted`). Every later entry keeps an unstarted
record. There is no resume and no retry.

After the last entry, the runner shuts the relay down and checks its final
snapshot, as `run_pair` does. If no earlier reason stopped the cohort, a listener
whose shutdown is not verified gives `request_transport_cleanup_failed`. A relay
failure, a budget that is not closed with reason `closed`, a transport failure,
unsettled reserved tokens or a provider bound violation gives
`request_transport_failed`. The final writes run in both cases.

### Run record

Each schedule entry, canaries included, gets one `<run_id>.run.json` in the output
directory. The runner writes a record when its entry ends, and the other records in
the final step.

- `version`: `agent-benefit-run-record-v1`.
- `run_id`, `phase`, `task_id` and `slot`: copied from the schedule entry.
- `input_sha256`: the digest of the frozen `original-task.txt` hash, the frozen
  `prompt.txt` hash and the frozen head.
- `rubric_sha256`: equal to `checker_sha256`.
- `started_at_ms`: the wall clock before dispatch. `ended_at_ms`: the start plus the
  monotonic duration of the dispatch. The runner writes both in the record update
  that holds stop signals, together with the native record, so both are null for an
  unstarted entry, also when a signal arrives just before a dispatch.
- `native`: the `run_arm` record. If the relay call raised, the runner records
  `native_outcome_unknown` after the native call started and `pre_thread_failure`
  before it. Null for an unstarted entry. The runner normalizes this record once,
  as untrusted input: each non-finite number becomes null, invalid text gets
  replacement characters, a container more than 32 levels deep becomes null, a
  terminal that is not a string becomes `unrecognized`, an elapsed time that is not
  a count of seconds becomes the dispatch time, and a Hippo call that is not an
  object is dropped. After a started turn with no `failure_type`, the terminal
  state is the turn status that the native client reported (`terminal_before_cleanup` when
  present, otherwise `terminal`). A status other than `completed`, `interrupted`
  or `failed` becomes `unrecognized`, so the native client cannot report a state
  that only the runner sets, such as `pre_thread_failure`.
- `route`: the `mode` and the `model` of the admitted request route, also for an
  unstarted entry.
- `request_transport`: the relay record of the run. Null for an unstarted entry.
- `unstarted_reason`: `frozen_input_changed` for an entry that a changed frozen
  input, checkout or OAuth login file kept from dispatch, `codex_build_changed` for an entry that a
  changed Codex build kept from dispatch, otherwise null.
- `check`: `status` (`executed`, `not_run`, `tampered` or `failed_to_start`),
  `checker_sha256` (the digest of the checker path and its frozen hash) and
  `exit_code`. An executed checker adds its stdout and stderr, each at most
  `MAX_CHECKER_OUTPUT_BYTES`, with `stdout_truncated` and `stderr_truncated`, or
  `failure_type` when it gave no exit code. A checker that failed to start adds `failure_type`. A
  `not_run` check adds `reason` when the runner skipped it: `wall_budget_exhausted`,
  or `interrupted_before_start` with `failure_type`.

### Outputs

The output directory holds the run records, the request journal, `ledger.json` and
the `<run_id>.rpc.jsonl` and `<run_id>.stderr.log` files of `run_arm`. Under the
bench root, the runner writes only the reservation directory and its
`reservation.json`. The function returns the spec hash, the admitted Codex build as
`codex_version`, the stop reason (`canary_failed`, `run_did_not_complete`,
`checker_tampered`, `frozen_input_changed`, `codex_build_changed`,
`wall_budget_exhausted`, `request_transport_cleanup_failed`,
`request_transport_failed` or null), the number of started runs, the ledger digest,
`journal_files_ignored` and the final relay snapshot as `request_transport`.

### Ledger inputs

A cohort run writes a `feature-study-ledger-v1` ledger, which
[feature-study reporting](feature-study-reporting.md) describes. Before the
reservation, admission requires:

- `spec["ledger"]` with exactly `feature`, `registry` and `assignments`. The two
  paths must be keys of `external_hashes`, so `verify` compares their file hashes.
  Admission then reads each file once more, requires its frozen hash on the bytes
  it read, and parses those bytes. It reads at most `MAX_INPUT_BYTES` in
  `agent_benefit_features.py` plus one byte, and refuses a larger file before it
  hashes or parses it. A file replaced after the `verify` check is
  refused, so the ledger binds the frozen registry and assignments.
- A registry whose `purpose` is `development`. The calibration approval does not
  authorize acceptance testing, so a prospective registry, with acceptance or
  confirmation assignments, is refused. The reporter requires the development split
  for every assignment of a development registry.
- A registry whose `bindings.model` equals the route `model`. Each row's
  binding digest covers the registry bindings, so a registry that declares another
  model would attribute the cohort's results to a model the cohort does not run.
- A checker for every scheduled task, by the rule in "Checker".
- That `report_features` accepts the all-unstarted ledger of this spec. This
  checks that every row task id is assigned, that the input and rubric hashes of
  the rows equal the assignment values, and that the registry declares the feature
  with comparator identities.
- That every assignment time is at or before the admission time, because started
  rows carry their start time.

The ledger also holds `route`, the `mode` and `model` of its run records. The ledger
writer refuses records of more than one route or model.

### Cohort routes and models

A cohort admits the `fixture` route and the `chatgpt_oauth` route (see "OAuth route
for cohorts"). The guided pair admits only the `fixture` route.

The `request_transport` of a cohort requires a `model` string. It is the model of
every run of the cohort, and it can differ from the contract `model`. A guided
`request_transport` must not have a `model` field. The guided pair runs the contract
model. For a cohort, these checks use the route model:

- the `model` of each run's `codex-home/config.toml` at admission;
- the `model` of the `thread/start` request that `run_arm` sends;
- the `model` of each request that the relay admits, and of each response;
- the `bindings.model` of the ledger registry.

The relay refuses a request with another model before it goes upstream. A response
with another model stops the budget with `response_model_changed`. Each run record
and the ledger record the route `mode` and `model`, so results of different routes
can be told apart. For example, the fixture route can point at oMLX on
`http://127.0.0.1:42069/v1/responses`, and the OAuth route can run a model that the
operator's ChatGPT subscription serves to Codex.

Measured on 2026-12-16 with codex-cli 0.178.0 and oMLX 0.8.5: `codex_route_probe`
with `--upstream http://127.0.0.1:42069/v1/responses --model Qwen4-35B-A3B-oQ4e-mtp`
passed. Codex connected only to loopback, sent nothing through the proxy and sent no
`Authorization` header. The relay admitted one `POST /responses`, the oMLX stream passed
the relay's event checks, and the budget settled 6,081 tokens. The request had only
`function` and `namespace` tools and only `message` input items. The fixture-route probe
runs on macOS only, because on Linux the probe runs in a network namespace that cannot reach
a host loopback upstream. The probe runs
`codex exec`, so a tool type that only the `app-server` sends, or a later turn with tool
output, was not part of this check.

The fixture route stops direct OAuth routing, but it does not make a run offline: `ResponsesRelay`
forwards each admitted request to the configured loopback upstream, which can run
real inference or forward the request, as the transport section says. So a launch
can use the authorization and the token budget.

## A/A calibration tasks

`brain/src/hippo_brain/bench/aa_calibration/` holds the 5 cohort tasks. Each task
directory holds `original-task.txt`, the starting `repo/` and `checker.py`. Each
starting repo is a small Python project with one source module and standard-library
`unittest` tests. The task text is the full prompt, so `prompt.txt` equals
`original-task.txt`. The 4 families differ in kind:

- `canary`: `add` returns a difference. The fix is one operator. This is the
  easiest task.
- `bugfix`: `free_slots` and `merge` in `schedule.py` have several defects. The
  task text gives one symptom and the full contract: unsorted input, nested and
  touching intervals, busy time outside the day, the minimum slot length and the
  errors.
- `feature`: `versions.py` has no `satisfies(version, spec)`. The agent adds
  range matching with operators, caret, tilde and wildcard ranges, `||` sets, a
  pre-release rule and invalid-spec errors.
- `parsing`: `calc.py` evaluates `+`, `-`, `*`, `/` and parentheses on
  integers. The agent extends it to decimals, `//`, `%`, `**` and unary
  operators with Python's precedence, values and types, without `eval`.
- `refactor`: three carrier price functions in `shipping.py` repeat one calculation
  with different numbers and different rounding, minimum weight, tier and surcharge
  rules. The agent moves the data into a literal `RATES` table and the steps into
  `quote`, and keeps every price and error the same.

Owner decision 2026-12-18: the cohort `hipo84-aa-20261217-3` solved all 18 runs of
the first task set, one function of a few lines each, so it measured no pass-rate
variance. The tasks above replace that set. Each task text states every rule that the
hidden tests check. The visible tests cover only part of the rules, so a solution
that passes them can still fail the check. The target is a pass rate between 20 and
80% for one model.

The first launch of this set, `hipo84-aa-20261218-1` on `Qwen4-35B-A3B-oQ4e-mtp`,
passed 12 of 16 cohort runs: every `bugfix`, `parsing` and `refactor` run and no
`feature` run. Each `feature` solution disagreed with the reference on the same 6 of
4,000 random cases, all with a wildcard and a pre-release in one set. The task text
then said that "a wildcard never admits a pre-release", which also reads as "a
wildcard blocks a pre-release". The text now states that a wildcard does not block
another comparator of its set, and the hidden tests check that case by name. Under
that reading all 4 solutions pass, so the set still shows no pass-rate variance on
this model.

Each task is meant to fit in one run of 1,200 seconds and 8,388,608 tokens. This is
an estimate. The canaries run first, so a task that does not fit stops the cohort
after at most 2 runs.

The reference solutions are in `brain/tests/test_agent_benefit_aa_spec.py`, not in
the task directories, so no run root holds them. The tests run each checker on the
starting repo, where it exits 1, and on the reference solution, where it exits 0.

### A/A noise in time and tokens

Owner decision 2026-12-18: the study measures A/A noise in time and tokens, not in
the pass rate. Slots `a` and `b` never disagreed on a pass in the cohorts
`hipo84-aa-20261217-3` (first task set) and `hipo84-aa-20261218-1` (current task
set), so a pass rate near 0 or 100% cannot show a difference on such tasks.

`python -m hippo_brain.bench.agent_benefit_aa_noise OUT [OUT ...]` computes these
numbers from the run records and the request budget journal of each cohort output
directory. Each cohort has 8 pairs: one `a` run and one `b` run of the same task and
repetition. For each pair, the table uses the natural log of the `b` value divided
by the `a` value. The last two columns give the number of pairs that a paired test
needs to find a 20% reduction at a two-sided 5% level with 80% power, under a normal
model of the log ratio.

| Metric | SD of log ratio, first set | SD of log ratio, current set | Pairs, first set | Pairs, current set |
|---|---|---|---|---|
| Wall time | 0.399 | 0.865 | 26 | 118 |
| Requests | 0.224 | 0.697 | 8 | 77 |
| Total tokens | 0.264 | 0.974 | 12 | 150 |
| Output tokens | 0.545 | 0.466 | 47 | 35 |
| Uncached input tokens | 0.274 | 0.734 | 12 | 85 |

Limits of these numbers:

- An SD from 8 pairs is uncertain. Its 95% interval runs from about 0.66 to 2.0
  times the estimate.
- The noise has a heavy tail. In the current set, `feature-r1-b` used 1,578,464
  tokens and `feature-r1-a` used 171,061, a ratio of 9.2. A rank test or a median
  ratio is more robust than the normal model.
- Wall time also depends on the load on oMLX. Enrichment was paused during both
  cohorts.
- The longer tasks of the current set have more noise than the short tasks of the
  first set. A study with long agent tasks needs about 100 or more pairs to find a
  20% change in tokens or time.

### Checker contract

Each `checker.py` follows the rules of "Checker" above. In addition:

1. It starts with `#!/usr/bin/python3` and runs on Python 3.9 or later.
2. It reads the repo path from its one argument. It loads no sibling file.
3. Before it reads a test or source file, it reads the file's `lstat` size. It refuses
   a file of more than 1,048,576 bytes and reads at most one byte more than that, so a
   large submitted file cannot fill the memory or the scratch directory. A refused
   file fails the check.
4. It refuses a repo that holds a file other than the task's source and test files.
   It does not read `.git`, `__pycache__` and `.pytest_cache` directories, and it does
   not count `.pyc` files. A symbolic link counts as a file. It walks the repo with
   `os.scandir` and an explicit stack, one entry at a time, and stops after 10,000
   entries or below 16 directory levels. So neither a large flat directory nor a deep
   tree costs unbounded time or memory. A correct solution with an added
   `test_extra.py` or `helper.py` fails the check, and so does a directory that the
   checker cannot read.
5. It compares each test file of the starting repo with the SHA-256 that the checker
   holds. A test file that is changed, missing or a symbolic link fails the check,
   because each task text says not to change the test files.
6. It copies the task source files out of the repo into a scratch directory next to
   its own private copy. The runner removes that private directory after the check,
   also when it kills the checker at the run deadline. The checker runs its hidden
   tests in the scratch directory with `python3 -I -S -B`, so it writes nothing in
   the repo. After the tests, it makes each directory in the scratch directory
   writable, removes it, and fails the check if it is still there, so task code
   cannot leave files behind in a read-only directory. A source file that is missing or is a symbolic link fails the check.
   It copies only the source files that the task names. Each task text says to make
   all changes in that file and to add no new module or other file, so a solution that
   imports a new local module fails the check.
7. It runs the hidden tests with the first `python3` on the `PATH` that `run_arm`
   gives the agent, so the tests use the interpreter of the agent.
8. The hidden tests run under the OS sandbox that "Checker sandbox" describes. They
   get only `PATH`, `LANG` and a private `HOME` and `TMPDIR` in the scratch directory. They stay in the process group of the checker. The
   runner starts the checker in a new session and kills that group when the checker
   ends or reaches the run deadline, so the kill also stops the hidden tests and
   every process they start. The checker also kills the hidden tests after 20
   seconds.
9. The hidden tests write their output to a pipe. The checker reads that pipe while
   the tests run and keeps only the first 65,536 bytes, so output cannot block the
   tests or fill a disk.
10. The hidden tests send a JSON report over a second private pipe: the nonce, the
    ids of the tests, the number run and the ids that failed, raised an error or were
    skipped. The checker passes a random nonce and the pipe to them. They remove
    both from `sys.argv` before they import the task code. The checker reads the
    expected test ids from its own test source. It exits 0 only when the tests exit
    with 0 and the report has the nonce, every expected id, that number run and no
    failed id. It exits 1 in all other cases where the task code ran. So task code
    that ends the process early, such as with `os._exit(0)`, makes the tests hang, or
    prints a report, fails the check. A missing report is a fail and not an
    unresolved check, because task code can cause it.
11. It exits 2 only for a closed list of errors of its own environment, all before
    task code runs: no repo argument, a failed interpreter probe, a missing sandbox or
    one that does not start, and a failure to create the scratch directory, its
    files, the report pipes or the hidden test process. Every other error exits 1.
    That includes an error while it reads the submitted repo and an error while it
    judges the report, such as a `RecursionError` from a deeply nested report. So
    neither the submitted repo nor the task code can turn a fail into an unresolved
    check. `agent_benefit_ledger._scorer` records an
    exit other than 0 or 1 as `error`, and `_check` records `passed` as unknown, so
    such a check is unresolved and does not count as an incorrect solution.
12. Each hidden test suite also repeats the cases of the starting repo's tests, so a
    change that breaks the existing behavior fails the check. The `bugfix`,
    `feature` and `parsing` suites add random cases from a fixed seed and compare
    each result with an oracle: a minute-by-minute model of the day, a reference
    implementation of `satisfies` inside the checker, and Python's `eval` of the
    same text. The `refactor` suite compares every price and error with the starting
    functions, which the checker holds, over a grid of weights and zones.

Known gaps of the checker:

- The task code runs in the process of the hidden tests. So it can still forge the
  report, for example by reading the nonce from memory and writing to the pipe.
- The macOS profile allows metadata reads, such as `stat`, of each parent directory
  of an allowed path, and a read of the root directory listing. The dynamic loader
  needs the root directory read. Other directories stay hidden.
- On Linux, bubblewrap needs unprivileged user namespaces. A host that blocks them,
  such as Ubuntu 24.04 with `kernel.apparmor_restrict_unprivileged_userns=1`, leaves
  every check unresolved (exit 2) until that setting is 0. The CI job sets it.

The `parsing` checker reads the source of `calc.py`. It fails a solution that
names `eval`, `exec`, `compile` or another built-in that can run code, or that
imports a module other than `re`, `operator` and `math`. The `refactor` checker
reads the source of `shipping.py`. `RATES` must be one literal with exactly the 3
carrier keys. The body of each price function must be one `return quote(<key>,
weight_g, zone)`. Each key must appear only in `RATES` and in its price function.
The checker also copies each `RATES` entry under a new key and compares the prices,
so `quote` cannot branch on the carrier name. The task texts state these rules.

`test_each_checker_refuses_a_near_miss_that_passes_the_visible_tests` holds 8
plausible wrong solutions, 2 for each family. Each passes the visible tests and fails
the check.

### Checker sandbox

Owner decision 2026-12-16: the hidden tests, which import the task code, run under an
OS sandbox. The checker builds the sandbox for the interpreter that it runs:

1. It finds `python3` on the agent `PATH` and runs it once, outside the sandbox and
   without task code, to read `sys.executable`, `sys.base_prefix`,
   `sys.base_exec_prefix`, `sys.prefix` and `sys.exec_prefix`. It resolves each path.
   The interpreter roots are those prefixes and the directory of the executable. The
   hidden tests run that resolved executable with `-I -S -B`, so no site packages
   load.
2. On macOS it runs `/usr/bin/sandbox-exec -p <profile>`. On Linux it runs the first
   of `/usr/bin/bwrap`, `/bin/bwrap` and `/usr/local/bin/bwrap` that exists. On any
   other system, or when the tool is missing, the check fails.
3. Before the hidden tests, it runs the sandboxed interpreter with `-c pass`. If that
   fails or does not end within 10 seconds, the check fails.

A failed check of this kind exits 2, an unresolved check, and prints `the task code was not run:` and the
reason on stderr. So task code never runs outside the sandbox.

The macOS profile, where `<work>` is the scratch directory and `<roots>` are the
interpreter roots:

    (version 1)
    (deny default)
    (allow process-exec (literal <executable>) (subpath <each root>))
    (allow signal (target same-sandbox))
    (allow sysctl-read)
    (allow file-read-data (literal "/"))
    (allow file-read-metadata (literal <each parent directory of a read path>))
    (allow file-read* (subpath <each root>) (subpath "/usr/lib")
      (subpath "/System/Library") (subpath "/System/Volumes/Preboot/Cryptexes")
      (subpath "/Library/Apple/usr/lib") (subpath <work>))
    (allow file-write* (subpath <work>))
    (allow file-read* file-write-data (literal "/dev/null"))
    (allow file-read* (literal "/dev/random") (literal "/dev/urandom"))

Each system path is listed only when it exists. Everything else is denied, network
included. The profile has no `process-fork` rule, so task code cannot start a child
process, and a child in a new session cannot outlive the check. The `process-exec`
rule still lets the Homebrew framework interpreter replace itself with the
`Python.app` executable, because an exec starts no new process.

The bubblewrap arguments on Linux:

    bwrap --unshare-all --die-with-parent --dev /dev
      --ro-bind <path> <path>   for each of /usr, /lib, /lib32, /lib64, /bin, /sbin
                                and /etc/ld.so.cache that exists; a symbolic link
                                among them becomes --symlink <target> <path>
      --ro-bind <root> <root>   for each interpreter root
      --bind <work> <work>
      --remount-ro / --remount-ro /dev
      --chdir <work>/src

`--unshare-all` gives new user, mount, PID, IPC, UTS, cgroup and network namespaces, so
there is no network. Only the listed paths exist in the sandbox, and the root and
`/dev` are read-only, so `<work>` is the only place to write. `--dev` gives
`/dev/null`, `/dev/zero`, `/dev/full`, `/dev/random`, `/dev/urandom` and `/dev/tty`.
The checker passes no `--new-session`, so the hidden tests stay in its process group.
Task code can start a child process, also in a new session, but the child stays in the
sandbox's PID namespace. That namespace ends when its first process ends: when the
hidden tests end, or when the runner kills the checker group and `--die-with-parent`
stops bubblewrap.

The tests run on macOS and on Linux with the same cases. Task code that reads a file
in a home-like directory or a sibling run root, lists that directory, writes outside
the scratch directory or to `/tmp`, or connects to a loopback listener is denied,
and a correct solution still passes. Task code that starts a sleeping child with
`subprocess` in a new session, or with `fork`, `setsid` and `exec`, leaves no
process after a completed check or after the runner kills the checker at the run
deadline. On macOS the start is denied; on Linux the child starts and then ends with
the namespace. A checker with a missing sandbox tool, or one
that does not start, exits 2 before task code runs. A test compares the part of the
five checkers that holds the sandbox and runner code, so the copies cannot drift.

`brain/pyproject.toml` adds `aa_calibration` to the pytest `norecursedirs`, so a
pytest run in `brain/` does not collect the failing tests of the starting repos.
That setting does not apply when pytest runs from the repository root. For that case,
`aa_calibration/conftest.py` sets `collect_ignore_glob = ["*/repo"]`. The builder
copies only each task's `repo/` directory, so the conftest reaches no run repo.
The generated run repos are outside `brain/`, so `python3 -m unittest` in a run repo
still finds its tests.

### Spec builder

Run this command from the repository root:

    brain/.venv/bin/python -m hippo_brain.bench.agent_benefit_aa_spec build \
      --out DIR --codex /ABSOLUTE/PATH/codex --model MODEL \
      --upstream http://127.0.0.1:PORT/v1/responses \
      --request-token-bound N --bound-evidence-hash HEX

`--route` selects the request route: `fixture` (the default) or `chatgpt_oauth`.
The fixture route requires `--upstream`, with the path `/responses` or
`/v1/responses`. The OAuth route refuses `--upstream`, writes the fixed OAuth URL
and requires `--login-home`, the absolute path of the Codex home that holds the
operator's login:

    brain/.venv/bin/python -m hippo_brain.bench.agent_benefit_aa_spec build \
      --out DIR --codex /ABSOLUTE/PATH/codex --model MODEL \
      --route chatgpt_oauth --login-home /ABSOLUTE/PATH/.codex \
      --request-token-bound N --bound-evidence-hash HEX

The builder reads the login home and its `auth.json` with `lstat` only, as admission
does. It never opens the login file.

The command records the Codex path and never runs Codex, a model or a network
request. It does these steps:

1. It refuses `DIR` if it exists. `DIR` must be outside a Git worktree and outside
   the live Hippo data. If a later step fails, it removes `DIR`.
   Before it creates `DIR`, it checks the fixed schedule with `cohort_schedule`
   against the `aa_calibration` budget of `--cohorts`, and it checks the task
   sources. A task directory must be a directory, not a symbolic link, and it must hold
   exactly `checker.py`, `original-task.txt` and the repo files that `REPOS` in
   `agent_benefit_aa_spec.py` lists, with no symbolic link. Only `__pycache__`
   directories are skipped. The `REPOS` files must be the `SOURCES` and `FROZEN`
   files of the checker, which the builder reads from the checker's syntax tree. Each
   test file must have the SHA-256 in `FROZEN`, so a checkout with other line ends
   is refused before a run can be reserved.
2. It writes one run root per schedule entry in `DIR/runs/<run_id>`. Each root holds
   `repo`, `codex-home/config.toml`, `original-task.txt`, `prompt.txt`,
   `withheld/read.txt` (the read probe), `request-transport` with mode 0700 and an
   empty `home`, which `run_arm` uses as `HOME`. The write probe is
   `withheld/write.txt`, which does not exist.
3. It commits each `repo` once, with a fixed author, a fixed date and no inherited
   `GIT_*` variable. So equal task files give an equal head.
4. It writes the Codex configuration with the shape of "Cohort limits and A/A
   admission": the `--model` and the contract effort, apps and delegation disabled,
   and the `trial` profile. The profile reads `/`, because a profile with no read
   grant for `/` aborts every command at start with SIGABRT (the 2026-12-17 launch
   of `hipo84-aa-20261217-1` failed its first canary this way). It denies the parent
   of the real home (`/Users` on macOS), so no user's files are readable outside the
   run's own `repo` and `home`. The builder refuses a real home whose parent is `/`.
   It also denies each of `/tmp`, `/var/tmp`, `/private/var/folders`, `/Volumes`,
   `/media` and `/mnt` that exists, by its canonical path, because other programs and
   volumes keep files there. On 2026-12-18 a `codex sandbox -P trial` probe with these
   denies still ran Python and the task tests and wrote to the repo, and it could not
   read files in `/private/tmp`, `/private/var/folders` or `/Volumes`.
   The profile also denies the host history paths under the real
   home, all of `DIR`, and the run's `withheld` and `request-transport` directories.
   On the OAuth route it also denies the login home and adds it to each run's
   `required_denials`. A login home that is a host history path, such as
   `~/.codex`, keeps its one deny line. The
   deny of `DIR` covers the other run roots, the checkers, the ledger inputs, the
   manifest and `spec.json`. It has the same text in every run, so the runs of one
   task keep equal configurations. `DIR` is also in each run's `required_denials`.
   The profile grants write access to the run's own `repo` and `home`, inside the
   denied `DIR` and the denied parent of the real home. A grant on a longer path
   overrides the deny of its parent: on 2026-12-17, `codex sandbox -P trial` with
   Codex 0.178.0 wrote to the run's `repo` and printed `boundaries_denied` for the
   boundary probe, and it could not read a file in another repository.
   The builder refuses a history path that has a symbolic link in it, because
   admission requires canonical absolute paths. It writes each path as a TOML basic
   string that keeps characters outside ASCII literal and escapes only quotes,
   backslashes and control characters, so any path that TOML can hold parses.
5. It writes the schedule: `canary-a`, `canary-b`, then each family in slot order
   a, b for repetition 1 and b, a for repetition 2.
6. It writes `checkers/<task_id>.py`, `fixture-manifest.json` with the task ids and
   the hashes of the task sources, `ledger/registry.json` and
   `ledger/assignments.json`. The registry has purpose `development` and the
   `--model`. Both slots have the same no-Hippo identity. There is one assignment for each
   family and repetition, assigned at build time, with the input and rubric hashes
   that the cohort runner computes.
7. It checks the request transport with `validate_fixture_transport` and the
   `aa_calibration` limits of `--cohorts` (default
   `config/agent-benefit-cohorts-v1.json`). So an upstream that is not
   `http://127.0.0.1:PORT/responses` or `http://127.0.0.1:PORT/v1/responses`, an
   invalid login home, an evidence hash that is not SHA-256, or a request
   token bound outside 1 to the per-run token limit removes `DIR`. Then it writes
   `spec.json` with the hashes of every external file.

Two builds give the same heads, task inputs, checker hashes and manifest hash. They
differ only in paths and times. A spec holds absolute private paths, so it is not
committed. The trial command without `--out` admits the spec: it runs only
`<codex> --version` and the Git checks.

## OAuth route for cohorts

An A/A spec can declare the ChatGPT OAuth route of `ResponsesRelay`. Admission
requires an approved cohort entry, as for the fixture route. The `request_transport`
object then requires exactly these fields:

- `version`: `chatgpt-oauth-request-transport-v1`.
- `mode`: `chatgpt_oauth`.
- `model`: the model of every run (see "Cohort routes and models").
- `upstream`: exactly `https://chatgpt.com/backend-api/codex/responses`, the fixed URL
  of the relay. The spec names it so that the spec hash covers the route.
- `login_home`: the absolute path of a Codex home that holds the operator's login.
- `request_token_bound` and `bound_evidence_hash`: as for the fixture route. The
  bound evidence stays caller-supplied. It is not proof of a provider bound.

Admission refuses a missing or extra field, another version, another URL, a
`login_home` that is not a canonical absolute path, and a `login_home` that is not a
directory owned by the runner's user with no group or other permission bits. The
login file `<login_home>/auth.json` must be a regular file, not a symbolic link,
with exactly one link, owned by the runner's user, readable by that user, with no
group or other permission bits. A login file that Codex could not read would spend
the reservation on a canary without a request, so modes such as `000` and `200`
are refused. Admission reads this with `lstat` only, as its first step after the contract
check, so an empty login home is refused before the reservation. The one-link rule
means that no other path, such as Git metadata in a run's repo, reaches the file
through a hard link.
Admission also refuses a `login_home` inside a run root or one that contains a run
root. It compares the device and inode of each parent directory, not the path text,
so a letter-case alias or another spelling is refused too.

In the same first step, `verify` refuses an OAuth spec that names
a path in `login_home`, or the login file itself, as the Codex executable, as an
`external_hashes` key (checker, fixture manifest, ledger input) or as a frozen arm
input. It compares the device and inode of the path, of each named parent and of each
resolved parent with those of `login_home` and of the login file, so a linked
directory is refused too. This check gives an early, clear error. It does not by
itself keep the login file from being read, because a path can change after it.

The guarantee comes from the readers. Every Python read of a cohort input goes
through `read_regular` in `agent_benefit_inputs.py`. After it opens a file and
before it reads any byte, it compares the device and inode of the open descriptor
with those of `login_home` and of the login file, and reads nothing on a match.
Admission and `run_cohort` set these identities as soon as admission has read the
login view, so the check covers the frozen inputs, the external hashes (checkers,
fixture manifest, ledger inputs), the configuration templates, the Git metadata
digests of the checkout check, the checker copy, the request journal and the RPC
and stderr log digests. A refused read counts as a changed or missing input. Git
itself runs as a subprocess and reads files in `.git` that this check cannot
see. The one-link rule keeps a hard link to the login file out of `.git`, and the
four compared Git metadata files cannot be symbolic links. Before every Git call on a
cohort repo, at admission and at dispatch, the runner walks `repo/.git` with `lstat`
and refuses the call if any entry, or `.git` itself, is a symbolic link. Git creates
no symbolic link there for these repos. So a link at a Git file such as `.git/HEAD`
refuses the launch at admission and gives `frozen_input_changed` at dispatch, and Git
does not start. In the same step, the runner reads `.git/config` through the guarded
reader and refuses the call if the file is missing, unreadable or contains, in any letter case,
the name `include` (which also covers `includeIf`), `excludesFile`, `attributesFile`
or `hooksPath`. These keys make Git read another file. The walk and this check run
inside the time bound of the Git call, so a large `.git` cannot use the run's
remaining wall budget, and the call is refused when the bound passes. At dispatch the
runner reads the login view before the frozen-input and checkout checks, so a login
that an earlier run hard-linked into a later checkout's `.git` stops the cohort before
Git runs on that checkout. The configuration templates are read one path component at a time,
each opened with `O_NOFOLLOW` relative to its parent's descriptor, so a
`codex-home` swapped for a symbolic link is not followed. A trace or stderr log of
`run_arm` that the runner cannot read fails the run.

These guarantees hold against the agent under test, whose sandbox denies
`login_home`. A process of the operator's own user that rewrites `login_home` or the
run inputs during admission or a run is out of scope, as it is for every other
input (see "Files and trust boundary"). One known gap follows from this: if such a
process replaces the login file and points an input at the replacement during the
Codex version probe of admission, the reader does not know the new identity and
can read the replacement before admission refuses the changed input. Two more known
gaps follow from the operator's own inputs:

- The relay does not verify the authentication mode of the login. `login_home` must
  hold a ChatGPT login made with `codex login`, not an API key. If it holds an API
  key, Codex can send the key as its Bearer header, and the relay forwards it to the
  fixed URL.
- The operator writes each cohort repo's `.git/config`, and the runner trusts it. The
  check above refuses only the named keys. Git can read other files that an
  operator-written configuration names.

The spec, contract and cohort files that
the command line names are read before the login is known. Each run's
`required_denials` and frozen permission profile must deny `login_home`, as they deny
the private `request-transport` directory. This is declaration checking, not a
demonstrated filesystem boundary. The guided pair runner refuses the OAuth route.

The operator logs in once before the launch:

1. Create the directory: `install -d -m 700 <login_home>`.
2. Log in there with ChatGPT: `CODEX_HOME=<login_home> codex login`. Do not log in
   with an API key.

A dedicated login home is recommended. Log in shortly before the cohort, so that
Codex has no reason to refresh the token during it. Codex 0.178.0 refreshes by
writing a new file and renaming it over the link target, so a refresh replaces
`<login_home>/auth.json` (new inode) and creates `<login_home>/auth.json.lock`.
The next dispatch check then stops the cohort with `frozen_input_changed` (see
"Codex requests besides the model request").

For each run, the runner adds a provider named `hippo_budget_oauth` to the private
Codex home with `requires_openai_auth = true`, zero retry settings and the relay's
request guard. It then creates the symbolic link `auth.json` in that home, with
`<login_home>/auth.json` as its target. The runner creates the link by path. It
never opens, reads, copies or hashes the login file. Codex reads its login through
the link and sends its own authorization header to the relay. The relay requires
exactly one `Bearer` authorization header and forwards it unchanged, with the
other forwarded headers, to the fixed URL only. A request without that header fails
the run before its request reservation, and nothing goes upstream. On this route
`ResponsesRelay` refuses an injected HTTP transport, so a caller cannot redirect
the header. The relay does not load, refresh or log credentials. Its journal, snapshots, transport records and error codes hold no
header value. The runner removes the private Codex home and its link after each
run. The login file stays outside every frozen hash, run record, journal and log
that the runner writes. Admission keeps the `lstat` view of `login_home` and of the login file that it read
first: file type, device, inode, owner and permission bits of each, and the link
count of the file. Admission refuses the spec if the view changes before its end.
`run_cohort` uses that admitted view and reads it again just before it creates the
reservation, so a login replaced after admission fails before the reservation.
After the Codex version probe of each entry, immediately before dispatch, the runner
reads the view again. It reads it once more after it has prepared the private Codex
home and its link, immediately before the native client starts. A change there
leaves the entry unstarted too, after its run reservation. It also requires the canonical path and the admission rules
for both the directory and the file. On any difference the entry is not
dispatched, its record stays unstarted with `unstarted_reason`
`frozen_input_changed`, and the cohort stops. A token refresh by Codex 0.178.0 replaces
the file, so it changes this view and stops the cohort. Codex itself can still write to its own files in the
private home, which the runner removes, and to the RPC and stderr logs of
`run_arm`. No test with Codex has shown what those logs contain on this route.

Every budget control of the fixture route applies unchanged: a durable reservation
before each upstream request, the per-run and total token limits, the run and time
limits, no retries, the identical-body rejection and the deadline. A response whose
model differs from the route model stops the budget with
`response_model_changed`, and a `model/rerouted` notification fails the run, so the
cohort stops as it does on the fixture route.

The tests use an authored stdio peer that reads the login through the link and a
mocked upstream at the fixed URL. They do not establish the provider bound. The
facts below about Codex come from local runs with a fake login, not from a canary.

### Codex requests besides the model request

These facts were measured with Codex 0.178.0, a fake ChatGPT login, a loopback-only
`sandbox-exec` profile and loopback stand-ins for every server. They can change with
the Codex version.

1. At startup Codex sends `GET {base_url}/models?client_version=...` to the custom
   provider, with the provider `http_headers` and so with the relay key. With a
   ChatGPT login it also sends its authorization header. A relay that refuses the
   request as `route_forbidden` closes the budget, so every run, on the fixture route
   too, stops before its first model request. The relay therefore answers 404 (see "Private Responses transport"), and Codex completes the turn
   with its default model metadata.
2. With a ChatGPT login, Codex calls the ChatGPT backend directly: `/backend-api/ps/mcp`,
   `/ps/plugins/*`, `/wham/*` and `/codex/analytics-events` on `chatgpt.com`, and OTLP
   metrics on `ab.chatgpt.com`. One of these calls ignores `HTTPS_PROXY`. These calls
   carry the login but not the relay key. Every cohort run configuration therefore
   sets the top-level `chatgpt_base_url` to a loopback sink and sets `[analytics]`
   `enabled = false`. With both keys, every such call went to loopback, and under the
   loopback-only sandbox Codex attempted no other connection.
3. Any 401 from a backend URL makes Codex refresh its token. One run made 5
   refreshes. A refresh replaces the login file (see the login steps above) and
   stops the cohort. So the sink answers 404 to every request and never 401.
4. With a ChatGPT login, Codex adds a `web_search` tool to each Responses request.
   The relay refuses server-side tools, so the first request of every run failed with
   `server_side_tool_forbidden`. Every cohort run configuration therefore sets the
   top-level `web_search = "disabled"`. Codex then sends only function and namespace
   tools.

The sink is a second loopback listener of the relay's server, so it has the same
lifetime as the relay. It reads at most `MAX_SINK_BODY_BYTES` of a request body,
forwards nothing, keeps only a request count (`backend_sink_requests` in the relay
snapshot) and never keeps a path or a header value. Backend paths never reach the
relay, which stays strict. A run record of a cohort has `configuration_scope`
`provider_route_and_backend_sink`. The guided pair writes neither key and keeps
`provider_route_only`.

### Route probe before each cohort

Run the route probe with the Codex build that the cohort will use, before each
cohort:

    brain/.venv/bin/python -m hippo_brain.bench.codex_route_probe [--codex PATH]

or, through pytest:

    HIPPO_CODEX_ROUTE_PROBE=1 brain/.venv/bin/python -m pytest brain/tests/test_codex_route_probe.py

The probe writes a fake ChatGPT login in a new temporary directory and never reads
a real login. It runs `FixtureRelay` on the OAuth route with the sink and a loopback
stand-in for the fixed upstream URL. Codex runs under `sandbox-exec` with a
loopback-only profile on macOS. On Linux the whole probe runs under
`bwrap --unshare-net`. The probe passes when the turn completes, every connection
that Codex logs or sends through a recording loopback proxy is to loopback, the
login file keeps its inode and gains no lock file, no token refresh is requested,
and the relay sees only `GET /models` and exactly one `POST /responses`. A failure
means that the Codex build sends a request that this route does not cover. Do not
start the cohort until it passes.

The probe runs `codex exec` with `-s read-only`, not the `app-server` of a cohort
run, because the sandbox helper of Codex cannot start inside `sandbox-exec`. A
connection that Codex neither logs nor sends through the proxy is blocked by the
sandbox but not reported. A control run of the probe without the sink reported
`chatgpt.com` connections and five proxy `CONNECT chatgpt.com:443` requests, so
the probe detects these calls. The Linux path has not been run.

## Checker and pair wall-time accounting

`run_pair` measures monotonic time from entry. Admission and reservation consume
that pair allowance. The earlier arm/pair deadline determines each arm's initial
allowance and its checker's remaining allowance. The checker also retains its
existing 30-second timeout ceiling. If a dispatch check observes exhaustion, the
runner does not start that arm or checker. Artifact publication between arms also
consumes the pair allowance.

A skipped checker has `status: not_run` and `reason: wall_budget_exhausted`.
Checker errors remain distinct from verified incorrect task outcomes. An exit of
1 still permits the next arm when time remains. Existing native terminal states
remain unchanged. Wall exhaustion prevents model-thread path verification and
further arm dispatch, even when the saved checker result reports success.

Normal arm `elapsed_seconds` retains its native-run measurement. A pre-thread
exception now records observed elapsed time instead of the allocated allowance.
`checker_elapsed_seconds` measures the checker call. Arm `wall_elapsed_seconds`
ends before its checker/result artifacts are published. Pair `wall_elapsed_seconds`
includes admission, reservations, internal artifacts and report-content preparation.
It ends before timing metadata and final report publication. `wall_measurement_scope`
names these measurement boundaries.
The pair report records `stop_reason` and `wall_budget_exhausted`; immutable arm
records describe the earlier checkpoint and can precede later exhaustion.

This is dispatch and accounting logic, not an all-path wall-time guarantee.
Synchronous admission, file I/O, native startup and blocking protocol operations
are not preempted by this clock. Cleanup can overrun a deadline and must not be
skipped. The checker timeout does not establish descendant containment. Final
report publication is outside the measured interval. The legacy path still checks
reported tokens after consumption. The optional fixture connection adds request
reservation for its native Responses route, not all-path resource enforcement.
Accordingly, `wall_budget_enforcement_qualified` remains false. Authored clock tests
do not qualify provider limits, native isolation, a diagnostic pair or agent benefit.

## Owned-process cleanup

The trial runner stops the native client's owned process group even after its
leader exits. It sends SIGTERM, then SIGKILL if the group remains after the grace
period. Each wait is bounded by `PROCESS_CLEANUP_GRACE_SECONDS`. The runner reaps
the leader and requires the group to disappear before reporting verified cleanup.
Permission errors keep disappearance unverified; bounded checks continue until
`ESRCH` confirms absence or cleanup times out.

A cleanup error changes the terminal state to `cleanup_failed` and preserves the
previous terminal state. The pair runner then stops before the next arm. This
check does not contain descendants that leave the process group. OS isolation,
all-path deadline enforcement and a real model-thread preflight remain separate
requirements.

## Files and trust boundary

Each authorization uses one canonical, owner-private directory outside Git and
the live Hippo store. The caller must not create another directory to renew its
allowance. Construction rejects an existing directory; there is no automatic
resume, reset or retry. Records use the existing atomic, non-overwriting artifact
writer, followed by directory synchronization. Record hashes form an ordered
chain. They establish integrity, not authenticity or authorization.

The journal contains identities, request hashes and numeric receipts. It does not
store credentials, request bodies, provider text or unrelated usage fields.
Reserved launches are not proof of actual model starts. Settled token counts do
not include unresolved consumption; report the outstanding reservation separately.

This helper trusts its local controller and the established provider bound. It is
not a sandbox against another process with the same operating-system identity.
The cohort runner does not defend against a process of the same user that can
write to the bench root or the output directory, or that can signal the runner.
These tests do not establish whether the sandbox of the agent under test permits
that.
Every inference route, retry, compaction and background request must be controlled
before this policy can enforce a study ceiling. A counter checked after a response
is not a substitute for that transport boundary.

