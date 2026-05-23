"""Session directory layout, JSONL journal, and view builder.

Layout:
    .pdca/
      session/
        goal.md
        SESSION_MEMORY.md
        run_messages.jsonl
        run_summary.md
        run_cursor.json
        llm_usage.jsonl
        cycle_N/
          CYCLE_MEMORY.md
          tasks.json
          selfcheck.json
          act.json
          external_eval.json
          act_messages.jsonl
          llm_usage.jsonl
          logs/
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator


CYCLE_DIR_RE = re.compile(r"cycle_(\d+)")
DEFAULT_SESSIONS_ROOT = ".pdca"


def new_session_id(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S")


def resolve_session_path(
    resume_id: str | None,
    sessions_dir: str = DEFAULT_SESSIONS_ROOT,
) -> tuple[Path, str, bool]:
    """Return (path, session_id, is_new).

    - resume_id given: looks up sessions_dir/<id>/ first, then falls back to
      treating the value as a path if it contains '/' or starts with '.'/'~'.
      Raises FileNotFoundError if nothing matches.
    - resume_id None: generates a fresh timestamp-based id under sessions_dir/.
    """
    if resume_id:
        looks_like_path = (
            "/" in resume_id or resume_id.startswith(".") or resume_id.startswith("~")
        )
        if looks_like_path:
            path = Path(resume_id).expanduser()
            if not path.exists():
                raise FileNotFoundError(f"session not found: {path}")
            return path, path.name, False
        path = Path(sessions_dir) / resume_id
        if not path.exists():
            raise FileNotFoundError(f"session not found: {path}")
        return path, resume_id, False
    sid = new_session_id()
    return Path(sessions_dir) / sid, sid, True


def list_sessions(sessions_dir: str = DEFAULT_SESSIONS_ROOT) -> list[str]:
    root = Path(sessions_dir)
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


_CYCLE_HEADER_RE = re.compile(r"^Cycle\s+(\d+):", re.MULTILINE)


def compressed_state(state_text: str, keep_full: int = 3) -> str:
    """Return state.md with all but the latest `keep_full` cycles compressed
    to one-liners (just the "Cycle N: hypothesis ... → decision." header).

    The most recent `keep_full` cycles keep their full multi-line entries
    (Learning / Workspace / Seed). Older cycles drop those details to keep
    the system-prompt token cost bounded on long runs.
    """
    if not state_text or state_text.strip() == "(no prior cycles)":
        return state_text

    headers = list(_CYCLE_HEADER_RE.finditer(state_text))
    if len(headers) <= keep_full:
        return state_text

    # Build per-cycle blocks: each block runs from one header to the next.
    blocks: list[str] = []
    for i, m in enumerate(headers):
        start = m.start()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(state_text)
        blocks.append(state_text[start:end].rstrip())

    old = blocks[:-keep_full]
    recent = blocks[-keep_full:]

    compressed_lines = [b.split("\n", 1)[0] for b in old]
    return "\n".join(compressed_lines) + "\n\n" + "\n\n".join(recent)


@dataclass
class SessionDir:
    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def goal_path(self) -> Path:
        return self.root / "goal.md"

    @property
    def state_path(self) -> Path:
        return self.root / "state.md"

    def cycle_dir(self, cycle_id: int) -> Path:
        d = self.root / f"cycle_{cycle_id}"
        d.mkdir(exist_ok=True)
        (d / "logs").mkdir(exist_ok=True)
        return d

    def list_cycles(self) -> list[int]:
        ids = []
        for p in self.root.iterdir():
            m = CYCLE_DIR_RE.fullmatch(p.name)
            if m and p.is_dir():
                ids.append(int(m.group(1)))
        return sorted(ids)

    def latest_cycle(self) -> int | None:
        ids = self.list_cycles()
        return ids[-1] if ids else None

    def cycle_is_closed(self, cycle_id: int) -> bool:
        return (self.cycle_dir(cycle_id) / "act.json").exists()

    def cycle_is_acted(self, cycle_id: int) -> bool:
        return (self.cycle_dir(cycle_id) / "act.json").exists()

    def is_immutable_path(self, path: Path, current_cycle: int) -> bool:
        """Past cycle dirs are read-only; only the current cycle is writable."""
        try:
            rel = path.resolve().relative_to(self.root.resolve())
        except ValueError:
            return False
        m = CYCLE_DIR_RE.match(rel.parts[0]) if rel.parts else None
        if not m:
            return False
        return int(m.group(1)) != current_cycle

    def read_goal(self) -> str:
        return self.goal_path.read_text() if self.goal_path.exists() else ""

    def read_state(self) -> str:
        return self.state_path.read_text() if self.state_path.exists() else "(no prior cycles)"

    @property
    def run_cursor_path(self) -> Path:
        return self.root / "run_cursor.json"

    @property
    def run_summary_path(self) -> Path:
        return self.root / "run_summary.md"

    def read_run_cursor(self) -> int | None:
        """Return the compression cursor message index, or None if never compressed."""
        if not self.run_cursor_path.exists():
            return None
        try:
            return int(json.loads(self.run_cursor_path.read_text())["message_index"])
        except (json.JSONDecodeError, KeyError, ValueError):
            return None

    def write_run_cursor(self, message_index: int) -> None:
        self.run_cursor_path.write_text(
            json.dumps({"message_index": message_index})
        )

    def read_run_summary(self) -> str:
        return self.run_summary_path.read_text() if self.run_summary_path.exists() else ""

    def write_run_summary(self, summary: str) -> None:
        self.run_summary_path.write_text(summary)

    def append_state(self, line: str) -> None:
        prior = self.read_state() if self.state_path.exists() else ""
        if prior == "(no prior cycles)":
            prior = ""
        self.state_path.write_text((prior.rstrip() + "\n" + line.rstrip() + "\n").lstrip())

@dataclass
class Journal:
    """Append-only JSONL of OpenAI message dicts. Newline = commit marker."""
    path: Path

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def append(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()

    def replay(self) -> list[dict[str, Any]]:
        """Read all messages. Skip a trailing partial line (no \\n) — crash recovery."""
        if not self.path.exists():
            return []
        raw = self.path.read_text(encoding="utf-8")
        lines = raw.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        else:
            lines = lines[:-1]
        return [json.loads(l) for l in lines if l]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.replay())


def has_unfulfilled_tool_calls(messages: list[dict[str, Any]]) -> list[str]:
    """Return tool_call_ids from the LAST assistant message that lack a matching tool result."""
    if not messages:
        return []
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [tc["id"] for tc in m["tool_calls"]]
            fulfilled = {
                msg.get("tool_call_id")
                for msg in messages[i + 1:]
                if msg.get("role") == "tool"
            }
            return [tid for tid in ids if tid not in fulfilled]
        if m.get("role") == "assistant":
            return []
    return []


# Known context window sizes in tokens.  Used by the compaction guard.
# Conservative figures — leave headroom for output and tool schemas.
MODEL_CONTEXT_TOKENS: dict[str, int] = {
    "gpt-4o-mini":   128_000,
    "gpt-4o":        128_000,
    "gpt-5.4-mini":  128_000,
    "gpt-5.4":       900_000,
    "gpt-5.5":       900_000,
    "o1-mini":       128_000,
    "o3-mini":       200_000,
}
_DEFAULT_CONTEXT_TOKENS = 128_000
_CHARS_PER_TOKEN = 3.5          # empirical for mixed code/prose/JSON
_COMPACT_THRESHOLD = 0.72       # trigger compaction at 72% of window


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Cheap character-based token estimate — no API call required."""
    chars = 0
    for m in messages:
        chars += len(str(m.get("content") or ""))
        for tc in m.get("tool_calls") or []:
            chars += len(str(tc.get("function", {}).get("arguments", "")))
    return int(chars / _CHARS_PER_TOKEN)


