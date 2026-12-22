"""Stands in for a Durable Object's `storage.sql.exec`, with its limits, over sqlite3."""

from threading import RLock


def sqlite_runner(connection):
    lock = RLock()

    def run(sql, params):
        assert len(params) <= 100, "a Durable Object binds at most 100 values"
        assert not any(isinstance(p, int) and abs(p) > 2**53 for p in params)
        word = sql.split(None, 1)[0].upper()
        assert word not in {"BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT"}
        assert not sql.upper().startswith("PRAGMA TEMP.")
        with lock:
            cursor = connection.execute(sql, params)
            names = [d[0] for d in cursor.description] if cursor.description else None
            return names, cursor.fetchall()

    return run
