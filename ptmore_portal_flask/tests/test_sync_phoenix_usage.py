"""Exercise the one-shot Flask history command without external connections."""

from __future__ import annotations

import sys
from datetime import date, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import sync_phoenix_usage as cli


@pytest.fixture
def integrations(monkeypatch):
    end_day = date(2026, 12, 7)
    phoenix = SimpleNamespace(is_configured=True, projects=("agent",))
    config = SimpleNamespace(is_configured=True, collection="portal_usage_history")
    protected = ("portal_settings",)
    events = []
    rows = [{"project": "agent", "trace_id": "abc", "question": "private-question"}]

    def period(days, *, now):
        assert now.tzinfo is timezone.utc
        return end_day - timedelta(days=days - 1), end_day

    def fetch(phoenix_config, *, days, today):
        assert phoenix_config is phoenix
        assert today == end_day
        events.append(("fetch", days))
        return rows

    class Archive:
        def __init__(self, archive_config, *, protected_collections):
            assert archive_config is config
            assert protected_collections == protected
            events.append("open_archive")

        def refresh(self, records, *, start_day, end_day, source_projects, refresh_started_at):
            assert records == rows
            assert source_projects == phoenix.projects
            assert refresh_started_at
            events.append(("save", start_day, end_day))
            return SimpleNamespace(upserted_count=1, removed_count=0)

        def close(self):
            events.append("close_archive")

    def cleanup(phoenix_config, archive_config):
        assert phoenix_config is phoenix
        assert archive_config is config
        events.append("cleanup")
        return {"deleted": 7, "missing": 0, "skipped": 0, "uncertain": 0}

    monkeypatch.setattr(cli.PhoenixUsageConfig, "from_env", lambda: phoenix)
    monkeypatch.setattr(cli, "_usage_history_window_days", lambda: 21)
    monkeypatch.setattr(cli, "_usage_history_archive_config_from_env", lambda: config)
    monkeypatch.setattr(cli, "_usage_history_archive_configuration_errors", lambda cfg: [])
    monkeypatch.setattr(cli, "_usage_history_archive_protected_collection_names", lambda: protected)
    monkeypatch.setattr(cli, "recent_kst_date_range", period)
    monkeypatch.setattr(cli, "fetch_recent_usage", fetch)
    monkeypatch.setattr(cli, "MongoUsageHistoryArchive", Archive)
    monkeypatch.setattr(cli, "cleanup_enabled", lambda: True)
    monkeypatch.setattr(cli, "run_cleanup_batch", cleanup)
    return SimpleNamespace(end=end_day, events=events, archive_class=Archive)


def test_default_cli_saves_configured_window_without_deletion(integrations, capsys):
    assert cli.main([]) == 0
    assert integrations.events == [
        ("fetch", 21),
        "open_archive",
        ("save", date(2026, 11, 17), integrations.end),
        "close_archive",
    ]
    stdout = capsys.readouterr().out
    assert "2026-11-17" in stdout
    assert "private-question" not in stdout


def test_dry_run_overrides_window_and_never_loads_mongodb_configuration(
    integrations, monkeypatch
):
    def forbidden():
        raise AssertionError("dry-run must not touch MongoDB")

    monkeypatch.setattr(cli, "_usage_history_archive_config_from_env", forbidden)
    assert cli.main(["--dry-run", "--days", "7"]) == 0
    assert integrations.events == [("fetch", 7)]


def test_explicit_cleanup_runs_after_successful_archive_save(integrations):
    assert cli.main(["--execute-cleanup", "--days", "7"]) == 0
    assert integrations.events[:3] == [
        ("fetch", 7),
        "open_archive",
        ("save", date(2026, 12, 1), integrations.end),
    ]
    assert integrations.events.count("cleanup") == 1
    assert integrations.events.count("close_archive") == 1


def test_failed_cleanup_leaves_completed_archive_as_a_successful_prior_step(
    integrations, monkeypatch, capsys
):
    def fail(*args, **kwargs):
        integrations.events.append("cleanup")
        raise RuntimeError("private-phoenix-key")

    monkeypatch.setattr(cli, "run_cleanup_batch", fail)
    assert cli.main(["--execute-cleanup"]) != 0
    assert integrations.events.index("cleanup") > integrations.events.index(
        ("save", date(2026, 11, 17), integrations.end)
    )
    assert integrations.events.count("close_archive") == 1
    captured = capsys.readouterr()
    assert "private-phoenix-key" not in captured.out + captured.err


def test_cleanup_disabled_still_archives(integrations, monkeypatch, capsys):
    monkeypatch.setattr(cli, "cleanup_enabled", lambda: False)
    assert cli.main(["--execute-cleanup"]) == 0
    assert ("save", date(2026, 11, 17), integrations.end) in integrations.events
    assert "cleanup" not in integrations.events
    assert "PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED" in capsys.readouterr().out


def test_cleanup_busy_returns_distinct_exit_and_message(integrations, monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_cleanup_batch", lambda *args: {"busy": True})
    assert cli.main(["--execute-cleanup"]) == 1
    assert "대기 시간" in capsys.readouterr().err


@pytest.mark.parametrize("failed_stage", ["fetch", "save"])
def test_failed_fetch_or_save_blocks_cleanup_and_hides_error_details(
    integrations, monkeypatch, capsys, failed_stage
):
    def fail(*args, **kwargs):
        raise RuntimeError("private-mongo-uri")

    if failed_stage == "fetch":
        monkeypatch.setattr(cli, "fetch_recent_usage", fail)
    else:
        monkeypatch.setattr(integrations.archive_class, "refresh", fail)

    assert cli.main(["--execute-cleanup"]) != 0
    assert "cleanup" not in integrations.events
    if failed_stage == "fetch":
        assert "open_archive" not in integrations.events
    else:
        assert "close_archive" in integrations.events
    captured = capsys.readouterr()
    assert "private-mongo-uri" not in captured.out + captured.err


def test_invalid_archive_target_prevents_archive_open_and_cleanup(integrations, monkeypatch):
    monkeypatch.setattr(
        cli, "_usage_history_archive_configuration_errors",
        lambda cfg: ["PTMORE_USAGE_HISTORY_COLLECTION"],
    )
    assert cli.main(["--execute-cleanup"]) != 0
    assert "open_archive" not in integrations.events
    assert "cleanup" not in integrations.events


@pytest.mark.parametrize(
    "arguments",
    [("--days", "0"), ("--days", "366"), ("--dry-run", "--execute-cleanup")],
)
def test_invalid_arguments_are_rejected_without_external_actions(integrations, arguments):
    with pytest.raises(SystemExit) as failure:
        cli.main(list(arguments))
    assert failure.value.code == 2
    assert integrations.events == []
