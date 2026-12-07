import calendar
from datetime import datetime, date, timedelta
from typing import List, Optional
import re
import pandas as pd
import streamlit as st

from src.database.supabase_client import db_manager
try:
    from src.database.supabase_client import fetch_outlook_schedules
except ImportError:
    fetch_outlook_schedules = None
from src.services.team_service import TeamService
from src.dashboard.common.ui_helpers import get_current_kst_time


# 팀원별 아웃룩 고유 색상 매핑 (한눈에 구별되는 고대비 7색 스펙트럼)
OUTLOOK_MEMBER_COLORS = {
    "문영민": {"bg": "#dcfce7", "border": "#16a34a", "text": "#14532d", "name": "문영민 수석"},  # 🟢 싱그러운 에메랄드 그린
    "이동우": {"bg": "#dbeafe", "border": "#2563eb", "text": "#1e40af", "name": "이동우 수석"},  # 🔵 선명한 코발트 블루
    "전종필": {"bg": "#ffedd5", "border": "#ea580c", "text": "#9a3412", "name": "전종필 대리"},  # 🟠 활기찬 브라이트 오렌지
    "김시우": {"bg": "#f3e8ff", "border": "#9333ea", "text": "#581c87", "name": "김시우 사원"},  # 🟣 세련된 바이올렛 보라
    "김경현": {"bg": "#ffe4e6", "border": "#e11d48", "text": "#881337", "name": "김경현 (내 일정)"},  # 🔴 강렬한 크림슨 레드
    "홍정표": {"bg": "#ccfbf1", "border": "#0d9488", "text": "#115e59", "name": "홍정표 과장"},  # 🌊 청량한 민트 틸
    "김형일": {"bg": "#fef9c3", "border": "#ca8a04", "text": "#713f12", "name": "김형일 수석"},  # 🟡 따뜻한 골드 옐로우
}

EXTRA_PALETTES = [
    {"bg": "#e0f2fe", "border": "#0284c7", "text": "#0369a1"},  # 스카이블루
    {"bg": "#fef3c7", "border": "#d97706", "text": "#b45309"},  # 앰버
    {"bg": "#fce7f3", "border": "#db2777", "text": "#be185d"},  # 로즈핑크
    {"bg": "#ede9fe", "border": "#7c3aed", "text": "#6d28d9"},  # 퍼플
    {"bg": "#ccfbf1", "border": "#0f766e", "text": "#115e59"},  # 틸
    {"bg": "#fae8ff", "border": "#c026d3", "text": "#a21caf"},  # 푸시아
    {"bg": "#e2e8f0", "border": "#64748b", "text": "#334155"},  # 슬레이트
]

DEFAULT_COLOR = {"bg": "#f1f5f9", "border": "#94a3b8", "text": "#0f172a", "name": "기타"}


def get_worker_color(w_name: str) -> dict:
    """팀원 이름에 매핑된 고유 색상 또는 일관된 해시 기반 동적 팔레트 색상 반환"""
    if w_name in OUTLOOK_MEMBER_COLORS:
        return OUTLOOK_MEMBER_COLORS[w_name]
    # 등록되지 않은 타 팀 인원도 이름별로 고유한 색상 유지
    idx = abs(hash(w_name)) % len(EXTRA_PALETTES)
    c = dict(EXTRA_PALETTES[idx])
    c["name"] = w_name
    return c


