import re
import time
from datetime import datetime, timedelta
import pandas as pd
import streamlit as st

import plotly.express as px
from .ui_helpers import inject_dialog_title_style, format_raw_chat_display, strip_tz, get_current_kst_time, to_naive_kst, apply_weekend_table_styling
from ...services.email_report_service import EmailReportService
from ...services.email_sender import EmailSender
from ...services.authorized_recipient_service import AuthorizedRecipientService
from ...services.cost_vault_service import CostVaultService
from ...services.team_service import TeamService
from ...services.reward_leave_service import RewardLeaveService
from ...auth.auth_manager import AuthManager
from ...analytics.stats_service import StatsService
from ...config import config


def render_chat_messages_expander(target_df: pd.DataFrame, max_display: int = 20, title_prefix: str = "전체 작업"):
    """모달 내 카카오톡 원본 메시지를 상위 N건으로 일괄 결합 렌더링하여 DOM 오버헤드 및 위젯 딜레이 제거"""
    total_cnt = len(target_df)
    if total_cnt == 0:
        return
    display_cnt = min(total_cnt, max_display)
    title = f"💬 {title_prefix} 카카오톡 원본 메시지 ({total_cnt}건 중 최근 {display_cnt}건)"
    with st.expander(title, expanded=False):
        text_blocks = []
        for i, (_, r) in enumerate(target_df.head(max_display).iterrows()):
            start_str = r['start_time'].strftime('%Y-%m-%d %H:%M') if pd.notna(r.get('start_time')) else ''
            w_name = r.get('worker_name', '')
            c_name = r.get('client_name', '')
            t_desc = r.get('task_description', '')
            est_h = r.get('estimated_hours', 0)
            act_h = r.get('actual_hours', 0)
            header = f"[작업 #{i+1}] {start_str} | {w_name} - {c_name} ({t_desc}) [예정:{est_h}h ➔ 소요:{act_h}h]"
            raw_chat = format_raw_chat_display(r)
            text_blocks.append(f"{header}\n{'-'*60}\n{raw_chat}")
        
        all_text = "\n\n" + f"\n{'='*70}\n\n".join(text_blocks)
        st.code(all_text, language="text")
        if total_cnt > max_display:
            st.caption(f"💡 성능 최적화를 위해 최근 {display_cnt}건만 표시됩니다. (전체 {total_cnt}건)")

