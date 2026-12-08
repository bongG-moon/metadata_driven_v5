from __future__ import annotations

import copy
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usage_history_archive as archive_module


@pytest.fixture(autouse=True, params=["ptmore_portal", "ptmore_portal_flask"])
def archive_implementation(request, monkeypatch):
    import importlib.util
    filename = "sync_phoenix_usage.py" if request.param == "ptmore_portal_flask" else "usage_history_archive.py"
    path = ROOT.parent / request.param / filename
    monkeypatch.syspath_prepend(str(path.parent))
    name = "_archive_test_" + request.param
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setitem(globals(), "archive_module", module)
    return request.param


@pytest.fixture
def flask_archive_only(archive_implementation):
    if archive_implementation != "ptmore_portal_flask":
        pytest.skip("Flask uses the insert-only archive contract")


class _Result:
    def __init__(
        self,
        *,
        deleted_count: int = 0,
        matched_count: int = 0,
        upserted_id: str | None = None,
    ) -> None:
        self.deleted_count = deleted_count
        self.matched_count = matched_count
        self.upserted_id = upserted_id


class _Cursor(list):
    def sort(self, fields):
        for field, direction in reversed(list(fields)):
            reverse = direction < 0
            super().sort(key=lambda item: str(item.get(field) or ""), reverse=reverse)
        return self


class _Collection:
    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}
        self.events: list[str] = []
        self.indexes: list[tuple] = []

    def create_index(self, fields, *, name: str):
        self.indexes.append((tuple(fields), name))

    def replace_one(self, selector, document, *, upsert: bool):
        assert upsert is False
        key = str(selector["_id"])
        if key.startswith("phoenix:"):
            self.events.append("replace")
        existing = self.documents.get(key)
        if existing is None or not _matches(existing, selector):
            return _Result(matched_count=0)
        self.documents[key] = copy.deepcopy(dict(document))
        return _Result(matched_count=1)

    def insert_one(self, document):
        key = str(document["_id"])
        if key.startswith("phoenix:"):
            self.events.append("insert")
        if key in self.documents:
            # The production adapter only needs an exception compatible with
            # the error class it imports from pymongo.  ``DuplicateKeyError``
            # is available in the focused test runtime as well.
            from pymongo.errors import DuplicateKeyError

            raise DuplicateKeyError("duplicate _id")
        self.documents[key] = copy.deepcopy(dict(document))

    def update_one(self, selector, update, *, upsert: bool):
        if upsert:
            document = update["$setOnInsert"]
            if self.find_one(selector) is not None:
                return _Result(matched_count=1)
            self.insert_one(document)
            return _Result(upserted_id=document["_id"])
        key = str(selector["_id"])
        document = self.documents.get(key)
        if document is None or not _matches(document, selector):
            return _Result(matched_count=0)
        for field, value in dict(update.get("$set") or {}).items():
            document[field] = copy.deepcopy(value)
        return _Result(matched_count=1)

    def find_one(self, selector):
        for document in self.documents.values():
            if _matches(document, selector):
                return copy.deepcopy(document)
        return None

    def delete_many(self, selector):
        self.events.append("delete")
        removed = 0
        for key, document in list(self.documents.items()):
            if _matches(document, selector):
                del self.documents[key]
                removed += 1
        return _Result(deleted_count=removed)

    def find(self, selector, projection):
        rows = []
        for document in self.documents.values():
            if not _matches(document, selector):
                continue
            rows.append(
                {
                    field: copy.deepcopy(document[field])
                    for field, included in projection.items()
                    if included and field in document
                }
            )
        return _Cursor(rows)


class _Client:
    def __init__(self) -> None:
        self.collection = _Collection()
        self.closed = False

    def __getitem__(self, _database: str):
        return _Database(self.collection)

    def close(self) -> None:
        self.closed = True


class _Database:
    def __init__(self, collection: _Collection) -> None:
        self.collection = collection

    def __getitem__(self, _collection: str):
        return self.collection


def _matches(document: dict[str, Any], selector: dict[str, Any]) -> bool:
    for field, expected in selector.items():
        if field == "$or":
            if not any(_matches(document, candidate) for candidate in expected):
                return False
            continue
        actual = document.get(field)
        if isinstance(expected, dict):
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if "$gte" in expected and not (actual is not None and actual >= expected["$gte"]):
                return False
            if "$lte" in expected and not (actual is not None and actual <= expected["$lte"]):
                return False
            if "$ne" in expected and actual == expected["$ne"]:
                return False
            if "$lt" in expected and not (actual is not None and actual < expected["$lt"]):
                return False
            if "$exists" in expected and bool(actual is not None) != bool(expected["$exists"]):
                return False
        elif actual != expected:
            return False
    return True


