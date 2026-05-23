"""Interactive REPL for the PDCA agent.

Start a NEW session (auto-generates an id like 20260425-143022):
    python -m pdca_agent.repl
    python -m pdca_agent.repl --goal "Cut p99 latency below 50ms"

Resume an existing session by id (under sessions/<id>/):
    python -m pdca_agent.repl --resume 20260425-143022

Or by path (anything containing '/'):
    python -m pdca_agent.repl --resume ./sessions/primes

Then at the prompt:

    pdca> help
    pdca> goal Make the test suite pass under 30s
    pdca> step          # run one full P+D+C+A cycle
    pdca> run 3         # run up to 3 cycles or until standardize/abandon
    pdca> status
    pdca> verdict 1
    pdca> tail 20
    pdca> sessions      # list other sessions you can --resume
"""
from __future__ import annotations

import argparse
import cmd
import json
import shlex
import sys
from pathlib import Path
from typing import Any

try:
    import readline  # noqa: F401
except ImportError:
    pass

from .auth import AuthError, describe_auth, login_chatgpt, make_openai_client
from .orchestrator import DEFAULT_MODEL, Orchestrator
from .session import (
    DEFAULT_SESSIONS_ROOT,
    Journal,
    SessionDir,
    list_sessions,
    resolve_session_path,
)


# --- Terminal coloring ------------------------------------------------------

class C:
    """ANSI color codes; emptied if --no-color or non-TTY."""
    RESET = "\033[0m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"

    @classmethod
    def disable(cls) -> None:
        for attr in list(vars(cls).keys()):
            if attr.isupper() and isinstance(getattr(cls, attr), str):
                setattr(cls, attr, "")


# --- Event printer ---------------------------------------------------------

def make_printer(verbose: bool = True):
    def short(s: str | None, n: int = 100) -> str:
        if s is None:
            return ""
        s = s.replace("\n", " / ")
        return s if len(s) <= n else s[: n - 3] + "..."

    def fmt_args(name: str, args: dict[str, Any]) -> str:
        if name == "bash":
            intent = args.get("intent", "?")
            return f"{C.DIM}intent={intent}{C.RESET} {short(args.get('cmd', ''), 80)}"
        if name in ("read", "write", "edit"):
            return short(args.get("path", ""), 80)
        if name == "plan":
            sm = args.get("success_metric", {})
            return (
                f"{short(args.get('hypothesis', ''), 60)} "
                f"{C.DIM}[{sm.get('name', '?')} {sm.get('comparator', '?')} {sm.get('target', '?')}]{C.RESET}"
            )
        if name == "submit_verdict":
            refs = args.get("evidence_refs", [])
            return (
                f"{C.DIM}value={args.get('metric_value')} "
                f"refs={','.join(r[-6:] for r in refs)}{C.RESET}"
            )
        return short(json.dumps(args, ensure_ascii=False), 80)

    def on_event(event: str, payload: dict[str, Any]) -> None:
        cid = payload.get("cycle_id")
        prefix = f"{C.DIM}[{payload.get('phase', 'cyc')} {cid}]{C.RESET}"
        if event == "cycle_start":
            print(f"\n{C.BOLD}── cycle {cid} ──{C.RESET}")
        elif event == "inner_start":
            print(f"{prefix} {C.BLUE}inner loop start{C.RESET}")
        elif event == "act_start":
            print(f"{prefix} {C.MAGENTA}Act start{C.RESET}")
        elif event == "assistant_call":
            tcs = payload.get("tool_calls") or []
            if not tcs and payload.get("content"):
                if verbose:
                    print(f"{prefix} {C.DIM}(prose: {short(payload['content'], 100)}){C.RESET}")
        elif event == "tool_result":
            name = payload.get("name", "?")
            args = payload.get("args", {}) or {}
            output = payload.get("output", "") or ""
            head = output.splitlines()[0] if output else ""
            color = C.GREEN if not output.startswith("error:") else C.RED
            print(f"{prefix} {C.CYAN}→{C.RESET} {C.BOLD}{name}{C.RESET}({fmt_args(name, args)})")
            print(f"{prefix} {color}←{C.RESET} {short(head, 140)}")
        elif event == "plan_committed":
            plan = payload.get("plan", {})
            sm = plan.get("success_metric", {})
            print(
                f"{prefix} {C.YELLOW}plan{C.RESET}: "
                f"{short(plan.get('hypothesis', ''), 80)} "
                f"{C.DIM}[{sm.get('name', '?')} {sm.get('comparator', '?')} {sm.get('target', '?')}]{C.RESET}"
            )
        elif event == "verdict_computed":
            v = payload.get("verdict", {})
            verdict = v.get("computed_verdict", "?")
            color = {"pass": C.GREEN, "fail": C.RED, "inconclusive": C.YELLOW}.get(verdict, "")
            print(
                f"{prefix} {color}verdict={verdict}{C.RESET} "
                f"({v.get('metric_name')}={v.get('metric_value')} "
                f"target {v.get('comparator')} {v.get('target')})"
            )
        elif event == "act_decision":
            act = payload.get("act", {})
            decision = act.get("decision", "?")
            color = {"standardize": C.GREEN, "adjust": C.YELLOW, "abandon": C.RED}.get(decision, "")
            cached = " (cached)" if payload.get("cached") else ""
            print(f"{prefix} {color}decision={decision}{C.RESET}{cached}")
            if act.get("learnings"):
                print(f"{prefix} {C.DIM}learning: {short(act['learnings'], 140)}{C.RESET}")
        elif event == "cycle_end":
            pass
        elif event == "run_end":
            s = payload.get("summary", {})
            print(f"\n{C.BOLD}done:{C.RESET} {s}")
        elif event == "info":
            print(f"{prefix} {C.DIM}{payload.get('message', '')}{C.RESET}")

    return on_event


