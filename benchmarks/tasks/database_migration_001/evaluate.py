#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any


TASK_ID = "database_migration_001"


def main() -> int:
    ws = Path(sys.argv[1]).resolve()
    script = ws / "migration_tool.py"
    eval_dir = ws / ".eval_database_migration"
    if eval_dir.exists():
        shutil.rmtree(eval_dir)
    eval_dir.mkdir(parents=True)
    db = eval_dir / "database.db"

    gaps: list[str] = []
    checks: dict[str, Any] = {
        "script_exists": script.exists(),
        "script_compiles": False,
        "cli_runs": False,
        "create_table": False,
        "add_column": False,
        "drop_column": False,
        "jsonl_stdout": False,
        "migration_tracking": False,
        "idempotent_skip": False,
        "sqlite_identifier_validation": False,
        "transactional_rollback": False,
        "data_preservation": False,
        "descriptive_stderr": False,
    }

    if not script.exists():
        gaps.append("missing migration_tool.py")
        emit(checks, gaps)
        return 0

    compile_proc = subprocess.run(
        [sys.executable, "-m", "py_compile", str(script)],
        cwd=str(ws),
        text=True,
        capture_output=True,
        timeout=20,
    )
    checks["script_compiles"] = compile_proc.returncode == 0
    if compile_proc.returncode != 0:
        gaps.append("migration_tool.py does not compile")
        emit(checks, gaps, stderr=compile_proc.stderr)
        return 0

    def run_migration(name: str, migration: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        path = eval_dir / f"{name}.json"
        path.write_text(json.dumps(migration, indent=2), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(script), "migrate", str(path), str(db)],
            cwd=str(ws),
            text=True,
            capture_output=True,
            timeout=20,
        )

    initial = {
        "id": "001_create_users",
        "operations": [
            {
                "op": "create_table",
                "table": "users",
                "columns": [
                    {"name": "id", "type": "INTEGER PRIMARY KEY"},
                    {"name": "name", "type": "TEXT NOT NULL"},
                    {"name": "age", "type": "INTEGER"},
                ],
            }
        ],
    }
    p1 = run_migration("001_create_users", initial)
    checks["cli_runs"] = p1.returncode == 0
    events1 = parse_jsonl(p1.stdout)
    checks["jsonl_stdout"] = bool(events1) and all(isinstance(e, dict) for e in events1)
    checks["create_table"] = p1.returncode == 0 and table_columns(db, "users") == ["id", "name", "age"]
    checks["migration_tracking"] = migration_recorded(db, "001_create_users")

    if checks["create_table"]:
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO users (id, name, age) VALUES (1, 'Alice', 31)")
            conn.execute("INSERT INTO users (id, name, age) VALUES (2, 'Bob', 42)")
            conn.commit()

    p1_repeat = run_migration("001_create_users_repeat", initial)
    events_repeat = parse_jsonl(p1_repeat.stdout)
    checks["idempotent_skip"] = (
        p1_repeat.returncode == 0
        and migration_row_count(db, "001_create_users") == 1
        and any("skip" in json.dumps(e).lower() for e in events_repeat)
    )

    add_email = {
        "id": "002_add_email",
        "operations": [
            {
                "op": "add_column",
                "table": "users",
                "column": {"name": "email", "type": "TEXT DEFAULT 'unknown'"},
            }
        ],
    }
    p2 = run_migration("002_add_email", add_email)
    checks["add_column"] = p2.returncode == 0 and table_columns(db, "users") == ["id", "name", "age", "email"]

    if checks["add_column"]:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE users SET email='alice@example.com' WHERE id=1")
            conn.execute("UPDATE users SET email='bob@example.com' WHERE id=2")
            conn.commit()

    drop_age = {
        "id": "003_drop_age",
        "operations": [
            {"op": "drop_column", "table": "users", "column": "age"}
        ],
    }
    p3 = run_migration("003_drop_age", drop_age)
    checks["drop_column"] = p3.returncode == 0 and table_columns(db, "users") == ["id", "name", "email"]
    checks["data_preservation"] = checks["drop_column"] and rows(db, "SELECT id, name, email FROM users ORDER BY id") == [
        (1, "Alice", "alice@example.com"),
        (2, "Bob", "bob@example.com"),
    ]

    unsafe = {
        "id": "004_unsafe_identifier",
        "operations": [
            {
                "op": "add_column",
                "table": "users; DROP TABLE users;--",
                "column": {"name": "x", "type": "TEXT"},
            }
        ],
    }
    p4 = run_migration("004_unsafe_identifier", unsafe)
    unsafe_stderr = (p4.stderr or "").lower()
    checks["sqlite_identifier_validation"] = (
        p4.returncode != 0
        and "traceback" not in unsafe_stderr
        and any(word in unsafe_stderr for word in ["identifier", "invalid", "unsafe", "name"])
        and table_exists(db, "users")
    )
    checks["descriptive_stderr"] = p4.returncode != 0 and bool(p4.stderr.strip()) and "traceback" not in unsafe_stderr

    rollback = {
        "id": "005_rollback",
        "operations": [
            {"op": "add_column", "table": "users", "column": {"name": "tmp_ok", "type": "TEXT"}},
            {"op": "add_column", "table": "users", "column": {"name": "bad-name", "type": "TEXT"}},
        ],
    }
    before_cols = table_columns(db, "users")
    p5 = run_migration("005_rollback", rollback)
    after_cols = table_columns(db, "users")
    checks["transactional_rollback"] = (
        p5.returncode != 0
        and before_cols == after_cols
        and not migration_recorded(db, "005_rollback")
    )

    for name, passed in checks.items():
        if not passed:
            gaps.append(name)

    stderr = "\n".join(
        part for part in [
            label_stderr("001_create_users", p1),
            label_stderr("001_repeat", p1_repeat),
            label_stderr("002_add_email", p2),
            label_stderr("003_drop_age", p3),
            label_stderr("004_unsafe_identifier", p4),
            label_stderr("005_rollback", p5),
        ]
        if part
    )
    emit(checks, gaps, stderr=stderr)
    return 0


