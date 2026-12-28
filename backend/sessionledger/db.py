from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def connect(dsn: str, autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=autocommit, connect_timeout=3)


def migrate(dsn: str) -> list[str]:
    applied_now = []
    with connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            version = int(f.name.split("_")[0])
            if version in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text())
                conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (version,))
            applied_now.append(f.name)
    return applied_now


def schema_version(dsn: str) -> int:
    with connect(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT max(version) AS v FROM schema_migrations").fetchone()
        return row["v"] or 0