def _record(
    trace_id: str,
    *,
    project: str = "project-a",
    query_time: str = "2026-08-10T09:00:00+09:00",
    question: str = "DA 생산량 알려줘",
) -> dict[str, str]:
    return {
        "trace_id": trace_id,
        "project": project,
        "query_time": query_time,
        "platform": "CUBE",
        "user_id": "2069026",
        "question": question,
    }


def _archive() -> tuple[archive_module.MongoUsageHistoryArchive, _Client]:
    client = _Client()
    config = archive_module.UsageHistoryArchiveConfig(
        uri="mongodb://unit-test",
        database="ptmore",
        collection="portal_usage_history",
    )
    return (
        archive_module.MongoUsageHistoryArchive(
            config,
            mongo_client_factory=lambda *_args, **_kwargs: client,
        ),
        client,
    )


def test_config_uses_portal_mongo_values_and_safe_collection_name() -> None:
    config = archive_module.UsageHistoryArchiveConfig.from_env(
        {
            "MONGODB_URI": "mongodb://example",
            "MONGODB_DATABASE": "datagov_test",
            "PTMORE_USAGE_HISTORY_COLLECTION": "agent_v4_usage_history",
        }
    )

    assert config.is_configured is True
    assert config.collection == "agent_v4_usage_history"
    assert config.configuration_errors == ()


def test_archive_identity_keeps_same_trace_id_in_different_projects_separate() -> None:
    first = archive_module.usage_record_identity(_record("shared", project="project-a"))
    second = archive_module.usage_record_identity(_record("shared", project="project-b"))

    assert first != second


def test_refresh_merges_and_retains_missing_rows(archive_implementation) -> None:
    archive, client = _archive()
    start_day = date(2026, 8, 10)
    end_day = date(2026, 8, 11)
    first = archive.refresh(
        [
            _record("trace-1", query_time="2026-08-10T09:00:00+09:00"),
            _record("trace-2", query_time="2026-08-11T09:00:00+09:00"),
            _record("trace-other", project="project-b", query_time="2026-08-11T10:00:00+09:00"),
        ],
        start_day=start_day,
        end_day=end_day,
        source_projects=("project-a", "project-b"),
    )

    assert first.upserted_count == 3
    assert first.removed_count == 0
    assert "delete" not in client.collection.events
    is_flask = archive_implementation == "ptmore_portal_flask"
    assert client.collection.events == (["insert"] if is_flask else ["replace", "insert"]) * 3

    # A later, fully successful Phoenix query returns no project-a record for
    # 8/11. The project-a archive is retained, while project-b is untouched
    # because it was not part of this successfully queried project scope.
    client.collection.events.clear()
    second = archive.refresh(
        [_record("trace-1", question="정정된 DA 생산량", query_time="2026-08-10T09:00:00+09:00")],
        start_day=start_day,
        end_day=end_day,
        source_projects=("project-a",),
    )

    rows = archive.read_records(start_day=start_day, end_day=end_day)
    assert second.upserted_count == (0 if is_flask else 1)
    assert second.removed_count == 0
    assert client.collection.events == ([] if is_flask else ["replace"])
    assert [(row["project"], row["trace_id"], row["question"]) for row in rows] == [
        ("project-a", "trace-1", "DA 생산량 알려줘" if is_flask else "정정된 DA 생산량"),
        ("project-a", "trace-2", "DA 생산량 알려줘"),
        ("project-b", "trace-other", "DA 생산량 알려줘"),
    ]
    assert all("archive_refresh_id" not in row for row in rows)