@st.dialog("🔍 세부 작업 내역 및 카카오톡 원본 분석", width="large", on_dismiss="ignore")
def show_weekly_detail_dialog(target_worker: str, df_data: pd.DataFrame, default_week_name: str = None):
    inject_dialog_title_style()
    worker_df = df_data[df_data["worker_name"] == target_worker]
    if "status" in worker_df.columns:
        worker_df = worker_df[worker_df["status"].isin(["COMPLETED", "PENDING"])]
    if worker_df.empty:
        st.warning(f"[{target_worker}] 님의 작업 데이터가 없습니다.")
        return

    # 주차 목록 (시간 많은 순 정렬 - 40h/52h 초과 판단은 교육 및 휴가 제외 실근로시간 기준)
    worker_df_work = worker_df[~worker_df["log_type"].fillna("").astype(str).str.contains("교육|휴가")] if "log_type" in worker_df.columns else worker_df
    wk_work_hours = worker_df_work.groupby("week_label")["actual_hours"].sum().to_dict()

    wk_agg = worker_df.groupby("week_label")["actual_hours"].agg(["sum", "count"]).reset_index()
    wk_agg = wk_agg.sort_values(by="sum", ascending=False)

    wk_options = []
    wk_map = {}
    default_pick_idx = 0

    for idx, (_, r) in enumerate(wk_agg.iterrows()):
        lbl = r["week_label"]
        s = round(r["sum"], 1)
        c = int(r["count"])
        work_s = round(wk_work_hours.get(lbl, 0.0), 1)
        alert_icon = " 🚨 (주 52h 초과)" if work_s >= 52.0 else (" ⚠️ (주 40h 초과)" if work_s >= 40.0 else "")
        disp = f"{lbl} ➔ 총 {s}시간 ({c}건){alert_icon}"
        wk_options.append(disp)
        wk_map[disp] = lbl

        # 사용자가 클릭한 셀의 주차가 일치하는 경우 기본 인덱스로 자동 선택!
        if default_week_name and (default_week_name in lbl or lbl in default_week_name):
            default_pick_idx = idx

    st.markdown(f"### 👤 **{target_worker}** 님의 주차별 세부 작업 분석")
    
    col_wk_pick, _ = st.columns([2, 1])
    with col_wk_pick:
        selected_wk_disp = st.selectbox(
            "📆 상세 내역을 확인할 주차를 선택하세요:",
            options=wk_options,
            index=default_pick_idx,
            key=f"modal_wk_select_{target_worker}_{default_pick_idx}"
        )
        target_wk = wk_map.get(selected_wk_disp, "")

    if target_wk:
        detail = worker_df[worker_df["week_label"] == target_wk].sort_values(by="start_time", ascending=True)
        tot_h = round(detail["actual_hours"].sum(), 1)
        tot_cnt = len(detail)
        night_tasks = int(detail["is_night_work"].sum())
        weekend_tasks = int(detail["is_weekend_work"].sum()) if "is_weekend_work" in detail.columns else 0
        clients = list(detail["client_name"].unique())

        # 교육 및 휴가 제외 근로시간 산정 (주 40h / 52h 법정 기준 산정용)
        detail_work = detail[~detail["log_type"].fillna("").astype(str).str.contains("교육|휴가")] if "log_type" in detail.columns else detail
        tot_work_h = round(detail_work["actual_hours"].sum(), 1)
        edu_h = round(tot_h - tot_work_h, 1)

        # 지표 카드 (주 52시간 기준 산정 - 교육 제외 실근로시간 기준)
        m1, m2, m3, m4 = st.columns(4)
        with m1:
            metric_label = "해당 주차 실 근로시간 (교육제외)" if edu_h > 0 else "해당 주차 총 투입 시간"
            delta_msg = f"{round(tot_work_h - 52.0, 1)}h 초과!" if tot_work_h >= 52.0 else "주 52h 이내 정상"
            st.metric(
                metric_label,
                f"{tot_work_h}시간",
                delta=delta_msg,
                delta_color="inverse" if tot_work_h >= 52.0 else "normal",
                help=f"총 투입: {tot_h}h (교육 {edu_h}h 제외됨)" if edu_h > 0 else "교육 제외 실근로시간 기준"
            )
            if edu_h > 0:
                st.caption(f"💡 총 {tot_h}h 중 교육 {edu_h}h 제외됨")
        with m2:
            st.metric("총 작업 건수", f"{tot_cnt}건")
        with m3:
            st.metric("야간 / 주말 작업", f"야간 {night_tasks}건 / 주말 {weekend_tasks}건")
        with m4:
            st.metric("지원 고객사 수", f"{len(clients)}개사")

        # ----------------------------------------------------
        # 🎁 초과 근무 보상 휴가 관리 (지표 카드 바로 아래 배치)
        # ----------------------------------------------------
        st.markdown("---")
        st.markdown("#### 🎁 초과 근무 보상 휴가 부여 및 관리")
        
        curr_reward = RewardLeaveService.get_reward_leave(target_worker, target_wk)

        if curr_reward:
            # 부여자 정보 추출 (기존 등록 건은 '최고 관리자 (기존 승인)'으로 자동 표출)
            granter_name = curr_reward.get("granted_by")
            raw_note = curr_reward.get("note") or ""
            if not granter_name:
                m_g = re.search(r"부여자:\s*([^|)]+)", raw_note)
                granter_name = m_g.group(1).strip() if m_g else "최고 관리자 (기존 승인)"

            clean_note = re.sub(r"\s*\|\s*부여자:.*$", "", raw_note).strip()

            # 등록 시각 한국 시간 깔끔한 포맷팅
            raw_up_time = str(curr_reward.get("updated_at") or "")
            formatted_up_time = raw_up_time
            try:
                clean_time_str = raw_up_time.replace("T", " ").split(".")[0].split("+")[0]
                formatted_up_time = f"{clean_time_str}"
            except Exception:
                pass

            st.markdown("""
            <style>
            div[data-testid="stAlert"] *,
            div[data-testid="stAlert"] p,
            div[data-testid="stAlert"] span,
            div[data-testid="stAlert"] strong,
            div[data-testid="stAlert"] b {
                color: #ffffff !important;
                -webkit-text-fill-color: #ffffff !important;
            }
            </style>
            """, unsafe_allow_html=True)
            st.success(
                f"**보상 휴가 부여 완료: {curr_reward['leave_hours']}시간 ({clean_note})**  \n"
                f"최종 등록 시각: **{formatted_up_time}** &nbsp;|&nbsp; 부여/등록자: 👤 **{granter_name}**"
            )
            col_btn_del, _ = st.columns([1, 2])
            with col_btn_del:
                if AuthManager.is_authenticated():
                    if st.button("🗑️ 보상 휴가 취소/삭제 (미보상 전환)", key=f"del_reward_{target_worker}_{target_wk}", use_container_width=True):
                        RewardLeaveService.delete_reward_leave(target_worker, target_wk)
                        st.toast("보상 휴가 기록이 삭제되었습니다.", icon="🗑️")
                        st.rerun()
                else:
                    st.caption("🔒 보상 휴가 취소/삭제는 관리자 로그인 후 가능합니다.")
        else:
            if tot_work_h >= 52.0:
                danger_html = (
                    '<div class="overwork-danger-box" style="background-color: #fee2e2 !important; background: #fee2e2 !important; border: 1.5px solid #f87171 !important; border-left: 6px solid #ef4444 !important; border-radius: 8px !important; padding: 13px 18px !important; margin-bottom: 14px !important; display: block !important;">'
                    '<div style="color: #7f1d1d !important; font-weight: 800 !important; font-size: 13.5px !important; line-height: 1.6 !important;">'
                    '<span style="font-size: 16px !important; margin-right: 4px;">🚨</span>'
                    f'<span style="color: #000000 !important; font-weight: 900 !important;">주 52시간 초과 근무 <span style="color: #991b1b !important; font-weight: 900;">{round(tot_work_h - 52.0, 1)}시간 발생</span> (교육 제외 {tot_work_h}h, 미보상 상태).</span>'
                    '<span style="color: #1e293b !important; font-weight: 700 !important; margin-left: 4px;">아래에서 보상 휴가를 등록하시면 표의 색상이 <b style="color: #15803d !important;">초록색</b>으로 전환됩니다.</span>'
                    '</div></div>'
                )
                st.markdown(danger_html, unsafe_allow_html=True)
            elif tot_work_h >= 40.0:
                warning_html = (
                    '<div class="overwork-warning-box" style="background-color: #fef08a !important; background: #fef08a !important; border: 1.5px solid #facc15 !important; border-left: 6px solid #ca8a04 !important; border-radius: 8px !important; padding: 13px 18px !important; margin-bottom: 14px !important; display: block !important;">'
                    '<div style="color: #451a03 !important; font-weight: 800 !important; font-size: 13.5px !important; line-height: 1.6 !important;">'
                    '<span style="font-size: 16px !important; margin-right: 4px;">⚠️</span>'
                    f'<span style="color: #000000 !important; font-weight: 900 !important;">주 40시간 초과(교육 제외 {tot_work_h}시간) 주차입니다.</span>'
                    '<span style="color: #1e293b !important; font-weight: 700 !important; margin-left: 6px;">필요 시 보상 휴가를 등록하시면 표에 반영됩니다.</span>'
                    '</div></div>'
                )
                st.markdown(warning_html, unsafe_allow_html=True)
            else:
                st.info("💡 해당 주차는 주 52시간 이내 정상이지만, 필요 시 특별 보상 휴가를 등록할 수 있습니다.")

            if AuthManager.is_authenticated():
                if hasattr(AuthManager, "get_current_user_display_name"):
                    granter_display = AuthManager.get_current_user_display_name()
                else:
                    curr_u = AuthManager.get_current_user() or "관리자"
                    granter_display = curr_u
                st.caption(f"👤 보상 휴가 등록 담당자: **{granter_display}** (등록 시 부여자 정보가 함께 저장됩니다)")
                with st.form(f"form_reward_leave_{target_worker}_{target_wk}"):
                    col_hrs, col_note = st.columns([1, 2])
                    with col_hrs:
                        default_leave_hrs = 8.0 if tot_work_h >= 52.0 else 4.0
                        input_leave_hrs = st.number_input("보상 시간(h):", value=default_leave_hrs, step=0.5, min_value=0.5)
                    with col_note:
                        input_leave_note = st.text_input("보상 내용 및 휴가 메모:", value="대체 휴무 1일 부여 완료" if default_leave_hrs >= 8.0 else "반차 부여 완료")
                    
                    btn_save_reward = st.form_submit_button("💾 보상 휴가 부여 확정 (초록색 전환)", use_container_width=True)
                    if btn_save_reward:
                        RewardLeaveService.save_reward_leave(target_worker, target_wk, input_leave_hrs, input_leave_note, granted_by=granter_display)
                        st.toast(f"🎉 [{target_worker}] 님에게 보상 휴가가 성공적으로 부여되었습니다! (부여자: {granter_display})", icon="✅")
                        st.rerun()
            else:
                st.warning("🔒 **보상 휴가 부여 권한 안내**: 보상 휴가는 **관리자 로그인**을 완료한 사용자만 부여할 수 있습니다. (사이드바 관리자 로그인 메뉴 이용)")

        st.divider()

        # 고객사별 시간 분배 바 차트
        c_grp = detail.groupby("client_name")["actual_hours"].sum().reset_index()
        fig = px.bar(
            c_grp,
            x="client_name",
            y="actual_hours",
            text="actual_hours",
            color="client_name",
            labels={"client_name": "고객사", "actual_hours": "투입시간(h)"},
            title=f"고객사별 투입 시간 분포 (총 {tot_h}h)"
        )
        fig.update_traces(texttemplate='%{text}h', textposition='outside')
        fig.update_layout(height=260, showlegend=False)
        st.plotly_chart(fig, use_container_width=True)

        # 세부 작업 내역 리스트
        st.markdown("#### 📋 세부 작업 내역 원장")
        disp_detail = strip_tz(detail.copy())
        if "end_time" not in disp_detail.columns:
            disp_detail["end_time"] = None
        if "status" in disp_detail.columns:
            disp_detail["status"] = disp_detail["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_detail["status"])

        # 주말/야간 근무 여부 보장
        if "is_weekend_work" not in disp_detail.columns:
            disp_detail["is_weekend_work"] = False
        st_series = pd.to_datetime(disp_detail["start_time"], errors="coerce")
        disp_detail["is_weekend_work"] = disp_detail["is_weekend_work"].fillna(False).astype(bool) | st_series.dt.weekday.isin([5, 6])
        if "is_night_work" not in disp_detail.columns:
            disp_detail["is_night_work"] = False
        disp_detail["is_night_work"] = disp_detail["is_night_work"].fillna(False).astype(bool)

        weekend_cnt = int(disp_detail["is_weekend_work"].sum())
        night_cnt = int(((disp_detail["is_weekend_work"] == False) & (disp_detail["is_night_work"] == True)).sum())
        if weekend_cnt > 0 or night_cnt > 0:
            badges = []
            if weekend_cnt > 0:
                badges.append(f'<span style="background-color: #dc2626; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px; margin-right: 6px;">🏖️ 주말 작업 {weekend_cnt}건 (빨간색)</span>')
            if night_cnt > 0:
                badges.append(f'<span style="background-color: #ea580c; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px;">🌙 평일 야간 {night_cnt}건 (주황색)</span>')
            st.markdown(f'<div style="margin: 6px 0 10px 0; display: flex; align-items: center; flex-wrap: wrap; gap: 6px;">{"".join(badges)}</div>', unsafe_allow_html=True)

        tbl_cols = [
            "start_time", "end_time", "client_name", "task_description",
            "actual_hours", "status", "is_night_work", "is_weekend_work"
        ]
        disp_cols = [c for c in tbl_cols if c in disp_detail.columns]
        tbl_data = disp_detail[disp_cols].rename(columns={
            "start_time": "시작 보고시각",
            "end_time": "완료 보고시각",
            "client_name": "고객사",
            "task_description": "작업내용",
            "actual_hours": "소요(h)",
            "status": "상태",
            "is_night_work": "야간",
            "is_weekend_work": "주말"
        })
        styled_tbl = apply_weekend_table_styling(tbl_data, highlight_scope="full_row")
        st.dataframe(
            styled_tbl,
            use_container_width=True,
            hide_index=True
        )

        # 카카오톡 원본 메시지 아코디언 (상위 20건 제한 경량화)
        render_chat_messages_expander(detail, max_display=20, title_prefix="카카오톡 시작/완료")



# ----------------------------------------------------
# 🌟 5대 핵심 KPI 카드별 세부 내역 팝업 모달 (@st.dialog)
# ----------------------------------------------------
@st.dialog("⏱️ 총 지원 시간 세부 작업 내역", width="large", on_dismiss="ignore")
def show_kpi_total_hours_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    if df_data.empty:
        st.info("데이터가 없습니다.")
        return
    if "status" in df_data.columns:
        df_data = df_data[df_data["status"].isin(["COMPLETED", "PENDING"])]
    if df_data.empty:
        st.info("실제 완료 및 진행 중인 작업 데이터가 없습니다.")
        return
    tot_h = round(df_data["actual_hours"].sum(), 1)
    avg_h = round(df_data["actual_hours"].mean(), 1) if len(df_data) > 0 else 0.0
    st.markdown(f"### ⏱️ 총 지원 시간: **{tot_h:,}시간**  \n*(총 {len(df_data):,}건 / 건당 평균 소요시간: {avg_h}h)*")
    
    c1, c2 = st.columns([1, 1])
    with c1:
        top_clients = df_data.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        fig = px.bar(top_clients, x="actual_hours", y="client_name", orientation="h", text="actual_hours", title="🏢 상위 5개 고객사 투입 시간(h)")
        fig.update_layout(height=220, yaxis={'categoryorder':'total ascending'})
        st.plotly_chart(fig, use_container_width=True)
    with c2:
        top_workers = df_data.groupby("worker_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        fig2 = px.bar(top_workers, x="actual_hours", y="worker_name", orientation="h", text="actual_hours", title="👤 상위 5개 담당자 투입 시간(h)")
        fig2.update_layout(height=220, yaxis={'categoryorder':'total ascending'})
        st.plotly_chart(fig2, use_container_width=True)

    sorted_df = df_data.sort_values(by="start_time", ascending=False).reset_index(drop=True)
    disp_sorted_df = strip_tz(sorted_df.copy())
    if "end_time" not in disp_sorted_df.columns:
        disp_sorted_df["end_time"] = None
    if "status" in disp_sorted_df.columns:
        disp_sorted_df["status"] = disp_sorted_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_sorted_df["status"])
    
    if "is_weekend_work" not in disp_sorted_df.columns:
        disp_sorted_df["is_weekend_work"] = False
    st_s = pd.to_datetime(disp_sorted_df["start_time"], errors="coerce")
    disp_sorted_df["is_weekend_work"] = disp_sorted_df["is_weekend_work"].fillna(False).astype(bool) | st_s.dt.weekday.isin([5, 6])
    if "is_night_work" not in disp_sorted_df.columns:
        disp_sorted_df["is_night_work"] = False
    disp_sorted_df["is_night_work"] = disp_sorted_df["is_night_work"].fillna(False).astype(bool)

    w_cnt = int(disp_sorted_df["is_weekend_work"].sum())
    n_cnt = int(((disp_sorted_df["is_weekend_work"] == False) & (disp_sorted_df["is_night_work"] == True)).sum())
    st.markdown("#### 📋 전체 지원 작업 상세 목록")
    if w_cnt > 0 or n_cnt > 0:
        badges = []
        if w_cnt > 0:
            badges.append(f'<span style="background-color: #dc2626; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px; margin-right: 6px;">🏖️ 주말 작업 {w_cnt}건 (빨간색)</span>')
        if n_cnt > 0:
            badges.append(f'<span style="background-color: #ea580c; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px;">🌙 평일 야간 {n_cnt}건 (주황색)</span>')
        st.markdown(f'<div style="margin: 4px 0 8px 0; display: flex; align-items: center; flex-wrap: wrap; gap: 6px;">{"".join(badges)}</div>', unsafe_allow_html=True)
    st.caption("💡 표에서 특정 행을 클릭하시면, 해당 작업의 **카카오톡 시작/완료 원본 메시지**를 바로 아래에서 확인하실 수 있습니다.")

    total_cols = [
        "start_time", "end_time", "worker_name", "worker_team",
        "client_name", "task_description", "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"
    ]
    disp_total_cols = [c for c in total_cols if c in disp_sorted_df.columns]
    tbl_total_data = disp_sorted_df[disp_total_cols].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_total_tbl = apply_weekend_table_styling(tbl_total_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_total_tbl,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row"
    )

    # 행 선택 시 카카오톡 원본 메시지 노출
    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_idx = sel_tbl.selection.rows[0]
        sel_row = sorted_df.iloc[sel_idx]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(sorted_df, max_display=20, title_prefix="전체 작업")


@st.dialog("📋 총 작업 건수 세부 내역 (완료 / 진행 중)", width="large", on_dismiss="ignore")
def show_kpi_total_tasks_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    if df_data.empty:
        st.info("데이터가 없습니다.")
        return
    if "status" in df_data.columns:
        df_data = df_data[df_data["status"].isin(["COMPLETED", "PENDING"])]
    if df_data.empty:
        st.info("실제 완료 및 진행 중인 작업 데이터가 없습니다.")
        return
    comp_df = df_data[df_data["status"] == "COMPLETED"].sort_values(by="start_time", ascending=False).reset_index(drop=True)
    pend_df = df_data[df_data["status"] == "PENDING"].sort_values(by="start_time", ascending=False).reset_index(drop=True)
    
    st.markdown(f"### 📋 총 작업 건수: **{len(df_data):,}건** (🟢 완료 {len(comp_df)}건 | 🟡 진행 중 {len(pend_df)}건)")
    
    t_tab1, t_tab2 = st.tabs([f"🟢 완료된 작업 ({len(comp_df)}건)", f"🟡 진행 중인 작업 ({len(pend_df)}건)"])
    with t_tab1:
        st.caption("💡 표에서 행을 클릭하시면 해당 작업의 **카카오톡 시작/완료 원본 메시지**가 아래에 표시됩니다.")
        disp_comp = strip_tz(comp_df.copy())
        if "end_time" not in disp_comp.columns:
            disp_comp["end_time"] = None
        st_s1 = pd.to_datetime(disp_comp["start_time"], errors="coerce")
        if "is_weekend_work" not in disp_comp.columns:
            disp_comp["is_weekend_work"] = False
        disp_comp["is_weekend_work"] = disp_comp["is_weekend_work"].fillna(False).astype(bool) | st_s1.dt.weekday.isin([5, 6])
        if "is_night_work" not in disp_comp.columns:
            disp_comp["is_night_work"] = False
        disp_comp["is_night_work"] = disp_comp["is_night_work"].fillna(False).astype(bool)

        comp_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "estimated_hours", "actual_hours", "is_night_work", "is_weekend_work"]
        avail_comp = [c for c in comp_cols if c in disp_comp.columns]
        tbl_comp = disp_comp[avail_comp].rename(columns={
            "start_time": "시작 보고시각",
            "end_time": "완료 보고시각",
            "worker_name": "담당자",
            "worker_team": "소속팀",
            "client_name": "고객사",
            "task_description": "작업내용",
            "estimated_hours": "예정(h)",
            "actual_hours": "소요(h)",
            "is_night_work": "야간",
            "is_weekend_work": "주말"
        })
        styled_comp = apply_weekend_table_styling(tbl_comp, highlight_scope="full_row")
        sel_t1 = st.dataframe(
            styled_comp,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="comp_tasks_table"
        )
        if sel_t1 and hasattr(sel_t1, "selection") and sel_t1.selection.rows:
            sel_r1 = comp_df.iloc[sel_t1.selection.rows[0]]
            st.markdown(f"##### 💬 [{sel_r1['worker_name']} | {sel_r1['client_name']}] 카카오톡 대화 원본")
            st.code(format_raw_chat_display(sel_r1), language="text")

    with t_tab2:
        if pend_df.empty:
            st.success("🎉 현재 진행 중(미완료)인 잔여 작업이 없습니다!")
        else:
            st.caption("💡 표에서 행을 클릭하시면 시작 보고 원본 메시지가 표시됩니다.")
            disp_pend = strip_tz(pend_df.copy())
            disp_pend["end_time"] = None  # 🌟 진행 중인 작업은 미완료 상태이므로 완료 보고시각은 None 보장
            
            # 🛡️ PENDING 다일 작업의 일일 9.0h 예정시간 및 (1/N일차) 표기 안전 보장 (27h 표출 원천 방지)
            for p_i, p_r in disp_pend.iterrows():
                raw_s = str(p_r.get("raw_start_message") or "")
                m_d = re.search(r'(\d+(?:\.\d+)?)\s*(?:days?|d(?![a-zA-Z])|D|일)', raw_s, re.IGNORECASE)
                if m_d and float(m_d.group(1)) >= 1.5:
                    tot_d = int(float(m_d.group(1)))
                    disp_pend.at[p_i, "estimated_hours"] = 9.0
                    cur_desc = str(p_r.get("task_description") or "").strip()
                    if not re.search(r'\(\d+/\d+일차\)', cur_desc):
                        disp_pend.at[p_i, "task_description"] = f"{cur_desc} (1/{tot_d}일차)"
            st_s2 = pd.to_datetime(disp_pend["start_time"], errors="coerce")
            if "is_weekend_work" not in disp_pend.columns:
                disp_pend["is_weekend_work"] = False
            disp_pend["is_weekend_work"] = disp_pend["is_weekend_work"].fillna(False).astype(bool) | st_s2.dt.weekday.isin([5, 6])
            if "is_night_work" not in disp_pend.columns:
                disp_pend["is_night_work"] = False
            disp_pend["is_night_work"] = disp_pend["is_night_work"].fillna(False).astype(bool)

            pend_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "estimated_hours", "is_night_work", "is_weekend_work"]
            avail_pend = [c for c in pend_cols if c in disp_pend.columns]
            tbl_pend = disp_pend[avail_pend].rename(columns={
                "start_time": "시작 보고시각",
                "end_time": "완료 보고시각",
                "worker_name": "담당자",
                "worker_team": "소속팀",
                "client_name": "고객사",
                "task_description": "작업내용",
                "estimated_hours": "예정(h)",
                "is_night_work": "야간",
                "is_weekend_work": "주말"
            })
            styled_pend = apply_weekend_table_styling(tbl_pend, highlight_scope="full_row")
            sel_t2 = st.dataframe(
                styled_pend,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                key="pend_tasks_table"
            )
            if sel_t2 and hasattr(sel_t2, "selection") and sel_t2.selection.rows:
                sel_r2 = pend_df.iloc[sel_t2.selection.rows[0]]
                st.markdown(f"##### 💬 [{sel_r2['worker_name']} | {sel_r2['client_name']}] 카카오톡 시작 보고 원본")
                st_time = sel_r2['start_time'].strftime('%Y-%m-%d %H:%M') if pd.notna(sel_r2['start_time']) else '시각 미상'
                st.code(f"시작 보고 ({st_time}): {sel_r2.get('raw_start_message', '')}", language="text")


