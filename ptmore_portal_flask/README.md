# PTMORE PKG Agent Portal (Flask)

기존 `ptmore_portal`의 화면, MongoDB 저장, Phoenix 사용 이력, 메타데이터 API, 스케줄 API를 유지하면서 HTTP 서버와 로그인 세션만 Flask로 바꾼 폴더입니다.

`PTMORE_PORTAL_FLASK_AUTH_MODE="mock"`은 이제 고정 사용자가 아닌 브라우저 `LASTUSER` 쿠키의 7자리 사번을 사용합니다. 이름은 MongoDB가 아닌 H-API 응답에서 가져옵니다. `sso` 모드는 기존 SSO 세션을 그대로 사용합니다.

비공개 `portal_runtime_config.py` 또는 HCP Secret에 `PTMORE_EMPLOYEE_HAPI_URL`, `PTMORE_EMPLOYEE_HAPI_TOKEN`, `PTMORE_EMPLOYEE_HAPI_NAME_FIELD`를 추가하세요. Worker와 같은 설정 이름을 사용하지만 별도 배포이므로 Portal에도 입력해야 합니다. 이름 컬럼 기본값은 `EMP_NM`, 사번 컬럼은 `EMPNO`입니다. 조회는 `{"bindParams":["사번"]}` 형식이며 메일 주소는 Portal 세션에 저장하지 않습니다.

쿠키가 없거나 형식이 잘못되면 `0000000 / 아무개`로 표시하고 변경 작업은 차단합니다. 정상 사번의 이름 조회가 실패하면 이름은 빈 값입니다. 성공한 이름은 5분, 빈 이름은 30초간 세션에 캐시하며 스케줄 등록·수정 시 다시 조회합니다. 쿠키가 변경되거나 사라지면 이전 사용자 세션을 재사용하지 않습니다. 사진 URL도 현재 사번으로 변경합니다.

**보안 주의:** LASTUSER는 서명 검증 없는 사용자 변경 가능 쿠키입니다. H-API 이름 조회는 인증이 아니며 다른 사번의 사용을 막지 못합니다. mock은 신뢰된 테스트 환경에서만 사용하고 운영 인증에는 SSO를 사용하세요. mock이라는 이유로 기본 관리자 권한을 자동 부여하지 않으며 명시적인 설정 및 MongoDB 관리자 명단만 사용합니다. 사내 쿠키가 Portal 호스트의 Domain/Path 범위에 있어야 브라우저가 전달합니다. localhost에는 사내 쿠키가 자동 전달되지 않습니다.

## 로컬 실행

PowerShell에서 아래 순서로 실행합니다.

```powershell
cd C:\Users\qkekt\Desktop\metadata_driven_v5\ptmore_portal_flask
C:\Python313\python.exe -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

주신 HCP WebApp 기본 구조처럼 `index.py`가 `web_main.py`의 Flask 객체를 불러 실행합니다. `web_main.py`에는 별도 실행 코드나 포트 설정을 두지 않습니다.

운영 WebApp은 로컬 `.env`를 읽지 않습니다. HCP Secret/프로세스 환경변수가 있으면 우선 사용하고, 없는 값은 배포 폴더의 `portal_runtime_config.py` Python 변수에서 읽습니다.

개발 PC에서 동일한 구조로 화면을 확인할 때도 `index.py`를 실행합니다.

```powershell
.\.venv\Scripts\python.exe index.py
```

`portal_core.py`는 기존 Portal의 MongoDB·Phoenix·메타데이터 업무 규칙을 그대로 재사용하는 호환 모듈입니다. HTTP 서버는 `web_main.py`의 Flask이며, 이 폴더에는 Uvicorn 실행 코드를 두지 않았습니다.

이 Flask 버전은 사용자 이름을 MongoDB에서 다시 찾지 않습니다. 로그인에서 확보한 `session['emp_no']`, `session['emp_name']`만 권한·소유자·화면 표시의 기준으로 사용합니다.

## Python 설정 파일

운영 환경이 Git 기반이 아니거나 HCP Secret 설정을 사용할 수 없을 때는 아래처럼 배포 폴더에서만 설정 파일을 만듭니다.

```powershell
Copy-Item portal_runtime_config.example.py portal_runtime_config.py
```

그 뒤 [portal_runtime_config.example.py](portal_runtime_config.example.py)의 예시를 참고해 `portal_runtime_config.py`를 수정합니다. 예를 들어 목록/JSON 값도 Python 문법 그대로 입력할 수 있습니다.

```python
PTMORE_PORTAL_FLASK_AUTH_MODE = "sso"
MONGODB_URI = "mongodb://계정:비밀번호@호스트:27017/?authSource=admin"
PTMORE_PHOENIX_PROJECTS_JSON = ["Phoenix 프로젝트명 1", "Phoenix 프로젝트명 2"]
```

설정 우선순위는 다음과 같습니다.

1. HCP Secret 또는 프로세스 환경변수의 비어 있지 않은 값
2. `portal_runtime_config.py`의 같은 이름 Python 변수
3. 코드의 안전한 기본값

`portal_runtime_config.py`는 `.gitignore`에 등록되어 있어 개발 저장소에 커밋되지 않습니다. 운영 서버에서는 Git을 쓰지 않더라도 이 파일을 `web_main.py`와 같은 폴더에 두고 직접 수정하면 됩니다. 값을 바꾼 뒤에는 WebApp을 재시작해야 합니다.

이 Flask 버전은 `.env`와 `.env.example`을 사용하지 않습니다. 설정 목록과 예시는 `portal_runtime_config.example.py` 한 파일에서 확인합니다.

## 운영 SSO 전환

운영 HCP 환경에 `hcputil.auth.sso`가 설치된 뒤 `portal_runtime_config.py`에서는 아래처럼 **Python 문법으로** 설정합니다.

```python
PTMORE_PORTAL_FLASK_AUTH_MODE = "sso"
```

HCP Secret 화면에 입력하는 경우에만 `KEY=value` 형식을 사용합니다.

Flask 세션 키는 서버가 시작될 때 `os.urandom()`으로 생성합니다. 따라서 WebApp을 재시작하면 기존 로그인 세션은 다시 로그인해야 합니다.

`/login`은 제공받은 Flask 패턴대로 `SSO(request)`로 사번과 이름을 읽어 `session['emp_no']`, `session['emp_name']`에 저장합니다. Portal 권한과 스케줄 소유자 판단은 이 서버 세션 값만 사용합니다.

## 실행 진입점

주신 기본 Flask 코드와 동일하게 실행 구조는 아래와 같습니다.

```python
# index.py
from web_main import app as application

