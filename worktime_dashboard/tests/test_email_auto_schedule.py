# -*- coding: utf-8 -*-
import io
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
import pandas as pd

from src.services.email_schedule_service import EmailScheduleService
from src.services.email_dispatch_service import EmailDispatchService
from src.services.email_report_service import EmailReportService
from src.services.schedule_sync_service import ScheduleSyncService
from src.services.ai_briefing_service import AIBriefingService
from src.services.monthly_worklog_service import MonthlyWorklogService
from src.database.supabase_client import db_manager
from src.common.time_utils import get_current_kst_time

KST = timezone(timedelta(hours=9))


def _build_multi_month_work_logs() -> pd.DataFrame:
    """여러 월(2026-09 ~ 2026-12)의 테스트용 작업 로그 DataFrame 생성"""
    rows = [
        # 2026-09
        ("2026-09-14 09:00:00", "2026-09-14 17:00:00", 8.0, "홍길동", "기술 1팀", "고객A", "9월 점검"),
        # 2026-10 (4주차, 5주차)
        ("2026-10-19 09:00:00", "2026-10-19 17:00:00", 8.0, "홍길동", "기술 1팀", "고객A", "10월 4주차 점검"),
        ("2026-10-27 09:00:00", "2026-10-27 17:00:00", 8.0, "홍길동", "기술 1팀", "고객B", "10월 5주차 구축"),
        # 2026-11 (1주차~6주차)
        ("2026-11-01 10:00:00", "2026-11-01 14:00:00", 4.0, "홍길동", "기술 1팀", "고객A", "11월 1주차 주말"),
        ("2026-11-04 09:00:00", "2026-11-04 17:00:00", 8.0, "홍길동", "기술 1팀", "고객A", "11월 2주차 지원"),
        ("2026-11-11 09:00:00", "2026-11-11 17:00:00", 8.0, "홍길동", "기술 1팀", "고객B", "11월 3주차 지원"),
        ("2026-11-18 09:00:00", "2026-11-18 18:00:00", 9.0, "홍길동", "기술 1팀", "고객B", "11월 4주차 지원"),
        ("2026-11-25 09:00:00", "2026-11-25 18:00:00", 9.0, "홍길동", "기술 1팀", "고객C", "11월 5주차 지원"),
        ("2026-11-30 09:00:00", "2026-11-30 15:00:00", 6.0, "홍길동", "기술 1팀", "고객C", "11월 6주차 당일"),
        # 2026-12 (1주차)
        ("2026-12-03 09:00:00", "2026-12-03 18:00:00", 9.0, "홍길동", "기술 1팀", "고객D", "12월 1주차 예정"),
    ]
    data = []
    for idx, (st_s, et_s, hrs, w, team, cli, desc) in enumerate(rows, 1):
        data.append({
            "msg_hash": f"hash_{idx}",
            "worker_name": w,
            "worker_team": team,
            "worker_title": "수석",
            "client_name": cli,
            "start_time": st_s,
            "end_time": et_s,
            "actual_hours": hrs,
            "estimated_hours": hrs,
            "task_description": desc,
            "is_night_work": False,
            "is_weekend_work": False,
            "log_type": "작업",
            "status": "COMPLETED",
        })
    return pd.DataFrame(data)


DUMMY_BRIEFING = {
    "source": "✨ Gemini AI 심층 분석",
    "overview": "테스트 요약",
    "risks": "테스트 리스크",
    "recommendations": "테스트 제안",
}


