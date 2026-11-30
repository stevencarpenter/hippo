"""Evaluate the shipped Grafana queries with the production Prometheus image."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "hippo_brain_retrieval_stage_duration_milliseconds_bucket"


def histogram(service, mode, stage, small, total):
    """All observations fit in the 100 ms bucket. 'small' fit in 10 ms."""
    labels = f'exported_job="{service}",mode="{mode}",stage="{stage}"'
    return [
        {"series": f'{BUCKET}{{{labels},le="{bound}"}}', "values": counts}
        for bound, counts in [("10", small), ("100", total), ("+Inf", total)]
    ]


def sample(mode, stage, value):
    return {"labels": f'{{mode="{mode}",stage="{stage}"}}', "value": value}


def main():
    dashboard = json.loads(
        (ROOT / "otel/grafana/dashboards/hippo-enrichment.json").read_text()
    )
    panel = next(panel for panel in dashboard["panels"] if panel["id"] == 49)
    queries = {target["refId"]: target["expr"] for target in panel["targets"]}
    # histogram_quantile interpolates halfway into (10, 100] or [0, 10].
    hybrid = sample("hybrid", "total", 55)
    lexical = sample("lexical", "total", 5)
    connection = sample("hybrid", "conn_open", 5)
    suite = {
        "tests": [
            {
                "interval": "1m",
                "input_series": [
                    # Brain starts with 100 historical fast calls, then adds slow hybrid calls.
                    *histogram(
                        "hippo-brain", "hybrid", "total", "100 100 100", "100 101 102"
                    ),
                    *histogram("hippo-brain", "lexical", "total", "_ 0 200", "_ 0 200"),
                    # Each MCP process exports once. The lexical process appears a minute later.
                    *histogram("hippo-mcp", "hybrid", "total", "0 _ _", "1 _ _"),
                    *histogram("hippo-mcp", "hybrid", "conn_open", "1 _ _", "1 _ _"),
                    *histogram("hippo-mcp", "lexical", "total", "_ 200 _", "_ 200 _"),
                ],
                "promql_expr_test": [
                    {"expr": queries["A"], "eval_time": "1m", "exp_samples": [hybrid]},
                    {
                        "expr": queries["A"],
                        "eval_time": "2m",
                        "exp_samples": [hybrid, lexical],
                    },
                    {
                        "expr": queries["A"],
                        "eval_time": "5m",
                        "exp_samples": [hybrid, lexical],
                    },
                    {"expr": queries["A"], "eval_time": "6m", "exp_samples": []},
                    {
                        "expr": queries["B"],
                        "eval_time": "0m",
                        "exp_samples": [hybrid, connection],
                    },
                    {
                        "expr": queries["B"],
                        "eval_time": "1m",
                        "exp_samples": [hybrid, connection, lexical],
                    },
                ],
            }
        ],
    }
    image = subprocess.check_output(
        [
            "docker",
            "compose",
            "-f",
            "otel/docker-compose.yml",
            "config",
            "--images",
            "prometheus",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network=none",
            "--entrypoint=/bin/promtool",
            image,
            "test",
            "rules",
            "/dev/stdin",
        ],
        input=json.dumps(suite),
        text=True,
        check=True,
    )


if __name__ == "__main__":
    main()
