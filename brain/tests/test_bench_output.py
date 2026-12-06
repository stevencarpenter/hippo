import json

from hippo_brain.bench.output import (
    RunManifestRecord,
    RunWriter,
)


def test_writer_overwrites_existing_run_file(tmp_path):
    out = tmp_path / "run.jsonl"
    out.write_text('{"record_type":"old"}\n')

    writer = RunWriter(out)
    writer.write_manifest(
        RunManifestRecord(
            run_id="r",
            started_at_iso="t",
            finished_at_iso=None,
            bench_version="0.1.0",
            host={},
            preflight_checks=[],
            corpus_version="v",
            corpus_content_hash="h",
            candidate_models=[],
            gate_thresholds={},
            self_consistency_spec={},
        )
    )
    writer.close()

    lines = out.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["record_type"] == "run_manifest"
    assert json.loads(lines[0])["run_id"] == "r"
