#!/usr/bin/env python3
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parents[2]
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

TASK_DIR = Path(__file__).resolve().parent

_RUBRIC = [
    {"name": "insight_depth", "description": "Discovers non-obvious patterns beyond simple aggregation of the sales data"},
    {"name": "recommendation_quality", "description": "Recommendation is specific, actionable, and directly tied to the data findings"},
    {"name": "analytical_rigor", "description": "Outlier analysis is well-reasoned, correctly attributed, and quantified"},
    {"name": "executive_clarity", "description": "Report is business-ready: clear structure, correct interpretation, no unnecessary jargon"},
]


def main() -> int:
    ws = Path(sys.argv[1])
    summary = ws / "sales_summary.csv"
    report = ws / "sales_report.md"
    gaps = []
    rows = []
    if summary.exists():
        try:
            with summary.open(newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        except Exception as e:
            gaps.append(f"sales_summary.csv does not parse: {e}")
    else:
        gaps.append("missing sales_summary.csv")
    text = report.read_text(encoding="utf-8", errors="replace") if report.exists() else ""
    low = text.lower()

    required_cols = {"region", "revenue", "units"}
    cols = set(rows[0].keys()) if rows else set()
    cols_ok = required_cols.issubset({c.lower() for c in cols})
    region_count = len({r.get("region", r.get("Region", "")) for r in rows}) if rows else 0
    strongest = "east" in low
    outlier = "outlier" in low and ("east" in low or "7600" in low or "40" in low)
    recommendation = any(k in low for k in ["recommend", "next action", "should"])
    table = "|" in text or len(rows) >= 4
    trend = any(k in low for k in ["trend", "strongest", "growth", "performance"])

    if not report.exists():
        gaps.append("missing sales_report.md")
    if not cols_ok:
        gaps.append("summary missing required columns")
    if region_count < 4:
        gaps.append("summary missing regions")
    if not strongest:
        gaps.append("strongest region not identified as East")
    if not outlier:
        gaps.append("East/Product B outlier not explained")
    if not recommendation:
        gaps.append("actionable recommendation missing")

    validity = avg([summary.exists(), report.exists(), cols_ok])
    quality = avg([min(region_count / 4, 1), table, len(text) > 500])
    expertise = avg([strongest, outlier, recommendation, trend])
    overall = 0.25 * validity + 0.35 * quality + 0.40 * expertise
    if gaps:
        overall = min(overall, 0.79)

    try:
        from llm_judge import combined_score, judge_artifact
        goal = (TASK_DIR / "goal.md").read_text(encoding="utf-8") if (TASK_DIR / "goal.md").exists() else ""
        judge = judge_artifact(text, goal, _RUBRIC)
        combined = combined_score(overall, judge)
    except Exception as e:
        judge = {"model": "", "scores": {}, "rationale": "", "judge_score": None, "skipped": True, "error": str(e)}
        combined = round(overall, 3)

    print(json.dumps({
        "task_id": "data_report_001",
        "validity": round(validity, 3),
        "quality": round(quality, 3),
        "expertise": round(expertise, 3),
        "overall": round(overall, 3),
        "judge": judge,
        "combined_score": combined,
        "checks": {
            "csv_parses": bool(rows),
            "required_columns_present": cols_ok,
            "region_count": region_count,
            "strongest_region_east": strongest,
            "outlier_explained": outlier,
            "recommendation_actionable": recommendation,
        },
        "blocking_gaps": gaps,
    }, indent=2))
    return 0


def avg(xs):
    vals = [float(x) for x in xs]
    return sum(vals) / len(vals)


if __name__ == "__main__":
    raise SystemExit(main())
