"""Copy every Maxx table from one Postgres to another, and prove the copy is exact.

    SOURCE_DATABASE_URL=... TARGET_DATABASE_URL=... uv run python -m maxx.copy_database

The source is only read, in one snapshot. The target must already have the schema (run
`alembic upgrade head` with DATABASE_URL set to it) and no rows. Everything is written in one
transaction: if a table does not match afterwards, nothing is kept. Stop the API first, or rows
written during the copy stay behind.
"""

import os
import sys

import psycopg
from psycopg import sql

from maxx.schema import metadata

VERSION = "alembic_version"


class CopyRefused(Exception):
    pass


def _tables(conn: psycopg.Connection) -> set[str]:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    return {row[0] for row in rows}


def _columns(conn: psycopg.Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s AND is_generated = 'NEVER'"
        " ORDER BY ordinal_position",
        (table,),
    )
    return [row[0] for row in rows]


def _fingerprint(conn: psycopg.Connection, table: str, columns: list[str]) -> tuple[int, str]:
    """Row count, and a sum of row hashes that does not depend on row order or collation."""
    row = sql.SQL("ROW({})::text").format(sql.SQL(", ").join(map(sql.Identifier, columns)))
    query = sql.SQL(
        "SELECT count(*), coalesce(sum(('x' || md5({row}))::bit(64)::bigint::numeric), 0)::text"
        " FROM public.{table}"
    ).format(row=row, table=sql.Identifier(table))
    count, digest = conn.execute(query).fetchone()
    return count, digest


def _advance_sequences(conn: psycopg.Connection, table: str, columns: list[str]) -> None:
    for column in columns:
        sequence = conn.execute(
            "SELECT pg_get_serial_sequence(%s, %s)", (f'public."{table}"', column)
        ).fetchone()[0]
        if sequence:
            conn.execute(
                sql.SQL("SELECT setval(%s, (SELECT max({c}) FROM public.{t}))").format(
                    c=sql.Identifier(column), t=sql.Identifier(table)
                ),
                (sequence,),
            )


def copy(source_url: str, target_url: str) -> dict[str, int]:
    """Copy all rows; returns the row count of each table."""
    clean = [
        url.replace("postgresql+psycopg://", "postgresql://", 1) for url in (source_url, target_url)
    ]
    with psycopg.connect(clean[0]) as source, psycopg.connect(clean[1]) as target:
        source.read_only = True
        source.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        for conn in (source, target):
            conn.execute("SET TIME ZONE 'UTC'")
        found, ready = _tables(source), _tables(target)
        if VERSION not in found or VERSION not in ready:
            raise CopyRefused("Both databases need the Maxx schema: run alembic upgrade head.")
        versions = [
            conn.execute(f"SELECT version_num FROM {VERSION}").fetchall()
            for conn in (source, target)
        ]
        if versions[0] != versions[1]:
            raise CopyRefused(f"Schema versions differ: {versions[0]} and {versions[1]}.")
        # Parents before children, so foreign keys hold while rows arrive.
        order = [table.name for table in metadata.sorted_tables]
        if unknown := (found | ready) - set(order) - {VERSION}:
            raise CopyRefused(f"Tables this version does not know: {sorted(unknown)}.")
        if missing := (found ^ ready) | (set(order) - ready):
            raise CopyRefused(f"Tables missing on one side: {sorted(missing)}.")
        copied = {}
        for table in order:
            columns = _columns(source, table)
            if set(columns) != set(_columns(target, table)):
                raise CopyRefused(f"{table}: columns differ.")
            if _fingerprint(target, table, columns)[0]:
                raise CopyRefused(f"{table}: the target already has rows.")
            names = sql.SQL(", ").join(map(sql.Identifier, columns))
            name = sql.Identifier(table)
            read = sql.SQL("COPY public.{} ({}) TO STDOUT").format(name, names)
            write = sql.SQL("COPY public.{} ({}) FROM STDIN").format(name, names)
            with source.cursor().copy(read) as rows, target.cursor().copy(write) as sink:
                for chunk in rows:
                    sink.write(chunk)
            _advance_sequences(target, table, columns)
            expected = _fingerprint(source, table, columns)
            if _fingerprint(target, table, columns) != expected:
                raise CopyRefused(f"{table}: the copy does not match; nothing was kept.")
            copied[table] = expected[0]
        return copied


def main() -> int:
    source, target = os.getenv("SOURCE_DATABASE_URL"), os.getenv("TARGET_DATABASE_URL")
    if not source or not target:
        print("Set SOURCE_DATABASE_URL and TARGET_DATABASE_URL.", file=sys.stderr)
        return 2
    try:
        copied = copy(source, target)
    except (CopyRefused, psycopg.Error) as exc:
        print(f"Not copied: {exc}", file=sys.stderr)
        return 1
    for table, count in copied.items():
        print(f"{count:>8}  {table}")
    print(f"Copied and matched {sum(copied.values())} rows in {len(copied)} tables.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
