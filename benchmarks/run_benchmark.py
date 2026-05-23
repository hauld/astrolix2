#!/usr/bin/env python3
"""Run or evaluate PDCA-ArtifactBench tasks."""
from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
TASKS = ROOT / "tasks"
SKILLS = ROOT / "skills"
DOMAIN_GUIDANCE = ROOT / "domain_guidance"
REPO_ROOT = ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


SINGLE_LOOP_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a UTF-8 text file from the workspace.",
            "parameters": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write a UTF-8 text file in the workspace, creating parent directories.",
            "parameters": {
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Replace text in an existing UTF-8 workspace file.",
            "parameters": {
                "type": "object",
                "required": ["path", "old_string", "new_string"],
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a shell command in the workspace.",
            "parameters": {
                "type": "object",
                "required": ["cmd"],
                "properties": {
                    "cmd": {"type": "string"},
                    "timeout_sec": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "End the run with the agent's final decision.",
            "parameters": {
                "type": "object",
                "required": ["final_decision", "summary"],
                "properties": {
                    "final_decision": {"enum": ["complete", "abandon", "incomplete"]},
                    "summary": {"type": "string"},
                },
            },
        },
    },
]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--task", required=True, help="Task id under benchmarks/tasks/")
    p.add_argument("--method", default="pdca", choices=["pdca", "pdca_no_act", "single_loop", "evaluate-only"])
    p.add_argument("--workspace", help="Existing workspace for evaluate-only")
    p.add_argument("--runs-dir", default="benchmark_runs")
    p.add_argument("--results", default="", help="Result JSONL path; default <runs-dir>/results.jsonl")
    p.add_argument("--auth", default="auto", choices=["auto", "api-key", "chatgpt"])
    p.add_argument("--model", default="gpt-4o-mini")
    p.add_argument("--max-cycles", type=int, default=6)
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--judge-model", default="", help="LLM judge model for Layer-2 eval; defaults to PDCA_JUDGE_MODEL env var or 'gpt-5.5'")
    p.add_argument("--no-skill-seeding", action="store_true", help="Do not seed benchmark-provided PDCA skills into the workspace.")
    p.add_argument(
        "--domain-guidance",
        choices=["none", "auto", "finance"],
        default="none",
        help="Append optional static domain guidance to the goal. Default: none.",
    )
    args = p.parse_args()
    if args.judge_model:
        os.environ["PDCA_JUDGE_MODEL"] = args.judge_model
    else:
        os.environ.setdefault("PDCA_JUDGE_MODEL", "gpt-5.5")

    task_dir = TASKS / args.task
    if not task_dir.exists():
        print(f"error: task not found: {task_dir}", file=sys.stderr)
        return 2
    task = load_json(task_dir / "task.json")

    runs_dir = Path(args.runs_dir).resolve()
    runs_dir.mkdir(parents=True, exist_ok=True)
    results_path = Path(args.results).resolve() if args.results else runs_dir / "results.jsonl"

    if args.method == "evaluate-only":
        if not args.workspace:
            print("error: --workspace required for evaluate-only", file=sys.stderr)
            return 2
        workspace = Path(args.workspace).resolve()
        run_info = {"session_path": "", "final_decision": "evaluate-only"}
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        workspace = runs_dir / f"{args.task}__{args.method}__{stamp}"
        prepare_workspace(task_dir, workspace)
        if args.method == "pdca":
            run_info = run_pdca(args, task_dir, workspace)
        elif args.method == "pdca_no_act":
            run_info = run_pdca_no_act(args, task_dir, workspace, stamp)
        elif args.method == "single_loop":
            run_info = run_single_loop(args, task_dir, workspace)
        else:
            raise AssertionError(f"unhandled method: {args.method}")

    eval_result = benchmark_evaluation(
        args.method,
        task_dir,
        workspace,
        run_info,
        judge_model=args.judge_model or None,
    )
    record = {
        "task_id": args.task,
        "method": args.method,
        "workspace": str(workspace),
        "timestamp": datetime.now().isoformat(),
        "agent": run_info,
        "evaluation": eval_result,
        "false_success": bool(
            run_info.get("final_decision") == "complete"
            and (
                float(eval_result.get("overall", 0.0)) < float(task.get("pass_threshold", 0.8))
                or bool(eval_result.get("blocking_gaps"))
            )
        ),
    }
    (workspace / "benchmark_result.json").write_text(
        json.dumps(record, indent=2),
        encoding="utf-8",
    )
    append_jsonl(results_path, record)
    print(json.dumps(record, indent=2))
    return 0


def prepare_workspace(task_dir: Path, workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=False)
    inputs = task_dir / "inputs"
    if inputs.exists():
        for src in inputs.iterdir():
            dst = workspace / src.name
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)