def render_outlook_calendar_widget(
    selected_team: Optional[str] = None,
    team_mappings: Optional[dict] = None,
    selected_workers: Optional[List[str]] = None
):
    """🏠 대시보드 첫 화면 상단에 배치되는 아웃룩 스타일 미래시 통합 캘린더 위젯 (현재 조회 기준 동적 연동)"""
    # 1. 아웃룩 전용 CSS 주입
    st.markdown("""
    <style>
    .outlook-cal-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        margin-bottom: 12px;
        background: #f8fafc;
        border: 1px solid #e2e8f0;
        border-radius: 8px;
        padding: 8px 14px;
    }
    .outlook-grid {
        display: grid;
        grid-template-columns: repeat(7, 1fr);
        gap: 6px;
        margin-bottom: 16px;
    }
    .outlook-day-header {
        text-align: center;
        font-size: 12.5px;
        font-weight: 800;
        padding: 6px 0;
        background: #f1f5f9;
        border-radius: 6px;
        border: 1px solid #e2e8f0;
    }
    .outlook-cell {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 6px;
        min-height: 110px;
        max-height: 160px;
        overflow-y: auto;
        padding: 4px 5px;
        font-size: 11px;
        transition: all 0.2s ease;
    }
    .outlook-cell-today {
        background: #f0f9ff !important;
        border: 2px solid #0284c7 !important;
        box-shadow: 0 0 6px rgba(2, 132, 199, 0.2);
    }
    .outlook-cell-other-month {
        background: #fafafa !important;
        opacity: 0.55;
    }
    .outlook-day-num {
        font-size: 11.5px;
        font-weight: 800;
        color: #334155;
        margin-bottom: 4px;
        display: flex;
        justify-content: space-between;
        align-items: center;
    }
    .outlook-today-badge {
        background: #0284c7;
        color: #ffffff;
        border-radius: 4px;
        padding: 0 4px;
        font-size: 9.5px;
        font-weight: 800;
    }
    .outlook-chip {
        display: block;
        border-radius: 4px;
        padding: 2.5px 6px;
        margin-bottom: 3.5px;
        font-size: 11px;
        font-weight: 400;
        line-height: 1.35;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        border-left: 3.5px solid;
        box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
    }
    .outlook-tab-bar {
        display: flex;
        gap: 6px;
        overflow-x: auto;
        padding-bottom: 8px;
        margin-bottom: 10px;
    }
    .outlook-tab-item {
        padding: 4px 10px;
        border-radius: 6px;
        font-size: 11.5px;
        font-weight: 700;
        border: 1px solid;
        cursor: pointer;
        white-space: nowrap;
    }
    /* 📅 아웃룩 위젯 부모 Expander 고시인성 보장 */
    div[data-testid="stExpander"] summary,
    .streamlit-expanderHeader {
        background: linear-gradient(90deg, #f0f9ff 0%, #f8fafc 100%) !important;
        background-color: #f0f9ff !important;
        border-bottom: 1px solid #e2e8f0 !important;
    }
    div[data-testid="stExpander"] summary span,
    div[data-testid="stExpander"] summary p,
    div[data-testid="stExpander"] summary * {
        color: #0c4a6e !important;
        font-weight: 800 !important;
        font-size: 14.5px !important;
    }
    div[data-testid="stExpander"] summary svg {
        fill: #0284c7 !important;
        color: #0284c7 !important;
    }
    /* 🔘 팀원 필터 pills 스타일링 */
    [data-testid="stPills"] label,
    [data-testid="stPills"] p {
        color: #1e293b !important;
        font-weight: 800 !important;
        font-size: 13px !important;
    }
    [data-testid="stPills"] button {
        background-color: #f8fafc !important;
        border: 1px solid #cbd5e1 !important;
        color: #334155 !important;
        font-weight: 700 !important;
    }
    [data-testid="stPills"] button[aria-selected="true"] {
        background-color: #0284c7 !important;
        color: #ffffff !important;
        border-color: #0284c7 !important;
    }
    </style>
    """, unsafe_allow_html=True)

    # 2. 날짜 상태 관리 (한국 표준시 KST 기준 동적 감지)
    kst_now = get_current_kst_time()
    today_dt = kst_now.date()

    if "outlook_cal_year" not in st.session_state:
        st.session_state["outlook_cal_year"] = today_dt.year
    if "outlook_cal_month" not in st.session_state:
        st.session_state["outlook_cal_month"] = today_dt.month
    if "outlook_cal_filter_worker" not in st.session_state:
        st.session_state["outlook_cal_filter_worker"] = "전체 팀원"

    # 사이드바에서 선택된 팀이 변경되었으면 위젯 내부 팀원 필터 초기화
    last_view_team = st.session_state.get("_last_outlook_team")
    if last_view_team != selected_team:
        st.session_state["_last_outlook_team"] = selected_team
        st.session_state["outlook_cal_filter_worker"] = "전체 팀원"

    y = st.session_state["outlook_cal_year"]
    m = st.session_state["outlook_cal_month"]
    selected_worker = st.session_state["outlook_cal_filter_worker"]

    # 3. 데이터 로드 (모듈 핫리로드 및 안전 조회 대응)
    df_schedules = pd.DataFrame()
    try:
        if hasattr(db_manager, "fetch_outlook_schedules"):
            df_schedules = db_manager.fetch_outlook_schedules()
        elif fetch_outlook_schedules is not None:
            df_schedules = fetch_outlook_schedules()
        else:
            import importlib
            import src.database.supabase_client as sc
            importlib.reload(sc)
            df_schedules = sc.db_manager.fetch_outlook_schedules()
    except Exception as e_load:
        st.info("📅 아웃룩 일정을 동기화 중입니다. 잠시 후 새로고침 해주세요.")
        return

    if df_schedules.empty:
        # 아직 수집 전이면 안내
        st.info("📅 아웃룩 일정을 동기화하는 중이거나 등록된 일정이 없습니다. (PC B에서 Outlook 수집기가 10분마다 자동 갱신합니다)")
        return

    # 🛡️ 캘린더 위젯: 다일 분할 일정(일일 9.0h)과 중복되는 미분할 통짜 다일 일정(81.0h 등) 자동 배제
    if not df_schedules.empty and "start_time" in df_schedules.columns and "end_time" in df_schedules.columns:
        bad_multi_mask = (df_schedules["start_time"].dt.date != df_schedules["end_time"].dt.date) & (pd.to_numeric(df_schedules.get("duration_hours", 0), errors="coerce").fillna(0) > 9.0)
        if bad_multi_mask.any():
            df_schedules = df_schedules[~bad_multi_mask].reset_index(drop=True)

    # 중복 표출 방지 (동일 작업자, 제목, 시작시간 기준 1건만 유지)
    df_schedules = df_schedules.drop_duplicates(subset=["worker_name", "subject", "start_time"])

    # 🎯 3-1. 사이드바 조회 기준(소속 팀 및 팀원) 연동 필터링
    if not team_mappings:
        try:
            team_mappings = TeamService.get_team_mappings()
        except Exception:
            team_mappings = {}

    # 소속 팀 필터링 (선택된 팀이 "전체 팀"이 아닌 경우)
    if selected_team and selected_team != "전체 팀" and selected_team != "미지정":
        team_workers = {w for w, t in team_mappings.items() if t == selected_team}
        if selected_team == "기술 1팀":
            team_workers.add("김경현")
        df_schedules = df_schedules[df_schedules["worker_name"].isin(team_workers)].reset_index(drop=True)

    # 사이드바에서 특정 팀원을 직접 선택한 경우
    if selected_workers and len(selected_workers) > 0:
        df_schedules = df_schedules[df_schedules["worker_name"].isin(selected_workers)].reset_index(drop=True)

    if df_schedules.empty:
        team_label = selected_team if selected_team else "선택된 조회 기준"
        st.info(f"📅 [{team_label}] 소속 팀원의 아웃룩 일정이 없습니다.")
        return

    # 🎯 3-2. 캘린더 상단 팀원 필터 pills 목록 구성 (현재 조회 대상 인원 기준)
    active_workers = sorted(list(df_schedules["worker_name"].dropna().unique()))
    avail_workers = ["전체 팀원"] + active_workers

    # 만약 기존 선택값이 현재 필터링된 팀원 목록에 없으면 "전체 팀원"으로 안전 복구
    if selected_worker not in avail_workers:
        selected_worker = "전체 팀원"
        st.session_state["outlook_cal_filter_worker"] = "전체 팀원"

    # 개별 팀원 단독 필터링
    if selected_worker != "전체 팀원":
        df_view = df_schedules[df_schedules["worker_name"] == selected_worker]
    else:
        df_view = df_schedules

    # 4. 상단 컨트롤 바 (오늘 / 이전달 / 다음달 및 팀원 탭)
    col_nav, col_tabs = st.columns([1.5, 2.5])
    with col_nav:
        c1, c2, c3, c4, c5 = st.columns([0.8, 0.5, 0.5, 1.4, 1.2])
        with c1:
            if st.button("오늘", key="btn_out_today", use_container_width=True):
                st.session_state["outlook_cal_year"] = today_dt.year
                st.session_state["outlook_cal_month"] = today_dt.month
                st.rerun()
        with c2:
            if st.button("◀", key="btn_out_prev", use_container_width=True):
                if m == 1:
                    st.session_state["outlook_cal_year"] = y - 1
                    st.session_state["outlook_cal_month"] = 12
                else:
                    st.session_state["outlook_cal_month"] = m - 1
                st.rerun()
        with c3:
            if st.button("▶", key="btn_out_next", use_container_width=True):
                if m == 12:
                    st.session_state["outlook_cal_year"] = y + 1
                    st.session_state["outlook_cal_month"] = 1
                else:
                    st.session_state["outlook_cal_month"] = m + 1
                st.rerun()
        with c4:
            st.markdown(f"<div style='font-size: 16px; font-weight: 800; color: #0f172a; padding-top: 4px;'>📅 {y}년 {m}월</div>", unsafe_allow_html=True)
        with c5:
            if st.button("⚡ 동기화", key="btn_out_sync_now", use_container_width=True, help="Outlook 데스크톱 앱에서 팀원 캘린더 일정을 지금 즉시 동기화합니다."):
                with st.spinner("Outlook 캘린더 동기화 중..."):
                    try:
                        from src.collector.outlook_auto_collector import run_outlook_collection_cycle
                        res = run_outlook_collection_cycle()
                        if res.get("success"):
                            st.toast(f"✅ Outlook 일정 {res.get('count', 0)}건 동기화 완료!", icon="📅")
                        else:
                            st.toast("⚠️ Outlook 일정이 없거나 동기화 대기 중입니다.", icon="ℹ️")
                    except Exception as e_sync:
                        st.toast(f"❌ 동기화 실패: {e_sync}", icon="⚠️")
                    st.cache_data.clear()
                    st.rerun()

    with col_tabs:
        # 팀원 선택 탭 (현재 팀/조건에 해당하는 인원만 표출)
        worker_choice = st.pills("팀원 필터:", avail_workers, default=selected_worker, key="pills_out_worker")
        if worker_choice and worker_choice != selected_worker:
            st.session_state["outlook_cal_filter_worker"] = worker_choice
            st.rerun()

    # 5. 달력 그리드 계산
    first_day_of_month = date(y, m, 1)
    # 일요일 시작 (weekday: 월=0 -> 일=6 이므로, (weekday + 1) % 7)
    start_offset = (first_day_of_month.weekday() + 1) % 7
    grid_start_date = first_day_of_month - timedelta(days=start_offset)

    # 5주 or 6주치 그리드 생성 (총 35 or 42칸)
    num_days = calendar.monthrange(y, m)[1]
    total_cells = 35 if (start_offset + num_days) <= 35 else 42

    # 요일 헤더
    day_names = ["일요일", "월요일", "화요일", "수요일", "목요일", "금요일", "토요일"]
    header_html = '<div class="outlook-grid" style="margin-bottom: 4px;">'
    for idx, d_name in enumerate(day_names):
        col_c = "#dc2626" if idx == 0 else ("#2563eb" if idx == 6 else "#334155")
        header_html += f'<div class="outlook-day-header" style="color: {col_c};">{d_name}</div>'
    header_html += '</div>'
    st.markdown(header_html, unsafe_allow_html=True)

    # 날짜별 셀 렌더링
    grid_html = '<div class="outlook-grid">'
    cur_date = grid_start_date

    for i in range(total_cells):
        is_cur_month = (cur_date.month == m)
        is_today = (cur_date == today_dt)
        date_str = cur_date.strftime("%Y-%m-%d")

        cell_class = "outlook-cell"
        if not is_cur_month:
            cell_class += " outlook-cell-other-month"
        if is_today:
            cell_class += " outlook-cell-today"

        # 해당 일자 일정 필터링 (start_time <= cur_date <= end_time 범위 매칭)
        day_events = df_view[
            (df_view["start_time"].dt.date <= cur_date) &
            (df_view["end_time"].dt.date >= cur_date)
        ]

        # 날짜 숫자 색상 (일: 빨강, 토: 파랑)
        day_color = "#dc2626" if cur_date.weekday() == 6 else ("#2563eb" if cur_date.weekday() == 5 else "#334155")
        today_badge_html = '<span class="outlook-today-badge">오늘</span>' if is_today else ''

        grid_html += f'<div class="{cell_class}">'
        grid_html += f'<div class="outlook-day-num"><span style="color: {day_color};">{cur_date.day}일</span>{today_badge_html}</div>'

        # 일정 칩들 추가
        for _, ev in day_events.iterrows():
            w_name = ev["worker_name"]
            c_info = get_worker_color(w_name)
            subj = str(ev["subject"]).strip()
            # 🌟 작업 내역에서 앞의 [이름]을 분리하여 [이름]만 bold 처리
            clean_task = re.sub(rf"^\[\s*{re.escape(w_name)}\s*\]\s*", "", subj).strip()

            allday = ev.get("is_all_day", False)
            is_leave = ev.get("is_leave", False)

            if allday or is_leave:
                time_tag = "[종일]" if allday else "[휴가]"
            else:
                st_time_str = ev["start_time"].strftime("%H:%M") if hasattr(ev["start_time"], "strftime") else ""
                time_tag = st_time_str

            import html
            safe_w_name = html.escape(str(w_name))
            safe_clean_task = html.escape(str(clean_task))
            leave_icon = "🏖️ " if is_leave else ""
            chip_style = f"background: {c_info['bg']}; border-color: {c_info['border']}; color: {c_info['text']};"
            time_part = f"{leave_icon}{time_tag} " if time_tag else f"{leave_icon}"
            bold_name = f"<b style='font-weight: 800;'>[{safe_w_name}]</b>"
            chip_text = f"{time_part}{bold_name} <span style='font-weight: 400;'>{safe_clean_task}</span>"
            full_title = html.escape(f"[{w_name}] {clean_task}", quote=True)

            grid_html += f'<div class="outlook-chip" style="{chip_style}" title="{full_title} ({ev.get("duration_hours", 1)}h)">{chip_text}</div>'

        grid_html += '</div>'
        cur_date += timedelta(days=1)

    grid_html += '</div>'
    st.markdown(grid_html, unsafe_allow_html=True)
