"""Offline only; no real Phoenix deletion or MongoDB connection."""
import copy
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import phoenix_archive_cleanup as m

NOW = datetime(2026, 10, 18, 12, tzinfo=m.KST)


def row():
    return {"_id": "phoenix:one", "record_type": "usage_history_record", "source_project": "project",
            "usage_date": "2026-10-14", "query_time": "2026-10-14T10:00:00+09:00",
            "trace_id": "a" * 32, "refresh_started_at": "2026-10-15T12:00:00+09:00",
            "archived_at": "2026-10-15T12:01:00+09:00",
            "archive_refresh_id": "generation", "question": "retained", "user_id": "1234567"}


def matches(doc, query):
    for key, value in query.items():
        if key == "$or":
            if not any(matches(doc, q) for q in value): return False
            continue
        got = doc.get(key)
        if not isinstance(value, dict):
            if got != value: return False
            continue
        for op, expected in value.items():
            if op == "$in" and got not in expected: return False
            if op == "$nin" and got in expected: return False
            if op == "$exists" and (key in doc) != expected: return False
            if op == "$lt" and (got is None or not got < expected): return False
            if op == "$lte" and (got is None or not got <= expected): return False
            if op == "$gt" and (got is None or not got > expected): return False
    return True


class Cursor(list):
    def limit(self, count): return self[:count]


class Collection:
    def __init__(self): self.docs = {"phoenix:one": row()}
    def find_one(self, query):
        return next((copy.deepcopy(d) for d in self.docs.values() if matches(d, query)), None)
    def find(self, query, projection):
        return Cursor(copy.deepcopy(d) for d in self.docs.values() if matches(d, query))
    def update_one(self, query, update, upsert=False):
        found = self.find_one(query)
        if found is None and not upsert: return SimpleNamespace(matched_count=0)
        found = found or {"_id": query["_id"]}
        found.update(copy.deepcopy(update["$set"]))
        self.docs[found["_id"]] = found
        return SimpleNamespace(matched_count=1)
    def find_one_and_update(self, query, update, **kwargs):
        from pymongo.errors import DuplicateKeyError
        if query["_id"] in self.docs and not self.find_one(query): raise DuplicateKeyError("busy")
        self.update_one(query, update, upsert=True)
        return self.find_one({"_id": query["_id"]})


class Phoenix:
    def __init__(self):
        self.value = {"id": "relay", "traceId": "a" * 32, "startTime": "2026-10-14T09:59:00+09:00",
                      "endTime": "2026-10-14T10:01:00+09:00"}
        self.deleted, self.fail, self.reads = [], False, 0
    def check_support(self): pass
    def trace(self, project, trace):
        assert project == "project" and trace == "a" * 32
        self.reads += 1
        return None if self.deleted else copy.deepcopy(self.value)
    def delete(self, relay):
        if self.fail: raise TimeoutError("uncertain")
        self.deleted.append(relay)


def run(c, p, **kwargs): return m.process_batch(c, p, ("project",), now=lambda: NOW, **kwargs)


def test_confirmed_delete_keeps_mongo_history():
    # Rows inserted by the standalone importer have no Portal scope marker.
    c, p = Collection(), Phoenix()
    assert run(c, p)["deleted"] == 1
    assert p.deleted == ["relay"]
    assert c.docs["phoenix:one"]["question"] == "retained"
    assert c.docs["phoenix:one"]["phoenix_cleanup_status"] == "deleted"
    assert run(c, p) == {"busy": True}


@pytest.mark.parametrize("removed_field", ["trace_id", "archive_refresh_id", "archived_at", "refresh_started_at"])
def test_incomplete_archive_row_never_deleted(removed_field):
    c, p = Collection(), Phoenix()
    del c.docs["phoenix:one"][removed_field]
    assert run(c, p)["skipped"] == 1
    assert not p.deleted


@pytest.mark.parametrize(("field", "value"), [
    ("source_project", "other"),
    ("trace_id", "0" * 32),
    ("usage_date", "2026-10-13"),
    ("refresh_started_at", "2026-10-14T09:00:00+09:00"),
    ("archived_at", "2026-10-15T11:00:00+09:00"),
])
def test_unconfirmed_archive_never_deleted(field, value):
    c, p = Collection(), Phoenix()
    c.docs["phoenix:one"][field] = value
    run(c, p)
    assert not p.deleted


@pytest.mark.parametrize("day", ["2026-10-16", "2026-10-17", "2026-10-18"])
def test_recent_kst_dates_never_deleted(day):
    c, p = Collection(), Phoenix()
    c.docs["phoenix:one"].update(
        usage_date=day, query_time=f"{day}T00:00:00+09:00",
        refresh_started_at=NOW.isoformat(), archived_at=NOW.isoformat(),
    )
    run(c, p)
    assert not p.deleted
    assert p.reads == 0


@pytest.mark.parametrize("end", ["2026-10-16T00:00:00+09:00", "2026-10-15T13:00:00+09:00"])
def test_crossing_cutoff_or_changed_since_archive_preserved(end):
    c, p = Collection(), Phoenix()
    p.value["endTime"] = end
    run(c, p)
    assert not p.deleted


def test_trace_lookup_result_must_match_exact_archive_trace_id():
    c, p = Collection(), Phoenix()
    p.value["traceId"] = "b" * 32
    assert run(c, p)["skipped"] == 1
    assert not p.deleted