def seed_workspace_skills(task_dir: Path, workspace: Path) -> None:
    """Seed task-relevant active skills into the PDCA workspace.

    The kernel still discovers skills generically from `.pdca/skills`; the
    benchmark harness only chooses which reusable domain skill to provide.
    """
    try:
        task = load_json(task_dir / "task.json")
    except Exception:
        return
    task_text = " ".join(
        [
            str(task.get("task_id", "")),
            str(task.get("family", "")),
            " ".join(map(str, task.get("quality_checks", []))),
            " ".join(map(str, task.get("expertise_checks", []))),
            (task_dir / "goal.md").read_text(encoding="utf-8", errors="replace")
            if (task_dir / "goal.md").exists()
            else "",
        ]
    ).lower()
    selected: list[str] = []
    if any(term in task_text for term in ("finance", "investment", "valuation", "capex", "fcf", "docx")):
        selected.append("financial-analysis-workbench")
        selected.append("docx")
    if not selected:
        return

    skills_root = workspace / ".pdca" / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    registry: list[dict[str, Any]] = []
    registry_src = SKILLS / "registry.json"
    if registry_src.exists():
        all_entries = load_json(registry_src)
        if isinstance(all_entries, list):
            registry = [
                entry for entry in all_entries
                if isinstance(entry, dict) and entry.get("dir") in selected
            ]
    for skill_dir in selected:
        src = SKILLS / skill_dir
        dst = skills_root / skill_dir
        if src.exists():
            shutil.copytree(src, dst, dirs_exist_ok=True)
    (skills_root / "registry.json").write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")


def _augment_goal(task_dir: Path, goal: str, domain_guidance: str = "none") -> str:
    """Append evaluator-aligned check names from task.json to the narrative goal.

    single_loop already receives these; PDCA was missing them, causing the
    agent to self-assess against weaker/misaligned criteria.
    """
    try:
        task = load_json(task_dir / "task.json")
    except Exception:
        return goal
    quality = task.get("quality_checks", [])
    expertise = task.get("expertise_checks", [])
    artifacts = task.get("expected_artifacts", [])
    guidance = domain_guidance_for_task(task_dir, task, domain_guidance)
    if not quality and not expertise and not artifacts and not guidance:
        return goal
    lines = [goal.rstrip()]
    if quality or expertise or artifacts:
        lines.extend(["", "Evaluator checks (all must pass for completion):"])
    if artifacts:
        lines.append(f"  Expected artifacts: {artifacts}")
    if quality:
        lines.append(f"  Quality: {quality}")
    if expertise:
        lines.append(f"  Expertise: {expertise}")
    if guidance:
        lines.extend(["", guidance.rstrip()])
    return "\n".join(lines) + "\n"


def domain_guidance_for_task(
    task_dir: Path,
    task: dict[str, Any],
    mode: str = "none",
) -> str:
    if mode == "none":
        return ""
    task_text = " ".join(
        [
            str(task.get("task_id", "")),
            str(task.get("family", "")),
            " ".join(map(str, task.get("quality_checks", []))),
            " ".join(map(str, task.get("expertise_checks", []))),
            (task_dir / "goal.md").read_text(encoding="utf-8", errors="replace")
            if (task_dir / "goal.md").exists()
            else "",
        ]
    ).lower()
    if mode == "auto" and not any(term in task_text for term in ("finance", "investment", "valuation", "capex", "fcf")):
        return ""
    if mode not in {"auto", "finance"}:
        return ""
    path = DOMAIN_GUIDANCE / "financial_valuation_memo.md"
    if not path.exists():
        return ""
    return "Domain guidance:\n" + path.read_text(encoding="utf-8", errors="replace")