def test_covered_scopes_uses_completed_markers_for_zero_record_days_and_filters_projects() -> None:
    archive, _client = _archive()
    start_day = date(2026, 8, 10)
    end_day = date(2026, 8, 11)
    archive.refresh(
        [_record("trace-a", project="project-a", query_time="2026-08-10T09:00:00+09:00")],
        start_day=start_day,
        end_day=end_day,
        source_projects=("project-a", "project-b"),
        refresh_started_at="2026-08-11T15:00:00+00:00",
    )

    # Every project/day queried by the completed Phoenix refresh is covered,
    # including project-a on 8/11 and both project-b dates, which had no rows.
    assert archive.covered_scopes(
        start_day=start_day,
        end_day=end_day,
        source_projects=None,
    ) == {
        ("project-a", date(2026, 8, 10)),
        ("project-a", date(2026, 8, 11)),
        ("project-b", date(2026, 8, 10)),
        ("project-b", date(2026, 8, 11)),
    }
    assert archive.covered_scopes(
        start_day=start_day,
        end_day=end_day,
        source_projects=("project-a",),
    ) == {
        ("project-a", date(2026, 8, 10)),
        ("project-a", date(2026, 8, 11)),
    }
    assert archive.covered_scopes(
        start_day=start_day,
        end_day=end_day,
        source_projects=(),
    ) == set()

    # Scope markers are an internal cache-completeness mechanism, never rows
    # shown through the public dashboard-record adapter.
    assert [{k: v for k, v in row.items() if k != "user_name"}
            for row in archive.read_records(start_day=start_day, end_day=end_day)] == [
        {
            "query_time": "2026-08-10T09:00:00+09:00",
            "platform": "CUBE",
            "user_id": "2069026",
            "question": "DA 생산량 알려줘",
            "project": "project-a",
            "trace_id": "trace-a",
            "date": "2026-08-10",
        }
    ]


def test_covered_scopes_does_not_treat_data_rows_as_completed_scope_markers() -> None:
    archive, client = _archive()
    day = date(2026, 8, 10)
    # A pre-marker/partial data row can be readable for legacy compatibility,
    # but it is not safe evidence that Phoenix completed this project/day.
    client.collection.documents["phoenix:data-without-marker"] = {
        "_id": "phoenix:data-without-marker",
        "source_project": "project-a",
        "trace_id": "data-without-marker",
        "usage_date": day.isoformat(),
        "query_time": "2026-08-10T09:00:00+09:00",
        "platform": "CUBE",
        "user_id": "2069026",
        "question": "마커 없는 레거시 행",
        "refresh_started_at": "2026-08-10T10:00:00+00:00",
    }

    assert archive.covered_scopes(
        start_day=day,
        end_day=day,
        source_projects=("project-a",),
    ) == set()
    assert [row["trace_id"] for row in archive.read_records(start_day=day, end_day=day)] == [
        "data-without-marker"
    ]


def test_archive_fallback_identity_is_deterministic_without_trace_id() -> None:
    first = _record("")
    second = _record("")
    third = _record("", question="다른 질문")

    assert archive_module.usage_record_identity(first) == archive_module.usage_record_identity(second)
    assert archive_module.usage_record_identity(first) != archive_module.usage_record_identity(third)


def test_older_refresh_does_not_delete_a_newer_concurrent_refresh_row() -> None:
    archive, client = _archive()
    collection = client.collection
    collection.documents["phoenix:newer-refresh"] = {
        "_id": "phoenix:newer-refresh", "source_project": "project-a",
        "trace_id": "newer-trace", "usage_date": "2026-08-10",
        "query_time": "2026-08-10T09:30:00+09:00",
        "refresh_started_at": "9999-12-31T23:59:59+00:00",
    }
    archive.refresh([_record("older-trace")], start_day=date(2026, 8, 10),
                    end_day=date(2026, 8, 10), source_projects=("project-a",))
    assert "phoenix:newer-refresh" in collection.documents
    assert "delete" not in collection.events


def test_older_refresh_cannot_overwrite_newer_same_trace_document(archive_implementation) -> None:
    """The document-level fence must work across independent Portal workers."""

    archive, client = _archive()
    newer_record = _record("same-trace", question="더 최신 Phoenix 결과")
    document_id = f"phoenix:{archive_module.usage_record_identity(newer_record)}"
    client.collection.documents[document_id] = {
        "_id": document_id,
        "source_project": "project-a",
        "trace_id": "same-trace",
        "usage_date": "2026-08-10",
        "query_time": "2026-08-10T09:00:00+09:00",
        "platform": "CUBE",
        "user_id": "2069026",
        "question": "더 최신 Phoenix 결과",
        "archive_refresh_id": "newer-request",
        "refresh_started_at": "9999-12-31T23:59:59+00:00",
    }

    def refresh():
        return archive.refresh(
            [_record("same-trace", question="더 오래된 Phoenix 결과")],
            start_day=date(2026, 8, 10),
            end_day=date(2026, 8, 10),
            source_projects=("project-a",),
        )

    if archive_implementation == "ptmore_portal_flask":
        assert refresh().upserted_count == 0
        assert not client.collection.events
    else:
        with pytest.raises(archive_module.UsageHistoryArchiveError):
            refresh()
        assert client.collection.events[:2] == ["replace", "insert"]

    assert client.collection.documents[document_id]["question"] == "더 최신 Phoenix 결과"


