"""Headless CLI entry.

Start a NEW session:
    python -m pdca_agent --goal "..."

Resume an existing session:
    python -m pdca_agent --resume <session_id>
"""
from __future__ import annotations

import argparse
import sys

from .auth import AuthError, describe_auth, login_chatgpt, make_openai_client
from .orchestrator import DEFAULT_MODEL, Orchestrator, make_validate_cmd_fn
from .session import (
    DEFAULT_SESSIONS_ROOT,
    SessionDir,
    list_sessions,
    resolve_session_path,
)


def main() -> int:
    p = argparse.ArgumentParser(prog="pdca_agent")
    p.add_argument("--resume", metavar="SESSION_ID",
                   help="Resume an existing session (id under sessions/, or a path containing '/').")
    p.add_argument("--goal", help="Seed goal for a new session (required for new sessions; ignored on resume).")
    p.add_argument("--sessions-dir", default=DEFAULT_SESSIONS_ROOT)
    p.add_argument("--max-cycles", type=int, default=5)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--auth", choices=("auto", "api-key", "chatgpt"), default="auto",
                   help="OpenAI auth mode. auto uses OPENAI_API_KEY first, then ChatGPT OAuth.")
    p.add_argument("--login-chatgpt", action="store_true",
                   help="Run ChatGPT/Codex OAuth login before starting.")
    p.add_argument("--manual-login", action="store_true",
                   help="Do not bind localhost or open a browser; paste the OAuth redirect/code.")
    p.add_argument("--validate-cmd", default="",
                   help=(
                       "Shell command that validates the workspace after each inner cycle. "
                       "The workspace path is appended as the last argument. "
                       "The command must print JSON to stdout with keys: "
                       "overall, validity, quality, expertise, blocking_gaps. "
                       "Example: --validate-cmd 'python benchmarks/tasks/my_task/evaluate.py'"
                   ))
    args = p.parse_args()

    if args.login_chatgpt:
        try:
            tokens = login_chatgpt(manual=args.manual_login)
        except AuthError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        account = f" (account {tokens.accountId})" if tokens.accountId else ""
        print(f"ChatGPT OAuth login saved{account}")
    effective_auth = "chatgpt" if args.login_chatgpt and args.auth == "auto" else args.auth

    try:
        session_path, session_id, is_new = resolve_session_path(args.resume, args.sessions_dir)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        avail = list_sessions(args.sessions_dir)
        if avail:
            print(f"available sessions in {args.sessions_dir}/: {', '.join(avail)}", file=sys.stderr)
        return 2

    session = SessionDir(session_path)
    if is_new:
        if not args.goal and not session.goal_path.exists():
            print("error: --goal required for new sessions", file=sys.stderr)
            return 2
        if args.goal:
            session.goal_path.write_text(args.goal.strip() + "\n")
        print(f"new session: {session_id}  ({session_path})")
    else:
        print(f"resumed session: {session_id}  ({session_path})")
        if args.goal:
            print("(--goal ignored on resume)")

    try:
        client = make_openai_client(effective_auth)
    except AuthError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"auth: {describe_auth(effective_auth)}")

    eval_fn = make_validate_cmd_fn(args.validate_cmd) if args.validate_cmd else None
    orch = Orchestrator(
        session=session, client=client, model=args.model, max_cycles=args.max_cycles,
        eval_fn=eval_fn,
    )
    print(orch.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