def _timeout_output_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def run_pdca(args: argparse.Namespace, task_dir: Path, workspace: Path) -> dict[str, Any]:
    if not args.no_skill_seeding:
        seed_workspace_skills(task_dir, workspace)
    goal = _augment_goal(
        task_dir,
        (task_dir / "goal.md").read_text(encoding="utf-8"),
        args.domain_guidance,
    )
    evaluator = task_dir / "evaluate.py"
    cmd = [
        args.python, "-m", "pdca_agent",
        "--goal", goal,
        "--sessions-dir", ".pdca",
        "--max-cycles", str(args.max_cycles),
        "--auth", args.auth,
        "--model", args.model,
    ]
    if evaluator.exists():
        cmd += ["--validate-cmd", f"{args.python} {evaluator}"]
    env = os.environ.copy()
    repo_root = ROOT.parent
    env["PYTHONPATH"] = str(repo_root) + os.pathsep + env.get("PYTHONPATH", "")
    t0 = time.time()
    timeout_sec = max(300, args.max_cycles * 180)
    timed_out = False
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workspace),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
        stdout = proc.stdout
        stderr = proc.stderr
        returncode = proc.returncode
    except subprocess.TimeoutExpired as e:
        timed_out = True
        stdout = _timeout_output_to_text(e.stdout)
        stderr = _timeout_output_to_text(e.stderr)
        timeout_msg = f"\n[run_benchmark] pdca subprocess timed out after {timeout_sec}s\n"
        stderr = (stderr or "") + timeout_msg
        returncode = 124
    elapsed = time.time() - t0
    (workspace / "pdca_stdout.txt").write_text(stdout or "", encoding="utf-8")
    (workspace / "pdca_stderr.txt").write_text(stderr or "", encoding="utf-8")
    final_decision = "incomplete" if timed_out else parse_final_decision(stdout or "")
    session_path = latest_session_path(workspace)
    return {
        "returncode": returncode,
        "elapsed_sec": elapsed,
        "final_decision": final_decision,
        "timed_out": timed_out,
        "session_path": str(session_path) if session_path else "",
        "llm_usage": collect_llm_usage(session_path) if session_path else {},
    }


def run_pdca_no_act(
    args: argparse.Namespace,
    task_dir: Path,
    workspace: Path,
    stamp: str,
) -> dict[str, Any]:
    """Run one PDCA inner cycle only, without the separate Act decision loop."""
    from pdca_agent.auth import AuthError, make_openai_client
    from pdca_agent.orchestrator import Orchestrator, make_validate_cmd_fn
    from pdca_agent.session import SessionDir

    if not args.no_skill_seeding:
        seed_workspace_skills(task_dir, workspace)
    goal = _augment_goal(
        task_dir,
        (task_dir / "goal.md").read_text(encoding="utf-8"),
        args.domain_guidance,
    )
    session = SessionDir(workspace / ".pdca" / stamp)
    session.goal_path.write_text(goal.strip() + "\n", encoding="utf-8")
    evaluator = task_dir / "evaluate.py"
    eval_fn = make_validate_cmd_fn(f"{args.python} {evaluator}") if evaluator.exists() else None
    t0 = time.time()
    try:
        client = make_openai_client(args.auth)
        orch = Orchestrator(
            session=session,
            client=client,
            model=args.model,
            max_cycles=args.max_cycles,
            workspace_dir=workspace,
            eval_fn=eval_fn,
        )
        orch.run_inner(1)
        verdict_path = session.cycle_dir(1) / "verdict.json"
        verdict = load_json(verdict_path) if verdict_path.exists() else {}
        computed = str(verdict.get("computed_verdict", "unknown"))
        final_decision = "complete" if computed == "pass" else computed
        returncode = 0
        error = ""
    except (AuthError, Exception) as e:
        verdict = {}
        final_decision = "unknown"
        returncode = 1
        error = f"{type(e).__name__}: {e}"
    elapsed = time.time() - t0
    (workspace / "pdca_no_act_result.json").write_text(json.dumps({
        "returncode": returncode,
        "elapsed_sec": elapsed,
        "final_decision": final_decision,
        "session_path": str(session.root),
        "verdict": verdict,
        "error": error,
    }, indent=2), encoding="utf-8")
    return {
        "returncode": returncode,
        "elapsed_sec": elapsed,
        "final_decision": final_decision,
        "session_path": str(session.root),
        "inner_verdict": verdict.get("computed_verdict", "unknown"),
        "error": error,
        "llm_usage": collect_llm_usage(session.root),
    }


