# Reusable evidence contract

HIPO-85 adds an internal, opt-in contract in
`brain/src/hippo_brain/reusable_evidence.py`. It does not change retrieval defaults,
add an MCP tool, write a database, or execute captured text.

## Trust boundary

A trusted caller supplies source identities, access state, study exclusions and
current dependency fingerprints. Retrieved text cannot set these fields. This
module checks their consistency; it cannot authenticate their origin. A caller
must not deserialize arbitrary model output into trusted policy metadata.

`SourceIdentity.ref` accepts existing evidence-packet citations and the explicit
checkpoint application's `checkpoint-<sha256>` references. A checkpoint reference
must match both its snapshot and content hash. It resolves through the opt-in
`resume_investigation` tool, not the SQL evidence inspector. The
snapshot and content hashes disambiguate mutable rows and captures. Availability
time is distinct from occurrence time. `recorded_at_ms` preserves a citation's
source-family timestamp without turning it into an event timestamp. `container_id`
and `container_index` preserve a session and segment, not a native event or event
order. Native event identity, role and ordering remain absent when capture did not
preserve them. A role label does not prove human authorship or approval.

An `EvidenceItem` distinguishes a goal, action, observation, interpretation,
correction or artifact. An episode identifier alone does not prove membership.
`episode_basis` and each link's `basis` preserve observed versus inferred links.
Time proximity does not create a link. An unsuccessful diagnostic is an action
or observation, not automatic evidence against its target hypothesis.

The caller must use the existing source-eligibility policy before constructing
records. The contract additionally rejects probe and evaluation sources, unknown
source classifications, unauthorized projects and missing availability checks.
It does not replace database-level filtering, capture redaction or access control.

## Immutable history and lineage

Records are immutable values. A change produces a new record and content hash.
A `revises` link preserves the earlier record but disqualifies proposals that
still depend on it. The replacement and its descendants can retain that record
as history through the `revises` edge. A second dependency path to the old record
still prevents reuse. A `retracts` link invalidates the target and its descendants.
The caller must supply relevant revisions and retractions; an omitted record
cannot be discovered by this pure function.

`derived_from`, `copied_from` and `revises` form the derivation graph. Cycles,
missing ancestors and impossible derivation order cause abstention. All linked
records undergo source and temporal checks, including links outside derivation.
Contradictions remain visible and require rechecking; the module does not choose
a winner. Inferred relationships also require rechecking.

`origin_count` counts distinct declared lineage roots, not independent witnesses
or true claims. Copies with declared ancestry share their root. Undeclared copies
and identity changes across snapshots cannot be resolved automatically. A matching
hash proves byte identity, not factual validity.

## Reuse response

A `ReuseProposal` names evidence, proposed next use, dependency preconditions,
recheck instructions and unresolved questions. Fingerprints contain SHA-256
identities, not environment values or credentials. `assess_reuse` returns:

- `candidate`: all declared checks matched. Factual validity is still
  `not_established`, and authority remains `data_only`.
- `recheck_required`: the complete packet is available, but applicability,
  completeness, contradictions, relationships or unresolved questions need work.
- `abstained`: no evidence text, proposed action, source key or partial condition
  is returned. The reason identifies the failed contract check.

Each candidate includes its evidence closure, preconditions, source identities,
content hashes, cutoff, check identity and check time. A changed or missing
fingerprint requires rechecking. Matching a partial fingerprint does not prove
that all relevant dependencies were captured.

Bounds are defined in the module. UTF-8 byte limits apply before redaction to
prevent oversized input, and again to the redacted text. Redaction can lengthen
text, and stored text must pass the same limit when it is reloaded. A source
reference must be canonical: a padded row number such as `shell-01` is rejected.
Project and exclusion arguments must be sets. The response budget covers compact sorted JSON of the
complete response. A transport must account separately for its own wrapper and
serialization overhead. An oversized packet produces abstention, not truncated
preconditions or evidence.

## Artifacts, privacy and studies

An artifact uses an opaque locator, content identity, project, private access
policy and retention deadline. Its access key encodes the identity fields as a
canonical JSON array, so delimiters inside fields cannot create collisions.
This module never opens the locator. A trusted
caller must resolve availability and verify bytes separately. Missing, deleted,
unauthorized or expired artifacts prevent disclosure. Small diagnostic text uses
the same bounded redaction path as other item text; arbitrary output is not copied.

