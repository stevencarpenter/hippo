# Implementation analogue candidates

`find_implementation_analogues` is an independent, default-off MCP tool. It searches
explicitly admitted implementation reports in the investigation checkpoint store.
It makes no inference requests, imports no inspected code, and executes no commands.
It does not search arbitrary repositories or the main knowledge database.

## Owner-controlled disclosure

The owner must grant both source access and disclosure to the configured client and
its downstream providers. The tool trusts an owner-controlled server launch profile.
It does not authenticate the client, verify its current provider, or prevent forwarding.
Caller-supplied provider names and approval text cannot establish either grant.

Only attach this server instance to clients and provider routes approved for its
sources. A client that changes providers can violate this policy without Hippo
observing the change. Use a separate server configuration for a different disclosure
policy. Configuration files and the server process must remain owner-controlled.
This boundary applies to the new analogue tool, not other retrieval, checkpoint,
filesystem or client tools.

The profile names exact checkpoint references and exact relative paths. Project
labels, roots, `source_class`, hashes and submitted approval statements are not grants.
All declared checkpoint ancestors must also be admitted in the selected scope.
Every code-map path in that closure must have a path grant. These are literal paths,
not recursive prefixes or glob patterns. No new checkpoint is admitted automatically.

Release grants cover three groups: `implementation_report`, `current_references`,
and `evidence_limits`. The initial interface requires all three groups to release a
complete packet. A partial grant returns content-free abstention; it does not remove
warnings or return claims without their evidence. The profile has no raw-file-content
release option. Submitted prose can itself contain code or sensitive information,
so the owner must review the records. Redaction does not supply disclosure permission
or guarantee that every secret pattern is recognized.

Startup configuration changes require a server restart. The service rechecks its
owner-supplied policy before source reads, code observations and response delivery.
Trusted in-process policy replacement is also checked. This is not a configuration
file watcher, a continuous filesystem guarantee, or retroactive control over data
already delivered. Same-UID actors can modify process state or files.

This disabled example is illustrative, not approval for any source or recipient:

```toml
[analogues]
enabled = false

[analogues.projects]
shared = "/absolute/path/to/repository"

[analogues.profile]
name = "owner-reviewed-profile"
client = "owner-reviewed-client"
providers = ["owner-approved-provider"]
release_fields = ["implementation_report", "current_references", "evidence_limits"]

[[analogues.profile.scopes.approved.sources]]
project = "shared"
# Placeholder only. Replace it with an explicitly reviewed checkpoint reference.
refs = ["checkpoint-0000000000000000000000000000000000000000000000000000000000000000"]
paths = ["src/guard.py", "requirements.txt", "tests/test_guard.py"]
```

The store remains `<storage.data_dir>/investigations`. Analogue discovery does not
inherit the enablement, roots or grants of investigations or procedures. Each scope
admits at most 32 distinct checkpoint references. A profile has at most eight scopes,
eight provider labels and 128,000 canonical JSON bytes. A source entry permits at most
64 exact paths. Missing profiles, release groups or scope grants prevent disclosure.
Source names in the configuration need matching entries in `analogues.projects`.

## Structured historical reports

`save_investigation` accepts an optional `implementation` section. Investigation
saving must be separately enabled. Creating a report does not grant analogue access.
The section contains:

- `problem`, `invariants`, `failure_conditions` and `assumptions` (`dimension`, `value`).
- `symbols` (`path`, `qualified_name`, optional `reported_revision`), `dependencies`,
  `tests`, and `reported_test_results`.
- `rejected_alternatives` (`alternative`, `reason`) and proposed `adaptations`.
- `lineage` entries with a checkpoint `ref` and `derived_from` or `copied_from` relation.

Symbol and test paths must name code-map entries marked `code`. Symbol names use
dot-separated Python identifiers, excluding keywords. Dependencies must name
code-map entries. Duplicate symbol references, assumption dimensions, paths or
lineage references are rejected. Missing lists mean not reported, not that no
constraints, tests, alternatives or adaptations exist. Lineage is declared, not
authenticated or complete. Unknown copying remains unknown.

For example, this section can accompany a checkpoint whose code map declares
`src/guard.py`, `requirements.txt` and `tests/test_guard.py`:

```json
{
  "problem": "Prevent duplicate work for the same key",
  "invariants": ["One owner per key"],
  "failure_conditions": ["Concurrent callers can race without coordination"],
  "assumptions": [{"dimension": "concurrency", "value": "single-threaded"}],
  "symbols": [{"path": "src/guard.py", "qualified_name": "Guard.run", "reported_revision": null}],
  "dependencies": ["requirements.txt"],
  "tests": ["tests/test_guard.py"],
  "reported_test_results": [],
  "rejected_alternatives": [{"alternative": "A global lock", "reason": "Unrelated keys should proceed"}],
  "adaptations": ["Review coordination under concurrent callers"],
  "lineage": []
}
```

