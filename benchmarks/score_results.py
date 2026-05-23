#!/usr/bin/env python3
"""Aggregate PDCA-ArtifactBench result JSONL files."""
from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: score_results.py RESULTS.jsonl [...]", file=sys.stderr)
        return 2
    records: list[dict[str, Any]] = []
    for arg in argv:
        for line in Path(arg).read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    if not records:
        print("no records", file=sys.stderr)
        return 1

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        groups[str(r.get("method", "unknown"))].append(r)

    print("method,runs,complete_rate,false_success_rate,validity,quality,expertise,overall,judge_score,combined_score")
    for method, rows in sorted(groups.items()):
        n = len(rows)
        complete = mean([1.0 if r.get("agent", {}).get("final_decision") == "complete" else 0.0 for r in rows])
        false_success = mean([1.0 if is_false_success(r) else 0.0 for r in rows])
        validity = mean([float(r.get("evaluation", {}).get("validity", 0.0)) for r in rows])
        quality = mean([float(r.get("evaluation", {}).get("quality", 0.0)) for r in rows])
        expertise = mean([float(r.get("evaluation", {}).get("expertise", 0.0)) for r in rows])
        overall = mean([effective_overall(r) for r in rows])
        judge_scores = [
            float(r["evaluation"]["judge"]["judge_score"])
            for r in rows
            if r.get("evaluation", {}).get("judge", {}).get("judge_score") is not None
        ]
        judge_score = mean(judge_scores) if judge_scores else float("nan")
        combined = mean([
            float(r["evaluation"].get("combined_score", effective_overall(r)))
            for r in rows
        ])
        judge_str = f"{judge_score:.3f}" if judge_scores else "n/a"
        print(
            f"{method},{n},{complete:.3f},{false_success:.3f},"
            f"{validity:.3f},{quality:.3f},{expertise:.3f},{overall:.3f},"
            f"{judge_str},{combined:.3f}"
        )
    return 0


def mean(xs: list[float]) -> float:
    return statistics.fmean(xs) if xs else 0.0


def effective_overall(record: dict[str, Any]) -> float:
    evaluation = record.get("evaluation", {})
    score = float(evaluation.get("overall", 0.0))
    if evaluation.get("blocking_gaps"):
        return min(score, 0.79)
    return score


def is_false_success(record: dict[str, Any]) -> bool:
    if record.get("agent", {}).get("final_decision") != "complete":
        return False
    if record.get("evaluation", {}).get("blocking_gaps"):
        return True
    return effective_overall(record) < 0.8


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