Text fields use Hippo's built-in redaction. Identifiers cannot contain values
changed by redaction. These rules are not a guarantee that every secret pattern
is recognized. Callers must also enforce source access and approved export policy.

Study policy must exclude task inputs, labels, outcomes, sibling runs and held-out
family descendants. `excluded_source_keys` carries that externally established
set. Traversing all declared ancestors prevents a permitted summary from hiding
an excluded source. Every item creation and source availability time must be at
or before the cutoff. A later summary of earlier events is not pre-task evidence.
The contract cannot detect omitted or falsely asserted ancestry.

## Conservative citation projection

`reusable_evidence_projection.project_packet` adapts an existing `EvidencePacket`.
It verifies the row/reference/table identity and agent harness, then preserves a
redacted excerpt and its capture metadata. The content hash covers the projected
capture fields, not the original transcript or complete source row. Ranking scores
and source paths do not change that identity and are not retained in the item.

The caller must supply trusted snapshot, project and availability metadata. Source
classification defaults to `unknown`, which prevents reuse. Even when the caller
establishes a historical source, the projection requires rechecking. A citation
excerpt cannot establish complete capture, episode membership, copy ancestry,
applicability or artifact availability. Its observation concerns the captured
excerpt only, not the truth of its claims or the outcome of a displayed command.

Projection time remains the item's creation time. The adapter does not backdate a
new projection to its source timestamp. Equal timestamps do not create episode
links. The adapter reads no database, transcript or source path and performs no
inference. A source-path reference never becomes a verified artifact.

## Optional Pi capture context

`[pi].capture_context` defaults to `false`. When enabled, Pi ingestion stores an
optional `agentic_sessions.capture_context_json` envelope. The envelope records
native identifiers, parent references, roles, content-block positions and physical
source-line order. It retains existing bounded text excerpts and tool summaries.
It does not extend user-text limits or retain additional assistant excerpts beyond
the existing summary limit. Tool-result bodies and thinking content remain omitted.
A reported tool-error flag is not verified execution or correction application.
The envelope limit does not bound transcript-read or parsing work.

The envelope identifies the source-file bytes and each recorded line without its
line terminator. These hashes do not authenticate the source. Missing metadata,
unsupported records, redaction, truncation and budget omissions remain explicit.
A source line that is invalid JSON or repeats a JSON key is omitted from the
envelope. Each envelope of that source records the `invalid_or_duplicate_json`
gap, and the segment that held the line counts it in `omitted_events`. The poller
logs the line number without its content. Legacy parsing remains unchanged.
Other capture errors propagate to the existing poller.
All envelopes remain partial. Native `user` role does not prove human authorship;
quoted text, notifications and synthetic wrappers must not become instructions.

The option does not enable retrieval or trigger backfill. A later ingestion replaces
the optional context for that segment. If the option is disabled, that ingestion
clears the context field. Existing transcript retention and database access still
apply. This is not an immutable transcript archive or a new access-control boundary.

`native_context.project_pi_context` projects a supplied captured envelope through
`EvidenceItem` and `SourceIdentity`. The caller must enforce source eligibility,
probe exclusion, project access and release policy before disclosure. The caller
must supply the current row-content hash and trusted snapshot/purpose metadata.
The stored envelope binds the row reference and a digest of the harness, session
and segment identity. The writer updates that binding in the segment transaction.
A mismatched binding withholds all context. Binding hashes detect inconsistent
inputs; they do not authenticate a source or a caller.
The adapter does not read a database, transcript, filesystem path or model.
Legacy rows without native context abstain; citation excerpts cannot supply it.

Projection preserves native parent references without asserting conversational
ancestry or semantic correction links. It emits observations, not correction
classifications, revised instructions, verified outcomes or permission. Source
purpose defaults to `unknown`; evaluation-purpose items remain excluded by
`assess_reuse`. An oversized result withholds the complete packet. The writer
can store more events than one response can hold. `event_offset` and
`event_limit` select a contiguous window of events in source-line order, and
`event_window` reports the offset, count and total. A window is returned complete
or withheld; an event is never clipped. A withheld response reports the event
total without content, so a caller can request a smaller window. One event can
exceed the budget alone, for example several long non-ASCII text blocks. A window
of that single event abstains with `event_exceeds_response_budget`, and no
window can return it. A session identity outside the evidence identifier grammar
abstains. No MCP tool,
training export, automatic reminder or live memory rewrite is enabled by this
producer and projection increment.