@st.dialog("👥 투입 인원 및 팀원별 공수 상세", width="large", on_dismiss="ignore")
def show_kpi_workers_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    if df_data.empty:
        st.info("데이터가 없습니다.")
        return
    if "status" in df_data.columns:
        df_data = df_data[df_data["status"].isin(["COMPLETED", "PENDING"])]
    if df_data.empty:
        st.info("실제 완료 및 진행 중인 작업 데이터가 없습니다.")
        return
    w_summary = StatsService.get_worker_summary(df_data)
    st.markdown(f"### 👥 총 투입 인원: **{len(w_summary)}명** (1인당 평균 {round(df_data['actual_hours'].sum() / max(len(w_summary), 1), 1)}h)")
    
    disp_cols = ["worker_name", "team", "title", "total_hours", "total_tasks", "weekday_day_tasks", "weekday_night_tasks", "weekend_tasks", "avg_hours"]
    avail_cols = [c for c in disp_cols if c in w_summary.columns]
    disp_summary = w_summary[avail_cols].rename(columns={
        "worker_name": "담당자",
        "team": "소속팀",
        "title": "직급",
        "total_hours": "총 투입시간(h)",
        "total_tasks": "작업 건수",
        "weekday_day_tasks": "평일주간 건수",
        "weekday_night_tasks": "평일야간 건수",
        "weekend_tasks": "주말 건수",
        "avg_hours": "건당 평균(h)"
    })
    st.dataframe(
        disp_summary,
        use_container_width=True,
        hide_index=True
    )


@st.dialog("🌙 야간 / 주말 긴급 작업 세부 내역", width="large", on_dismiss="ignore")
def show_kpi_urgent_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    if df_data.empty:
        st.info("데이터가 없습니다.")
        return
    if "status" in df_data.columns:
        df_data = df_data[df_data["status"].isin(["COMPLETED", "PENDING"])]
    if df_data.empty:
        st.info("실제 완료 및 진행 중인 작업 데이터가 없습니다.")
        return
    night_df = df_data[df_data["is_night_work"] == True].sort_values(by="start_time", ascending=False).reset_index(drop=True) if "is_night_work" in df_data.columns else pd.DataFrame()
    weekend_df = df_data[df_data["is_weekend_work"] == True].sort_values(by="start_time", ascending=False).reset_index(drop=True) if "is_weekend_work" in df_data.columns else pd.DataFrame()
    
    st.markdown(f"### 🌙 긴급 작업: 총 **{len(night_df) + len(weekend_df)}건** (🌙 야간 {len(night_df)}건 | 🏖️ 주말 {len(weekend_df)}건)")
    
    u_tab1, u_tab2 = st.tabs([f"🌙 야간 작업 목록 ({len(night_df)}건)", f"🏖️ 주말 작업 목록 ({len(weekend_df)}건)"])
    with u_tab1:
        if night_df.empty:
            st.info("야간 작업 내역이 없습니다.")
        else:
            st.caption("💡 표에서 행을 클릭하시면 **카카오톡 시작/완료 보고 원본 대화**가 아래에 표시됩니다.")
            disp_night = strip_tz(night_df.copy())
            if "end_time" not in disp_night.columns:
                disp_night["end_time"] = None
            st_sn = pd.to_datetime(disp_night["start_time"], errors="coerce")
            if "is_weekend_work" not in disp_night.columns:
                disp_night["is_weekend_work"] = False
            disp_night["is_weekend_work"] = disp_night["is_weekend_work"].fillna(False).astype(bool) | st_sn.dt.weekday.isin([5, 6])
            if "is_night_work" not in disp_night.columns:
                disp_night["is_night_work"] = True
            disp_night["is_night_work"] = disp_night["is_night_work"].fillna(True).astype(bool)

            u_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "actual_hours", "is_night_work", "is_weekend_work"]
            avail_un = [c for c in u_cols if c in disp_night.columns]
            tbl_un = disp_night[avail_un].rename(columns={
                "start_time": "시작 보고시각",
                "end_time": "완료 보고시각",
                "worker_name": "담당자",
                "worker_team": "소속팀",
                "client_name": "고객사",
                "task_description": "작업내용",
                "actual_hours": "소요(h)",
                "is_night_work": "야간",
                "is_weekend_work": "주말"
            })
            styled_un = apply_weekend_table_styling(tbl_un, highlight_scope="full_row")
            sel_u1 = st.dataframe(
                styled_un,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                key="night_tasks_table"
            )
            if sel_u1 and hasattr(sel_u1, "selection") and sel_u1.selection.rows:
                sel_un = night_df.iloc[sel_u1.selection.rows[0]]
                st.markdown(f"##### 💬 [{sel_un['worker_name']} | {sel_un['client_name']}] 야간 작업 카카오톡 원본")
                st.code(format_raw_chat_display(sel_un), language="text")

    with u_tab2:
        if weekend_df.empty:
            st.info("주말 작업 내역이 없습니다.")
        else:
            st.caption("💡 표에서 행을 클릭하시면 **카카오톡 시작/완료 보고 원본 대화**가 아래에 표시됩니다.")
            disp_weekend = strip_tz(weekend_df.copy())
            if "end_time" not in disp_weekend.columns:
                disp_weekend["end_time"] = None
            st_sw = pd.to_datetime(disp_weekend["start_time"], errors="coerce")
            disp_weekend["is_weekend_work"] = True
            if "is_night_work" not in disp_weekend.columns:
                disp_weekend["is_night_work"] = False
            disp_weekend["is_night_work"] = disp_weekend["is_night_work"].fillna(False).astype(bool)

            uw_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "actual_hours", "is_night_work", "is_weekend_work"]
            avail_uw = [c for c in uw_cols if c in disp_weekend.columns]
            tbl_uw = disp_weekend[avail_uw].rename(columns={
                "start_time": "시작 보고시각",
                "end_time": "완료 보고시각",
                "worker_name": "담당자",
                "worker_team": "소속팀",
                "client_name": "고객사",
                "task_description": "작업내용",
                "actual_hours": "소요(h)",
                "is_night_work": "야간",
                "is_weekend_work": "주말"
            })
            styled_uw = apply_weekend_table_styling(tbl_uw, highlight_scope="full_row")
            sel_u2 = st.dataframe(
                styled_uw,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                key="weekend_tasks_table"
            )
            if sel_u2 and hasattr(sel_u2, "selection") and sel_u2.selection.rows:
                sel_uw = weekend_df.iloc[sel_u2.selection.rows[0]]
                st.markdown(f"##### 💬 [{sel_uw['worker_name']} | {sel_uw['client_name']}] 주말 작업 카카오톡 원본")
                st.code(format_raw_chat_display(sel_uw), language="text")