def test_older_refresh_after_a_newer_completed_generation(archive_implementation) -> None:
    """The Flask archive still adds unseen rows while keeping newer coverage."""

    archive, client = _archive()
    record = _record("removed-by-newer", question="오래된 결과에만 있던 질문")
    document_id = f"phoenix:{archive_module.usage_record_identity(record)}"
    # The global sentinel retains a completed generation from another refresh.
    client.collection.documents["__portal_usage_history_sync_lock__"] = {
        "_id": "__portal_usage_history_sync_lock__",
        "record_type": "usage_history_sync_lock",
        "lock_owner": "",
        "lease_until": "1970-01-01T00:00:00+00:00",
        "last_completed_refresh_started_at": "9999-12-31T23:59:59+00:00",
    }

    result = archive.refresh(
        [record],
        start_day=date(2026, 8, 10),
        end_day=date(2026, 8, 10),
        source_projects=("project-a",),
    )

    is_flask = archive_implementation == "ptmore_portal_flask"
    assert result.upserted_count == (1 if is_flask else 0)
    assert result.removed_count == 0
    assert (document_id in client.collection.documents) is is_flask
    assert client.collection.documents["__portal_usage_history_sync_lock__"][
        "last_completed_refresh_started_at"
    ] == "9999-12-31T23:59:59+00:00"
    assert "replace" not in client.collection.events


def test_late_phoenix_completion_keeps_newer_coverage(archive_implementation) -> None:
    """An earlier request that reaches Mongo later cannot replace newer coverage."""

    archive, client = _archive()
    day = date(2026, 8, 10)
    # B began later but completed its Phoenix fetch first with no trace X.
    newer = archive.refresh(
        [],
        start_day=day,
        end_day=day,
        source_projects=("project-a",),
        refresh_started_at="2026-08-10T10:00:00+00:00",
    )
    # A began earlier, then its slow Phoenix request completed after B.
    older = archive.refresh(
        [_record("late-old-trace", question="오래된 Phoenix 응답")],
        start_day=day,
        end_day=day,
        source_projects=("project-a",),
        refresh_started_at="2026-08-10T09:00:00+00:00",
    )

    document_id = f"phoenix:{archive_module.usage_record_identity(_record('late-old-trace'))}"
    assert newer.upserted_count == 0
    is_flask = archive_implementation == "ptmore_portal_flask"
    assert older.upserted_count == (1 if is_flask else 0)
    assert (document_id in client.collection.documents) is is_flask
    marker = next(row for row in client.collection.documents.values()
                  if row.get("record_type") == "usage_history_scope_marker")
    assert marker["refresh_started_at"] == "2026-08-10T10:00:00+00:00"


def test_expired_lease_stops_writer_but_empty_merge_does_not_hide_history() -> None:
    """An empty merge cannot erase valid history; the stale writer still loses its lease."""

    archive_a, client = _archive()
    config = archive_module.UsageHistoryArchiveConfig(
        uri="mongodb://unit-test",
        database="ptmore",
        collection="portal_usage_history",
    )
    archive_b = archive_module.MongoUsageHistoryArchive(
        config,
        mongo_client_factory=lambda *_args, **_kwargs: client,
    )
    collection = client.collection
    original_insert_one = collection.insert_one
    record = _record("late-after-expiry", question="이전 조회에만 있던 질문")
    document_id = f"phoenix:{archive_module.usage_record_identity(record)}"
    day = date(2026, 8, 10)
    newer_refreshes = []
    triggered = False

    def interleaved_insert(document):
        nonlocal triggered
        if str(document.get("_id", "")).startswith("phoenix:") and not triggered:
            triggered = True
            # A has already passed its conditional replace, but its lease now
            # expires.  B takes the lock, sees no X, and completes an empty
            # project/day scope before A's direct insert resumes.
            collection.documents[archive_module._SYNC_LOCK_DOCUMENT_ID][
                "lease_until"
            ] = "1970-01-01T00:00:00+00:00"
            newer_refreshes.append(
                archive_b.refresh(
                    [],
                    start_day=day,
                    end_day=day,
                    source_projects=("project-a",),
                    refresh_started_at="2026-08-10T10:00:00+00:00",
                )
            )
        return original_insert_one(document)

    collection.insert_one = interleaved_insert
    with pytest.raises(archive_module.UsageHistoryArchiveError, match="잠금을 잃었습니다"):
        archive_a.refresh(
            [record],
            start_day=day,
            end_day=day,
            source_projects=("project-a",),
            refresh_started_at="2026-08-10T09:00:00+00:00",
        )

    assert triggered is True
    assert newer_refreshes[0].upserted_count == 0
    # A historical row arriving late is retained under merge semantics.
    assert document_id in collection.documents
    assert [row["trace_id"] for row in archive_a.read_records(start_day=day, end_day=day)] == ["late-after-expiry"]