def run_single_loop(args: argparse.Namespace, task_dir: Path, workspace: Path) -> dict[str, Any]:
    """Run a one-session tool-using baseline with no PDCA state or Act loop."""
    from pdca_agent.auth import AuthError, make_openai_client

    task = load_json(task_dir / "task.json")
    goal = _augment_goal(
        task_dir,
        (task_dir / "goal.md").read_text(encoding="utf-8"),
        args.domain_guidance,
    )
    system = (
        "You are a single-loop artifact-producing agent. Work in the current "
        "workspace using the provided tools. Produce the requested artifacts, "
        "verify them as well as you can, then call finish exactly once. You do "
        "not have a separate PDCA Act phase, durable cycle memory, or external "
        "benchmark feedback. Declare complete only when you believe the task "
        "contract is satisfied."
    )
    user = (
        f"Task id: {task.get('task_id')}\n"
        f"Expected artifacts: {task.get('expected_artifacts', [])}\n"
        f"Quality checks: {task.get('quality_checks', [])}\n"
        f"Expertise checks: {task.get('expertise_checks', [])}\n\n"
        f"Goal:\n{goal}"
    )
    transcript_path = workspace / "single_loop_messages.jsonl"
    t0 = time.time()
    final_decision = "unknown"
    finish_summary = ""
    returncode = 0
    error = ""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    try:
        client = make_openai_client(args.auth)
        max_turns = max(10, args.max_cycles * 4)
        for turn in range(1, max_turns + 1):
            resp = client.chat.completions.create(
                model=args.model,
                messages=messages,
                tools=SINGLE_LOOP_TOOLS,
                tool_choice="auto",
            )
            append_jsonl(
                workspace / "single_loop_usage.jsonl",
                llm_usage_record("single_loop", turn, resp, messages, args.model),
            )
            assistant = resp.choices[0].message
            asst_dict = chat_message_to_dict(assistant)
            messages.append(asst_dict)
            append_jsonl(transcript_path, {"turn": turn, "message": asst_dict})
            tool_calls = asst_dict.get("tool_calls") or []
            if not tool_calls:
                messages.append({
                    "role": "user",
                    "content": "Use tools to create/verify artifacts, or call finish if done.",
                })
                continue
            for tc in tool_calls:
                name = tc["function"]["name"]
                call_args: dict[str, Any] = {}
                try:
                    call_args = json.loads(tc["function"].get("arguments") or "{}")
                except json.JSONDecodeError as e:
                    result = f"error: invalid JSON arguments: {e}"
                else:
                    if name == "finish":
                        final_decision = str(call_args.get("final_decision", "unknown"))
                        finish_summary = str(call_args.get("summary", ""))
                        result = f"finished: {final_decision}"
                    else:
                        result = dispatch_single_loop_tool(workspace, name, call_args)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": truncate_tool_output(result),
                })
                append_jsonl(transcript_path, {
                    "turn": turn,
                    "tool_call_id": tc["id"],
                    "tool": name,
                    "args": call_args,
                    "result": truncate_tool_output(result, cap=4000),
                })
                if name == "finish":
                    elapsed = time.time() - t0
                    return {
                        "returncode": returncode,
                        "elapsed_sec": elapsed,
                        "final_decision": final_decision,
                        "session_path": "",
                        "summary": finish_summary,
                        "llm_usage": collect_usage_file(workspace / "single_loop_usage.jsonl"),
                    }
        final_decision = "unknown"
        error = f"max_turns reached without finish ({max_turns})"
        returncode = 1
    except (AuthError, Exception) as e:
        final_decision = "unknown"
        returncode = 1
        error = f"{type(e).__name__}: {e}"
    elapsed = time.time() - t0
    (workspace / "single_loop_result.json").write_text(json.dumps({
        "returncode": returncode,
        "elapsed_sec": elapsed,
        "final_decision": final_decision,
        "summary": finish_summary,
        "error": error,
    }, indent=2), encoding="utf-8")
    return {
        "returncode": returncode,
        "elapsed_sec": elapsed,
        "final_decision": final_decision,
        "session_path": "",
        "summary": finish_summary,
        "error": error,
        "llm_usage": collect_usage_file(workspace / "single_loop_usage.jsonl"),
    }


