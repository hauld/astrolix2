"""Streamlit monitor for PDCA benchmark runs.

The app is intentionally read-only. It discovers benchmark workspaces, follows
their `.pdca/<session>` traces, and exposes the message flow, memory files,
Act decisions, external evaluations, and usage records that explain agent
behavior.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


RUN_DIR_RE = re.compile(
    r"^(?P<task>.+?)__(?P<method>[^_].*?)__(?P<stamp>\d{8}-\d{6})$"
)
CYCLE_RE = re.compile(r"cycle_(\d+)$")
SESSION_MEMORY_FILES = ("SESSION_MEMORY.md", "MEMORY.md")
CYCLE_MEMORY_FILES = ("CYCLE_MEMORY.md", "MEMORY.md")


@dataclass(frozen=True)
class RunInfo:
    workspace: Path
    task_id: str
    method: str
    stamp: str
    sessions: tuple[Path, ...]
    result: dict[str, Any] | None

    @property
    def label(self) -> str:
        score = ""
        if self.result:
            evaluation = self.result.get("evaluation") or {}
            overall = evaluation.get("overall")
            if isinstance(overall, (int, float)):
                score = f" | overall {overall:.3f}"
        return f"{self.stamp} | {self.task_id} | {self.method}{score}"

    @property
    def latest_session(self) -> Path | None:
        return self.sessions[-1] if self.sessions else None


def main() -> None:
    parser = argparse.ArgumentParser(prog="pdca-web")
    parser.add_argument("--root", default=".", help="Repository or benchmark root to scan.")
    parser.add_argument("--port", type=int, default=8501, help="Streamlit port.")
    args, passthrough = parser.parse_known_args()

    app_path = Path(__file__).resolve()
    from streamlit.web import bootstrap

    flag_options = {
        "server_headless": True,
        "server_port": args.port,
        "browser_gatherUsageStats": False,
    }
    bootstrap.load_config_options(flag_options)
    bootstrap.run(
        str(app_path),
        False,
        ["--root", args.root, *passthrough],
        flag_options,
    )


def streamlit_app() -> None:
    import streamlit as st

    st.set_page_config(page_title="PDCA Web", page_icon="PDCA", layout="wide")
    inject_css(st)

    app_args = parse_app_args()
    query_root = _query_arg("root") or app_args.root
    root = Path(query_root).expanduser().resolve()

    with st.sidebar:
        st.title("PDCA Web")
        root_text = st.text_input("Scan root", value=str(root))
        root = Path(root_text).expanduser().resolve()
        include_archived = st.checkbox("Include all benchmark_runs*", value=True)
        auto_refresh = st.toggle("Auto refresh", value=False)
        if auto_refresh:
            st.caption("Refreshes every 10 seconds while the page is open.")
            st_autorefresh(st, 10_000)

    runs = discover_runs(root, include_archived=include_archived)
    if not runs:
        st.warning(f"No PDCA benchmark runs found under {root}")
        return

    selected_label = st.sidebar.selectbox(
        "Run",
        options=[run.label for run in runs],
        index=0,
    )
    run = runs[[r.label for r in runs].index(selected_label)]
    session = choose_session(st, run)

    render_header(st, run, session)
    overview, flow, memory, prompts, eval_tab, usage, files = st.tabs(
        ["Overview", "Message Flow", "Memory", "Prompts", "Evaluation", "Usage", "Files"]
    )
    with overview:
        render_overview(st, run, session)
    with flow:
        render_flow(st, session)
    with memory:
        render_memory(st, session)
    with prompts:
        render_prompts(st, session)
    with eval_tab:
        render_evaluation(st, run, session)
    with usage:
        render_usage(st, session, run)
    with files:
        render_files(st, run, session)


def parse_app_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", default=".")
    args, _ = parser.parse_known_args()
    return args


def _query_arg(name: str) -> str | None:
    try:
        import streamlit as st

        value = st.query_params.get(name)
        if isinstance(value, list):
            return value[0] if value else None
        return value
    except Exception:
        return None


def st_autorefresh(st: Any, interval_ms: int) -> None:
    try:
        from streamlit_autorefresh import st_autorefresh as refresh

        refresh(interval=interval_ms, key="pdca_web_refresh")
    except Exception:
        st.caption("Install streamlit-autorefresh for timed refresh; use browser refresh for now.")


def inject_css(st: Any) -> None:
    st.markdown(
        """
        <style>
        .metric-card {
          border: 1px solid #d8dde5;
          border-radius: 8px;
          padding: 10px 12px;
          background: #fff;
        }
        .pdca-small { color: #5b6472; font-size: 0.86rem; }
        .tool-chip {
          display: inline-block;
          border: 1px solid #ccd3dd;
          border-radius: 999px;
          padding: 1px 8px;
          margin: 0 4px 4px 0;
          font-size: 0.78rem;
          color: #27313f;
          background: #f6f8fb;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def discover_runs(root: Path, include_archived: bool = True) -> list[RunInfo]:
    candidates: list[Path] = []
    roots = [root]
    if include_archived:
        roots.extend(sorted(p for p in root.glob("benchmark_runs*") if p.is_dir()))
    for base in roots:
        if is_run_workspace(base):
            candidates.append(base)
        for child in sorted(base.iterdir()) if base.exists() else []:
            if child.is_dir() and is_run_workspace(child):
                candidates.append(child)

    result_records = load_result_records(root)
    seen: set[Path] = set()
    runs: list[RunInfo] = []
    for workspace in candidates:
        resolved = workspace.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        parsed = parse_run_name(workspace.name)
        result = result_records.get(str(resolved))
        task_id = parsed.get("task") or str((result or {}).get("task_id") or "unknown")
        method = parsed.get("method") or str((result or {}).get("method") or "unknown")
        stamp = parsed.get("stamp") or workspace_mtime_stamp(workspace)
        sessions = tuple(sorted(discover_sessions(workspace)))
        runs.append(RunInfo(resolved, task_id, method, stamp, sessions, result))
    return sorted(runs, key=lambda r: (r.stamp, r.workspace.name), reverse=True)


def is_run_workspace(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / ".pdca").is_dir():
        return True
    return any((path / name).exists() for name in ("pdca_stdout.txt", "pdca_no_act_result.json", "single_loop_messages.jsonl"))


def discover_sessions(workspace: Path) -> list[Path]:
    root = workspace / ".pdca"
    if not root.exists():
        return []
    return [
        p
        for p in root.iterdir()
        if p.is_dir() and ((p / "goal.md").exists() or (p / "run_messages.jsonl").exists())
    ]


def parse_run_name(name: str) -> dict[str, str]:
    match = RUN_DIR_RE.match(name)
    return match.groupdict() if match else {}


def workspace_mtime_stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y%m%d-%H%M%S")


def load_result_records(root: Path) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    result_paths: set[Path] = set()
    bases = [root]
    if is_run_workspace(root):
        bases.append(root.parent)
    for base in bases:
        if not base.exists():
            continue
        result_paths.update(base.glob("benchmark_runs*/results*.jsonl"))
        result_paths.update(base.glob("*results*.jsonl"))
    for path in sorted(result_paths):
        for row in read_jsonl(path):
            workspace = row.get("workspace")
            if workspace:
                records[str(Path(workspace).expanduser().resolve())] = row
    if is_run_workspace(root):
        benchmark_result = root / "benchmark_result.json"
        if benchmark_result.exists():
            row = read_json(benchmark_result)
            workspace = row.get("workspace")
            if workspace:
                records[str(Path(workspace).expanduser().resolve())] = row
    else:
        for path in sorted(root.glob("benchmark_runs*/*/benchmark_result.json")):
            row = read_json(path)
            workspace = row.get("workspace")
            if workspace:
                records[str(Path(workspace).expanduser().resolve())] = row
    return records


def choose_session(st: Any, run: RunInfo) -> Path | None:
    if not run.sessions:
        return None
    if len(run.sessions) == 1:
        return run.sessions[0]
    labels = [p.name for p in run.sessions]
    choice = st.sidebar.selectbox("Session", labels, index=len(labels) - 1)
    return run.sessions[labels.index(choice)]


def render_header(st: Any, run: RunInfo, session: Path | None) -> None:
    st.title("PDCA Benchmark Monitor")
    st.caption(str(run.workspace))
    cols = st.columns(5)
    cols[0].metric("Task", run.task_id)
    cols[1].metric("Method", run.method)
    cols[2].metric("Session", session.name if session else "none")
    cols[3].metric("Cycles", str(len(list_cycles(session))))
    decision = ((run.result or {}).get("agent") or {}).get("final_decision", "unknown")
    cols[4].metric("Decision", str(decision))


def render_overview(st: Any, run: RunInfo, session: Path | None) -> None:
    result = run.result or {}
    evaluation = result.get("evaluation") or {}
    agent = result.get("agent") or {}
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Overall", format_num(evaluation.get("overall")))
    c2.metric("Quality", format_num(evaluation.get("quality")))
    c3.metric("Expertise", format_num(evaluation.get("expertise")))
    c4.metric("False success", str(result.get("false_success", "n/a")))

    st.subheader("Blocking Gaps")
    gaps = evaluation.get("blocking_gaps") or []
    if gaps:
        for gap in gaps:
            st.error(str(gap))
    else:
        st.success("No blocking gaps recorded.")

    st.subheader("Run Summary")
    st.json(
        {
            "workspace": str(run.workspace),
            "session": str(session) if session else "",
            "returncode": agent.get("returncode"),
            "elapsed_sec": agent.get("elapsed_sec"),
            "final_decision": agent.get("final_decision"),
            "timestamp": result.get("timestamp"),
        }
    )

    if session:
        goal = read_text(session / "goal.md")
        if goal:
            with st.expander("Goal", expanded=False):
                st.markdown(goal)


def render_flow(st: Any, session: Path | None) -> None:
    if not session:
        st.info("No PDCA session journal for this run.")
        return
    messages = read_jsonl(session / "run_messages.jsonl")
    if not messages:
        st.info("No run_messages.jsonl found.")
        return

    cycles = infer_message_cycles(messages)
    role_filter = st.multiselect(
        "Roles",
        ["system", "user", "assistant", "tool"],
        default=["user", "assistant", "tool"],
    )
    tool_filter = st.text_input("Tool name contains", value="")
    compact = st.checkbox("Compact content", value=True)

    stats = flow_stats(messages)
    st.markdown(
        " ".join(
            [
                f"<span class='tool-chip'>{k}: {v}</span>"
                for k, v in stats.items()
            ]
        ),
        unsafe_allow_html=True,
    )

    for idx, message in enumerate(messages):
        role = str(message.get("role", "unknown"))
        if role not in role_filter:
            continue
        tool_names = [tc.get("function", {}).get("name", "") for tc in message.get("tool_calls") or []]
        if tool_filter and not any(tool_filter.lower() in name.lower() for name in tool_names):
            if tool_filter.lower() not in str(message.get("content", "")).lower():
                continue
        title = f"#{idx:03d} C{cycles[idx]} {role}"
        if tool_names:
            title += " -> " + ", ".join(tool_names)
        if message.get("tool_call_id"):
            title += f" [{message.get('tool_call_id')}]"
        with st.expander(title, expanded=idx > max(0, len(messages) - 8)):
            render_message(st, message, compact=compact)


def render_message(st: Any, message: dict[str, Any], compact: bool) -> None:
    content = str(message.get("content") or "")
    if compact and len(content) > 2400:
        st.text(content[:2400] + f"\n... [{len(content)} chars total]")
    else:
        st.text(content)
    tool_calls = message.get("tool_calls") or []
    if tool_calls:
        rows = []
        for tc in tool_calls:
            fn = tc.get("function", {})
            rows.append(
                {
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", ""),
                }
            )
        st.dataframe(display_rows(rows), width="stretch", hide_index=True)


def infer_message_cycles(messages: list[dict[str, Any]]) -> list[int]:
    cycle = 1
    out: list[int] = []
    for message in messages:
        text = str(message.get("content") or "")
        match = re.search(r"Now begin cycle (\d+)/", text)
        out.append(cycle)
        if match:
            cycle = int(match.group(1))
    return out


def flow_stats(messages: list[dict[str, Any]]) -> dict[str, int]:
    stats = {"messages": len(messages), "assistant": 0, "tool_results": 0, "tool_calls": 0}
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            stats["assistant"] += 1
        if role == "tool":
            stats["tool_results"] += 1
        stats["tool_calls"] += len(message.get("tool_calls") or [])
    return stats


def render_memory(st: Any, session: Path | None) -> None:
    if not session:
        st.info("No PDCA session memory for this run.")
        return
    cycle_ids = list_cycles(session)
    options = ["SESSION"] + [f"cycle_{cid}" for cid in cycle_ids]
    choice = st.radio("Memory scope", options, horizontal=True)
    if choice == "SESSION":
        path = first_existing(session, SESSION_MEMORY_FILES)
        st.caption(str(path.relative_to(session)) if path else "SESSION_MEMORY.md")
        st.markdown(read_text(path) if path else "_No session memory file found._")
        return
    cycle_dir = session / choice
    path = first_existing(cycle_dir, CYCLE_MEMORY_FILES)
    st.caption(str(path.relative_to(session)) if path else f"{choice}/CYCLE_MEMORY.md")
    st.markdown(read_text(path) if path else f"_No cycle memory file found for {choice}._")


def render_prompts(st: Any, session: Path | None) -> None:
    if not session:
        st.info("No prompts available.")
        return
    messages = read_jsonl(session / "run_messages.jsonl")
    systems = [m for m in messages if m.get("role") == "system"]
    users = [m for m in messages if m.get("role") == "user"]
    st.subheader("Inner System Prompts")
    for i, message in enumerate(systems, 1):
        with st.expander(f"Inner system {i}", expanded=i == 1):
            st.text(str(message.get("content") or ""))

    st.subheader("Act/Steering System Prompts")
    act_prompt_rows = act_prompt_messages(session)
    if not act_prompt_rows:
        st.caption("No act_messages.jsonl or act.json files found for steering prompts.")
    for row in act_prompt_rows:
        with st.expander(row["label"], expanded=row["expanded"]):
            st.text(row["content"])

    st.subheader("Cycle Steering User Messages")
    for i, message in enumerate(users, 1):
        text = str(message.get("content") or "")
        label = f"User {i}"
        if "done" in text and "Now begin cycle" in text:
            label += " (cycle steering)"
        with st.expander(label, expanded=i == len(users)):
            st.text(text)


def act_prompt_messages(session: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cycles = list_cycles(session)
    latest = cycles[-1] if cycles else None
    for cid in cycles:
        cycle_dir = session / f"cycle_{cid}"
        messages = read_jsonl(cycle_dir / "act_messages.jsonl")
        system_messages = [m for m in messages if m.get("role") == "system"]
        user_messages = [m for m in messages if m.get("role") == "user"]
        if system_messages:
            for idx, message in enumerate(system_messages, 1):
                rows.append(
                    {
                        "label": f"Cycle {cid} Act system {idx}",
                        "content": str(message.get("content") or ""),
                        "expanded": cid == latest and idx == 1,
                    }
                )
        elif (cycle_dir / "act.json").exists():
            rows.append(
                {
                    "label": f"Cycle {cid} Act system (reconstructed)",
                    "content": reconstructed_steering_system(session, cid),
                    "expanded": cid == latest,
                }
            )
        for idx, message in enumerate(user_messages, 1):
            rows.append(
                {
                    "label": f"Cycle {cid} Act user payload {idx}",
                    "content": str(message.get("content") or ""),
                    "expanded": False,
                }
            )
    return rows


def reconstructed_steering_system(session: Path, cycle_id: int) -> str:
    try:
        from pdca_agent.orchestrator import STEERING_SYSTEM
    except Exception as exc:
        return f"Could not import STEERING_SYSTEM: {type(exc).__name__}: {exc}"

    cycle_dir = session / f"cycle_{cycle_id}"
    workspace_dir = session.parent.parent
    return (
        STEERING_SYSTEM
        .replace("{cycle_id}", str(cycle_id))
        .replace("{cycle_dir}", str(cycle_dir))
        .replace("{session_dir}", str(session))
        .replace("{session_id}", session.name)
        .replace("{workspace_dir}", str(workspace_dir))
    )


def render_evaluation(st: Any, run: RunInfo, session: Path | None) -> None:
    result_eval = (run.result or {}).get("evaluation")
    render_evaluation_trend(st, run, session)

    if result_eval:
        st.subheader("Final Benchmark Evaluation")
        render_eval_payload(st, result_eval)

    if session:
        st.subheader("Per-Cycle External Eval")
        for cid in list_cycles(session):
            path = session / f"cycle_{cid}" / "external_eval.json"
            act_path = session / f"cycle_{cid}" / "act.json"
            with st.expander(f"Cycle {cid}", expanded=cid == list_cycles(session)[-1]):
                if path.exists():
                    render_eval_payload(st, read_json(path))
                else:
                    st.caption("No external_eval.json")
                if act_path.exists():
                    st.markdown("Act decision")
                    st.json(read_json(act_path))


def render_evaluation_trend(st: Any, run: RunInfo, session: Path | None) -> None:
    rows = evaluation_trend_rows(run, session)
    if not rows:
        return

    st.subheader("Evaluation Trend")
    try:
        import altair as alt
        import pandas as pd

        metric_keys = ("overall", "validity", "quality", "expertise", "combined_score", "judge_score")
        long_rows = []
        for row in rows:
            for key in metric_keys:
                value = row.get(key)
                if isinstance(value, (int, float)):
                    long_rows.append(
                        {
                            "step": row["step"],
                            "step_label": row["step_label"],
                            "metric": key,
                            "score": float(value),
                            "blocking_gaps": row["blocking_gaps"],
                        }
                    )
        if long_rows:
            df = pd.DataFrame(long_rows)
            chart = (
                alt.Chart(df)
                .mark_line(point=True)
                .encode(
                    x=alt.X("step_label:N", title="Run step", sort=None),
                    y=alt.Y("score:Q", title="Score", scale=alt.Scale(domain=[0, 1])),
                    color=alt.Color("metric:N", title="Metric"),
                    tooltip=[
                        alt.Tooltip("step_label:N", title="Step"),
                        alt.Tooltip("metric:N", title="Metric"),
                        alt.Tooltip("score:Q", title="Score", format=".3f"),
                        alt.Tooltip("blocking_gaps:Q", title="Blocking gaps"),
                    ],
                )
                .properties(height=300)
            )
            st.altair_chart(chart, width="stretch")
    except Exception as exc:
        st.caption(f"Could not render trend chart: {type(exc).__name__}: {exc}")

    st.dataframe(display_rows(rows), width="stretch", hide_index=True)


def evaluation_trend_rows(run: RunInfo, session: Path | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if session:
        for cid in list_cycles(session):
            path = session / f"cycle_{cid}" / "external_eval.json"
            if not path.exists():
                continue
            payload = read_json(path)
            rows.append(evaluation_trend_row(cid, f"Cycle {cid}", payload))

    final_eval = (run.result or {}).get("evaluation")
    if isinstance(final_eval, dict):
        step = (max((row["step"] for row in rows), default=0) + 1)
        rows.append(evaluation_trend_row(step, "Final", final_eval))
    return rows


def evaluation_trend_row(step: int, label: str, payload: dict[str, Any]) -> dict[str, Any]:
    judge = payload.get("judge") if isinstance(payload.get("judge"), dict) else {}
    row: dict[str, Any] = {
        "step": step,
        "step_label": label,
        "overall": numeric_or_none(payload.get("overall")),
        "validity": numeric_or_none(payload.get("validity")),
        "quality": numeric_or_none(payload.get("quality")),
        "expertise": numeric_or_none(payload.get("expertise")),
        "combined_score": numeric_or_none(payload.get("combined_score")),
        "judge_score": numeric_or_none(judge.get("judge_score") if judge else None),
        "blocking_gaps": len(payload.get("blocking_gaps") or []),
    }
    return row


def render_eval_payload(st: Any, payload: dict[str, Any]) -> None:
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Overall", format_num(payload.get("overall")))
    c2.metric("Validity", format_num(payload.get("validity")))
    c3.metric("Quality", format_num(payload.get("quality")))
    c4.metric("Expertise", format_num(payload.get("expertise")))
    checks = payload.get("checks")
    if isinstance(checks, dict):
        st.dataframe(
            display_rows({"check": key, "value": value} for key, value in checks.items()),
            width="stretch",
            hide_index=True,
        )
    gaps = payload.get("blocking_gaps") or []
    for gap in gaps:
        st.error(str(gap))
    judge = payload.get("judge")
    if judge:
        with st.expander("Judge", expanded=False):
            st.json(judge)
    trace = payload.get("trace")
    if trace:
        with st.expander("Trace", expanded=False):
            st.json(trace)


def render_usage(st: Any, session: Path | None, run: RunInfo) -> None:
    records = usage_records_for_run(session, run)
    if not records and run.result:
        usage = ((run.result.get("agent") or {}).get("llm_usage") or {})
        render_usage_summary(st, usage)
        return
    if not records:
        st.info("No usage records found.")
        return
    records = [normalize_usage_record(record) for record in records]
    summary = summarize_usage(records)
    cols = st.columns(5)
    cols[0].metric("Calls", summary["calls"])
    cols[1].metric("Prompt tokens", summary["prompt_tokens"])
    cols[2].metric("Completion tokens", summary["completion_tokens"])
    cols[3].metric("Total tokens", summary["total_tokens"])
    cols[4].metric("Message chars", summary["message_chars"])
    render_usage_charts(st, records)
    st.subheader("Usage Records")
    st.dataframe(display_rows(records), width="stretch", hide_index=True)

    phase_rows = []
    for phase, bucket in summary["by_phase"].items():
        phase_rows.append({"phase": phase, **bucket})
    if phase_rows:
        st.subheader("By Phase")
        st.dataframe(display_rows(phase_rows), width="stretch", hide_index=True)


def render_usage_summary(st: Any, summary: dict[str, Any]) -> None:
    if not summary:
        st.info("No usage records found.")
        return
    cols = st.columns(5)
    cols[0].metric("Calls", summary.get("calls", "n/a"))
    cols[1].metric("Prompt tokens", summary.get("prompt_tokens", "n/a"))
    cols[2].metric("Completion tokens", summary.get("completion_tokens", "n/a"))
    cols[3].metric("Total tokens", summary.get("total_tokens", "n/a"))
    cols[4].metric("Message chars", summary.get("message_chars", "n/a"))
    st.json(summary)


def usage_records_for_run(session: Path | None, run: RunInfo) -> list[dict[str, Any]]:
    records = usage_records_for_session(session)
    if records:
        return records
    single_loop_usage = run.workspace / "single_loop_usage.jsonl"
    if single_loop_usage.exists():
        return read_jsonl(single_loop_usage)
    return []


def usage_records_for_session(session: Path | None) -> list[dict[str, Any]]:
    if not session:
        return []
    root_usage = session / "llm_usage.jsonl"
    if root_usage.exists():
        return read_jsonl(root_usage)
    records: list[dict[str, Any]] = []
    for cid in list_cycles(session):
        records.extend(read_jsonl(session / f"cycle_{cid}" / "llm_usage.jsonl"))
    return records


def render_usage_charts(st: Any, records: list[dict[str, Any]]) -> None:
    rows = usage_chart_rows(records)
    if not rows:
        return
    try:
        import altair as alt
        import pandas as pd

        df = pd.DataFrame(rows)
        st.subheader("Usage Trend")
        if any(row.get("token_source") == "estimate_legacy" for row in rows):
            st.caption("Some token values are estimated from message characters for legacy records without token usage.")

        cumulative = (
            alt.Chart(df)
            .mark_line(point=True)
            .encode(
                x=alt.X("call_index:Q", title="LLM call"),
                y=alt.Y("cumulative_total_tokens:Q", title="Cumulative tokens"),
                color=alt.Color("phase:N", title="Phase"),
                tooltip=[
                    alt.Tooltip("call_index:Q", title="Call"),
                    alt.Tooltip("cycle_id:N", title="Cycle"),
                    alt.Tooltip("turn:N", title="Turn"),
                    alt.Tooltip("phase:N", title="Phase"),
                    alt.Tooltip("total_tokens:Q", title="Tokens"),
                    alt.Tooltip("cumulative_total_tokens:Q", title="Cumulative tokens"),
                    alt.Tooltip("message_chars:Q", title="Message chars"),
                ],
            )
            .properties(height=260)
        )
        st.altair_chart(cumulative, width="stretch")

        cycle_tokens = (
            alt.Chart(df)
            .mark_bar()
            .encode(
                x=alt.X("cycle_label:N", title="Cycle", sort=None),
                y=alt.Y("sum(total_tokens):Q", title="Tokens"),
                color=alt.Color("phase:N", title="Phase"),
                tooltip=[
                    alt.Tooltip("cycle_label:N", title="Cycle"),
                    alt.Tooltip("phase:N", title="Phase"),
                    alt.Tooltip("sum(total_tokens):Q", title="Tokens"),
                    alt.Tooltip("sum(message_chars):Q", title="Message chars"),
                ],
            )
            .properties(height=260)
        )
        turn_tokens = (
            alt.Chart(df)
            .mark_circle(size=70)
            .encode(
                x=alt.X("turn:Q", title="Turn within phase/cycle"),
                y=alt.Y("total_tokens:Q", title="Tokens per call"),
                color=alt.Color("phase:N", title="Phase"),
                column=alt.Column("cycle_label:N", title="Cycle"),
                tooltip=[
                    alt.Tooltip("cycle_label:N", title="Cycle"),
                    alt.Tooltip("turn:Q", title="Turn"),
                    alt.Tooltip("phase:N", title="Phase"),
                    alt.Tooltip("total_tokens:Q", title="Tokens"),
                    alt.Tooltip("prompt_tokens:Q", title="Prompt"),
                    alt.Tooltip("completion_tokens:Q", title="Completion"),
                ],
            )
            .properties(height=220)
            .resolve_scale(x="independent")
        )
        left, right = st.columns(2)
        left.altair_chart(cycle_tokens, width="stretch")
        right.altair_chart(turn_tokens, width="stretch")
    except Exception as exc:
        st.caption(f"Could not render usage charts: {type(exc).__name__}: {exc}")


def usage_chart_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cumulative = 0
    for idx, record in enumerate(records, 1):
        normalized = normalize_usage_record(record)
        cycle_id = normalized.get("cycle_id")
        turn = normalized.get("turn")
        total_tokens = int(normalized.get("total_tokens") or 0)
        cumulative += total_tokens
        rows.append(
            {
                "call_index": idx,
                "cycle_id": cycle_id if cycle_id is not None else "n/a",
                "cycle_label": f"Cycle {cycle_id}" if cycle_id is not None else "No cycle",
                "turn": int(turn) if isinstance(turn, (int, float)) else idx,
                "phase": str(normalized.get("phase") or "unknown"),
                "model": str(normalized.get("model") or "unknown"),
                "prompt_tokens": int(normalized.get("prompt_tokens") or 0),
                "completion_tokens": int(normalized.get("completion_tokens") or 0),
                "total_tokens": total_tokens,
                "cumulative_total_tokens": cumulative,
                "message_chars": int(normalized.get("message_chars") or 0),
                "message_count": int(normalized.get("message_count") or 0),
                "token_source": str(normalized.get("token_source") or "usage"),
            }
        )
    return rows


def render_files(st: Any, run: RunInfo, session: Path | None) -> None:
    st.subheader("Workspace Files")
    max_files = st.slider("Max files", min_value=20, max_value=500, value=120, step=20)
    rows = []
    for path in sorted(run.workspace.rglob("*")):
        if len(rows) >= max_files:
            break
        if path.is_file():
            rows.append(
                {
                    "path": str(path.relative_to(run.workspace)),
                    "bytes": path.stat().st_size,
                    "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
                }
            )
    st.dataframe(display_rows(rows), width="stretch", hide_index=True)

    text_files = [
        p
        for p in run.workspace.rglob("*")
        if p.is_file() and p.suffix.lower() in {".txt", ".md", ".json", ".jsonl", ".py"}
    ]
    if text_files:
        labels = [str(p.relative_to(run.workspace)) for p in sorted(text_files)]
        choice = st.selectbox("Preview text file", labels)
        path = run.workspace / choice
        st.text(read_text(path)[:20000])


def list_cycles(session: Path | None) -> list[int]:
    if not session or not session.exists():
        return []
    ids: list[int] = []
    for path in session.iterdir():
        match = CYCLE_RE.match(path.name)
        if match and path.is_dir():
            ids.append(int(match.group(1)))
    return sorted(ids)


def first_existing(root: Path, names: tuple[str, ...]) -> Path | None:
    for name in names:
        path = root / name
        if path.exists():
            return path
    return None


def read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "path": str(path)}


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            rows.append({"role": "parse_error", "content": f"{path}:{line_no}: {exc}"})
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def read_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def display_rows(rows: Any) -> list[dict[str, str]]:
    """Return Arrow-safe rows for Streamlit dataframes.

    Benchmark payloads often mix booleans, integers, floats, dicts, and lists in
    the same logical column. PyArrow requires a stable column type, so the UI
    renders inspection tables as strings and keeps numeric summaries in metrics.
    """
    out: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            out.append({"value": display_value(row)})
            continue
        out.append({str(key): display_value(value) for key, value in row.items()})
    return out


def display_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except TypeError:
            return str(value)
    return str(value)


def summarize_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "calls": len(records),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "message_chars": 0,
        "by_phase": {},
    }
    for record in records:
        record = normalize_usage_record(record)
        phase = str(record.get("phase") or "unknown")
        bucket = out["by_phase"].setdefault(
            phase,
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "message_chars": 0},
        )
        bucket["calls"] += 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens", "message_chars"):
            value = record.get(key)
            if isinstance(value, (int, float)):
                out[key] += int(value)
                bucket[key] += int(value)
    return out


def normalize_usage_record(record: dict[str, Any]) -> dict[str, Any]:
    out = dict(record)
    message_chars = int(out.get("message_chars") or 0)
    prompt = _usage_record_token(out, "prompt_tokens")
    completion = _usage_record_token(out, "completion_tokens")
    total = _usage_record_token(out, "total_tokens")
    estimated = False
    if prompt is None:
        prompt = int(message_chars / 4)
        estimated = True
    if completion is None:
        completion = 0
        estimated = True
    if total is None:
        total = prompt + completion
        estimated = True
    out["prompt_tokens"] = prompt
    out["completion_tokens"] = completion
    out["total_tokens"] = total
    if estimated and not out.get("token_source"):
        out["token_source"] = "estimate_legacy"
    return out


def _usage_record_token(record: dict[str, Any], key: str) -> int | None:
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


def format_num(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, int):
        return str(value)
    return "n/a"


def numeric_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


if __name__ == "__main__":
    streamlit_app()
