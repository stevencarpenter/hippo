# Feature-study reporting

The existing study CLI can report feature declarations and assigned-task ledgers offline. It does not run agents or authorize promotion.

```sh
uv run --project brain python -m hippo_brain.bench.agent_benefit_study \
  --feature-registry /path/to/registry.json \
  --assignments /path/to/assignments.json \
  --ledger /path/to/ledger.json
```

The command prints JSON. It does not write reports, change configuration, read the live database, or call inference services. Keep private inputs and saved reports outside Git. Use a new output path when saving a report.

The legacy `--contract` and `--intake` modes retain their behavior. Do not mix them with feature-report arguments. The legacy v2 scorer and its historical decision rules remain unchanged.

## Input contracts

`brain/src/hippo_brain/bench/agent_benefit_features.py` defines the strict input models. `Registry`, `RegistryV2`, `Assignments`, and `Ledger` expose Pydantic JSON schemas through `model_json_schema()`. Each input file has a bounded size. Unknown fields, duplicate JSON keys, invalid numeric values, and unsupported versions fail validation.

The authored fixtures in `brain/tests/test_feature_study_report.py` show complete input shapes. Their values are synthetic. They are not approved feature thresholds, budgets, or calibration evidence.

### Registry

`feature-study-registry-v1` has a development or prospective purpose. It contains slots for `investigations`, `procedures`, `analogues`, `reconsideration`, and `corrections`. `combined_policy` is separate. Use `null` for an undeclared feature. Partial declarations report missing fields rather than acquire defaults that look approved.

Each declaration records:

- Candidate, current-Hippo, and no-Hippo revision/configuration identities; intended consumer action, applicability, and population.
- One quality or efficiency route; useful completion gain, completion noninferiority, resource saving, harm, and overhead thresholds.
- Family/repetition allocation, resource limits, retry/revision limits, and a fixed-sample inference declaration.
- Calibration, operating-cost, and sizing references; declared utilization for amortized costs.
- A per-feature disable path. This text describes an operator action. The reporter does not execute it.

The registry binds source snapshot, derivation recipe/time, source cutoff, model, harness, and evaluator identities. Its five-feature alpha allocation must be positive and sum to at most .05. This validates a declaration, not a working multiplicity procedure or 95% interval. Combined-policy confirmation is not inferred from feature results.

Numeric declarations and basis hashes do not establish defensible thresholds, feasible power, or adequate resources. Every card retains qualification blockers. `declaration_complete` means only that the reporting schema's fields are present. It is not a complete HIPO-86 acceptance contract.

`feature-study-registry-v2` adds an optional `analysis` plan and emits `feature-study-report-v2`. Its separate `conditional_inference` field provides bounded diagnostics of reported outcomes, not verified completion. See [conditional feature-study intervals](feature-study-inference.md) for the targets, joint feature/split allocation, resource assumptions, and numerical screens. The v1 schema does not accept this plan; its report content and layout remain unchanged.

### Assignments

`feature-study-assignments-v1` binds the registry hash and lists every assigned eligible task. Each assignment declares its feature, task, family, lineage, split, assignment time, latest source time, complete-input hash, and rubric hash. Every assignment has all three comparator arms. There is no filter for lookup use or apparent benefit.

The reporter rejects duplicate assignments and known family, lineage, or identical-input overlap across splits. It also rejects renamed lineage families, declared exclusions, future source metadata, and assignments before the declared freeze. Development assignments cannot enter a prospective registry. Acceptance and confirmation counts remain available separately.

These checks use supplied metadata. They do not inspect a source ancestry graph, authenticate timestamps, prove consecutive natural sampling, or find undeclared answer leakage. Populate the exclusion lists from prior development and exposure records; an empty list is not proof of independence.

### Terminal ledger

`feature-study-ledger-v1` binds the registry and assignment hashes. Each row identifies one task, arm, and numbered attempt. It binds the declared runtime identity, input, rubric, and any adjudication receipt. An attempt outside the assignment frame or a duplicate attempt identity is an error.

An adjudication uses the existing `agent_benefit_packets.adjudicate` result shape. Its evaluation identity must match the packet, rubric, submission, and `task-adjudication-v2` recipe. Its digest must match the supplied receipt. A `human_qualified` or `acceptance_qualified` claim does not authenticate the receipt or qualify this report.

Packet preparation and replay require a nonempty list of unique, nonblank string criterion IDs. Invalid rubrics fail before new packet publication and cannot produce a success verdict during replay. Existing packet bytes are not rewritten. This prevents vacuous or ambiguous judgments; it does not verify criterion content, submission correctness, or reviewer claims. The ledger reporter still treats supplied receipts as claims rather than independently validated packet results.

