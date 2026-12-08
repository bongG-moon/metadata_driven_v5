"""Archive Phoenix usage in MongoDB and optionally clean up confirmed old traces.

This file also supplies the Flask Portal's usage-history functions. For a direct
run, copy only this script and portal_runtime_config.py and install requests and
pymongo. The direct run does not start a web server.
"""


# 명령어 예시 (ptmore_portal_flask 폴더에서 실행)
# python sync_phoenix_usage.py                    # 이력 조회 + MongoDB 신규 저장
# python sync_phoenix_usage.py --dry-run          # Phoenix 조회 건수만 확인
# python sync_phoenix_usage.py --days 7           # 오늘 포함 최근 7일만 조회·저장
# python sync_phoenix_usage.py --execute-cleanup  # 저장 성공 후 Phoenix 정리 1회
#
# 조회 일수 기본값: portal_runtime_config.py의 PTMORE_USAGE_HISTORY_WINDOW_DAYS (기본 21일)
# Phoenix 정리 허용: portal_runtime_config.py의 PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED = True
# Phoenix 정리 중지: portal_runtime_config.py의 PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED = False
# 이 파일에서 실제 정리하려면 True 설정(기본값)과 --execute-cleanup 옵션이 모두 필요합니다.
# 정리 기준: 한국시간 오늘·어제·그제는 유지. 그 이전의 MongoDB 보관 확인 trace만 대상.
# --days는 조회·저장 범위에만 적용합니다. 정리 시에는 기존에 보관된 오래된 trace도 확인합니다.
# 필요한 패키지: python -m pip install requests pymongo


from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from time import monotonic, sleep
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import requests


logger = logging.getLogger(__name__)


# Runtime settings

_PRIVATE_CONFIG_MODULE = "portal_runtime_config"


class RuntimeSettingsError(RuntimeError):
    """Raised when the private Python configuration file is not valid."""


def _string_value(value: Any) -> str:
    """Convert native Python config values into existing string settings."""

    if value is None:
        return ""
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


@lru_cache(maxsize=1)
def _private_config_values() -> dict[str, Any]:
    """Load the optional deployment-only module once per application process."""

    try:
        module = importlib.import_module(_PRIVATE_CONFIG_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == _PRIVATE_CONFIG_MODULE:
            return {}
        raise RuntimeSettingsError(
            "portal_runtime_config.py 안에서 필요한 모듈을 불러오지 못했습니다."
        ) from exc
    except Exception as exc:
        raise RuntimeSettingsError(
            "portal_runtime_config.py를 읽지 못했습니다. Python 문법과 값 형식을 확인해 주세요."
        ) from exc

    values: dict[str, Any] = {}
    mapping = getattr(module, "SETTINGS", None)
    if mapping is not None:
        if not isinstance(mapping, Mapping):
            raise RuntimeSettingsError(
                "portal_runtime_config.py의 SETTINGS는 dict 형태여야 합니다."
            )
        values.update({str(key): value for key, value in mapping.items()})

    # Direct uppercase variables are the recommended, easy-to-edit form.
    # They intentionally override duplicate SETTINGS entries.
    for name, value in vars(module).items():
        if name.isupper() and not name.startswith("_"):
            values[name] = value
    return values


def get_setting(name: str, default: str = "") -> str:
    """Return one setting: process environment, private module, then default."""

    environment_value = os.getenv(name)
    if environment_value is not None and str(environment_value).strip():
        return str(environment_value).strip()

    configured_value = _string_value(_private_config_values().get(name))
    if configured_value:
        return configured_value
    return default


def settings_mapping(names: Iterable[str]) -> dict[str, str]:
    """Build a string mapping for existing ``from_env`` compatibility APIs."""

    return {str(name): get_setting(str(name)) for name in names}


def reset_runtime_settings_cache() -> None:
    """Test hook; production config changes take effect after process restart."""

    _private_config_values.cache_clear()


def _usage_history_window_days() -> int:
    setting = "PTMORE_USAGE_HISTORY_WINDOW_DAYS"
    try:
        days = int(get_setting(setting, "21"))
        if 1 <= days <= 365:
            return days
    except ValueError:
        pass
    logger.warning("%s must be an integer from 1 to 365; using 21", setting)
    return 21


def _usage_history_archive_protected_collection_names() -> tuple[str, ...]:
    """Recognize both standard and configured non-usage collections."""
    roles = {
        "PTMORE_PORTAL_SETTINGS_COLLECTION": "portal_settings",
        "PTMORE_PORTAL_AUDIT_COLLECTION": "portal_audit_log",
        "PTMORE_SCHEDULE_COLLECTION": "portal_schedules",
        "PTMORE_SCHEDULE_RUN_COLLECTION": "portal_schedule_runs",
        "PTMORE_EMPLOYEE_DIRECTORY_COLLECTION": "portal_employee_directory",
    }
    protected = {*roles.values(), *(get_setting(key) for key in roles)} - {""}
    metadata = get_setting("PTMORE_METADATA_LIVE_COLLECTION_MAP_JSON")
    if metadata:
        try:
            names = json.loads(metadata)
        except ValueError:
            names = None
        if not isinstance(names, dict):
            raise RuntimeSettingsError("PTMORE_METADATA_LIVE_COLLECTION_MAP_JSON은 JSON 객체여야 합니다.")
        protected.update(value.strip() for value in names.values() if isinstance(value, str) and value.strip())
    return tuple(sorted(protected))


def _usage_history_archive_config_from_env() -> UsageHistoryArchiveConfig:
    return UsageHistoryArchiveConfig.from_env()


def _usage_history_archive_configuration_errors(configuration: UsageHistoryArchiveConfig) -> list[str]:
    errors = list(configuration.configuration_errors)
    try:
        protected = _usage_history_archive_protected_collection_names()
    except RuntimeSettingsError:
        return [*errors, "PTMORE_METADATA_LIVE_COLLECTION_MAP_JSON"]
    if collection_name_conflicts(configuration.collection, protected):
        errors.append("PTMORE_USAGE_HISTORY_COLLECTION")
    return list(dict.fromkeys(errors))


# Phoenix usage retrieval

KST = timezone(timedelta(hours=9), name="Asia/Seoul")
DEFAULT_FILTER_CONDITION = "span_kind == 'CHAIN'"
DEFAULT_SPAN_NAME_PREFIX = "GaiA Input"
DEFAULT_PAGE_SIZE = 500
DEFAULT_TIMEOUT_SECONDS = 30.0
_PHOENIX_RUNTIME_SETTING_NAMES = (
    "PTMORE_PHOENIX_ENDPOINT",
    "PTMORE_PHOENIX_API_KEY",
    "PTMORE_PHOENIX_PROJECTS_JSON",
    "PTMORE_PHOENIX_PROJECT_IDS_JSON",
    "PTMORE_PHOENIX_PROJECTS",
    "PTMORE_PHOENIX_PROJECT_ID",
    "PTMORE_PHOENIX_PAGE_SIZE",
    "PTMORE_PHOENIX_TIMEOUT_SECONDS",
    "PTMORE_PHOENIX_FILTER_CONDITION",
    "PTMORE_PHOENIX_SPAN_NAME_PREFIX",
    "PTMORE_PHOENIX_SPAN_NAMES_JSON",
)

# These queries intentionally select only what the Portal dashboard needs.
_PROJECT_BY_NAME_QUERY = """
query ProjectByName($name: String!) {
  projects(first: 50, filter: {col: name, value: $name}) {
    edges {
      node {
        id
        name
      }
    }
  }
}
"""

_RAW_CHAT_SPANS_QUERY = """
query RecentGaiAInputSpans(
  $projectId: ID!
  $first: Int!
  $after: String
  $timeRange: TimeRange!
  $filterCondition: String!
) {
  node(id: $projectId) {
    ... on Project {
      id
      name
      spans(
        first: $first
        after: $after
        timeRange: $timeRange
        filterCondition: $filterCondition
        sort: {col: startTime, dir: asc}
      ) {
        edges {
          node {
            name
            context {
              traceId
            }
            startTime
            attributes
          }
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
  }
}
"""


class PhoenixUsageError(RuntimeError):
    """Raised when Phoenix configuration or a GraphQL request is invalid."""


@dataclass(frozen=True)
class PhoenixUsageConfig:
    """Non-secret Phoenix connection settings supplied by the hosting environment.

    ``projects`` may contain Phoenix project names or GraphQL Relay IDs.  The
    primary environment variable is ``PTMORE_PHOENIX_PROJECTS_JSON`` and
    accepts a JSON list, for example ``[\"project-a\", \"project-b\"]``.
    A comma-separated value is also accepted for a simple local setup.
    ``PTMORE_PHOENIX_SPAN_NAMES_JSON`` sets exact span names when supplied.
    Deployments without that setting continue using the configured prefix.
    """

    endpoint: str = ""
    api_key: str = ""
    projects: tuple[str, ...] = ()
    page_size: int = DEFAULT_PAGE_SIZE
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    filter_condition: str = DEFAULT_FILTER_CONDITION
    span_name_prefix: str = DEFAULT_SPAN_NAME_PREFIX
    span_names: tuple[str, ...] = ()

    @property
    def is_configured(self) -> bool:
        """Whether enough configuration exists to make a Phoenix request."""

        return not self.configuration_errors

    @property
    def project_count(self) -> int:
        """Number of configured source projects, safe to expose in API status."""

        return len(self.projects)

    @property
    def missing_settings(self) -> tuple[str, ...]:
        """Return safe setting names that are missing; never return secrets."""

        missing: list[str] = []
        if not self.endpoint.strip():
            missing.append("PTMORE_PHOENIX_ENDPOINT")
        if not self.api_key.strip():
            missing.append("PTMORE_PHOENIX_API_KEY")
        if not self.projects:
            missing.append("PTMORE_PHOENIX_PROJECTS_JSON")
        return tuple(missing)

    @property
    def configuration_errors(self) -> tuple[str, ...]:
        """Safe, non-secret configuration diagnostics for a status endpoint."""

        errors = list(self.missing_settings)
        if self.endpoint.strip():
            try:
                graphql_url(self.endpoint)
            except PhoenixUsageError:
                errors.append("PTMORE_PHOENIX_ENDPOINT 형식")
        if self.page_size < 1 or self.page_size > 1000:
            errors.append("PTMORE_PHOENIX_PAGE_SIZE 범위")
        if self.timeout_seconds <= 0:
            errors.append("PTMORE_PHOENIX_TIMEOUT_SECONDS 값")
        if not self.filter_condition.strip():
            errors.append("PTMORE_PHOENIX_FILTER_CONDITION")
        if not self.span_names and not self.span_name_prefix.strip():
            errors.append("PTMORE_PHOENIX_SPAN_NAME_PREFIX")
        return tuple(errors)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, Any] | None = None,
    ) -> "PhoenixUsageConfig":
        """Build configuration from environment variables without contacting Phoenix.

        ``PTMORE_PHOENIX_PROJECT_IDS_JSON`` and the old singular
        ``PTMORE_PHOENIX_PROJECT_ID`` are accepted as migration aliases.  New
        Portal deployments should use ``PTMORE_PHOENIX_PROJECTS_JSON``.
        """

        values = settings_mapping(_PHOENIX_RUNTIME_SETTING_NAMES) if environ is None else environ
        projects_value = _first_nonempty(
            values,
            "PTMORE_PHOENIX_PROJECTS_JSON",
            "PTMORE_PHOENIX_PROJECT_IDS_JSON",
            "PTMORE_PHOENIX_PROJECTS",
            "PTMORE_PHOENIX_PROJECT_ID",
        )
        return cls(
            endpoint=str(values.get("PTMORE_PHOENIX_ENDPOINT", "")).strip(),
            api_key=str(values.get("PTMORE_PHOENIX_API_KEY", "")).strip(),
            projects=_parse_projects(projects_value),
            page_size=_positive_int(
                values.get("PTMORE_PHOENIX_PAGE_SIZE"),
                DEFAULT_PAGE_SIZE,
                minimum=1,
                maximum=1000,
                setting_name="PTMORE_PHOENIX_PAGE_SIZE",
            ),
            timeout_seconds=_positive_float(
                values.get("PTMORE_PHOENIX_TIMEOUT_SECONDS"),
                DEFAULT_TIMEOUT_SECONDS,
                setting_name="PTMORE_PHOENIX_TIMEOUT_SECONDS",
            ),
            filter_condition=(
                str(values.get("PTMORE_PHOENIX_FILTER_CONDITION", "")).strip()
                or DEFAULT_FILTER_CONDITION
            ),
            span_name_prefix=(
                str(values.get("PTMORE_PHOENIX_SPAN_NAME_PREFIX", "")).strip()
                or DEFAULT_SPAN_NAME_PREFIX
            ),
            span_names=_parse_span_names(values.get("PTMORE_PHOENIX_SPAN_NAMES_JSON")),
        )