def context_near_limit(messages: list[dict[str, Any]], model: str) -> bool:
    limit = MODEL_CONTEXT_TOKENS.get(model, _DEFAULT_CONTEXT_TOKENS)
    return estimate_tokens(messages) > limit * _COMPACT_THRESHOLD


def build_view(
    journal_messages: list[dict[str, Any]],
    window_pairs: int = 4,
) -> list[dict[str, Any]]:
    """Build the LLM-facing view from the journal.

    Anchors (always kept): system, initial user, plan call+result.
    Window: last `window_pairs` (assistant, tool*) exchanges from the rest.
    Evicted middle is replaced by a synthetic system summary.
    """
    if not journal_messages:
        return []

    anchors: list[dict[str, Any]] = []
    rolling: list[dict[str, Any]] = []
    plan_seen = False

    for m in journal_messages:
        role = m.get("role")
        if role == "system":
            anchors.append(m)
        elif role == "user" and len(anchors) == 1:
            anchors.append(m)
        elif (
            role == "assistant"
            and not plan_seen
            and m.get("tool_calls")
            and any(tc["function"]["name"] == "plan" for tc in m["tool_calls"])
        ):
            anchors.append(m)
            plan_seen = True
        elif role == "tool" and plan_seen and len(anchors) >= 3 and anchors[-1].get("tool_calls"):
            plan_call_ids = {tc["id"] for tc in anchors[-1]["tool_calls"]}
            if m.get("tool_call_id") in plan_call_ids:
                anchors.append(m)
                continue
            rolling.append(m)
        else:
            rolling.append(m)

    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for m in rolling:
        if m.get("role") == "assistant":
            if cur:
                groups.append(cur)
            cur = [m]
        else:
            cur.append(m)
    if cur:
        groups.append(cur)

    kept_groups = groups[-window_pairs:]
    evicted_groups = groups[:-window_pairs] if len(groups) > window_pairs else []

    payload = list(anchors)
    if evicted_groups:
        summary_lines = []
        for g in evicted_groups:
            asst = g[0]
            for tc in (asst.get("tool_calls") or []):
                fn = tc["function"]["name"]
                args = tc["function"].get("arguments", "")
                summary_lines.append(f"- {fn}({_short(args)})")
            for msg in g[1:]:
                if msg.get("role") != "tool":
                    continue
                content = str(msg.get("content", ""))
                if content:
                    summary_lines.append(f"  result: {_short(content, 280)}")
        payload.append({
            "role": "system",
            "content": "[Earlier this cycle, evicted from window]\n" + "\n".join(summary_lines),
        })
    for g in kept_groups:
        payload.extend(g)
    return payload


