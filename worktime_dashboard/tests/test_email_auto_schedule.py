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
        """안 A 검증: 월 경계 월요일(2026-12-07) 발송 시 11/30(6h)+12/03(9h)=15h 월~일 7일 통합 vs 전주(9h) +66.7% WoW 비교"""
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

        self.assertIn("2026-12 1주차 (11/30~12/06) (월~일 7일)", subject)
        self.assertIn("15.0h", html_content)  # 11/30(6h) + 12/03(9h) 통합
        # 11/30~12/06(15.0h) vs 직전 주 11/23~11/29(9.0h) => +6.0 (+66.7% vs 전주) 정상 산출 확인
        self.assertIn("+66.7% vs 전주", html_content)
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

    def test_all_src_modules_have_valid_typing_imports_for_py311(self):
        """GitHub Actions(Python 3.11)에서 typing 미임포트로 NameError 크래시가 발생하지 않도록 src 전수 AST 검증"""
        import ast
        from pathlib import Path

        typing_names = {"Any", "Dict", "List", "Optional", "Tuple", "Union", "Set", "Callable", "Sequence", "Iterable"}
        src_root = Path(__file__).resolve().parent.parent / "src"
        violations = []

        for pyf in sorted(src_root.rglob("*.py")):
            tree = ast.parse(pyf.read_text(encoding="utf-8", errors="ignore"))
            has_future = any(
                isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
                for n in ast.walk(tree)
            )
            if has_future:
                continue
            imported = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        imported.add(a.asname or a.name)
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        imported.add(a.asname or a.name)
                elif isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    imported.add(n.name)
            missing = set()
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ann_nodes = [a.annotation for a in n.args.args + n.args.kwonlyargs if a.annotation]
                    if n.returns:
                        ann_nodes.append(n.returns)
                    for an in ann_nodes:
                        for sub in ast.walk(an):
                            if isinstance(sub, ast.Name) and sub.id in typing_names and sub.id not in imported:
                                missing.add(sub.id)
            if missing:
                violations.append(f"{pyf.relative_to(src_root)}: {sorted(missing)}")

        self.assertEqual(violations, [], f"Python 3.11 typing 미임포트 감지: {violations}")

    def test_collector_backup_email_window_defers_to_github_actions(self):
        """월요일 08:10에는 GitHub Actions 우선 발송을 위해 수집기 PC가 건너뛰고, 09:35 미발송 시에만 백업 발송"""
        from src.collector import kakao_auto_collector as kac
        from src.services.email_sender import EmailSender

        kac._last_weekly_email_check_date = ""
        mon_0810 = datetime(2026, 12, 7, 8, 10, 0, tzinfo=KST)
        mon_0935 = datetime(2026, 12, 7, 9, 35, 0, tzinfo=KST)

        with patch.object(kac, "get_current_kst_time", return_value=mon_0810), \
             patch.object(EmailDispatchService, "has_weekly_auto_dispatched_this_week", return_value=False), \
             patch.object(EmailSender, "send_weekly_report", return_value=(True, "ok")) as mock_send:
            kac.check_and_run_scheduled_emails()
            mock_send.assert_not_called()

        with patch.object(kac, "get_current_kst_time", return_value=mon_0935), \
             patch.object(EmailDispatchService, "has_weekly_auto_dispatched_this_week", return_value=False), \
             patch.object(EmailScheduleService, "get_active_recipient_emails", return_value=["test@example.com"]), \
             patch.object(EmailSender, "send_weekly_report", return_value=(True, "ok")) as mock_send:
            kac.check_and_run_scheduled_emails()
            mock_send.assert_called_once()

    def test_weekly_report_auto_unlocks_before_sync_and_relocks_after(self):
        """COST_VAULT_MASTER_PASSWORD 설정 시 combine_all_work_logs 이전에 금고를 풀고 완료 후 즉시 재잠금"""
        from cryptography.fernet import Fernet
        import os
        from src.services.cost_vault_service import CostVaultService, VERIFIER_PLAINTEXT

        CostVaultService.lock()
        CostVaultService.clear_meta_cache()
        CostVaultService._last_auto_unlock_failed_fp = None

        master_pw = "vault_auto_test_pw!"
        salt = b"0123456789abcdef"
        key = CostVaultService.derive_key(master_pw, salt)
        cipher = Fernet(key)
        meta = {
            "salt_hex": salt.hex(),
            "verifier_cipher": f"ENC:{cipher.encrypt(VERIFIER_PLAINTEXT.encode()).decode()}",
        }

        raw_df = pd.DataFrame([
            {
                "msg_hash": "H_AUTO_VAULT",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_title": "수석",
                "worker_team": "기술 1팀",
                "client_name": "IM뱅크",
                "task_description": "점검 작업",
                "start_time": "2026-12-01 09:00",
                "end_time": "2026-12-01 11:00",
                "actual_minutes": 120,
                "estimated_minutes": 120,
                "actual_hours": 2.0,
                "estimated_hours": 2.0,
                "total_hours": 2.0,
                "status": "COMPLETED",
                "is_night_work": False,
                "is_weekend_work": False,
            }
        ])

        unlock_state_during_combine = []

        def fake_combine(df_in):
            # combine_all_work_logs 진입 시점에는 이미 금고가 열려 있어야 함
            unlock_state_during_combine.append(CostVaultService.is_unlocked())
            out = df_in.copy()
            # 금고 해제 시 보정 시간 5.0h가 반영되었다고 가정
            if CostVaultService.is_unlocked():
                out["actual_hours"] = 5.0
                out["actual_minutes"] = 300
                out["is_time_adjusted"] = True
            return out

        with patch.object(CostVaultService, "get_vault_meta", return_value=meta), \
             patch.dict(os.environ, {"COST_VAULT_MASTER_PASSWORD": master_pw}, clear=False), \
             patch.object(db_manager, "fetch_all_work_logs", return_value=raw_df), \
             patch("src.services.schedule_sync_service.ScheduleSyncService.combine_all_work_logs", side_effect=fake_combine), \
             patch.object(db_manager, "get_hourly_rates", return_value={"수석": 80000}), \
             patch("src.services.team_service.TeamService.get_team_mappings", return_value={"김형일": "기술 1팀"}), \
             patch("src.services.team_service.TeamService.get_all_teams", return_value=["기술 1팀"]):
            res = EmailReportService.generate_weekly_report(
                selected_team="기술 1팀",
                include_cost_estimation=True,
                return_cost_excel=True,
                dispatch_type="AUTO_WEEKLY",
            )

        self.assertEqual(unlock_state_during_combine, [True])
        _, html_body, _, cost_excel_bytes = res
        self.assertIn("400,000", html_body)  # 5.0h * 80,000원 = 400,000원 정상 복호화 반영
        self.assertNotIn("비용산정 보안 금고가 잠겨 있어", html_body)
        self.assertTrue(bool(cost_excel_bytes))
        # 발송 생성 완료 직후에는 메모리 내 키가 즉시 소멸(재잠금)되어야 함
        self.assertFalse(CostVaultService.is_unlocked())

    def test_auto_unlock_scope_masks_when_missing_secret_and_guards_bad_password(self):
        """시크릿 미설정 시 잠금 유지 및 잘못된 env 비밀번호 반복 재시도 차단 검증"""
        from cryptography.fernet import Fernet
        import os
        from src.services.cost_vault_service import CostVaultService, VERIFIER_PLAINTEXT

        CostVaultService.lock()
        CostVaultService.clear_meta_cache()
        CostVaultService._last_auto_unlock_failed_fp = None
        CostVaultService._set_lockout_state(0, 0.0)

        salt = b"0123456789abcdef"
        cipher = Fernet(CostVaultService.derive_key("real_secret_pw", salt))
        meta = {
            "salt_hex": salt.hex(),
            "verifier_cipher": f"ENC:{cipher.encrypt(VERIFIER_PLAINTEXT.encode()).decode()}",
        }

        with patch.object(CostVaultService, "get_vault_meta", return_value=meta):
            with patch.dict(os.environ, {"COST_VAULT_MASTER_PASSWORD": ""}, clear=False):
                with CostVaultService.auto_unlock_scope() as opened:
                    self.assertFalse(opened)
                    self.assertFalse(CostVaultService.is_unlocked())

            with patch.dict(os.environ, {"COST_VAULT_MASTER_PASSWORD": "wrong_pw"}, clear=False), \
                 patch.object(CostVaultService, "_verify_and_build_cipher", wraps=CostVaultService._verify_and_build_cipher) as spy_verify:
                with CostVaultService.auto_unlock_scope() as o1:
                    self.assertFalse(o1)
                with CostVaultService.auto_unlock_scope() as o2:
                    self.assertFalse(o2)
                # 동일 잘못된 비번으로는 1회만 시도하고 두 번째는 가드로 스킵
                self.assertEqual(spy_verify.call_count, 1)

            # 대화형 세션이 3분 잠금 중이더라도 올바른 env 비번은 영향을 받지 않아야 함
            CostVaultService._last_auto_unlock_failed_fp = None
            CostVaultService._set_lockout_state(5, 9999999999.0)
            with patch.dict(os.environ, {"COST_VAULT_MASTER_PASSWORD": "real_secret_pw"}, clear=False):
                with CostVaultService.auto_unlock_scope() as opened:
                    self.assertTrue(opened)
                    self.assertTrue(CostVaultService.is_unlocked())
                self.assertFalse(CostVaultService.is_unlocked())

        CostVaultService._last_auto_unlock_failed_fp = None
        CostVaultService._set_lockout_state(0, 0.0)

    def test_auto_weekly_uses_mon_sun_7days_while_monthly_uses_calendar_month(self):
        """안 A 검증: AUTO_WEEKLY는 11/30~12/06 7일 전체를, AUTO_MONTHLY는 12/01~12/31 달력 기준만 집계"""
        from datetime import datetime, timezone, timedelta
        from src.services.email_report_service import EmailReportService

        kst = timezone(timedelta(hours=9))
        mock_now_weekly = datetime(2026, 12, 7, 8, 0, 0, tzinfo=kst)
        mock_now_monthly = datetime(2027, 1, 1, 8, 0, 0, tzinfo=kst)  # 전월(2026-12) 결산 검증용

        raw_df = pd.DataFrame([
            {
                "msg_hash": "H_NOV30",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_title": "수석",
                "worker_team": "기술 1팀",
                "client_name": "IM뱅크",
                "task_description": "11월말 작업",
                "start_time": "2026-11-30 09:00",
                "end_time": "2026-11-30 19:00",
                "actual_minutes": 600,
                "estimated_minutes": 600,
                "actual_hours": 10.0,
                "estimated_hours": 10.0,
                "total_hours": 10.0,
                "status": "COMPLETED",
                "is_night_work": False,
                "is_weekend_work": False,
            },
            {
                "msg_hash": "H_DEC02",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_title": "수석",
                "worker_team": "기술 1팀",
                "client_name": "IM뱅크",
                "task_description": "12월 1주 작업",
                "start_time": "2026-12-02 09:00",
                "end_time": "2026-12-06 15:00",
                "actual_minutes": 2640,
                "estimated_minutes": 2640,
                "actual_hours": 44.0,
                "estimated_hours": 44.0,
                "total_hours": 44.0,
                "status": "COMPLETED",
                "is_night_work": False,
                "is_weekend_work": True,
            },
            {
                "msg_hash": "H_DEC08",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_title": "수석",
                "worker_team": "기술 1팀",
                "client_name": "IM뱅크",
                "task_description": "12월 2주 작업",
                "start_time": "2026-12-08 09:00",
                "end_time": "2026-12-08 19:00",
                "actual_minutes": 1800,
                "estimated_minutes": 1800,
                "actual_hours": 30.0,
                "estimated_hours": 30.0,
                "total_hours": 30.0,
                "status": "COMPLETED",
                "is_night_work": False,
                "is_weekend_work": False,
            },
        ])

        with patch.object(db_manager, "fetch_all_work_logs", return_value=raw_df), \
             patch("src.services.schedule_sync_service.ScheduleSyncService.combine_all_work_logs", side_effect=lambda d: d.copy()), \
             patch("src.services.team_service.TeamService.get_team_mappings", return_value={"김형일": "기술 1팀"}), \
             patch("src.services.team_service.TeamService.get_all_teams", return_value=["기술 1팀"]):
            with patch("src.services.email_report_service.get_current_kst_time", return_value=mock_now_weekly):
                subj_w, html_w, _ = EmailReportService.generate_weekly_report(
                    selected_team="기술 1팀",
                    dispatch_type="AUTO_WEEKLY",
                )
            with patch("src.services.email_report_service.get_current_kst_time", return_value=mock_now_monthly):
                subj_m, html_m, _ = EmailReportService.generate_weekly_report(
                    selected_team="기술 1팀",
                    dispatch_type="AUTO_MONTHLY",
                )

        self.assertIn("2026-12 1주차 (11/30~12/06) (월~일 7일)", subj_w)
        self.assertIn("54.0h", html_w)  # 11/30(10h) + 12/02~06(44h) = 54.0h
        self.assertIn("2026-12 월간 전체", subj_m)
        self.assertIn("74.0h", html_m)  # 순수 12월(44h + 30h) = 74.0h (11/30 제외)

    def test_worker_view_overwork_uses_mon_sun_7day_preserving_monthly_scope(self):
        """안 A 검증: worker_view 과중업무 판정은 월~일 7일(11/30 포함 54h)로 52h 초과 탐지 및 기존 키 호환"""
        from src.dashboard.views.worker_view import evaluate_worker_overwork_statuses

        df_raw = pd.DataFrame([
            {
                "msg_hash": "W_NOV30",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_team": "기술 1팀",
                "start_time": "2026-11-30 09:00",
                "actual_hours": 10.0,
                "status": "COMPLETED",
                "week_label": "2026-11 6주차 (11/30~11/30)",
            },
            {
                "msg_hash": "W_DEC02",
                "log_type": "작업",
                "worker_name": "김형일",
                "worker_team": "기술 1팀",
                "start_time": "2026-12-02 09:00",
                "actual_hours": 44.0,
                "status": "COMPLETED",
                "week_label": "2026-12 1주차 (12/01~12/06)",
            },
        ])
        mat_df = df_raw[df_raw["start_time"].str.startswith("2026-12")].copy()

        res = evaluate_worker_overwork_statuses(mat_df, df_raw=df_raw, all_rewards={})
        self.assertIn("🚨", res["status_by_worker"]["김형일"])
        self.assertIn("54.0h", res["status_by_worker"]["김형일"])
        self.assertEqual(res["cell_hours"][("김형일", "2026-12 1주차 (12/01~12/06)")], 54.0)

        # 기존 월분할 라벨로 보상휴가가 저장된 경우도 정상 보상완료(✅) 호환
        res_rew = evaluate_worker_overwork_statuses(
            mat_df,
            df_raw=df_raw,
            all_rewards={("김형일", "2026-12 1주차 (12/01~12/06)"): {"leave_hours": 8.0}},
        )
        self.assertTrue(res_rew["status_by_worker"]["김형일"].startswith("✅"))
        self.assertTrue(res_rew["cell_rewarded"][("김형일", "2026-12 1주차 (12/01~12/06)")])


if __name__ == "__main__":
    unittest.main()
