# Frozen task-artifact checks

The packet CLI can check one release-version metadata invariant without reviewer votes. It reads frozen candidate files, not the baseline checkout. It runs the trusted `hippo_brain.release_version.check_release_version` function. Candidate Python, shell scripts, build hooks and release commands do not run.

This is an offline diagnostic for HIPO-53. It is not a general task scorer, a release operation or a feature-benefit decision.

## Covered invariant

The `release-version-v1` check requires a declared stable tag, such as `v1.2.3`, to match:

- `workspace.package.version` in `Cargo.toml` and `project.version` in `brain/pyproject.toml`.
- Exactly one entry for each of `hippo-core` and `hippo-daemon` in `Cargo.lock`.
- Exactly one entry for `hippo-brain` in `brain/uv.lock`.

Other package versions need not match the target. Other file changes and rubric items are not assessed. A pass does not establish a successful build, valid dependency resolution, publication, deployment or overall task completion.

The standalone release checker uses the same implementation. It still requires only Python's standard library. The release workflow and `mise` command do not import the brain application.

## Freeze the check and candidate evidence

Use the existing packet preparation workflow. Keep the packet, input files and arm key in private directories outside Git and the live Hippo store.

1. Obtain the installed checker identity:

   ```sh
   umask 077
   uv run --project brain python -m hippo_brain.bench.agent_benefit_packets checker-identity
   ```

2. Add an explicit check to the frozen rubric. Replace the placeholder with the returned fingerprint. The example target is a fixture value, not a requested release:

   ```json
   {
     "version": "v2",
     "items": [{"id": "versions", "check": "release-version-v1"}],
     "artifact_check": {
       "kind": "release-version-v1",
       "item_id": "versions",
       "tag": "v1.2.3",
       "checker_hash": "<fingerprint>"
     }
   }
   ```

3. Supply every final candidate file through the preparation specification's `inputs` and `expected_hashes`. For each original arm name, use `candidate/<arm>/Cargo.toml`, `candidate/<arm>/brain/pyproject.toml`, `candidate/<arm>/Cargo.lock` and `candidate/<arm>/brain/uv.lock`. Preparation maps the original names to blinded submissions `A` and `B`. Preserve the full task input, baseline source and other required evidence.

Do not substitute baseline files for missing final files. The checker does not use the other submission as a fallback. Source assertions still concern baseline source; they must not pretend to describe a candidate repair.

The target, criterion and checker fingerprint are packet-bound. A hash does not establish that the operator froze them before outcomes. A caller must still establish that timing and the task's intended meaning.

## Check and verify

For an existing private packet:

```sh
umask 077
uv run --project brain python -m hippo_brain.bench.agent_benefit_packets \
  check-artifact /private/path/to/packet --submission A > /private/path/to/receipt.json
uv run --project brain python -m hippo_brain.bench.agent_benefit_packets \
  verify-artifact /private/path/to/packet --receipt /private/path/to/receipt.json
```

Store the receipt outside the packet directory. Extra files would invalidate the packet audit. Receipt files must be private, bounded regular files, not symlinks.

Both commands return the versioned JSON receipt. Their exit codes are:

- `0`: the declared metadata invariant passed.
- `1`: the supplied metadata failed the invariant, including malformed metadata.
- `2`: evidence is unscorable, the checker failed, or the inputs are invalid.

The receipt binds the packet, rubric, submission, criterion, target, candidate file hashes, observed checker identity and control-set identity. Verification rechecks the evidence and reruns the check. A matching receipt hash alone is insufficient. Changed evidence, a changed target, another submission, changed checker identity or a fabricated result invalidates reuse.

## Controls and failures

The adapter runs authored positive and negative controls before assessing complete candidate evidence. They cover consistent metadata, another target version, stale target fields, missing and duplicate package entries, and malformed metadata. Both positive and negative controls must exist. An always-pass replacement fails the negative controls.

These controls test the declared metadata invariant. They are not an independently adjudicated cross-task qualification corpus or a held-out feature-impact assessment.

Missing or redacted candidate evidence is unscorable. Declared packet evidence gaps also prevent a pass. Known invalid candidate metadata fails the invariant. A control failure or unexpected checker failure remains `checker_error`, not a task-failure judgment. The artifact commands do not return candidate values or exception text.

For declared release checks, a separate metadata-audit mode permits invalid UTF-8 only in the fixed candidate manifest and lockfile paths. It records those files as unsuitable for text adjudication. The artifact checker rejects their original bytes as malformed metadata. The ordinary text audit remains unchanged.

Replacement decoding serves only the privacy scan, never hashing or metadata parsing. Detected secrets or arm/path markers still block assessment. Invalid encoding in task text, answers or other input paths also blocks assessment.

The adapter reads selected files through non-symlink descriptors and checks their saved hashes and sizes. It checks fixed copies in a private temporary directory. The selected-file and manifest limits are `MAX_FILE_BYTES` and `MAX_MANIFEST_BYTES` in `agent_benefit_artifacts.py`. These limits do not bound the complete legacy packet audit's time or memory.

## Qualification and compatibility

Every receipt has `verified_completion: null` and `acceptance_qualified: false`. The check supplies no terminal-run binding, deadline proof, complete resource accounting, runtime isolation qualification or human-review provenance. File permissions and hashes do not protect against another process with the same OS identity. Recorded source, parser and interpreter identities are not a complete dependency or execution attestation.

The receipt version is `task-artifact-check-v1`, not `task-adjudication-v2`. The legacy adjudicator rejects an `artifact_check` field or an item with `check: release-version-v1`. Removing the declaration while retaining that item cannot enable reviewer-only scoring. Reviewer agreement cannot bypass the new check. Ordinary legacy rubrics and receipts keep their existing semantics.

The feature ledger does not consume this receipt as a primary completion outcome. A ledger row's optional `check` field records a checker exit code for descriptive executable-check sections only. It does not populate reported outcomes or primary endpoints. See [feature-study reporting](feature-study-reporting.md). Do not convert a metadata pass into a v2 reviewer adjudication or a verified-completion claim. Other material criteria, disagreements and HIPO-86 qualification gates remain unresolved. No model trial, live enablement or release operation follows automatically.