def graphql_url(endpoint: str) -> str:
    """Normalize a Phoenix base, traces, or GraphQL URL to its GraphQL endpoint."""

    parsed = urlsplit(str(endpoint or "").strip().rstrip("/"))
    if not parsed.scheme or not parsed.netloc:
        raise PhoenixUsageError("Phoenix endpoint must include a scheme and host.")

    path = parsed.path.rstrip("/")
    for suffix in ("/v1/traces", "/graphql"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    base = urlunsplit((parsed.scheme, parsed.netloc, path, "", "")).rstrip("/")
    return f"{base}/graphql"


def authorization_header(api_key: str) -> str:
    """Return the Phoenix Authorization value, adding ``Bearer`` when needed."""

    key = str(api_key or "").strip()
    if not key:
        raise PhoenixUsageError("Phoenix API key is empty.")
    return key if key.lower().startswith("bearer ") else f"Bearer {key}"


def recent_kst_date_range(
    days: int = 21,
    *,
    now: datetime | date | None = None,
) -> tuple[date, date]:
    """Return an inclusive KST date range ending today (21 days by default)."""

    if not isinstance(days, int) or days < 1:
        raise ValueError("days must be a positive integer")
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        end_day = now.astimezone(KST).date()
    elif isinstance(now, date):
        end_day = now
    else:
        end_day = datetime.now(KST).date()
    return end_day - timedelta(days=days - 1), end_day


def kst_day_bounds(start_day: date, end_day: date) -> dict[str, str]:
    """Build Phoenix's exclusive-end time range for inclusive KST calendar days."""

    if start_day > end_day:
        raise ValueError("start date must not be later than end date")
    start = datetime.combine(start_day, time.min).replace(tzinfo=KST)
    end_exclusive = datetime.combine(end_day + timedelta(days=1), time.min).replace(
        tzinfo=KST
    )
    return {"start": start.isoformat(), "end": end_exclusive.isoformat()}


def is_project_relay_id(value: str) -> bool:
    """Return whether ``value`` looks like Phoenix's encoded ``Project:`` node ID."""

    text = str(value or "").strip()
    if not text:
        return False
    try:
        padding = "=" * (-len(text) % 4)
        decoded = base64.b64decode(text + padding, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return False
    return decoded.startswith("Project:")


def resolve_project_id(
    project: str,
    *,
    endpoint: str,
    api_key: str,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    http_session: Any | None = None,
) -> str:
    """Resolve one exact project name to a GraphQL Relay ID.

    Passing an already encoded Relay ID skips the name lookup.
    """

    requested_project = str(project or "").strip()
    if not requested_project:
        raise PhoenixUsageError("Phoenix project name or ID is empty.")
    if is_project_relay_id(requested_project):
        return requested_project

    session, owns_session = _session(http_session)
    try:
        body = _post_graphql(
            session,
            endpoint=endpoint,
            api_key=api_key,
            query=_PROJECT_BY_NAME_QUERY,
            variables={"name": requested_project},
            timeout_seconds=timeout_seconds,
        )
    finally:
        if owns_session:
            _close_session(session)

    data = body.get("data")
    connection = data.get("projects") if isinstance(data, Mapping) else None
    edges = connection.get("edges") if isinstance(connection, Mapping) else None
    if not isinstance(edges, list):
        raise PhoenixUsageError("Phoenix response does not contain projects.")

    matches: list[str] = []
    for edge in edges:
        node = edge.get("node") if isinstance(edge, Mapping) else None
        if not isinstance(node, Mapping) or node.get("name") != requested_project:
            continue
        project_id = node.get("id")
        if isinstance(project_id, str) and project_id.strip():
            matches.append(project_id.strip())

    if not matches:
        raise PhoenixUsageError(f"Phoenix project was not found: {requested_project}")
    if len(matches) > 1:
        raise PhoenixUsageError(
            f"Multiple Phoenix projects have the same name: {requested_project}"
        )
    return matches[0]


def extract_input_info(attributes_value: Any) -> dict[str, str]:
    """Extract the request question, platform, and user ID from span attributes.

    Phoenix may serialise both the ``attributes`` field and the nested
    ``input.value`` / ``metadata`` values as JSON strings.  The compatibility
    fallbacks below allow the dashboard to handle the common GaiA Input forms
    without relying on one specific Flow version.
    """

    attributes = _as_mapping(attributes_value)
    raw_input = attributes.get("input.value")
    if raw_input is None:
        raw_input = _nested(attributes, "input", "value")
    payload = _as_mapping(raw_input)
    metadata = _as_mapping(payload.get("metadata"))
    attribute_metadata = _as_mapping(attributes.get("metadata"))

    question = _first_text(
        payload.get("input_value"),
        payload.get("question"),
        payload.get("query"),
        payload.get("message"),
    )
    if not question and not payload and isinstance(raw_input, str):
        # A few legacy input spans carry a plain question rather than JSON.
        question = raw_input.strip()

    platform = _first_text(
        metadata.get("platform"),
        payload.get("platform"),
        attributes.get("metadata.platform"),
        attribute_metadata.get("platform"),
    )
    user_id = _first_text(
        metadata.get("user_id"),
        payload.get("user_id"),
        attributes.get("metadata.user_id"),
        attribute_metadata.get("user_id"),
        attributes.get("a2a.user_id"),
        _nested(attributes, "a2a", "user_id"),
        attributes.get("user.id"),
        _nested(attributes, "user", "id"),
    )
    return {
        "question": question,
        "platform": platform,
        "user_id": user_id,
    }


def fetch_recent_usage(
    config: PhoenixUsageConfig,
    *,
    days: int = 21,
    today: date | datetime | None = None,
    http_session: Any | None = None,
) -> list[dict[str, str]]:
    """Fetch, normalize, and merge recent GaiA Input records from all projects.

    The returned rows are sorted by ``query_time`` and use KST ISO timestamps.
    Each project's trace IDs are deduplicated independently so that identical
    trace ID strings from two projects cannot collapse into one chat request.
    """

    _validate_config(config)
    start_day, end_day = recent_kst_date_range(days, now=today)
    session, owns_session = _session(http_session)
    try:
        records: list[dict[str, str]] = []
        for configured_project in config.projects:
            project_id = resolve_project_id(
                configured_project,
                endpoint=config.endpoint,
                api_key=config.api_key,
                timeout_seconds=config.timeout_seconds,
                http_session=session,
            )
            spans = _fetch_project_spans(
                project_id=project_id,
                config=config,
                start_day=start_day,
                end_day=end_day,
                session=session,
            )
            records.extend(
                _records_from_spans(
                    spans,
                    start_day=start_day,
                    end_day=end_day,
                    span_name_prefix=config.span_name_prefix,
                    span_names=config.span_names,
                    project=configured_project,
                )
            )
        return sorted(records, key=lambda item: (item["query_time"], item["project"]))
    finally:
        if owns_session:
            _close_session(session)



def _fetch_project_spans(
    *,
    project_id: str,
    config: PhoenixUsageConfig,
    start_day: date,
    end_day: date,
    session: Any,
) -> list[Mapping[str, Any]]:
    after: str | None = None
    seen_cursors: set[str] = set()
    spans: list[Mapping[str, Any]] = []
    filter_condition = config.filter_condition
    if config.span_names:
        name_filter = " or ".join(f"name == {name!r}" for name in config.span_names)
        filter_condition = f"({filter_condition}) and ({name_filter})"

    while True:
        body = _post_graphql(
            session,
            endpoint=config.endpoint,
            api_key=config.api_key,
            query=_RAW_CHAT_SPANS_QUERY,
            variables={
                "projectId": project_id,
                "first": config.page_size,
                "after": after,
                "timeRange": kst_day_bounds(start_day, end_day),
                "filterCondition": filter_condition,
            },
            timeout_seconds=config.timeout_seconds,
        )
        data = body.get("data")
        project = data.get("node") if isinstance(data, Mapping) else None
        if not isinstance(project, Mapping) or project.get("id") != project_id:
            raise PhoenixUsageError(f"Phoenix project was not found: {project_id}")
        connection = project.get("spans")
        if not isinstance(connection, Mapping):
            raise PhoenixUsageError("Phoenix response does not contain spans.")
        edges = connection.get("edges")
        if not isinstance(edges, list):
            raise PhoenixUsageError("Phoenix span edges are invalid.")

        for edge in edges:
            node = edge.get("node") if isinstance(edge, Mapping) else None
            if isinstance(node, Mapping):
                spans.append(node)

        page_info = connection.get("pageInfo")
        if not isinstance(page_info, Mapping) or not isinstance(page_info.get("hasNextPage"), bool):
            raise PhoenixUsageError("Phoenix pagination metadata is invalid.")
        if not page_info["hasNextPage"]:
            return spans
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            raise PhoenixUsageError("Phoenix pagination cursor is missing.")
        if next_cursor == after or next_cursor in seen_cursors:
            raise PhoenixUsageError("Phoenix pagination cursor did not advance.")
        seen_cursors.add(next_cursor)
        after = next_cursor


def _records_from_spans(
    spans: Iterable[Mapping[str, Any]],
    *,
    start_day: date,
    end_day: date,
    span_name_prefix: str,
    project: str,
    span_names: tuple[str, ...] = (),
) -> list[dict[str, str]]:
    prefix = str(span_name_prefix or "").strip()
    if not span_names and not prefix:
        raise PhoenixUsageError("Phoenix span name prefix is empty.")

    traces: dict[str | int, dict[str, str]] = {}
    for index, span in enumerate(spans):
        if not _matches_span_name(span, prefix, span_names):
            continue
        try:
            query_time = _start_time(span.get("startTime"))
        except (TypeError, ValueError):
            # Ignore a malformed span timestamp within the requested period.
            continue
        if query_time.date() < start_day or query_time.date() > end_day:
            continue

        context = span.get("context")
        trace_id = context.get("traceId") if isinstance(context, Mapping) else None
        trace_id = trace_id.strip() if isinstance(trace_id, str) else ""
        if span_names and not trace_id:
            continue  # No stable identity for exact-name archival.
        trace_key = trace_id or index

        info = extract_input_info(span.get("attributes"))
        row = {
            "query_time": query_time.isoformat(),
            "platform": info["platform"],
            "user_id": info["user_id"],
            "question": info["question"],
            "project": str(project),
            "trace_id": trace_id,
        }
        existing = traces.get(trace_key)
        if existing is None or row["query_time"] < existing["query_time"]:
            if existing:
                # Keep available fields from a later duplicate span.  This is
                # useful when tracing instrumentation is populated in stages.
                for key in ("platform", "user_id", "question"):
                    if not row[key] and existing[key]:
                        row[key] = existing[key]
            traces[trace_key] = row
        else:
            for key in ("platform", "user_id", "question"):
                if not existing[key] and row[key]:
                    existing[key] = row[key]

    return sorted(traces.values(), key=lambda item: item["query_time"])


def _post_graphql(
    session: Any,
    *,
    endpoint: str,
    api_key: str,
    query: str,
    variables: Mapping[str, Any],
    timeout_seconds: float,
) -> Mapping[str, Any]:
    try:
        response = session.post(
            graphql_url(endpoint),
            headers={
                "Authorization": authorization_header(api_key),
                "Content-Type": "application/json",
            },
            json={"query": query, "variables": dict(variables)},
            timeout=timeout_seconds,
        )
        _raise_for_status(response)
        body = response.json()
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        suffix = f" (HTTP {status_code})" if status_code else ""
        raise PhoenixUsageError(f"Phoenix GraphQL request failed{suffix}.") from exc
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PhoenixUsageError("Phoenix returned an invalid JSON response.") from exc

    if not isinstance(body, Mapping):
        raise PhoenixUsageError("Phoenix returned an invalid GraphQL response.")
    errors = body.get("errors")
    if errors:
        messages = [
            str(item.get("message") or "Unknown GraphQL error")
            for item in errors
            if isinstance(item, Mapping)
        ]
        detail = "; ".join(messages) or "Unknown GraphQL error"
        raise PhoenixUsageError(f"Phoenix GraphQL error: {detail}")
    data = body.get("data")
    if not isinstance(data, Mapping):
        raise PhoenixUsageError("Phoenix GraphQL response does not contain data.")
    return body


def _raise_for_status(response: Any) -> None:
    """Support normal requests responses and small test doubles alike."""

    method = getattr(response, "raise_for_status", None)
    if callable(method):
        method()
        return
    status_code = int(getattr(response, "status_code", 200))
    if status_code >= 400:
        error = requests.HTTPError(f"HTTP {status_code}")
        error.response = response
        raise error


def _start_time(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("span startTime is missing")
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(KST)


def _matches_span_name(
    span: Mapping[str, Any], prefix: str, span_names: tuple[str, ...] = ()
) -> bool:
    name = span.get("name")
    if not isinstance(name, str):
        return False
    return name in span_names if span_names else name.strip().startswith(prefix)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, list):
        # Compatibility with key/value attribute-list serialisations.
        result: dict[str, Any] = {}
        for item in value:
            if isinstance(item, Mapping) and item.get("key") is not None:
                result[str(item["key"])] = item.get("value")
        return result
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, Mapping) else {}


def _nested(mapping: Mapping[str, Any], *keys: str) -> Any:
    current: Any = mapping
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _first_text(*values: Any) -> str:
    for value in values:
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _parse_projects(value: Any) -> tuple[str, ...]:
    text = str(value or "").strip()
    if not text:
        return ()
    parsed: Any = None
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PhoenixUsageError(
                "PTMORE_PHOENIX_PROJECTS_JSON must be a JSON list."
            ) from exc
        if not isinstance(parsed, list):
            raise PhoenixUsageError("PTMORE_PHOENIX_PROJECTS_JSON must be a JSON list.")
        values = parsed
    else:
        values = text.replace("\n", ",").split(",")

    projects: list[str] = []
    for item in values:
        project = str(item or "").strip()
        if project and project not in projects:
            projects.append(project)
    return tuple(projects)


def _parse_span_names(value: Any) -> tuple[str, ...]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ()
    error = "PTMORE_PHOENIX_SPAN_NAMES_JSON must be a non-empty JSON list of span names."
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise PhoenixUsageError(error) from exc
    if not isinstance(value, (list, tuple)) or not value:
        raise PhoenixUsageError(error)
    if any(not isinstance(name, str) or not name.strip() for name in value):
        raise PhoenixUsageError(error)
    return tuple(dict.fromkeys(name.strip() for name in value))


def _first_nonempty(values: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = str(values.get(name, "")).strip()
        if value:
            return value
    return ""


def _positive_int(
    value: Any,
    default: int,
    *,
    minimum: int,
    maximum: int,
    setting_name: str,
) -> int:
    text = str(value or "").strip()
    if not text:
        return default
    try:
        parsed = int(text)
    except ValueError as exc:
        raise PhoenixUsageError(f"{setting_name} must be an integer.") from exc
    if not minimum <= parsed <= maximum:
        raise PhoenixUsageError(
            f"{setting_name} must be between {minimum} and {maximum}."
        )
    return parsed


def _positive_float(value: Any, default: float, *, setting_name: str) -> float:
    text = str(value or "").strip()
    if not text:
        return default
    try:
        parsed = float(text)
    except ValueError as exc:
        raise PhoenixUsageError(f"{setting_name} must be a number.") from exc
    if parsed <= 0:
        raise PhoenixUsageError(f"{setting_name} must be greater than zero.")
    return parsed


def _validate_config(config: PhoenixUsageConfig) -> None:
    if not config.is_configured:
        detail = ", ".join(config.configuration_errors)
        raise PhoenixUsageError(f"Phoenix usage configuration is incomplete: {detail}")
    # Validate early so a bad endpoint is not reported as an opaque request error.
    graphql_url(config.endpoint)
    authorization_header(config.api_key)
    if not 1 <= config.page_size <= 1000:
        raise PhoenixUsageError("Phoenix page size must be between 1 and 1000.")
    if config.timeout_seconds <= 0:
        raise PhoenixUsageError("Phoenix timeout must be greater than zero.")
    if not str(config.filter_condition or "").strip():
        raise PhoenixUsageError("Phoenix filter condition is empty.")


def _session(http_session: Any | None) -> tuple[Any, bool]:
    if http_session is not None:
        return http_session, False
    return requests.Session(), True


def _close_session(session: Any) -> None:
    close = getattr(session, "close", None)
    if callable(close):
        close()


# MongoDB usage archive

DEFAULT_USAGE_HISTORY_COLLECTION = "portal_usage_history"
DEFAULT_TIMEOUT_MS = 5_000
_ARCHIVE_RUNTIME_SETTING_NAMES = (
    "MONGODB_URI",
    "MONGODB_DATABASE",
    "PTMORE_USAGE_HISTORY_COLLECTION",
)
# One sentinel document in the archive collection serializes full refreshes
# across Portal processes/instances. It has no source_project/usage_date and
# is therefore naturally excluded from dashboard reads.
_SYNC_LOCK_DOCUMENT_ID = "__portal_usage_history_sync_lock__"
_SYNC_LOCK_LEASE_SECONDS = 120
_SYNC_LOCK_WAIT_SECONDS = 15.0
_SYNC_LOCK_RETRY_SECONDS = 0.05
_USAGE_RECORD_TYPE = "usage_history_record"
_SCOPE_MARKER_RECORD_TYPE = "usage_history_scope_marker"
_SCOPE_MARKER_DOCUMENT_PREFIX = "__portal_usage_history_scope__"


class UsageHistoryArchiveError(RuntimeError):
    """Raised when the long-term usage archive cannot be read or synchronized."""


@dataclass(frozen=True)
class UsageHistoryArchiveConfig:
    """Non-secret connection settings for the Portal-owned usage archive."""

    uri: str = ""
    database: str = ""
    collection: str = DEFAULT_USAGE_HISTORY_COLLECTION

    @property
    def configuration_errors(self) -> tuple[str, ...]:
        errors: list[str] = []
        if not self.uri.strip():
            errors.append("MONGODB_URI")
        if not self.database.strip():
            errors.append("MONGODB_DATABASE")
        if not _valid_collection_name(self.collection):
            errors.append("PTMORE_USAGE_HISTORY_COLLECTION")
        return tuple(errors)

    @property
    def is_configured(self) -> bool:
        return not self.configuration_errors

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "UsageHistoryArchiveConfig":
        values = settings_mapping(_ARCHIVE_RUNTIME_SETTING_NAMES) if environ is None else environ
        return cls(
            uri=str(values.get("MONGODB_URI", "") or "").strip(),
            database=str(values.get("MONGODB_DATABASE", "") or "").strip(),
            collection=(
                str(
                    values.get(
                        "PTMORE_USAGE_HISTORY_COLLECTION",
                        DEFAULT_USAGE_HISTORY_COLLECTION,
                    )
                    or ""
                ).strip()
                or DEFAULT_USAGE_HISTORY_COLLECTION
            ),
        )


@dataclass(frozen=True)
class UsageHistoryArchiveRefresh:
    """Refresh summary. ``upserted_count`` counts newly inserted traces."""

    refresh_id: str
    start_date: str
    end_date: str
    project_count: int
    upserted_count: int
    removed_count: int



class MongoUsageHistoryArchive:
    """Store compact usage records in one Portal-owned MongoDB collection."""

    def __init__(
        self,
        config: UsageHistoryArchiveConfig,
        *,
        mongo_client_factory: Callable[..., Any] | None = None,
        protected_collections: Iterable[str] = (),
    ) -> None:
        if not config.is_configured:
            raise UsageHistoryArchiveError("사용 이력 보관 MongoDB 설정을 확인해 주세요.")
        if collection_name_conflicts(config.collection, protected_collections):
            raise UsageHistoryArchiveError(
                "사용 이력 보관 컬렉션은 Portal 또는 메타데이터 컬렉션과 같을 수 없습니다."
            )

        try:
            if mongo_client_factory is None:
                from pymongo import MongoClient
                from pymongo.errors import DuplicateKeyError, PyMongoError

                mongo_client_factory = MongoClient
            else:
                try:
                    from pymongo.errors import DuplicateKeyError, PyMongoError
                except ImportError:  # pragma: no cover - injected test client only
                    DuplicateKeyError = Exception
                    PyMongoError = Exception
        except ImportError as exc:
            raise UsageHistoryArchiveError(
                "사용 이력 보관을 위해 pymongo 패키지가 필요합니다."
            ) from exc

        self._mongo_error = PyMongoError
        self._mongo_duplicate_error = DuplicateKeyError
        self._collection_name = config.collection
        self._client: Any | None = None
        try:
            self._client = mongo_client_factory(
                config.uri,
                serverSelectionTimeoutMS=3_000,
                connectTimeoutMS=3_000,
                socketTimeoutMS=DEFAULT_TIMEOUT_MS,
                w="majority",
                readPreference="primary",
            )
            self._collection = self._client[config.database][config.collection]
        except PyMongoError as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 보관소를 초기화할 수 없습니다."
            ) from exc
        self._ensure_indexes()

    @property
    def collection_name(self) -> str:
        return self._collection_name

    def _run(self, operation: Callable[[], Any]) -> Any:
        try:
            return operation()
        except self._mongo_error as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 보관소에 연결할 수 없습니다."
            ) from exc

    def _ensure_indexes(self) -> None:
        """Create only query-supporting indexes; insufficient DDL rights are safe."""

        try:
            self._collection.create_index(
                [("source_project", 1), ("usage_date", 1)],
                name="portal_usage_source_day_lookup",
            )
            self._collection.create_index(
                [("usage_date", 1), ("query_time", 1)],
                name="portal_usage_date_time_lookup",
            )
            self._collection.create_index(
                [("source_project", 1), ("trace_id", 1)],
                name="portal_usage_source_trace_lookup",
            )
        except self._mongo_error:
            # A runtime account can still have document read/write rights even
            # when index DDL is reserved for the database administrator.
            return None

    def refresh(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        start_day: date,
        end_day: date,
        source_projects: Iterable[str],
        refresh_started_at: str | None = None,
    ) -> UsageHistoryArchiveRefresh:
        """Append new traces from one fully fetched period and record its coverage."""

        if start_day > end_day:
            raise ValueError("start_day must not be later than end_day")
        projects = _normalise_projects(source_projects)
        if not projects:
            raise UsageHistoryArchiveError("조회한 Phoenix 프로젝트 정보가 없습니다.")

        refresh_id = str(uuid4())
        # The Portal captures the fetch boundary before reading Phoenix pages.
        # An older fetch can still contribute new traces; scope markers retain
        # the most recent fetch boundary for their project/day.
        sync_started_at = _text(refresh_started_at) or _utc_now_iso()
        lock_acquired = False
        completed = False
        try:
            lock_document = self._acquire_sync_lock(
                owner=refresh_id,
                sync_started_at=sync_started_at,
            )
            lock_acquired = True
            completed_generation = _text(
                lock_document.get("last_completed_refresh_started_at")
            )
            documents = _archive_documents(
                records,
                start_day=start_day,
                end_day=end_day,
                refresh_id=refresh_id,
                refresh_started_at=sync_started_at,
                archived_at=_utc_now_iso(),
                allowed_projects=projects,
            )

            written_count = 0
            for document in documents:
                self._renew_sync_lock(owner=refresh_id)
                if self._insert_new_document(document):
                    written_count += 1

            # Coverage includes zero-result days, but merge markers explicitly
            # retain previously archived generations in dashboard/export reads.
            for marker in _scope_marker_documents(
                projects,
                start_day=start_day,
                end_day=end_day,
                refresh_id=refresh_id,
                refresh_started_at=sync_started_at,
            ):
                self._renew_sync_lock(owner=refresh_id)
                self._write_scope_marker_if_not_newer(marker, refresh_started_at=sync_started_at)

            self._renew_sync_lock(owner=refresh_id)
            # Retention/deletion in Phoenix is not a request to erase the archive.
            self._complete_and_release_sync_lock(
                owner=refresh_id,
                completed_generation=max(completed_generation, sync_started_at),
            )
            completed = True
            return UsageHistoryArchiveRefresh(
                refresh_id=refresh_id,
                start_date=start_day.isoformat(),
                end_date=end_day.isoformat(),
                project_count=len(projects),
                upserted_count=written_count,
                removed_count=0,
            )
        finally:
            if lock_acquired and not completed:
                self._release_sync_lock(owner=refresh_id)

    def _acquire_sync_lock(
        self,
        *,
        owner: str,
        sync_started_at: str,
    ) -> Mapping[str, Any]:
        """Acquire the archive-wide MongoDB lease or fail without stale writes.

        A single collection-wide lease is intentionally conservative: dashboard
        refreshes are small and infrequent, while serializing them prevents
        competing writes to the completed coverage markers.
        The completed generation is retained
        in the sentinel after release as a durable fencing marker.
        """

        deadline = monotonic() + _SYNC_LOCK_WAIT_SECONDS
        while True:
            now = _utc_now_iso()
            lease_until = _utc_after_seconds_iso(_SYNC_LOCK_LEASE_SECONDS)
            selector = {
                "_id": _SYNC_LOCK_DOCUMENT_ID,
                "$or": [
                    {"lease_until": {"$lt": now}},
                    {"lease_until": {"$exists": False}},
                    {"lock_owner": owner},
                ],
            }
            try:
                result = self._collection.update_one(
                    selector,
                    {
                        "$set": {
                            "record_type": "usage_history_sync_lock",
                            "lock_owner": owner,
                            "lease_until": lease_until,
                            "lock_acquired_at": now,
                            "refresh_started_at": sync_started_at,
                        }
                    },
                    upsert=False,
                )
            except self._mongo_error as exc:
                raise UsageHistoryArchiveError(
                    "MongoDB 사용 이력 동기화 잠금을 확인할 수 없습니다."
                ) from exc

            if bool(getattr(result, "matched_count", 0)):
                try:
                    document = self._collection.find_one(
                        {"_id": _SYNC_LOCK_DOCUMENT_ID, "lock_owner": owner}
                    )
                except self._mongo_error as exc:
                    raise UsageHistoryArchiveError(
                        "MongoDB 사용 이력 동기화 잠금을 확인할 수 없습니다."
                    ) from exc
                if isinstance(document, Mapping):
                    return dict(document)
            else:
                try:
                    self._collection.insert_one(
                        {
                            "_id": _SYNC_LOCK_DOCUMENT_ID,
                            "record_type": "usage_history_sync_lock",
                            "lock_owner": owner,
                            "lease_until": lease_until,
                            "lock_acquired_at": now,
                            "refresh_started_at": sync_started_at,
                            "last_completed_refresh_started_at": "",
                        }
                    )
                    return {
                        "_id": _SYNC_LOCK_DOCUMENT_ID,
                        "lock_owner": owner,
                        "lease_until": lease_until,
                        "last_completed_refresh_started_at": "",
                    }
                except self._mongo_duplicate_error:
                    # Another process created the singleton between the
                    # conditional update and initial insert.  Retry safely.
                    pass
                except self._mongo_error as exc:
                    raise UsageHistoryArchiveError(
                        "MongoDB 사용 이력 동기화 잠금을 확인할 수 없습니다."
                    ) from exc

            if monotonic() >= deadline:
                raise UsageHistoryArchiveError(
                    "다른 사용 이력 동기화 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요."
                )
            sleep(_SYNC_LOCK_RETRY_SECONDS)

    def _renew_sync_lock(self, *, owner: str) -> None:
        """Keep the lease alive immediately before each mutating operation."""

        now = _utc_now_iso()
        try:
            result = self._collection.update_one(
                {
                    "_id": _SYNC_LOCK_DOCUMENT_ID,
                    "lock_owner": owner,
                    "lease_until": {"$gte": now},
                },
                {"$set": {"lease_until": _utc_after_seconds_iso(_SYNC_LOCK_LEASE_SECONDS)}},
                upsert=False,
            )
        except self._mongo_error as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 동기화 잠금을 갱신할 수 없습니다."
            ) from exc
        if not bool(getattr(result, "matched_count", 0)):
            raise UsageHistoryArchiveError(
                "사용 이력 동기화 잠금을 잃었습니다. 다시 시도해 주세요."
            )

    def _complete_and_release_sync_lock(
        self,
        *,
        owner: str,
        completed_generation: str,
    ) -> None:
        """Publish the completed generation and let the next refresh proceed."""

        try:
            result = self._collection.update_one(
                {"_id": _SYNC_LOCK_DOCUMENT_ID, "lock_owner": owner},
                {
                    "$set": {
                        "last_completed_refresh_started_at": completed_generation,
                        "lock_owner": "",
                        "lease_until": _utc_now_iso(),
                        "lock_released_at": _utc_now_iso(),
                    }
                },
                upsert=False,
            )
        except self._mongo_error as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 동기화 완료 상태를 저장할 수 없습니다."
            ) from exc
        if not bool(getattr(result, "matched_count", 0)):
            raise UsageHistoryArchiveError(
                "사용 이력 동기화 잠금을 잃었습니다. 다시 시도해 주세요."
            )

    def _release_sync_lock(self, *, owner: str) -> None:
        """Best-effort cleanup after a failed/stale refresh without masking it."""

        try:
            self._collection.update_one(
                {"_id": _SYNC_LOCK_DOCUMENT_ID, "lock_owner": owner},
                {
                    "$set": {
                        "lock_owner": "",
                        "lease_until": _utc_now_iso(),
                        "lock_released_at": _utc_now_iso(),
                    }
                },
                upsert=False,
            )
        except self._mongo_error:
            return None

    def _insert_new_document(self, document: Mapping[str, Any]) -> bool:
        """Store a new project/trace without changing an existing document."""
        selector = {
            "source_project": document["source_project"],
            "trace_id": document["trace_id"],
            "record_type": {"$in": [_USAGE_RECORD_TYPE, None]},
        }

        def insert() -> bool:
            try:
                result = self._collection.update_one(
                    selector, {"$setOnInsert": dict(document)}, upsert=True,
                )
            except self._mongo_duplicate_error:
                # A concurrent importer can win the deterministic _id insert.
                # A collision with a different identity must still fail.
                if self._collection.find_one(selector) is None:
                    raise
                return False
            return result.upserted_id is not None

        return self._run(insert)

    def _write_scope_marker_if_not_newer(
        self,
        marker: Mapping[str, Any],
        *,
        refresh_started_at: str,
    ) -> bool:
        """Atomically publish a project/day generation without downgrading it."""

        selector = {
            "_id": marker["_id"],
            "record_type": _SCOPE_MARKER_RECORD_TYPE,
            "source_project": marker["source_project"],
            "usage_date": marker["usage_date"],
            "$or": [
                {"refresh_started_at": {"$lt": refresh_started_at}},
                {"refresh_started_at": {"$exists": False}},
                {"refresh_started_at": refresh_started_at},
            ],
        }
        try:
            result = self._collection.replace_one(selector, dict(marker), upsert=False)
        except self._mongo_error as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 범위 상태를 저장할 수 없습니다."
            ) from exc
        if bool(getattr(result, "matched_count", 0)):
            return True

        try:
            self._collection.insert_one(dict(marker))
            return True
        except self._mongo_duplicate_error:
            latest = self._run(lambda: self._collection.find_one({"_id": marker["_id"]}))
            if (latest and latest.get("record_type") == _SCOPE_MARKER_RECORD_TYPE
                    and latest.get("source_project") == marker["source_project"]
                    and latest.get("usage_date") == marker["usage_date"]
                    and _text(latest.get("refresh_started_at")) > refresh_started_at):
                return False
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 범위 상태를 저장할 수 없습니다."
            ) from None
        except self._mongo_error as exc:
            raise UsageHistoryArchiveError(
                "MongoDB 사용 이력 범위 상태를 저장할 수 없습니다."
            ) from exc

    def read_records(
        self,
        *,
        start_day: date | None = None,
        end_day: date | None = None,
    ) -> list[dict[str, str]]:
        """Return safe dashboard fields, optionally bounded by inclusive KST dates."""

        if (start_day is None) != (end_day is None):
            raise ValueError("start_day and end_day must be supplied together")
        if start_day is not None and end_day is not None and start_day > end_day:
            raise ValueError("start_day must not be later than end_day")

        query: dict[str, Any] = {}
        if start_day is not None and end_day is not None:
            query["usage_date"] = {
                "$gte": start_day.isoformat(),
                "$lte": end_day.isoformat(),
            }
        projection = {
            "_id": 0,
            "record_type": 1,
            "source_project": 1,
            "trace_id": 1,
            "usage_date": 1,
            "query_time": 1,
            "platform": 1,
            "user_id": 1,
            "user_name": 1,
            "question": 1,
            "archive_refresh_id": 1,
            "refresh_started_at": 1,
            "archived_at": 1,
            "archive_mode": 1,
        }
        documents = self._run(
            lambda: list(
                self._collection.find(query, projection).sort(
                    [("query_time", 1), ("source_project", 1), ("trace_id", 1)]
                )
            )
        )
        # Legacy snapshot markers retain their original fence until refreshed.
        # Merge markers mean old rows remain valid even if Phoenix no longer has them.
        merge_scopes: set[tuple[str, str]] = set()
        scope_generations: dict[tuple[str, str], str] = {}
        data_documents: list[Mapping[str, Any]] = []
        for document in documents:
            if not isinstance(document, Mapping):
                continue
            project = _text(document.get("source_project"))
            usage_date = _text(document.get("usage_date"))
            if document.get("record_type") == _SCOPE_MARKER_RECORD_TYPE:
                if document.get("archive_mode") == "merge":
                    merge_scopes.add((project, usage_date))
                generation = _text(document.get("refresh_started_at"))
                if project and usage_date and generation:
                    scope = (project, usage_date)
                    if generation > scope_generations.get(scope, ""):
                        scope_generations[scope] = generation
                continue
            if document.get("record_type") in (_USAGE_RECORD_TYPE, None):
                data_documents.append(document)

        records: list[dict[str, str]] = []
        seen_traces: set[tuple[str, str]] = set()
        for document in data_documents:
            record = {
                "query_time": _text(document.get("query_time")),
                "platform": _text(document.get("platform")),
                "user_id": _text(document.get("user_id")),
                "user_name": _text(document.get("user_name")),
                "question": _text(document.get("question")),
                "project": _text(document.get("source_project")),
                "trace_id": _text(document.get("trace_id")),
                "date": _text(document.get("usage_date")),
            }
            # Standalone imports are independently archived and have no scope
            # marker of their own. Legacy untyped rows keep the snapshot fence.
            archived = document.get("record_type") == _USAGE_RECORD_TYPE and all(
                _text(document.get(field))
                for field in ("archive_refresh_id", "refresh_started_at", "archived_at")
            )
            marker_generation = scope_generations.get(
                (record["project"], record["date"])
            )
            if (not archived and marker_generation
                    and (record["project"], record["date"]) not in merge_scopes
                    and _text(document.get("refresh_started_at")) != marker_generation):
                continue
            if not record["query_time"] or not record["project"]:
                continue
            if record["trace_id"]:
                identity = (record["project"], record["trace_id"])
                if identity in seen_traces:
                    continue
                seen_traces.add(identity)
            records.append(record)
        return records

    def covered_scopes(
        self,
        *,
        start_day: date,
        end_day: date,
        source_projects: Iterable[str] | None = None,
    ) -> set[tuple[str, date]]:
        """Return completed project/KST-day scopes for an inclusive date range.

        A marker from a fetch started after the KST day closed covers that day,
        even if Phoenix returned zero records. Fetches during the day have only
        partial coverage and should be retried if the next visit is days later.
        """

        if start_day > end_day:
            raise ValueError("start_day must not be later than end_day")

        projects = (
            _normalise_projects(source_projects)
            if source_projects is not None
            else None
        )
        # An explicitly empty project selection must not accidentally broaden
        # to every project in the shared archive collection.
        if projects == ():
            return set()

        query: dict[str, Any] = {
            "record_type": _SCOPE_MARKER_RECORD_TYPE,
            "usage_date": {
                "$gte": start_day.isoformat(),
                "$lte": end_day.isoformat(),
            },
        }
        if projects is not None:
            query["source_project"] = {"$in": list(projects)}

        # Keep marker internals inside this adapter.  In particular, callers
        # receive only project/date identities and never raw marker documents,
        # refresh IDs, or archive timestamps.
        documents = self._run(
            lambda: list(
                self._collection.find(
                    query,
                    {
                        "_id": 0,
                        "source_project": 1,
                        "usage_date": 1,
                        "refresh_started_at": 1,
                    },
                )
            )
        )

        covered: set[tuple[str, date]] = set()
        for document in documents:
            if not isinstance(document, Mapping):
                continue
            project = _text(document.get("source_project"))
            usage_date = _text(document.get("usage_date"))
            try:
                scope_day = date.fromisoformat(usage_date)
                fetched_at = datetime.fromisoformat(_text(document.get("refresh_started_at")))
                if fetched_at.tzinfo is None or fetched_at.astimezone(KST).date() <= scope_day:
                    continue
            except (ValueError, OverflowError):
                continue
            if not project:
                continue
            if not start_day <= scope_day <= end_day:
                continue
            if projects is not None and project not in projects:
                continue
            covered.add((project, scope_day))
        return covered

    def close(self) -> None:
        if self._client is None:
            return
        try:
            self._client.close()
        except Exception:  # pragma: no cover - cleanup must never mask success
            return None


