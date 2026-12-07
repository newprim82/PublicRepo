# 📅 WorkLens 주차별 개발 & 버전 업 히스토리

> 본 문서는 프로젝트 시작일(`2026-08-31`)부터 현재까지의 **주차별(월~일 ISO 주차 기준) 수행 작업과 버전 업 변천사**를 기록합니다.  
> - **1~11주차(`ARCHIVE-WEEKLY`)**: 대화 이력 및 Git 커밋 통합 정제 아카이브 (고정 보존)  
> - **11주차 후반 이후(`AUTO-WEEKLY`)**: GitHub Actions(`.github/workflows/update_weekly_history.yml`) 및 `update_weekly_history.py`가 `main` 커밋과 `APP_VERSION`/`DEPLOY_BUILD_ID` 변화를 감지하여 자동 누적합니다.

---

## 🚀 버전 업 진화 한눈에 보기

| 단계 | 기간 | 버전 체계 | 핵심 전환점 |
| :--- | :--- | :--- | :--- |
| **1단계** | `2026-08-31 ~ 09-04` | `Initial Release` (단일 앱) | 카톡 10분 자동수집, Supabase 연동, 실시간 관제, 캘린더, Summary, AI 브리핑, 주간 메일 발송 |
| **2단계** | `2026-09-07 ~ 09-16` | `v2.0.4` → `v2.2.14` | 12개 뷰/공통 모듈 분리, MS Outlook/Teams 일정 통합, 다일 작업 9h 분할, 지능형 작업 매칭 |
| **3단계** | `2026-09-29 ~ 10-01` | `v2.2.15` → `v2.3.0` | 3단 실시간 관제판, 비용산정·공수보정 시스템, 야간(22~06시)·휴일 1.5x 가산, MoM 추이 |
| **4단계** | `2026-10-07 ~ 10-08` | `v2.3.1` → `v2.6.3` | 분 단위 라이브 타이머, MoM 엑셀(나눔고딕 차트), 호버 플라이아웃 메뉴, 10대 유형/8대 기술 태깅 엔진 |
| **5단계** | `2026-10-13 ~ 12-07` | `v2.6.3` + `DEPLOY_BUILD_ID` | 보안 10종 패치, **WorkLens** 리브랜딩, Supabase 영구 인증, Py3.11 Actions 복구, 월~일 7일 근로기준 통일, 모달 고대비 패치 |

---

<!-- ARCHIVE-WEEKLY-START -->
## 1주차 (`2026-W36`: 2026-08-31 ~ 09-04) — 대시보드 탄생 & 핵심 파이프라인 구축

- **규모 / 버전**: 대화 487회, 커밋 300건 / `Initial Release` (`5e9ec1c`)
- **수행 작업**:
  - **08-31 (초기 설계 및 파싱)**: 카카오톡 `[기술본부] 업무공유방` 파서 설계(복수 작업자 시간 분할, `1day = 9h` 환산), Supabase/SQLite 스키마 및 월별·사용자별 집계 차트 초안 구현.
  - **09-01 (클라우드 배포 및 수집 자동화)**: Streamlit Cloud 최초 배포(`5e9ec1c`), 10분 주기 카톡 백그라운드 자동 수집기 및 `setup_and_run.bat`/`update_and_run.bat` 작성, 과중 근무 배너·보상휴가 팝업 연동.
  - **09-02 (핵심 화면 및 운영 안정화)**: Windows OS 절전 방지(`SetThreadExecutionState`) 및 Keep-Alive 핑 엔진, 동적 팀 생성(`기술본부`), 실시간 관제 현황판·작업 캘린더·스마트 검색·Executive Summary 탭 구축.
  - **09-03 (엔터프라이즈 테마 및 자동 메일)**: Cisco ACI 테마·Pretendard 폰트·NTP(`time.bora.net`) 시계 적용, 직급별 배지(`수석~사원`), 야간/주말 가산 규칙, `admin` 로그인, 매주 월요일 08:00 주간 요약 메일(GitHub Actions) 연동.
  - **09-04 (AI 브리핑 & 정교화)**: Gemini Flash 기반 정량 팩트 심층 브리핑(토큰 절약 모드), 3개월 비교 시계열·파레토 80/20 분석, 의미론적 중복 제거, `[교육]` 주 40/52h 제외 규칙, 5열 팀별 실시간 칸반 적용.