The producer redacts, validates and saves the section within the existing immutable
checkpoint envelope and byte limits. Such records use format 3. Ordinary submissions
still use format 2. Existing format 1 and 2 records retain their bytes, references and
resume fields. Old prose is not silently converted into an implementation report.
Only declared derivation/copy links are added; saving again does not revise or retract
an earlier record. The existing checkpoint tools retain their own access policy.

## Task-driven lookup

Arguments are `scope`, nonempty `query`, optional `constraints`, and `limit` (1 to 3,
default 1). The caller selects an approved scope set, not a known source project.
A scope can contain several projects. `constraints` maps up to eight assumption
names to requested values. Query and constraint values are bounded to 800 characters.

```json
{
  "scope": "approved",
  "query": "Prevent duplicate work for the same key",
  "constraints": {"concurrency": "concurrent", "security": "untrusted-input"},
  "limit": 1
}
```

The tool opens only the enumerated records. It validates their content-addressed
identities, private permissions, source class, project-root identity and retention.
It excludes evaluation records and records with unusable declared ancestry. It does
not open unadmitted ancestor references. Malformed, missing or excluded records do
not enter the field index. No database scan, inferred project, wider search, embedding
or reranker supplies a fallback.

Ranking counts task-term overlap across the reported problem, invariants, failure
conditions, assumptions, adaptations and rejected alternatives. A small generic-word
set is ignored. Ties use the checkpoint reference. Symbols, project names, paths and
success summaries are not ranking fields. Matched-field citations identify the
retrieval signal, not entailment, invariant equivalence or correctness.

`historical_report` preserves submitted rationale. `assumption_comparison` reports
exact text equality, unequal declared values, or an unreported dimension. Equality
is not compatibility; different text can also describe equivalent constraints.
Adaptations remain reported proposals. The tool does not invent necessary adaptations
when none were reported. Every result keeps `transferability: not_established`,
`correctness_verified: false`, `execution_verified: false`, and
`execution_authorized: false`.

## Current file and definition observations

The server reads only admitted code-map paths through the bounded, no-symlink
checkpoint reader. A regular file can supply a current byte digest within its
2,000,000-byte read limit. Missing, inaccessible, nonregular, oversized or read-unstable
files remain uncheckable. Per-file observations are not an atomic repository snapshot
or continuous pathname identity protection.

For Python files, the server parses at most 64,000 bytes and accepts at most 20,000
AST nodes. It finds exact dotted definition names for functions, async functions and
classes, including syntactic nesting. It does not import modules, resolve aliases or
verify runtime bindings. A definition inside an unexecuted conditional still exists
in syntax. Multiple definitions at the same qualified name remain ambiguous.

`current_references` distinguishes present syntax, absent definitions, ambiguous
names, unavailable source, unsupported language, and parse failure or budget refusal.
It includes observed line ranges, file digests and observation times where available.
A renamed definition is not guessed from another name or similar bytes. Unsupported
languages retain reported references without a current-definition claim.

`git_commit` remains null. A reported revision is separate historical prose, not a
resolved repository commit. The checkpoint's `.git/HEAD` byte hash is not a commit ID.
Neither equal file hashes nor definition presence proves historical identity, a
rationale-to-code relationship, dependency compatibility, passing tests or target
correctness. Structurally similar but incorrect code can still be retrieved.

Declared file expectations from the root and its ancestry feed `Precondition` and
`assess_reuse`. At most 16 such conditions fit a candidate's dependency budget.
Each `declared_file_checks` entry maps its bounded `condition_name` to the source
reference, project and literal path, including declared ancestors. Condition names
are hashes of the reference/path pair, not path syntax or authenticity claims.
Changed or unknown identities require recheck. A later file cannot create a missing
original identity. Undeclared dependencies remain unchecked. All findings remain
reports and reuse validity remains unestablished.

## Complete responses and verification

`no_analogue` means no eligible match within the admitted scope and these bounds,
not global absence. Detected policy changes, canonical-root retargeting, or changes
on the final descriptor-relative record reads withhold the response. Unexpected I/O and validation errors return sanitized tool
errors without source paths, parser diagnostics or rejected field values.

The core result limit is 18,000 UTF-8 bytes. The MCP argument limit is 12,000 bytes;
the complete text-plus-structured response limit is 54,000 bytes. A response that
cannot retain its complete claims, lineage, caveats and conditions abstains instead
of trimming evidence. Requesting fewer results can reduce response size.

Authored fixtures check delivery, refusal, provenance boundaries and current syntax
observations. They do not establish semantic retrieval quality, complete lineage,
provider-routing enforcement, task benefit, or promotion. HIPO-89 still requires
broader implementation/revision grounding, frozen equal-access comparisons, held-out
problem families and implementation lineages, independent outcome/cost/harm measures,
real-agent mechanism evidence, and HIPO-54/HIPO-55/HIPO-86 acceptance. The feature
remains off by default; passing software checks does not authorize real-source use.