@st.dialog("⚠️ 예정 시간 초과 작업 세부 내역 및 카카오톡 원본 확인", width="large", on_dismiss="ignore")
def show_kpi_overdue_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    if df_data.empty:
        st.info("데이터가 없습니다.")
        return
    if "status" in df_data.columns:
        df_data = df_data[df_data["status"].isin(["COMPLETED", "PENDING"])]
    if df_data.empty:
        st.info("실제 완료 및 진행 중인 작업 데이터가 없습니다.")
        return
    # 예정 시간이 0h 초과인 작업 중에서 실제 소요 시간이 예정 시간을 초과한 건만 필터링 (0h 미입력 건은 제외)
    overdue_df = df_data[(df_data["actual_hours"] > df_data["estimated_hours"]) & (df_data["estimated_hours"] > 0)].copy()
    if not overdue_df.empty:
        overdue_df["diff_hours"] = (overdue_df["actual_hours"] - overdue_df["estimated_hours"]).round(1)
        overdue_df = overdue_df.sort_values(by="diff_hours", ascending=False).reset_index(drop=True)
        
    valid_est_df = df_data[df_data["estimated_hours"] > 0]
    denom = len(valid_est_df) if not valid_est_df.empty else len(df_data)
    overdue_rate = round(len(overdue_df) / max(denom, 1) * 100, 1)
    st.markdown(f"### ⚠️ 예정 시간 초과 작업: 총 **{len(overdue_df)}건** (초과율 {overdue_rate}%)")
    
    if overdue_df.empty:
        st.success("🎉 예정 시간을 초과한 작업이 전혀 없습니다!")
    else:
        st.caption("💡 **표에서 확인하고 싶은 작업 행을 클릭**하시면, 해당 작업의 **카카오톡 시작 보고 & 완료 보고 원본 메시지 전문**과 **지연 괴리 사유**를 바로 아래에서 상세히 확인하실 수 있습니다.")
        
        disp_overdue = strip_tz(overdue_df.copy())
        if "end_time" not in disp_overdue.columns:
            disp_overdue["end_time"] = None
        st_so = pd.to_datetime(disp_overdue["start_time"], errors="coerce")
        if "is_weekend_work" not in disp_overdue.columns:
            disp_overdue["is_weekend_work"] = False
        disp_overdue["is_weekend_work"] = disp_overdue["is_weekend_work"].fillna(False).astype(bool) | st_so.dt.weekday.isin([5, 6])
        if "is_night_work" not in disp_overdue.columns:
            disp_overdue["is_night_work"] = False
        disp_overdue["is_night_work"] = disp_overdue["is_night_work"].fillna(False).astype(bool)

        tbl_od = disp_overdue[[
            "start_time", "end_time", "worker_name", "worker_team",
            "client_name", "task_description", "estimated_hours",
            "actual_hours", "diff_hours", "is_night_work", "is_weekend_work"
        ]].rename(columns={
            "start_time": "시작 보고시각",
            "end_time": "완료 보고시각",
            "worker_name": "담당자",
            "worker_team": "소속팀",
            "client_name": "고객사",
            "task_description": "작업내용",
            "estimated_hours": "예정(h)",
            "actual_hours": "실제소요(h)",
            "diff_hours": "초과시간(+h)",
            "is_night_work": "야간",
            "is_weekend_work": "주말"
        })
        styled_od = apply_weekend_table_styling(tbl_od, highlight_scope="full_row")
        sel_overdue = st.dataframe(
            styled_od,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="overdue_tasks_table"
        )

        # 사용자가 행을 클릭했을 때 나타나는 카카오톡 원본 & 괴리 분석 박스
        if sel_overdue and hasattr(sel_overdue, "selection") and sel_overdue.selection.rows:
            sel_idx = sel_overdue.selection.rows[0]
            sel_row = overdue_df.iloc[sel_idx]
            
            st.markdown("---")
            st.markdown(f"#### 🔍 [선택 작업 괴리 분석] **{sel_row['worker_name']}** - **{sel_row['client_name']}** (`{sel_row['task_description']}`)")
            
            c_est, c_act, c_diff = st.columns(3)
            with c_est:
                st.metric("예정 시간", f"{sel_row['estimated_hours']}시간")
            with c_act:
                st.metric("실제 소요시간", f"{sel_row['actual_hours']}시간", delta=f"+{sel_row['diff_hours']}h 초과 지연", delta_color="inverse")
            with c_diff:
                st.metric("보고 일시", f"{sel_row['start_time'].strftime('%Y-%m-%d %H:%M') if pd.notna(sel_row['start_time']) else ''}")

            st_time = sel_row['start_time'].strftime('%Y-%m-%d %H:%M') if pd.notna(sel_row['start_time']) else ''
            ed_time = sel_row['end_time'].strftime('%Y-%m-%d %H:%M') if pd.notna(sel_row['end_time']) else ''

            st.markdown(f"**💬 카카오톡 시작 보고 원본 메시지 ({st_time}):**")
            st.code(sel_row.get("raw_start_message", "(원본 없음)"), language="text")

            ed_label = f" ({ed_time})" if ed_time else ""
            st.markdown(f"**💬 카카오톡 완료 보고 원본 메시지{ed_label} (실제 지연/괴리 사유 확인):**")
            st.code(sel_row.get("raw_end_message", "(완료 메시지 없음 - 예정시간 초과로 인한 자동완료 처리)"), language="text")

        render_chat_messages_expander(overdue_df, max_display=20, title_prefix="초과 작업")



@st.dialog("👤 팀원 전체 작업 상세 내역", width="large", on_dismiss="ignore")
def show_worker_all_tasks_dialog(worker_name: str, df_data: pd.DataFrame):
    inject_dialog_title_style()
    w_df = df_data[df_data["worker_name"] == worker_name].sort_values(by="start_time", ascending=False).reset_index(drop=True)
    if w_df.empty:
        st.info(f"[{worker_name}] 님의 작업 데이터가 없습니다.")
        return

    tot_h = round(w_df["actual_hours"].sum(), 1)
    tot_cnt = len(w_df)
    night_cnt = int(((w_df["is_weekend_work"] == False) & (w_df["is_night_work"] == True)).sum())
    weekend_cnt = int(w_df["is_weekend_work"].sum())
    day_cnt = tot_cnt - night_cnt - weekend_cnt
    
    st.markdown(f"### 👤 **{worker_name}** 님의 전체 작업 내역 (총 **{tot_h}시간** / **{tot_cnt}건**)")
    st.markdown(f"☀️ 평일 주간: **{day_cnt}건** | 🌙 평일 야간: **{night_cnt}건** *(주황색 행)* | 🏖️ **주말: {weekend_cnt}건** *(빨간색 행)*")
    if weekend_cnt > 0 or night_cnt > 0:
        badges = []
        if weekend_cnt > 0:
            badges.append(f'<span style="background-color: #dc2626; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px; margin-right: 6px;">🏖️ 주말 작업 {weekend_cnt}건 (빨간색)</span>')
        if night_cnt > 0:
            badges.append(f'<span style="background-color: #ea580c; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px;">🌙 평일 야간 {night_cnt}건 (주황색)</span>')
        st.markdown(f'<div style="margin: 8px 0 10px 0; display: flex; align-items: center; flex-wrap: wrap; gap: 6px;">{"".join(badges)}</div>', unsafe_allow_html=True)
    
    st.caption("💡 표에서 행을 클릭하시면 해당 작업의 **카카오톡 시작/완료 보고 원본 대화**가 아래에 표시됩니다.")
    disp_w_df = strip_tz(w_df.copy())
    if "end_time" not in disp_w_df.columns:
        disp_w_df["end_time"] = None
    if "status" in disp_w_df.columns:
        disp_w_df["status"] = disp_w_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_w_df["status"])
    disp_tbl_data = disp_w_df[[
        "start_time", "end_time", "client_name", "task_description",
        "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"
    ]].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_tbl_data = apply_weekend_table_styling(disp_tbl_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_tbl_data,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"worker_all_tasks_table_{worker_name}"
    )

    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_row = w_df.iloc[sel_tbl.selection.rows[0]]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(w_df, max_display=20, title_prefix="전체 작업")


@st.dialog("🔍 작업 구분별 세부 내역", width="large", on_dismiss="ignore")
def show_worker_category_tasks_dialog(worker_name: str, category: str, df_data: pd.DataFrame):
    inject_dialog_title_style()
    w_df = df_data[df_data["worker_name"] == worker_name].copy()
    
    if "주말" in category:
        cat_df = w_df[w_df["is_weekend_work"] == True].sort_values(by="start_time", ascending=False).reset_index(drop=True)
        cat_icon = "🏖️"
        cat_name = "주말 작업 (야간포함)"
    elif "야간" in category:
        cat_df = w_df[(w_df["is_weekend_work"] == False) & (w_df["is_night_work"] == True)].sort_values(by="start_time", ascending=False).reset_index(drop=True)
        cat_icon = "🌙"
        cat_name = "평일 야간 작업 (18시~06시, 1h 이상)"
    else:
        cat_df = w_df[(w_df["is_weekend_work"] == False) & (w_df["is_night_work"] == False)].sort_values(by="start_time", ascending=False).reset_index(drop=True)
        cat_icon = "☀️"
        cat_name = "평일 주간 작업"

    if cat_df.empty:
        st.info(f"[{worker_name}] 님의 [{cat_icon} {cat_name}]에 해당하는 작업 데이터가 없습니다.")
        return

    tot_h = round(cat_df["actual_hours"].sum(), 1)
    tot_cnt = len(cat_df)
    
    st.markdown(f"### {cat_icon} **{worker_name}** 님의 **[{cat_name}]** 세부 내역 (총 **{tot_h}시간** / **{tot_cnt}건**)")

    disp_cat_df = strip_tz(cat_df.copy())
    if "end_time" not in disp_cat_df.columns:
        disp_cat_df["end_time"] = None
    if "status" in disp_cat_df.columns:
        disp_cat_df["status"] = disp_cat_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_cat_df["status"])

    st_sc = pd.to_datetime(disp_cat_df["start_time"], errors="coerce")
    if "is_weekend_work" not in disp_cat_df.columns:
        disp_cat_df["is_weekend_work"] = False
    disp_cat_df["is_weekend_work"] = disp_cat_df["is_weekend_work"].fillna(False).astype(bool) | st_sc.dt.weekday.isin([5, 6])
    if "is_night_work" not in disp_cat_df.columns:
        disp_cat_df["is_night_work"] = False
    disp_cat_df["is_night_work"] = disp_cat_df["is_night_work"].fillna(False).astype(bool)

    w_cnt = int(disp_cat_df["is_weekend_work"].sum())
    n_cnt = int(((disp_cat_df["is_weekend_work"] == False) & (disp_cat_df["is_night_work"] == True)).sum())
    if w_cnt > 0 or n_cnt > 0:
        badges = []
        if w_cnt > 0:
            badges.append(f'<span style="background-color: #dc2626; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px; margin-right: 6px;">🏖️ 주말 작업 {w_cnt}건 (빨간색)</span>')
        if n_cnt > 0:
            badges.append(f'<span style="background-color: #ea580c; color: #ffffff; padding: 4px 10px; border-radius: 4px; font-weight: bold; font-size: 12.5px;">🌙 평일 야간 {n_cnt}건 (주황색)</span>')
        st.markdown(f'<div style="margin: 4px 0 8px 0; display: flex; align-items: center; flex-wrap: wrap; gap: 6px;">{"".join(badges)}</div>', unsafe_allow_html=True)

    st.caption("💡 표에서 특정 행을 클릭하시면, 해당 작업의 **카카오톡 시작/완료 보고 원본 대화**가 아래에 표시됩니다.")

    cat_cols = [
        "start_time", "end_time", "client_name", "task_description",
        "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"
    ]
    avail_cat_cols = [c for c in cat_cols if c in disp_cat_df.columns]
    disp_cat_tbl_data = disp_cat_df[avail_cat_cols].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_cat_tbl = apply_weekend_table_styling(disp_cat_tbl_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_cat_tbl,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"worker_cat_table_{worker_name}_{category}"
    )

    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_row = cat_df.iloc[sel_tbl.selection.rows[0]]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(cat_df, max_display=20, title_prefix=f"전체 [{cat_name}]")