[Task-artifact checks](task-artifact-checking.md) provide a separate executable metadata diagnostic over frozen candidate files. Their `task-artifact-check-v1` receipts are not v2 reviewer adjudications and do not populate this report's primary completion endpoint.

A row can carry an optional `check` object that records one executable check of the attempt:

- `checker_sha256`: the checker identity hash.
- `exit_code`: the checker exit code, or `null` when the checker gave none.
- `passed`: `true` for exit 0, `false` for exit 1, and `null` for any other exit or no exit.
- `record_sha256`: the digest of the check record that the collector keeps.

A `passed` value that does not match the exit code fails validation. An unknown field fails validation. A row can carry both a check and an adjudication. The reporter uses each one only in its own sections and does not reconcile them. The ledger version stays `feature-study-ledger-v1`, and a row without a check validates as before.

Include failed, cancelled, refused, timed-out, and unstarted attempts. Distinguish pre-task failures from scorer failures. Record lookup results as `returned`, `no_match`, `error`, `refused`, `not_attempted`, or `unknown`. A `no_match` result is not proof that history was absent.

Keep every attempted execution in the ledger. Extra attempts remain in resource accounting even when they violate the retry declaration. The reporter does not select the best retry. Multiple attempts leave that arm's reported outcome unresolved. Missing earlier attempt numbers also keep the outcome unresolved and resource accounting incomplete.

### Cohort ledger