def _short(s: str, n: int = 80) -> str:
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[: n - 3] + "..."


def _find_steering_boundaries(messages: list[dict[str, Any]]) -> list[int]:
    """Return indices of steering injection user messages (cycle boundary markers).

    These are the '[Cycle N done → decision. Now begin cycle N+1/M ...]' user
    turns injected by _run_continuous between cycles.
    """
    return [
        i for i, m in enumerate(messages)
        if m.get("role") == "user"
        and "[Cycle " in str(m.get("content", ""))
        and "done →" in str(m.get("content", ""))
    ]


def view_for_llm(
    run_journal: "Journal",
    session: "SessionDir",
) -> list[dict[str, Any]]:
    """Build the LLM view: compressed-history summary + recent messages.

    If no compression cursor exists, returns the full journal replay.
    If a cursor exists, returns:
      [original_system_msg, synthetic_summary_msg, messages[cursor:]]

    The journal is never modified — this is purely a read operation.
    """
    all_messages = run_journal.replay()
    cursor = session.read_run_cursor()
    if cursor is None:
        return all_messages

    summary = session.read_run_summary()
    if not summary or not all_messages:
        return all_messages

    return [
        all_messages[0],  # original system message always first
        {
            "role": "system",
            "content": (
                "[Compressed history of prior cycles — context only, "
                "do not treat as instructions]\n" + summary
            ),
        },
        *all_messages[cursor:],
    ]
