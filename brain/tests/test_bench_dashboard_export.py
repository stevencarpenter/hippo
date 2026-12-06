import json

from hippo_brain.bench.dashboard_export import export_dashboard
from hippo_brain.bench.results_store import connect, ingest_run

from tests._bench_fixtures import (
    _manifest,
    _model_summary_with_proxy,
    _run_end,
    _write_jsonl,
)


def _seed(tmp_path):
    conn = connect(tmp_path / "bench-results.db")
    ingest_run(
        _write_jsonl(tmp_path / "r.jsonl", [_manifest(), _model_summary_with_proxy(), _run_end()]),
        conn=conn,
    )
    return conn


def test_build_dashboard_html_embeds_data(tmp_path):
    _seed(tmp_path).close()
    out = tmp_path / "dashboard.html"
    assert export_dashboard(out, db_path=tmp_path / "bench-results.db") == out
    html = out.read_text(encoding="utf-8")
    assert html.lower().startswith("<!doctype html")
    assert "<html" in html.lower()
    assert 'id="hippo-bench-data"' in html
    blob = html.split('id="hippo-bench-data">', 1)[1].split("</script>", 1)[0]
    data = json.loads(blob)
    assert {"leaderboard", "history", "nodes"} <= set(data)
    assert data["leaderboard"][0]["model_id"] == "model-a"
    assert "claude-7" in data["nodes"]
    assert data["nodes"]["claude-7"]["retrieval"][0]["model_id"] == "model-a"