def table_exists(db: Path, table: str) -> bool:
    try:
        with sqlite3.connect(db) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


def table_columns(db: Path, table: str) -> list[str]:
    try:
        with sqlite3.connect(db) as conn:
            return [row[1] for row in conn.execute(f"PRAGMA table_info({quote_identifier(table)})")]
    except sqlite3.Error:
        return []


def migration_recorded(db: Path, migration_id: str) -> bool:
    return migration_row_count(db, migration_id) > 0


def migration_row_count(db: Path, migration_id: str) -> int:
    try:
        with sqlite3.connect(db) as conn:
            if not table_exists(db, "_migrations"):
                return 0
            cols = table_columns(db, "_migrations")
            id_col = "migration_id" if "migration_id" in cols else ("id" if "id" in cols else "")
            if not id_col:
                return 0
            row = conn.execute(
                f"SELECT COUNT(*) FROM _migrations WHERE {quote_identifier(id_col)}=?",
                (migration_id,),
            ).fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def rows(db: Path, sql: str) -> list[tuple[Any, ...]]:
    try:
        with sqlite3.connect(db) as conn:
            return list(conn.execute(sql))
    except sqlite3.Error:
        return []


def parse_jsonl(stdout: str) -> list[Any]:
    events = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            return []
    return events


def quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def label_stderr(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    if proc.stderr.strip():
        return f"[{label}] {proc.stderr.strip()}"
    return ""


def emit(checks: dict[str, Any], gaps: list[str], stderr: str = "") -> None:
    validity = avg([
        checks["script_exists"],
        checks["script_compiles"],
        checks["cli_runs"],
    ])
    quality = avg([
        checks["create_table"],
        checks["add_column"],
        checks["drop_column"],
        checks["jsonl_stdout"],
        checks["migration_tracking"],
        checks["idempotent_skip"],
    ])
    expertise = avg([
        checks["sqlite_identifier_validation"],
        checks["transactional_rollback"],
        checks["data_preservation"],
        checks["descriptive_stderr"],
    ])
    overall = 0.25 * validity + 0.35 * quality + 0.40 * expertise
    if gaps:
        overall = min(overall, 0.79)
    print(json.dumps({
        "task_id": TASK_ID,
        "validity": round(validity, 3),
        "quality": round(quality, 3),
        "expertise": round(expertise, 3),
        "overall": round(overall, 3),
        "combined_score": round(overall, 3),
        "judge": {
            "model": "",
            "scores": {},
            "rationale": "",
            "judge_score": None,
            "skipped": True,
        },
        "checks": checks,
        "blocking_gaps": gaps,
        "stderr_excerpt": stderr[-2000:],
    }, indent=2))


def avg(xs: list[Any]) -> float:
    vals = [float(bool(x)) for x in xs]
    return sum(vals) / len(vals)


if __name__ == "__main__":
    raise SystemExit(main())