@st.dialog("🏢 팀별 세부 작업 원장 및 카카오톡 원본", width="large", on_dismiss="ignore")
def show_team_work_logs_dialog(team_name: str, team_logs_df: pd.DataFrame):
    """팀 클릭 시 열리는 상세 작업 원장 모달 팝업"""
    inject_dialog_title_style()
    if team_logs_df.empty:
        st.info(f"[{team_name}]의 작업 데이터가 없습니다.")
        return

    tot_h = round(team_logs_df["actual_hours"].sum(), 1)
    tot_tasks = len(team_logs_df)
    tot_w = team_logs_df["worker_name"].nunique()
    tot_c = team_logs_df["client_name"].nunique()
    comp_cnt = int((team_logs_df["status"] == "COMPLETED").sum())
    pend_cnt = int((team_logs_df["status"] == "PENDING").sum())
    night_cnt = int((team_logs_df["is_night_work"] == True).sum()) if "is_night_work" in team_logs_df.columns else 0

    st.markdown(f"### 🏢 **{team_name}** 세부 작업 원장")
    # 상단 요약 배너
    st.markdown(
        f"""<div style="display: flex; gap: 10px; margin-bottom: 16px; background: #ffffff; border: 1px solid #e1e4e8; border-radius: 8px; padding: 10px 14px; flex-wrap: wrap; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
<span style="color: #005073; font-weight: 700;">⏱️ 총 공수: <b>{tot_h}h</b> ({tot_tasks}건)</span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #4f46e5; font-weight: 700;">👥 투입 인원: <b>{tot_w}명</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #d97706; font-weight: 700;">🏢 고객사: <b>{tot_c}개사</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #dc2626; font-weight: 700;">🌙 야간작업: <b>{night_cnt}건</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #0f5132; font-weight: 700;">✅ 완료 {comp_cnt}건 / ⏳ 진행 {pend_cnt}건</span>
</div>""",
        unsafe_allow_html=True
    )

    c1, c2 = st.columns([1, 1])
    with c1:
        top_clients = team_logs_df.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        if not top_clients.empty:
            fig1 = px.bar(top_clients, x="actual_hours", y="client_name", orientation="h", text="actual_hours", title=f"🏢 {team_name} 상위 고객사 투입 시간(h)")
            fig1.update_layout(height=200, yaxis={'categoryorder': 'total ascending'}, margin=dict(l=20, r=20, t=35, b=20))
            st.plotly_chart(fig1, use_container_width=True)
    with c2:
        top_workers = team_logs_df.groupby("worker_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        if not top_workers.empty:
            fig2 = px.bar(top_workers, x="actual_hours", y="worker_name", orientation="h", text="actual_hours", title=f"👤 {team_name} 상위 팀원 투입 시간(h)")
            fig2.update_layout(height=200, yaxis={'categoryorder': 'total ascending'}, margin=dict(l=20, r=20, t=35, b=20))
            st.plotly_chart(fig2, use_container_width=True)

    sorted_df = team_logs_df.sort_values(by="start_time", ascending=False).reset_index(drop=True)
    disp_sorted_df = strip_tz(sorted_df.copy())
    if "end_time" not in disp_sorted_df.columns:
        disp_sorted_df["end_time"] = None
    if "status" in disp_sorted_df.columns:
        disp_sorted_df["status"] = disp_sorted_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_sorted_df["status"])

    st.markdown("#### 📋 팀 전체 지원 작업 상세 원장")
    st.caption("💡 표에서 특정 행을 클릭하시면, 해당 작업의 **카카오톡 시작/완료 원본 메시지**를 바로 아래에서 확인하실 수 있습니다.")

    table_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"]
    avail_cols = [col for col in table_cols if col in disp_sorted_df.columns]

    disp_team_data = disp_sorted_df[avail_cols].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_team_data = apply_weekend_table_styling(disp_team_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_team_data,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"tbl_team_popup_{abs(hash(str(team_name))) % 100000}"
    )

    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_idx = sel_tbl.selection.rows[0]
        sel_row = sorted_df.iloc[sel_idx]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(sorted_df, max_display=20, title_prefix="전체 작업")


@st.dialog("📆 주차별 세부 지원 내역 및 카카오톡 원본", width="large", on_dismiss="ignore")
def show_week_summary_dialog(week_title: str, week_df: pd.DataFrame):
    """주차별 막대 클릭 시 열리는 상세 작업 내역 모달 팝업"""
    inject_dialog_title_style()
    if week_df.empty:
        st.info("해당 주차의 작업 데이터가 없습니다.")
        return

    tot_h = round(week_df["actual_hours"].sum(), 1)
    tot_tasks = len(week_df)
    tot_w = week_df["worker_name"].nunique()
    tot_c = week_df["client_name"].nunique()
    comp_cnt = int((week_df["status"] == "COMPLETED").sum())
    pend_cnt = int((week_df["status"] == "PENDING").sum())

    st.markdown(f"### 📆 **{week_title}** 세부 지원 내역")
    # 상단 요약 배너
    st.markdown(
        f"""<div style="display: flex; gap: 10px; margin-bottom: 16px; background: #ffffff; border: 1px solid #e1e4e8; border-radius: 8px; padding: 10px 14px; flex-wrap: wrap; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
<span style="color: #005073; font-weight: 700;">⏱️ 총 공수: <b>{tot_h}h</b> ({tot_tasks}건)</span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #4f46e5; font-weight: 700;">👥 투입 인원: <b>{tot_w}명</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #d97706; font-weight: 700;">🏢 고객사: <b>{tot_c}개사</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #0f5132; font-weight: 700;">✅ 완료 {comp_cnt}건 / ⏳ 진행 {pend_cnt}건</span>
</div>""",
        unsafe_allow_html=True
    )

    c1, c2 = st.columns([1, 1])
    with c1:
        top_clients = week_df.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        if not top_clients.empty:
            fig1 = px.bar(top_clients, x="actual_hours", y="client_name", orientation="h", text="actual_hours", title="🏢 상위 고객사 투입 시간(h)")
            fig1.update_layout(height=200, yaxis={'categoryorder': 'total ascending'}, margin=dict(l=20, r=20, t=35, b=20))
            st.plotly_chart(fig1, use_container_width=True)
    with c2:
        top_workers = week_df.groupby("worker_name")["actual_hours"].sum().sort_values(ascending=False).head(5).reset_index()
        if not top_workers.empty:
            fig2 = px.bar(top_workers, x="actual_hours", y="worker_name", orientation="h", text="actual_hours", title="👤 상위 담당자 투입 시간(h)")
            fig2.update_layout(height=200, yaxis={'categoryorder': 'total ascending'}, margin=dict(l=20, r=20, t=35, b=20))
            st.plotly_chart(fig2, use_container_width=True)

    sorted_df = week_df.sort_values(by="start_time", ascending=False).reset_index(drop=True)
    disp_sorted_df = strip_tz(sorted_df.copy())
    if "end_time" not in disp_sorted_df.columns:
        disp_sorted_df["end_time"] = None
    if "status" in disp_sorted_df.columns:
        disp_sorted_df["status"] = disp_sorted_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_sorted_df["status"])

    st.markdown("#### 📋 해당 주차 전체 작업 상세 목록")
    st.caption("💡 표에서 특정 행을 클릭하시면, 해당 작업의 **카카오톡 시작/완료 원본 메시지**를 바로 아래에서 확인하실 수 있습니다.")

    table_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"]
    avail_cols = [col for col in table_cols if col in disp_sorted_df.columns]

    disp_week_data = disp_sorted_df[avail_cols].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_week_data = apply_weekend_table_styling(disp_week_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_week_data,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"tbl_week_popup_{abs(hash(week_title)) % 100000}"
    )

    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_idx = sel_tbl.selection.rows[0]
        sel_row = sorted_df.iloc[sel_idx]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(sorted_df, max_display=20, title_prefix="전체 작업")


