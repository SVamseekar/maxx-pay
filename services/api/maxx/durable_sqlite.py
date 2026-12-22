"""SQLAlchemy on a Cloudflare Durable Object's built-in SQLite, with working rollback.

A Durable Object runs one statement at a time through `storage.sql.exec` and refuses BEGIN and
SAVEPOINT. Cloudflare commits everything written between two awaits as one unit, so a crash never
leaves half a transaction, but nothing undoes a transaction that fails and carries on. This driver
does: before each write it keeps the rows about to change, and on rollback it puts them back.

That is only sound because a transaction here never awaits, so no other request runs inside one.
tests/test_durable_sqlite.py checks that for the whole code base.

The driver talks to a `Runner`, a function (sql, params) -> (column names or None, rows), so the
tests run it over the standard library's sqlite3 in autocommit mode.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from sqlalchemy import create_engine
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.base import SQLiteDialect
from sqlalchemy.pool import NullPool

Runner = Callable[[str, Sequence], tuple[list[str] | None, list[tuple]]]

URL = "durable://"
# Durable Objects accept at most 100 bound values per statement and exact integers up to 2**53.
MAX_BOUND = 100
MAX_EXACT_INT = 2**53

apilevel, threadsafety, paramstyle = "2.0", 1, "qmark"
Binary = bytes
sqlite_version, sqlite_version_info = "3.46.0", (3, 46, 0)


class Error(Exception):
    pass


class InterfaceError(Error):
    pass


class DatabaseError(Error):
    pass


class DataError(DatabaseError):
    pass


class OperationalError(DatabaseError):
    pass


class IntegrityError(DatabaseError):
    pass


class InternalError(DatabaseError):
    pass


class ProgrammingError(DatabaseError):
    pass


class NotSupportedError(DatabaseError):
    pass


_runner: Runner | None = None


def use(runner: Runner) -> None:
    """Set where statements run. One Durable Object per process, so one runner."""
    global _runner
    _runner = runner


# --- reading just enough SQL ----------------------------------------------------------------------

_TOKEN = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|[()?]|[A-Za-z_][A-Za-z0-9_]*""")
_INSERT = re.compile(r'\s*INSERT INTO ("(?:[^"]|"")*"|\w+)\s*(?:\(([^)]*)\))?', re.I)
_UPDATE = re.compile(r'\s*UPDATE ("(?:[^"]|"")*"|\w+)\s+SET\b', re.I)
_DELETE = re.compile(r'\s*DELETE FROM ("(?:[^"]|"")*"|\w+)', re.I)
_CONFLICT = re.compile(r"\bON CONFLICT\s*\(([^)]*)\)", re.I)


def _find(sql: str, word: str, start: int = 0) -> tuple[int, int]:
    """Position of a keyword outside quotes and parentheses, and the placeholders before it.
    (-1, all of them) if it is absent."""
    depth = marks = 0
    for token in _TOKEN.finditer(sql):
        text = token.group()
        if text == "?":
            marks += 1
        elif text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
        elif depth == 0 and token.start() >= start and text.upper() == word:
            return token.start(), marks
    return -1, marks


def _literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool | int):
        return str(int(value))
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return f"x'{bytes(value).hex()}'"
    if "\0" in value:
        return f"CAST(x'{value.encode().hex()}' AS TEXT)"
    return "'" + value.replace("'", "''") + "'"


def fit(sql: str, params: Sequence) -> tuple[str, list]:
    """Write into the statement what cannot be bound: values past the limit, and integers a
    JavaScript number would round."""

    def exact(value) -> bool:
        return not isinstance(value, int) or abs(value) <= MAX_EXACT_INT

    if len(params) <= MAX_BOUND and all(map(exact, params)):
        return sql, list(params)
    bound: list = []
    values = iter(params)

    def place(token: re.Match) -> str:
        if token.group() != "?":
            return token.group()
        value = next(values)
        if exact(value) and len(bound) < MAX_BOUND:
            bound.append(value)
            return "?"
        return _literal(value)

    return _TOKEN.sub(place, sql), bound