def test_scope_marker_rejects_an_older_generation() -> None:
    """A project/day completion marker itself cannot be downgraded."""

    archive, client = _archive()
    day = date(2026, 8, 10)
    archive.refresh(
        [],
        start_day=day,
        end_day=day,
        source_projects=("project-a",),
        refresh_started_at="2026-08-10T10:00:00+00:00",
    )
    old_marker = archive_module._scope_marker_documents(
        ("project-a",),
        start_day=day,
        end_day=day,
        refresh_id="old-refresh",
        refresh_started_at="2026-08-10T09:00:00+00:00",
    )[0]

    assert archive._write_scope_marker_if_not_newer(
        old_marker,
        refresh_started_at="2026-08-10T09:00:00+00:00",
    ) is False
    stored_marker = client.collection.documents[old_marker["_id"]]
    assert stored_marker["refresh_started_at"] == "2026-08-10T10:00:00+00:00"

def test_empty_refresh_preserves_existing_history_and_coverage():
    archive, client = _archive()
    day = date(2026, 8, 10)
    archive.refresh([_record("kept")], start_day=day, end_day=day,
                    source_projects=("project-a",), refresh_started_at="2026-08-11T00:00:00+00:00")
    result = archive.refresh([], start_day=day, end_day=day,
                    source_projects=("project-a",), refresh_started_at="2026-08-12T00:00:00+00:00")
    assert result.removed_count == 0
    assert [row["trace_id"] for row in archive.read_records(start_day=day, end_day=day)] == ["kept"]
    assert "delete" not in client.collection.events
    # Analytics/export must include preserved rows from older generations too.
    import importlib.util
    spec = importlib.util.spec_from_file_location("_analytics_merge_test", ROOT.parent / "usage_analytics" / "aggregate_usage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module.read_records(client.collection, day, day)) == 1


def test_repeated_partial_refresh_adds_new_without_duplicates(archive_implementation):
    archive, client = _archive()
    day = date(2026, 8, 10)
    for number, records in enumerate([
        [_record("one"), _record("two")],
        [_record("one", question="updated"), _record("three")],
        [_record("one", question="updated"), _record("three")],
    ], 1):
        archive.refresh(records, start_day=day, end_day=day, source_projects=("project-a",),
                        refresh_started_at=f"2026-08-1{number}T00:00:00+00:00")
    rows = archive.read_records(start_day=day, end_day=day)
    assert len(rows) == 3
    expected = "DA 생산량 알려줘" if archive_implementation == "ptmore_portal_flask" else "updated"
    assert {r["trace_id"]: r["question"] for r in rows}["one"] == expected
    assert "delete" not in client.collection.events


@pytest.mark.usefixtures("flask_archive_only")
@pytest.mark.parametrize("snapshot_marker", [False, True])
def test_flask_shows_standalone_import_without_its_own_scope_marker(snapshot_marker):
    archive, client = _archive()
    day = date(2026, 8, 10)
    row = {
        "_id": "legacy-import-id", "record_type": "usage_history_record",
        "source_project": "project-a", "trace_id": "standalone-trace",
        "usage_date": day.isoformat(), "query_time": "2026-08-10T09:00:00+09:00",
        "archive_refresh_id": "standalone-refresh", "question": "기존 질문",
        "refresh_started_at": "2026-08-10T01:00:00+00:00",
        "archived_at": "2026-08-10T01:00:00+00:00",
    }
    client.collection.insert_one(row)
    if snapshot_marker:
        marker = archive_module._scope_marker_documents(
            ("project-a",), start_day=day, end_day=day, refresh_id="legacy-refresh",
            refresh_started_at="2026-08-10T16:00:00+00:00",
        )[0]
        marker.pop("archive_mode")
        client.collection.insert_one(marker)
    records = archive.read_records(start_day=day, end_day=day)
    assert [record["question"] for record in records] == ["기존 질문"]
    expected_scopes = {("project-a", day)} if snapshot_marker else set()
    assert archive.covered_scopes(start_day=day, end_day=day) == expected_scopes
    result = archive.refresh(
        [_record("standalone-trace", question="나중 조회")],
        start_day=day, end_day=day, source_projects=("project-a",),
        refresh_started_at="2026-08-11T00:00:00+00:00",
    )
    assert result.upserted_count == 0
    assert client.collection.documents[row["_id"]] == row
    assert [entry["trace_id"] for entry in archive.read_records(start_day=day, end_day=day)] == ["standalone-trace"]


@pytest.mark.usefixtures("flask_archive_only")
def test_flask_duplicate_key_is_safe_only_for_the_same_project_and_trace():
    archive, client = _archive()
    day = date(2026, 8, 10)
    row = _record("racing-trace")
    original_insert = client.collection.insert_one

    def insert_imported_row_first(document):
        if document.get("trace_id") == row["trace_id"]:
            original_insert({**document, "question": "Importer's copy"})
        return original_insert(document)

    client.collection.insert_one = insert_imported_row_first
    result = archive.refresh([row], start_day=day, end_day=day, source_projects=("project-a",))
    assert result.upserted_count == 0
    assert [record["question"] for record in archive.read_records(start_day=day, end_day=day)] == ["Importer's copy"]

    different_row = _record("unrelated-collision")
    unrelated_id = f"phoenix:{archive_module.usage_record_identity(different_row)}"
    original_insert({"_id": unrelated_id, "record_type": "unrelated"})
    with pytest.raises(archive_module.UsageHistoryArchiveError):
        archive.refresh([different_row], start_day=day, end_day=day, source_projects=("project-a",))


@pytest.mark.usefixtures("flask_archive_only")
def test_flask_preserves_legacy_trace_less_rows_but_only_inserts_known_trace_ids():
    archive, client = _archive()
    day = date(2026, 8, 10)
    client.collection.insert_one({
        "_id": "existing-no-trace", "source_project": "project-a", "usage_date": day.isoformat(),
        "query_time": "2026-08-10T09:00:00+09:00", "question": "기존 질문",
    })
    result = archive.refresh(
        [_record("", question="신규 미확인 Trace"), _record("shared"), _record("shared", project="project-b")],
        start_day=day, end_day=day, source_projects=("project-a", "project-b"),
    )
    assert result.upserted_count == 2
    assert [(row["project"], row["trace_id"]) for row in archive.read_records(start_day=day, end_day=day)] == [
        ("project-a", ""), ("project-a", "shared"), ("project-b", "shared"),
    ]


@pytest.mark.usefixtures("flask_archive_only")
def test_flask_reads_legacy_duplicate_trace_once_without_changing_documents():
    archive, client = _archive()
    day = date(2026, 8, 10)
    rows = [
        {"_id": "first-doc", "source_project": "project-a", "trace_id": "one", "usage_date": day.isoformat(),
         "query_time": "2026-08-10T09:00:00+09:00", "question": "첫 질문"},
        {"_id": "second-doc", "source_project": "project-a", "trace_id": "one", "usage_date": day.isoformat(),
         "query_time": "2026-08-10T10:00:00+09:00", "question": "두 번째 질문"},
    ]
    for row in rows:
        client.collection.insert_one(row)
    assert [record["question"] for record in archive.read_records(start_day=day, end_day=day)] == ["첫 질문"]
    assert list(client.collection.documents.values()) == rows


@pytest.mark.usefixtures("flask_archive_only")
def test_flask_closes_coverage_only_after_kst_midnight():
    archive, _ = _archive()
    day = date(2026, 8, 10)
    archive.refresh([], start_day=day, end_day=day, source_projects=("project-a",),
                    refresh_started_at="2026-08-10T14:59:59+00:00")
    assert archive.covered_scopes(start_day=day, end_day=day) == set()
    archive.refresh([], start_day=day, end_day=day, source_projects=("project-a",),
                    refresh_started_at="2026-08-10T15:00:00+00:00")
    assert archive.covered_scopes(start_day=day, end_day=day) == {("project-a", day)}
