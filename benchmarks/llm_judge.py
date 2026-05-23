#!/usr/bin/env python3
"""LLM expert judge for benchmark evaluation (Layer 2)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_MODEL = os.environ.get("PDCA_JUDGE_MODEL", "gpt-5.5")
MAX_ARTIFACT_CHARS = 14000


def judge_artifact(
    artifact_text: str,
    goal: str,
    rubric_dimensions: list[dict[str, str]],
    model: str | None = None,
    artifact_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call the LLM expert judge on an artifact.

    Returns dict with: model, scores, rationale, judge_score, skipped.
    Gracefully returns skipped=True if credentials are unavailable or the call fails.
    """
    model = model or DEFAULT_MODEL
    content = artifact_text[:MAX_ARTIFACT_CHARS]
    if len(artifact_text) > MAX_ARTIFACT_CHARS:
        content += f"\n... [truncated, {len(artifact_text)} chars total]"

    dim_lines = "\n".join(
        f"{i + 1}. {d['name']}: {d['description']}"
        for i, d in enumerate(rubric_dimensions)
    )
    dim_keys = [d["name"] for d in rubric_dimensions]
    scores_template = ", ".join(f'"{k}": <0.0-1.0>' for k in dim_keys)
    evidence_block = ""
    if artifact_evidence:
        evidence = json.dumps(artifact_evidence, indent=2, sort_keys=True)
        evidence_block = f"""
PARSER / DETERMINISTIC ARTIFACT EVIDENCE:
{evidence}

Use this parser evidence as authoritative for artifact structure. For example,
if it says valid_docx=true, tables>=2, or embedded_images>=1, do not penalize
the artifact for lacking those structures merely because extracted text cannot
show DOCX package internals. Still judge content quality, reasoning,
coherence, and decision usefulness normally.
"""

    prompt = f"""You are an expert judge evaluating a professional document artifact.

TASK GOAL:
{goal}

{evidence_block}

ARTIFACT:
{content}

EVALUATION RUBRIC — score each dimension 0.0 (poor) to 1.0 (excellent):
{dim_lines}

Respond with valid JSON only (no markdown fences), in exactly this format:
{{
  "scores": {{{scores_template}}},
  "rationale": "<2-3 sentences: key strengths and main weaknesses>",
  "judge_score": <arithmetic mean of all scores as a float>
}}"""

    try:
        from pdca_agent.auth import make_openai_client
        client = make_openai_client("auto")
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You are a rigorous expert evaluator. Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
        )
        raw = (resp.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()
        parsed = json.loads(raw)
        scores = parsed.get("scores", {})
        score = parsed.get("judge_score")
        if score is None and scores:
            score = sum(float(v) for v in scores.values()) / len(scores)
        return {
            "model": model,
            "scores": {k: round(float(v), 3) for k, v in scores.items()},
            "rationale": str(parsed.get("rationale", "")),
            "judge_score": round(float(score), 3),
            "skipped": False,
        }
    except Exception as e:
        return {
            "model": model,
            "scores": {},
            "rationale": "",
            "judge_score": None,
            "skipped": True,
            "error": str(e),
        }


def combined_score(
    deterministic_overall: float,
    judge_result: dict[str, Any],
    det_weight: float = 0.6,
) -> float:
    """Blend deterministic and LLM scores. Falls back to deterministic if judge was skipped."""
    if judge_result.get("skipped") or judge_result.get("judge_score") is None:
        return round(deterministic_overall, 3)
    js = float(judge_result["judge_score"])
    return round(det_weight * deterministic_overall + (1.0 - det_weight) * js, 3)