def test_kst_cutoff():
    assert m.cutoff_for(NOW) == datetime(2026, 10, 16, tzinfo=m.KST)
    assert m.cutoff_for(datetime(2026, 10, 17, 15, tzinfo=timezone.utc)) == m.cutoff_for(NOW)


def test_uncertain_survives_archive_replacement():
    c, p = Collection(), Phoenix()
    p.fail = True
    with pytest.raises(TimeoutError): run(c, p)
    assert c.docs["phoenix:one"]["phoenix_cleanup_status"] == "uncertain"
    c.docs["phoenix:one"] = row()  # mimic full archive refresh replacing bookkeeping
    c.docs[m.LOCK_ID]["lease_until"] = NOW - timedelta(seconds=1)
    p.fail = False
    run(c, p)
    assert not p.deleted
    assert c.docs["phoenix:one"]["phoenix_cleanup_status"] == "uncertain"


@pytest.mark.parametrize("changed_on_read", [1, 2])
def test_archive_changes_during_phoenix_read_stop_delete(changed_on_read):
    c, p = Collection(), Phoenix()
    original = p.trace
    def changed(*args):
        trace = original(*args)
        if p.reads == changed_on_read:
            c.docs["phoenix:one"]["archive_refresh_id"] = "changed"
        return trace
    p.trace = changed
    with pytest.raises(RuntimeError): run(c, p)
    assert not p.deleted


@pytest.mark.parametrize(("node_id", "trace_project_id"), [("other", "expected"), ("expected", "other")])
def test_phoenix_trace_lookup_requires_matching_project_ids(monkeypatch, node_id, trace_project_id):
    client = m.PhoenixClient(SimpleNamespace(api_key="test"))
    client.projects["project"] = "expected"
    def query(document, variables):
        assert "project { id }" in document
        assert variables["project"] == "expected"
        return {"node": {"id": node_id, "trace": {"project": {"id": trace_project_id}}}}
    monkeypatch.setattr(client, "query", query)
    try:
        with pytest.raises(RuntimeError):
            client.trace("project", "a" * 32)
    finally:
        client.close()


def test_background_uses_primary_majority_reads_and_durable_intents(monkeypatch):
    import pymongo

    requested = {}
    def get_collection(name, **options):
        requested.update(options)
        assert name == "archive"
        return "archive collection"

    db = SimpleNamespace(get_collection=get_collection)
    class Mongo:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def __getitem__(self, name): return db

    mongo = Mongo()
    monkeypatch.setattr(pymongo, "MongoClient", lambda *args, **kwargs: mongo)
    monkeypatch.setattr(m, "PhoenixClient", lambda config: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(m, "process_batch", lambda collection, *args: {"collection": collection})
    gate = threading.Lock()
    gate.acquire()
    monkeypatch.setattr(m, "_gate", gate)
    monkeypatch.setattr(m, "_next_launch", 0)

    m._background(SimpleNamespace(projects=("project",)),
                  SimpleNamespace(uri="example", database="db", collection="archive"))

    assert requested["read_preference"] == pymongo.ReadPreference.PRIMARY
    assert requested["read_concern"].level == "majority"
    assert requested["write_concern"].document["w"] == "majority"
    assert not gate.locked()


def test_budget_stops_before_delete():
    c, p = Collection(), Phoenix()
    values = iter([0, 100])
    run(c, p, clock=lambda: next(values))
    assert not p.deleted


def test_dispatch_nonblocking_and_local_duplicate_prevention(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(m, "_gate", threading.Lock())
    monkeypatch.setattr(m, "_next_launch", 0)
    monkeypatch.setattr(m, "get_setting", lambda *a: "true")
    def work(*args):
        entered.set()
        release.wait(2)
        m._gate.release()
    monkeypatch.setattr(m, "_background", work)
    config = SimpleNamespace(is_configured=True)
    try:
        assert m.schedule_cleanup(config, config) is True
        assert entered.wait(1)
        assert m.schedule_cleanup(config, config) is False
    finally:
        release.set()
    assert m._gate.acquire(timeout=2)
    m._gate.release()


def test_disabled_never_dispatches(monkeypatch):
    monkeypatch.setattr(m, "get_setting", lambda *a: "false")
    assert m.schedule_cleanup(None, None) is False


def test_record_limit_and_missing_trace(monkeypatch):
    c, p = Collection(), Phoenix()
    extra = row()
    extra["_id"] = "phoenix:two"
    c.docs[extra["_id"]] = extra
    monkeypatch.setattr(m, "MAX_RECORDS", 1)
    p.value = None
    result = run(c, p)
    assert result["missing"] == 1
    assert "phoenix_cleanup_status" not in c.docs[extra["_id"]]
    assert not p.deleted


def test_unsupported_api_keeps_archive_and_releases_lock():
    c, p = Collection(), Phoenix()
    def unsupported(): raise RuntimeError("unsupported")
    p.check_support = unsupported
    with pytest.raises(RuntimeError): run(c, p)
    assert c.docs["phoenix:one"] == row()
    assert not p.deleted
    assert "finished_at" in c.docs[m.LOCK_ID]


def test_other_process_lease_blocks_before_phoenix():
    c, p = Collection(), Phoenix()
    c.docs[m.LOCK_ID] = {"_id": m.LOCK_ID, "owner": "another", "lease_until": NOW + timedelta(minutes=5)}
    def forbidden(): pytest.fail("Must not contact Phoenix while lease is held")
    p.check_support = forbidden
    assert run(c, p) == {"busy": True}