def usage_record_identity(record: Mapping[str, Any]) -> str:
    """Return a deterministic archive key without exposing it to Portal users."""

    project = _text(record.get("project") or record.get("source_project"))
    trace_id = _text(record.get("trace_id"))
    if trace_id:
        identity = {"project": project, "trace_id": trace_id}
    else:
        identity = {
            "project": project,
            "query_time": _text(record.get("query_time") or record.get("occurred_at")),
            "platform": _text(record.get("platform") or record.get("channel")),
            "user_id": _text(record.get("user_id") or record.get("employee_id")),
            "question": _text(record.get("question")),
        }
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _archive_documents(
    records: Iterable[Mapping[str, Any]],
    *,
    start_day: date,
    end_day: date,
    refresh_id: str,
    refresh_started_at: str,
    archived_at: str,
    allowed_projects: tuple[str, ...],
) -> list[dict[str, str]]:
    documents_by_id: dict[str, dict[str, str]] = {}
    allowed = set(allowed_projects)
    for record in records:
        if not isinstance(record, Mapping):
            continue
        project = _text(record.get("project") or record.get("source_project"))
        trace_id = _text(record.get("trace_id"))
        query_time = _text(record.get("query_time") or record.get("occurred_at"))
        usage_date = _date_from_record(record, query_time)
        if project not in allowed or not trace_id or not query_time or not usage_date:
            continue
        parsed_day = date.fromisoformat(usage_date)
        if parsed_day < start_day or parsed_day > end_day:
            continue
        document = {
            "_id": f"phoenix:{usage_record_identity(record)}",
            "record_type": _USAGE_RECORD_TYPE,
            "source_project": project,
            "trace_id": trace_id,
            "usage_date": usage_date,
            "query_time": query_time,
            "platform": _text(record.get("platform") or record.get("channel")),
            "user_id": _text(record.get("user_id") or record.get("employee_id")),
            "question": _text(record.get("question")),
            "archive_refresh_id": refresh_id,
            "archived_at": archived_at,
            "last_refreshed_at": archived_at,
            "refresh_started_at": refresh_started_at,
        }
        # Phoenix data has already been deduplicated by trace.  This second
        # guard also protects the archive if a caller accidentally repeats a
        # normalized record in one refresh.
        documents_by_id.setdefault(document["_id"], document)
    return list(documents_by_id.values())


