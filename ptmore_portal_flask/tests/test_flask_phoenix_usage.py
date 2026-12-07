"""Check exact span-name filtering and deduplication without calling Phoenix."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location("_flask_phoenix_usage_test", ROOT / "phoenix_usage.py")
assert SPEC is not None and SPEC.loader is not None
phoenix = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = phoenix
SPEC.loader.exec_module(phoenix)

NAME = "GaiA Input (ChatInput-bNpak)"
ANOTHER = "GaiA Input (ChatInput-foo)"
PROJECT = base64.b64encode(b"Project:123").decode()
SETTINGS = {
    "PTMORE_PHOENIX_ENDPOINT": "https://phoenix.example",
    "PTMORE_PHOENIX_API_KEY": "fake-key",
    "PTMORE_PHOENIX_PROJECT_ID": PROJECT,
}


class Session:
    def __init__(self, spans, *, project=PROJECT, page_info=None):
        self.calls = []
        self.body = {
            "data": {
                "node": {
                    "id": project,
                    "spans": {
                        "edges": [{"node": span} for span in spans],
                        "pageInfo": {"hasNextPage": False} if page_info is None else page_info,
                    },
                },
            },
        }

    def post(self, url, **kwargs):
        self.calls.append(kwargs["json"]["variables"])
        return SimpleNamespace(status_code=200, json=lambda: self.body)


def span(name, trace_id, time, attributes):
    return {"name": name, "context": {"traceId": trace_id}, "startTime": time, "attributes": attributes}


def test_exact_names_filter_on_server_and_client_with_project_trace_deduplication():
    config = phoenix.PhoenixUsageConfig.from_env({
        **SETTINGS,
        "PTMORE_PHOENIX_SPAN_NAMES_JSON": json.dumps([NAME, ANOTHER, NAME]),
        "PTMORE_PHOENIX_FILTER_CONDITION": "span_kind == 'CHAIN' or span_kind == 'LLM'",
        "PTMORE_PHOENIX_SPAN_NAME_PREFIX": "legacy-prefix",
    })
    assert config.span_names == (NAME, ANOTHER)
    day = date(2026, 10, 18)
    base = "2026-10-18T00:00:00Z"
    session = Session([
        span(NAME, "trace-one", "2026-10-18T00:00:01Z", {
            "input.value": '{"metadata": {"platform": "CUBE"}}',
            "metadata": '{"user_id": "1234567"}',
        }),
        span(ANOTHER, "trace-one", base, {
            "input": {"value": {"question": "실제 사용자 질문"}},
        }),
        span(NAME + " suffix", "prefix-only", base, {}),
        span(NAME, "", base, {}),
        span(NAME, "outside-kst-window", "2026-10-18T15:00:00Z", {}),
    ])

    records = phoenix.fetch_recent_usage(config, days=1, today=day, http_session=session)

    assert session.calls[0]["filterCondition"] == (
        "(span_kind == 'CHAIN' or span_kind == 'LLM') and "
        f"(name == {NAME!r} or name == {ANOTHER!r})"
    )
    assert records == [{
        "project": PROJECT,
        "trace_id": "trace-one",
        "query_time": "2026-10-18T09:00:00+09:00",
        "question": "실제 사용자 질문",
        "user_id": "1234567",
        "platform": "CUBE",
    }]


@pytest.mark.parametrize("invalid", ["GaiA Input", "[]", '[42]', '[" "]', "{}", "["])
def test_invalid_exact_span_setting_is_rejected(invalid):
    with pytest.raises(phoenix.PhoenixUsageError, match="PTMORE_PHOENIX_SPAN_NAMES_JSON"):
        phoenix.PhoenixUsageConfig.from_env({**SETTINGS, "PTMORE_PHOENIX_SPAN_NAMES_JSON": invalid})


def test_omitted_exact_names_preserve_prefix_mode():
    config = phoenix.PhoenixUsageConfig.from_env(SETTINGS)
    session = Session([span(NAME, "", "2026-10-18T00:00:00Z", {"input.value": "기존 형식"})])

    records = phoenix.fetch_recent_usage(config, days=1, today=date(2026, 10, 18), http_session=session)

    assert session.calls[0]["filterCondition"] == phoenix.DEFAULT_FILTER_CONDITION
    assert [(record["trace_id"], record["question"]) for record in records] == [("", "기존 형식")]


@pytest.mark.parametrize("response_options", [{"project": "wrong-project"}, {"page_info": {}}])
def test_wrong_project_or_incomplete_pagination_is_not_a_successful_fetch(response_options):
    config = phoenix.PhoenixUsageConfig.from_env({**SETTINGS, "PTMORE_PHOENIX_SPAN_NAMES_JSON": [NAME]})
    session = Session([], **response_options)

    with pytest.raises(phoenix.PhoenixUsageError):
        phoenix.fetch_recent_usage(config, days=1, today=date(2026, 10, 18), http_session=session)
