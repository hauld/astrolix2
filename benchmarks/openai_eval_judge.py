#!/usr/bin/env python3
"""LLM expert judge using the OpenAI Evals API.

Drop-in replacement for llm_judge.py. Uses score_model graders (one per rubric
dimension) with a jsonl/file_content data source so no primary model run is
needed — the artifact is evaluated directly from item data.

Eval definitions are cached in .eval_registry.json keyed by rubric hash, so the
same eval is reused across runs without recreating it.

Requires openai >= 1.66 for client.evals.* support.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

REGISTRY_PATH = Path(__file__).parent / ".eval_registry.json"
DEFAULT_MODEL = os.environ.get("PDCA_JUDGE_MODEL", "gpt-4o")
MAX_ARTIFACT_CHARS = 14_000
POLL_INTERVAL = 5   # seconds between status checks
POLL_TIMEOUT = 180  # seconds before giving up


# ---------------------------------------------------------------------------
# Eval registry (eval_id cache keyed by rubric hash)
# ---------------------------------------------------------------------------

def _rubric_hash(rubric: list[dict]) -> str:
    key = json.dumps(sorted((d["name"], d["description"]) for d in rubric))
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _load_registry() -> dict[str, str]:
    if REGISTRY_PATH.exists():
        try:
            return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_registry(reg: dict[str, str]) -> None:
    REGISTRY_PATH.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Eval creation
# ---------------------------------------------------------------------------

def _make_grader(dim: dict[str, str], model: str) -> dict[str, Any]:
    """Build a score_model grader for one rubric dimension."""
    return {
        "type": "score_model",
        "name": dim["name"],
        "model": model,
        "input": [
            {
                "role": "system",
                "content": (
                    "You are a rigorous expert evaluator of professional financial documents. "
                    "Return only a single floating-point number between 0.0 (poor) and 1.0 (excellent). "
                    "No explanation, no markdown, just the number."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Goal: {{ item.goal }}\n\n"
                    "Document:\n{{ item.artifact_text }}\n\n"
                    f"Score 0.0–1.0 for dimension '{dim['name']}': {dim['description']}"
                ),
            },
        ],
        "range": [0, 1],
    }


def _create_eval(client: Any, rubric: list[dict[str, str]], model: str) -> str:
    resp = client.evals.create(
        name=f"pdca-judge-{_rubric_hash(rubric)}",
        data_source_config={
            "type": "custom",
            "item_schema": {
                "type": "object",
                "properties": {
                    "artifact_text": {"type": "string"},
                    "goal": {"type": "string"},
                },
                "required": ["artifact_text", "goal"],
            },
        },
        testing_criteria=[_make_grader(dim, model) for dim in rubric],
    )
    return resp.id


def _get_or_create_eval(
    client: Any, rubric: list[dict[str, str]], model: str
) -> str:
    rkey = f"{_rubric_hash(rubric)}/{model}"
    reg = _load_registry()
    if rkey in reg:
        return reg[rkey]
    eval_id = _create_eval(client, rubric, model)
    reg[rkey] = eval_id
    _save_registry(reg)
    return eval_id


# ---------------------------------------------------------------------------
# Run lifecycle
# ---------------------------------------------------------------------------

def _create_run(
    client: Any,
    eval_id: str,
    artifact_text: str,
    goal: str,
) -> str:
    truncated = artifact_text[:MAX_ARTIFACT_CHARS]
    if len(artifact_text) > MAX_ARTIFACT_CHARS:
        truncated += f"\n... [truncated, {len(artifact_text)} chars total]"

    resp = client.evals.runs.create(
        eval_id=eval_id,
        name=f"cycle-{int(time.time())}",
        data_source={
            "type": "jsonl",
            "source": {
                "type": "file_content",
                "content": [
                    {"item": {"artifact_text": truncated, "goal": goal}},
                ],
            },
        },
    )
    return resp.id


def _poll_run(client: Any, eval_id: str, run_id: str) -> Any:
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        run = client.evals.runs.retrieve(eval_id=eval_id, run_id=run_id)
        if run.status == "completed":
            return run
        if run.status in ("failed", "canceled"):
            raise RuntimeError(f"Eval run {run.status}: run_id={run_id}")
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"Eval run did not complete within {POLL_TIMEOUT}s (run_id={run_id})")


def _get_scores(client: Any, eval_id: str, run_id: str) -> dict[str, float]:
    """Retrieve per-dimension scores from output_items."""
    scores: dict[str, float] = {}
    for item in client.evals.runs.output_items.list(eval_id=eval_id, run_id=run_id):
        for result in (item.results or []):
            name = getattr(result, "name", None)
            score = getattr(result, "score", None)
            if name is not None and score is not None:
                scores[name] = round(float(score), 3)
    return scores


# ---------------------------------------------------------------------------
# Public interface (mirrors llm_judge.py)
# ---------------------------------------------------------------------------

def judge_artifact(
    artifact_text: str,
    goal: str,
    rubric_dimensions: list[dict[str, str]],
    model: str | None = None,
) -> dict[str, Any]:
    """Evaluate an artifact using the OpenAI Evals API.

    Returns the same shape as llm_judge.judge_artifact for drop-in compatibility:
      {model, scores, rationale, judge_score, skipped, [eval_id, run_id]}
    """
    model = model or DEFAULT_MODEL
    try:
        from pdca_agent.auth import make_openai_client
        client = make_openai_client("api-key")   # evals API requires OPENAI_API_KEY

        eval_id = _get_or_create_eval(client, rubric_dimensions, model)
        run_id = _create_run(client, eval_id, artifact_text, goal)
        _poll_run(client, eval_id, run_id)
        scores = _get_scores(client, eval_id, run_id)

        dim_keys = [d["name"] for d in rubric_dimensions]
        ordered = {k: scores[k] for k in dim_keys if k in scores}
        judge_score = round(sum(ordered.values()) / len(ordered), 3) if ordered else None

        return {
            "model": model,
            "scores": ordered,
            "rationale": f"OpenAI Evals API run {run_id}",
            "judge_score": judge_score,
            "skipped": False,
            "eval_id": eval_id,
            "run_id": run_id,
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
    """Blend deterministic and LLM scores. Falls back to deterministic if judge skipped."""
    if judge_result.get("skipped") or judge_result.get("judge_score") is None:
        return round(deterministic_overall, 3)
    js = float(judge_result["judge_score"])
    return round(det_weight * deterministic_overall + (1.0 - det_weight) * js, 3)


if __name__ == "__main__":
    # Quick smoke-test: python3 openai_eval_judge.py <workspace_dir>
    import sys
    from pathlib import Path as P
    ws = P(sys.argv[1]) if len(sys.argv) > 1 else P(".")
    docx = ws / "investment_analysis_meta.docx"
    text = docx.read_text(errors="replace") if docx.exists() else "[no artifact]"
    rubric = [
        {"name": "analytical_depth", "description": "Synthesizes cross-source insights beyond surface financial facts"},
        {"name": "decision_usefulness", "description": "Gives an investment-fund CEO enough substance to act on"},
        {"name": "ceo_readiness", "description": "Executive-quality prose: crisp, well-structured, no fluff"},
        {"name": "valuation_coherence", "description": "Valuation assumptions are internally consistent and anchored to market data"},
        {"name": "capex_risk_insight", "description": "FCF vs capex tension is quantitatively analysed, not merely mentioned"},
    ]
    result = judge_artifact(text, "Investment memo for Meta Q4 2025", rubric)
    print(json.dumps(result, indent=2))