## 2주차 (`2026-W37`: 2026-09-07 ~ 09-08) — 아키텍처 모듈화 & MS 아웃룩 통합

- **규모 / 버전**: 대화 154회, 커밋 108건 / **`v2.0.4` → `v2.2.13`**
- **버전 업 이력**:
  - `v2.0.4` (`2b2d731`, 09-07): 캐시 자동 무효화용 `APP_VERSION` 최초 도입 및 휴가 카드 그리드 통일.
  - `v2.0.5 ~ v2.1.2` (09-07): 아웃룩 고객사명/작업내용 분리 파싱, 카톡+아웃룩+연차 전면 통합, 미래 일정 통계 제외.
  - `v2.1.9 ~ v2.2.13` (`386c6a8`, 09-08): 다일 일정 `9.0h/일 (1/N일차)` 분할(`81h` 중복 버그 제거), NTP `KST` 시간 표준 단일화, 완료(`COMPLETED`) 상태 `PENDING` 역행 방지.
- **수행 작업**:
  - 단일 `app.py`를 12개 뷰와 공통/서비스 모듈로 전면 분리(`b337f1b`) 및 `@st.fragment` 부분 갱신으로 화면 깜빡임 제거.
  - MS Teams / Outlook 캘린더 COM 수집기 및 즉시 수집 배치 파일(`collect_outlook_now.bat`) 연동.
  - 메일 발송 이력 DB 기록, 오타/구어체 완료 보고(`완려`, `완뇨`) 지원, 멀티 시트 엑셀 리포트 출력 추가.

## 3주차 (`2026-W38`: 2026-09-14 ~ 09-18) — 지능형 작업 매칭 & 모노레포 구조화

- **규모 / 버전**: 대화 16회, 커밋 11건 / **`v2.2.14`**
- **버전 업 이력**:
  - `v2.2.14` (`8bf5757`, 09-14): 아웃룩 일정과 카톡 작업 로그 간 동일 업무 지능형 매칭 적용.
  - *(참고)* 09-15 모바일 강제 라이트모드(`v2.2.15~v2.2.16` 임시 태그) 적용 후 텍스트 시인성 문제로 `v2.2.14` 롤백(`1cd206c`).
- **수행 작업**:
  - 저장소 구조를 `worktime_dashboard/` 하위 디렉토리로 정돈하고 루트 프록시 실행 호환성 확보.
  - Summary 화면 3대 버튼(엑셀 리포트, 메일 발송, AI 재분석) 규격 및 수평선 통일(`f6e8d03`).
  - 에이전트 스킬(`task-observer`, `claude-mem`, `claude-code-setup`) 점검 및 적용.

## 4주차 (`2026-W40`: 2026-09-29 ~ 10-01) — 3단 관제판 & 비용산정 시스템 구축

- **규모 / 버전**: 대화 80회, 커밋 61건 / **`v2.2.15` → `v2.3.0`**
- **버전 업 이력**:
  - `v2.2.15 ~ v2.2.17` (09-29): 예정 일정 포함 3단 실시간 관제판 및 18:00 연차 자동 전환 규칙.
  - `v2.2.18 ~ v2.2.32` (10-01): 비용산정·공수 직접 보정 메뉴 분리 및 Supabase 비용 테이블 연동.
  - `v2.3.0` (`a4c9500`, 10-01): 야간·휴일 1.5x 할증, 감사 이력 타임라인, 전월 대비(MoM) 추이 분석 탑재.