if __name__ == "__main__":
    application.run(debug=True, host="0.0.0.0")
```

실제 Flask 앱과 모든 Route는 `web_main.py`의 `app = Flask(__name__)`에 있습니다.

## 설정

기존 Portal과 같은 MongoDB·Phoenix·메타데이터 API 설정 예시는 `portal_runtime_config.example.py`에 있습니다. 실제 비밀번호·API 키는 HCP Secret 또는 Git에서 제외된 `portal_runtime_config.py`에만 넣습니다.

메타데이터 등록 API는 유형별 Flow 주소 세 개와 API 키 헤더 이름·키만 설정합니다.

```python
PTMORE_METADATA_API_AUTH_HEADER = "X-Gaia-Auth-Key"
PTMORE_METADATA_API_AUTH_KEY = "발급받은-API-키"
PTMORE_METADATA_TABLE_CATALOG_API_URL = "https://.../table-catalog"
PTMORE_METADATA_MAIN_FLOW_FILTER_API_URL = "https://.../main-flow-filter"
PTMORE_METADATA_DOMAIN_API_URL = "https://.../domain"
```

각 Flow의 노드 이름은 Portal 내부의 고정 매핑을 사용하므로 별도 설정하지 않습니다.

메타데이터 목록 화면에서 MongoDB에 이미 저장된 등록 결과를 읽기 전용으로 표시할 때만 아래 두 설정을 사용합니다.

```python
PTMORE_METADATA_LIVE_READ_MODE = "configured"
PTMORE_METADATA_LIVE_COLLECTION_MAP_JSON = {
    "domain": "agent_v4_test_domain_items",
    "table_catalog": "agent_v4_test_table_catalog_items",
    "main_flow_filters": "agent_v4_test_main_flow_filters",
}
```

이 설정은 Portal의 목록 표시 전용입니다. Portal은 Flow API 호출에 MongoDB URI·데이터베이스·컬렉션 등의 설정을 보내지 않으며, Flow의 MongoDB 연결 설정을 덮어쓰지 않습니다.

## Phoenix 삭제 후 사용 이력 보존

사용 이력 갱신은 프로젝트·trace ID 기준으로 아직 없는 MongoDB 행만 추가합니다.
이미 보관된 행은 재조회 또는 전체 새로고침 후에도 그대로 유지합니다.
완료 표시 문서의 `archive_mode=merge`는 이전 갱신분도 화면·내보내기에 포함함을 뜻합니다.

배포용 `portal_runtime_config.py`에 조회 기간과 대상 span 이름을 지정하세요.

```python
# 오늘을 포함한 한국 시간 기준 조회·집계 일수입니다. 1~365일, 기본 21일.
PTMORE_USAGE_HISTORY_WINDOW_DAYS = 21
# 정확히 일치하는 span 이름의 목록입니다.
PTMORE_PHOENIX_SPAN_NAMES_JSON = ["GaiA Input (ChatInput-bNpak)"]
```

일반 갱신은 오늘과 하루가 끝난 뒤의 조회가 아직 확인되지 않은 날짜를 조회합니다.
관리자 전체 새로고침은 설정한 기간 전체를 다시 조회합니다.
사용량 추이 그래프의 월·주·일 범위는 각각 3개월·4주·14일이며 MongoDB 보관 이력을 사용합니다.
대상 span 이름을 바꾼 뒤 이미 갱신한 날짜까지 다시 조회하려면 관리자 전체 새로고침을 사용하세요.

Phoenix 정리 전에 이 수정본을 모든 Portal 프로세스에 배포하고 재시작하세요.
별도 집계 도구는 수정된 `usage_analytics/aggregate_usage.py`를 함께 사용하세요.
구버전 Portal이 같이 실행되면 기존 삭제 로직이 남으므로 안전하지 않습니다.
이미 MongoDB에서 삭제된 데이터는 이 변경만으로 복구되지 않습니다.

### MongoDB 보관 확인 후 Phoenix 자동 정리

Flask의 정상 사용 이력 갱신(일반/전체 새로고침)이 MongoDB 저장까지 성공하면
백그라운드 스레드로 정리를 요청합니다. MongoDB primary에서 majority로 읽어
정확한 프로젝트·trace ID의 보관 문서를 확인합니다. 별도 가져오기 도구에서 보관한
이력도 같은 조건을 충족하면 정리할 수 있습니다. 한국 시간 오늘 포함 최근 3개 날짜는 보존합니다.
별도 도구에서도 Portal과 동일한 프로젝트 이름 또는 Relay ID 표기를 사용해야 같은 이력으로 인식합니다.
최근 구간까지 이어진 trace 및 마지막 MongoDB 조회 이후 끝난 trace는 건너뜁니다.
MongoDB에 없는 trace는 삭제하지 않습니다. 저장된 질문 이력은 지우지 않습니다.

기존 Phoenix 주소/키와 MongoDB 설정을 재사용합니다. Python 설정의
`PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED = False`로 정리를 중지할 수 있습니다
(기본 True). Phoenix 키에는 trace 삭제 권한이 필요하며 미지원 API/권한 오류는
정리만 중단하고 로그를 남깁니다. UI 요청은 삭제 완료를 기다리지 않습니다.

한 번에 최대 30개, 약 45초 작업 예산(진행 중 요청 시간은 추가 가능), 최소
5분 간격으로 처리합니다. 프로세스 내 잠금과 MongoDB lease로 중복을 방지합니다.
별도 상주 서버/타이머는 없으며 다음 성공적인 웹 갱신 때 남은 대상을 처리합니다.
백그라운드 스레드는 웹 프로세스 종료 시 중단되므로 완료가 보장되는 배치 서버는 아닙니다.

아카이브 컬렉션의 `__portal_phoenix_cleanup_lock__` 문서에는 최근 실행 요약이,
`__phoenix_cleanup_state__:` 문서에는 trace별 처리 상태가 남습니다. 이 제어 문서는
사용량 집계에서 제외됩니다. `requested`/`uncertain`은 결과 불명 상태라 자동 삭제를
재시도하지 않습니다. 운영자가 Phoenix와 로그를 확인한 뒤 수동 조치해야 합니다.

Flask의 이력 조회·보관·정리 로직은 `sync_phoenix_usage.py`에서 함께 관리합니다.
배포용 설정에 위 두 값을 반영한 뒤 모든 Flask 프로세스를 재시작하세요. 전체 span/답변은 MongoDB에
백업되지 않으므로 Phoenix 삭제 시 소실됩니다. 파일 용량 회수는 별도 DB 유지보수입니다.

### 웹 서버 없이 사용 이력 동기화

`sync_phoenix_usage.py`와 `portal_runtime_config.py` 두 파일을 같은 폴더에 두고
`python -m pip install requests pymongo`로 패키지를 설치하면 어디서든 직접 실행할 수
있습니다. 실행 예시와 Phoenix 정리 설정은 파일 상단 주석에도 있습니다.

```bash
python sync_phoenix_usage.py
python sync_phoenix_usage.py --dry-run
python sync_phoenix_usage.py --days 7
python sync_phoenix_usage.py --execute-cleanup
```

기본 명령은 기존 MongoDB에 신규 이력만 저장합니다. `--execute-cleanup`을 주고
`PTMORE_PHOENIX_ARCHIVE_CLEANUP_ENABLED`가 켜져 있으면 저장 완료 후 Phoenix 정리를
한 배치 실행합니다. 정리는 웹과 같은 보존 기준, 동시 실행 잠금, 배치 한도를 사용합니다.

### MongoDB 보관 이력과 Phoenix 장애

장기 보관 모드에서는 대시보드가 MongoDB 데이터를 먼저 보여주고 Phoenix 갱신을 시도합니다.
Phoenix 연결 오류가 발생하면 기존 이력을 표시하고 갱신 오류를 안내합니다. MongoDB 보관
이력도 조회할 수 없으면 사용 이력 API가 오류를 반환합니다.