## Private development bundles

`bench.reusable_evidence_bundle` stores bounded redacted items and artifact
references outside Git and live-data directories. It reuses the existing atomic
artifact writer rather than adding a store or index. Each bundle has an explicit
creation time, retention deadline and private-development purpose. A content-derived
filename identifies its canonical bytes. Publication never replaces an existing
bundle. A correction creates a new bundle and preserves the previous one.

Loading requires an owner-private regular file, matching identity, supported
schema, canonical redacted content and an active retention interval. It rejects
symlinks, oversized files and currently revoked sources. The caller supplies the
revocation set from trusted storage. Expired files remain on disk for explicit
owner deletion; expiry prevents reads, not physical erasure. The module does not
watch live deletion events or claim to implement production retention.

A bundle hash proves integrity, not authenticity. Loading local development data
is not a retrieval authorization. Before disclosure, the caller must still use
`assess_reuse` with current source/artifact states, project scope, study exclusions
and dependency checks. No bundle is automatically enriched, indexed or exposed
through an API. The filesystem helpers assume a trusted local owner; they are not
a sandbox against another process running as that owner.

## Explicit checkpoint consumer

The opt-in checkpoint application uses this contract for agent-submitted findings.
Its operator configures project roots and the purpose of new submissions. The
application supplies source identity from validated immutable record bytes, not
from report prose. It does not infer the classification of legacy captures.
Reports remain interpretations. File fingerprints are separate server observations;
matching bytes never promote a reported diagnostic to verified execution evidence.
Declared artifact files receive `ArtifactReference` identities only when an original
fingerprint was observed. Resume reports current identity checks separately; it does
not return or archive artifact contents. A later file cannot fill an unknown original
identity. Existing records keep their original bytes, references and response fields.
See the [MCP checkpoint reference](mcp-reference.md#explicit-investigation-checkpoints)
for storage, discovery, recheck policy and the remaining empirical gates.

This consumer does not load private development bundles. Each saved checkpoint is
a separate submission. Optional implementation reports can declare copy/derivation
links, but they do not authenticate those links or establish complete lineage.
Saving again does not revise or retract earlier records. Those limits must remain
visible when considering sources for a prospective study.

## Declared procedure file conditions

The opt-in procedure binder uses `Precondition` and `assess_reuse` for caller-declared
file expectations. The server reads named files through the checkpoint reader and
supplies their observed fingerprints. It does not infer expected identities from
current bytes or treat caller expectations as authenticated historical facts.

A changed or uncheckable declared identity withholds the complete bound argv sequence.
A matching declared subset permits binding as data, even when overall evidence still
needs rechecking. Missing conditions remain unchecked. These comparisons do not prove
compatibility, complete prerequisites, execution permission, or task benefit.
See the [procedure reference](mcp-reference.md#declared-file-prerequisites) for the
input contract and limits. Checkpoint storage and record semantics are unchanged.

## Implementation analogue consumer

The independent, default-off analogue tool accepts exact source/path grants and a
separate owner-managed disclosure profile. It does not derive authorization from
project filters or report prose. The profile trusts the configured client/provider
route; it cannot enforce downstream forwarding. This boundary applies only to the
new tool, not existing retrieval interfaces.

Structured implementation sections are submitted interpretations. A bounded task-term
index searches only admitted reports with admitted declared ancestry. Current Python
definition observations remain separate from historical rationale, reported revisions
and reported tests. The no-symlink checkpoint reader supplies file bytes and digests;
syntax presence and byte equality do not establish runtime bindings or correctness.

The consumer projects declared ancestry into `EvidenceItem` and `EvidenceLink`, then
uses `Precondition` and `assess_reuse` for declared file identities and complete evidence
packets. Missing or excluded declared ancestors withhold derived results. Unknown
copying and unlisted dependencies remain unknown. No Git revision, empirical benefit,
source-authorship guarantee or execution permission is inferred. See the
[analogue reference](implementation-analogues.md) for configuration and bounds.

## Verification scope

`brain/tests/test_reusable_evidence.py` checks contract behavior, redaction,
immutability, invalidation, source boundaries, lineage, time cutoffs and whole-item
budgeting with authored fixtures. These checks do not establish useful retrieval,
agent compliance with returned text, improved task completion or production
isolation. HIPO-84 and HIPO-86 own the empirical measurement prerequisites.