- **수행 작업**:
  - 아웃룩에서 삭제된 일정을 DB에서도 자동 동기화 삭제(`56de50b`).
  - 근로기준법 기준 야간(`22:00 ~ 06:00`) 및 공휴일/임시공휴일 관리·1.5x 할증 적용.
  - 수신자 권한에 따른 비용 포함/제외 메일 분리 발송 및 로그인 화면 `PBKDF2` 단방향 암호화 안내 명시(`f1b0105`).

## 5주차 (`2026-W41`: 2026-10-07 ~ 10-08) — 라이브 타이머·MoM 엑셀·태깅 엔진

- **규모 / 버전**: 대화 109회, 커밋 65건 / **`v2.3.1` → `v2.6.3`**
- **버전 업 이력**:
  - `v2.3.1 ~ v2.4.6` (10-07): 휴가 Policy B(종료 즉시 완료 이동), 초 단위 깜빡임 제거(분 단위 단일 JS 타이머), 고해상도 차트+나눔고딕 폰트 내장 MoM 엑셀(.xlsx).
  - `v2.5.0 ~ v2.5.7` (10-07~08): 사이드바 0.25초 호버 플라이아웃 서브메뉴, 필터 고속 캐싱(`get_cached_filtered_data`), 로그인 버튼 하단 고정.
  - `v2.6.0 ~ v2.6.3` (`3093663`, 10-08): 8대 기술 장비군 & 10대 작업유형 자동 분류 태깅 엔진 및 교차 집계표 상시 노출. *(이후 `APP_VERSION`은 `v2.6.3` 고정)*
- **수행 작업**:
  - 테이블 행 클릭 후 모달 재오픈이 막히던 버그를 동적 키 버저닝으로 해결(`aaa7770`).
  - *(부수 작업)* Docker 기반 안드로이드 설치 가이드 지원(10-08).

## 6주차 (`2026-W42`: 2026-10-12 ~ 10-17) — 보안·안정성 대수술 & `DEPLOY_BUILD_ID` 체계 전환

- **규모 / 버전**: 대화 75회, 커밋 40건 / `v2.6.3` + **`DEPLOY_BUILD_ID` 최초 도입** (`a96b246`)
- **수행 작업**:
  - 주간 자동 메일 수신자 클라우드 영구 동기화 및 아웃룩 수집 분리·캘린더 필터 연동.
  - 메뉴명 `'비용산정'` 변경, 금고 초기화 권한을 `super admin` 전용으로 격리(`1cdbafb`), 테스트 DB 오염 격리.
  - 보안·런타임 결함 10종 종합 패치(자격증명 보호, 수집기 플래핑·소켓 누수 수정, URL 세션 노출 차단) 및 아웃룩 단독 작업의 주말/야간 할증 태그 보장(`1942cb5`).
- **버전 업 방식 변화**: 10-17(`a96b246`)부터 `APP_VERSION`(`v2.6.3`)은 유지하고, 배포마다 **`DEPLOY_BUILD_ID`**를 갱신해 캐시와 `sys.modules` 서브모듈을 강제 핫리로드하는 체계로 전환.

## 7주차 (`2026-W43`: 2026-10-20 ~ 10-21) — `WorkLens` 리브랜딩 & 주말/야간 통합 시각화

- **규모 / 버전**: 대화 36회, 커밋 25건 / `v2.6.3` (`WorkLens` 리브랜딩)
- **수행 작업**:
  - 타팀에서 강제 공유된 아웃룩 일정 차단(`a3dd279`), Streamlit Cloud 이중 엔트리포인트 동기화(`e0378d1`).
  - 서비스 명칭을 **`WorkLens`** (`https://worklens.streamlit.app`)로 전면 리브랜딩(`69b0b4f`, `6568be1`).
  - 상단 헤더 배너를 사이드바 로고 홈 버튼 + 상태/NTP 시계 위젯으로 통합(`7a272ad`, `6ebb09b`).
  - 보상휴가 부여자(`granted_by`) 표시 및 인증 사용자 권한 제한, 전 테이블·차트에 주말(빨강)/야간(주황) 강조 통일(`1d99922`, `1c2beb9`), Gemini 모델 갱신 및 `Cisco EOS 크롤러` 확인.

