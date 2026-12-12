"""Explicit database schema migration and concurrent index CLI."""
from __future__ import annotations

import os
from pathlib import Path

from flask import Flask
from sqlalchemy import text

from models import db, init_app_database


PERF_INDEX_SQL = Path(__file__).resolve().parent / "migrations" / "20261208_perf_indexes.sql"


def _sql_statements(raw_sql: str) -> list[str]:
    lines = [
        line for line in raw_sql.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    return [stmt.strip() for stmt in "\n".join(lines).split(";") if stmt.strip()]


def run_migrations() -> dict[str, int | str]:
    """Run startup DDL migrations explicitly and apply concurrent PG indexes."""
    prev_skip = os.environ.get("SKIP_STARTUP_SCHEMA_MIGRATIONS")
    os.environ["SKIP_STARTUP_SCHEMA_MIGRATIONS"] = "false"
    try:
        cli_app = Flask("migrate_db")
        init_app_database(cli_app)
        applied_indexes = 0
        with cli_app.app_context():
            dialect = db.engine.dialect.name
            if dialect == "postgresql" and PERF_INDEX_SQL.is_file():
                statements = _sql_statements(PERF_INDEX_SQL.read_text(encoding="utf-8"))
                with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    for stmt in statements:
                        conn.execute(text(stmt))
                        applied_indexes += 1
        return {"dialect": dialect, "applied_indexes": applied_indexes}
    finally:
        if prev_skip is None:
            os.environ.pop("SKIP_STARTUP_SCHEMA_MIGRATIONS", None)
        else:
            os.environ["SKIP_STARTUP_SCHEMA_MIGRATIONS"] = prev_skip


def main() -> int:
    result = run_migrations()
    print(f"migrate_db complete: dialect={result['dialect']} applied_indexes={result['applied_indexes']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
