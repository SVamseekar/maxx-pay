"""The Durable Object database driver, run over the standard library's sqlite3."""

import ast
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import (
    Column,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    insert,
    select,
)
from sqlalchemy.dialects.sqlite import insert as upsert
from sqlalchemy.exc import IntegrityError

import maxx
from maxx import durable_sqlite

meta = MetaData()
things = Table(
    "things",
    meta,
    Column("id", String, primary_key=True),
    Column("count", Integer),
    Column("note", String),
    Column("blob", LargeBinary),
)
pairs = Table(
    "pairs",
    meta,
    Column("n", Integer, primary_key=True),
    Column("a", String),
    Column("b", String),
    UniqueConstraint("a", "b"),
)


@pytest.fixture
def engine():
    from durable import sqlite_runner

    durable_sqlite.use(sqlite_runner(sqlite3.connect(":memory:", isolation_level=None)))
    engine = durable_sqlite.durable_engine()
    meta.create_all(engine)
    with engine.begin() as db:
        db.execute(
            insert(things),
            [
                {"id": "a", "count": 1, "note": "it's ?", "blob": b"\x00\xff"},
                {"id": "b", "count": 2, "note": None, "blob": None},
            ],
        )
        db.execute(insert(pairs), [{"a": "x", "b": "y"}, {"a": "x", "b": "z"}])
    return engine


def contents(engine):
    with engine.connect() as db:
        return [
            [tuple(r) for r in db.execute(select(t).order_by(t.primary_key.columns[0]))]
            for t in (things, pairs)
        ]


WRITES = {
    "insert": lambda db: db.execute(insert(things).values(id="c", count=3)),
    "insert many": lambda db: db.execute(insert(pairs), [{"a": "p"}, {"a": "q"}]),
    "insert returning": lambda db: db.execute(insert(pairs).values(a="r").returning(pairs.c.n)),
    "update some": lambda db: db.execute(
        things.update().where(things.c.count == 1).values(count=things.c.count + 5, note="WHERE ?")
    ),
    "update all": lambda db: db.execute(things.update().values(note="same", blob=b"z")),
    "update key": lambda db: db.execute(things.update().where(things.c.id == "a").values(id="q")),
    "update subquery": lambda db: db.execute(
        things.update()
        .values(note=select(pairs.c.b).where(pairs.c.n == 1).scalar_subquery())
        .where(things.c.id.in_(["a", "b"]))
    ),
    "delete some": lambda db: db.execute(things.delete().where(things.c.id == "a")),
    "delete all": lambda db: db.execute(pairs.delete()),
    "upsert existing": lambda db: db.execute(
        upsert(things)
        .values(id="a", count=9)
        .on_conflict_do_update(index_elements=["id"], set_={"count": 9})
    ),
    "upsert new": lambda db: db.execute(
        upsert(things)
        .values(id="n", count=9)
        .on_conflict_do_update(index_elements=["id"], set_={"count": 9})
    ),
    "ignored insert": lambda db: db.execute(
        upsert(things).values(id="a", count=9).on_conflict_do_nothing()
    ),
}


@pytest.mark.parametrize("name", WRITES)
def test_a_failed_transaction_leaves_nothing_behind(engine, name):
    before = contents(engine)
    with pytest.raises(RuntimeError):
        with engine.begin() as db:
            WRITES[name](db)
            raise RuntimeError
    assert contents(engine) == before


def test_every_write_together_is_undone_in_order_and_kept_on_success(engine):
    before = contents(engine)
    order = [n for n in WRITES if n != "insert many"]
    with pytest.raises(RuntimeError):
        with engine.begin() as db:
            for name in order:
                WRITES[name](db)
            raise RuntimeError
    assert contents(engine) == before
    with engine.begin() as db:
        for name in order:
            WRITES[name](db)
    assert contents(engine) != before


def test_a_constraint_failure_undoes_the_statements_before_it(engine):
    before = contents(engine)
    with pytest.raises(IntegrityError):
        with engine.begin() as db:
            db.execute(things.update().values(count=0))
            db.execute(insert(things), [{"id": "new"}, {"id": "a"}])
    assert contents(engine) == before


def test_a_transaction_inside_another_keeps_its_own_outcome(engine):
    with pytest.raises(RuntimeError):
        with engine.begin() as outer:
            outer.execute(insert(things).values(id="outer"))
            with engine.begin() as inner:
                inner.execute(insert(things).values(id="inner"))
            raise RuntimeError
    assert [row[0] for row in contents(engine)[0]] == ["a", "b", "inner"]


def test_row_counts(engine):
    with engine.begin() as db:
        assert WRITES["update some"](db).rowcount == 1
        assert WRITES["update some"](db).rowcount == 0
        assert WRITES["ignored insert"](db).rowcount == 0
        assert WRITES["insert"](db).rowcount == 1
        assert WRITES["delete all"](db).rowcount == 2


def test_more_values_than_can_be_bound_and_integers_javascript_would_round(engine):
    names = ["a", "it's ? \x00 é", *(f"n{i}" for i in range(250))]
    big = 1_797_917_423_336_000_123
    with engine.begin() as db:
        db.execute(insert(things).values(id=names[1], count=big))
    with engine.connect() as db:
        rows = db.execute(select(things.c.id, things.c.count).where(things.c.id.in_(names))).all()
    assert sorted(rows) == [("a", 1), (names[1], big)]


def test_a_new_column_table_and_index_are_added_to_stored_tables(engine):
    newer = MetaData()
    Table(
        "things",
        newer,
        Column("id", String, primary_key=True),
        Column("extra", String, nullable=False, server_default="none", index=True),
    )
    Table("fresh", newer, Column("id", String, primary_key=True))
    assert durable_sqlite.add_missing(engine, newer) == ["things.extra"]
    assert durable_sqlite.add_missing(engine, newer) == []
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT extra FROM things").scalars().all() == ["none"] * 2
        assert db.exec_driver_sql("SELECT count(*) FROM fresh").scalar() == 0


def test_no_transaction_in_the_code_base_awaits():
    """Rollback by undoing is only sound if no other request can run inside a transaction."""
    found = []
    for path in Path(maxx.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.With) and any(
                ".begin()" in ast.unparse(item) or ".connect()" in ast.unparse(item)
                for item in node.items
            ):
                waits = (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom)
                if any(isinstance(inner, waits) for inner in ast.walk(node)):
                    found.append(f"{path.name}:{node.lineno}")
    # main.get_connection yields a connection to /health/ready, which only reads.
    assert [f for f in found if not f.startswith("main.py")] == []
