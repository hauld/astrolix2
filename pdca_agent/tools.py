"""Tool schemas + dispatch.

Inner-loop tools: read, write, edit, bash, finish_cycle.
Outer-loop (Act) tools: read, write/edit for act/session state, and
bash(intent=verify) only.

PDCA state lives in CYCLE_MEMORY.md, tasks.json, selfcheck.json, act.json, and
SESSION_MEMORY.md.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .session import SessionDir


# Bash inline thresholds:
#   - success >INLINE_BYTE_CAP        → externalize with loud stub
#   - failure ≤INLINE_FAIL_CAP        → keep full body inline (debug info is precious)
#   - failure >INLINE_FAIL_CAP        → externalize with loud stub
INLINE_BYTE_CAP = 2_000
INLINE_FAIL_CAP = 16_000
RAW_WRITE_BLOCKED_SUFFIXES = {
    ".docx", ".xlsx", ".pptx", ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z",
    ".sqlite", ".sqlite3", ".db", ".parquet", ".arrow",
    ".mp3", ".mp4", ".mov", ".wav", ".avi",
}


# --- Tool schemas (OpenAI function-calling format) -------------------------

READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "read",
        "description": "Read a file. offset/limit are line-based.",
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
}

WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "write",
        "description": "Create a NEW file (use edit to modify existing).",
        "parameters": {
            "type": "object",
            "required": ["path", "content"],
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
        },
    },
}

EDIT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "edit",
        "description": "Edit existing file (old_string must be unique unless replace_all).",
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
}

BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run shell. intent=verify (read-only, counts as evidence) or action (mutating).",
        "parameters": {
            "type": "object",
            "required": ["cmd", "intent"],
            "properties": {
                "cmd": {"type": "string"},
                "intent": {"enum": ["action", "verify"]},
                "timeout_sec": {"type": "integer"},
            },
        },
    },
}

ACT_BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run read-only shell verification during Act. intent must be verify.",
        "parameters": {
            "type": "object",
            "required": ["cmd", "intent"],
            "properties": {
                "cmd": {"type": "string"},
                "intent": {"enum": ["verify"]},
                "timeout_sec": {"type": "integer"},
            },
        },
    },
}

FINISH_CYCLE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "finish_cycle",
        "description": "Sync the inner Plan/Do/Check phase to Act after CYCLE_MEMORY.md, tasks.json, and selfcheck.json have been updated honestly. Act will compute pass/fail from selfcheck.json.",
        "parameters": {
            "type": "object",
            "required": ["status", "summary"],
            "properties": {
                "status": {"enum": ["ready_for_act", "blocked"]},
                "summary": {"type": "string"},
            },
        },
    },
}

INNER_TOOLS = [READ_SCHEMA, WRITE_SCHEMA, EDIT_SCHEMA, BASH_SCHEMA, FINISH_CYCLE_SCHEMA]
ACT_TOOLS = [READ_SCHEMA, WRITE_SCHEMA, EDIT_SCHEMA, ACT_BASH_SCHEMA]

CHECK_CLASS_TOOLS = {"read"}  # bash conditionally based on intent


# --- Dispatcher -------------------------------------------------------------

@dataclass
class CycleState:
    """Per-cycle state held by the dispatcher (separate from on-disk files)."""
    cycle_id: int
    finished: dict[str, Any] | None = None
    # tool_call_id -> dict(tool_class, name, intent, output_text)
    call_index: dict[str, dict[str, Any]] = field(default_factory=dict)


class ToolError(Exception):
    """Raised by tool handlers; orchestrator returns the message as a tool result."""


@dataclass
class Dispatcher:
    session: SessionDir
    cycle: CycleState
    allow_action_tools: bool = True  # Act loop sets False
    workspace_dir: Path = field(default_factory=Path.cwd)
    read_scope: str = "workspace"  # "workspace" or "cycle"

    def dispatch(self, tool_call_id: str, name: str, arguments: dict[str, Any]) -> str:
        try:
            handler = self._handlers()[name]
        except KeyError:
            return f"error: unknown tool '{name}'"
        try:
            result = handler(tool_call_id, arguments)
        except ToolError as e:
            return f"error: {e}"
        except Exception as e:
            return f"error: {type(e).__name__}: {e}"
        return result

    def _handlers(self) -> dict[str, Callable[[str, dict[str, Any]], str]]:
        return {
            "read": self._read,
            "write": self._write,
            "edit": self._edit,
            "bash": self._bash,
            "finish_cycle": self._finish_cycle,
        }

    # ---- primitives --------------------------------------------------------

    def _finish_cycle(self, call_id: str, args: dict[str, Any]) -> str:
        status = args["status"]
        summary = str(args["summary"]).strip()
        if not summary:
            raise ToolError("finish_cycle.summary must be non-empty")
        self._validate_finish_cycle_state(status)
        self.cycle.finished = {"status": status, "summary": summary}
        msg = f"cycle finish requested: {status}. {summary}"
        self.cycle.call_index[call_id] = {
            "tool_class": "control", "name": "finish_cycle", "intent": None, "output_text": msg
        }
        return msg

    def _validate_finish_cycle_state(self, status: str) -> None:
        cycle_dir = self.session.cycle_dir(self.cycle.cycle_id)
        tasks_path = cycle_dir / "tasks.json"
        selfcheck_path = cycle_dir / "selfcheck.json"
        tasks_obj = self._read_state_json(tasks_path, "tasks.json")
        selfcheck_obj = self._read_state_json(selfcheck_path, "selfcheck.json")

        tasks = tasks_obj.get("tasks")
        checks = selfcheck_obj.get("checks")
        errors: list[str] = []
        if not isinstance(tasks, list):
            errors.append("tasks.json must contain a tasks array")
            tasks = []
        if not isinstance(checks, list):
            errors.append("selfcheck.json must contain a checks array")
            checks = []
        if not tasks:
            errors.append("tasks.json must contain at least one current-cycle task before finish_cycle")
        if not checks:
            errors.append("selfcheck.json must contain at least one current-cycle check before finish_cycle")
        in_progress_count = 0
        for idx, task in enumerate(tasks, start=1):
            if not isinstance(task, dict):
                errors.append(f"tasks[{idx}] must be an object")
                continue
            task_id = task.get("id", idx)
            task_status = task.get("status")
            if task_status not in {"todo", "in_progress", "done"}:
                errors.append(f"task {task_id} has invalid status {task_status!r}")
            if task_status == "in_progress":
                in_progress_count += 1
        if in_progress_count > 1:
            errors.append("tasks.json may contain at most one in_progress task")
        if status == "ready_for_act" and not any(
            isinstance(task, dict) and task.get("status") == "done" for task in tasks
        ):
            errors.append("ready_for_act requires at least one current-cycle task with status done")

        for idx, check in enumerate(checks, start=1):
            if not isinstance(check, dict):
                errors.append(f"checks[{idx}] must be an object")
                continue
            check_id = check.get("id", idx)
            passed = check.get("passed")
            if not isinstance(passed, bool):
                errors.append(f"check {check_id} passed must be boolean")
            actual = str(check.get("actual_value", "")).strip()
            if not actual:
                errors.append(f"check {check_id} actual_value must be non-empty")
            if passed is True:
                if actual.lower().startswith("blocked:"):
                    errors.append(f"check {check_id} passed=true but actual_value is blocked")
                if not str(check.get("verification_method", "")).strip():
                    errors.append(f"check {check_id} passed=true requires verification_method")
                evidence_refs = check.get("evidence_refs")
                if not isinstance(evidence_refs, list) or not evidence_refs:
                    errors.append(f"check {check_id} passed=true requires non-empty evidence_refs")
        if errors:
            raise ToolError("finish_cycle blocked: repair cycle state first: " + "; ".join(errors[:12]))

    def _read_state_json(self, path: Path, label: str) -> dict[str, Any]:
        if not path.exists():
            raise ToolError(f"finish_cycle blocked: {label} is missing")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ToolError(f"finish_cycle blocked: {label} is invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise ToolError(f"finish_cycle blocked: {label} must be a JSON object")
        return data

    def _read(self, call_id: str, args: dict[str, Any]) -> str:
        path = self._resolve_read_path(args["path"])
        self._guard_read_scope(path)
        if not path.exists():
            raise ToolError(f"path not found: {args['path']}")
        if not path.is_file():
            raise ToolError(f"not a file: {args['path']}")
        text = path.read_text(encoding="utf-8", errors="replace")
        offset = args.get("offset", 0)
        limit = args.get("limit")
        lines = text.splitlines()
        if offset:
            lines = lines[offset:]
        if limit is not None:
            lines = lines[:limit]
        out = "\n".join(lines)
        out = _truncate_inline(out)
        self.cycle.call_index[call_id] = {
            "tool_class": "check", "name": "read", "intent": None, "output_text": out
        }
        return out

    def _write(self, call_id: str, args: dict[str, Any]) -> str:
        path = self._resolve_path(args["path"])
        if not self.allow_action_tools:
            allowed_paths = {
                (self.session.cycle_dir(self.cycle.cycle_id) / "act.json").resolve(),
                (self.session.root / "SESSION_MEMORY.md").resolve(),
            }
            if path.resolve() not in allowed_paths:
                raise ToolError(
                    "write disabled in Act loop except for the current cycle's act.json "
                    f"or session SESSION_MEMORY.md ({self.session.root / 'SESSION_MEMORY.md'})"
                )
        self._guard_session_bookkeeping_path(path, allow_act_json=False)
        self._guard_workspace(path)
        self._guard_immutable(path)
        self._guard_raw_text_write(path)
        if path.exists():
            if self._can_replace_empty_cycle_state(path, str(args["content"])):
                path.write_text(args["content"], encoding="utf-8")
                msg = f"wrote {len(args['content'])} bytes to {args['path']} (replaced empty cycle-state scaffold)"
                self.cycle.call_index[call_id] = {
                    "tool_class": "do", "name": "write", "intent": None, "output_text": msg
                }
                return msg
            raise ToolError(
                f"path exists; use edit to modify: {args['path']}. "
                "For tasks.json/selfcheck.json, read the current file and edit the "
                "smallest exact JSON block unless it is still the empty scaffold."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args["content"], encoding="utf-8")
        msg = f"wrote {len(args['content'])} bytes to {args['path']}"
        self.cycle.call_index[call_id] = {
            "tool_class": "do", "name": "write", "intent": None, "output_text": msg
        }
        return msg

    def _can_replace_empty_cycle_state(self, path: Path, new_content: str) -> bool:
        """Allow first-cycle initialization for pre-created empty JSON state.

        The orchestrator creates tasks.json/selfcheck.json as empty scaffolds so
        the path rule can name concrete files. Agents naturally use write for
        first initialization. They also need one clean escape hatch when JSON
        state becomes malformed and exact-string edits stop working. Allowing
        only empty or invalid current-cycle JSON replacement prevents a
        turn-wasting edit dance while keeping valid non-empty state edits
        explicit and auditable.
        """
        resolved = path.resolve()
        cycle_dir = self.session.cycle_dir(self.cycle.cycle_id).resolve()
        if not _is_under(resolved, cycle_dir):
            return False
        if resolved.name not in {"tasks.json", "selfcheck.json"}:
            return False
        try:
            current_text = resolved.read_text(encoding="utf-8")
            replacement = json.loads(new_content)
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(replacement, dict):
            return False
        try:
            current = json.loads(current_text)
            current_is_invalid = False
        except json.JSONDecodeError:
            current = None
            current_is_invalid = True
        if resolved.name == "tasks.json":
            has_valid_replacement = isinstance(replacement.get("tasks"), list)
            return has_valid_replacement and (
                current_is_invalid or current == {"tasks": []}
            )
        has_valid_replacement = isinstance(replacement.get("checks"), list)
        return has_valid_replacement and (
            current_is_invalid or current == {"checks": []}
        )

    def _edit(self, call_id: str, args: dict[str, Any]) -> str:
        if not self.allow_action_tools:
            allowed_paths = {
                (self.session.cycle_dir(self.cycle.cycle_id) / "act.json").resolve(),
                (self.session.root / "SESSION_MEMORY.md").resolve(),
            }
            path = self._resolve_path(args["path"])
            if path.resolve() not in allowed_paths:
                raise ToolError("edit disabled in Act loop except for act.json and session SESSION_MEMORY.md")
        else:
            path = self._resolve_path(args["path"])
        self._guard_session_bookkeeping_path(path, allow_act_json=not self.allow_action_tools)
        self._guard_workspace(path)
        self._guard_immutable(path)
        if not path.exists():
            raise ToolError(f"path not found: {args['path']}")
        old, new = args["old_string"], args["new_string"]
        replace_all = args.get("replace_all", False)
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            raise ToolError("old_string not found")
        if count > 1 and not replace_all:
            raise ToolError(f"old_string occurs {count} times; pass replace_all=true or extend context")
        new_text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        path.write_text(new_text)
        msg = f"edited {args['path']} ({'all ' + str(count) if replace_all else '1'} replacement{'s' if replace_all and count > 1 else ''})"
        self.cycle.call_index[call_id] = {
            "tool_class": "do", "name": "edit", "intent": None, "output_text": msg
        }
        return msg

    def _bash(self, call_id: str, args: dict[str, Any]) -> str:
        intent = args["intent"]
        if intent == "action" and not self.allow_action_tools:
            raise ToolError("bash(intent=action) disabled in Act loop; use intent=verify")
        cmd = args["cmd"]
        if intent == "action":
            self._guard_action_bash(cmd)
        timeout = args.get("timeout_sec", 60)
        t0 = time.time()
        proc = subprocess.run(
            ["bash", "-lc", cmd],
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
            cwd=str(self.workspace_dir),
        )
        elapsed = time.time() - t0
        body = (
            f"exit={proc.returncode} ({elapsed:.2f}s)\n"
            f"stdout: {proc.stdout}"
            + (f"\nstderr: {proc.stderr}" if proc.stderr else "")
        )

        failed = proc.returncode != 0
        if len(body) <= INLINE_BYTE_CAP:
            output_text = body
        elif failed and len(body) <= INLINE_FAIL_CAP:
            # Failure with manageable output — keep the full body inline; the
            # error/help text is exactly what the model needs to debug.
            digest = hashlib.sha1(cmd.encode()).hexdigest()[:8]
            log_path = self.session.cycle_dir(self.cycle.cycle_id) / "logs" / f"bash_{call_id}_{digest}.txt"
            log_path.write_text(body)
            abs_path = log_path.resolve()
            output_text = (
                f"exit={proc.returncode} ({elapsed:.2f}s). FAILED — full {len(body)}B "
                f"output below (also saved to {abs_path}):\n\n{body}"
            )
        else:
            # Big-success or pathological-failure: externalize with loud stub.
            digest = hashlib.sha1(cmd.encode()).hexdigest()[:8]
            log_path = self.session.cycle_dir(self.cycle.cycle_id) / "logs" / f"bash_{call_id}_{digest}.txt"
            log_path.write_text(body)
            abs_path = log_path.resolve()
            head = "\n".join(body.splitlines()[:5])
            tail = "\n".join(body.splitlines()[-5:])
            output_text = (
                f"exit={proc.returncode} ({elapsed:.2f}s). "
                f"OUTPUT {len(body)}B EXTERNALIZED — head/tail below are NOT enough to debug.\n"
                f"Full output (usually help text, full error, or example commands) is at:\n"
                f"  {abs_path}\n"
                f"NEXT STEP if this command failed or surprised you: "
                f'read(path="{abs_path}") BEFORE retrying a variation.\n'
                f"--- head (first 5 lines) ---\n{head}\n--- tail (last 5 lines) ---\n{tail}"
            )

        self.cycle.call_index[call_id] = {
            "tool_class": "check" if intent == "verify" else "do",
            "name": "bash",
            "intent": intent,
            "output_text": output_text,
        }
        return output_text

    # ---- helpers -----------------------------------------------------------

    def _resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        if not p.is_absolute():
            p = (self.workspace_dir / p).resolve()
        return p

    def _resolve_read_path(self, raw: str) -> Path:
        p = Path(raw)
        if self.read_scope == "cycle" and not p.is_absolute():
            return (self.session.cycle_dir(self.cycle.cycle_id) / p).resolve()
        return self._resolve_path(raw)

    def _guard_immutable(self, path: Path) -> None:
        if self.session.is_immutable_path(path, self.cycle.cycle_id):
            raise ToolError(f"path is in a closed cycle dir; cannot modify: {path}")

    def _guard_workspace(self, path: Path) -> None:
        """Block writes/edits whose path resolves outside the workspace dir.

        The workspace is the user's cwd at session creation. Session bookkeeping
        and project files may both live under that tree, but only project files
        should be directly mutable by agent write/edit tools.
        """
        resolved = path.resolve()
        workspace = self.workspace_dir.resolve()
        if not _is_under(resolved, workspace):
            raise ToolError(
                f"write/edit blocked: {path} resolves to {resolved}, which is "
                f"outside your workspace ({workspace}). All files you create or "
                f"modify must live under your workspace."
            )

    def _guard_read_scope(self, path: Path) -> None:
        if self.read_scope == "workspace":
            return
        if self.read_scope != "cycle":
            raise ToolError(f"unknown read_scope: {self.read_scope}")
        resolved = path.resolve()
        cycle_root = self.session.cycle_dir(self.cycle.cycle_id).resolve()
        if not _is_under(resolved, cycle_root):
            raise ToolError(
                f"read blocked: {path} resolves to {resolved}, which is outside "
                f"the current cycle dir ({cycle_root}). Distiller reads are "
                "limited to current cycle artifacts and logs."
            )

    def _guard_raw_text_write(self, path: Path) -> None:
        suffix = path.suffix.lower()
        if suffix not in RAW_WRITE_BLOCKED_SUFFIXES:
            return
        raise ToolError(
            f"raw write blocked for structured/binary artifact '{path.name}'. "
            "Use an appropriate generator or build command via bash(intent=action), "
            "then verify the artifact with a consumer-level check."
        )

    def _guard_session_bookkeeping_path(self, path: Path, allow_act_json: bool) -> None:
        """Block direct mutation of session bookkeeping by agent tools.
        """
        resolved = path.resolve()
        session_root = self.session.root.resolve()
        if not _is_under(resolved, session_root):
            return

        allowed_act = (self.session.cycle_dir(self.cycle.cycle_id) / "act.json").resolve()
        if allow_act_json and resolved == allowed_act:
            return
        return

    def _guard_action_bash(self, cmd: str) -> None:
        """Keep artifact-action shell commands away from PDCA bookkeeping files."""
        session_root = self.session.root
        current_cycle = self.session.cycle_dir(self.cycle.cycle_id)
        forbidden_markers = [
            str(session_root),
            session_root.as_posix(),
            str(current_cycle),
            current_cycle.as_posix(),
            f".pdca/{session_root.name}",
            f".pdca/{session_root.name}/cycle_{self.cycle.cycle_id}",
        ]
        if any(marker and marker in cmd for marker in forbidden_markers):
            raise ToolError(
                "bash(intent=action) blocked: session bookkeeping paths are "
                "orchestrator-managed. Use read/write/edit tools for CYCLE_MEMORY.md, "
                "tasks.json, selfcheck.json, SESSION_MEMORY.md, or act.json. Put "
                "artifact patch scripts under the workspace root, not under .pdca."
            )


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _truncate_inline(s: str, cap: int = INLINE_BYTE_CAP) -> str:
    if len(s) <= cap:
        return s
    return s[: cap - 30] + f"\n... [truncated, {len(s)} bytes total]"
