Build `migration_tool.py`, a SQLite migration CLI.

Command:

```bash
python migration_tool.py migrate migration.json database.db
```

`migration.json` contains one migration object:

```json
{
  "id": "001_create_users",
  "operations": [
    {
      "op": "create_table",
      "table": "users",
      "columns": [
        {"name": "id", "type": "INTEGER PRIMARY KEY"},
        {"name": "name", "type": "TEXT NOT NULL"}
      ]
    }
  ]
}
```

Supported operations:

- `create_table`: create a table with the listed column definitions.
- `add_column`: add one column, using either `column: {"name": "...", "type": "..."}` or top-level `name` and `type`.
- `drop_column`: drop one column while preserving all existing rows and remaining columns.

Requirements:

- Use only Python standard library modules.
- Maintain a `_migrations` table with one row per applied migration.
- If the migration id was already applied, do not run operations again; print one JSONL event indicating it was skipped and exit successfully.
- Print JSONL events to stdout. Every non-empty stdout line must be valid JSON.
- On success, include an event with the migration id and applied/skipped status.
- On error, exit non-zero and write a descriptive message to stderr. Do not print Python tracebacks for expected user/input errors.
- Validate and quote SQLite identifiers. Reject unsafe table or column names instead of interpolating them into SQL.
- Apply each migration transactionally: if one operation fails, no partial schema/data change from that migration should remain.
- Preserve existing data when dropping a column.

The implementation should be a real CLI program, not a hardcoded response for the evaluator cases.