# --- the driver -----------------------------------------------------------------------------------


class Connection:
    def __init__(self, runner: Runner):
        self._run = runner
        self._undo: list[tuple[str, list]] = []  # newest last

    def cursor(self) -> Cursor:
        return Cursor(self)

    def commit(self) -> None:
        self._undo.clear()

    def rollback(self) -> None:
        while self._undo:
            self.run(*self._undo.pop())

    def close(self) -> None:
        self.rollback()

    def run(self, sql: str, params: Sequence = ()) -> tuple[list[str] | None, list[tuple]]:
        try:
            return self._run(*fit(sql, params))
        except Error:
            raise
        except Exception as exc:
            message = str(exc)
            kind = IntegrityError if "constraint" in message.lower() else OperationalError
            raise kind(message) from None

    # Each write returns (names, rows, rowcount) and leaves its undo steps behind.

    def write(self, sql: str, params: Sequence) -> tuple[list[str] | None, list[tuple], int]:
        if match := _INSERT.match(sql):
            return self._insert(sql, params, match)
        if match := _UPDATE.match(sql):
            where, before = _find(sql, "WHERE", match.end())
            if _find(sql, "FROM", match.end())[0] >= 0:
                raise NotSupportedError("UPDATE ... FROM cannot be rolled back here.")
        elif match := _DELETE.match(sql):
            where, before = _find(sql, "WHERE", match.end())
        else:
            raise NotSupportedError("This write cannot be rolled back here: " + sql[:60])
        table = match.group(1)
        end, marks = _find(sql, "RETURNING", match.end())
        condition = sql[where : end if end >= 0 else None] if where >= 0 else ""
        values = params[before:marks] if where >= 0 else []
        names, rows = self.run(f"SELECT rowid AS undo_rowid, * FROM {table} {condition}", values)
        result = self.run(sql, params)
        self._keep(table, names, rows, deleted=sql.lstrip()[:6].upper() == "DELETE")
        return (*result, len(rows))

    def _keep(self, table: str, names: list[str], rows: list[tuple], deleted: bool) -> None:
        columns = [f'"{name}"' for name in names[1:]]
        if deleted:
            marks = ", ".join("?" * len(names))
            sql = f"INSERT INTO {table} (rowid, {', '.join(columns)}) VALUES ({marks})"
            self._undo += [(sql, list(row)) for row in rows]
        else:
            assign = ", ".join(f"{column} = ?" for column in columns)
            sql = f"UPDATE {table} SET {assign} WHERE rowid = ?"
            self._undo += [(sql, [*row[1:], row[0]]) for row in rows]

    def _insert(self, sql: str, params: Sequence, match: re.Match):
        table, columns = match.group(1), match.group(2)
        existing: tuple[list[str], list[tuple]] = ([], [])
        updates = _find(sql, "DO")[0]
        if updates >= 0 and re.match(r"DO\s+UPDATE\b", sql[updates:], re.I):
            # The row this insert may turn into an update of, found by the conflict's own columns.
            target = _CONFLICT.search(sql)
            values = re.search(r"\bVALUES\s*\(([\s?,]*)\)\s*ON CONFLICT", sql, re.I)
            if not (target and values and columns):
                raise NotSupportedError("This upsert cannot be rolled back here.")
            names = [c.strip().strip('"') for c in columns.split(",")]
            keys = [c.strip().strip('"') for c in target.group(1).split(",")]
            condition = " AND ".join(f'"{key}" = ?' for key in keys)
            existing = self.run(
                f"SELECT rowid AS undo_rowid, * FROM {table} WHERE {condition}",
                [params[names.index(key)] for key in keys],
            )
        returning = _find(sql, "RETURNING")[0] >= 0
        names, rows = self.run(sql + (", rowid" if returning else " RETURNING rowid"), params)
        known = {row[0] for row in existing[1]}
        if known:
            self._keep(table, *existing, deleted=False)
        self._undo += [
            (f"DELETE FROM {table} WHERE rowid = ?", [row[-1]])
            for row in rows
            if row[-1] not in known
        ]
        if returning:
            return names[:-1], [row[:-1] for row in rows], len(rows)
        return None, [], len(rows)