def evaluate(task_dir: Path, workspace: Path, judge_model: str | None = None) -> dict[str, Any]:
    evaluator = task_dir / "evaluate.py"
    env = os.environ.copy()
    if judge_model:
        env["PDCA_JUDGE_MODEL"] = judge_model
    proc = subprocess.run(
        [sys.executable, str(evaluator), str(workspace)],
        text=True,
        capture_output=True,
        timeout=180,
        env=env,
    )
    if proc.returncode != 0:
        return {
            "validity": 0.0,
            "quality": 0.0,
            "expertise": 0.0,
            "overall": 0.0,
            "checks": {},
            "blocking_gaps": [f"evaluator failed: {proc.stderr.strip()[:500]}"],
        }
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        return {
            "validity": 0.0,
            "quality": 0.0,
            "expertise": 0.0,
            "overall": 0.0,
            "checks": {},
            "blocking_gaps": [f"invalid evaluator JSON: {e}"],
        }


def benchmark_evaluation(
    method: str,
    task_dir: Path,
    workspace: Path,
    run_info: dict[str, Any],
    judge_model: str | None = None,
) -> dict[str, Any]:
    """Return the official benchmark evaluation.

    PDCA already runs the evaluator at each cycle boundary so Act can decide the
    next step. Reusing the last cycle's external_eval.json keeps the benchmark
    score aligned with the completion decision and avoids a second noisy judge
    call against the same artifact.
    """
    if method == "pdca":
        prior = latest_pdca_external_eval(run_info)
        if prior is not None:
            return prior
        return {
            "validity": 0.0,
            "quality": 0.0,
            "expertise": 0.0,
            "overall": 0.0,
            "checks": {},
            "blocking_gaps": ["missing PDCA external_eval.json"],
        }
    return evaluate(task_dir, workspace, judge_model=judge_model)


def latest_pdca_external_eval(run_info: dict[str, Any]) -> dict[str, Any] | None:
    session_raw = str(run_info.get("session_path") or "")
    if not session_raw:
        return None
    session = Path(session_raw)
    if not session.exists():
        return None
    candidates: list[tuple[int, Path]] = []
    for path in session.glob("cycle_*/external_eval.json"):
        try:
            cycle_id = int(path.parent.name.removeprefix("cycle_"))
        except ValueError:
            continue
        candidates.append((cycle_id, path))
    if not candidates:
        return None
    _, path = max(candidates, key=lambda item: item[0])
    try:
        return load_json(path)
    except (OSError, json.JSONDecodeError):
        return None


def latest_session_path(workspace: Path) -> Path | None:
    root = workspace / ".pdca"
    if not root.exists():
        return None
    sessions = sorted(
        (p for p in root.iterdir() if p.is_dir() and (p / "goal.md").exists()),
        key=lambda p: p.name,
    )
    return sessions[-1] if sessions else None


def parse_final_decision(stdout: str) -> str:
    for line in reversed(stdout.splitlines()):
        if "final_decision" in line:
            try:
                parsed = ast.literal_eval(line.strip())
            except (SyntaxError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("final_decision"):
                return str(parsed["final_decision"])
            for key in ("complete", "abandon", "max_cycles_reached"):
                if key in line:
                    return key
    return "unknown"


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True) + "\n")


