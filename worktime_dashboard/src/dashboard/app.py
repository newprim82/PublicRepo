import os
import sys
import re
from pathlib import Path

# WorkTime Dashboard v2.6.3 (Task Tagger Education/Seminar Category Granularization)
APP_VERSION = "v2.6.3"

# Streamlit Cloud 및 모든 환경에서 프로젝트 루트 경로를 sys.path 최우선으로 등록
_current_file = Path(__file__).resolve()
_project_root = _current_file.parent.parent.parent  # src/dashboard/app.py -> root
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

import io
import html
import time
import importlib
import warnings
warnings.filterwarnings("ignore")

import streamlit as st
import pandas as pd
from datetime import datetime, timedelta, timezone

try:
    from streamlit_autorefresh import st_autorefresh
except ImportError:
    st_autorefresh = None

from src.config import config
from src.database.supabase_client import db_manager

_APP_FULLY_INITIALIZED = False
from src.services.team_service import TeamService, UNASSIGNED_TEAM
from src.services.client_normalizer import normalize_client_name
from src.auth.auth_manager import AuthManager
from src.parser.reply_matcher import check_is_night_work, check_is_weekend_work, WorkLogMatcher
from src.collector.kakao_auto_collector import (
    start_background_collector,
    get_collector_countdown_info,
    run_collection_cycle,
    get_current_kst_time,
    WIN32_AVAILABLE
)

try:
    from src.dashboard.styles import apply_custom_styles, render_header_banner, render_sidebar_status_widget
except (ImportError, AttributeError):
    import importlib
    import sys
    if "src.dashboard.styles" in sys.modules:
        try:
            importlib.reload(sys.modules["src.dashboard.styles"])
        except Exception:
            del sys.modules["src.dashboard.styles"]
    from src.dashboard.styles import apply_custom_styles, render_header_banner, render_sidebar_status_widget
from src.dashboard.common.ui_helpers import (
    get_bora_ntp_timestamp,
    get_all_teams_safe,
    is_same_team,
    get_current_kst_time,
    get_job_title_rank,
    get_month_clamped_week_label
)

# 뷰 모듈은 실제 페이지 라우팅 시점에 지연 임포트(Lazy Import)하여 초기 기동 및 미사용 의존성(openpyxl/xlsxwriter 등) 로딩 제거

# -------------------------------------------------------------
# 1. 단 1회 백그라운드 10분 수집 데몬 기동
# -------------------------------------------------------------
@st.cache_resource
def init_single_collector_daemon():
    """Streamlit 수명 주기 전체에서 단 1회만 백그라운드 10분 수집 데몬을 실행"""
    start_background_collector()
    return True

try:
    init_single_collector_daemon()
except Exception as e:
    print(f"[수집기 기동 알림]: {e}")

# -------------------------------------------------------------
# 2. 페이지 설정 및 Cisco 테마 CSS 주입
# -------------------------------------------------------------
st.set_page_config(
    page_title="WorkLens - 스마트 업무 분석 대시보드",
    page_icon="🔍",
    layout="wide",
    initial_sidebar_state="expanded"
)

apply_custom_styles()

def clear_all_web_caches():
    """배포 및 버전 갱신 시 캐시 무효화 및 모든 서브모듈을 메모리에서 완전히 초기화"""
    try:
        st.cache_data.clear()
        st.cache_resource.clear()
    except Exception:
        pass
    
    # 현재 실행 중인 app 모듈, 패키지 루트 및 백그라운드 수집기 싱글톤을 제외하고 뷰/다이얼로그/헬퍼 서브모듈만 메모리에서 제거
    _keep_modules = {
        "src",
        "src.dashboard",
        "src.dashboard.app",
        "src.collector",
        "src.collector.kakao_auto_collector",
    }
    for mod_name in list(sys.modules.keys()):
        if mod_name != __name__ and mod_name not in _keep_modules:
            if mod_name.startswith("src."):
                try:
                    del sys.modules[mod_name]
                except Exception:
                    pass

# 버전 변경 및 빌드 갱신 시 Streamlit Cloud 및 접속 세션 캐시 자동 무효화 (최신 반영 100% 보장)
DEPLOY_BUILD_ID = "20261207_1755_TECH_SUPPORT_INTERNAL_V3"
if st.session_state.get("_applied_app_version") != APP_VERSION or st.session_state.get("_applied_deploy_build_id") != DEPLOY_BUILD_ID:
    st.session_state["_applied_app_version"] = APP_VERSION
    st.session_state["_applied_deploy_build_id"] = DEPLOY_BUILD_ID
    clear_all_web_caches()

