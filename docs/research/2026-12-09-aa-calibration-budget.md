# Development calibration request budget

HIPO-84 has approval for a separately versioned development calibration: at most
18 model runs, 60 minutes, and 2,000,000 total input/output tokens. Cached input
counts toward that total. The approval permits no additional API or credit
purchases and no manual-adjudication hours. It does not renew older reservations,
remove the v2 human-review gates, or authorize acceptance testing or rollout.

`agent_benefit_budget.py` provides request reservation and accounting for the
existing benchmark runner. **It is not yet connected to an inference transport.**
Passing its unit tests does not qualify a model thread, enforce an external
provider's limits, establish isolation, or authorize cohort execution.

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
Every inference route, retry, compaction and background request must be controlled
before this policy can enforce a study ceiling. A counter checked after a response
is not a substitute for that transport boundary.