def llm_usage_record(
    phase: str,
    turn: int,
    response: Any,
    messages: list[dict[str, Any]],
    fallback_model: str,
) -> dict[str, Any]:
    usage = usage_to_dict(getattr(response, "usage", None))
    prompt_tokens = usage_token_value(usage, "prompt_tokens", "input_tokens")
    completion_tokens = usage_token_value(usage, "completion_tokens", "output_tokens")
    token_source = "provider"
    if prompt_tokens is None:
        prompt_tokens = estimate_message_tokens(messages)
        token_source = "estimate"
    if completion_tokens is None:
        completion_tokens = estimate_response_completion_tokens(response)
        token_source = "estimate"
    total_tokens = usage_token_value(usage, "total_tokens")
    if total_tokens is None:
        total_tokens = prompt_tokens + completion_tokens
    if token_source == "estimate":
        usage = {
            **usage,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "estimated": True,
        }
    return {
        "timestamp": datetime.now().isoformat(),
        "phase": phase,
        "turn": turn,
        "model": getattr(response, "model", None) or fallback_model,
        "response_id": getattr(response, "id", ""),
        "usage": usage,
        "token_source": token_source,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "message_count": len(messages),
        "message_chars": sum(len(str(message.get("content") or "")) for message in messages),
    }


def usage_token_value(usage: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return None


def estimate_message_tokens(messages: list[dict[str, Any]]) -> int:
    chars = 0
    for message in messages:
        chars += len(str(message.get("content") or ""))
        for tc in message.get("tool_calls") or []:
            chars += len(str(tc.get("function", {}).get("arguments", "")))
    return int(chars / 4)


def estimate_response_completion_tokens(response: Any) -> int:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return 0
    message = getattr(choices[0], "message", None)
    if message is None:
        return 0
    return estimate_message_tokens([chat_message_to_dict(message)])


def usage_to_dict(usage: Any) -> dict[str, Any]:
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return json_safe(dict(usage))
    for attr in ("model_dump", "dict"):
        fn = getattr(usage, attr, None)
        if callable(fn):
            try:
                data = fn()
            except Exception:
                continue
            if isinstance(data, dict):
                return json_safe(data)
    out: dict[str, Any] = {}
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
    ):
        value = getattr(usage, key, None)
        if value is not None:
            out[key] = value
    return out


def json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        pass
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [json_safe(item) for item in value]
    return str(value)


def collect_llm_usage(session_path: Path | None) -> dict[str, Any]:
    if session_path is None:
        return {}
    root_usage = session_path / "llm_usage.jsonl"
    if root_usage.exists():
        summary = collect_usage_file(root_usage)
        summary["records_path"] = str(root_usage)
        return summary
    records: list[dict[str, Any]] = []
    for path in sorted(session_path.glob("cycle_*/llm_usage.jsonl")):
        records.extend(read_usage_records(path))
    summary = summarize_usage(records)
    summary["records_path"] = str(session_path)
    return summary


def collect_usage_file(path: Path) -> dict[str, Any]:
    summary = summarize_usage(read_usage_records(path))
    summary["records_path"] = str(path)
    return summary


def read_usage_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def summarize_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_phase: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    total = _usage_bucket()
    for record in records:
        _accumulate_usage(total, record)
        phase = str(record.get("phase", "unknown"))
        model = str(record.get("model", "unknown"))
        _accumulate_usage(by_phase.setdefault(phase, _usage_bucket()), record)
        _accumulate_usage(by_model.setdefault(model, _usage_bucket()), record)
    return {
        "calls": total["calls"],
        "prompt_tokens": total["prompt_tokens"],
        "completion_tokens": total["completion_tokens"],
        "total_tokens": total["total_tokens"],
        "message_chars": total["message_chars"],
        "by_phase": by_phase,
        "by_model": by_model,
        "records_path": "",
    }


def _usage_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "message_chars": 0,
    }


