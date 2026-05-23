"""Inner loop (Plan + Do + Check) and outer loop (Act).

Inner loop: one OpenAI session, all 6 tools live, sub-loops via tool calls.
Outer loop: fresh session, narrow tools, decides standardize/adjust/abandon.

State lives on disk (session dir + JSONL). In-memory state is reconstructed
from the journal on every turn.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .session import (
    Journal,
    SessionDir,
    MODEL_CONTEXT_TOKENS,
    _DEFAULT_CONTEXT_TOKENS,
    _find_steering_boundaries,
    estimate_tokens,
    has_unfulfilled_tool_calls,
    view_for_llm,
)
from .tools import (
    INNER_TOOLS,
    ACT_TOOLS,
    CycleState,
    Dispatcher,
)


# Default model — configurable via Orchestrator(...).


def _load_prompt(relative_path: str) -> str:
    path = Path(__file__).with_name("prompts") / relative_path
    return path.read_text(encoding="utf-8")

DEFAULT_MODEL = "gpt-4o-mini"

INNER_SYSTEM_TEMPLATE = _load_prompt("current/inner_system.md")

COMPACT_SYSTEM = _load_prompt("current/compact_system.md")

STEERING_SYSTEM = _load_prompt("current/steering_system.md")
@dataclass
class Orchestrator:
    session: SessionDir
    client: Any  # openai.OpenAI instance
    model: str = DEFAULT_MODEL
    max_cycles: int = 10
    max_inner_turns: int = 36
    max_act_turns: int = 12
    workspace_dir: Path = field(default_factory=Path.cwd)
    on_event: Callable[[str, dict[str, Any]], None] | None = field(default=None)
    eval_fn: Callable[[Path], dict[str, Any]] | None = field(default=None)

    # ---- public API --------------------------------------------------------

    def run(self) -> dict[str, Any]:
        """Run cycles until complete, abandon, or max_cycles."""
        return self._run_continuous()

    def next_cycle_id(self) -> int:
        return self._next_cycle_id()

    def _emit(self, event: str, **payload: Any) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event, payload)
            except Exception:
                pass

    def _chat_completion_create(
        self,
        *,
        cycle_id: int,
        phase: str,
        **kwargs: Any,
    ) -> Any:
        """Retry transient backend failures without hiding permanent errors."""
        delays = (2.0, 5.0, 10.0)
        for attempt in range(1, len(delays) + 2):
            try:
                return self.client.chat.completions.create(**kwargs)
            except Exception as e:
                if attempt > len(delays) or not _is_transient_llm_error(e):
                    raise
                delay = delays[attempt - 1]
                self._emit(
                    "info",
                    message=(
                        f"Transient LLM error during {phase} cycle {cycle_id}; "
                        f"retrying in {delay:g}s ({attempt}/{len(delays)}): "
                        f"{type(e).__name__}: {_short(str(e), 240)}"
                    ),
                )
                time.sleep(delay)

    # ---- continuous context architecture -----------------------------------
    def _ensure_cycle_memory(self, cycle_id: int) -> None:
        cdir = self.session.cycle_dir(cycle_id)
        mem_path = cdir / "CYCLE_MEMORY.md"
        tasks_path = cdir / "tasks.json"
        selfcheck_path = cdir / "selfcheck.json"

        if not mem_path.exists():
            mem_path.write_text(
                "# CYCLE MEMORY\n\n"
                "## Hypothesis\n\n"
                "## Analysis\n\n"
                "## SYSTEM ENVIRONMENT\n\n"
            )
        if not tasks_path.exists():
            tasks_path.write_text(
                json.dumps({"tasks": []}, indent=2) + "\n",
                encoding="utf-8",
            )
        if not selfcheck_path.exists():
            selfcheck_path.write_text(
                json.dumps({"checks": []}, indent=2) + "\n",
                encoding="utf-8",
            )
    def _ensure_session_memory(self) -> Path:
        path = self.session.root / "SESSION_MEMORY.md"
        if not path.exists():
            path.write_text(
                "# SESSION MEMORY\n\n"
                "## Goal\n\n"
                f"{self.session.read_goal()}\n\n"
                "## SYSTEM ENVIRONMENT\n\n"
                "<!-- PDCA:SESSION_ENV_BEGIN -->\n"
                "<!-- PDCA:SESSION_ENV_END -->\n\n"
                "## Cycle Transitions\n\n"
                "<!-- PDCA:CYCLE_TRANSITIONS_BEGIN -->\n"
                "<!-- PDCA:CYCLE_TRANSITIONS_END -->\n",
                encoding="utf-8",
            )
        else:
            self._normalize_session_memory()
        return path

    def _normalize_session_memory(self) -> None:
        path = self.session.root / "SESSION_MEMORY.md"
        if not path.exists():
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        if "<!-- PDCA:" not in text and "## Cycle Transitions" not in text:
            return
        goal_match = re.search(
            r"## Goal\s*\n(?P<goal>.*?)(?=\n## SYSTEM ENVIRONMENT|\n## Cycle Transitions|\Z)",
            text,
            flags=re.S,
        )
        goal = goal_match.group("goal").strip() if goal_match else self.session.read_goal().strip()

        env_lines: list[str] = []
        for match in re.finditer(
            r"<!-- PDCA:SESSION_ENV_BEGIN -->(?P<body>.*?)<!-- PDCA:SESSION_ENV_END -->",
            text,
            flags=re.S,
        ):
            for line in match.group("body").splitlines():
                stripped = line.strip()
                if stripped and stripped not in env_lines:
                    env_lines.append(stripped)

        cycle_blocks: dict[int, str] = {}
        anchored_re = r"<!-- PDCA:CYCLE_(?P<id>\d+)_BEGIN -->.*?<!-- PDCA:CYCLE_(?P=id)_END -->"
        for match in re.finditer(anchored_re, text, flags=re.S):
            cycle_blocks[int(match.group("id"))] = match.group(0).strip()

        stripped_text = re.sub(anchored_re, "", text, flags=re.S)
        for match in re.finditer(
            r"(?m)^### Cycle (?P<id>\d+)\s*\n(?P<body>.*?)(?=^### Cycle \d+\s*$|^## |\Z)",
            stripped_text,
            flags=re.S,
        ):
            cid = int(match.group("id"))
            block = f"<!-- PDCA:CYCLE_{cid}_BEGIN -->\n{match.group(0).strip()}\n<!-- PDCA:CYCLE_{cid}_END -->"
            cycle_blocks.setdefault(cid, block)

        normalized = (
            "# SESSION MEMORY\n\n"
            "## Goal\n\n"
            f"{goal}\n\n"
            "## SYSTEM ENVIRONMENT\n\n"
            "<!-- PDCA:SESSION_ENV_BEGIN -->\n"
            + ("\n".join(env_lines) + "\n" if env_lines else "")
            + "<!-- PDCA:SESSION_ENV_END -->\n\n"
            "## Cycle Transitions\n\n"
            "<!-- PDCA:CYCLE_TRANSITIONS_BEGIN -->\n"
        )
        if cycle_blocks:
            normalized += "\n\n".join(cycle_blocks[cid] for cid in sorted(cycle_blocks)) + "\n"
        normalized += "<!-- PDCA:CYCLE_TRANSITIONS_END -->\n"
        if normalized != text:
            path.write_text(normalized, encoding="utf-8")

    def _run_continuous(self) -> dict[str, Any]:
        """Single messages list across all cycles; steering replaces the Act loop."""
        run_journal = Journal(self.session.root / "run_messages.jsonl")

        if not run_journal.replay():
            cdir1 = self.session.cycle_dir(1)
            sys_msg = {
                "role": "system",
                "content": INNER_SYSTEM_TEMPLATE.format(
                    session_dir=self.session.root,
                    session_id=str(self.session.root).removeprefix(".pdca/").removeprefix(".pdca"),
                    workspace_dir=self.workspace_dir,
                    cycle_id=1,
                    max_cycles=self.max_cycles,
                    max_inner_turns=self.max_inner_turns,
                    soft_close_turn=max(self.max_inner_turns - 3, 1),
                    goal=self.session.read_goal(),
                    cycle_dir=_rel_to_cwd(cdir1),
                ),
            }
            run_journal.append(sys_msg)
            run_journal.append({
                "role": "user",
                "content": f"Begin cycle 1 of {self.max_cycles}. {self.session.read_goal()}",
            })

        final_act: dict[str, Any] = {"decision": "max_cycles_reached"}
        final_cid = 1

        for _ in range(self.max_cycles):
            cycle_id = self.next_cycle_id()
            final_cid = cycle_id
            
            self._ensure_cycle_memory(cycle_id)

            self._emit("cycle_start", cycle_id=cycle_id)

            if not self.session.cycle_is_closed(cycle_id):
                self._run_inner_turns(run_journal, cycle_id)
            else:
                self._emit("info", message=f"cycle {cycle_id} already closed; skipping inner")

            external_eval = self._run_external_eval(cycle_id)
            act = self._generate_steering(cycle_id, external_eval)

            self._emit("cycle_end", cycle_id=cycle_id, act=act)

            final_act = act
            if act["decision"] in ("complete", "abandon"):
                break
            if cycle_id >= self.max_cycles:
                final_act = {**act, "decision": "max_cycles_reached"}
                break

            self._maybe_compress(run_journal)

            cdir_next = self.session.cycle_dir(cycle_id + 1)
            failure_type = act.get("failure_type") or ""
            type_tag = f" [{failure_type}]" if failure_type and failure_type != "none" else ""

            steering_msg = (
                f"[Cycle {cycle_id} done → {act['decision']}{type_tag}. "
                f"Now begin cycle {cycle_id + 1}/{self.max_cycles}. "
                f"Next cycle dir: {_rel_to_cwd(cdir_next)}/. "
                f"Next cycle CYCLE_MEMORY.md: {_rel_to_cwd(cdir_next / 'CYCLE_MEMORY.md')}. "
                f"Next cycle tasks.json: {_rel_to_cwd(cdir_next / 'tasks.json')}. "
                f"Next cycle selfcheck.json: {_rel_to_cwd(cdir_next / 'selfcheck.json')}. "
                "Use these exact paths; do not reconstruct session ids. "
                "This cycle starts with fresh tasks.json and selfcheck.json. "
                "First read the current-cycle files above, then create a small current-cycle task list "
                "and current-cycle selfchecks from this Act message, external-eval gaps, judge feedback, "
                "session memory, and current artifact state.]\n\n"
                + act["message"]
            )
            run_journal.append({"role": "user", "content": steering_msg})

        summary = {"final_decision": final_act.get("decision"), "final_cycle": final_cid}
        self._emit("run_end", summary=summary)
        return summary

    def _run_inner_turns(self, run_journal: Journal, cycle_id: int) -> None:
        """Run inner loop turns appended to the shared run journal."""
        self._emit("inner_start", cycle_id=cycle_id)
        cycle_state = CycleState(cycle_id=cycle_id)
        dispatcher = Dispatcher(
            self.session, cycle_state,
            allow_action_tools=True,
            workspace_dir=self.workspace_dir,
        )

        self._rehydrate_dispatcher(dispatcher, run_journal.replay())

        msgs = run_journal.replay()
        unfulfilled = has_unfulfilled_tool_calls(msgs)
        if unfulfilled:
            for tid in unfulfilled:
                run_journal.append({
                    "role": "tool",
                    "tool_call_id": tid,
                    "content": "error: orchestrator was interrupted. Treat as failed; reconsider.",
                })

        for turn in range(1, self.max_inner_turns + 1):
            remaining = self.max_inner_turns - turn + 1
            if remaining in {3, 1}:
                run_journal.append({
                    "role": "user",
                    "content": _inner_budget_guidance(turn, self.max_inner_turns, remaining),
                })

            view = _compress_old_tool_outputs(view_for_llm(run_journal, self.session))

            tool_choice: Any = "auto"
            resp = self._chat_completion_create(
                cycle_id=cycle_id,
                phase="inner",
                model=self.model,
                messages=view,
                tools=INNER_TOOLS,
                tool_choice=tool_choice,
            )
            self._record_llm_usage(cycle_id, "inner", resp, view)
            assistant = resp.choices[0].message
            asst_dict = _assistant_to_dict(assistant)
            run_journal.append(asst_dict)
            self._emit(
                "assistant_call",
                cycle_id=cycle_id, phase="inner",
                content=asst_dict.get("content"),
                tool_calls=asst_dict.get("tool_calls") or [],
            )

            if not asst_dict.get("tool_calls"):
                run_journal.append({
                    "role": "user",
                    "content": (
                        "Do not reply conversationally. Use a tool now. "
                        "If the artifact is not done, update cycle CYCLE_MEMORY.md, "
                        "tasks.json, and failed selfcheck.json fields with the current blocker. "
                        "If it is done, verify it and update selfcheck.json with passing evidence. "
                        "Then call finish_cycle."
                    ),
                })
                continue

            for tc in asst_dict["tool_calls"]:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError as e:
                    err = f"error: invalid JSON arguments: {e}"
                    run_journal.append({
                        "role": "tool", "tool_call_id": tc["id"],
                        "content": _prefix_meta(tc["id"], turn, self.max_inner_turns, err),
                    })
                    self._emit("tool_result", cycle_id=cycle_id, phase="inner",
                               name=name, call_id=tc["id"], output=err)
                    continue
                result = dispatcher.dispatch(tc["id"], name, args)
                run_journal.append({
                    "role": "tool", "tool_call_id": tc["id"],
                    "content": _prefix_meta(tc["id"], turn, self.max_inner_turns, result),
                })
                self._emit("tool_result", cycle_id=cycle_id, phase="inner",
                           name=name, call_id=tc["id"], args=args, output=result)
                if name == "finish_cycle" and cycle_state.finished is not None:
                    self._emit("inner_done", cycle_id=cycle_id, reason=cycle_state.finished)
                    return

    def _generate_steering(
        self, cycle_id: int, external_eval: dict[str, Any]
    ) -> dict[str, Any]:
        cycle_dir = self.session.cycle_dir(cycle_id)
        session_dir = self.session.root
        workspace_dir = self.workspace_dir
        act_path = cycle_dir / "act.json"
        act_journal = Journal(cycle_dir / "act_messages.jsonl")

        self._ensure_cycle_memory(cycle_id)
        self._ensure_session_memory()

        system_prompt = (
            STEERING_SYSTEM
            .replace("{cycle_id}", str(cycle_id))
            .replace("{cycle_dir}", str(cycle_dir))
            .replace("{session_dir}", str(session_dir))
            .replace("{session_id}", str(session_dir).removeprefix(".pdca/"))
            .replace("{workspace_dir}", str(workspace_dir))
        )

        payload = {
            "external_eval": external_eval,
            "deterministic_repair_targets": _external_eval_deterministic_details(external_eval),
            "completion_blockers": _derive_open_obligations(
                {},
                external_eval,
                {"decision": "complete", "next_hypothesis_seed": ""},
            ),
            "persistent_gap_count": _max_persistent_gap_count(self.session, cycle_id, external_eval),
            "judge_polish_allowed": self._judge_polish_allowed(cycle_id, external_eval),
        }

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]
        for message in messages:
            act_journal.append(message)

        dispatcher = Dispatcher(
            self.session,
            CycleState(cycle_id=cycle_id),
            allow_action_tools=False,
            workspace_dir=self.workspace_dir,
        )

        self._emit("act_start", cycle_id=cycle_id)

        final_act: dict[str, Any] = {}

        for turn in range(1, self.max_act_turns + 1):
            resp = self._chat_completion_create(
                cycle_id=cycle_id,
                phase="act",
                model=self.model,
                messages=messages,
                tools=ACT_TOOLS,
                tool_choice="auto",
            )

            self._record_llm_usage(cycle_id, "act", resp, messages)

            assistant = resp.choices[0].message
            asst_dict = _assistant_to_dict(assistant)
            messages.append(asst_dict)
            act_journal.append(asst_dict)

            tool_calls = asst_dict.get("tool_calls") or []

            if tool_calls:
                for tc in tool_calls:
                    name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"]["arguments"] or "{}")
                        result = dispatcher.dispatch(tc["id"], name, args)
                    except Exception as e:
                        result = f"error: {type(e).__name__}: {e}"

                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": _prefix_meta(tc["id"], turn, 7, result),
                    }
                    messages.append(tool_msg)
                    act_journal.append(tool_msg)

                    self._emit(
                        "tool_result",
                        cycle_id=cycle_id,
                        phase="act",
                        name=name,
                        call_id=tc["id"],
                        args=args if "args" in locals() else {},
                        output=result,
                    )
                continue

            content = (asst_dict.get("content") or "").strip()
            if content.startswith("```"):
                content = re.sub(r"^```[^\n]*\n?", "", content)
                content = re.sub(r"\n?```$", "", content.strip())

            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict):
                    final_act = parsed
            except json.JSONDecodeError:
                final_act = _load_json_file(act_path)

            break

        if not final_act:
            final_act = _load_json_file(act_path)

        if not final_act:
            final_act = {
                "decision": "adjust",
                "failure_type": "RECON_ONLY",
                "message": "ARTIFACT-FIRST: Act failed to persist a valid transition. Re-read cycle CYCLE_MEMORY.md, repair Check Results, then produce the artifact before verification.",
                "learnings": "Act phase failed to produce a valid act.json through primitive tools.",
                "workspace_state": "",
                "next_hypothesis_seed": "Repair cycle CYCLE_MEMORY.md Check Results and rerun Act.",
            }
            act_path.write_text(json.dumps(final_act, indent=2), encoding="utf-8")

        final_act = self._load_and_enforce_act_dict(cycle_id, final_act, external_eval)

        act_path.write_text(
            json.dumps(final_act, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self._normalize_session_memory()
        self._emit("act_decision", cycle_id=cycle_id, act=final_act)
        return final_act

    def _maybe_compress(self, run_journal: Journal) -> None:
        """Compress old cycle messages into a cursor+summary when nearing context limit.

        Uses the local token estimate only; no provider token-count endpoint is
        required. Compresses everything before the second-to-last steering
        boundary so the agent always has ≥2 full cycles in context. Incremental:
        new summary = summarize(old summary + new messages since last cursor).
        Journal is never modified.
        """
        all_messages = run_journal.replay()
        limit = MODEL_CONTEXT_TOKENS.get(self.model, _DEFAULT_CONTEXT_TOKENS)

        estimated = estimate_tokens(all_messages)
        if estimated < limit * 0.72:
            return

        # need ≥3 steering boundaries to compress (keep last 2 cycles in full)
        boundaries = _find_steering_boundaries(all_messages)
        if len(boundaries) < 3:
            return

        new_cursor = boundaries[-2]

        old_cursor = self.session.read_run_cursor()
        existing_summary = self.session.read_run_summary()
        if old_cursor is None:
            old_cursor = 1  # start after system message

        if new_cursor <= old_cursor:
            return  # nothing new to compress

        # build summarization input incrementally
        new_messages = all_messages[old_cursor:new_cursor]
        parts: list[str] = []
        if existing_summary:
            parts.append(f"[Prior compressed history]\n{existing_summary}")
            parts.append("[New cycles to incorporate into the summary]")
        parts.extend(
            f"{m.get('role')}: {str(m.get('content') or '')[:600]}"
            for m in new_messages
        )

        self._emit("compress_start", old_cursor=old_cursor, new_cursor=new_cursor,
                   messages_compressed=new_cursor - old_cursor)

        resp = self._chat_completion_create(
            cycle_id=0,
            phase="compact",
            model=self.model,
            messages=[
                {"role": "system", "content": COMPACT_SYSTEM},
                {"role": "user", "content": "\n\n".join(parts)},
            ],
        )
        new_summary = resp.choices[0].message.content or ""

        self.session.write_run_summary(new_summary)
        self.session.write_run_cursor(new_cursor)
        self._emit("compress_done", new_cursor=new_cursor, summary_chars=len(new_summary))

    # ---- helpers -----------------------------------------------------------

    def _next_cycle_id(self) -> int:
        latest = self.session.latest_cycle()
        if latest is None:
            return 1
        if not self.session.cycle_is_acted(latest):
            return latest
        return latest + 1

    def _run_external_eval(self, cycle_id: int) -> dict[str, Any]:
        if self.eval_fn is None:
            return {}
        cdir = self.session.cycle_dir(cycle_id)
        out_path = cdir / "external_eval.json"
        if out_path.exists():
            return _load_json_file(out_path)
        try:
            result = self.eval_fn(self.workspace_dir)
        except Exception as e:
            result = {"error": f"{type(e).__name__}: {e}"}
        if isinstance(result, dict) and result:
            out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
            return result
        return {}

    def _rehydrate_dispatcher(
        self, dispatcher: Dispatcher, messages: list[dict[str, Any]]
    ) -> None:
        """Reconstruct call_index from the journal on resume."""
        pending: dict[str, dict[str, Any]] = {}
        for m in messages:
            if m.get("role") == "assistant":
                for tc in (m.get("tool_calls") or []):
                    pending[tc["id"]] = {
                        "name": tc["function"]["name"],
                        "args_raw": tc["function"].get("arguments", "{}"),
                    }
            elif m.get("role") == "tool":
                tid = m.get("tool_call_id")
                if tid not in pending:
                    continue
                info = pending.pop(tid)
                name = info["name"]
                output = _strip_call_id_prefix(m.get("content", ""))
                intent = None
                tool_class = "do"
                if name == "read":
                    tool_class = "check"
                elif name == "bash":
                    try:
                        intent = json.loads(info["args_raw"]).get("intent")
                    except json.JSONDecodeError:
                        intent = None
                    tool_class = "check" if intent == "verify" else "do"
                elif name == "finish_cycle":
                    tool_class = "control"
                dispatcher.cycle.call_index[tid] = {
                    "tool_class": tool_class,
                    "name": name,
                    "intent": intent,
                    "output_text": output,
                }

    def _load_and_enforce_act(self, cycle_id: int) -> dict[str, Any]:
        cdir = self.session.cycle_dir(cycle_id)
        act_path = cdir / "act.json"
        act = self._load_act_payload(cycle_id, act_path)
        external_eval = _load_json_file(cdir / "external_eval.json")
        normalized = self._normalize_terminal_act(act, external_eval, cycle_id=cycle_id)
        if normalized != act:
            act_path.write_text(json.dumps(normalized, indent=2))
        return normalized

    def _load_and_enforce_act_dict(
        self, cycle_id: int, act: dict[str, Any], external_eval: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Normalize schema-adjacent Act fields without overriding the decision."""
        if external_eval is None:
            external_eval = _load_json_file(self.session.cycle_dir(cycle_id) / "external_eval.json")
        return self._normalize_terminal_act(act, external_eval, cycle_id=cycle_id)

    def _load_act_payload(self, cycle_id: int, act_path: Path) -> dict[str, Any]:
        raw = act_path.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            repaired = _repair_json_object_text(raw)
            if repaired is not None:
                err = _validate_act_payload(repaired)
                if err is None:
                    act_path.write_text(json.dumps(repaired, indent=2))
                    self._emit(
                        "info",
                        message=(
                            f"Repaired malformed act.json for cycle {cycle_id}: "
                            f"{type(e).__name__}: {e}"
                        ),
                    )
                    return repaired
            fallback = self._fallback_act_for_invalid_json(cycle_id, e, raw)
            act_path.write_text(json.dumps(fallback, indent=2))
            self._emit(
                "info",
                message=f"Replaced malformed act.json for cycle {cycle_id}: {e}",
            )
            return fallback
        if not isinstance(parsed, dict):
            fallback = self._fallback_act_for_invalid_json(
                cycle_id,
                ValueError("act.json root must be an object"),
                raw,
            )
            act_path.write_text(json.dumps(fallback, indent=2))
            return fallback
        err = _validate_act_payload(parsed)
        if err is not None:
            fallback = self._fallback_act_for_invalid_payload(cycle_id, err, parsed)
            act_path.write_text(json.dumps(fallback, indent=2))
            self._emit("info", message=f"Replaced invalid act payload for cycle {cycle_id}: {err}")
            return fallback
        return parsed

    def _fallback_act_for_invalid_json(
        self,
        cycle_id: int,
        error: Exception,
        raw: str,
    ) -> dict[str, Any]:
        cdir = self.session.cycle_dir(cycle_id)
        verdict = _load_json_file(cdir / "verdict.json")
        external_eval = _load_json_file(cdir / "external_eval.json")
        obligations = _derive_open_obligations(
            verdict,
            external_eval,
            {"decision": "adjust", "next_hypothesis_seed": ""},
        )
        first = obligations[0] if obligations else "Act wrote malformed JSON; retry the decision with valid act.json"
        return {
            "decision": "adjust",
            "learnings": (
                "Act produced malformed JSON, so the kernel preserved progress "
                f"with a safe adjust decision. Parse error: {type(error).__name__}: "
                f"{_short(str(error), 240)}. Raw act excerpt: {_short(raw, 500)}"
            ),
            "workspace_state": "",
            "next_hypothesis_seed": f"Repair before completion: {first}",
        }

    def _fallback_act_for_invalid_payload(
        self,
        cycle_id: int,
        error: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        cdir = self.session.cycle_dir(cycle_id)
        verdict = _load_json_file(cdir / "verdict.json")
        external_eval = _load_json_file(cdir / "external_eval.json")
        obligations = _derive_open_obligations(
            verdict,
            external_eval,
            {"decision": "adjust", "next_hypothesis_seed": ""},
        )
        first = obligations[0] if obligations else f"Act payload invalid: {error}"
        return {
            "decision": "adjust",
            "learnings": (
                "Act produced a syntactically valid but schema-invalid decision, "
                f"so the kernel preserved progress with a safe adjust decision. "
                f"Validation error: {error}. Payload excerpt: {_short(json.dumps(payload), 500)}"
            ),
            "workspace_state": "",
            "next_hypothesis_seed": f"Repair before completion: {first}",
        }

    def _normalize_terminal_act(
        self,
        act: dict[str, Any],
        external_eval: dict[str, Any] | None = None,
        cycle_id: int | None = None,
    ) -> dict[str, Any]:
        """Enforce only domain-agnostic terminal-decision invariants."""
        if (
            act.get("decision") == "standardize"
            and isinstance(external_eval, dict)
            and not _external_eval_objective_complete(external_eval)
        ):
            blockers = _derive_open_obligations(
                {},
                external_eval,
                {"decision": "complete", "next_hypothesis_seed": ""},
            )
            if blockers:
                failure_type = (
                    "STRUCT_GAPS"
                    if _external_eval_has_deterministic_gap(external_eval)
                    else "ANALYTICAL_WEAK"
                )
                first = blockers[0]
                return {
                    **act,
                    "decision": "adjust",
                    "failure_type": failure_type,
                    "message": (
                        f"Standardize is blocked because open obligations remain; "
                        f"converted to adjust. First blocker: {first}. "
                        f"Original message: {_short(str(act.get('message', '')), 500)}"
                    ),
                    "next_hypothesis_seed": act.get("next_hypothesis_seed")
                    or f"Repair before standardization: {first}",
                }

        if (
            act.get("decision") == "standardize"
            and isinstance(external_eval, dict)
            and _external_eval_objective_complete(external_eval)
        ):
            if cycle_id is not None and self._judge_polish_allowed(cycle_id, external_eval):
                return {
                    **act,
                    "decision": "adjust",
                    "failure_type": "ANALYTICAL_WEAK",
                    "message": _judge_polish_message(external_eval),
                    "next_hypothesis_seed": "Run one focused coherence-polish cycle for judge feedback after deterministic completion.",
                }
            return {
                **act,
                "decision": "complete",
                "failure_type": "none",
                "message": (
                    "Objective external evaluation is complete with no blocking gaps. "
                    "Converted standardize to complete because no judge polish cycle is available."
                ),
                "next_hypothesis_seed": "",
            }

        if act.get("decision") not in {"complete", "abandon"}:
            return act

        if act.get("decision") == "complete" and isinstance(external_eval, dict):
            if cycle_id is not None and self._judge_polish_allowed(cycle_id, external_eval):
                return {
                    **act,
                    "decision": "adjust",
                    "failure_type": "ANALYTICAL_WEAK",
                    "message": _judge_polish_message(external_eval),
                    "next_hypothesis_seed": "Run one focused coherence-polish cycle for judge feedback after deterministic completion.",
                }
            blockers = _derive_open_obligations(
                {},
                external_eval,
                {"decision": "complete", "next_hypothesis_seed": ""},
            )
            if blockers:
                failure_type = (
                    "STRUCT_GAPS"
                    if _external_eval_has_deterministic_gap(external_eval)
                    else "ANALYTICAL_WEAK"
                )
                first = blockers[0]
                return {
                    **act,
                    "decision": "adjust",
                    "failure_type": failure_type,
                    "message": (
                        f"computed_verdict cannot be complete because external evaluation still has blockers: "
                        f"{'; '.join(blockers[:5])}. PATCH EXISTING: repair the target artifact, then run "
                        "deterministic verification and update selfcheck.json from measured output."
                    ),
                    "next_hypothesis_seed": f"Repair before completion: {first}",
                }

        if not isinstance(act.get("next_hypothesis_seed"), str):
            act = {**act, "next_hypothesis_seed": ""}
        elif act["next_hypothesis_seed"].strip():
            act = {**act, "next_hypothesis_seed": ""}

        if isinstance(act.get("learnings"), str) and act["learnings"].strip():
            return act
        return {
            **act,
            "learnings": "Terminal decisions must include non-empty learnings.",
        }

    def _judge_polish_allowed(self, cycle_id: int, external_eval: dict[str, Any]) -> bool:
        if cycle_id >= self.max_cycles:
            return False
        if not _external_eval_objective_complete(external_eval):
            return False
        if not _judge_score_below(external_eval, 0.65):
            return False
        prior_polish_cycles = 0
        for prev_id in range(1, cycle_id):
            prev_eval = _load_json_file(self.session.cycle_dir(prev_id) / "external_eval.json")
            if _external_eval_objective_complete(prev_eval) and _judge_score_below(prev_eval, 0.65):
                prior_polish_cycles += 1
        return prior_polish_cycles < 1

    def _record_llm_usage(
        self,
        cycle_id: int,
        phase: str,
        response: Any,
        messages: list[dict[str, Any]],
    ) -> None:
        record = _llm_usage_record(
            phase=phase,
            cycle_id=cycle_id,
            response=response,
            messages=messages,
            fallback_model=self.model,
        )
        _append_llm_usage(self.session.cycle_dir(cycle_id) / "llm_usage.jsonl", record)
        _append_llm_usage(self.session.root / "llm_usage.jsonl", record)


def _assistant_to_dict(message: Any) -> dict[str, Any]:
    """Convert openai SDK message to JSON-serializable dict for the journal."""
    out: dict[str, Any] = {"role": "assistant", "content": message.content}
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            }
            for tc in tool_calls
        ]
    return out