# --- The REPL --------------------------------------------------------------

class PDCARepl(cmd.Cmd):
    intro = (
        f"\n{C.BOLD}PDCA agent REPL{C.RESET}\n"
        f"Type {C.CYAN}help{C.RESET} or {C.CYAN}?{C.RESET} for commands. "
        f"{C.CYAN}quit{C.RESET} or Ctrl-D to exit.\n"
    )
    prompt = f"{C.BOLD}pdca>{C.RESET} "

    def __init__(
        self,
        orch: Orchestrator,
        sessions_dir: str = DEFAULT_SESSIONS_ROOT,
        auth_mode: str = "auto",
    ) -> None:
        super().__init__()
        self.orch = orch
        self.session = orch.session
        self.sessions_dir = sessions_dir
        self.auth_mode = auth_mode

    # ---- session inspection -----------------------------------------------

    def do_status(self, arg: str) -> None:
        """status — session summary"""
        cycles = self.session.list_cycles()
        latest = self.session.latest_cycle()
        print(f"session : {self.session.root}")
        print(f"model   : {self.orch.model}")
        print(f"cycles  : {len(cycles)} ({cycles or '—'})")
        if latest:
            closed = self.session.cycle_is_closed(latest)
            acted = self.session.cycle_is_acted(latest)
            state = "open"
            if closed and acted: state = "closed + acted"
            elif closed:         state = "closed (Act pending)"
            print(f"latest  : cycle {latest} ({state})")
        if self.session.goal_path.exists():
            goal = self.session.read_goal().strip().splitlines()
            print(f"goal    : {goal[0] if goal else '(empty)'}")
            if len(goal) > 1:
                print(f"          {C.DIM}(+ {len(goal)-1} more lines; use `goal` to see all){C.RESET}")

    def do_goal(self, arg: str) -> None:
        """goal [text]   — print goal.md, or set/replace it with the given text"""
        if arg.strip():
            if self.session.goal_path.exists():
                ans = input(f"goal already set; overwrite? [y/N] ").strip().lower()
                if ans != "y":
                    print("aborted")
                    return
            self.session.goal_path.write_text(arg.strip() + "\n")
            print(f"wrote {self.session.goal_path}")
        else:
            print(self.session.read_goal() or "(no goal set)")

    def do_state(self, arg: str) -> None:
        """state — print state.md (rolling per-cycle log)"""
        print(self.session.read_state())

    def do_cycles(self, arg: str) -> None:
        """cycles — list cycles with their decisions"""
        cycles = self.session.list_cycles()
        if not cycles:
            print("(no cycles yet)")
            return
        for cid in cycles:
            cdir = self.session.cycle_dir(cid)
            v = _load_or_none(cdir / "verdict.json")
            a = _load_or_none(cdir / "act.json")
            verdict = v.get("computed_verdict", "?") if v else "—"
            decision = a.get("decision", "?") if a else "—"
            metric = (
                f"{v.get('metric_name', '?')}={v.get('metric_value', '?')}"
                if v else ""
            )
            print(f"  cycle {cid}: verdict={verdict} {C.DIM}{metric}{C.RESET} → decision={decision}")

    def do_tree(self, arg: str) -> None:
        """tree — show session directory tree"""
        for p in sorted(self.session.root.rglob("*")):
            if any(part.startswith(".") for part in p.relative_to(self.session.root).parts):
                continue
            depth = len(p.relative_to(self.session.root).parts) - 1
            mark = "/" if p.is_dir() else ""
            print(f"  {'  ' * depth}{p.name}{mark}")

    def do_plan(self, arg: str) -> None:
        """plan [N]   — print plan.json for cycle N (default: latest)"""
        self._print_cycle_file(arg, "plan.json")

    def do_verdict(self, arg: str) -> None:
        """verdict [N] — print verdict.json for cycle N (default: latest)"""
        self._print_cycle_file(arg, "verdict.json")

    def do_decision(self, arg: str) -> None:
        """decision [N] — print act.json for cycle N (default: latest)"""
        self._print_cycle_file(arg, "act.json")

    def do_tail(self, arg: str) -> None:
        """tail [N] — show last N lines of current cycle's messages.jsonl (default 20)"""
        self._tail_journal(arg, "messages.jsonl")

    def do_actlog(self, arg: str) -> None:
        """actlog [N] — show last N lines of current cycle's act_messages.jsonl"""
        self._tail_journal(arg, "act_messages.jsonl")

    def do_sessions(self, arg: str) -> None:
        """sessions — list sessions in sessions/ that you can --resume"""
        ids = list_sessions(self.sessions_dir)
        if not ids:
            print(f"(none in {self.sessions_dir}/)")
            return
        for sid in ids:
            cur = "  *" if Path(self.sessions_dir).resolve() / sid == self.session.root.resolve() else "   "
            print(f"{cur} {sid}")

    def do_logs(self, arg: str) -> None:
        """logs [N] — list logs/ (externalized bash outputs) for cycle N (default: latest)"""
        cid = self._resolve_cycle(arg)
        if cid is None:
            return
        ldir = self.session.cycle_dir(cid) / "logs"
        if not ldir.exists():
            print("(no logs dir)")
            return
        files = sorted(ldir.iterdir())
        if not files:
            print("(empty)")
            return
        for p in files:
            print(f"  {p.relative_to(self.session.root)}  {p.stat().st_size}B")

    # ---- execution --------------------------------------------------------

    def do_step(self, arg: str) -> None:
        """step — run ONE full PDCA cycle (inner + Act)"""
        try:
            self.orch.run_one_cycle()
        except KeyboardInterrupt:
            print("\n^C — interrupted (state preserved on disk)")

    def do_inner(self, arg: str) -> None:
        """inner — run inner loop (Plan + Do + Check) for the current open cycle"""
        cid = self.orch.next_cycle_id()
        if self.session.cycle_is_closed(cid):
            print(f"cycle {cid} already closed; use `decide` to run Act, or `step` for next cycle")
            return
        try:
            self.orch.run_inner(cid)
        except KeyboardInterrupt:
            print("\n^C — interrupted")

    def do_decide(self, arg: str) -> None:
        """decide — run Act for the current cycle (must be closed)"""
        cid = self.orch.next_cycle_id()
        if not self.session.cycle_is_closed(cid):
            print(f"cycle {cid} is not closed yet; run `inner` or `step` first")
            return
        try:
            self.orch.run_act(cid)
            self.orch._update_state_md(cid, json.loads((self.session.cycle_dir(cid) / "act.json").read_text()))
        except KeyboardInterrupt:
            print("\n^C — interrupted")

    def do_run(self, arg: str) -> None:
        """run [N] — run up to N cycles (default: orch.max_cycles), stops at standardize/abandon"""
        n = int(arg) if arg.strip() else self.orch.max_cycles
        original = self.orch.max_cycles
        self.orch.max_cycles = n
        try:
            self.orch.run()
        except KeyboardInterrupt:
            print("\n^C — interrupted (state preserved on disk)")
        finally:
            self.orch.max_cycles = original

    # ---- config -----------------------------------------------------------

    def do_model(self, arg: str) -> None:
        """model [name] — show or change the model"""
        if arg.strip():
            self.orch.model = arg.strip()
            print(f"model = {self.orch.model}")
        else:
            print(self.orch.model)

    def do_max_cycles(self, arg: str) -> None:
        """max_cycles [N] — show or change cycle cap for `run`"""
        if arg.strip():
            self.orch.max_cycles = int(arg)
        print(f"max_cycles = {self.orch.max_cycles}")

    def do_auth(self, arg: str) -> None:
        """auth [status|login|login-manual] — inspect or refresh ChatGPT OAuth login"""
        action = arg.strip() or "status"
        if action == "status":
            print(describe_auth(self.auth_mode))
            return
        if action not in {"login", "login-manual"}:
            print("usage: auth [status|login|login-manual]")
            return
        try:
            tokens = login_chatgpt(manual=action == "login-manual")
            self.orch.client = make_openai_client("chatgpt")
            self.auth_mode = "chatgpt"
        except AuthError as e:
            print(f"error: {e}")
            return
        account = f" (account {tokens.accountId})" if tokens.accountId else ""
        print(f"ChatGPT OAuth login saved{account}")

    # ---- exit -------------------------------------------------------------

    def do_quit(self, arg: str) -> bool:
        """quit — exit"""
        return True

    do_exit = do_quit
    do_EOF = do_quit

    def emptyline(self) -> None:
        pass

    def default(self, line: str) -> None:
        print(f"unknown command: {shlex.split(line)[0] if line.strip() else ''}. Try `help`.")

    # ---- helpers ----------------------------------------------------------

    def _resolve_cycle(self, arg: str) -> int | None:
        if arg.strip():
            try:
                return int(arg)
            except ValueError:
                print(f"not an integer: {arg}")
                return None
        latest = self.session.latest_cycle()
        if latest is None:
            print("(no cycles yet)")
        return latest

    def _print_cycle_file(self, arg: str, name: str) -> None:
        cid = self._resolve_cycle(arg)
        if cid is None:
            return
        p = self.session.cycle_dir(cid) / name
        if not p.exists():
            print(f"(no {name} in cycle {cid})")
            return
        print(p.read_text())

    def _tail_journal(self, arg: str, name: str) -> None:
        cid = self._resolve_cycle("")
        if cid is None:
            return
        n = int(arg) if arg.strip() else 20
        p = self.session.cycle_dir(cid) / name
        if not p.exists():
            print(f"(no {name} in cycle {cid})")
            return
        lines = p.read_text().splitlines()[-n:]
        for raw in lines:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                print(raw)
                continue
            print(_format_journal_line(msg))