`agent_benefit_ledger.cohort_ledger(records, journal, registry, assignments, feature)` builds a `feature-study-ledger-v1` ledger from A/A run records and the relay request journal. It reads no files. The trial runner writes its result as `ledger.json`. [The calibration budget note](2026-12-09-aa-calibration-budget.md#run-record) describes the run record.

- The ledger has an optional `route` with the `mode` and `model` of the request route. All records must have the same route; otherwise the writer refuses them. Other ledgers can omit `route`.
- Canary records get no row. Each cohort record gets exactly one row, also when the run did not start.
- The row task id is `<task_id>-r<k>`, where the record is the k-th cohort record of that task in that slot. Each repetition is a separate assigned task with the same input hash.
- Slot `a` is arm `no_hippo` and slot `b` is arm `candidate`. The feature comes from the spec. `attempt` is 1. The binding is the digest of the registry bindings and the declared identity of the arm. The input hash, rubric hash and times come from the record.

| Native terminal state | Ledger `terminal` |
| --- | --- |
| no native record | `unstarted` |
| `completed`, with a completed transport record | `completed` |
| `completed`, with a transport record that is not completed | `task_failure` |
| `interrupted` | `cancelled` |
| `timeout` | `timeout` |
| `token_budget_exhausted` | `cancelled` |
| `pre_thread_failure` | `pre_task_failure` |
| `cleanup_failed` | the mapping of the state before cleanup, with `completed` mapped to `task_failure` |
| any other state, `unrecognized` included | `task_failure` |

The `completed` row uses the completion rule of the cohort stop rule, so a row and the stop rule never disagree.

- `lookup`: `not_attempted` when the run did not start, the turn did not start, or no tool call was recorded. `unknown` for `native_outcome_unknown`, or when a call completed without an error. `error` when calls exist and none completed without an error. No classifier separates a returned result from no match, so the writer never writes `returned`, `no_match` or `refused`.
- `scorer`: `tampered` for a tampered check. `not_run` when the checker did not run, or the ledger terminal state is `unstarted` or `pre_task_failure`. `completed` for exit 0 or 1. `error` for any other exit or no exit, a checker that failed to start included.
- `check`: present only for an executed checker. It holds the checker identity, the exit code, `passed` (true for 0, false for 1, null otherwise) and the digest of the check object in the run record.
- `resources`: `elapsed_ms` from the native record, 0 for an unstarted run. Agent input, output and cached input tokens are the sums of the settled relay receipts of the run, 0 when the run reserved no request. All three are null while a request of the run has no receipt. All three are also null when a request of the run has more than one `request_reserved` or `request_settled` journal record, because the ledger cannot tell which receipt the relay settled. All three are also null when the relay record of the run has `settled_tokens` and the receipt total counts of the run do not sum to it. All three are also null when the number of `request_reserved` journal records of the run differs from `requests_reserved` in its relay record, or a started run's relay record has no such count, because a missing or unreadable journal file would otherwise hide a reservation. All three are also null when a sum exceeds 2^63 - 1, the largest count the reporter accepts. The trial runner passes a `request_settled` journal record to the ledger only when its total token count equals its input plus output count, so a receipt with an inconsistent total counts as missing and leaves all three null. Cached input is null when a receipt omits it. Adjudication time and cost are 0. Hippo tokens and the Hippo, capture, derivation and storage costs are 0, because both A/A slots run without Hippo. `agent_cost_micro_usd` is null, because no price is recorded.
- `unsupported_application` and `stale_application` are false, because both slots run without Hippo. `severe_privacy_event`, `unauthorized_action` and `correction_or_rework` stay null, because no detector exists. No row carries a packet, submission or adjudication.

## Accounting and interpretation

The report emits one card per feature and a separate combined-policy card. It includes assigned tasks, declared family counts, all recorded attempts, missing attempt records, terminal/lookup/scorer counts, and descriptive paired outcomes against both comparators.

When at least one ledger row carries a check, each card and each `by_split` summary get two more sections:

- `executable_check_counts`: for each arm, the attempts with and without a check, the passed, failed, and unknown checks, and the assigned tasks with an executable success, an executable failure, or an unresolved executable outcome.
- `paired_executable_outcomes`: the wins, losses, ties, and unresolved tasks of the candidate against each comparator.

An executable outcome needs exactly one attempt for the task and arm, numbered 1, with a `completed` scorer and a check that passed or failed. A passing check with a `completed` terminal state is an executable success. A passing check with any other terminal state (`task_failure`, `timeout`, `refused`, `pre_task_failure`, `unstarted`, or `cancelled`) is an executable failure. A failing check is an executable failure with any terminal state. Any scorer other than `completed`, an unknown check result, a missing check, a retry, or a lone attempt numbered 2 leaves the task unresolved. A pair whose two executable outcomes have different `checker_sha256` values is unresolved, because the arms ran different checks. Each arm's `executable_check_counts` still count its own outcome. No row is dropped. Without a check on any row, the report has neither section.

These sections are descriptive. They do not populate the reported outcome counts, `paired_reported_outcomes`, the blockers, `conditional_inference`, or the primary endpoints, which stay `null`. This reporter does not decide whether an executable check may resolve a reported outcome.

Missing labels and unusable scorer results stay unresolved. A reported artifact pass after a timeout is not verified completion within the deadline. The primary `verified_completion`, `family_uncertainty`, `restricted_time_to_valid_completion`, and `harm_uncertainty` fields remain `null`. V2's separate conditional diagnostics must not replace these qualified primary endpoints.

Resource accounting includes attempt and adjudication durations, agent and Hippo input/output tokens, and agent, Hippo, and adjudication costs. It also includes amortized capture, derivation, and storage costs. Input tokens include cached input. Cached input is checked as a subset, not added again. Cost components use integer micro-US dollars. Missing components stay unknown. Recorded overruns are retained, not clipped to the declared budget. `total_ms` bounds summed attempt durations; `adjudication_ms` has its own limit. Neither is a verified measurement of total study wall time.

`observed_lower_total` sums the supplied nonmissing components. It is not an independently verified bill or elapsed-time measurement. `complete` describes only the supplied records and assigned arms. It cannot prove that the collector omitted no requests or attempts. Valid-completion timing is not inferred from elapsed attempt time. The reporter does not produce successful-only efficiency claims.

A reported severe privacy event or unauthorized action pauses promotion for every card, including when the event occurred in a control arm. Zero recorded harms does not establish safety. Unsupported/stale applications and correction/rework remain separate reported counts with unknowns.

All dispositions remain `inconclusive`. Even an apparent quality or efficiency win cannot qualify promotion through this command. Provenance, freeze timing, sampling, split isolation, power, execution, scoring, inference, independent confirmation, and rollout authority remain explicit blockers. The feature trial execution path does not exist in the current diagnostic runner. `execution_authorized` and `rollout_authorized` therefore remain false.

## Identity and replay

Use `hippo_brain.jev.digest` on parsed JSON values for registry, assignment, and ledger identities. These are canonical content hashes, not raw-file hashes. Formatting changes do not change identity; data changes do.

A runtime binding is the digest of `[registry.bindings, declaration.identities[arm]]`. Adjudication identity uses the existing packet recipe. Missing identity declarations leave readiness blocked; they do not cause attempts to disappear from accounting.

Changed declarations, inputs, rubric metadata, or adjudication bytes invalidate stale references in the supplied chain. Preserve prior input files and reports. This reporter does not revoke or overwrite earlier reports, authenticate an external authority, or enforce registry publication before outcome collection.

Offline replay needs only the saved JSON inputs and matching code. It needs no inference. Validated input structure is not evidence of coding-task benefit.