class TestEmailAutoSchedule(unittest.TestCase):
    def test_get_active_recipient_emails_no_import_error(self):
        """EmailScheduleService 수신자 조회 시 time_utils import 오류 없이 기본 수신자가 반환되는지 검증"""
        emails = EmailScheduleService.get_active_recipient_emails()
        self.assertTrue(isinstance(emails, list))
        self.assertGreaterEqual(len(emails), 1)
        self.assertIn("ymmoon@sangsanginworld.co.kr", [e.lower() for e in emails])

    def test_weekly_auto_dispatch_idempotency_guard(self):
        """금주 월요일 00:00 이후 AUTO_WEEKLY 성공 이력 유무에 따른 중복 발송 방지 가드 검증"""
        now_kst = get_current_kst_time()
        this_monday_noon = (now_kst - timedelta(days=now_kst.weekday())).replace(hour=8, minute=5, second=0)
        prev_week_dt = this_monday_noon - timedelta(days=7)

        with patch.object(
            EmailDispatchService,
            "get_recent_dispatches",
            return_value=[
                {
                    "dispatch_type": "AUTO_WEEKLY",
                    "selected_team": "기술 1팀",
                    "status": "SUCCESS",
                    "created_at": this_monday_noon.strftime("%Y-%m-%d %H:%M:%S"),
                }
            ],
        ):
            self.assertTrue(EmailDispatchService.has_weekly_auto_dispatched_this_week("기술 1팀"))
            self.assertFalse(EmailDispatchService.has_weekly_auto_dispatched_this_week("기술 2팀"))

        with patch.object(
            EmailDispatchService,
            "get_recent_dispatches",
            return_value=[
                {
                    "dispatch_type": "AUTO_WEEKLY",
                    "selected_team": "기술 1팀",
                    "status": "SUCCESS",
                    "created_at": prev_week_dt.strftime("%Y-%m-%d %H:%M:%S"),
                }
            ],
        ):
            self.assertFalse(EmailDispatchService.has_weekly_auto_dispatched_this_week("기술 1팀"))

    def test_monthly_auto_dispatch_idempotency_guard(self):
        """전월 대상 AUTO_MONTHLY 성공 이력 유무에 따른 중복 발송 방지 가드 검증"""
        with patch.object(
            MonthlyWorklogService,
            "get_recent_dispatches",
            return_value=[
                {
                    "team_name": "기술 1팀",
                    "target_month": "2026-09",
                    "dispatch_type": "AUTO_MONTHLY",
                    "status": "SUCCESS",
                }
            ],
        ):
            self.assertTrue(MonthlyWorklogService.has_monthly_auto_dispatched("기술 1팀", "2026-09"))
            self.assertFalse(MonthlyWorklogService.has_monthly_auto_dispatched("기술 1팀", "2026-10"))

    def test_weekly_report_scopes_matrix_to_target_month_mid_month(self):
        """월중 월요일(2026-11-30) AUTO_WEEKLY 발송 시 2026-11 1~5주차만 포함되고 타 월·금주·미래 주차가 제외되는지 검증"""
        mock_df = _build_multi_month_work_logs()
        fake_now = datetime(2026, 11, 30, 8, 0, 0, tzinfo=KST)

        with patch.object(db_manager, "fetch_all_work_logs", return_value=mock_df), \
             patch.object(ScheduleSyncService, "combine_all_work_logs", side_effect=lambda d: d), \
             patch("src.services.email_report_service.get_current_kst_time", return_value=fake_now), \
             patch.object(AIBriefingService, "generate_briefing", return_value=DUMMY_BRIEFING):
            subject, html_content, excel_bytes = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                dispatch_type="AUTO_WEEKLY",
                team_mappings_override={"홍길동": "기술 1팀"},
            )

        self.assertIn("2026-11 5주차", subject)
        # 본문 주차별 비교표에는 2026-11 1~5주차만 포함
        for wk in ["2026-11 1주차", "2026-11 2주차", "2026-11 3주차", "2026-11 4주차", "2026-11 5주차"]:
            self.assertIn(wk, html_content)
        for excluded in ["2026-09", "2026-10", "2026-11 6주차", "2026-12"]:
            self.assertNotIn(excluded, html_content)

        # 첨부 엑셀 주차별_집계 시트 검증
        xl = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertIn("주차별_집계", xl.sheet_names)
        wk_df = xl.parse("주차별_집계")
        self.assertEqual(len(wk_df), 5)
        self.assertTrue(all(str(w).startswith("2026-11") for w in wk_df["주차"]))
        self.assertFalse(any("6주차" in str(w) for w in wk_df["주차"]))

    def test_weekly_report_scopes_matrix_to_prev_month_on_month_start_monday(self):
        """월초 월요일(2026-11-02, 11/01 일요일 미근무) AUTO_WEEKLY 발송 시 대상 주차(2026-10 5주차)가 속한 2026-10 주차들만 포함되는지 검증"""
        mock_df = _build_multi_month_work_logs()
        mock_df = mock_df[~mock_df["start_time"].str.startswith("2026-11-01")].reset_index(drop=True)
        fake_now = datetime(2026, 11, 2, 8, 0, 0, tzinfo=KST)

        with patch.object(db_manager, "fetch_all_work_logs", return_value=mock_df), \
             patch.object(ScheduleSyncService, "combine_all_work_logs", side_effect=lambda d: d), \
             patch("src.services.email_report_service.get_current_kst_time", return_value=fake_now), \
             patch.object(AIBriefingService, "generate_briefing", return_value=DUMMY_BRIEFING):
            subject, html_content, excel_bytes = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                dispatch_type="AUTO_WEEKLY",
                team_mappings_override={"홍길동": "기술 1팀"},
            )

        self.assertIn("2026-10 5주차", subject)
        self.assertIn("2026-10 4주차", html_content)
        self.assertIn("2026-10 5주차", html_content)
        for excluded in ["2026-09", "2026-11", "2026-12"]:
            self.assertNotIn(excluded, html_content)

        xl = pd.ExcelFile(io.BytesIO(excel_bytes))
        wk_df = xl.parse("주차별_집계")
        self.assertEqual(len(wk_df), 2)
        self.assertTrue(all(str(w).startswith("2026-10") for w in wk_df["주차"]))

    def test_weekly_report_first_week_keeps_wow_and_hides_single_row_matrix(self):
        """월 1주차만 있는 월요일(2026-12-07) 발송 시 전주(11월 6주차) WoW 비교 유지 및 1행 비교표 생략 검증"""
        mock_df = _build_multi_month_work_logs()
        fake_now = datetime(2026, 12, 7, 8, 0, 0, tzinfo=KST)

        with patch.object(db_manager, "fetch_all_work_logs", return_value=mock_df), \
             patch.object(ScheduleSyncService, "combine_all_work_logs", side_effect=lambda d: d), \
             patch("src.services.email_report_service.get_current_kst_time", return_value=fake_now), \
             patch.object(AIBriefingService, "generate_briefing", return_value=DUMMY_BRIEFING):
            subject, html_content, excel_bytes = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                dispatch_type="AUTO_WEEKLY",
                team_mappings_override={"홍길동": "기술 1팀"},
            )

        self.assertIn("2026-12 1주차", subject)
        # 12월 1주차(9.0h) vs 직전 주 11월 6주차(6.0h) => +3.0 (+50.0% vs 전주) 정상 산출 확인
        self.assertIn("+50.0% vs 전주", html_content)
        # 1주차 단독이므로 주차별 비교표 및 엑셀 주차별_집계 시트 미생성
        self.assertNotIn("주차별 핵심 실적 종합 비교표", html_content)
        for excluded in ["2026-09", "2026-10", "2026-11"]:
            self.assertNotIn(excluded, html_content)

        xl = pd.ExcelFile(io.BytesIO(excel_bytes))
        self.assertNotIn("주차별_집계", xl.sheet_names)

    def test_monthly_report_scopes_to_previous_month_only(self):
        """AUTO_MONTHLY 발송(2026-12-01) 시 전월(2026-11) 주차들만 집계되고 타 월이 제외되는지 검증"""
        mock_df = _build_multi_month_work_logs()
        fake_now = datetime(2026, 12, 1, 8, 0, 0, tzinfo=KST)

        with patch.object(db_manager, "fetch_all_work_logs", return_value=mock_df), \
             patch.object(ScheduleSyncService, "combine_all_work_logs", side_effect=lambda d: d), \
             patch("src.services.email_report_service.get_current_kst_time", return_value=fake_now), \
             patch.object(AIBriefingService, "generate_briefing", return_value=DUMMY_BRIEFING):
            subject, html_content, excel_bytes = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                dispatch_type="AUTO_MONTHLY",
                team_mappings_override={"홍길동": "기술 1팀"},
            )

        self.assertIn("2026-11 월간 전체", subject)
        for excluded in ["2026-09", "2026-10", "2026-12"]:
            self.assertNotIn(excluded, html_content)

        xl = pd.ExcelFile(io.BytesIO(excel_bytes))
        wk_df = xl.parse("주차별_집계")
        self.assertEqual(len(wk_df), 6)
        self.assertTrue(all(str(w).startswith("2026-11") for w in wk_df["주차"]))

    def test_weekly_report_combines_outlook_schedules_such_as_imbank(self):
        """주간 자동 발송(AUTO_WEEKLY) 시 카카오톡 로그 외 아웃룩 연동 일정(IM뱅크 등)이 정상 결합 집계되는지 검증"""
        kakao_only_df = pd.DataFrame([
            {
                "msg_hash": "k_1",
                "worker_name": "홍길동",
                "worker_team": "기술 1팀",
                "worker_title": "수석",
                "client_name": "딜로이트",
                "start_time": "2026-11-25 09:00:00",
                "end_time": "2026-11-25 18:00:00",
                "actual_hours": 9.0,
                "estimated_hours": 9.0,
                "task_description": "AP 대개체 작업",
                "is_night_work": False,
                "is_weekend_work": False,
                "log_type": "작업",
                "status": "COMPLETED",
            }
        ])
        outlook_added_df = pd.concat([
            kakao_only_df,
            pd.DataFrame([
                {
                    "msg_hash": "outlook_im_1",
                    "worker_name": "김경현",
                    "worker_team": "기술 1팀",
                    "worker_title": "수석",
                    "client_name": "IM뱅크",
                    "start_time": "2026-11-25 09:00:00",
                    "end_time": "2026-11-25 18:00:00",
                    "actual_hours": 18.0,
                    "estimated_hours": 18.0,
                    "task_description": "전용통신망 회선공급 업무",
                    "is_night_work": False,
                    "is_weekend_work": False,
                    "log_type": "작업",
                    "status": "COMPLETED",
                    "is_outlook": True,
                }
            ]),
        ], ignore_index=True)

        fake_now = datetime(2026, 11, 30, 8, 0, 0, tzinfo=KST)
        with patch.object(db_manager, "fetch_all_work_logs", return_value=kakao_only_df), \
             patch.object(ScheduleSyncService, "combine_all_work_logs", return_value=outlook_added_df) as mock_combine, \
             patch("src.services.email_report_service.get_current_kst_time", return_value=fake_now), \
             patch.object(AIBriefingService, "generate_briefing", return_value=DUMMY_BRIEFING):
            subject, html_content, excel_bytes = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                dispatch_type="AUTO_WEEKLY",
                team_mappings_override={"홍길동": "기술 1팀", "김경현": "기술 1팀"},
            )

        mock_combine.assert_called_once()
        self.assertIn("IM뱅크", html_content)
        self.assertIn("27.0h", html_content)
        xl = pd.ExcelFile(io.BytesIO(excel_bytes))
        c_df = xl.parse("고객사별_집계")
        self.assertEqual(c_df.iloc[0]["고객사명"], "IM뱅크")
        self.assertEqual(float(c_df.iloc[0]["총 투입공수(h)"]), 18.0)


if __name__ == "__main__":
    unittest.main()
