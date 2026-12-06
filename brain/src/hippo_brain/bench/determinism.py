from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MRR_BUDGET = 0.02
DEFAULT_HIT_AT_1_BUDGET = 0.02

_BUDGET_EPSILON = 1e-9

DEFAULT_MODE = "hybrid"


@dataclass
class ModelMetrics:
    """Per-(run, model) extracted scores from one JSONL row."""

    run_path: Path
    model_id: str
    mrr: float | None
    hit_at_1: float | None


@dataclass
class ModelDelta:
    """A missing metric in any compared run makes passes() return False."""

    model_id: str
    n_runs: int
    mrr_values: list[float]
    hit_at_1_values: list[float]
    mrr_delta: float
    hit_at_1_delta: float
    missing_metric: str | None = None

    def passes(self, mrr_budget: float, hit_at_1_budget: float) -> bool:
        if self.missing_metric is not None:
            return False
        return (
            self.mrr_delta <= mrr_budget + _BUDGET_EPSILON
            and self.hit_at_1_delta <= hit_at_1_budget + _BUDGET_EPSILON
        )


@dataclass
class DeterminismReport:
    """Comparison verdict across N JSONL run files."""

    runs: list[Path]
    deltas: list[ModelDelta] = field(default_factory=list)
    mrr_budget: float = DEFAULT_MRR_BUDGET
    hit_at_1_budget: float = DEFAULT_HIT_AT_1_BUDGET
    mode: str = DEFAULT_MODE

    def passes(self) -> bool:
        if not self.deltas:
            return False
        return all(d.passes(self.mrr_budget, self.hit_at_1_budget) for d in self.deltas)

    def render(self) -> str:
        lines = [
            "# BT-29 determinism report",
            "",
            f"Runs compared: {len(self.runs)}",
            f"Mode: {self.mode}",
            f"Budget: MRR delta ≤ {self.mrr_budget}, Hit@1 delta ≤ {self.hit_at_1_budget}",
            "",
            "| model | n_runs | mrr range | mrr delta | hit@1 range | hit@1 delta | verdict |",
            "|---|---|---|---|---|---|---|",
        ]
        for d in self.deltas:
            mrr_range = (
                f"{min(d.mrr_values):.4f}–{max(d.mrr_values):.4f}" if d.mrr_values else "n/a"
            )
            hit_range = (
                f"{min(d.hit_at_1_values):.4f}–{max(d.hit_at_1_values):.4f}"
                if d.hit_at_1_values
                else "n/a"
            )
            if d.missing_metric is not None:
                verdict = f"FAIL (missing: {d.missing_metric})"
            elif d.passes(self.mrr_budget, self.hit_at_1_budget):
                verdict = "PASS"
            else:
                verdict = "FAIL"
            lines.append(
                f"| {d.model_id} | {d.n_runs} | {mrr_range} | {d.mrr_delta:.4f} | "
                f"{hit_range} | {d.hit_at_1_delta:.4f} | {verdict} |"
            )
        lines.append("")
        lines.append(f"**Overall: {'PASS' if self.passes() else 'FAIL'}**")
        return "\n".join(lines)


def _extract_metrics(jsonl_path: Path, mode: str = DEFAULT_MODE) -> list[ModelMetrics]:
    out: list[ModelMetrics] = []
    with jsonl_path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("record_type") != "model_summary":
                continue
            model_dict = rec.get("model") or {}
            model_id = model_dict.get("id") or model_dict.get("model_id") or "unknown"
            mode_metrics = ((rec.get("downstream_proxy") or {}).get("modes") or {}).get(mode) or {}
            out.append(
                ModelMetrics(
                    run_path=jsonl_path,
                    model_id=model_id,
                    mrr=mode_metrics.get("mrr"),
                    hit_at_1=mode_metrics.get("hit_at_1"),
                )
            )
    return out


def compare_runs(
    jsonl_paths: list[Path],
    mrr_budget: float = DEFAULT_MRR_BUDGET,
    hit_at_1_budget: float = DEFAULT_HIT_AT_1_BUDGET,
    mode: str = DEFAULT_MODE,
) -> DeterminismReport:
    """Compare model summaries for models with at least two observations.

    A missing MRR or Hit@1 observation fails the comparison for that model.
    """
    if len(jsonl_paths) < 2:
        raise ValueError(f"compare_runs needs >= 2 JSONL files, got {len(jsonl_paths)}")

    by_model: dict[str, list[ModelMetrics]] = {}
    for path in jsonl_paths:
        for m in _extract_metrics(path, mode=mode):
            by_model.setdefault(m.model_id, []).append(m)

    deltas: list[ModelDelta] = []
    for model_id, metrics in sorted(by_model.items()):
        if len(metrics) < 2:
            continue
        mrrs = [m.mrr for m in metrics if m.mrr is not None]
        hits = [m.hit_at_1 for m in metrics if m.hit_at_1 is not None]

        missing_parts: list[str] = []
        if len(mrrs) != len(metrics):
            missing_parts.append(f"mrr in {len(metrics) - len(mrrs)} of {len(metrics)} runs")
        if len(hits) != len(metrics):
            missing_parts.append(f"hit_at_1 in {len(metrics) - len(hits)} of {len(metrics)} runs")
        missing_metric = "; ".join(missing_parts) if missing_parts else None

        mrr_delta = (max(mrrs) - min(mrrs)) if len(mrrs) >= 2 else 0.0
        hit_delta = (max(hits) - min(hits)) if len(hits) >= 2 else 0.0
        deltas.append(
            ModelDelta(
                model_id=model_id,
                n_runs=len(metrics),
                mrr_values=mrrs,
                hit_at_1_values=hits,
                mrr_delta=mrr_delta,
                hit_at_1_delta=hit_delta,
                missing_metric=missing_metric,
            )
        )

    return DeterminismReport(
        runs=jsonl_paths,
        deltas=deltas,
        mrr_budget=mrr_budget,
        hit_at_1_budget=hit_at_1_budget,
        mode=mode,
    )
