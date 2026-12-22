"""A Durable Object has 128 MB in all, so whole Blocs are read one at a time and few are kept."""

import json
from decimal import Decimal

from maxx.money.routes import receipts
from maxx.negotiate.blocs import add_member, make_bloc
from maxx.negotiate.routes import ViewCache
from maxx.negotiate.store import BlocStore


def filled(tmp_path, count=4):
    store = BlocStore(f"sqlite:///{tmp_path}/blocs.db")
    for i in range(count):
        bloc = make_bloc(f"b{i}", f"Product {i}", Decimal(100), mode="fixture")
        bloc.product_key = "same" if i % 2 else f"key-{i}"
        add_member(bloc, "buyer", "90")
        store.create(bloc)
    return store


def test_blocs_are_read_one_at_a_time(tmp_path, monkeypatch):
    store, read = filled(tmp_path), []
    get = store.get
    monkeypatch.setattr(store, "get", lambda id: read.append(id) or get(id))
    assert next(store.list()).id == "b0" and read == ["b0"]
    assert [b.id for b in store.list_open("same")] == ["b1", "b3"]
    assert read == ["b0", "b1", "b3"], "only the matching Blocs are read"
    assert [b.id for b in store.list_for_user("buyer")] == ["b0", "b1", "b2", "b3"]
    assert store.ids_for_user("buyer") == ["b0", "b1", "b2", "b3"]
    assert store.find_by_product("same").id == "b1" and store.find_by_product("none") is None


def test_receipts_read_no_bloc_at_all(tmp_path, monkeypatch):
    store = filled(tmp_path)
    monkeypatch.setattr(store, "get", lambda id: 1 / 0)
    assert store.titles()["b2"] == "Product 2"
    user = type("User", (), {"id": "nobody"})()
    assert receipts(user, type("Runtime", (), {"store": store})()) == []


def test_the_view_cache_keeps_one_revision_of_a_bloc_and_stays_within_its_size(tmp_path):
    store, cache = filled(tmp_path), ViewCache()
    for _ in range(5):
        bloc = store.get("b0")
        store.save(bloc)
        view = json.loads(cache.get(store, "b0", store.meta("b0"), "buyer"))
        assert view["revision"] == bloc.revision and view["members"][0]["user_id"] == "me"
    assert list(cache.items) == ["b0"]
    assert b'"me"' not in cache.get(store, "b0", store.meta("b0"), None)
    cache.size = len(cache.items["b0"]["json"]) * 2
    for id in ("b1", "b2", "b3"):
        cache.get(store, id, store.meta(id), None)
    assert sum(len(e["json"]) for e in cache.items.values()) <= cache.size
    assert "b3" in cache.items and "b0" not in cache.items