## 8주차 (`2026-W44`: 2026-10-28) — 클라우드 관리자 인증 영구화

- **규모 / 버전**: 대화 2회, 커밋 1건 (`e7f3060`)
- **수행 작업**:
  - 컨테이너 재기동 시 관리자 계정·세션이 초기화되던 문제를 진단하고, Supabase 영구 테이블(`admin` 계정 + 7일 쿠키 세션) 연동으로 완전 복구·영속화.

## 9주차 (`2026-W46`: 2026-11-13) — PPT 슬라이드 제작, 백업 DB 복구 & 배너 테두리 정제

- **규모 / 버전**: 대화 7회, 커밋 6건 (`ad046e2` ~ `13a44e9`)
- **수행 작업**:
  - 바탕화면 `Cisco_Automation_and_Inspection_Presentation_Updated.pptx` 후속 발표 슬라이드 추가 작업.
  - 윈도우 디스크 부족으로 누락되었던 카톡 백업본 기준으로 DB 및 대시보드 복구.
  - Streamlit 1.62 컨테이너 키 호환 및 과중 근무 배너 내부 박스 테두리 제거(최외곽 테두리 `#e2e8f0`만 유지, `13a44e9`).

## 10주차 (`2026-W49`: 2026-12-01) — 주간 리포트 범위·아웃룩 통합 수정

- **규모 / 버전**: 대화 4회, 커밋 2건 (`728f454`, `bcc319d`)
- **수행 작업**:
  - 주간 요약 메일 종합 비교표와 첨부 엑셀 `주차별_집계`를 연초 전체가 아닌 **대상 월(1주차~대상 주차)**로 한정(`728f454`).
  - 주간 메일 집계에서 누락되던 아웃룩 일정(`ScheduleSyncService.combine_all_work_logs`) 결합 및 의미론적 중복 제거·`교육|휴가` 제외 규칙 통일(`bcc319d`).

## 11주차 (`2026-W50`: 2026-12-07 오전 기준) — Actions Py3.11 복구 · 7일 근로기준 통일 · 모달 고대비 패치

- **규모 / 버전**: 대화 15회, 커밋 4건 / `APP_VERSION = "v2.6.3"`, `DEPLOY_BUILD_ID = "20261207_1105_DIALOG_DARK_TEXT_CONTRAST"`
- **수행 작업**:
  - **GitHub Actions(Python 3.11) 복구 (`130baa9`)**: `typing` 임포트 누락 크래시 수정 + AST 전수 검사 회귀 테스트 신설, 수집기 PC 백업 발송 창을 `09:30~11:59 KST`로 분리.
  - **수집기 PC 즉시 수집 (`78104e9`)**: `update_and_run.bat` 실행 시 대시보드 자동 오픈(`--server.headless=false`)으로 즉시 1회 수집 트리거 및 수집기 싱글톤 모듈 보호.
  - **주 40h/52h 월~일 7일 기준 전역 통일 (`73edbe0`)**: 홈 배너·상세 팝업·Summary·이메일 4곳의 주간 근로시간 산정을 월~일 7일(아웃룩 포함, `교육|휴가` 제외) 기준으로 일치화.
  - **모달 고대비 어두운 텍스트 패치 (`a00af1b`)**: 흰/연노랑 배경 모달 팝업에서 보이지 않던 흰색 제목·닫기(`X`) 버튼·`stAlert`·이메일 팝업 텍스트를 고대비 어두운 색상(`#0f172a` 등)으로 전면 교체.
<!-- ARCHIVE-WEEKLY-END -->

---

