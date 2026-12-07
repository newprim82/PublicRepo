import os
import io
import re
import html
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import pandas as pd
from typing import Dict, Any, Tuple, Optional, List

from ..database.supabase_client import db_manager
from ..common.time_utils import get_current_kst_time, build_mon_sun_overwork_df, get_mon_sun_week_label
from ..services.team_service import TeamService, UNASSIGNED_TEAM
from ..services.client_normalizer import normalize_client_name
from ..services.ai_briefing_service import FactExtractor, AIBriefingService
from .cost_estimation_service import CostEstimationService
from .excel_export_service import ExcelExportService

KST = timezone(timedelta(hours=9))

class EmailReportService:
    @staticmethod
    def generate_weekly_report(
        target_week_label: Optional[str] = None,
        selected_team: str = "전체",
        df_active_override: Optional[pd.DataFrame] = None,
        prev_df_override: Optional[pd.DataFrame] = None,
        ai_briefing_override: Optional[Dict[str, Any]] = None,
        current_period_label_override: Optional[str] = None,
        available_weeks_override: Optional[List[str]] = None,
        df_scope_override: Optional[pd.DataFrame] = None,
        team_mappings_override: Optional[dict] = None,
        include_cost_estimation: bool = False,
        return_cost_excel: bool = False,
        **kwargs
    ) -> Any:
        """
        대시보드의 '📊 Summary' 페이지와 100% 동일한 내용의
        업무 실적 Summary 반응형 HTML 리포트 및 분석 엑셀 파일을 생성합니다.
        """
        def is_same_team(t1, t2):
            return str(t1).replace(" ", "").strip() == str(t2).replace(" ", "").strip()

        vault_stack = ExitStack()
        try:
            if include_cost_estimation:
                from .cost_vault_service import CostVaultService
                vault_stack.enter_context(CostVaultService.auto_unlock_scope())

            return EmailReportService._generate_weekly_report_body(
                is_same_team=is_same_team,
                target_week_label=target_week_label,
                selected_team=selected_team,
                df_active_override=df_active_override,
                prev_df_override=prev_df_override,
                ai_briefing_override=ai_briefing_override,
                current_period_label_override=current_period_label_override,
                available_weeks_override=available_weeks_override,
                df_scope_override=df_scope_override,
                team_mappings_override=team_mappings_override,
                include_cost_estimation=include_cost_estimation,
                return_cost_excel=return_cost_excel,
                **kwargs
            )
        finally:
            vault_stack.close()

    @staticmethod
    def _generate_weekly_report_body(
        is_same_team,
        target_week_label: Optional[str] = None,
        selected_team: str = "전체",
        df_active_override: Optional[pd.DataFrame] = None,
        prev_df_override: Optional[pd.DataFrame] = None,
        ai_briefing_override: Optional[Dict[str, Any]] = None,
        current_period_label_override: Optional[str] = None,
        available_weeks_override: Optional[List[str]] = None,
        df_scope_override: Optional[pd.DataFrame] = None,
        team_mappings_override: Optional[dict] = None,
        include_cost_estimation: bool = False,
        return_cost_excel: bool = False,
        **kwargs
    ) -> Any:

        # 팀 매핑 준비
        team_mappings = team_mappings_override if team_mappings_override is not None else TeamService.get_team_mappings()
        team_members_dict = TeamService.get_team_members_dict() if hasattr(TeamService, "get_team_members_dict") else {}

        # ----------------------------------------------------
        # 1. 데이터 소스 및 필터링 결정 (화면 전달 데이터 vs DB 직접 로드)
        # ----------------------------------------------------
        if df_active_override is not None and not df_active_override.empty:
            df_active = df_active_override.copy()
            prev_df = prev_df_override.copy() if prev_df_override is not None else pd.DataFrame()
            current_period_label = current_period_label_override or f"{selected_team} - 작업 실적 Summary"
            available_weeks = available_weeks_override if available_weeks_override is not None else []
            df_scope = df_scope_override.copy() if df_scope_override is not None else df_active.copy()
            df_full_for_overwork = kwargs.get("df_full_override") if kwargs.get("df_full_override") is not None else df_scope
            is_weekly_view = "주차" in current_period_label and "월간 전체" not in current_period_label
        else:
            df_raw = db_manager.fetch_all_work_logs()
            # 🌟 [전면 통합] 대시보드(app.py)와 동일하게 카카오톡 기록 + 아웃룩 전체 일정(프로젝트 지원/회의/연차) 결합
            try:
                from .schedule_sync_service import ScheduleSyncService
                df_raw = ScheduleSyncService.combine_all_work_logs(df_raw)
            except Exception as e_comb:
                print(f"[EmailReportService 아웃룩 일정 통합 예외]: {e_comb}")

            if df_raw.empty:
                return "📊 [Summary 보고서] 데이터 없음", "<p>조회된 업무 내역이 없습니다.</p>", b""

            df = df_raw.copy()
            df["start_time"] = pd.to_datetime(df["start_time"], errors="coerce")
            df["end_time"] = pd.to_datetime(df["end_time"], errors="coerce")

            if "client_name" in df.columns:
                df["client_name"] = df["client_name"].apply(normalize_client_name)

            df["worker_team"] = df["worker_name"].map(team_mappings).fillna(df.get("worker_team", "")).fillna(UNASSIGNED_TEAM)

            # 멀티데이 원본 중복 배제
            if "task_description" in df.columns:
                split_mask = df["task_description"].astype(str).str.contains(r"\(\d+/\d+일차\)", regex=True)
                if split_mask.any():
                    splits = df[split_mask]
                    dup_origin_indices = []
                    for idx, r in df[~split_mask].iterrows():
                        st_t = r.get("start_time")
                        et_t = r.get("end_time")
                        if pd.notna(st_t) and pd.notna(et_t) and st_t.date() != et_t.date():
                            m_splits = splits[
                                (splits["worker_name"] == r["worker_name"]) &
                                (splits["client_name"] == r["client_name"]) &
                                (pd.to_datetime(splits["start_time"]) >= st_t.floor("D")) &
                                (pd.to_datetime(splits["start_time"]) <= et_t.ceil("D"))
                            ]
                            if not m_splits.empty:
                                dup_origin_indices.append(idx)
                    if dup_origin_indices:
                        df = df.drop(index=dup_origin_indices).reset_index(drop=True)

            # 🛡️ 의미론적 중복 작업 통합 제거 (대시보드 load_data와 동일)
            dup_subset = ["worker_name", "start_time", "client_name", "task_description"]
            if all(c in df.columns for c in dup_subset):
                sort_cols = [c for c in ["status", "id"] if c in df.columns]
                if sort_cols:
                    df = df.sort_values(by=sort_cols, ascending=[False] * len(sort_cols))
                df = df.drop_duplicates(subset=dup_subset, keep="first").reset_index(drop=True)

            import calendar
            from datetime import date as d_date, timedelta as d_timedelta
            def get_week_label(dt):
                if pd.isna(dt):
                    return ""
                if hasattr(dt, "to_pydatetime"):
                    dt = dt.to_pydatetime()
                y, m, d = dt.year, dt.month, dt.day
                target_date = d_date(y, m, d)
                last_day_num = calendar.monthrange(y, m)[1]
                cur_start = d_date(y, m, 1)
                week_num = 1
                while cur_start.day <= last_day_num:
                    days_to_sun = 6 - cur_start.weekday()
                    cur_sun = cur_start + d_timedelta(days=days_to_sun)
                    cur_end = min(cur_sun, d_date(y, m, last_day_num))
                    if cur_start <= target_date <= cur_end:
                        return f"{y:04d}-{m:02d} {week_num}주차 ({cur_start.strftime('%m/%d')}~{cur_end.strftime('%m/%d')})"
                    cur_start = cur_end + d_timedelta(days=1)
                    week_num += 1
                    if cur_start.month != m:
                        break
                return f"{y:04d}-{m:02d} 1주차"

            if "week_label" not in df.columns or df["week_label"].isna().all():
                df["week_label"] = df["start_time"].apply(get_week_label)
            else:
                missing_wk = df["week_label"].isna() | (df["week_label"].astype(str).str.strip() == "")
                if missing_wk.any():
                    df.loc[missing_wk, "week_label"] = df.loc[missing_wk, "start_time"].apply(get_week_label)
            raw_weeks = [w for w in df["week_label"].dropna().unique() if str(w).strip() and str(w).strip() != "미정"]

            def _week_sort_key(w_str: str):
                nums = [int(n) for n in re.findall(r"\d+", str(w_str))]
                return (nums[0], nums[1], nums[2]) if len(nums) >= 3 else (0, 0, 0)

            try:
                all_available_weeks = sorted(raw_weeks, key=_week_sort_key)
            except Exception:
                all_available_weeks = sorted(raw_weeks)

            available_weeks = list(all_available_weeks)
            df_scope = df.copy()
            df_full_for_overwork = df
            clean_target = (target_week_label or "").replace("📌 ", "").strip()

            if clean_target in ["📅 월간 전체 종합", "월간 전체 종합", "월간 전체"] or (not clean_target and str(kwargs.get("dispatch_type", "")).upper() == "AUTO_MONTHLY") or not all_available_weeks:
                # 월간 전체 종합: DB 전체가 아닌 단일 대상 월(AUTO_MONTHLY는 전월 우선, 그 외 당월/최신월)로 주차 범위 제한
                target_ym_monthly = ""
                if all_available_weeks:
                    now_kst = get_current_kst_time()
                    if str(kwargs.get("dispatch_type", "")).upper() == "AUTO_MONTHLY":
                        prev_month_ym = (now_kst.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
                        if any(str(w).startswith(prev_month_ym) for w in all_available_weeks):
                            target_ym_monthly = prev_month_ym
                    if not target_ym_monthly:
                        cur_ym = now_kst.strftime("%Y-%m")
                        if any(str(w).startswith(cur_ym) for w in all_available_weeks):
                            target_ym_monthly = cur_ym
                        else:
                            m_last = re.match(r"^(\d{4}-\d{2})", str(all_available_weeks[-1]).strip())
                            target_ym_monthly = m_last.group(1) if m_last else ""
                    if target_ym_monthly:
                        available_weeks = [w for w in all_available_weeks if str(w).startswith(target_ym_monthly)]
                        df_scope = df[df["week_label"].isin(available_weeks)].copy()

                df_active = df[df["week_label"].isin(available_weeks)].copy() if available_weeks else df.copy()
                if "msg_hash" in df_active.columns:
                    df_active = df_active.drop_duplicates(subset=["msg_hash"])
                if selected_team not in ["전체", "전체 팀"] and not df_active.empty:
                    df_active = df_active[df_active["worker_team"].apply(lambda t: is_same_team(t, selected_team))]

                current_period_label = f"{selected_team} - {target_ym_monthly} 월간 전체" if target_ym_monthly else f"{selected_team} - 월간 전체"
                is_weekly_view = False

                # 전월(MoM) 비교 데이터
                prev_df = pd.DataFrame()
                if "start_time" in df_active.columns and pd.notna(df_active["start_time"].min()) and pd.notna(df_active["start_time"].max()):
                    cur_min_dt = df_active["start_time"].min()
                    cur_max_dt = df_active["start_time"].max()
                    delta_days = max(1, (cur_max_dt.date() - cur_min_dt.date()).days + 1)
                    prev_start = cur_min_dt - pd.Timedelta(days=delta_days)
                    prev_end = cur_min_dt - pd.Timedelta(seconds=1)
                    raw_dt = pd.to_datetime(df["start_time"], errors="coerce")
                    prev_df = df[(raw_dt >= prev_start) & (raw_dt <= prev_end)].copy()
                    if selected_team not in ["전체", "전체 팀"] and not prev_df.empty:
                        prev_df = prev_df[prev_df["worker_team"].apply(lambda t: is_same_team(t, selected_team))]
            else:
                now_kst = get_current_kst_time()
                is_auto_weekly = (str(kwargs.get("dispatch_type", "")).upper() == "AUTO_WEEKLY") and not clean_target
                if is_auto_weekly:
                    # 월요일 정기 주간 서머리: 월 경계(예: 11/30~12/06) 누락 없이 직전 완료된 월~일 7일 전체 추출
                    this_monday = (now_kst - timedelta(days=now_kst.weekday())).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
                    prev_monday = this_monday - timedelta(days=7)
                    prev_sunday_end = this_monday - timedelta(seconds=1)
                    raw_st = pd.to_datetime(df["start_time"], errors="coerce").dt.tz_localize(None)
                    auto_mask = (raw_st >= prev_monday) & (raw_st <= prev_sunday_end)
                    if not auto_mask.any():
                        completed_st = raw_st[raw_st < this_monday].dropna()
                        if completed_st.empty:
                            completed_st = raw_st.dropna()
                        if not completed_st.empty:
                            ref_dt = completed_st.max()
                            prev_monday = (ref_dt - timedelta(days=ref_dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
                            prev_sunday_end = prev_monday + timedelta(days=7) - timedelta(seconds=1)
                            auto_mask = (raw_st >= prev_monday) & (raw_st <= prev_sunday_end)

                    prev_sunday = prev_monday + timedelta(days=6)
                    is_cross_month_week = (prev_monday.year != prev_sunday.year) or (prev_monday.month != prev_sunday.month)
                    if is_cross_month_week:
                        target_week = get_mon_sun_week_label(prev_monday) or (all_available_weeks[-1] if all_available_weeks else "주간")
                    else:
                        # 같은 달 내 월~일 주간은 대시보드 월 분할 주차 라벨과 명칭/번호를 100% 일치시킴
                        target_week = get_week_label(prev_monday)

                    df_active = df[auto_mask].copy()
                    if selected_team not in ["전체", "전체 팀"] and not df_active.empty:
                        df_active = df_active[df_active["worker_team"].apply(lambda t: is_same_team(t, selected_team))]

                    current_period_label = f"{selected_team} - {target_week} (월~일 7일)"
                    is_weekly_view = True

                    # 직전 주(WoW) 비교 데이터 역시 직전 월~일 7일 전체 기준
                    prev_week_start = prev_monday - timedelta(days=7)
                    prev_week_end = prev_monday - timedelta(seconds=1)
                    prev_df = df[(raw_st >= prev_week_start) & (raw_st <= prev_week_end)].copy()
                    if selected_team not in ["전체", "전체 팀"] and not prev_df.empty:
                        prev_df = prev_df[prev_df["worker_team"].apply(lambda t: is_same_team(t, selected_team))]

                    # 하단 주차별 비교표 및 엑셀 주차별_집계: 귀속 월의 이전 주차들과 나란히 비교(월 경계 첫 주 단독 시 비교표 생략)
                    m_ym = re.match(r"^(\d{4}-\d{2})", str(target_week).strip())
                    if m_ym and not is_cross_month_week:
                        target_ym = m_ym.group(1)
                        target_sort_key = _week_sort_key(target_week)
                        available_weeks = [
                            w for w in all_available_weeks
                            if str(w).startswith(target_ym) and _week_sort_key(w) <= target_sort_key
                        ]
                        df_scope = df[df["week_label"].isin(available_weeks)].copy()
                    elif m_ym and is_cross_month_week:
                        target_ym = m_ym.group(1)
                        # 경계 주(예: 10/26~11/01)가 해당 월의 말주인 경우 같은 달 이전 주차 + 금주 7일 통합 행으로 구성
                        prior_weeks = [
                            w for w in all_available_weeks
                            if str(w).startswith(target_ym) and _week_sort_key(w) < _week_sort_key(target_week)
                        ]
                        # target_ym이 12월인데 12월 1주차가 경계 주라면 prior_weeks가 비므로 단독 1주차 처리
                        if prior_weeks:
                            available_weeks = prior_weeks + [target_week]
                            df_prior = df[df["week_label"].isin(prior_weeks)].copy()
                            df_curr_w = df[auto_mask].copy()
                            if not df_curr_w.empty:
                                df_curr_w["week_label"] = target_week
                            df_scope = pd.concat([df_prior, df_curr_w], ignore_index=True)
                            if "msg_hash" in df_scope.columns:
                                df_scope = df_scope.drop_duplicates(subset=["msg_hash"])
                        else:
                            available_weeks = [target_week]
                            df_scope = df_active.copy()
                    else:
                        available_weeks = [target_week]
                        df_scope = df_active.copy()
                else:
                    # 특정 주차 (월요일 아침 수동/특정 지정 시 직전 완료 주간 우선 선택)
                    if clean_target in all_available_weeks:
                        target_week = clean_target
                    else:
                        prev_day_week = get_week_label(now_kst - timedelta(days=1))
                        if now_kst.weekday() == 0:
                            this_monday = (now_kst - timedelta(days=now_kst.weekday())).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
                            raw_st = pd.to_datetime(df["start_time"], errors="coerce").dt.tz_localize(None)
                            prev_week_set = set(df[raw_st < this_monday]["week_label"].dropna().unique())
                            prev_weeks_ordered = [w for w in all_available_weeks if w in prev_week_set]
                            target_week = prev_weeks_ordered[-1] if prev_weeks_ordered else (prev_day_week if prev_day_week in all_available_weeks else all_available_weeks[-1])
                        else:
                            target_week = all_available_weeks[-1]
                    df_active = df[df["week_label"] == target_week].copy()
                    if selected_team not in ["전체", "전체 팀"] and not df_active.empty:
                        df_active = df_active[df_active["worker_team"].apply(lambda t: is_same_team(t, selected_team))]

                    current_period_label = f"{selected_team} - {target_week}"
                    is_weekly_view = True

                    # 전주(WoW) 비교 데이터 (월 경계에서도 직전 주차를 정확히 찾기 위해 전체 정렬 목록 기준 탐색)
                    cur_w_idx = all_available_weeks.index(target_week) if target_week in all_available_weeks else -1
                    prev_df = pd.DataFrame()
                    if cur_w_idx > 0:
                        prev_week_label = all_available_weeks[cur_w_idx - 1]
                        prev_df = df[df["week_label"] == prev_week_label].copy()
                        if selected_team not in ["전체", "전체 팀"] and not prev_df.empty:
                            prev_df = prev_df[prev_df["worker_team"].apply(lambda t: is_same_team(t, selected_team))]
                    else:
                        cur_min_dt = df_active["start_time"].min() if not df_active.empty else None
                        if cur_min_dt is not None:
                            cur_monday = cur_min_dt - pd.Timedelta(days=cur_min_dt.weekday())
                            cur_monday_start = cur_monday.replace(hour=0, minute=0, second=0, microsecond=0)
                            prev_monday_start = cur_monday_start - pd.Timedelta(days=7)
                            prev_sunday_end = cur_monday_start - pd.Timedelta(seconds=1)
                            raw_dt = pd.to_datetime(df["start_time"], errors="coerce")
                            prev_df = df[(raw_dt >= prev_monday_start) & (raw_dt <= prev_sunday_end)].copy()
                            if selected_team not in ["전체", "전체 팀"] and not prev_df.empty:
                                prev_df = prev_df[prev_df["worker_team"].apply(lambda t: is_same_team(t, selected_team))]

                    # 📅 주차별 비교표 및 엑셀 주차별_집계는 대상 주차가 속한 해당 월(YYYY-MM)의 1주차 ~ target_week까지만 포함
                    m_ym = re.match(r"^(\d{4}-\d{2})", str(target_week).strip())
                    if m_ym:
                        target_ym = m_ym.group(1)
                        target_sort_key = _week_sort_key(target_week)
                        available_weeks = [
                            w for w in all_available_weeks
                            if str(w).startswith(target_ym) and _week_sort_key(w) <= target_sort_key
                        ]
                        df_scope = df[df["week_label"].isin(available_weeks)].copy()

        # 직급(worker_title) 보강
        if "worker_title" not in df_active.columns:
            def get_title(name):
                info = team_members_dict.get(name, {})
                return info.get("job_title", "") if isinstance(info, dict) else ""
            df_active["worker_title"] = df_active["worker_name"].apply(get_title)

        # ----------------------------------------------------
        # 2. 🏛️ 핵심 성과 지표 산출 (5초 펄스 카드)
        # ----------------------------------------------------
        tot_hours = round(df_active["actual_hours"].sum(), 1) if not df_active.empty else 0.0
        tot_cnt = len(df_active)
        tot_workers = df_active["worker_name"].nunique() if not df_active.empty else 0
        tot_clients = df_active["client_name"].nunique() if not df_active.empty else 0
        avg_hours_per_worker = round(tot_hours / tot_workers, 1) if tot_workers > 0 else 0.0

        est_df = df_active[df_active["estimated_hours"] > 0] if not df_active.empty else pd.DataFrame()
        if not est_df.empty:
            on_time_cnt = (est_df["actual_hours"] <= est_df["estimated_hours"]).sum()
            overdue_cnt = (est_df["actual_hours"] > est_df["estimated_hours"]).sum()
            on_time_rate = round((on_time_cnt / len(est_df)) * 100, 1)
        else:
            on_time_rate = 100.0
            overdue_cnt = 0

        # 전기 비교
        prev_tot_hours = round(prev_df["actual_hours"].sum(), 1) if not prev_df.empty else None
        prev_w_cnt = prev_df["worker_name"].nunique() if not prev_df.empty else 0
        prev_avg_hours = round(prev_tot_hours / prev_w_cnt, 1) if (prev_tot_hours is not None and prev_w_cnt > 0) else None
        prev_tot_clients = prev_df["client_name"].nunique() if not prev_df.empty else None

        def get_delta_badge(cur_val, prev_val, is_positive_good=True):
            period_type = "전주" if is_weekly_view else "전월"
            if prev_val is None or prev_val == 0 or pd.isna(prev_val):
                return "<span style='color:#94a3b8; font-size:11px; font-weight:600;'>전기 비교불가</span>"
            diff = cur_val - prev_val
            pct = (diff / prev_val) * 100
            if diff > 0:
                color = "#0284c7" if is_positive_good else "#dc2626"
                return f"<span style='color:{color}; font-size:11px; font-weight:bold;'>▲ +{diff:.1f} (+{pct:.1f}% vs {period_type})</span>"
            elif diff < 0:
                color = "#16a34a" if is_positive_good else "#16a34a"
                return f"<span style='color:{color}; font-size:11px; font-weight:bold;'>▼ {diff:.1f} ({pct:.1f}% vs {period_type})</span>"
            else:
                return f"<span style='color:#94a3b8; font-size:11px; font-weight:600;'>- 0.0% ({period_type} 동일)</span>"

        d_hours_badge = get_delta_badge(tot_hours, prev_tot_hours, is_positive_good=True)
        d_avg_badge = get_delta_badge(avg_hours_per_worker, prev_avg_hours, is_positive_good=True)
        d_clients_badge = get_delta_badge(tot_clients, prev_tot_clients, is_positive_good=True)

        # ----------------------------------------------------
        # 3. 📝 AI 경영 브리핑 (어떤 메일이건간에 자동/수동 반드시 Gemini AI 심층 분석 적용)
        # ----------------------------------------------------
        facts = FactExtractor.extract_facts(df_active, prev_df, selected_team, current_period_label)

        ai_briefing = None
        # 화면에서 이미 Gemini AI로 분석 완료된 브리핑이 전달된 경우 그대로 활용
        if ai_briefing_override and isinstance(ai_briefing_override, dict):
            if "Gemini" in ai_briefing_override.get("source", ""):
                ai_briefing = ai_briefing_override

        # 미분석(팩트 기반 규칙 브리핑) 상태이거나 자동 배치 발송인 경우: 반드시 Gemini AI 호출 강제 실행
        if not ai_briefing:
            ai_briefing = AIBriefingService.generate_briefing(facts, force_refresh=True, allow_ai_call=True)

        # Gemini 호출 실패(API 장애) 시 팩트 기반 규칙 브리핑으로 안전 Fallback
        if not ai_briefing:
            ai_briefing = AIBriefingService._generate_fact_based_rule_briefing(facts)

        briefing_source = ai_briefing.get("source", "✨ Gemini AI 심층 분석")
        is_gemini = "Gemini" in briefing_source
        ai_badge_text = "✨ Gemini AI 심층 컨설팅" if is_gemini else "📊 팩트 기반 규칙 브리핑"

        overview_text = AIBriefingService.clean_briefing_text(ai_briefing.get('overview', '집계 데이터가 충분하지 않습니다.'))
        risks_text = AIBriefingService.clean_briefing_text(ai_briefing.get('risks', '특이 리스크 요인이 감지되지 않았습니다.'))
        recomms_text = AIBriefingService.clean_briefing_text(ai_briefing.get('recommendations', '기존 운영 전략을 지속 유지하십시오.'))

        # ----------------------------------------------------
        # 4. 📅 주차별 핵심 실적 종합 비교표 (Weekly Breakdown Matrix)
        # ----------------------------------------------------
        weekly_matrix_html = ""
        weekly_matrix_rows = []
        if available_weeks and (len(available_weeks) > 1 or not is_weekly_view):
            for w_label in available_weeks:
                sub_w = df_scope[df_scope["week_label"] == w_label]
                if selected_team not in ["전체", "전체 팀"] and not sub_w.empty:
                    sub_w = sub_w[sub_w["worker_team"].apply(lambda t: is_same_team(t, selected_team))]
                if sub_w.empty:
                    continue
                w_hours = round(sub_w["actual_hours"].sum(), 1)
                w_workers = sub_w["worker_name"].nunique()
                w_cnt = len(sub_w)
                w_avg = round(w_hours / w_workers, 1) if w_workers > 0 else 0.0
                w_night = int(sub_w["is_night_work"].sum()) if "is_night_work" in sub_w.columns else 0
                w_wknd = int(sub_w["is_weekend_work"].sum()) if "is_weekend_work" in sub_w.columns else 0

                w_top_c = sub_w.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False).head(2)
                w_top_c_str = ", ".join([f"{cn}({round(ch,1)}h)" for cn, ch in w_top_c.items()]) if not w_top_c.empty else "-"

                # 주 52h 초과 건전성: 월~일 7일 연속 기준 + 교육/휴가 제외 (대시보드와 동일)
                sub_w_gov = build_mon_sun_overwork_df(sub_w, df_full_for_overwork)
                if sub_w_gov.empty:
                    sub_w_gov = sub_w
                sub_w_work = sub_w_gov[~sub_w_gov["log_type"].fillna("").astype(str).str.contains("교육|휴가")] if "log_type" in sub_w_gov.columns else sub_w_gov
                w_agg = sub_w_work.groupby("worker_name")["actual_hours"].sum() if not sub_w_work.empty else pd.Series(dtype=float)
                w_danger = int((w_agg >= 52.0).sum())
                w_status = f"<span style='color:#dc2626; font-weight:bold;'>🚨 52h 초과({w_danger}명)</span>" if w_danger > 0 else "<span style='color:#16a34a; font-weight:bold;'>🟢 안정</span>"

                weekly_matrix_rows.append({
                    "주차": w_label,
                    "투입인원": w_workers,
                    "작업건수": w_cnt,
                    "총공수": w_hours,
                    "평균공수": w_avg,
                    "주요고객사": w_top_c_str,
                    "야간건수": w_night,
                    "주말건수": w_wknd,
                    "건전성태그": "52h 초과" if w_danger > 0 else "안정"
                })

                weekly_matrix_html += f"""
                <tr style="border-bottom: 1px solid #e2e8f0; font-size: 12.5px;">
                    <td style="padding: 8px 10px; font-weight: bold; color: #002d42;">{w_label}</td>
                    <td style="padding: 8px 10px; text-align: center; color: #334155;">{w_workers}명</td>
                    <td style="padding: 8px 10px; text-align: center; color: #334155;">{w_cnt:,}건</td>
                    <td style="padding: 8px 10px; text-align: right; color: #005073; font-weight: bold;">{w_hours:,}h</td>
                    <td style="padding: 8px 10px; text-align: right; color: #0284c7; font-weight: bold;">{w_avg}h</td>
                    <td style="padding: 8px 10px; color: #475569; font-size: 12px;">{w_top_c_str}</td>
                    <td style="padding: 8px 10px; text-align: center; color: #475569;">{w_night}건</td>
                    <td style="padding: 8px 10px; text-align: center; color: #475569;">{w_wknd}건</td>
                    <td style="padding: 8px 10px; text-align: center;">{w_status}</td>
                </tr>
                """

        # ----------------------------------------------------
        # 5. ⚖️ 인력 운영 건전성 & 법정 근로시간 거버넌스
        # ----------------------------------------------------
        danger_names, caution_names, safe_names = [], [], []
        danger_detail_map = {}
        caution_detail_map = {}

        def format_week_short(w_lbl: str) -> str:
            if not w_lbl:
                return ""
            base = str(w_lbl).split(" (")[0].strip()
            parts = base.split(" ")
            if len(parts) >= 2 and "-" in parts[0]:
                try:
                    _, month = parts[0].split("-")
                    return f"{int(month)}월 {parts[1]}"
                except Exception:
                    return base
            return base

        worker_hours = df_active.groupby("worker_name")["actual_hours"].sum().to_dict() if ("worker_name" in df_active.columns and not df_active.empty) else {}
        if not df_active.empty and "worker_name" in df_active.columns:
            all_active_workers = list(df_active["worker_name"].dropna().unique())
            if "start_time" in df_active.columns or "week_label" in df_active.columns:
                # 📅 주 40h/52h 법정 근로시간 거버넌스: 월~일 7일 연속 기준 + [교육]/[휴가] 제외 (대시보드와 동일)
                mon_sun_gov_df = build_mon_sun_overwork_df(df_active, df_full_for_overwork)
                if mon_sun_gov_df.empty:
                    mon_sun_gov_df = df_active.copy()
                df_active_work = mon_sun_gov_df[~mon_sun_gov_df["log_type"].fillna("").astype(str).str.contains("교육|휴가")] if "log_type" in mon_sun_gov_df.columns else mon_sun_gov_df
                wk_agg = df_active_work.groupby(["worker_name", "week_label"])["actual_hours"].sum().reset_index() if not df_active_work.empty else pd.DataFrame(columns=["worker_name", "week_label", "actual_hours"])
                danger_rows = wk_agg[wk_agg["actual_hours"] >= 52.0]
                caution_rows = wk_agg[(wk_agg["actual_hours"] >= 40.0) & (wk_agg["actual_hours"] < 52.0)]

                danger_workers = danger_rows["worker_name"].unique()
                caution_workers = caution_rows["worker_name"].unique()

                def extract_week_sort_key(w_lbl: str):
                    nums = [int(n) for n in re.findall(r'\d+', str(w_lbl))]
                    return nums if nums else [9999]

                def get_earliest_week_key(w, sub_df):
                    w_sub = sub_df[sub_df["worker_name"] == w]
                    if not w_sub.empty:
                        keys = [extract_week_sort_key(wl) for wl in w_sub["week_label"]]
                        return min(keys)
                    return [9999]

                danger_names = sorted(
                    list(danger_workers),
                    key=lambda w: (get_earliest_week_key(w, danger_rows), -worker_hours.get(w, 0.0))
                )
                caution_names = sorted(
                    [w for w in caution_workers if w not in danger_names],
                    key=lambda w: (get_earliest_week_key(w, caution_rows), -worker_hours.get(w, 0.0))
                )

                show_week_info = (not is_weekly_view) or (mon_sun_gov_df["week_label"].nunique() > 1)
                for w in danger_names:
                    sub_d = danger_rows[danger_rows["worker_name"] == w].copy()
                    sub_d["_w_sort"] = sub_d["week_label"].apply(extract_week_sort_key)
                    sub_d = sub_d.sort_values(by="_w_sort", ascending=True)
                    if show_week_info:
                        wk_infos = [f"{format_week_short(r['week_label'])}: {r['actual_hours']:.1f}h" for _, r in sub_d.iterrows()]
                        danger_detail_map[w] = f"{w}({', '.join(wk_infos)})"
                    else:
                        danger_detail_map[w] = f"{w}({sub_d['actual_hours'].max():.1f}h)"

                for w in caution_names:
                    sub_c = caution_rows[caution_rows["worker_name"] == w].copy()
                    sub_c["_w_sort"] = sub_c["week_label"].apply(extract_week_sort_key)
                    sub_c = sub_c.sort_values(by="_w_sort", ascending=True)
                    if show_week_info:
                        wk_infos = [f"{format_week_short(r['week_label'])}: {r['actual_hours']:.1f}h" for _, r in sub_c.iterrows()]
                        caution_detail_map[w] = f"{w}({', '.join(wk_infos)})"
                    else:
                        caution_detail_map[w] = f"{w}({sub_c['actual_hours'].max():.1f}h)"

            safe_names = sorted([w for w in all_active_workers if w not in danger_names and w not in caution_names], key=lambda w: worker_hours.get(w, 0.0), reverse=True)

        danger_cnt = len(danger_names)
        caution_cnt = len(caution_names)
        safe_cnt = len(safe_names)

        danger_str_list = [danger_detail_map.get(w, f"{w}({worker_hours.get(w, 0.0):.1f}h)") for w in danger_names]
        caution_str_list = [caution_detail_map.get(w, f"{w}({worker_hours.get(w, 0.0):.1f}h)") for w in caution_names]
        safe_str_list = [f"{w}({worker_hours.get(w, 0.0):.1f}h)" for w in safe_names]

        danger_text = "<br>".join(danger_str_list) if danger_str_list else "초과 인원 없음 (안전)"
        caution_text = "<br>".join(caution_str_list) if caution_str_list else "주의 대상자 없음 (안전)"
        safe_text = ", ".join(safe_str_list) if safe_str_list else "해당 인원 없음"

        # ----------------------------------------------------
        # 6. 🏢 전체 고객사별 공수 투입 및 파레토 분석
        # ----------------------------------------------------
        client_agg = df_active.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False) if not df_active.empty else pd.Series()
        all_clients = client_agg.reset_index()
        all_clients.columns = ["client_name", "actual_hours"]
        all_clients["cum_pct"] = (all_clients["actual_hours"].cumsum() / tot_hours) * 100 if tot_hours > 0 else 0.0

        # 파레토 80% 인덱스 계산
        cum_80_idx = len(all_clients)
        for idx, pct in enumerate(all_clients["cum_pct"]):
            if pct >= 80.0:
                cum_80_idx = idx + 1
                break

        if cum_80_idx <= 3:
            top_pareto_names = ", ".join(all_clients.iloc[:cum_80_idx]["client_name"].tolist())
        else:
            top_3_names = ", ".join(all_clients.iloc[:3]["client_name"].tolist())
            top_pareto_names = f"{top_3_names} 외 {cum_80_idx - 3}개사"

        top_pareto_pct = all_clients.iloc[cum_80_idx - 1]["cum_pct"] if not all_clients.empty else 0.0

        # 고객사 집중도 배너 HTML
        pareto_banner_html = f"""
        <div style="background: #f0fdf4; border: 1.5px solid #86efac; border-left: 5px solid #16a34a; border-radius: 8px; padding: 12px 16px; margin-bottom: 12px;">
            <div style="font-size: 12.5px; color: #14532d; font-weight: bold; line-height: 1.6;">
                💡 <b>고객사 공수 집중도 분석</b>: <b>{current_period_label}</b> 기준 지원 고객사는 총 <b>{tot_clients}개사</b>이며, 
                전체 업무 공수(<b>{tot_hours:,}시간</b>)의 <b>{top_pareto_pct:.1f}%</b>가 상위 <b>{cum_80_idx}개 고객사({top_pareto_names})</b>에 집중 투입되었습니다.
            </div>
        </div>
        """

        # 단일 고객사 30% 초과 편중 경보 배너 HTML
        over_30_clients = [(c_n, c_h, (c_h / tot_hours) * 100) for c_n, c_h in client_agg.items() if tot_hours > 0 and ((c_h / tot_hours) * 100) >= 30.0]
        warning_banner_html = ""
        if over_30_clients:
            over_30_details = ", ".join([f"<b>{cn}</b>({pct:.1f}%, {ch:,}h)" for cn, ch, pct in over_30_clients])
            warning_banner_html = f"""
            <div style="background: #fffbeb; border: 1.5px solid #fcd34d; border-left: 5px solid #f59e0b; border-radius: 8px; padding: 11px 16px; margin-bottom: 12px;">
                <div style="font-size: 12.5px; color: #b45309; font-weight: bold; line-height: 1.6;">
                    ⚠️ <b>고객사 의존도 주의 경보</b>: 단일 고객사 {over_30_details}의 비중이 전체의 <b>30% 이상</b>을 차지하여 특정 고객사 업무 편중 리스크가 감지되었습니다.
                </div>
            </div>
            """

        # 고객사 테이블 행 생성 (단일 GroupBy 사전 집계 최적화)
        client_grp = df_active.groupby("client_name")
        c_w_counts = client_grp["worker_name"].nunique().to_dict()
        c_counts = client_grp.size().to_dict()
        c_tasks = client_grp["task_description"].agg(lambda s: ", ".join(s.dropna().unique()[:2])).to_dict()

        client_rows_list = []
        cum_running = 0.0
        for rank, (c_name, c_h) in enumerate(client_agg.items(), 1):
            c_share = round((c_h / tot_hours) * 100, 1) if tot_hours > 0 else 0.0
            cum_running = round(cum_running + c_share, 1)
            c_w_cnt = c_w_counts.get(c_name, 0)
            c_cnt = c_counts.get(c_name, 0)
            tasks = c_tasks.get(c_name, "")
            client_rows_list.append(f"""
            <tr style="border-bottom: 1px solid #e2e8f0; font-size: 12.5px;">
                <td style="padding: 8px 10px; font-weight: bold; color: #005073; text-align: center;">{rank}위</td>
                <td style="padding: 8px 10px; font-weight: bold; color: #0f172a;">{c_name}</td>
                <td style="padding: 8px 10px; text-align: center; color: #334155;">{c_w_cnt}명</td>
                <td style="padding: 8px 10px; text-align: center; color: #334155;">{c_cnt:,}건</td>
                <td style="padding: 8px 10px; text-align: right; color: #005073; font-weight: bold;">{c_h:.1f}h</td>
                <td style="padding: 8px 10px; text-align: right; color: #0284c7; font-weight: bold;">{c_share}%</td>
                <td style="padding: 8px 10px; text-align: right; color: #ea580c; font-weight: bold;">{cum_running:.1f}%</td>
                <td style="padding: 8px 10px; color: #475569; font-size: 12px;">{tasks}</td>
            </tr>
            """)
        client_rows_html = "".join(client_rows_list)

        # ----------------------------------------------------
        # 7. 👥 전체 팀원별 공수 투입 현황 (단일 GroupBy 사전 집계 최적화)
        # ----------------------------------------------------
        worker_agg = df_active.groupby("worker_name")["actual_hours"].sum().sort_values(ascending=False) if not df_active.empty else pd.Series()
        worker_grp = df_active.groupby("worker_name")
        w_counts = worker_grp.size().to_dict()
        w_first_teams = worker_grp["worker_team"].first().to_dict() if "worker_team" in df_active.columns else {}
        w_first_titles = worker_grp["worker_title"].first().to_dict() if "worker_title" in df_active.columns else {}
        
        wc_agg = df_active.groupby(["worker_name", "client_name"])["actual_hours"].sum().reset_index()
        wc_agg = wc_agg.sort_values(by=["worker_name", "actual_hours"], ascending=[True, False])
        top_c_by_worker = {}
        for w_name, grp in wc_agg.groupby("worker_name"):
            top2 = grp.head(2)
            top_c_by_worker[w_name] = ", ".join([f"{r['client_name']}({round(r['actual_hours'],1)}h)" for _, r in top2.iterrows()])

        worker_rows_list = []
        for rank, (w_name, w_h) in enumerate(worker_agg.items(), 1):
            w_team = w_first_teams.get(w_name) or team_mappings.get(w_name, UNASSIGNED_TEAM)
            w_title = w_first_titles.get(w_name, "")
            w_cnt = w_counts.get(w_name, 0)
            top_c_str = top_c_by_worker.get(w_name, "-")
            worker_rows_list.append(f"""
            <tr style="border-bottom: 1px solid #e2e8f0; font-size: 12.5px;">
                <td style="padding: 8px 10px; font-weight: bold; color: #005073; text-align: center;">{rank}위</td>
                <td style="padding: 8px 10px; font-weight: bold; color: #0f172a;">{w_name}</td>
                <td style="padding: 8px 10px; color: #64748b;">{w_team}</td>
                <td style="padding: 8px 10px; text-align: center; color: #475569;">{w_title}</td>
                <td style="padding: 8px 10px; text-align: center; color: #334155;">{w_cnt:,}건</td>
                <td style="padding: 8px 10px; text-align: right; color: #005073; font-weight: bold;">{w_h:.1f}h</td>
                <td style="padding: 8px 10px; color: #475569; font-size: 12px;">{top_c_str}</td>
            </tr>
            """)
        worker_rows_html = "".join(worker_rows_list)

        # ----------------------------------------------------
        # 8. 📈 부서별 종합 집계표
        # ----------------------------------------------------
        all_teams_list = TeamService.get_all_teams() if hasattr(TeamService, "get_all_teams") else ["기술본부", "기술 1팀", "기술 2팀", "기술 3팀", "PI팀"]
        team_table_html = ""
        team_summary_rows = []
        for t_name in all_teams_list + [UNASSIGNED_TEAM]:
            sub_t = df_active[df_active["worker_team"].apply(lambda t: is_same_team(t, t_name))]
            if sub_t.empty:
                continue
            t_w_cnt = sub_t["worker_name"].nunique()
            t_cnt = len(sub_t)
            t_h = round(sub_t["actual_hours"].sum(), 1)
            t_avg_h = round(t_h / t_w_cnt, 1) if t_w_cnt > 0 else 0.0
            t_night = int(sub_t["is_night_work"].sum()) if "is_night_work" in sub_t.columns else 0
            t_wknd = int(sub_t["is_weekend_work"].sum()) if "is_weekend_work" in sub_t.columns else 0
            t_share = round((t_h / tot_hours) * 100, 1) if tot_hours > 0 else 0.0

            team_summary_rows.append({
                "부서/팀명": t_name,
                "투입인원": t_w_cnt,
                "총작업건수": t_cnt,
                "총공수": t_h,
                "1인평균공수": t_avg_h,
                "전체비중": t_share,
                "야간작업": t_night,
                "주말작업": t_wknd
            })

            team_table_html += f"""
            <tr style="border-bottom: 1px solid #e2e8f0; font-size: 12.5px;">
                <td style="padding: 8px 10px; font-weight: bold; color: #002d42;">{t_name}</td>
                <td style="padding: 8px 10px; text-align: center; color: #334155;">{t_w_cnt}명</td>
                <td style="padding: 8px 10px; text-align: center; color: #334155;">{t_cnt:,}건</td>
                <td style="padding: 8px 10px; text-align: right; color: #005073; font-weight: bold;">{t_h:,}h</td>
                <td style="padding: 8px 10px; text-align: right; color: #0284c7; font-weight: bold;">{t_avg_h}h</td>
                <td style="padding: 8px 10px; text-align: right; color: #334155;">{t_share}%</td>
                <td style="padding: 8px 10px; text-align: center; color: #475569;">{t_night}건</td>
                <td style="padding: 8px 10px; text-align: center; color: #475569;">{t_wknd}건</td>
            </tr>
            """

        # 주차별 매트릭스 섹션 HTML 조립
        weekly_matrix_section = ""
        if weekly_matrix_html:
            weekly_matrix_section = f"""
            <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-top: 24px; margin-bottom: 4px;">📅 1. 주차별 핵심 실적 종합 비교표 (Weekly Matrix)</div>
            <div style="font-size: 11.5px; color: #64748b; margin-bottom: 8px;">※ 각 주차 실적은 달력 월(1일~말일) 기준이며, 건전성(주 52h)은 전월 말일을 포함한 월~일 7일 법정 기준입니다.</div>
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 24px; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                <thead>
                    <tr style="background-color: #f1f5f9; color: #334155; font-size: 12px; font-weight: bold; border-bottom: 1.5px solid #cbd5e1;">
                        <th style="padding: 8px 10px; text-align: left;">주차</th>
                        <th style="padding: 8px 10px; text-align: center;">인원</th>
                        <th style="padding: 8px 10px; text-align: center;">건수</th>
                        <th style="padding: 8px 10px; text-align: right;">총공수</th>
                        <th style="padding: 8px 10px; text-align: right;">1인평균</th>
                        <th style="padding: 8px 10px; text-align: left;">주요 고객사 Top 2</th>
                        <th style="padding: 8px 10px; text-align: center;">야간</th>
                        <th style="padding: 8px 10px; text-align: center;">주말</th>
                        <th style="padding: 8px 10px; text-align: center;">건전성(7일)</th>
                    </tr>
                </thead>
                <tbody>
                    {weekly_matrix_html}
                </tbody>
            </table>
            """

        # ----------------------------------------------------
        # 8-1. 💰 예상 비용산정 대시보드 (사전 승인 수신자 전용 대외비 섹션)
        # ----------------------------------------------------
        cost_dashboard_html = ""
        cost_excel_bytes = None
        worker_cost_df = pd.DataFrame()
        client_cost_df = pd.DataFrame()

        if include_cost_estimation and not df_active.empty:
            try:
                from .cost_vault_service import CostVaultService
                if CostVaultService.is_vault_initialized() and not CostVaultService.is_unlocked():
                    cost_dashboard_html = """
                    <div style="margin-top: 24px; padding: 18px 20px; background-color: #fef2f2; border: 1.5px dashed #f87171; border-radius: 8px;">
                        <div style="font-size: 14px; font-weight: bold; color: #991b1b; margin-bottom: 6px;">
                            🔒 비용산정 보안 금고가 잠겨 있어 상세 정산 금액이 마스킹되었습니다.
                        </div>
                        <div style="font-size: 12px; color: #7f1d1d; line-height: 1.5;">
                            정산 금액을 포함하여 발송하려면 대시보드 [예상 비용산정] 메뉴에서 보안 금고를 해제한 후 다시 발송해 주세요.
                        </div>
                    </div>
                    """
                    cost_excel_bytes = None
                    raise RuntimeError("VAULT_LOCKED_MASKED")

                df_calc = CostEstimationService.calculate_costs(df_active)
                cost_kpis = CostEstimationService.get_cost_summary_kpis(df_calc)
                worker_cost_df = CostEstimationService.get_worker_cost_summary(df_calc)
                client_cost_df = CostEstimationService.get_client_cost_summary(df_calc)

                # 별도 비용 정산 다중 시트 엑셀 바이트 생성 (첫 탭: 요약표, 2번째 탭부터: 개인장표)
                try:
                    cost_excel_bytes = ExcelExportService.generate_cost_estimation_report(
                        df_calc=df_calc,
                        worker_df=worker_cost_df,
                        title_suffix=current_period_label
                    )
                except Exception:
                    cost_excel_bytes = None

                # 팀원별 정산 요약 표 행 생성
                worker_cost_rows_html = ""
                for c_idx, (_, r) in enumerate(worker_cost_df.iterrows(), start=1):
                    bg_row = "#f8fafc" if c_idx % 2 == 1 else "#ffffff"
                    w_name_esc = html.escape(str(r.get('worker_name', '')))
                    w_team_esc = html.escape(str(r.get('worker_team', '')))
                    w_title_esc = html.escape(str(r.get('worker_title', '')))
                    worker_cost_rows_html += f"""
                    <tr style="background-color: {bg_row}; border-bottom: 1px solid #e2e8f0; font-size: 12px;">
                        <td style="padding: 7px 8px; text-align: center; color: #64748b;">{c_idx}</td>
                        <td style="padding: 7px 8px; font-weight: bold; color: #002d42;">{w_name_esc}</td>
                        <td style="padding: 7px 8px; text-align: center; color: #475569;">{w_team_esc}</td>
                        <td style="padding: 7px 8px; text-align: center; color: #475569;">{w_title_esc}</td>
                        <td style="padding: 7px 8px; text-align: right; color: #334155;">{int(r.get('hourly_rate', 0)):,}원</td>
                        <td style="padding: 7px 8px; text-align: right; font-weight: bold; color: #005073;">{float(r.get('total_hours', 0.0)):,.1f}h</td>
                        <td style="padding: 7px 8px; text-align: right; color: #d97706;">{float(r.get('overtime_hours', 0.0)):,.1f}h</td>
                        <td style="padding: 7px 8px; text-align: right; color: #475569;">₩ {int(r.get('base_cost', 0)):,}</td>
                        <td style="padding: 7px 8px; text-align: right; color: #16a34a; font-weight: 600;">+₩ {int(r.get('overtime_premium', 0)):,}</td>
                        <td style="padding: 7px 8px; text-align: right; font-weight: 900; color: #005073; background: #f0f9ff;">₩ {int(r.get('total_cost', 0)):,}</td>
                        <td style="padding: 7px 8px; text-align: center; color: #64748b;">{int(r.get('task_count', 0))}건</td>
                    </tr>
                    """

                # 합계 행
                sum_h = float(worker_cost_df["total_hours"].sum()) if not worker_cost_df.empty else 0.0
                sum_ot_h = float(worker_cost_df["overtime_hours"].sum()) if not worker_cost_df.empty else 0.0
                sum_base = int(worker_cost_df["base_cost"].sum()) if not worker_cost_df.empty else 0
                sum_prem = int(worker_cost_df["overtime_premium"].sum()) if not worker_cost_df.empty else 0
                sum_cost = int(worker_cost_df["total_cost"].sum()) if not worker_cost_df.empty else 0
                sum_tasks = int(worker_cost_df["task_count"].sum()) if not worker_cost_df.empty else 0

                worker_cost_total_html = f"""
                <tr style="background-color: #e0f2fe; border-top: 2px solid #005073; border-bottom: 2px solid #005073; font-size: 12px; font-weight: bold;">
                    <td colspan="4" style="padding: 8px 10px; text-align: center; color: #002d42;">총 합 계 ({len(worker_cost_df)}명)</td>
                    <td style="padding: 8px 10px; text-align: right; color: #002d42;">-</td>
                    <td style="padding: 8px 10px; text-align: right; color: #005073;">{sum_h:,.1f}h</td>
                    <td style="padding: 8px 10px; text-align: right; color: #d97706;">{sum_ot_h:,.1f}h</td>
                    <td style="padding: 8px 10px; text-align: right; color: #002d42;">₩ {sum_base:,}</td>
                    <td style="padding: 8px 10px; text-align: right; color: #16a34a;">+₩ {sum_prem:,}</td>
                    <td style="padding: 8px 10px; text-align: right; color: #005073; font-size: 13px; font-weight: 900;">₩ {sum_cost:,}</td>
                    <td style="padding: 8px 10px; text-align: center; color: #002d42;">{sum_tasks:,}건</td>
                </tr>
                """

                # 상위 5개 고객사 정산 행
                client_cost_rows_html = ""
                top_clients = client_cost_df.head(5) if not client_cost_df.empty else pd.DataFrame()
                for c_rank, (_, cr) in enumerate(top_clients.iterrows(), start=1):
                    bg_c = "#f8fafc" if c_rank % 2 == 1 else "#ffffff"
                    c_name_esc = html.escape(str(cr.get('client_name', '')))
                    client_cost_rows_html += f"""
                    <tr style="background-color: {bg_c}; border-bottom: 1px solid #e2e8f0; font-size: 12px;">
                        <td style="padding: 6px 8px; text-align: center; color: #64748b;">{c_rank}위</td>
                        <td style="padding: 6px 8px; font-weight: bold; color: #002d42;">{c_name_esc}</td>
                        <td style="padding: 6px 8px; text-align: center; color: #475569;">{int(cr.get('worker_count', 0))}명</td>
                        <td style="padding: 6px 8px; text-align: right; color: #005073; font-weight: bold;">{float(cr.get('total_hours', 0.0)):,.1f}h</td>
                        <td style="padding: 6px 8px; text-align: right; color: #d97706;">{float(cr.get('overtime_hours', 0.0)):,.1f}h</td>
                        <td style="padding: 6px 8px; text-align: right; font-weight: 900; color: #005073;">₩ {int(cr.get('total_cost', 0)):,}</td>
                    </tr>
                    """

                cost_dashboard_html = f"""
                <!-- 6. 💰 예상 비용산정 대시보드 전체 (사전 승인 수신자 전용 대외비) -->
                <div style="margin-top: 32px; margin-bottom: 24px; border-top: 2px dashed #0284c7; padding-top: 22px;">
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 12px;">
                        <tr>
                            <td>
                                <div style="font-size: 16px; font-weight: 900; color: #002d42; display: flex; align-items: center; gap: 6px;">
                                    <span>💰</span><span>6. 예상 비용산정 대시보드 (근로기준법 제56조 1.5배 할증 반영)</span>
                                </div>
                            </td>
                            <td style="text-align: right;">
                                <span style="font-size: 11px; color: #0369a1; background: #e0f2fe; border: 1px solid #bae6fd; padding: 4px 10px; border-radius: 4px; font-weight: bold;">
                                    🔒 사전 승인 수신자 보안 전송
                                </span>
                            </td>
                        </tr>
                    </table>

                    <!-- 비용 KPI 카드 4개 -->
                    <table width="100%" cellpadding="0" cellspacing="8" border="0" style="margin-bottom: 16px;">
                        <tr>
                            <td width="25%" style="background: #ffffff; border: 1px solid #cbd5e1; border-top: 4px solid #005073; border-radius: 8px; padding: 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                <div style="font-size: 11px; color: #64748b; font-weight: bold;">💳 총 예상 청구금액</div>
                                <div style="font-size: 19px; font-weight: 900; color: #005073; margin: 3px 0;">₩ {cost_kpis['total_cost']:,}</div>
                                <div style="font-size: 10.5px; color: #0284c7;">기본 ₩{cost_kpis['total_base_cost']:,} + 할증 ₩{cost_kpis['total_overtime_premium']:,}</div>
                            </td>
                            <td width="25%" style="background: #ffffff; border: 1px solid #cbd5e1; border-top: 4px solid #0284c7; border-radius: 8px; padding: 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                <div style="font-size: 11px; color: #64748b; font-weight: bold;">⏱️ 총 인정 공수</div>
                                <div style="font-size: 19px; font-weight: 900; color: #0284c7; margin: 3px 0;">{cost_kpis['total_billable_hours']:,.1f} h</div>
                                <div style="font-size: 10.5px; color: #d97706;">야간·주말: {cost_kpis['total_overtime_hours']:,.1f} h (1.5배)</div>
                            </td>
                            <td width="25%" style="background: #ffffff; border: 1px solid #cbd5e1; border-top: 4px solid #10b981; border-radius: 8px; padding: 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                <div style="font-size: 11px; color: #64748b; font-weight: bold;">👥 투입 인원 & 가중단가</div>
                                <div style="font-size: 19px; font-weight: 900; color: #10b981; margin: 3px 0;">{cost_kpis['worker_count']} 명</div>
                                <div style="font-size: 10.5px; color: #64748b;">가중평균 ₩{cost_kpis['avg_hourly_rate']:,}/h</div>
                            </td>
                            <td width="25%" style="background: #ffffff; border: 1px solid #cbd5e1; border-top: 4px solid #8b5cf6; border-radius: 8px; padding: 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                <div style="font-size: 11px; color: #64748b; font-weight: bold;">✏️ 시간 보정(수정)</div>
                                <div style="font-size: 19px; font-weight: 900; color: #8b5cf6; margin: 3px 0;">{cost_kpis['adjusted_count']} 건</div>
                                <div style="font-size: 10.5px; color: #8b5cf6;">관리자 영구 오버라이드</div>
                            </td>
                        </tr>
                    </table>

                    <!-- 팀원별 정산 요약표 -->
                    <div style="font-size: 13.5px; font-weight: 800; color: #002d42; margin-bottom: 6px;">👤 팀원별 투입 공수 및 예상 청구 금액 정산표 (요약)</div>
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 18px; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden;">
                        <thead>
                            <tr style="background-color: #002d42; color: #ffffff; font-size: 11.5px;">
                                <th style="padding: 7px 8px; text-align: center;">순번</th>
                                <th style="padding: 7px 8px; text-align: left;">팀원명</th>
                                <th style="padding: 7px 8px; text-align: center;">소속팀</th>
                                <th style="padding: 7px 8px; text-align: center;">직급</th>
                                <th style="padding: 7px 8px; text-align: right;">단가</th>
                                <th style="padding: 7px 8px; text-align: right;">총 인정공수</th>
                                <th style="padding: 7px 8px; text-align: right;">야간·주말</th>
                                <th style="padding: 7px 8px; text-align: right;">기본 금액</th>
                                <th style="padding: 7px 8px; text-align: right;">할증 가산액</th>
                                <th style="padding: 7px 8px; text-align: right; background: #004165;">최종 청구금액</th>
                                <th style="padding: 7px 8px; text-align: center;">건수</th>
                            </tr>
                        </thead>
                        <tbody>
                            {worker_cost_rows_html}
                            {worker_cost_total_html}
                        </tbody>
                    </table>

                    <!-- 상위 고객사 정산 요약표 -->
                    <div style="font-size: 13.5px; font-weight: 800; color: #002d42; margin-bottom: 6px;">🏢 고객사별 예상 청구 금액 현황 (상위 5개사)</div>
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 12px; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden;">
                        <thead>
                            <tr style="background-color: #003652; color: #ffffff; font-size: 11.5px;">
                                <th style="padding: 6px 8px; text-align: center;">순위</th>
                                <th style="padding: 6px 8px; text-align: left;">고객사명</th>
                                <th style="padding: 6px 8px; text-align: center;">투입 인원</th>
                                <th style="padding: 6px 8px; text-align: right;">총 공수</th>
                                <th style="padding: 6px 8px; text-align: right;">야간·주말</th>
                                <th style="padding: 6px 8px; text-align: right;">최종 예상 청구금액</th>
                            </tr>
                        </thead>
                        <tbody>
                            {client_cost_rows_html if client_cost_rows_html else '<tr><td colspan="6" style="text-align: center; padding: 12px; color: #94a3b8;">데이터 없음</td></tr>'}
                        </tbody>
                    </table>

                    <div style="font-size: 11.5px; color: #64748b; line-height: 1.5; background: #f8fafc; padding: 8px 12px; border-radius: 4px; border: 1px solid #e2e8f0;">
                        💡 <b>상세 장표 안내</b>: 개인별 투입 내역(고객사, 지원 시간대, 근로기준법 1.5배 할증 산정 상세)은 첨부된 <b>정산 엑셀 파일(Estimated_Cost_Report)</b>의 하단 개인별 탭에서 개별 장표로 직접 확인하실 수 있습니다.
                    </div>
                </div>
                """
            except RuntimeError as r_err:
                if str(r_err) != "VAULT_LOCKED_MASKED":
                    cost_dashboard_html = "<!-- 비용산정 섹션 렌더링 오류 -->"
            except Exception:
                cost_dashboard_html = "<!-- 비용산정 섹션 렌더링 오류 -->"

        subject_prefix = "🔍 [WorkLens 업무 실적 및 예상 비용산정 Summary]" if include_cost_estimation else "🔍 [WorkLens 업무 실적 Summary]"
        subject = f"{subject_prefix} {current_period_label}"

        # ----------------------------------------------------
        # 9. 최종 반응형 HTML 템플릿 조립 (대시보드 Summary와 100% 일치)
        # ----------------------------------------------------
        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>{subject}</title>
        </head>
        <body style="margin: 0; padding: 16px; background-color: #f1f5f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Pretendard', Helvetica, Arial, sans-serif;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width: 800px; margin: 0 auto; background-color: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 16px rgba(0,0,0,0.08); border: 1px solid #e2e8f0;">
                <!-- 헤더 배너 -->
                <tr>
                    <td style="background: linear-gradient(135deg, #002d42 0%, #005073 100%); padding: 24px 30px; color: #ffffff;">
                        <table width="100%" cellpadding="0" cellspacing="0" border="0">
                            <tr>
                                <td>
                                    <div style="font-size: 21px; font-weight: 800; letter-spacing: -0.5px;">🔍 WorkLens 주간 업무 실적 Summary</div>
                                    <div style="font-size: 13px; color: #bae6fd; margin-top: 6px;">📅 대상 기준: <b>{current_period_label}</b></div>
                                </td>
                                <td style="text-align: right; vertical-align: middle;">
                                    <span style="background: rgba(255,255,255,0.15); border: 1px solid rgba(255,255,255,0.3); color: #ffffff; padding: 5px 12px; border-radius: 20px; font-size: 12px; font-weight: bold;">
                                        핵심 실적 브리핑
                                    </span>
                                </td>
                            </tr>
                        </table>
                    </td>
                </tr>

                <!-- 본문 컨텐츠 -->
                <tr>
                    <td style="padding: 24px 30px;">
                        <!-- 1. 핵심 성과 지표 (5초 펄스 카드) -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 10px;">🏛️ 핵심 성과 지표 (5초 펄스 진단)</div>
                        <table width="100%" cellpadding="0" cellspacing="8" border="0" style="margin-bottom: 22px;">
                            <tr>
                                <td width="25%" style="background: #ffffff; border: 1px solid #e2e8f0; border-top: 4px solid #005073; border-radius: 8px; padding: 14px 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                    <div style="font-size: 11.5px; color: #64748b; font-weight: bold;">⏱️ 총 투입 공수</div>
                                    <div style="font-size: 22px; font-weight: 900; color: #005073; margin: 4px 0;">{tot_hours:,}h</div>
                                    <div>{d_hours_badge}</div>
                                </td>
                                <td width="25%" style="background: #ffffff; border: 1px solid #e2e8f0; border-top: 4px solid #0284c7; border-radius: 8px; padding: 14px 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                    <div style="font-size: 11.5px; color: #64748b; font-weight: bold;">👥 1인당 평균 공수</div>
                                    <div style="font-size: 22px; font-weight: 900; color: #0284c7; margin: 4px 0;">{avg_hours_per_worker:,}h</div>
                                    <div>{d_avg_badge}</div>
                                </td>
                                <td width="25%" style="background: #ffffff; border: 1px solid #e2e8f0; border-top: 4px solid #10b981; border-radius: 8px; padding: 14px 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                    <div style="font-size: 11.5px; color: #64748b; font-weight: bold;">🏢 지원 고객사 수</div>
                                    <div style="font-size: 22px; font-weight: 900; color: #10b981; margin: 4px 0;">{tot_clients}개사</div>
                                    <div>{d_clients_badge}</div>
                                </td>
                                <td width="25%" style="background: #ffffff; border: 1px solid #e2e8f0; border-top: 4px solid #f59e0b; border-radius: 8px; padding: 14px 12px; text-align: center; box-shadow: 0 2px 6px rgba(0,0,0,0.03);">
                                    <div style="font-size: 11.5px; color: #64748b; font-weight: bold;">🎯 공수 예측 준수율</div>
                                    <div style="font-size: 22px; font-weight: 900; color: #f59e0b; margin: 4px 0;">{on_time_rate}%</div>
                                    <div style="font-size: 11px; color: #64748b; font-weight: 600;">(초과 {overdue_cnt}건)</div>
                                </td>
                            </tr>
                        </table>

                        <!-- 2. AI 업무 실적 핵심 요약 브리핑 -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 10px; display: flex; justify-content: space-between;">
                            <span>📝 업무 실적 핵심 요약 브리핑 & 액션 아이템</span>
                            <span style="font-size: 11px; color: #0284c7; background: #e0f2fe; padding: 2px 8px; border-radius: 4px; font-weight: bold;">[{ai_badge_text}]</span>
                        </div>
                        <div style="background: #ffffff; border: 1.5px solid #005f8a; border-left: 5px solid #005073; border-radius: 8px; padding: 16px 20px; margin-bottom: 24px; font-size: 13px; line-height: 1.8; color: #1e293b; box-shadow: 0 2px 8px rgba(0,45,66,0.05);">
                            <div style="margin-bottom: 8px; background: #f8fafc; padding: 10px 14px; border-radius: 6px; border-left: 3px solid #0284c7;">📌 <b>핵심 변화 & 집중 요인</b>: {overview_text}</div>
                            <div style="margin-bottom: 8px; background: #f8fafc; padding: 10px 14px; border-radius: 6px; border-left: 3px solid #f59e0b;">⚠️ <b>현장 리스크 & 지연 진단</b>: {risks_text}</div>
                            <div style="background: #f8fafc; padding: 10px 14px; border-radius: 6px; border-left: 3px solid #10b981;">💡 <b>차기 운영 전략 & 액션 플랜</b>: {recomms_text}</div>
                        </div>

                        <!-- 3. 주차별 종합 비교표 (있을 경우만 표출) -->
                        {weekly_matrix_section}

                        <!-- 4. 인력 운영 건전성 & 법정 근로시간 거버넌스 -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 10px;">⚖️ 2. 인력 운영 건전성 & 법정 근로시간 거버넌스</div>
                        <table width="100%" cellpadding="0" cellspacing="8" border="0" style="margin-bottom: 24px;">
                            <tr>
                                <td width="33.3%" style="background: #ffffff; border: 1.5px solid {'#fca5a5' if danger_cnt > 0 else '#e2e8f0'}; border-left: 4px solid {'#dc2626' if danger_cnt > 0 else '#16a34a'}; border-radius: 6px; padding: 12px 14px; vertical-align: top;">
                                    <div style="font-size: 11px; font-weight: bold; color: #64748b;">🚨 주 52시간 초과 위험군</div>
                                    <div style="font-size: 20px; font-weight: 900; color: {'#dc2626' if danger_cnt > 0 else '#16a34a'}; margin: 2px 0;">{danger_cnt}명</div>
                                    <div style="font-size: 11px; color: {'#dc2626' if danger_cnt > 0 else '#64748b'}; font-weight: 600; line-height: 1.5;">{danger_text}</div>
                                </td>
                                <td width="33.3%" style="background: #ffffff; border: 1.5px solid {'#fde68a' if caution_cnt > 0 else '#e2e8f0'}; border-left: 4px solid {'#d97706' if caution_cnt > 0 else '#16a34a'}; border-radius: 6px; padding: 12px 14px; vertical-align: top;">
                                    <div style="font-size: 11px; font-weight: bold; color: #64748b;">⚠️ 주 40~52시간 관리 주의군</div>
                                    <div style="font-size: 20px; font-weight: 900; color: {'#d97706' if caution_cnt > 0 else '#16a34a'}; margin: 2px 0;">{caution_cnt}명</div>
                                    <div style="font-size: 11px; color: {'#d97706' if caution_cnt > 0 else '#64748b'}; font-weight: 600; line-height: 1.5;">{caution_text}</div>
                                </td>
                                <td width="33.3%" style="background: #ffffff; border: 1.5px solid #e2e8f0; border-left: 4px solid #16a34a; border-radius: 6px; padding: 12px 14px; vertical-align: top;">
                                    <div style="font-size: 11px; font-weight: bold; color: #64748b;">🟢 안정적 근로시간 준수군</div>
                                    <div style="font-size: 20px; font-weight: 900; color: #16a34a; margin: 2px 0;">{safe_cnt}명</div>
                                    <div style="font-size: 11px; color: #16a34a; font-weight: 600; line-height: 1.5;">{safe_text}</div>
                                </td>
                            </tr>
                        </table>

                        <!-- 5. 전체 고객사별 공수 투입 및 파레토 분석 -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 8px;">🏢 3. 전체 고객사별 공수 투입 및 파레토 분석 (전체 {len(client_agg)}개사)</div>
                        {pareto_banner_html}
                        {warning_banner_html}
                        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 24px; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                            <thead>
                                <tr style="background-color: #f1f5f9; color: #334155; font-size: 12px; font-weight: bold; border-bottom: 1.5px solid #cbd5e1;">
                                    <th style="padding: 8px 10px; text-align: center;">순위</th>
                                    <th style="padding: 8px 10px; text-align: left;">고객사명</th>
                                    <th style="padding: 8px 10px; text-align: center;">인원</th>
                                    <th style="padding: 8px 10px; text-align: center;">건수</th>
                                    <th style="padding: 8px 10px; text-align: right;">투입공수</th>
                                    <th style="padding: 8px 10px; text-align: right;">공수비중</th>
                                    <th style="padding: 8px 10px; text-align: right;">누적비중</th>
                                    <th style="padding: 8px 10px; text-align: left;">주요 지원 작업</th>
                                </tr>
                            </thead>
                            <tbody>
                                {client_rows_html if client_rows_html else '<tr><td colspan="8" style="text-align: center; padding: 15px; color: #94a3b8;">데이터 없음</td></tr>'}
                            </tbody>
                        </table>

                        <!-- 6. 전체 팀원별 공수 투입 현황 -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 8px;">👥 4. 전체 팀원별 공수 투입 현황 (전체 {len(worker_agg)}명)</div>
                        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 24px; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                            <thead>
                                <tr style="background-color: #f1f5f9; color: #334155; font-size: 12px; font-weight: bold; border-bottom: 1.5px solid #cbd5e1;">
                                    <th style="padding: 8px 10px; text-align: center;">순위</th>
                                    <th style="padding: 8px 10px; text-align: left;">팀원명</th>
                                    <th style="padding: 8px 10px; text-align: left;">소속팀</th>
                                    <th style="padding: 8px 10px; text-align: center;">직급</th>
                                    <th style="padding: 8px 10px; text-align: center;">건수</th>
                                    <th style="padding: 8px 10px; text-align: right;">총 공수</th>
                                    <th style="padding: 8px 10px; text-align: left;">주요 고객사</th>
                                </tr>
                            </thead>
                            <tbody>
                                {worker_rows_html if worker_rows_html else '<tr><td colspan="7" style="text-align: center; padding: 15px; color: #94a3b8;">데이터 없음</td></tr>'}
                            </tbody>
                        </table>

                        <!-- 7. 부서별 종합 집계표 -->
                        <div style="font-size: 15px; font-weight: 800; color: #002d42; margin-bottom: 8px;">📈 5. 부서별 종합 집계표</div>
                        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse; margin-bottom: 16px; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;">
                            <thead>
                                <tr style="background-color: #f1f5f9; color: #334155; font-size: 12px; font-weight: bold; border-bottom: 1.5px solid #cbd5e1;">
                                    <th style="padding: 8px 10px; text-align: left;">부서/팀명</th>
                                    <th style="padding: 8px 10px; text-align: center;">투입인원</th>
                                    <th style="padding: 8px 10px; text-align: center;">총작업건수</th>
                                    <th style="padding: 8px 10px; text-align: right;">총 공수</th>
                                    <th style="padding: 8px 10px; text-align: right;">1인당평균</th>
                                    <th style="padding: 8px 10px; text-align: right;">전체비중</th>
                                    <th style="padding: 8px 10px; text-align: center;">야간작업</th>
                                    <th style="padding: 8px 10px; text-align: center;">주말작업</th>
                                </tr>
                            </thead>
                            <tbody>
                                {team_table_html if team_table_html else '<tr><td colspan="8" style="text-align: center; padding: 15px; color: #94a3b8;">데이터 없음</td></tr>'}
                            </tbody>
                        </table>

                        {cost_dashboard_html}
                    </td>
                </tr>

                <!-- 푸터 안내 -->
                <tr>
                    <td style="background-color: #f8fafc; border-top: 1px solid #e2e8f0; padding: 18px 30px; text-align: center; color: #94a3b8; font-size: 12px; line-height: 1.6;">
                        본 메일은 WorkLens 스마트 업무 분석 관제 시스템에서 발송된 업무 실적 Summary 리포트입니다.<br>
                        상세 작업 내역은 첨부된 엑셀 파일(<code>Work_Summary_{get_current_kst_time().strftime('%Y%m%d')}.xlsx</code>) 또는 <a href="https://worklens.streamlit.app" target="_blank" style="color: #0284c7; font-weight: bold; text-decoration: underline;">WorkLens 웹 대시보드</a>에서 확인하실 수 있습니다.
                    </td>
                </tr>
            </table>
        </body>
        </html>
        """

        # ----------------------------------------------------
        # 10. 고도화된 다중 시트 엑셀 파일 생성
        # ----------------------------------------------------
        excel_buffer = io.BytesIO()
        with pd.ExcelWriter(excel_buffer, engine="openpyxl") as writer:
            # Sheet 1: 상세 작업 로그
            export_cols = [c for c in ["worker_name", "worker_team", "worker_title", "client_name", "start_time", "end_time", "actual_hours", "task_description", "is_night_work", "is_weekend_work"] if c in df_active.columns]
            export_df = df_active[export_cols].copy()
            if "start_time" in export_df.columns:
                export_df["start_time"] = pd.to_datetime(export_df["start_time"]).dt.strftime("%Y-%m-%d %H:%M")
            if "end_time" in export_df.columns:
                export_df["end_time"] = pd.to_datetime(export_df["end_time"]).dt.strftime("%Y-%m-%d %H:%M")
            if "is_night_work" in export_df.columns:
                export_df["is_night_work"] = export_df["is_night_work"].apply(lambda x: "Y" if x else "N")
            if "is_weekend_work" in export_df.columns:
                export_df["is_weekend_work"] = export_df["is_weekend_work"].apply(lambda x: "Y" if x else "N")
            col_rename = {
                "worker_name": "엔지니어", "worker_team": "소속팀", "worker_title": "직급",
                "client_name": "고객사", "start_time": "시작일시", "end_time": "종료일시",
                "actual_hours": "투입공수(h)", "task_description": "작업내용",
                "is_night_work": "야간여부", "is_weekend_work": "주말여부"
            }
            export_df = export_df.rename(columns=col_rename)
            export_df.to_excel(writer, index=False, sheet_name="상세_작업로그")

            # Sheet 2: 고객사별 집계
            if not client_agg.empty:
                c_rows = []
                c_cum = 0.0
                for rank, (c_name, c_h) in enumerate(client_agg.items(), 1):
                    sub_c = df_active[df_active["client_name"] == c_name]
                    share = round((c_h / tot_hours) * 100, 1) if tot_hours > 0 else 0.0
                    c_cum = round(c_cum + share, 1)
                    c_rows.append({
                        "순위": f"{rank}위",
                        "고객사명": c_name,
                        "투입 인원": sub_c["worker_name"].nunique(),
                        "작업 건수": len(sub_c),
                        "총 투입공수(h)": round(c_h, 1),
                        "공수 비중(%)": share,
                        "누적 점유율(%)": c_cum
                    })
                pd.DataFrame(c_rows).to_excel(writer, index=False, sheet_name="고객사별_집계")

            # Sheet 3: 팀원별 집계
            if not worker_agg.empty:
                w_rows = []
                for rank, (w_name, w_h) in enumerate(worker_agg.items(), 1):
                    sub_w = df_active[df_active["worker_name"] == w_name]
                    w_team = sub_w["worker_team"].iloc[0] if "worker_team" in sub_w.columns and pd.notna(sub_w["worker_team"].iloc[0]) else team_mappings.get(w_name, UNASSIGNED_TEAM)
                    w_title = sub_w["worker_title"].iloc[0] if "worker_title" in sub_w.columns and pd.notna(sub_w["worker_title"].iloc[0]) else ""
                    top_c = sub_w.groupby("client_name")["actual_hours"].sum().sort_values(ascending=False).head(2)
                    top_c_str = ", ".join([f"{cn}({round(ch,1)}h)" for cn, ch in top_c.items()]) if not top_c.empty else "-"
                    w_rows.append({
                        "순위": f"{rank}위",
                        "팀원명": w_name,
                        "소속팀": w_team,
                        "직급": w_title,
                        "작업 건수": len(sub_w),
                        "총 투입공수(h)": round(w_h, 1),
                        "야간 작업(건)": int(sub_w["is_night_work"].sum()) if "is_night_work" in sub_w.columns else 0,
                        "주말 작업(건)": int(sub_w["is_weekend_work"].sum()) if "is_weekend_work" in sub_w.columns else 0,
                        "주요 지원 고객사": top_c_str
                    })
                pd.DataFrame(w_rows).to_excel(writer, index=False, sheet_name="팀원별_집계")

            # Sheet 4: 부서별 집계
            if team_summary_rows:
                pd.DataFrame(team_summary_rows).to_excel(writer, index=False, sheet_name="부서별_집계")

            # Sheet 5: 주차별 집계 (복수 주차일 때)
            if weekly_matrix_rows:
                pd.DataFrame(weekly_matrix_rows).to_excel(writer, index=False, sheet_name="주차별_집계")

            # Sheet 6: 비용_요약표 (사전 승인된 수신자 전용)
            if include_cost_estimation and not worker_cost_df.empty:
                cost_summary_cols = [
                    "worker_name", "worker_team", "worker_title", "hourly_rate",
                    "total_hours", "overtime_hours", "base_cost", "overtime_premium", "total_cost",
                    "task_count"
                ]
                cost_disp_df = worker_cost_df[[c for c in cost_summary_cols if c in worker_cost_df.columns]].copy()
                cost_disp_df = cost_disp_df.rename(columns={
                    "worker_name": "팀원명", "worker_team": "소속팀", "worker_title": "직급",
                    "hourly_rate": "시간당단가(원)", "total_hours": "총인정공수(h)", "overtime_hours": "야간·주말공수(h)",
                    "base_cost": "기본금액(원)", "overtime_premium": "할증가산액(원)", "total_cost": "최종청구금액(원)",
                    "task_count": "작업건수"
                })
                cost_disp_df.to_excel(writer, index=False, sheet_name="비용_요약표")

        excel_bytes = excel_buffer.getvalue()

        if return_cost_excel:
            return subject, html_content, excel_bytes, cost_excel_bytes
        return subject, html_content, excel_bytes