# -------------------------------------------------------------
# 3. 데이터 로딩 (멀티데이 분할 원본 중복제거, 정규화, 야간/주말 보장)
# -------------------------------------------------------------
# -------------------------------------------------------------
@st.cache_data(ttl=300, show_spinner=False)
def load_data() -> pd.DataFrame:
    df = db_manager.fetch_all_work_logs()
    
    # 🌟 [전면 통합] 카카오톡 기록과 아웃룩 전체 일정(연차/회의/프로젝트 지원) 완벽 결합
    try:
        from src.services.schedule_sync_service import ScheduleSyncService
        df = ScheduleSyncService.combine_all_work_logs(df)
    except Exception as e_comb:
        print(f"[아웃룩 일정 전면 통합 예외]: {e_comb}")

    if not df.empty:
        # 🛡️ 멀티데이 분할 레코드(1/3일차 등) 존재 시 분할 전 원본 레코드 자동 중복 배제 (사전 변환 최적화)
        if "task_description" in df.columns and "start_time" in df.columns and "end_time" in df.columns:
            split_mask = df["task_description"].astype(str).str.contains(r"\(\d+/\d+일차\)", regex=True)
            if split_mask.any():
                splits = df[split_mask].copy()
                splits["_st_dt"] = pd.to_datetime(splits["start_time"], errors="coerce")
                
                # 🚀 고속 최적화: 시작일과 종료일이 다른 다일(multiday) 원본 후보군만 선별 (99% 단일일 루프 생략)
                non_splits = df[~split_mask]
                st_series = pd.to_datetime(non_splits["start_time"], errors="coerce")
                et_series = pd.to_datetime(non_splits["end_time"], errors="coerce")
                multi_day_candidate_mask = st_series.notna() & et_series.notna() & (st_series.dt.date != et_series.dt.date)
                
                candidates = non_splits[multi_day_candidate_mask]
                if not candidates.empty:
                    dup_origin_indices = []
                    for idx, r in candidates.iterrows():
                        st_t = st_series.loc[idx]
                        et_t = et_series.loc[idx]
                        m_splits = splits[
                            (splits["worker_name"] == r["worker_name"]) &
                            (splits["client_name"] == r["client_name"]) &
                            (splits["_st_dt"] >= st_t.floor("D")) &
                            (splits["_st_dt"] <= et_t.ceil("D"))
                        ]
                        if not m_splits.empty:
                            dup_origin_indices.append(idx)
                    if dup_origin_indices:
                        df = df.drop(index=dup_origin_indices).reset_index(drop=True)

        # 🛡️ 다일 작업(days 표기) 09:00~18:00 표준 근무시간 강제 및 당일 18:00 경과 시 자동 완료 보장
        if "task_description" in df.columns:
            # 🚀 고속 최적화: days/일 키워드가 포함된 행만 사전 선별하여 정규식 실행 (불필요한 전체 순회 0%)
            day_pattern = re.compile(r'(\d+(?:\.\d+)?)\s*(?:days?|d(?![a-zA-Z])|D|일)', re.IGNORECASE)
            raw_s_col = df["raw_start_message"].fillna("").astype(str) if "raw_start_message" in df.columns else pd.Series("", index=df.index)
            raw_e_col = df["raw_end_message"].fillna("").astype(str) if "raw_end_message" in df.columns else pd.Series("", index=df.index)
            
            has_day_kw = raw_s_col.str.contains(r'days?|일|\dd', case=False, regex=True) | raw_e_col.str.contains(r'days?|일|\dd', case=False, regex=True)
            if has_day_kw.any():
                day_candidates = df[has_day_kw]
                now_dt = get_current_kst_time()
                for idx, r in day_candidates.iterrows():
                    raw_s = str(r.get("raw_start_message") or "")
                    raw_e = str(r.get("raw_end_message") or "")
                    m_d = day_pattern.search(raw_s) or day_pattern.search(raw_e)
                    if m_d and float(m_d.group(1)) >= 1.0:
                        tot_d = max(1, int(float(m_d.group(1))))
                        raw_st_str = re.sub(r'([+-]\d{2}:?\d{2}|Z)$', '', str(r.get("start_time", "")).replace("T", " ")).strip()
                        st_val = pd.to_datetime(raw_st_str, errors="coerce")
                        if pd.notna(st_val):
                            if hasattr(st_val, "to_pydatetime"):
                                st_val = st_val.to_pydatetime()
                            if getattr(st_val, "tzinfo", None) is not None:
                                st_val = st_val.replace(tzinfo=None)

                            # ☀️ 시작보고 시각 상관없이 무조건 09:00 ~ 18:00 고정
                            forced_st = st_val.replace(hour=9, minute=0, second=0, microsecond=0)
                            forced_ed = forced_st.replace(hour=18, minute=0, second=0, microsecond=0)
                            df.at[idx, "start_time"] = forced_st
                            df.at[idx, "estimated_minutes"] = 540
                            df.at[idx, "estimated_hours"] = 9.0
                            df.at[idx, "total_hours"] = 9.0
                            if "display_hours" in df.columns:
                                df.at[idx, "display_hours"] = 9.0

                            cur_desc = str(r.get("task_description") or "").strip()
                            if not re.search(r'\(\d+/\d+일차\)', cur_desc):
                                df.at[idx, "task_description"] = f"{cur_desc} (1/{tot_d}일차)"
                            
                            def _to_naive(dt_obj):
                                t = pd.to_datetime(dt_obj)
                                if hasattr(t, "tz") and t.tz is not None:
                                    t = t.tz_localize(None)
                                return t.to_pydatetime() if hasattr(t, "to_pydatetime") else t

                            # 당일 18:00 경과 시 또는 과거 일자이면 무조건 COMPLETED
                            if _to_naive(now_dt) >= _to_naive(forced_ed):
                                df.at[idx, "status"] = "COMPLETED"
                                df.at[idx, "end_time"] = forced_ed
                                df.at[idx, "actual_minutes"] = 540
                                df.at[idx, "actual_hours"] = 9.0
                            elif _to_naive(now_dt) >= _to_naive(forced_st):
                                df.at[idx, "status"] = "PENDING"
                                df.at[idx, "end_time"] = None
                            else:
                                # 🌟 당일 09:00 이전이면 아직 시작 전이므로 SCHEDULED (오늘 예정 일정) 부여
                                df.at[idx, "status"] = "SCHEDULED"
                                df.at[idx, "end_time"] = None

        mappings = TeamService.get_team_mappings()
        if mappings:
            df["worker_team"] = df["worker_name"].map(mappings).fillna(df["worker_team"]).fillna(UNASSIGNED_TEAM)
            
        title_mappings = TeamService.get_title_mappings()
        if title_mappings:
            df["worker_title"] = df["worker_name"].map(title_mappings).fillna(df.get("worker_title", ""))
            
        # 🏢 고객사명 대소문자/띄어쓰기 표준화 (고유값 사전 캐시 매핑으로 95% 속도 향상)
        if "client_name" in df.columns:
            unique_clients = df["client_name"].dropna().unique()
            client_map = {c: normalize_client_name(c) for c in unique_clients}
            df["client_name"] = df["client_name"].map(client_map).fillna(df["client_name"])

        # 🛡️ 의미론적 중복 작업 통합 제거 (Semantic Deduplication)
        dup_subset = ["worker_name", "start_time", "client_name", "task_description"]
        if all(c in df.columns for c in dup_subset):
            sort_cols = [c for c in ["status", "id"] if c in df.columns]
            if sort_cols:
                df = df.sort_values(by=sort_cols, ascending=[False] * len(sort_cols))
            df = df.drop_duplicates(subset=dup_subset, keep="first").reset_index(drop=True)

        # status 컬럼 안전 보장
        if "status" not in df.columns:
            df["status"] = "COMPLETED"
        else:
            df["status"] = df["status"].fillna("COMPLETED").astype(str)

        # week_str, week_label 안전 보장
        if "start_time" in df.columns:
            df["start_time"] = pd.to_datetime(df["start_time"].astype(str).str.replace("T", " "), errors="coerce")
            df["month_str"] = df["start_time"].dt.strftime("%Y-%m")
            df["date_str"] = df["start_time"].dt.strftime("%Y-%m-%d")
            
            df["week_str"] = df["start_time"].dt.strftime("%G-W%V")
            st_dates = df["start_time"].dt.date
            week_lbl_map = {d: get_month_clamped_week_label(d) for d in st_dates.dropna().unique()}
            df["week_label"] = st_dates.map(week_lbl_map).fillna("")
        else:
            df["week_str"] = ""
            df["week_label"] = ""

        # 🌙 야간 및 🏖️ 주말 작업 필터링 벡터화 최적화 (후보군 대상에 대해서만 선별 계산)
        df["is_night_work"] = False
        df["is_weekend_work"] = False
        if "start_time" in df.columns and not df.empty:
            st_dt = pd.to_datetime(df["start_time"], errors="coerce")
            from src.services.holiday_service import HolidayService
            all_holidays = HolidayService.get_all_holiday_dates()
            night_candidate_mask = (st_dt.dt.hour >= 18) | (st_dt.dt.hour < 6)
            weekend_candidate_mask = (st_dt.dt.dayofweek >= 5) | (st_dt.dt.strftime("%Y-%m-%d").isin(all_holidays))

            def _eval_night(row):
                try:
                    st_val = row.get("start_time")
                    if hasattr(st_val, "to_pydatetime"):
                        st_val = st_val.to_pydatetime()
                    if getattr(st_val, "tzinfo", None) is not None:
                        st_val = st_val.replace(tzinfo=None)
                    act_m = int(row.get("actual_minutes") or 0)
                    est_m = int(row.get("estimated_minutes") or 0)
                    raw_msg = str(row.get("raw_start_message") or "") + " " + str(row.get("task_description") or "")
                    return check_is_night_work(st_val, None, raw_msg, est_m, act_m)
                except Exception:
                    return False

            def _eval_weekend(row):
                try:
                    st_val = row.get("start_time")
                    if hasattr(st_val, "to_pydatetime"):
                        st_val = st_val.to_pydatetime()
                    if getattr(st_val, "tzinfo", None) is not None:
                        st_val = st_val.replace(tzinfo=None)
                    act_m = int(row.get("actual_minutes") or 0)
                    est_m = int(row.get("estimated_minutes") or 0)
                    raw_msg = str(row.get("raw_start_message") or "") + " " + str(row.get("task_description") or "")
                    return check_is_weekend_work(st_val, None, raw_msg, est_m, act_m)
                except Exception:
                    return bool(row.get("is_weekend_work", False))

            if night_candidate_mask.any():
                df.loc[night_candidate_mask, "is_night_work"] = df[night_candidate_mask].apply(_eval_night, axis=1)
            if weekend_candidate_mask.any():
                df.loc[weekend_candidate_mask, "is_weekend_work"] = df[weekend_candidate_mask].apply(_eval_weekend, axis=1)

    return df