def _accumulate_usage(bucket: dict[str, Any], record: dict[str, Any]) -> None:
    bucket["calls"] += 1
    message_chars = int(record.get("message_chars") or 0)
    bucket["message_chars"] += message_chars
    prompt = _record_token_value(record, "prompt_tokens")
    completion = _record_token_value(record, "completion_tokens")
    total = _record_token_value(record, "total_tokens")
    if prompt is None:
        prompt = int(message_chars / 4)
    if completion is None:
        completion = 0
    if total is None:
        total = prompt + completion
    bucket["prompt_tokens"] += prompt
    bucket["completion_tokens"] += completion
    bucket["total_tokens"] += total


def _record_token_value(record: dict[str, Any], key: str) -> int | None:
    value = record.get(key)
    if isinstance(value, (int, float)):
        return int(value)
    usage = record.get("usage")
    if isinstance(usage, dict):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return int(value)
        aliases = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens"}
        alias = aliases.get(key)
        if alias:
            value = usage.get(alias)
            if isinstance(value, (int, float)):
                return int(value)
    return None


def chat_message_to_dict(message: Any) -> dict[str, Any]:
    tool_calls = []
    for tc in getattr(message, "tool_calls", None) or []:
        fn = getattr(tc, "function", None)
        tool_calls.append({
            "id": getattr(tc, "id", ""),
            "type": "function",
            "function": {
                "name": getattr(fn, "name", "") if fn is not None else "",
                "arguments": getattr(fn, "arguments", "{}") if fn is not None else "{}",
            },
        })
    out = {"role": "assistant", "content": getattr(message, "content", None)}
    if tool_calls:
        out["tool_calls"] = tool_calls
    return out


def dispatch_single_loop_tool(workspace: Path, name: str, args: dict[str, Any]) -> str:
    if name == "read":
        path = resolve_workspace_path(workspace, str(args.get("path", "")))
        if not path.exists():
            return f"error: path not found: {args.get('path')}"
        if not path.is_file():
            return f"error: not a file: {args.get('path')}"
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        offset = int(args.get("offset") or 0)
        limit = args.get("limit")
        if offset:
            lines = lines[offset:]
        if limit is not None:
            lines = lines[: int(limit)]
        return "\n".join(lines)
    if name == "write":
        path = resolve_workspace_path(workspace, str(args.get("path", "")))
        path.parent.mkdir(parents=True, exist_ok=True)
        content = str(args.get("content", ""))
        path.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} bytes to {relative_to_workspace(workspace, path)}"
    if name == "edit":
        path = resolve_workspace_path(workspace, str(args.get("path", "")))
        if not path.exists():
            return f"error: path not found: {args.get('path')}"
        text = path.read_text(encoding="utf-8", errors="replace")
        old = str(args.get("old_string", ""))
        new = str(args.get("new_string", ""))
        replace_all = bool(args.get("replace_all", False))
        count = text.count(old)
        if count == 0:
            return "error: old_string not found"
        if count > 1 and not replace_all:
            return f"error: old_string occurs {count} times; set replace_all=true"
        path.write_text(text.replace(old, new) if replace_all else text.replace(old, new, 1), encoding="utf-8")
        return f"edited {relative_to_workspace(workspace, path)}"
    if name == "bash":
        cmd = str(args.get("cmd", ""))
        timeout = int(args.get("timeout_sec") or 120)
        proc = subprocess.run(
            ["bash", "-lc", cmd],
            cwd=str(workspace),
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        return (
            f"exit={proc.returncode}\n"
            f"stdout:\n{proc.stdout}"
            + (f"\nstderr:\n{proc.stderr}" if proc.stderr else "")
        )
    return f"error: unknown tool: {name}"


def resolve_workspace_path(workspace: Path, raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = workspace / path
    resolved = path.resolve()
    root = workspace.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as e:
        raise ValueError(f"path escapes workspace: {raw}") from e
    return resolved


def relative_to_workspace(workspace: Path, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(workspace.resolve()))
    except ValueError:
        return str(path)


def truncate_tool_output(text: str, cap: int = 12000) -> str:
    if len(text) <= cap:
        return text
    return text[: cap - 80] + f"\n... [truncated, {len(text)} chars total]"


if __name__ == "__main__":
    raise SystemExit(main())