def _scope_marker_documents(
    projects: Iterable[str],
    *,
    start_day: date,
    end_day: date,
    refresh_id: str,
    refresh_started_at: str,
) -> list[dict[str, str]]:
    """Record completed project/day coverage without invalidating old rows."""

    markers: list[dict[str, str]] = []
    current_day = start_day
    while current_day <= end_day:
        usage_date = current_day.isoformat()
        for project in projects:
            marker_identity = json.dumps(
                {"project": project, "usage_date": usage_date},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            marker_digest = hashlib.sha256(marker_identity.encode("utf-8")).hexdigest()
            markers.append(
                {
                    "_id": f"{_SCOPE_MARKER_DOCUMENT_PREFIX}:{marker_digest}",
                    "record_type": _SCOPE_MARKER_RECORD_TYPE,
                    "archive_mode": "merge",
                    "source_project": project,
                    "usage_date": usage_date,
                    "archive_refresh_id": refresh_id,
                    "refresh_started_at": refresh_started_at,
                    "archived_at": refresh_started_at,
                }
            )
        current_day += timedelta(days=1)
    return markers


def _normalise_projects(values: Iterable[str]) -> tuple[str, ...]:
    projects: list[str] = []
    for value in values:
        project = _text(value)
        if project and project not in projects:
            projects.append(project)
    return tuple(projects)


def _date_from_record(record: Mapping[str, Any], query_time: str) -> str:
    candidate = _text(record.get("date")) or query_time[:10]
    try:
        return date.fromisoformat(candidate[:10]).isoformat()
    except ValueError:
        return ""


def _utc_now_iso() -> str:
    """Return one lexicographically sortable UTC timestamp for Mongo filters."""

    return datetime.now(timezone.utc).isoformat()


def _utc_after_seconds_iso(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _text(value: Any) -> str:
    return str(value or "").strip()


def _valid_collection_name(value: str) -> bool:
    name = _text(value)
    if not name or len(name) > 120 or name.startswith("system."):
        return False
    return all(character.isalnum() or character in {"_", "-", "."} for character in name)


def collection_name_conflicts(
    collection: str,
    protected_collections: Iterable[str],
) -> bool:
    """Return whether an archive collection aliases a protected collection.

    The check intentionally lives in this standalone module as a second
    boundary.  The Portal also validates its known settings/schedule/metadata
    collection names before opening the archive, but callers outside FastAPI
    cannot accidentally bypass the collision guard.
    """

    candidate = _text(collection)
    if not candidate:
        return False
    return candidate in {
        protected
        for value in protected_collections
        if (protected := _text(value))
    }


# Bounded Phoenix cleanup shared by the CLI and Flask

LOCK_ID = "__portal_phoenix_cleanup_lock__"
MAX_RECORDS = 30
TIME_BUDGET = 45
REQUEST_TIMEOUT = 8
LEASE_SECONDS = 300
COOLDOWN_SECONDS = 300
_gate = threading.Lock()
_next_launch = 0.0

TRACE_QUERY = """query($project: ID!, $trace: ID!) {
 node(id: $project) { ... on Project { id trace(traceId: $trace) {
 id traceId startTime endTime project { id }
 } } }
}"""
DELETE_QUERY = """mutation($ids: [ID!]!) { deleteTraces(traceIds: $ids) { __typename } }"""


def utcnow():
    return datetime.now(timezone.utc)


def parse_time(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result


def cutoff_for(now):
    # Today + yesterday + the preceding day, not a rolling 72-hour window.
    return datetime.combine(now.astimezone(KST).date() - timedelta(days=2), time.min, KST)


def archive_confirmed(row, projects, cutoff):
    """Validate an individual archive row, including standalone imports."""
    if not row:
        return False
    try:
        occurred = parse_time(row["query_time"])
        fetched = parse_time(row["refresh_started_at"])
        archived = parse_time(row["archived_at"])
        return bool(
            row.get("_id") and row.get("record_type") == "usage_history_record"
            and row.get("source_project") in projects
            and re.fullmatch(r"[0-9a-fA-F]{32}", row.get("trace_id", ""))
            and int(row["trace_id"], 16) != 0
            and row.get("archive_refresh_id")
            and occurred.astimezone(KST).date().isoformat() == row["usage_date"]
            and occurred < cutoff
            and occurred <= fetched <= archived
        )
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


def trace_confirmed(trace, row, cutoff):
    try:
        start, end = parse_time(trace["startTime"]), parse_time(trace["endTime"])
        return bool(isinstance(trace["id"], str) and trace["id"].strip()
                    and trace["traceId"] == row["trace_id"]
                    and start <= parse_time(row["query_time"]) <= end < cutoff
                    and end <= parse_time(row["refresh_started_at"]))
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


class PhoenixClient:
    def __init__(self, config):
        self.config = config
        self.session = requests.Session()
        self.session.headers["Authorization"] = authorization_header(config.api_key)
        self.projects = {}

    def query(self, query, variables=None):
        response = self.session.post(graphql_url(self.config.endpoint),
            json={"query": query, "variables": variables or {}}, timeout=REQUEST_TIMEOUT,
            allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Phoenix HTTP {response.status_code}")
        body = response.json()
        if not isinstance(body, dict) or body.get("errors") or not isinstance(body.get("data"), dict):
            raise RuntimeError("Phoenix GraphQL unsupported or denied")
        return body["data"]

    def check_support(self):
        data = self.query("{ __schema { mutationType { fields { name args { name } } } } }")
        fields = (data["__schema"].get("mutationType") or {}).get("fields", [])
        if not any(f["name"] == "deleteTraces" and any(a["name"] == "traceIds" for a in f["args"]) for f in fields):
            raise RuntimeError("Phoenix deletion unsupported")

    def trace(self, project, trace_id):
        if project not in self.projects:
            self.projects[project] = resolve_project_id(project, endpoint=self.config.endpoint,
                api_key=self.config.api_key, timeout_seconds=REQUEST_TIMEOUT, http_session=self.session)
        project_id = self.projects[project]
        node = self.query(TRACE_QUERY, {"project": project_id, "trace": trace_id}).get("node")
        if not isinstance(node, dict) or node.get("id") != project_id or "trace" not in node:
            raise RuntimeError("Project-scoped trace lookup failed")
        trace = node["trace"]
        if trace is None:
            return None
        trace_project = trace.get("project") if isinstance(trace, dict) else None
        if not isinstance(trace_project, dict) or trace_project.get("id") != project_id:
            raise RuntimeError("Phoenix trace project verification failed")
        return trace

    def delete(self, relay_id):
        if not isinstance(self.query(DELETE_QUERY, {"ids": [relay_id]}).get("deleteTraces"), dict):
            raise RuntimeError("Unconfirmed delete response")

    def close(self):
        self.session.close()


def process_batch(collection, phoenix, projects, *, now=utcnow, clock=monotonic):
    """May update cleanup bookkeeping, never remove/replace archive data."""
    from pymongo import ReturnDocument
    from pymongo.errors import DuplicateKeyError
    owner, started = str(uuid4()), clock()
    current = now()
    cutoff = cutoff_for(current)
    summary = {"deleted": 0, "missing": 0, "skipped": 0, "uncertain": 0}
    try:
        lease = collection.find_one_and_update(
            {"_id": LOCK_ID, "lease_until": {"$lte": current}},
            {"$set": {"owner": owner, "lease_until": current + timedelta(seconds=LEASE_SECONDS),
                       "record_type": "phoenix_cleanup_control", "started_at": current}},
            upsert=True, return_document=ReturnDocument.AFTER)
    except DuplicateKeyError:
        return {"busy": True}
    if not lease or lease.get("owner") != owner:
        return {"busy": True}

    def owns_lease():
        # Leave enough room for the delete and verification requests before expiry.
        return collection.find_one({"_id": LOCK_ID, "owner": owner,
            "lease_until": {"$gt": now() + timedelta(seconds=2 * REQUEST_TIMEOUT + 5)}})

    def record_status(row, status):
        # Keep the deletion intent independently of usage-row bookkeeping.
        collection.update_one({"_id": "__phoenix_cleanup_state__:" + str(row["_id"])},
            {"$set": {"record_type": "phoenix_cleanup_control", "status": status,
                      "checked_at": now()}}, upsert=True)
        identity = {key: row[key] for key in (
            "_id", "record_type", "source_project", "trace_id", "usage_date", "query_time",
            "archive_refresh_id", "refresh_started_at", "archived_at",
        )}
        result = collection.update_one(identity,
            {"$set": {"phoenix_cleanup_status": status, "phoenix_cleanup_checked_at": now()}})
        if result.matched_count != 1:
            raise RuntimeError("Archive changed during cleanup")

    try:
        phoenix.check_support()
        candidates = collection.find({"record_type": "usage_history_record",
            "source_project": {"$in": list(projects)}, "usage_date": {"$lt": cutoff.date().isoformat()},
            "phoenix_cleanup_status": {"$nin": ["deleted", "missing", "uncertain", "requested"]},
            "$or": [{"phoenix_cleanup_checked_at": {"$exists": False}},
                     {"phoenix_cleanup_checked_at": {"$lt": current - timedelta(minutes=15)}}]},
            {"_id": 1}).limit(MAX_RECORDS)
        for candidate in candidates:
            if clock() - started >= TIME_BUDGET or not owns_lease():
                break
            row = collection.find_one({"_id": candidate["_id"]})
            previous = collection.find_one({"_id": "__phoenix_cleanup_state__:" + str(candidate["_id"])})
            if previous and previous.get("status") in ("deleted", "missing", "uncertain", "requested"):
                collection.update_one({"_id": candidate["_id"]}, {"$set": {
                    "phoenix_cleanup_status": previous["status"], "phoenix_cleanup_checked_at": now()}})
                continue
            if not archive_confirmed(row, projects, cutoff):
                summary["skipped"] += 1
                # Incomplete rows are never deleted; avoid blocking later candidates.
                collection.update_one({"_id": candidate["_id"]},
                    {"$set": {"phoenix_cleanup_checked_at": now()}})
                continue
            trace = phoenix.trace(row["source_project"], row["trace_id"])
            if trace is None:
                record_status(row, "missing")
                summary["missing"] += 1
                continue
            if not trace_confirmed(trace, row, cutoff):
                record_status(row, "skipped")
                summary["skipped"] += 1
                continue
            # Check both Phoenix and the durable archive again before deletion.
            latest = phoenix.trace(row["source_project"], row["trace_id"])
            if latest != trace or not trace_confirmed(latest, row, cutoff):
                record_status(row, "skipped")
                summary["skipped"] += 1
                continue
            latest_row = collection.find_one({"_id": row["_id"]})
            if latest_row != row or not archive_confirmed(latest_row, projects, cutoff):
                raise RuntimeError("Archive changed before deletion")
            if clock() - started >= TIME_BUDGET or not owns_lease():
                break
            record_status(row, "requested")  # crash/timeout: never blindly retry
            try:
                phoenix.delete(trace["id"])
                if phoenix.trace(row["source_project"], row["trace_id"]) is not None:
                    raise RuntimeError("Trace still present after deletion")
                record_status(row, "deleted")
                summary["deleted"] += 1
            except Exception:
                record_status(row, "uncertain")
                summary["uncertain"] += 1
                raise
        return summary
    finally:
        collection.update_one({"_id": LOCK_ID, "owner": owner}, {"$set": {
            "lease_until": now() + timedelta(seconds=COOLDOWN_SECONDS),
            "finished_at": now(), "summary": summary}})


def cleanup_enabled() -> bool:
    return get_setting("PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED", "true").lower() == "true"


def run_cleanup_batch(phoenix_config, archive_config):
    """Run the shared, bounded Phoenix cleanup batch in the current thread."""
    from pymongo import MongoClient, ReadPreference
    from pymongo.read_concern import ReadConcern
    from pymongo.write_concern import WriteConcern

    with MongoClient(archive_config.uri, serverSelectionTimeoutMS=5000,
                     connectTimeoutMS=5000, socketTimeoutMS=10000, tz_aware=True) as client:
        # Confirm archive data on the primary after majority commit. Persist
        # leases and delete intents with the same durability across failover.
        collection = client[archive_config.database].get_collection(
            archive_config.collection, read_preference=ReadPreference.PRIMARY,
            read_concern=ReadConcern("majority"), write_concern=WriteConcern(w="majority", wtimeout=8000),
        )
        phoenix = PhoenixClient(phoenix_config)
        try:
            return process_batch(collection, phoenix, phoenix_config.projects)
        finally:
            phoenix.close()


def _background(phoenix_config, archive_config):
    global _next_launch
    try:
        result = run_cleanup_batch(phoenix_config, archive_config)
        logger.info("Phoenix archived-trace cleanup: %s", result)
    except Exception as exc:
        logger.warning("Phoenix archived-trace cleanup stopped (%s); archive retained", type(exc).__name__)
    finally:
        _next_launch = monotonic() + COOLDOWN_SECONDS
        _gate.release()


def schedule_cleanup(phoenix_config, archive_config):
    """No network or DB work on the request thread. No queue can accumulate."""
    if not cleanup_enabled():
        return False
    if not phoenix_config.is_configured or not archive_config.is_configured:
        return False
    if monotonic() < _next_launch or not _gate.acquire(blocking=False):
        return False
    try:
        threading.Thread(target=_background, args=(phoenix_config, archive_config),
                         name="phoenix-archive-cleanup", daemon=True).start()
    except Exception:
        _gate.release()
        raise
    return True


# One-shot command-line entry point

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phoenix 질문 이력을 조회해 MongoDB에 신규 저장합니다.")
    parser.add_argument("--days", type=int, help="오늘을 포함한 한국시간 기준 조회 일수 (1~365).")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Phoenix만 조회해 건수를 표시합니다.")
    modes.add_argument("--execute-cleanup", action="store_true", help="저장 성공 후 보관된 오래된 trace를 한 배치 삭제합니다.")
    args = parser.parse_args(argv)
    if args.days is not None and not 1 <= args.days <= 365:
        parser.error("--days는 1~365여야 합니다.")

    stage = "설정 확인"
    try:
        days = args.days if args.days is not None else _usage_history_window_days()
        started_at = datetime.now(timezone.utc)
        start_day, end_day = recent_kst_date_range(days, now=started_at)
        phoenix_config = PhoenixUsageConfig.from_env()
        if not phoenix_config.is_configured:
            missing = ", ".join(phoenix_config.configuration_errors)
            print(f"Phoenix 설정을 확인해 주세요 ({missing}).", file=sys.stderr)
            return 1

        archive_config = None
        if not args.dry_run:
            archive_config = _usage_history_archive_config_from_env()
            archive_errors = _usage_history_archive_configuration_errors(archive_config)
            if archive_errors:
                print(f"MongoDB 보관 설정을 확인해 주세요 ({', '.join(archive_errors)}).", file=sys.stderr)
                return 1

        stage = "Phoenix 조회"
        records = fetch_recent_usage(phoenix_config, days=days, today=end_day)
        print(f"조회 완료 (KST {start_day} ~ {end_day}, 프로젝트 {len(phoenix_config.projects)}개, 이력 {len(records)}건)")
        if archive_config is None:
            return 0

        stage = "MongoDB 저장"
        archive = MongoUsageHistoryArchive(
            archive_config, protected_collections=_usage_history_archive_protected_collection_names(),
        )
        try:
            result = archive.refresh(
                records, start_day=start_day, end_day=end_day, source_projects=phoenix_config.projects,
                refresh_started_at=started_at.isoformat(),
            )
        finally:
            archive.close()
        print(f"MongoDB 신규 저장 {result.upserted_count}건", flush=True)

        if args.execute_cleanup:
            stage = "Phoenix 정리"
            if not cleanup_enabled():
                print("PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED 설정에 따라 Phoenix 정리를 건너뛰었습니다.")
                return 0
            summary = run_cleanup_batch(phoenix_config, archive_config)
            if summary.get("busy"):
                print("다른 Phoenix 정리가 실행 중이거나 다음 정리 대기 시간입니다.", file=sys.stderr)
                return 1
            print(
                f"Phoenix 정리 완료 (삭제 확인 {summary['deleted']}건, 이미 없음 {summary['missing']}건, "
                f"조건 미충족 {summary['skipped']}건, 결과 불명 {summary['uncertain']}건)"
            )
    except Exception as exc:
        # Driver errors can contain configuration values and question payloads.
        print(f"{stage} 실패 ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