## 🔄 자동 누적 히스토리 (`2026-12-07 11:32+09:00` 이후)

<!-- AUTO-WEEKLY-START -->
### `2026-W50 (2026-12-07 ~ 12-13)`
- **작업 요약**: 커밋 22건 (2026-12-07)
- **버전 업**: `DEPLOY_BUILD_ID=20261207_1530_PERF_OPTIMIZATION` (`ceb7692`), `DEPLOY_BUILD_ID=20261207_1552_WEEKLY_EMAIL_VAULT_AUTO_UNLOCK` (`b125da2`), `DEPLOY_BUILD_ID=20261207_1605_AUTH_COOKIE_V2_BRIDGE` (`7f472e7`), `DEPLOY_BUILD_ID=20261207_1745_TECH_SUPPORT_INTERNAL_V2` (`8204307`), `DEPLOY_BUILD_ID=20261207_1755_TECH_SUPPORT_INTERNAL_V3` (`2a7e110`), `DEPLOY_BUILD_ID=20261207_1756_TECH_SUPPORT_INTERNAL_V4` (`9ba2f26`)
- **신규 기능**:
  - `2b289c1` feat(docs): add WEEKLY_HISTORY.md weekly archive and GitHub Actions auto-updater (12-07 12:42)
  - `b125da2` feat(security): auto-unlock cost vault before report sync with immediate relock and thread-safe isolation (12-07 15:52)
  - `47bc769` feat(analytics,email): align Option A dual-calendar rules (mon-sun 7d vs calendar month) (12-07 16:23)
  - `5e81726` feat: add cost estimation tech support fee Excel DB loader and view (12-07 16:39)
  - `a456601` feat: support multi-file Excel batch upload in tech support fee view (12-07 16:43)
  - `74117dd` feat: include author name suffix in tech support Excel download filename (12-07 16:49)
  - `a3e50fa` feat: add Jeon-dam DB integration and quarterly/half/annual achievement report Excel generator (12-07 17:03)
  - `f8f3370` feat: add team preset items to author dropdown for batch personal ZIP download (12-07 17:24)
  - `9b3f4af` feat: ingest internal work from gago/internal sheet and display monthly summary details (12-07 17:40)
  - `2a7e110` feat: place daily internal work details under monthly breakdown section (12-07 17:53)
- **버그 수정**:
  - `7f472e7` fix(auth): persist browser session across F5 refresh via st.html cookie sync and v2 bridge (12-07 16:06)
  - `203aa14` fix: call db_manager.get_hourly_rates in tech support report tab (12-07 17:05)
  - `b3dea56` fix: embed formula cached values via xlsxwriter and remove hourly rate UI input (12-07 17:19)
  - `8204307` fix: bust stale Streamlit parse/report cache with parser version and expand internal sheet matching (12-07 17:46)
- **성능·구조 개선**:
  - `ceb7692` perf(dashboard): eliminate redundant reloads & vault HTTP calls, vectorize sync/tagging, and lazy-load views (12-07 15:29)
  - `ae93b01` perf(ui): split author and team report panels, remove empty placeholder, add DB/fragment caching (12-07 17:11)
- **UI·스타일**:
  - `c37aeab` ui: add Note banner for overwrite behavior above Excel uploader (12-07 16:45)
  - `d6457b0` ui: reset Excel file uploader state after DB save completes (12-07 16:46)
- **테스트·문서·기타**:
  - `41f8f40` docs: rename README.md to SYSTEM_GUIDE.md to hide auto-rendered README on GitHub (12-07 15:12)
  - `2108324` chore(ui): remove encryption notice box from cost vault password gateway (12-07 16:11)
  - `dbca275` chore(ui): remove vault reset expander from cost vault password screen (12-07 16:14)
  - `9ba2f26` chore: rename summary table column header from 내부업무 주요 내역 to 비고 (12-07 17:56)
<!-- AUTO-WEEKLY-END -->