def _llm_usage_record(
    *,
    phase: str,
    cycle_id: int,
    response: Any,
    messages: list[dict[str, Any]],
    fallback_model: str,
) -> dict[str, Any]:
    usage = _usage_to_dict(getattr(response, "usage", None))
    message_chars = sum(len(str(message.get("content") or "")) for message in messages)
    prompt_tokens = _usage_token_value(usage, "prompt_tokens", "input_tokens")
    completion_tokens = _usage_token_value(usage, "completion_tokens", "output_tokens")
    token_source = "provider"
    if prompt_tokens is None:
        prompt_tokens = estimate_tokens(messages)
        token_source = "estimate"
    if completion_tokens is None:
        completion_tokens = _estimate_response_completion_tokens(response)
        token_source = "estimate"
    total_tokens = _usage_token_value(usage, "total_tokens")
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
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "cycle_id": cycle_id,
        "phase": phase,
        "model": getattr(response, "model", None) or fallback_model,
        "response_id": getattr(response, "id", ""),
        "usage": usage,
        "token_source": token_source,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "message_count": len(messages),
        "message_chars": message_chars,
    }


def _usage_token_value(usage: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return None


def _estimate_response_completion_tokens(response: Any) -> int:
    try:
        choices = getattr(response, "choices", None) or []
        if not choices:
            return 0
        message = getattr(choices[0], "message", None)
        if message is None:
            return 0
        return estimate_tokens([_assistant_to_dict(message)])
    except Exception:
        return 0


def _usage_to_dict(usage: Any) -> dict[str, Any]:
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return _json_safe(dict(usage))
    for attr in ("model_dump", "dict"):
        fn = getattr(usage, attr, None)
        if callable(fn):
            try:
                data = fn()
            except Exception:
                continue
            if isinstance(data, dict):
                return _json_safe(data)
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


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        pass
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    return str(value)


def _append_llm_usage(path: Path, record: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        pass


def _short(s: str, n: int) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 3] + "..."


def _rel_to_cwd(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(p.resolve())


_KNOWN_PREFIXES = ("call_id=", "turn ")


def _prefix_meta(call_id: str, turn: int, max_turn: int, content: str) -> str:
    """Wrap a tool result with [call_id=...] [turn N/M] for the model to see."""
    return f"[call_id={call_id}] [turn {turn}/{max_turn}] {content}"


def _strip_call_id_prefix(content: str) -> str:
    """Strip leading bracket-prefixes ([call_id=...], [turn N/M]) from a tool result.

    Used on rehydrate so that cycle.call_index['output_text'] holds the raw tool
    output for fact-based selfcheck references.
    """
    while content.startswith("["):
        end = content.find("] ")
        if end < 0:
            return content
        inner = content[1:end]
        if not any(inner.startswith(p) for p in _KNOWN_PREFIXES):
            return content
        content = content[end + 2:]
    return content


def _repair_json_object_text(raw: str) -> dict[str, Any] | None:
    """Best-effort repair for small syntax slips in model-written JSON.

    This intentionally stays conservative. It handles common artifacts such as
    markdown fences, trailing commas, and stray `>` characters after a quoted
    value, then returns only schema-shaped JSON objects.
    """
    text = raw.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    candidates = [text]
    cleaned = text
    cleaned = re.sub(r'(")\s*>\s*([,}\]])', r"\1\2", cleaned)
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    candidates.append(cleaned)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _load_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _external_eval_deterministic_details(external_eval: dict[str, Any]) -> list[str]:
    details: list[str] = []
    if not isinstance(external_eval, dict):
        return details
    active_source_gap = False
    for gap in _list_field(external_eval.get("blocking_gaps")):
        details.append(f"blocking_gap={gap}")
        gap_text = str(gap).lower()
        if "source" in gap_text and "numeric" in gap_text:
            active_source_gap = True

    checks = external_eval.get("checks")
    if isinstance(checks, dict):
        for name, value in checks.items():
            if value is False:
                details.append(f"{name}=false")
                if name == "source_grounded_numeric_claims":
                    active_source_gap = True

    trace = external_eval.get("trace")
    if isinstance(trace, dict):
        source_trace = trace.get("source_grounded_numeric_claims")
        if isinstance(source_trace, dict):
            value = source_trace.get("value")
            target = source_trace.get("target")
            if isinstance(value, (int, float)) and isinstance(target, (int, float)) and value < target:
                details.append(f"source_grounded_numeric_claims={value:g}/{target:g}")
                active_source_gap = True
            missing = source_trace.get("missing")
            if active_source_gap and isinstance(missing, list):
                for item in missing[:12]:
                    label = _short(str(item), 120)
                    if label:
                        details.append(f"missing_source_grounded_numeric_claim={label}")
    return _dedupe(details)


def _list_field(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _dedupe(values: list[Any]) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for value in values:
        key = json.dumps(value, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _compact_mapping(value: Any, limit: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for key, item in value.items():
        if len(out) >= limit:
            break
        if isinstance(item, (str, int, float, bool)) or item is None:
            out[str(key)] = item
        else:
            out[str(key)] = _short(str(item), 300)
    return out



def _derive_open_obligations(
    verdict: dict[str, Any],
    external_eval: dict[str, Any],
    act: dict[str, Any],
) -> list[str]:
    obligations: list[str] = []
    for key in ("quality_results", "expertise_results"):
        results = verdict.get(key)
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict) or item.get("passed", True):
                continue
            name = item.get("name", "check")
            value = item.get("value", "?")
            comparator = item.get("comparator", "?")
            target = item.get("target", "?")
            notes = str(item.get("notes", "")).strip()
            msg = f"{name} failed: {value} {comparator} {target}"
            if notes:
                msg += f" ({notes})"
            obligations.append(msg)

    for gap in _list_field(external_eval.get("blocking_gaps")):
        obligations.append(f"external evaluator gap: {gap}")

    judge = external_eval.get("judge")
    if isinstance(judge, dict) and not judge.get("skipped"):
        score = judge.get("judge_score")
        if (
            isinstance(score, (int, float))
            and score < 0.65
            and not _external_eval_objective_complete(external_eval)
        ):
            rationale = _short(str(judge.get("rationale", "")), 220)
            msg = f"expert judge score below threshold: {score:.3f} < 0.650"
            if rationale:
                msg += f" ({rationale})"
            obligations.append(msg)

    verdict_value = str(verdict.get("computed_verdict", "")).strip()
    if verdict_value in {"fail", "inconclusive"}:
        metric = verdict.get("metric_name", "cycle metric")
        obligations.append(f"cycle verdict is {verdict_value} for {metric}")

    seed = str(act.get("next_hypothesis_seed", "")).strip()
    if act.get("decision") in {"standardize", "adjust"} and seed:
        obligations.append(f"next seed: {seed}")

    if act.get("decision") == "complete" and not obligations:
        return []
    return _dedupe([_short(item, 400) for item in obligations if item])


def _external_eval_has_deterministic_gap(external_eval: dict[str, Any]) -> bool:
    return bool(_external_eval_deterministic_details(external_eval))


def _external_eval_judge_weak(external_eval: dict[str, Any]) -> bool:
    if not isinstance(external_eval, dict):
        return False
    return _judge_score_below(external_eval, 0.65)


def _judge_score_below(external_eval: dict[str, Any], threshold: float) -> bool:
    judge = external_eval.get("judge")
    if not isinstance(judge, dict) or judge.get("skipped"):
        return False
    score = judge.get("judge_score")
    if isinstance(score, (int, float)) and score < threshold:
        return True
    return False


def _judge_polish_message(external_eval: dict[str, Any]) -> str:
    judge = external_eval.get("judge") if isinstance(external_eval, dict) else {}
    score = judge.get("judge_score") if isinstance(judge, dict) else None
    rationale = _short(str(judge.get("rationale", "")), 700) if isinstance(judge, dict) else ""
    score_text = f"{float(score):.3f}" if isinstance(score, (int, float)) else "unknown"
    return (
        "computed_verdict=pass, deterministic checks are complete, but judge_score="
        f"{score_text} < 0.650. Allow exactly one focused polish/coherence cycle before terminal completion. "
        "Do not chase evaluator wording or add bulk. Replace the weakest bounded artifact section(s) to improve "
        "reasoning coherence, decision usefulness, valuation consistency, and CEO-readiness while preserving all "
        "deterministic passing structures: valid artifact, required sections, tables/images, market anchor, quantified "
        "scenarios, source-grounded claims, FCF/capex tension, and actionable recommendation. Judge rationale: "
        f"{rationale}"
    )


def _external_eval_objective_complete(external_eval: dict[str, Any]) -> bool:
    """Return true when deterministic external checks are already satisfied.

    This intentionally ignores the LLM judge. Terminal policy decides separately
    whether one extra judge-polish cycle is allowed.
    """
    if not isinstance(external_eval, dict):
        return False
    if _list_field(external_eval.get("blocking_gaps")):
        return False
    checks = external_eval.get("checks")
    if isinstance(checks, dict) and checks:
        if not all(value is True or (isinstance(value, (int, float)) and value > 0) for value in checks.values()):
            return False
    return all(
        isinstance(external_eval.get(key), (int, float)) and float(external_eval.get(key)) >= 1.0
        for key in ("validity", "quality", "expertise")
    )


def _inner_budget_guidance(turn: int, max_turns: int, remaining: int) -> str:
    if remaining <= 1:
        return (
            f"[FINAL INNER TURN {turn}/{max_turns}]\n"
            "This cycle ends after this response and Act will decide the next cycle. "
            "Use tools only. Do not explain or ask to continue.\n\n"
            "Required action now:\n"
            "1. If the expected artifact can still be created or repaired, do that now with write/edit/bash(action), then verify it.\n"
            "2. Update cycle CYCLE_MEMORY.md in place.\n"
            "3. Set each selfcheck.json item honestly: passed=true only with concrete evidence_refs; otherwise passed=false with actual_value=\"blocked: <exact missing artifact/check and evidence>\".\n"
            "4. Mark unfinished tasks.json items as in_progress or todo, not done.\n"
            "5. Keep tasks.json and selfcheck.json scoped to this cycle's current work.\n"
            "6. If this is the final cycle, prefer a concrete Act handoff over more editing.\n"
            "7. Call finish_cycle(status=\"ready_for_act\") once the state is coherent; use status=\"blocked\" only for operational blockers that prevented coherent state/artifact work."
        )
    return (
        f"[INNER BUDGET WARNING {turn}/{max_turns}: {remaining} turns left]\n"
        "Stop broad reconnaissance. Use tools to produce or patch the expected artifact now. "
        "If a prerequisite is blocked, update this cycle's CYCLE_MEMORY.md, tasks.json, and selfcheck.json with actual_value=\"blocked: <exact blocker>\", "
        "then call finish_cycle so Act can steer the next fresh cycle."
    )


def _is_transient_llm_error(error: Exception) -> bool:
    text = f"{type(error).__name__}: {error}".lower()
    transient_markers = (
        "http 429",
        "http 500",
        "http 502",
        "http 503",
        "http 504",
        "service unavailable",
        "gateway",
        "rate limit",
        "timeout",
        "timed out",
        "temporarily unavailable",
        "connection termination",
        "connection reset",
        "connection reset by peer",
        "connection aborted",
        "remote disconnected",
        "remotedisconnected",
        "remote end closed connection",
        "remote end closed connection without response",
        "incompleteread",
        "timeouterror",
        "disconnect/reset",
        "reset before headers",
        "urlopen error",
    )
    return any(marker in text for marker in transient_markers)


def _max_persistent_gap_count(
    session: "SessionDir",
    cycle_id: int,
    external_eval: dict[str, Any],
) -> int:
    """Count how many consecutive prior cycles share any blocking gap with the current eval."""
    current_gaps = set(_list_field(external_eval.get("blocking_gaps")))
    if not current_gaps:
        return 0
    count = 0
    for prev_id in range(cycle_id - 1, max(0, cycle_id - 5), -1):
        prev_eval = _load_json_file(session.cycle_dir(prev_id) / "external_eval.json")
        prev_gaps = set(_list_field(prev_eval.get("blocking_gaps")))
        if current_gaps & prev_gaps:
            count += 1
        else:
            break
    return count




def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:80].strip("-")


def make_validate_cmd_fn(cmd: str) -> Callable[[Path], dict[str, Any]]:
    """Build an eval_fn that runs a shell command with the workspace path as the argument.

    The command must write JSON to stdout matching the evaluator schema:
      {"overall": float, "validity": float, "quality": float, "expertise": float,
       "blocking_gaps": [...]}

    Example:
        eval_fn = make_validate_cmd_fn("python evaluate.py")
        orch = Orchestrator(..., eval_fn=eval_fn)

    Users can point this at any script that knows how to validate their workspace.
    """
    def _fn(workspace: Path) -> dict[str, Any]:
        proc = subprocess.run(
            shlex.split(cmd) + [str(workspace)],
            text=True,
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return {}
        return json.loads(proc.stdout)
    return _fn


def _validate_act_payload(data: dict[str, Any]) -> str | None:
    decision = data.get("decision")
    if decision not in {"complete", "standardize", "adjust", "abandon"}:
        return "invalid decision"
    if not isinstance(data.get("learnings"), str):
        return "learnings must be a string"
    seed = data.get("next_hypothesis_seed")
    if not isinstance(seed, str):
        return "next_hypothesis_seed must be a string"
    if decision in {"standardize", "adjust"} and not seed.strip():
        return "continuation decisions require next_hypothesis_seed"
    if decision in {"complete", "abandon"} and seed.strip():
        return "terminal decisions require empty next_hypothesis_seed"
    recovered = data.get("recovered_metric")
    if recovered is not None and not isinstance(recovered, (int, float)):
        return "recovered_metric must be numeric"
    return None


def _compress_old_tool_outputs(
    messages: list[dict[str, Any]],
    inline_cap: int = 4096,
    keep_last_n_tool: int = 16,
) -> list[dict[str, Any]]:
    """Window management for continuous context: keep reasoning turns intact,
    compress large tool outputs from older turns to stubs.

    Assistant turns are always kept in full (they carry the reasoning).
    Tool outputs in the last keep_last_n_tool tool messages are kept in full.
    Older tool outputs above inline_cap are trimmed to a one-line stub that
    preserves the log path so the agent can re-read if needed.
    """
    tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    if keep_last_n_tool == 0:
        cutoff_idx = len(messages)  # compress all tool outputs
    elif len(tool_indices) > keep_last_n_tool:
        cutoff_idx = tool_indices[-keep_last_n_tool]
    else:
        cutoff_idx = -1  # not enough tool messages; keep all

    out: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        if m.get("role") == "tool" and i < cutoff_idx:
            content = str(m.get("content") or "")
            if len(content) > inline_cap:
                path_match = re.search(r"→ (/[^\n]+\.txt)", content)
                stub = (
                    f"[output compressed — {len(content):,} chars"
                    + (f"; full log at {path_match.group(1)}" if path_match else "")
                    + f"; first 120 chars: {content[:120].replace(chr(10), ' ')}]"
                )
                m = {**m, "content": stub}
        out.append(m)
    return out