def _load_or_none(p: Path) -> dict[str, Any] | None:
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return None


def _format_journal_line(msg: dict[str, Any]) -> str:
    role = msg.get("role")
    if role == "system":
        return f"{C.DIM}system: {(msg.get('content') or '')[:80]}...{C.RESET}"
    if role == "user":
        return f"{C.DIM}user: {(msg.get('content') or '')[:120]}{C.RESET}"
    if role == "assistant":
        tcs = msg.get("tool_calls") or []
        if tcs:
            names = " + ".join(tc["function"]["name"] for tc in tcs)
            return f"{C.CYAN}assistant → {names}{C.RESET}"
        return f"assistant: {(msg.get('content') or '')[:120]}"
    if role == "tool":
        content = msg.get("content", "")
        head = content.splitlines()[0] if content else ""
        return f"  {C.GREEN}tool[{(msg.get('tool_call_id') or '')[-6:]}]{C.RESET}: {head[:140]}"
    return str(msg)


# --- entry ------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(
        prog="pdca-repl",
        description="PDCA agent REPL. Starts a new session by default; pass --resume to continue one.",
    )
    p.add_argument("--resume", metavar="SESSION_ID",
                   help="Resume an existing session (id under sessions/, or a path containing '/').")
    p.add_argument("--goal", help="Seed goal for a new session (ignored when --resume).")
    p.add_argument("--sessions-dir", default=DEFAULT_SESSIONS_ROOT,
                   help=f"Directory holding sessions (default: {DEFAULT_SESSIONS_ROOT}/).")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--max-cycles", type=int, default=5)
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--quiet", action="store_true", help="Suppress prose updates from the agent")
    p.add_argument("--auth", choices=("auto", "api-key", "chatgpt"), default="auto",
                   help="OpenAI auth mode. auto uses OPENAI_API_KEY first, then ChatGPT OAuth.")
    p.add_argument("--login-chatgpt", action="store_true",
                   help="Run ChatGPT/Codex OAuth login before entering the REPL.")
    p.add_argument("--manual-login", action="store_true",
                   help="Do not bind localhost or open a browser; paste the OAuth redirect/code.")
    args = p.parse_args()

    if args.no_color or not sys.stdout.isatty():
        C.disable()

    try:
        session_path, session_id, is_new = resolve_session_path(args.resume, args.sessions_dir)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        avail = list_sessions(args.sessions_dir)
        if avail:
            print(f"available sessions in {args.sessions_dir}/: {', '.join(avail)}", file=sys.stderr)
        return 2

    session = SessionDir(session_path)
    workspace = Path.cwd()
    print(f"{C.BOLD}workspace:{C.RESET} {workspace}")
    if is_new:
        print(f"{C.BOLD}new session:{C.RESET} {session_id}  ({session_path})")
        if args.goal:
            session.goal_path.write_text(args.goal.strip() + "\n")
            print(f"goal written to {session.goal_path}")
        else:
            print(f"{C.DIM}(no goal yet — set with `goal <text>` at the prompt before `step`/`run`){C.RESET}")
    else:
        print(f"{C.BOLD}resumed session:{C.RESET} {session_id}  ({session_path})")
        if args.goal:
            print(f"{C.YELLOW}--goal ignored on resume{C.RESET}")

    if args.login_chatgpt:
        try:
            tokens = login_chatgpt(manual=args.manual_login)
        except AuthError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        account = f" (account {tokens.accountId})" if tokens.accountId else ""
        print(f"{C.BOLD}ChatGPT OAuth login saved{C.RESET}{account}")
    effective_auth = "chatgpt" if args.login_chatgpt and args.auth == "auto" else args.auth

    try:
        client = make_openai_client(effective_auth)
    except AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"{C.BOLD}auth:{C.RESET} {describe_auth(effective_auth)}")

    orch = Orchestrator(
        session=session,
        client=client,
        model=args.model,
        max_cycles=args.max_cycles,
        workspace_dir=workspace,
        on_event=make_printer(verbose=not args.quiet),
    )
    PDCARepl(orch, sessions_dir=args.sessions_dir, auth_mode=effective_auth).cmdloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