NON_DATA_PAGES = {
    "🔐 시스템 로그인",
    "📅 법정 및 임시 공휴일 관리",
    "📬 정기 메일 발송 대상 관리",
    "📑 팀 전월 엑셀 원장 정기 발송",
    "👥 시스템 관리자 계정 관리",
    "⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)",
    "🧾 기술지원료",
}

@st.cache_data(show_spinner=False)
def get_cached_sidebar_options(cache_sig: tuple, _df_raw: pd.DataFrame) -> dict:
    """사이드바 필터용 고유 정렬 목록을 1회만 계산하여 리런마다 재정렬 비용 제거."""
    if _df_raw is None or _df_raw.empty:
        return {"workers": [], "months": [], "clients": [], "types": []}
    return {
        "workers": sorted(_df_raw["worker_name"].dropna().unique()) if "worker_name" in _df_raw.columns else [],
        "months": sorted(_df_raw["month_str"].dropna().unique(), reverse=True) if "month_str" in _df_raw.columns else [],
        "clients": sorted(_df_raw["client_name"].dropna().unique()) if "client_name" in _df_raw.columns else [],
        "types": sorted(_df_raw["log_type"].dropna().unique()) if "log_type" in _df_raw.columns else [],
    }


@st.cache_data(show_spinner=False)
def get_cached_filtered_data(
    _df_raw: pd.DataFrame,
    selected_team: str,
    team_workers: tuple,
    selected_workers: tuple,
    selected_clients: tuple,
    selected_types: tuple,
    title_mode: str,
    selected_titles: tuple,
    night_only: bool,
    weekend_only: bool,
    selected_months: tuple,
    title_mappings_tuple: tuple
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """⚡ 필터링된 데이터프레임 고속 캐싱 (메뉴 전환 시 0ms 즉시 반환)"""
    if _df_raw is None or _df_raw.empty:
        empty_df = pd.DataFrame()
        return empty_df, empty_df

    df = _df_raw.copy()

    # 최신 직급 매핑 동기화
    if title_mappings_tuple:
        title_map = dict(title_mappings_tuple)
        df["worker_title"] = df["worker_name"].map(title_map).fillna(df.get("worker_title", ""))

    # 🚀 월 필터 적용 전 베이스셋 (팀, 담당자, 고객사, 작업구분, 직급, 야간/주말 필터 적용)
    df_filtered_base = df
    if selected_team != "전체 팀":
        df_filtered_base = df_filtered_base[df_filtered_base["worker_name"].isin(team_workers)]

    if selected_workers:
        df_filtered_base = df_filtered_base[df_filtered_base["worker_name"].isin(selected_workers)]
    else:
        df_filtered_base = df_filtered_base.iloc[0:0]

    if selected_clients:
        df_filtered_base = df_filtered_base[df_filtered_base["client_name"].isin(selected_clients)]
    else:
        df_filtered_base = df_filtered_base.iloc[0:0]

    if selected_types:
        df_filtered_base = df_filtered_base[df_filtered_base["log_type"].isin(selected_types)]
    else:
        df_filtered_base = df_filtered_base.iloc[0:0]

    # 직급 필터링 적용
    if title_mode != "전체 직급":
        df_filtered_base = df_filtered_base[df_filtered_base["worker_title"].isin(selected_titles)]

    if night_only:
        df_filtered_base = df_filtered_base[df_filtered_base["is_night_work"] == True]
    if weekend_only:
        df_filtered_base = df_filtered_base[df_filtered_base["is_weekend_work"] == True]

    # 최종 선택된 월 필터링
    if selected_months:
        df_final = df_filtered_base[df_filtered_base["month_str"].isin(selected_months)]
    else:
        df_final = df_filtered_base.iloc[0:0]

    return df_final, df_filtered_base

# -------------------------------------------------------------
# 4. 상단 대제목 헤더 & 하단 메인 본문 독립 프레임 (3분할 아키텍처)
# -------------------------------------------------------------
@st.fragment
def render_top_header_frame():
    """🏛️ Frame 2: 상단 대제목 헤더 독립 프레임 (NTP 시계 & 플랫폼 타이틀 고정)"""
    curr_page = st.session_state.get("current_page", "🏠 실시간 분석 대시보드")
    page_tag = curr_page.split(" ")[1] if " " in curr_page else curr_page
    if "_base_bora_initial_ms" not in st.session_state:
        bora_ts = get_bora_ntp_timestamp()
        st.session_state["_base_bora_initial_ms"] = int(bora_ts * 1000)
    initial_ms = st.session_state["_base_bora_initial_ms"]

    render_header_banner(initial_ms, page_tag)


def render_main_content_frame(
    curr_page: str,
    df: pd.DataFrame,
    df_raw: pd.DataFrame,
    df_filtered_base: pd.DataFrame,
    selected_team: str,
    team_mappings: dict,
    all_workers_list: list,
    team_available_workers: list,
    selected_months: list,
    available_months: list,
    worker_mode: str,
    selected_workers: list,
    title_mode: str,
    selected_titles: list,
    client_mode: str,
    selected_clients: list,
    type_mode: str,
    selected_types: list,
    night_only: bool,
    weekend_only: bool,
    custom_period_desc: str = ""
):
    """🏛️ Frame 3: 하단 메인 본문 콘텐츠 독립 프레임 (12대 메뉴 뷰 라우팅 & 관제 캔버스)"""
    # 0) 🔐 로그인 페이지
    if curr_page == "🔐 시스템 로그인":
        from src.dashboard.views.auth_view import render_login_page
        render_login_page()
        return

    # 🔒 Super Admin 최고 관리자(newprim) 전용 페이지 가드
    super_admin_only_pages = [
        "📅 법정 및 임시 공휴일 관리",
        "📬 정기 메일 발송 대상 관리",
        "📑 팀 전월 엑셀 원장 정기 발송",
        "👥 시스템 관리자 계정 관리"
    ]
    if curr_page in super_admin_only_pages:
        if not AuthManager.is_authenticated():
            st.warning("🔒 최고 관리자(Super Admin) 로그인이 필요한 메뉴입니다. 아래에서 먼저 로그인해주세요.")
            from src.dashboard.views.auth_view import render_login_page
            render_login_page()
            return
        elif not AuthManager.is_super_admin():
            st.error("🚫 최고 관리자(Super Admin: newprim) 전용 메뉴입니다. 일반 관리자는 접근할 수 없습니다.")
            st.info("좌측 사이드바에서 다른 메뉴를 이용해주세요.")
            return

    # 🔒 일반 관리자(Admin) 전용 페이지 가드
    admin_only_pages = [
        "⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)",
        "📋 작업 기록 원장 & 엑셀",
        "💰 비용산정",
        "💰 예상 비용산정",
        "💰 팀원별 예상 청구금액",
        "💰 비용산정 대시보드",
        "💰 예상 비용산정 대시보드",
        "🏢 고객사별 청구 금액",
        "✏️ 업무 시간 직접 수정 장표",
        "🕒 시간 수정 감사 이력",
        "⚙️ 직급별 시간당 단가 설정",
        "🧾 기술지원료"
    ]
    if curr_page in admin_only_pages and not AuthManager.is_authenticated():
        st.warning("🔒 관리자 로그인이 필요한 메뉴입니다. 아래에서 먼저 로그인해주세요.")
        from src.dashboard.views.auth_view import render_login_page
        render_login_page()
        return

    # 1) ⚙️ 팀원 소속 및 직급 관리 (관리자)
    if curr_page == "⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)":
        from src.dashboard.views.team_admin_view import render_team_management_page
        render_team_management_page(all_workers_list, team_mappings)
        return

    # 2) 📋 작업 기록 원장 & 엑셀 (관리자)
    if curr_page == "📋 작업 기록 원장 & 엑셀":
        from src.dashboard.views.worklog_view import render_worklog_view
        render_worklog_view(df)
        return

    # 3) 🏠 실시간 분석 대시보드 (메인)
    if custom_period_desc:
        month_desc = custom_period_desc
    elif len(selected_months) == len(available_months):
        month_desc = "전체 기간"
    else:
        month_desc = ", ".join(selected_months) if len(selected_months) <= 2 else f"{selected_months[0]} 외 {len(selected_months)-1}개 월"

    if worker_mode == "팀 전체 인원":
        if selected_team != "전체 팀":
            worker_desc = f"{selected_team} 전체 ({len(team_available_workers)}명)"
        else:
            worker_desc = f"전체 인원 ({len(all_workers_list)}명)"
    else:
        worker_desc = ", ".join(selected_workers) if len(selected_workers) <= 3 else f"{selected_workers[0]} 외 {len(selected_workers)-1}명"

    # 🎯 추가 상세 필터 활성 칩 구성
    extra_chips = []
    if title_mode != "전체 직급" and selected_titles:
        extra_chips.append(f'<div class="criteria-chip chip-extra"><span class="chip-label">👔 직급:</span><span class="chip-value">{", ".join(selected_titles)}</span></div>')
    if client_mode != "전체 고객사" and selected_clients:
        c_txt = selected_clients[0] if len(selected_clients) == 1 else f"{selected_clients[0]} 외 {len(selected_clients)-1}사"
        extra_chips.append(f'<div class="criteria-chip chip-extra"><span class="chip-label">🏢 고객사:</span><span class="chip-value">{c_txt}</span></div>')
    if type_mode != "전체 구분" and selected_types:
        t_txt = selected_types[0] if len(selected_types) == 1 else f"{selected_types[0]} 외 {len(selected_types)-1}개"
        extra_chips.append(f'<div class="criteria-chip chip-extra"><span class="chip-label">🏷️ 구분:</span><span class="chip-value">{t_txt}</span></div>')
    if night_only:
        extra_chips.append('<div class="criteria-chip chip-extra"><span class="chip-label">🌙</span><span class="chip-value">야간 전용</span></div>')
    if weekend_only:
        extra_chips.append('<div class="criteria-chip chip-extra"><span class="chip-label">🏖️</span><span class="chip-value">주말 전용</span></div>')

    extra_chips_str = "".join(extra_chips)

    # ==========================================
    # 메인 캔버스 뷰 전환 라우터 (선택된 메뉴 화면 호출)
    # ==========================================
    if curr_page == "🏠 실시간 분석 대시보드":
        from src.dashboard.views.home_view import render_home_view
        render_home_view(
            df=df,
            df_raw=df_raw,
            selected_team=selected_team,
            team_mappings=team_mappings,
            month_desc=month_desc,
            worker_desc=worker_desc,
            extra_chips_str=extra_chips_str,
            selected_workers=selected_workers if worker_mode != "팀 전체 인원" else None
        )
    elif curr_page == "📅 작업 캘린더 & 밀도 히트맵":
        from src.dashboard.views.calendar_view import render_calendar_view
        render_calendar_view(df, df_raw, selected_team)
    elif curr_page == "🔍 전체 작업 스마트 검색":
        from src.dashboard.views.search_view import render_search_view
        render_search_view(df_raw, team_mappings)
    elif curr_page == "📊 Summary":
        from src.dashboard.views.summary_view import render_summary_view
        render_summary_view(df, df_raw, selected_team, team_mappings, month_desc=month_desc)
    elif curr_page == "👤 팀원별 업무량 분석":
        from src.dashboard.views.worker_view import render_worker_view
        render_worker_view(df, selected_team, month_desc, df_raw=df_raw, team_mappings=team_mappings)
    elif curr_page == "🏢 팀별 업무량 비교":
        from src.dashboard.views.team_view import render_team_view
        render_team_view(df_raw, selected_months, month_desc=month_desc, team_mappings=team_mappings)
    elif curr_page == "📈 월별/일별 추이":
        from src.dashboard.views.trend_view import render_trend_view
        render_trend_view(df, df_filtered_base, selected_months, available_months, month_desc)
    elif curr_page == "🏢 고객사별 공수 분포":
        from src.dashboard.views.client_view import render_client_view
        render_client_view(df)
    elif curr_page == "⏱️ 예정 vs 실제 소요시간":
        from src.dashboard.views.duration_view import render_duration_view
        render_duration_view(df)
    elif curr_page == "📑 팀 전월 엑셀 원장 정기 발송":
        from src.dashboard.views.monthly_worklog_dispatch_view import render_monthly_worklog_dispatch_view
        render_monthly_worklog_dispatch_view()
    elif curr_page == "🧾 기술지원료":
        from src.dashboard.views.tech_support_fee_view import render_tech_support_fee_view
        render_tech_support_fee_view()
    elif curr_page in [
        "💰 비용산정",
        "💰 예상 비용산정",
        "💰 팀원별 예상 청구금액",
        "💰 비용산정 대시보드",
        "💰 예상 비용산정 대시보드",
        "🏢 고객사별 청구 금액",
        "✏️ 업무 시간 직접 수정 장표",
        "🕒 시간 수정 감사 이력",
        "⚙️ 직급별 시간당 단가 설정"
    ]:
        from src.dashboard.views.cost_estimation_view import render_cost_estimation_view
        render_cost_estimation_view(
            df=df,
            df_raw=df_raw,
            df_filtered_base=df_filtered_base,
            selected_team=selected_team,
            team_mappings=team_mappings,
            month_desc=month_desc,
            worker_desc=worker_desc,
            extra_chips_str=extra_chips_str,
            curr_page=curr_page
        )
    elif curr_page == "📅 법정 및 임시 공휴일 관리":
        from src.dashboard.views.holiday_management_view import render_holiday_management_view
        render_holiday_management_view()
    elif curr_page == "📬 정기 메일 발송 대상 관리":
        from src.dashboard.views.email_schedule_view import render_email_schedule_view
        render_email_schedule_view()
    elif curr_page == "👥 시스템 관리자 계정 관리":
        from src.dashboard.views.account_management_view import render_account_management_view
        render_account_management_view()


# -------------------------------------------------------------
# 5. 메인 오케스트레이터 (사이드바 & 프레임 통합 조율)
# -------------------------------------------------------------
def main():
    from src.parser.reply_matcher import WorkLogMatcher

    AuthManager.ensure_cloud_sync()
    df_raw = load_data()
    team_mappings = TeamService.get_team_mappings()
    _opt_sig = (
        len(df_raw),
        str(df_raw["start_time"].max()) if (not df_raw.empty and "start_time" in df_raw.columns) else "",
    )
    _sidebar_opts = get_cached_sidebar_options(_opt_sig, df_raw)
    all_workers_list = _sidebar_opts["workers"]

    # ==========================================
    # Cisco Catalyst Center 네비게이션 상태 초기화
    # ==========================================
    if "current_page" not in st.session_state:
        st.session_state["current_page"] = "🏠 실시간 분석 대시보드"

    def set_nav_page(target_page: str):
        """사이드바 메뉴 클릭 즉시 1차 패스에서 목적지 페이지로 다이렉트 전환 (2연속 중복 Rerun 완전 제거)"""
        if st.session_state.get("current_page") != target_page:
            st.session_state["current_page"] = target_page

    # ==========================================
    # 사이드바: Cisco Catalyst Center 5대 네비게이션 드로어
    # ==========================================
    with st.sidebar:
        # 🏛️ WorkLens 브랜드 사이드바 헤더 겸 홈 이동 버튼 (통합 네비게이션)
        st.markdown('<span id="brand-nav-marker" style="display:none;"></span>', unsafe_allow_html=True)
        is_main_active = (st.session_state.get("current_page") == "🏠 실시간 분석 대시보드")
        st.button(
            "**WorkLens**  \n:gray[FIELD WORK INTELLIGENCE]",
            key="btn_sidebar_brand_home",
            type="primary" if is_main_active else "secondary",
            use_container_width=True,
            on_click=set_nav_page,
            args=("🏠 실시간 분석 대시보드",)
        )
        st.markdown('<div style="height: 50px;"></div>', unsafe_allow_html=True)

        # 🕒 관제포털 정상 가동 상태 및 실시간 NTP 표준시계 (사이드바 맞춤형 콤팩트 카드)
        if "_base_bora_initial_ms" not in st.session_state:
            bora_ts = get_bora_ntp_timestamp()
            st.session_state["_base_bora_initial_ms"] = int(bora_ts * 1000)
        initial_ms = st.session_state["_base_bora_initial_ms"]
        render_sidebar_status_widget(initial_ms)
        st.markdown('<div style="height: 50px;"></div>', unsafe_allow_html=True)

        _pending_cookie = st.session_state.get("_pending_auth_cookie")
        if isinstance(_pending_cookie, tuple) and len(_pending_cookie) >= 1 and _pending_cookie[0] == "clear":
            AuthManager.sync_browser_cookie()

        AuthManager.restore_session_from_browser_bridge()
        is_auth = AuthManager.is_authenticated()

        # 1. ⚙️ 관리 (로그인 시 노출)
        if is_auth:
            is_admin_active = (st.session_state.get("current_page") in ["⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)", "📋 작업 기록 원장 & 엑셀"])
            with st.expander("⚙ 관리", expanded=is_admin_active):
                main_menu_items = [
                    "⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)",
                    "📋 작업 기록 원장 & 엑셀"
                ]
                for m_item in main_menu_items:
                    is_active = (st.session_state["current_page"] == m_item)
                    btn_prefix = "▸ " if is_active else "  "
                    st.button(
                        f"{btn_prefix}{m_item}",
                        key=f"nav_main_{m_item}",
                        use_container_width=True,
                        type="primary" if is_active else "secondary",
                        on_click=set_nav_page,
                        args=(m_item,)
                    )

        # 2. 🔍 조회 기준
        is_current_non_data = st.session_state.get("current_page", "") in NON_DATA_PAGES
        with st.expander("🔍 조회 기준", expanded=not is_current_non_data):
            st.markdown('<span class="sb-filter-card-marker" style="display:none;"></span>', unsafe_allow_html=True)
            # (1) 대상 월 선택
            available_months = _sidebar_opts["months"]
            month_mode = st.selectbox(
                "대상 기간",
                ["특정 월 선택 (기본)", "전체 기간", "다중 월 선택"],
                index=0,
                key="sb_filter_month_mode"
            )
            
            selected_months = []
            custom_period_desc = ""
            if month_mode == "전체 기간":
                selected_months = available_months
                custom_period_desc = "전체 기간"
            elif month_mode == "특정 월 선택 (기본)":
                # 💡 DB에 존재하는 연도별 'YYYY년 전체' 옵션을 드롭다운 맨 아래에 배치 (예: '2026년 전체')
                years_in_data = sorted(list(set(str(m).split('-')[0] for m in available_months if '-' in str(m))), reverse=True)
                year_all_options = [f"{y}년 전체" for y in years_in_data]
                single_month_options = available_months + year_all_options

                cur_month_str = get_current_kst_time().strftime("%Y-%m")
                def_month_idx = single_month_options.index(cur_month_str) if cur_month_str in single_month_options else 0

                single_month = st.selectbox(
                    "조회할 월:",
                    options=single_month_options,
                    index=def_month_idx,
                    label_visibility="collapsed",
                    key="sb_filter_single_month"
                )
                if single_month and "년 전체" in single_month:
                    target_year = single_month.replace("년 전체", "").strip()
                    selected_months = [m for m in available_months if str(m).startswith(target_year)]
                    custom_period_desc = single_month
                else:
                    selected_months = [single_month] if single_month else available_months
                    custom_period_desc = ""
            else:
                selected_months = st.multiselect(
                    "조회할 월(다중):",
                    options=available_months,
                    default=available_months,
                    label_visibility="collapsed",
                    key="sb_filter_multi_months"
                )
                custom_period_desc = ""

            # (2) 소속 팀 선택 (기본값: 기술 1팀)
            all_teams_filter = get_all_teams_safe()
            team_filter_options = ["전체 팀"] + all_teams_filter
            default_team_idx = team_filter_options.index("기술 1팀") if "기술 1팀" in team_filter_options else 0
            selected_team = st.selectbox("소속 팀", options=team_filter_options, index=default_team_idx, key="sb_filter_team")

            # 선택된 팀에 소속된 팀원 목록 필터링
            if selected_team == "전체 팀":
                team_available_workers = all_workers_list
            else:
                team_available_workers = [w for w in all_workers_list if team_mappings.get(w, "") == selected_team]
                if not team_available_workers:
                    team_available_workers = sorted(df_raw[df_raw["worker_team"] == selected_team]["worker_name"].dropna().unique())

            # (3) 사용자(팀원) 선택
            worker_target_type = st.selectbox(
                "담당 팀원",
                [f"{selected_team} 전체 인원 (기본)", "특정 팀원 직접 선택"],
                index=0,
                key="sb_filter_worker_target_type"
            )
            
            selected_workers = []
            if worker_target_type == f"{selected_team} 전체 인원 (기본)":
                worker_mode = "팀 전체 인원"
                selected_workers = team_available_workers
            else:
                worker_mode = "특정 사용자 선택"
                selected_workers = st.multiselect(
                    f"팀원 선택 ({selected_team}):",
                    options=team_available_workers,
                    default=[team_available_workers[0]] if team_available_workers else [],
                    label_visibility="collapsed",
                    key="sb_filter_workers"
                )

            # (4) 추가 상세 필터 (접이식 아코디언으로 정돈)
            with st.expander("＋ 상세 필터", expanded=False):
                # 고객사 선택
                available_clients = _sidebar_opts["clients"]
                client_mode = st.radio("고객사 범위", ["전체 고객사", "특정 고객사 선택"], horizontal=True, key="sb_filter_client_mode")
                selected_clients = available_clients if client_mode == "전체 고객사" else st.multiselect("고객사 선택:", options=available_clients, default=available_clients, label_visibility="collapsed", key="sb_filter_clients")

                # 작업구분 필터
                available_types = _sidebar_opts["types"]
                type_mode = st.radio("작업 구분", ["전체 구분", "특정 구분 선택"], horizontal=True, key="sb_filter_type_mode")
                selected_types = available_types if type_mode == "전체 구분" else st.multiselect("작업 구분 선택:", options=available_types, default=available_types, label_visibility="collapsed", key="sb_filter_types")

                # 👔 직급 필터 (사원 / 대리 / 과장 / 수석)
                title_mode = st.radio("직급 범위", ["전체 직급", "특정 직급 선택"], horizontal=True, key="sb_filter_title_mode")
                selected_titles = ["사원", "대리", "과장", "수석"] if title_mode == "전체 직급" else st.multiselect("직급 선택:", options=["사원", "대리", "과장", "수석"], default=["사원", "대리", "과장", "수석"], label_visibility="collapsed", key="sb_filter_titles")

                # 야간/주말 필터
                night_only = st.checkbox("🌙 야간 작업만 보기 (22시~06시, 1h 이상)", key="sb_filter_night_only")
                weekend_only = st.checkbox("🏖️ 주말 작업만 보기", key="sb_filter_weekend_only")

            # 필터 적용 (캐시화 및 Lazy Evaluation 적용)
            if is_current_non_data:
                # ⚡ 관리자 설정 페이지는 무거운 필터링 연산 완전 우회 (0.05초 즉시 로딩)
                df = pd.DataFrame()
                df_filtered_base = pd.DataFrame()
            else:
                # ⚡ 일반 분석 페이지: 캐시된 필터링 함수 호출 (메뉴 전환 시 0ms 즉시 반환)
                title_mappings_tuple = tuple(sorted(TeamService.get_title_mappings().items()))
                df, df_filtered_base = get_cached_filtered_data(
                    _df_raw=df_raw,
                    selected_team=selected_team,
                    team_workers=tuple(team_available_workers),
                    selected_workers=tuple(selected_workers),
                    selected_clients=tuple(selected_clients),
                    selected_types=tuple(selected_types),
                    title_mode=title_mode,
                    selected_titles=tuple(selected_titles),
                    night_only=night_only,
                    weekend_only=weekend_only,
                    selected_months=tuple(selected_months),
                    title_mappings_tuple=title_mappings_tuple
                )


        # 3. 📊 분석
        detail_menu_items = [
            "📅 작업 캘린더 & 밀도 히트맵",
            "🔍 전체 작업 스마트 검색",
            "📊 Summary",
            "👤 팀원별 업무량 분석",
            "🏢 팀별 업무량 비교",
            "📈 월별/일별 추이",
            "🏢 고객사별 공수 분포",
            "⏱️ 예정 vs 실제 소요시간"
        ]
        is_detail_active = (st.session_state.get("current_page") in detail_menu_items)
        with st.expander("📊 분석", expanded=is_detail_active):
            for d_item in detail_menu_items:
                is_active = (st.session_state["current_page"] == d_item)
                btn_prefix = "▸ " if is_active else "  "
                st.button(
                    f"{btn_prefix}{d_item}",
                    key=f"nav_detail_{d_item}",
                    use_container_width=True,
                    type="primary" if is_active else "secondary",
                    on_click=set_nav_page,
                    args=(d_item,)
                )

        # 4. 💰 비용산정 (로그인 시에만 노출)
        if is_auth:
            from src.services.cost_vault_service import CostVaultService
            vault_icon = "🔓" if CostVaultService.is_unlocked() else "🔒"
            cost_menu_items = [
                "💰 팀원별 예상 청구금액",
                "🧾 기술지원료",
                "✏️ 업무 시간 직접 수정 장표",
                "🕒 시간 수정 감사 이력",
                "⚙️ 직급별 시간당 단가 설정"
            ]
            is_cost_active = (st.session_state.get("current_page") in cost_menu_items or st.session_state.get("current_page") in ["💰 비용산정", "💰 비용산정 대시보드", "💰 예상 비용산정", "💰 예상 비용산정 대시보드"])
            with st.expander(f"{vault_icon} 비용산정", expanded=is_cost_active):
                for c_item in cost_menu_items:
                    is_active = (
                        st.session_state["current_page"] == c_item or 
                        (c_item == "💰 팀원별 예상 청구금액" and st.session_state["current_page"] in ["💰 비용산정", "💰 비용산정 대시보드", "💰 예상 비용산정", "💰 예상 비용산정 대시보드"])
                    )
                    btn_prefix = "▸ " if is_active else "  "
                    st.button(
                        f"{btn_prefix}{c_item}",
                        key=f"nav_cost_{c_item}",
                        use_container_width=True,
                        type="primary" if is_active else "secondary",
                        on_click=set_nav_page,
                        args=(c_item,)
                    )

        # 5. 🛠️ 시스템 관리 (Super Admin: newprim 로그인 시에만 노출)
        if is_auth and AuthManager.is_super_admin():
            sys_mgmt_items = [
                "📅 법정 및 임시 공휴일 관리",
                "📬 정기 메일 발송 대상 관리",
                "📑 팀 전월 엑셀 원장 정기 발송",
                "👥 시스템 관리자 계정 관리"
            ]
            is_sys_active = (st.session_state.get("current_page") in sys_mgmt_items)
            with st.expander("🛠️ 시스템 관리", expanded=is_sys_active):
                for s_item in sys_mgmt_items:
                    is_active = (st.session_state.get("current_page") == s_item)
                    btn_prefix = "▸ " if is_active else "  "
                    st.button(
                        f"{btn_prefix}{s_item}",
                        key=f"nav_sys_{s_item}",
                        use_container_width=True,
                        type="primary" if is_active else "secondary",
                        on_click=set_nav_page,
                        args=(s_item,)
                    )
                st.markdown("<div style='height: 4px; border-top: 1px solid rgba(255,255,255,0.08); margin: 6px 0 4px 0;'></div>", unsafe_allow_html=True)
                if st.button("🔄 실시간 데이터 새로고침", key="btn_sys_refresh_full", use_container_width=True):
                    clear_all_web_caches()
                    st.toast("🔄 실시간 데이터가 새로고침되었습니다!", icon="✅")
                    st.rerun()
                if st.button("🧹 웹 캐시 전체 초기화", key="btn_sys_clear_cache_full", use_container_width=True):
                    clear_all_web_caches()
                    st.toast("🧹 웹 캐시가 초기화되었습니다. 최신 DB 데이터를 다시 불러옵니다!", icon="✅")
                    st.rerun()


        # 6. 👤 사이드바 최하단 사용자 상태 카드 및 로그인/로그아웃 버튼 (맨 아래 메뉴 기준 80px 아래 배치)
        st.markdown('<div class="sidebar-footer-spacer" style="height: 80px; min-height: 80px;"></div>', unsafe_allow_html=True)
        if not is_auth:
            is_login_active = (st.session_state.get("current_page") == "🔐 시스템 로그인")
            st.button(
                "🔑 관리자 로그인",
                key="btn_sidebar_standalone_login",
                type="primary" if is_login_active else "secondary",
                use_container_width=True,
                on_click=set_nav_page,
                args=("🔐 시스템 로그인",)
            )
        else:
            current_admin = AuthManager.get_current_user() or "newprim"
            role_label = "Super Admin" if AuthManager.is_super_admin() else "Admin"
            avatar_char = current_admin[0].upper() if current_admin else "A"
            safe_admin = html.escape(str(current_admin))
            safe_avatar = html.escape(str(avatar_char))
            safe_role = html.escape(str(role_label))
            st.markdown(f"""
            <div class="sb-user-card">
                <div class="sb-user-avatar">{safe_avatar}</div>
                <div>
                    <div class="sb-user-name">{safe_admin}</div>
                    <div class="sb-user-role">{safe_role} 권한</div>
                </div>
            </div>
            """, unsafe_allow_html=True)
            if st.button("🚪 로그아웃", key="btn_sidebar_standalone_logout", use_container_width=True):
                AuthManager.logout()
                st.toast("👋 로그아웃되었습니다. 일반 조회 모드로 전환됩니다.", icon="ℹ️")
                st.rerun()



    # 데이터가 없을 때 안내 화면
    if df_raw.empty:
        st.warning("⚠️ 현재 등록된 작업 로그 데이터가 없습니다.")
        st.info("💡 사이드바의 **[카카오톡 대화 파일 업로드]**를 통해 대화 텍스트(.txt)를 업로드하거나, PC 카카오톡 자동 수집기를 실행해주세요.")
        AuthManager.sync_browser_cookie()
        return



    # ==========================================
    # 🏛️ Frame 2: 상단 대제목 헤더 제거됨 (사이드바 WorkLens 직하단으로 통합 이전 완료)
    # ==========================================

    # ==========================================
    # 🏛️ Frame 3: 하단 메인 본문 콘텐츠 독립 프레임 (12대 메뉴 뷰 라우팅 & 관제 캔버스)
    # ==========================================
    curr_page = st.session_state.get("current_page", "🏠 실시간 분석 대시보드")
    render_main_content_frame(
        curr_page=curr_page,
        df=df,
        df_raw=df_raw,
        df_filtered_base=df_filtered_base,
        selected_team=selected_team,
        team_mappings=team_mappings,
        all_workers_list=all_workers_list,
        team_available_workers=team_available_workers,
        selected_months=selected_months,
        available_months=available_months,
        worker_mode=worker_mode,
        selected_workers=selected_workers,
        title_mode=title_mode,
        selected_titles=selected_titles,
        client_mode=client_mode,
        selected_clients=selected_clients,
        type_mode=type_mode,
        selected_types=selected_types,
        night_only=night_only,
        weekend_only=weekend_only,
        custom_period_desc=custom_period_desc
    )
    AuthManager.sync_browser_cookie()


_APP_FULLY_INITIALIZED = True

if __name__ == "__main__":
    main()