class Cursor:
    arraysize = 1

    def __init__(self, connection: Connection):
        self.connection = connection
        self.description = None
        self.rowcount = -1
        self.lastrowid = None
        self._rows: list[tuple] = []
        self._at = 0

    def execute(self, sql: str, params: Sequence = ()) -> Cursor:
        params = list(params)
        if sql.lstrip()[:6].upper() in {"INSERT", "UPDATE", "DELETE"}:
            names, rows, self.rowcount = self.connection.write(sql, params)
        else:
            (names, rows), self.rowcount = self.connection.run(sql, params), -1
        self.description = [(n, None, None, None, None, None, None) for n in names or []] or None
        self._rows, self._at = rows, 0
        return self

    def executemany(self, sql: str, many) -> Cursor:
        total = 0
        for params in many:
            total += self.execute(sql, params).rowcount
        self.rowcount = total
        return self

    def fetchmany(self, size: int | None = None) -> list[tuple]:
        start, self._at = self._at, min(len(self._rows), self._at + (size or self.arraysize))
        return self._rows[start : self._at]

    def fetchone(self) -> tuple | None:
        return next(iter(self.fetchmany(1)), None)

    def fetchall(self) -> list[tuple]:
        return self.fetchmany(len(self._rows) or 1)

    def close(self) -> None:
        self._rows, self._at = [], 0


def connect(*_args, **_kwargs) -> Connection:
    if _runner is None:
        raise InterfaceError("No Durable Object storage is attached.")
    return Connection(_runner)


class DurableDialect(SQLiteDialect):
    driver = "durable"
    supports_statement_cache = True

    @classmethod
    def import_dbapi(cls):
        import maxx.durable_sqlite as module

        return module

    def create_connect_args(self, url):
        return [], {}

    def _get_server_version_info(self, connection):
        return sqlite_version_info

    def initialize(self, connection):
        self.default_schema_name = "main"
        self.server_version_info = sqlite_version_info

    def do_ping(self, dbapi_connection):
        return True

    def _get_table_pragma(self, connection, pragma, table_name, schema=None):
        # Without a schema prefix: a Durable Object refuses to look at the "temp" one.
        table = self.identifier_preparer.quote_identifier(table_name)
        return connection.exec_driver_sql(f"PRAGMA {pragma}({table})").fetchall()


registry.register("durable", __name__, "DurableDialect")


def durable_engine(runner: Runner | None = None):
    # A connection holds one transaction's undo steps and costs nothing to make, so it is never
    # shared: a second transaction opened inside the first must not commit or undo the first.
    own = {"creator": lambda: Connection(runner)} if runner else {}
    return create_engine(URL, poolclass=NullPool, **own)


def add_missing(engine, metadata) -> list[str]:
    """Bring the stored tables up to this code's: new tables, new columns, new indexes. Alembic
    does this for Postgres; a change that needs more than an addition must be written by hand."""
    from sqlalchemy import inspect
    from sqlalchemy.schema import CreateColumn

    metadata.create_all(engine)
    added = []
    with engine.begin() as db:
        look = inspect(db)
        for table in metadata.sorted_tables:
            have = {column["name"] for column in look.get_columns(table.name)}
            for column in table.columns:
                if column.name not in have:
                    spec = CreateColumn(column).compile(dialect=engine.dialect)
                    db.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {spec}')
                    added.append(f"{table.name}.{column.name}")
    for table in metadata.sorted_tables:
        for index in table.indexes:
            index.create(engine, checkfirst=True)
    return added