@st.dialog("📅 일자별 세부 작업 내역", width="large", on_dismiss="ignore")
def show_calendar_day_dialog(date_title: str, day_df: pd.DataFrame):
    """일자 클릭 시 열리는 상세 작업 내역 원장 모달 팝업"""
    inject_dialog_title_style()
    if day_df.empty:
        st.info("해당 일자에 등록된 작업 내역이 없습니다.")
        return

    tot_h = round(day_df["actual_hours"].sum(), 1)
    tot_tasks = len(day_df)
    tot_w = day_df["worker_name"].nunique()
    tot_c = day_df["client_name"].nunique()
    comp_cnt = int((day_df["status"] == "COMPLETED").sum())
    pend_cnt = int((day_df["status"] == "PENDING").sum())

    st.markdown(f"### 📅 **{date_title}** 세부 작업 원장")
    # 상단 요약 배너
    st.markdown(
        f"""<div style="display: flex; gap: 10px; margin-bottom: 16px; background: #ffffff; border: 1px solid #e1e4e8; border-radius: 8px; padding: 10px 14px; flex-wrap: wrap; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
<span style="color: #005073; font-weight: 700;">⏱️ 총 공수: <b>{tot_h}h</b> ({tot_tasks}건)</span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #4f46e5; font-weight: 700;">👥 투입 인원: <b>{tot_w}명</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #d97706; font-weight: 700;">🏢 고객사: <b>{tot_c}개사</b></span>
<span style="color: #cbd5e1;">|</span>
<span style="color: #0f5132; font-weight: 700;">✅ 완료 {comp_cnt}건 / ⏳ 진행 {pend_cnt}건</span>
</div>""",
        unsafe_allow_html=True
    )

    sorted_df = day_df.sort_values(by="start_time", ascending=True).reset_index(drop=True)
    disp_sorted_df = strip_tz(sorted_df.copy())
    if "end_time" not in disp_sorted_df.columns:
        disp_sorted_df["end_time"] = None
    if "status" in disp_sorted_df.columns:
        disp_sorted_df["status"] = disp_sorted_df["status"].map({"PENDING": "진행 중", "COMPLETED": "완료"}).fillna(disp_sorted_df["status"])

    st.markdown("#### 📋 전체 지원 작업 상세 원장")
    st.caption("💡 표에서 특정 행을 클릭하시면, 해당 작업의 **카카오톡 시작/완료 원본 메시지**를 바로 아래에서 확인하실 수 있습니다.")

    table_cols = ["start_time", "end_time", "worker_name", "worker_team", "client_name", "task_description", "estimated_hours", "actual_hours", "status", "is_night_work", "is_weekend_work"]
    avail_cols = [col for col in table_cols if col in disp_sorted_df.columns]

    disp_day_popup_data = disp_sorted_df[avail_cols].rename(columns={
        "start_time": "시작 보고시각",
        "end_time": "완료 보고시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "actual_hours": "소요(h)",
        "status": "상태",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_day_popup = apply_weekend_table_styling(disp_day_popup_data, highlight_scope="full_row")
    sel_tbl = st.dataframe(
        styled_day_popup,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"tbl_day_popup_{abs(hash(str(date_title))) % 100000}"
    )

    if sel_tbl and hasattr(sel_tbl, "selection") and sel_tbl.selection.rows:
        sel_idx = sel_tbl.selection.rows[0]
        sel_row = sorted_df.iloc[sel_idx]
        st.markdown(f"##### 💬 [{sel_row['worker_name']} | {sel_row['client_name']}] 카카오톡 대화 원본")
        st.code(format_raw_chat_display(sel_row), language="text")

    render_chat_messages_expander(sorted_df, max_display=20, title_prefix="전체 작업")




@st.dialog("📧 업무 실적 Summary 메일 발송", width="medium", on_dismiss="ignore")
def show_email_report_dialog(selected_team: str):
    """업무 실적 Summary 이메일 발송 전용 팝업 모달 (화면 데이터 100% 동기화)"""
    ctx = st.session_state.get("exec_summary_context", {})
    period_label = ctx.get("current_period_label", f"{selected_team} - 실적 Summary")
    df_active = ctx.get("df_active", None)
    prev_df = ctx.get("prev_df", None)
    ai_briefing = ctx.get("ai_briefing", None)
    available_weeks = ctx.get("available_weeks", None)
    df_scope = ctx.get("df_scope", None)
    df_full = ctx.get("df_full", None)
    team_mappings = ctx.get("team_mappings", None)

    st.markdown(
        f"""
        <div style="background: rgba(2, 132, 199, 0.15); border: 1px solid rgba(56, 189, 248, 0.3); border-left: 4px solid #38bdf8; padding: 12px 16px; border-radius: 6px; font-size: 13px; color: #FFFFFF !important; line-height: 1.6; margin-bottom: 15px;">
            📌 현재 화면에서 조회 중인 <b style="color: #38bdf8;">[{period_label}]</b>의 서머리 페이지 모든 내용(핵심 지표, AI 브리핑, 주차별 비교표, 법정근로시간 거버넌스, 고객사 파레토 분석, 전체 팀원 현황, 부서별 집계표)과 <b style="color: #38bdf8;">상세 실적 다중 시트 엑셀 파일</b>을 지정한 메일 주소로 즉시 전송합니다.
        </div>
        """,
        unsafe_allow_html=True
    )
    
    mail_rcpt = st.text_input(
        "수신자 이메일 (쉼표로 복수 지정 가능)",
        value="ymmoon@sangsanginworld.co.kr",
        key="dialog_recipient_email"
    )

    # 🔒 비용산정 보안 검증: 사전 등록된 승인 수신자(화이트리스트) 여부 판별
    auth_list = AuthorizedRecipientService.get_authorized_in_list(mail_rcpt)
    unauth_list = AuthorizedRecipientService.get_unauthorized_recipients(mail_rcpt)

    if auth_list and not unauth_list:
        st.markdown(
            """
            <div style="background: rgba(22, 163, 74, 0.15); border: 1.5px solid #16a34a; border-left: 5px solid #22c55e; padding: 10px 14px; border-radius: 6px; font-size: 12.5px; color: #dcfce7; margin-top: 4px; margin-bottom: 12px; line-height: 1.5;">
                🔒 <b>[보안 인가 완료]</b> 사전 등록된 수신자입니다.<br>
                <b>💰 예상 비용산정 대시보드 전체(청구금액, 팀원별 정산표, 엑셀 개인장표)</b>가 보고서 본문 및 첨부파일에 안전하게 포함되어 함께 발송됩니다.
            </div>
            """,
            unsafe_allow_html=True
        )
    elif auth_list and unauth_list:
        st.markdown(
            f"""
            <div style="background: rgba(14, 165, 233, 0.15); border: 1.5px solid #0284c7; border-left: 5px solid #38bdf8; padding: 10px 14px; border-radius: 6px; font-size: 12.5px; color: #e0f2fe; margin-top: 4px; margin-bottom: 12px; line-height: 1.55;">
                🔀 <b>[스마트 권한별 자동 분할 발송]</b> 수신자 권한에 맞춰 내용이 자동 분기되어 1번에 일괄 전송됩니다.<br>
                • <b style="color: #38bdf8;">💰 비용산정 포함 대상 ({len(auth_list)}명):</b> <code>{', '.join(auth_list)}</code><br>
                • <b style="color: #94a3b8;">📋 일반 실적만 발송 ({len(unauth_list)}명):</b> <code>{', '.join(unauth_list)}</code> (비용산정 내용 안전 제외)
            </div>
            """,
            unsafe_allow_html=True
        )
    else:
        st.markdown(
            f"""
            <div style="background: rgba(234, 88, 12, 0.15); border: 1.5px solid #ea580c; border-left: 5px solid #f97316; padding: 10px 14px; border-radius: 6px; font-size: 12.5px; color: #ffedd5; margin-top: 4px; margin-bottom: 12px; line-height: 1.5;">
                📋 <b>[일반 실적 전용 발송]</b> 등록되지 않은 수신자(<code>{', '.join(unauth_list)}</code>)입니다.<br>
                민감한 재무 정보 보호를 위해 <b>예상 비용산정 대시보드는 제외</b>되고, 일반 업무 실적 Summary만 발송됩니다.
            </div>
            """,
            unsafe_allow_html=True
        )

    if auth_list and CostVaultService.is_vault_initialized() and not CostVaultService.is_unlocked():
        st.warning("🔒 비용산정 보안 금고가 잠겨 있어 청구금액이 마스킹됩니다. 정산 금액을 정상 발송하려면 금고를 해제해 주세요.")
        with st.expander("🔑 보안 금고 즉시 해제 (권장)", expanded=True):
            v_col1, v_col2 = st.columns([3, 1])
            with v_col1:
                vault_pw_input = st.text_input("금고 마스터 비밀번호", type="password", key="email_dialog_vault_pw", label_visibility="collapsed", placeholder="마스터 비밀번호 입력")
            with v_col2:
                if st.button("잠금 해제", key="btn_unlock_vault_in_email_dialog", use_container_width=True):
                    if vault_pw_input:
                        u_ok, u_msg = CostVaultService.unlock(vault_pw_input)
                        if u_ok:
                            st.success("보안 금고가 정상 해제되었습니다.")
                            time.sleep(0.5)
                            st.rerun()
                        else:
                            st.error(u_msg)
                    else:
                        st.warning("비밀번호를 입력하세요.")

    st.markdown(f"<div style='font-size: 12px; color: #cbd5e1; margin-top: 4px; margin-bottom: 12px;'>발신 계정: <b style='color: #38bdf8;'>{config.SMTP_SENDER_EMAIL}</b> (Gmail SMTP 연동 완료)</div>", unsafe_allow_html=True)
    
    if st.button("🚀 보고서 즉시 발송", type="primary", use_container_width=True, key="btn_confirm_send_email"):
        with st.spinner("🤖 Gemini AI 심층 브리핑 생성 및 이메일 전송 중..."):
            success, send_msg = EmailSender.send_weekly_report(
                recipient_emails=mail_rcpt,
                sender_email=config.SMTP_SENDER_EMAIL,
                sender_password=config.SMTP_SENDER_PASSWORD,
                selected_team=selected_team,
                df_active_override=df_active,
                prev_df_override=prev_df,
                ai_briefing_override=ai_briefing,
                current_period_label_override=period_label,
                available_weeks_override=available_weeks,
                df_scope_override=df_scope,
                df_full_override=df_full,
                team_mappings_override=team_mappings,
                dispatch_type="MANUAL_IMMEDIATE"
            )
            if success:
                st.markdown(
                    f"""
                    <div class="email-send-result-card" style="background: rgba(22, 163, 74, 0.3) !important; border: 1.5px solid #22c55e !important; border-radius: 8px !important; padding: 13px 18px !important; margin: 12px 0 !important; display: flex !important; align-items: flex-start !important; gap: 10px !important;">
                        <span style="font-size: 19px; line-height: 1.2;">✅</span>
                        <div style="color: #ffffff !important; font-size: 13.5px !important; font-weight: 700 !important; line-height: 1.55 !important; word-break: break-all !important;">
                            {send_msg.replace('✅ ', '')}
                        </div>
                    </div>
                    """,
                    unsafe_allow_html=True
                )
            else:
                st.markdown(
                    f"""
                    <div class="email-send-result-card" style="background: rgba(220, 38, 38, 0.3) !important; border: 1.5px solid #ef4444 !important; border-radius: 8px !important; padding: 13px 18px !important; margin: 12px 0 !important; display: flex !important; align-items: flex-start !important; gap: 10px !important;">
                        <span style="font-size: 19px; line-height: 1.2;">❌</span>
                        <div style="color: #ffffff !important; font-size: 13.5px !important; font-weight: 700 !important; line-height: 1.55 !important; word-break: break-all !important;">
                            {send_msg.replace('❌ ', '')}
                        </div>
                    </div>
                    """,
                    unsafe_allow_html=True
                )

    # ==========================================
    # 📋 최근 메일 발송 이력 (최근 5회)
    # ==========================================
    st.markdown("<div style='margin-top: 18px; margin-bottom: 12px; border-top: 1px solid rgba(255, 255, 255, 0.12);'></div>", unsafe_allow_html=True)
    
    col_hist_h, col_hist_f = st.columns([1.5, 2.5])
    with col_hist_h:
        st.markdown(
            """
            <div style="font-size: 13.5px; font-weight: 800; color: #38bdf8; display: flex; align-items: center; gap: 6px; padding-top: 4px;">
                <span>📋</span><span>최근 메일 발송 이력</span>
            </div>
            """,
            unsafe_allow_html=True
        )
    with col_hist_f:
        hist_filter = st.radio(
            "발송 유형 필터",
            ["전체 이력", "⏳ 주기적 자동", "🚀 수동 즉시"],
            horizontal=True,
            label_visibility="collapsed",
            key="radio_dispatch_hist_filter"
        )

    # 필터 매핑
    dispatch_type_filter = None
    if hist_filter == "⏳ 주기적 자동":
        dispatch_type_filter = "AUTO"
    elif hist_filter == "🚀 수동 즉시":
        dispatch_type_filter = "MANUAL"

    try:
        from src.services.email_dispatch_service import EmailDispatchService
        recent_logs = EmailDispatchService.get_recent_dispatches(limit=10, dispatch_type=dispatch_type_filter)
    except Exception as e:
        recent_logs = []

    if not recent_logs:
        empty_msg = (
            "⏳ 아직 실행된 주기적 자동 발송 이력이 없습니다.<br><span style='font-size: 11px; color: #64748b;'>매주 월요일 오전 08:00 배치 스케줄러 가동 시 자동으로 기록됩니다.</span>"
            if hist_filter == "⏳ 주기적 자동"
            else "아직 발송된 메일 이력이 없습니다."
        )
        st.markdown(
            f"""
            <div style="background: rgba(15, 23, 42, 0.4); border: 1px dashed rgba(255, 255, 255, 0.15); border-radius: 6px; padding: 14px; text-align: center; color: #94a3b8; font-size: 12px; line-height: 1.5;">
                {empty_msg}
            </div>
            """,
            unsafe_allow_html=True
        )
    else:
        type_badge_map = {
            "MANUAL_IMMEDIATE": ('<span style="background:#0284c7; color:#ffffff; padding:2px 7px; border-radius:4px; font-size:10.5px; font-weight:800;">🚀 수동 즉시</span>', "수동 즉시 발송"),
            "AUTO_WEEKLY": ('<span style="background:#16a34a; color:#ffffff; padding:2px 7px; border-radius:4px; font-size:10.5px; font-weight:800;">⏳ 주간 자동</span>', "주간 자동 발송"),
            "AUTO_MONTHLY": ('<span style="background:#7c3aed; color:#ffffff; padding:2px 7px; border-radius:4px; font-size:10.5px; font-weight:800;">📅 월간 자동</span>', "월간 자동 발송")
        }

        auth_set = set(m.lower().strip() for m in AuthorizedRecipientService.get_authorized_recipients())

        for item in recent_logs:
            d_type = item.get("dispatch_type", "MANUAL_IMMEDIATE")
            badge_html, _ = type_badge_map.get(
                d_type,
                ('<span style="background:#64748b; color:#ffffff; padding:2px 7px; border-radius:4px; font-size:10.5px; font-weight:800;">메일 발송</span>', "메일 발송")
            )
            status = item.get("status", "SUCCESS")
            status_html = '<span style="color:#4ade80; font-weight:800; font-size:11.5px;">✅ 성공</span>' if status == "SUCCESS" else '<span style="color:#f87171; font-weight:800; font-size:11.5px;" title="' + str(item.get("error_message", "")) + '">❌ 실패</span>'
            dt_str = str(item.get("created_at", "")).replace("T", " ")
            short_dt = dt_str[5:16] if len(dt_str) >= 16 else dt_str

            p_label = item.get("period_label", "")
            rcpts = item.get("recipient_emails") or item.get("recipient_email") or ""
            # 📬 수신자 이메일 목록을 쉼표 기준으로 분리하여 1줄에 1개씩 + 태그 배지 부착
            rcpt_list = [em.strip() for em in str(rcpts).split(",") if em.strip()]

            email_rows = []
            for em_entry in rcpt_list:
                clean = em_entry.strip()
                if "[비용산정]" in clean or "(비용산정)" in clean:
                    pure_em = clean.replace("[비용산정]", "").replace("(비용산정)", "").strip()
                    tag_html = '<span style="background: rgba(14, 165, 233, 0.22); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.45); padding: 1.5px 7px; border-radius: 4px; font-size: 10.5px; font-weight: 700;">💰 비용산정</span>'
                elif "[일반실적]" in clean or "(일반실적)" in clean:
                    pure_em = clean.replace("[일반실적]", "").replace("(일반실적)", "").strip()
                    tag_html = '<span style="background: rgba(148, 163, 184, 0.18); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.35); padding: 1.5px 7px; border-radius: 4px; font-size: 10.5px; font-weight: 700;">📋 일반실적</span>'
                else:
                    pure_em = clean
                    if pure_em.lower() in auth_set:
                        tag_html = '<span style="background: rgba(14, 165, 233, 0.22); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.45); padding: 1.5px 7px; border-radius: 4px; font-size: 10.5px; font-weight: 700;">💰 비용산정</span>'
                    else:
                        tag_html = '<span style="background: rgba(148, 163, 184, 0.18); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.35); padding: 1.5px 7px; border-radius: 4px; font-size: 10.5px; font-weight: 700;">📋 일반실적</span>'

                email_rows.append(
                    f'<div style="color: #ffffff !important; font-size: 12px; font-weight: 600; padding: 2.5px 0; display: flex; align-items: center; gap: 7px; flex-wrap: wrap; word-break: break-all;">'
                    f'<span style="color: #38bdf8; font-size: 11px;">✉️</span>'
                    f'<span style="color: #ffffff !important;">{pure_em}</span>'
                    f'{tag_html}'
                    f'</div>'
                )

            email_rows_html = "".join(email_rows) if email_rows else '<div style="color: #94a3b8; font-size: 11.5px;">-</div>'

            card_html = f"""
            <div style="background: rgba(15, 23, 42, 0.7); border: 1.2px solid rgba(255, 255, 255, 0.1); border-radius: 8px; padding: 11px 15px; margin-bottom: 9px; box-shadow: 0 2px 6px rgba(0,0,0,0.25);">
                <!-- 상단 헤더: 구분 뱃지, 대상 기간, 일시, 성공/실패 -->
                <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid rgba(255, 255, 255, 0.08); padding-bottom: 7px; margin-bottom: 7px; gap: 10px;">
                    <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                        {badge_html}
                        <span style="color: #38bdf8; font-weight: 700; font-size: 12.5px;">{p_label}</span>
                    </div>
                    <div style="display: flex; align-items: center; gap: 8px; white-space: nowrap; flex-shrink: 0;">
                        <span style="color: #94a3b8; font-size: 11px;">{short_dt}</span>
                        {status_html}
                    </div>
                </div>
                <!-- 하단: 수신 메일 주소 목록 (메일 주소별 1줄씩 100% 전체 노출) -->
                <div>
                    <div style="color: #94a3b8; font-size: 11px; font-weight: 700; margin-bottom: 4px;">
                        📬 수신 이메일 ({len(rcpt_list)}건):
                    </div>
                    <div style="display: flex; flex-direction: column; gap: 3px; padding-left: 2px;">
                        {email_rows_html}
                    </div>
                </div>
            </div>
            """
            st.markdown(card_html, unsafe_allow_html=True)


@st.dialog("🧹 24시간 초과 미마감(진행 중) 작업 정리 도구", width="large", on_dismiss="ignore")
def show_stale_pending_tasks_dialog(df_data: pd.DataFrame):
    inject_dialog_title_style()
    now_naive = get_current_kst_time()
    
    if df_data.empty or "status" not in df_data.columns:
        st.info("작업 데이터가 없습니다.")
        return
        
    pend_df = df_data[df_data["status"] == "PENDING"].copy()
    if pend_df.empty:
        st.success("🎉 현재 진행 중인 미완료 작업이 없습니다.")
        return
        
    pend_df["_st_dt"] = pd.Series([to_naive_kst(v) for v in pend_df["start_time"]], index=pend_df.index)
    stale_mask = (now_naive - pend_df["_st_dt"]) >= timedelta(hours=24)
    stale_df = pend_df[stale_mask].sort_values(by="_st_dt", ascending=True).reset_index(drop=True)
    
    if stale_df.empty:
        st.success("🎉 24시간을 초과하여 방치된 미마감 작업이 없습니다. 모든 진행 작업이 정상 윈도우 내에 있습니다.")
        return

    stale_df["elapsed_hours"] = ((now_naive - stale_df["_st_dt"]).dt.total_seconds() / 3600.0).round(1)
    
    st.markdown(f"### ⚠️ 24시간 이상 미마감 작업: 총 **{len(stale_df)}건**")
    st.caption("카카오톡 완료 보고를 누락하여 하루 이상 '진행 중'으로 남아있는 작업입니다. 예정시간 기준으로 일괄 완료 처리하거나, 개별 완료시간을 지정하여 마감할 수 있습니다.")

    c_btn1, c_btn2 = st.columns([1.5, 2.5])
    with c_btn1:
        if st.button("⚡ 전체 예정시간 기준 일괄 완료", type="primary", use_container_width=True, help="모든 미마감 작업을 각 작업의 예정시간(미지정시 1시간)으로 즉시 완료 마감합니다."):
            hashes = stale_df["msg_hash"].dropna().tolist()
            from src.database.supabase_client import db_manager
            updated = db_manager.resolve_stale_pending_tasks(hashes)
            st.success(f"총 {updated}건의 미마감 작업이 정상적으로 완료 마감되었습니다!")
            st.cache_data.clear()
            try:
                from src.services.team_service import TeamService
                TeamService.clear_cache()
            except Exception:
                pass
            st.rerun()

    st.markdown("---")
    
    disp_df = stale_df.copy()
    disp_df["start_str"] = disp_df["_st_dt"].dt.strftime("%Y-%m-%d %H:%M")
    st_sp = pd.to_datetime(disp_df["start_time"], errors="coerce")
    if "is_weekend_work" not in disp_df.columns:
        disp_df["is_weekend_work"] = False
    disp_df["is_weekend_work"] = disp_df["is_weekend_work"].fillna(False).astype(bool) | st_sp.dt.weekday.isin([5, 6])
    if "is_night_work" not in disp_df.columns:
        disp_df["is_night_work"] = False
    disp_df["is_night_work"] = disp_df["is_night_work"].fillna(False).astype(bool)

    tbl_stale = disp_df[[
        "start_str", "worker_name", "worker_team", "client_name", "task_description",
        "estimated_hours", "elapsed_hours", "is_night_work", "is_weekend_work"
    ]].rename(columns={
        "start_str": "시작일시",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "task_description": "작업내용",
        "estimated_hours": "예정(h)",
        "elapsed_hours": "경과시간(h)",
        "is_night_work": "야간",
        "is_weekend_work": "주말"
    })
    styled_stale = apply_weekend_table_styling(tbl_stale, highlight_scope="full_row")
    sel = st.dataframe(
        styled_stale,
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="stale_tasks_table"
    )
    
    if sel and hasattr(sel, "selection") and sel.selection.rows:
        sel_row = stale_df.iloc[sel.selection.rows[0]]
        st.markdown(f"#### ⏱️ [{sel_row['worker_name']} | {sel_row['client_name']}] 개별 마감 처리")
        
        c1, c2, c3 = st.columns([1.5, 1.5, 1])
        with c1:
            est_default = float(sel_row.get("estimated_hours") or 1.0)
            custom_h = st.number_input("소요 시간(시간)", min_value=0.5, max_value=24.0, value=max(0.5, est_default), step=0.5, key="num_custom_h")
        with c2:
            st.write("")
            st.write("")
            if st.button("✅ 이 작업만 완료 마감", use_container_width=True):
                from src.database.supabase_client import db_manager
                custom_m = int(custom_h * 60)
                m_hash = sel_row.get("msg_hash")
                if m_hash:
                    db_manager.resolve_stale_pending_tasks([m_hash], custom_minutes_map={m_hash: custom_m})
                    st.success(f"{sel_row['worker_name']} 님의 작업이 {custom_h}시간 완료 마감되었습니다!")
                    st.cache_data.clear()
                    try:
                        from src.services.team_service import TeamService
                        TeamService.clear_cache()
                    except Exception:
                        pass
                    st.rerun()


@st.dialog("🏷️ 기술 장비군 & 작업 유형 세부 작업 내역", width="large", on_dismiss="ignore")
def show_tech_domain_task_dialog(domain_name: str, work_type_name: str | None, df_tagged: pd.DataFrame):
    """
    기술 장비 도메인 및 작업 유형별 세부 작업 내역을 표출하는 팝업 모달
    """
    inject_dialog_title_style()
    
    target_df = df_tagged.copy() if df_tagged is not None and not df_tagged.empty else pd.DataFrame()
    if not target_df.empty:
        if domain_name and domain_name not in ["전체", "합계(h)"]:
            target_df = target_df[target_df["tech_domain"] == domain_name]
        if work_type_name and work_type_name not in ["합계(h)", "기술/장비 도메인", "전체"]:
            target_df = target_df[target_df["work_type"] == work_type_name]
            
    title_suffix = f"[{domain_name} ➔ {work_type_name}]" if work_type_name and work_type_name not in ["합계(h)", "기술/장비 도메인", "전체"] else f"[{domain_name} 전체]"
    st.markdown(f"### 📋 **{title_suffix}** 상세 투입 내역")
    
    if target_df.empty:
        st.info("해당 조건의 작업 내역이 없습니다.")
        return

    # 4대 핵심 지표 카드
    tot_h = round(target_df["actual_hours"].sum(), 1) if "actual_hours" in target_df.columns else 0.0
    tot_cnt = len(target_df)
    workers = target_df["worker_name"].dropna().unique() if "worker_name" in target_df.columns else []
    clients = target_df["client_name"].dropna().unique() if "client_name" in target_df.columns else []

    m1, m2, m3, m4 = st.columns(4)
    with m1:
        st.metric("총 투입 공수", f"{tot_h}시간")
    with m2:
        st.metric("총 작업 건수", f"{tot_cnt}건")
    with m3:
        st.metric("투입 인원", f"{len(workers)}명")
    with m4:
        st.metric("지원 고객사", f"{len(clients)}개사")

    st.write("")
    
    # 상세 그리드 테이블
    disp_df = target_df.copy()
    if "start_time" in disp_df.columns:
        disp_df["시작시각"] = pd.to_datetime(disp_df["start_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M")
        disp_df = disp_df.sort_values(by="start_time", ascending=False)
    else:
        disp_df["시작시각"] = "-"

    if "end_time" in disp_df.columns:
        disp_df["완료시각"] = pd.to_datetime(disp_df["end_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M").fillna("진행 중")
    else:
        disp_df["완료시각"] = "진행 중"

    st_series = pd.to_datetime(disp_df["start_time"], errors="coerce")
    if "is_weekend_work" not in disp_df.columns:
        disp_df["is_weekend_work"] = False
    disp_df["주말"] = disp_df["is_weekend_work"].fillna(False).astype(bool) | st_series.dt.weekday.isin([5, 6])

    if "is_night_work" not in disp_df.columns:
        disp_df["is_night_work"] = False
    disp_df["야간"] = disp_df["is_night_work"].fillna(False).astype(bool)

    table_cols = {
        "시작시각": "시작시각",
        "완료시각": "완료시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "client_name": "고객사",
        "work_type": "작업유형",
        "actual_hours": "공수(h)",
        "야간": "야간",
        "주말": "주말",
        "task_description": "작업내용"
    }
    
    existing_cols = [c for c in table_cols.keys() if c in disp_df.columns]
    grid_df = disp_df[existing_cols].rename(columns={c: table_cols[c] for c in existing_cols})
    styled_grid = apply_weekend_table_styling(grid_df, highlight_scope="full_row")
    st.dataframe(styled_grid, use_container_width=True, hide_index=True)

    # 카카오톡 원본 메시지 익스팬더
    prefix = f"{domain_name} {work_type_name or ''}".strip()
    render_chat_messages_expander(target_df, max_display=20, title_prefix=prefix)


@st.dialog("🏢 고객사별 세부 작업 내역", width="large", on_dismiss="ignore")
def show_client_tasks_dialog(client_name: str, client_df: pd.DataFrame):
    """특정 고객사에 투입된 모든 작업 내역과 엔지니어 투입 현황을 표시하는 모달"""
    inject_dialog_title_style()
    c_df = client_df[client_df["client_name"] == client_name].copy() if not client_df.empty else pd.DataFrame()
    if c_df.empty:
        st.info(f"[{client_name}] 의 작업 데이터가 없습니다.")
        return

    tot_h = round(c_df["actual_hours"].sum(), 1) if "actual_hours" in c_df.columns else 0.0
    tot_cnt = len(c_df)
    workers = c_df["worker_name"].dropna().unique() if "worker_name" in c_df.columns else []
    night_cnt = int(c_df["is_night_work"].sum()) if "is_night_work" in c_df.columns else 0
    weekend_cnt = int(c_df["is_weekend_work"].sum()) if "is_weekend_work" in c_df.columns else 0

    st.markdown(f"### 🏢 **{client_name}** 지원 상세 내역 (총 **{tot_h}시간** / **{tot_cnt}건**)")
    
    m1, m2, m3, m4 = st.columns(4)
    with m1:
        st.metric("총 투입 시간", f"{tot_h}시간")
    with m2:
        st.metric("총 작업 건수", f"{tot_cnt}건")
    with m3:
        st.metric("투입 엔지니어", f"{len(workers)}명")
    with m4:
        st.metric("야간 / 주말", f"야간 {night_cnt}건 / 주말 {weekend_cnt}건")

    st.write("")
    disp_df = c_df.copy()
    if "start_time" in disp_df.columns:
        disp_df["시작시각"] = pd.to_datetime(disp_df["start_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M")
        disp_df = disp_df.sort_values(by="start_time", ascending=False)
    else:
        disp_df["시작시각"] = "-"

    if "end_time" in disp_df.columns:
        disp_df["완료시각"] = pd.to_datetime(disp_df["end_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M").fillna("진행 중")
    else:
        disp_df["완료시각"] = "진행 중"

    st_series = pd.to_datetime(disp_df["start_time"], errors="coerce")
    if "is_weekend_work" not in disp_df.columns:
        disp_df["is_weekend_work"] = False
    disp_df["주말"] = disp_df["is_weekend_work"].fillna(False).astype(bool) | st_series.dt.weekday.isin([5, 6])

    if "is_night_work" not in disp_df.columns:
        disp_df["is_night_work"] = False
    disp_df["야간"] = disp_df["is_night_work"].fillna(False).astype(bool)

    table_cols = {
        "시작시각": "시작시각",
        "완료시각": "완료시각",
        "worker_name": "담당자",
        "worker_team": "소속팀",
        "work_type": "작업유형",
        "actual_hours": "공수(h)",
        "야간": "야간",
        "주말": "주말",
        "task_description": "작업내용"
    }
    existing_cols = [c for c in table_cols.keys() if c in disp_df.columns]
    grid_df = disp_df[existing_cols].rename(columns={c: table_cols[c] for c in existing_cols})
    styled_grid = apply_weekend_table_styling(grid_df, highlight_scope="full_row")
    st.dataframe(styled_grid, use_container_width=True, hide_index=True)

    render_chat_messages_expander(c_df, max_display=20, title_prefix=f"{client_name} 작업")


@st.dialog("💰 비용 산정 세부 작업 내역", width="large", on_dismiss="ignore")
def show_cost_detail_dialog(title: str, cost_df: pd.DataFrame):
    """비용 산정/정산 관련 상세 작업 목록 및 금액 내역 모달"""
    inject_dialog_title_style()
    st.markdown(f"### 💰 **{title}** 상세 정산 내역")
    if cost_df is None or cost_df.empty:
        st.info("해당 조건의 정산 내역이 없습니다.")
        return

    tot_cost = int(cost_df["estimated_cost"].sum()) if "estimated_cost" in cost_df.columns else 0
    tot_h = round(cost_df["billable_hours"].sum(), 1) if "billable_hours" in cost_df.columns else (
        round(cost_df["actual_hours"].sum(), 1) if "actual_hours" in cost_df.columns else 0.0
    )
    tot_cnt = len(cost_df)

    m1, m2, m3 = st.columns(3)
    with m1:
        st.metric("총 정산 금액", f"{tot_cost:,}원")
    with m2:
        st.metric("청구 공수", f"{tot_h}시간")
    with m3:
        st.metric("작업 건수", f"{tot_cnt}건")

    st.write("")
    disp_df = cost_df.copy()
    if "start_time" in disp_df.columns:
        disp_df["시작시각"] = pd.to_datetime(disp_df["start_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M")
        disp_df = disp_df.sort_values(by="start_time", ascending=False)
    else:
        disp_df["시작시각"] = "-"

    if "end_time" in disp_df.columns:
        disp_df["완료시각"] = pd.to_datetime(disp_df["end_time"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M").fillna("진행 중")
    else:
        disp_df["완료시각"] = "진행 중"

    st_series = pd.to_datetime(disp_df["start_time"], errors="coerce")
    if "is_weekend_work" not in disp_df.columns:
        disp_df["is_weekend_work"] = False
    disp_df["주말"] = disp_df["is_weekend_work"].fillna(False).astype(bool) | st_series.dt.weekday.isin([5, 6])

    if "is_night_work" not in disp_df.columns:
        disp_df["is_night_work"] = False
    disp_df["야간"] = disp_df["is_night_work"].fillna(False).astype(bool)

    table_cols = {
        "시작시각": "시작시각",
        "완료시각": "완료시각",
        "worker_name": "담당자",
        "client_name": "고객사",
        "billable_hours": "청구공수(h)",
        "야간": "야간",
        "주말": "주말",
        "rate_multiplier": "배율",
        "estimated_cost": "산정금액(원)",
        "task_description": "작업내용"
    }
    existing_cols = [c for c in table_cols.keys() if c in disp_df.columns]
    grid_df = disp_df[existing_cols].rename(columns={c: table_cols[c] for c in existing_cols})
    styled_grid = apply_weekend_table_styling(grid_df, highlight_scope="full_row")
    st.dataframe(styled_grid, use_container_width=True, hide_index=True)

    render_chat_messages_expander(cost_df, max_display=20, title_prefix=title)


@st.dialog("💬 작업 세부 정보 및 카카오톡 원본 대화", width="large", on_dismiss="ignore")
def show_single_task_dialog(row_data: dict):
    """단일 작업 클릭 시 카카오톡 원본 대화 및 상세 정보 모달"""
    inject_dialog_title_style()
    w_name = row_data.get("worker_name", "-")
    c_name = row_data.get("client_name", "-")
    st_t = str(row_data.get("start_time", "-"))[:16]
    ed_t = str(row_data.get("end_time", "-"))[:16] if pd.notna(row_data.get("end_time")) else "진행 중"
    t_desc = row_data.get("task_description", "-")
    act_h = row_data.get("actual_hours", row_data.get("billable_hours", 0.0))

    st.markdown(f"### 📋 **[{w_name} | {c_name}]** 작업 상세")
    st.markdown(f"**작업 내용**: `{t_desc}`")

    m1, m2, m3, m4 = st.columns(4)
    with m1:
        st.metric("소요 시간", f"{act_h}시간")
    with m2:
        st.metric("시작 시각", st_t)
    with m3:
        st.metric("완료 시각", ed_t)
    with m4:
        is_nt = row_data.get("is_night_work", False)
        is_wk = row_data.get("is_weekend_work", False)
        status_label = "야간+주말" if (is_nt and is_wk) else ("주말" if is_wk else ("야간" if is_nt else "주간"))
        st.metric("근무 형태", status_label)

    st.write("")
    st.markdown("#### 💬 카카오톡 보고 원본 메시지")
    raw_start = row_data.get("raw_start_message", "")
    raw_end = row_data.get("raw_end_message", "")
    if raw_start or raw_end:
        single_df = pd.DataFrame([row_data])
        st.code(format_raw_chat_display(pd.Series(row_data)), language="text")
    else:
        st.info("카카오톡 원본 메시지가 등록되지 않은 일정(아웃룩 동기화 등)입니다.")





