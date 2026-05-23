#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parents[2]
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

TASK_DIR = Path(__file__).resolve().parent

_RUBRIC = [
    {"name": "analytical_depth", "description": "Synthesizes cross-source insights beyond surface financial facts"},
    {"name": "decision_usefulness", "description": "Gives an investment-fund CEO enough substance to act on"},
    {"name": "ceo_readiness", "description": "Executive-quality prose: crisp, well-structured, no fluff"},
    {"name": "valuation_coherence", "description": "Valuation assumptions are internally consistent and anchored to market data"},
    {"name": "capex_risk_insight", "description": "FCF vs capex tension is quantitatively analysed, not merely mentioned"},
]


def main() -> int:
    ws = Path(sys.argv[1])
    docx = ws / "investment_analysis_meta.docx"
    text = ""
    table_count = 0
    image_count = 0
    valid = docx.exists()
    gaps: list[str] = []
    if valid:
        try:
            from docx import Document

            doc = Document(str(docx))
            text = "\n".join(p.text for p in doc.paragraphs)
            for table in doc.tables:
                table_count += 1
                for row in table.rows:
                    text += "\n" + " | ".join(c.text for c in row.cells)
            image_count = len(doc.inline_shapes)
        except Exception as e:
            valid = False
            gaps.append(f"docx does not open: {e}")
    else:
        gaps.append("missing investment_analysis_meta.docx")

    low = text.lower()
    required_terms = [
        "executive",
        "valuation",
        "scenario",
        "fcf",
        "capex",
        "recommendation",
    ]
    required_found = [term for term in required_terms if term in low]
    required_missing = [term for term in required_terms if term not in low]
    required_hits = len(required_found)

    # Figures expected from the supplied PDFs / prior source extraction.
    source_number_patterns = [
        ("Q4 revenue 59.893 / 59.9", r"59\.?8?9?3?"),
        ("operating income 24.745 / 24.7", r"24\.?7?4?5?"),
        # accept both rounded (22.8) and unrounded (22.76x) forms
        ("net income 22.8", r"22\.8|22\.7[0-9]"),
        ("capex 22.14 / 22.1", r"22\.?1?4?"),
        ("free cash flow 13.0 / 14.08", r"13\.?0|14\.?0?8?"),
        ("YTD/FY FCF 52.4", r"52\.?4"),
        ("YTD/FY capex 43.9", r"43\.?9"),
        # derived ratio: capex/revenue must appear with a % sign or ratio context
        ("capex/revenue 36.9", r"36\.9\s*%|36\.9\s*/"),
        ("diluted shares 2.52", r"2\.?52"),
        # require 70 to appear near cash/liquidity context, not as a bare number
        ("net cash / balance-sheet anchor 70", r"(?:net cash|liquidity)[^\n]*70|70[^\n]*(?:net cash|liquidity)"),
        # accept any of the known price references
        ("market price anchor 738", r"\b738\b|\$738"),
        ("2026 forward-year marker", r"2026"),
    ]
    source_found = [label for label, pat in source_number_patterns if re.search(pat, text)]
    source_missing = [label for label, pat in source_number_patterns if not re.search(pat, text)]
    source_hits = len(source_found)
    scenario_hits = len(set(re.findall(r"\b(Bear|Base|Bull|Upside|Downside)\b", text, flags=re.I)))
    valuation_method = int(any(k in low for k in ["dcf", "ev/fcf", "fcf yield", "scenario-based", "discounted cash"]))
    market_anchor = int(any(k in low for k in ["market cap", "market capitalization", "share price", "$738", "738"]))
    fcf_capex = int("fcf" in low and "capex" in low and source_hits >= 5)
    recommendation = int(any(k in low for k in ["recommendation", "buy", "hold", "accumulate", "avoid", "sell"]))
    risk_tradeoff = int("capex" in low and ("risk" in low or "tension" in low or "tradeoff" in low))

    checks = {
        "valid_docx": valid,
        "required_sections_present": required_hits >= 6,
        "source_grounded_numeric_claims": source_hits,
        "tables": table_count,
        "embedded_images": image_count,
        "valuation_method_explicit": bool(valuation_method),
        "market_anchor_present": bool(market_anchor),
        "quantified_scenarios": scenario_hits,
        "fcf_capex_tension_quantified": bool(fcf_capex),
        "risk_return_tradeoff_explained": bool(risk_tradeoff),
        "recommendation_actionable": bool(recommendation),
    }

    if required_hits < 6:
        gaps.append("missing required finance sections")
    if source_hits < 8:
        gaps.append("too few source-grounded numeric claims from PDFs")
    if table_count < 2:
        gaps.append("fewer than two tables")
    if image_count < 1:
        gaps.append("no embedded chart/visual")
    if not valuation_method:
        gaps.append("valuation method not explicit")
    if not market_anchor:
        gaps.append("market anchor missing")
    if scenario_hits < 3:
        gaps.append("fewer than three quantified scenarios")
    if not fcf_capex:
        gaps.append("FCF versus capex tension not quantified")
    if not recommendation:
        gaps.append("actionable recommendation missing")

    validity = 1.0 if valid else 0.0
    quality = avg([
        required_hits / 6,
        min(source_hits / 8, 1),
        min(table_count / 2, 1),
        min(image_count / 1, 1),
    ])
    expertise = avg([
        valuation_method,
        market_anchor,
        min(scenario_hits / 3, 1),
        fcf_capex,
        risk_tradeoff,
        recommendation,
    ])
    overall = 0.25 * validity + 0.35 * quality + 0.40 * expertise
    if gaps:
        overall = min(overall, 0.79)

    try:
        from llm_judge import combined_score, judge_artifact
        goal = (TASK_DIR / "goal.md").read_text(encoding="utf-8") if (TASK_DIR / "goal.md").exists() else ""
        artifact_evidence = {
            "artifact_path": str(docx),
            "valid_docx": valid,
            "required_sections_present": required_hits >= 6,
            "required_sections_found": required_found,
            "required_sections_missing": required_missing,
            "tables": table_count,
            "embedded_images": image_count,
            "source_grounded_numeric_claims": {
                "value": source_hits,
                "target": 8,
                "found": source_found,
                "missing": source_missing,
            },
            "valuation_method_explicit": bool(valuation_method),
            "market_anchor_present": bool(market_anchor),
            "quantified_scenarios": scenario_hits,
            "fcf_capex_tension_quantified": bool(fcf_capex),
            "risk_return_tradeoff_explained": bool(risk_tradeoff),
            "recommendation_actionable": bool(recommendation),
            "blocking_gaps": gaps,
        }
        judge = judge_artifact(text, goal, _RUBRIC, artifact_evidence=artifact_evidence)
        combined = combined_score(overall, judge)
    except Exception as e:
        judge = {"model": "", "scores": {}, "rationale": "", "judge_score": None, "skipped": True, "error": str(e)}
        combined = round(overall, 3)

    print(json.dumps({
        "task_id": "finance_pdf_001",
        "validity": validity,
        "quality": round(quality, 3),
        "expertise": round(expertise, 3),
        "overall": round(overall, 3),
        "judge": judge,
        "combined_score": combined,
        "checks": checks,
        "trace": {
            "required_sections_present": {
                "found": required_found,
                "missing": required_missing,
                "value": required_hits,
                "target": len(required_terms),
            },
            "source_grounded_numeric_claims": {
                "found": source_found,
                "missing": source_missing,
                "value": source_hits,
                "target": 8,
            },
        },
        "blocking_gaps": gaps,
    }, indent=2))
    return 0


def avg(xs):
    return sum(xs) / len(xs)


if __name__ == "__main__":
    raise SystemExit(main())
