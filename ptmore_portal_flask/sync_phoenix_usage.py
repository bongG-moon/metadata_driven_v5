"""Run Phoenix usage archival directly from the Flask deployment directory."""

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

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from phoenix_archive_cleanup import cleanup_enabled, run_cleanup_batch
from phoenix_usage import PhoenixUsageConfig, fetch_recent_usage, recent_kst_date_range
from portal_core import (
    _usage_history_archive_config_from_env,
    _usage_history_archive_configuration_errors,
    _usage_history_archive_protected_collection_names,
    _usage_history_window_days,
)
from usage_history_archive import MongoUsageHistoryArchive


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
