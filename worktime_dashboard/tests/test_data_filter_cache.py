import sys
import unittest
import pandas as pd
from src.dashboard.app import get_cached_filtered_data, NON_DATA_PAGES, clear_all_web_caches

class TestDataFilterCache(unittest.TestCase):
    def setUp(self):
        self.sample_df = pd.DataFrame([
            {
                "worker_name": "홍길동",
                "worker_team": "기술 1팀",
                "worker_title": "대리",
                "client_name": "고객사A",
                "log_type": "정기점검",
                "month_str": "2026-10",
                "is_night_work": False,
                "is_weekend_work": False,
                "actual_hours": 3.0
            },
            {
                "worker_name": "이순신",
                "worker_team": "기술 2팀",
                "worker_title": "과장",
                "client_name": "고객사B",
                "log_type": "긴급장애",
                "month_str": "2026-10",
                "is_night_work": True,
                "is_weekend_work": False,
                "actual_hours": 4.5
            },
            {
                "worker_name": "강감찬",
                "worker_team": "기술 1팀",
                "worker_title": "사원",
                "client_name": "고객사A",
                "log_type": "기술지원",
                "month_str": "2026-09",
                "is_night_work": False,
                "is_weekend_work": True,
                "actual_hours": 2.0
            }
        ])

    def test_non_data_pages_definition(self):
        """비데이터 관리자 페이지 상수 확인"""
        self.assertIn("📅 법정 및 임시 공휴일 관리", NON_DATA_PAGES)
        self.assertIn("👥 시스템 관리자 계정 관리", NON_DATA_PAGES)
        self.assertIn("🔐 시스템 로그인", NON_DATA_PAGES)
        self.assertIn("⚙️ 팀원 소속 및 직급 관리 (팀 생성/배정)", NON_DATA_PAGES)

    def test_filter_all_teams(self):
        """전체 팀 조회 필터 검증"""
        df_final, df_base = get_cached_filtered_data(
            _df_raw=self.sample_df,
            selected_team="전체 팀",
            team_workers=("홍길동", "이순신", "강감찬"),
            selected_workers=("홍길동", "이순신", "강감찬"),
            selected_clients=("고객사A", "고객사B"),
            selected_types=("정기점검", "긴급장애", "기술지원"),
            title_mode="전체 직급",
            selected_titles=("사원", "대리", "과장", "수석"),
            night_only=False,
            weekend_only=False,
            selected_months=("2026-10", "2026-09"),
            title_mappings_tuple=()
        )
        self.assertEqual(len(df_final), 3)
        self.assertEqual(len(df_base), 3)

    def test_filter_single_team_and_month(self):
        """특정 팀 및 특정 월 슬라이싱 검증"""
        df_final, df_base = get_cached_filtered_data(
            _df_raw=self.sample_df,
            selected_team="기술 1팀",
            team_workers=("홍길동", "강감찬"),
            selected_workers=("홍길동", "강감찬"),
            selected_clients=("고객사A", "고객사B"),
            selected_types=("정기점검", "긴급장애", "기술지원"),
            title_mode="전체 직급",
            selected_titles=("사원", "대리", "과장", "수석"),
            night_only=False,
            weekend_only=False,
            selected_months=("2026-10",),
            title_mappings_tuple=()
        )
        self.assertEqual(len(df_final), 1)
        self.assertEqual(df_final.iloc[0]["worker_name"], "홍길동")
        self.assertEqual(len(df_base), 2)  # 홍길동 + 강감찬 (월 필터 전 베이스)

    def test_filter_night_only(self):
        """야간 전용 필터링 검증"""
        df_final, df_base = get_cached_filtered_data(
            _df_raw=self.sample_df,
            selected_team="전체 팀",
            team_workers=("홍길동", "이순신", "강감찬"),
            selected_workers=("홍길동", "이순신", "강감찬"),
            selected_clients=("고객사A", "고객사B"),
            selected_types=("정기점검", "긴급장애", "기술지원"),
            title_mode="전체 직급",
            selected_titles=("사원", "대리", "과장", "수석"),
            night_only=True,
            weekend_only=False,
            selected_months=("2026-10", "2026-09"),
            title_mappings_tuple=()
        )
        self.assertEqual(len(df_final), 1)
        self.assertEqual(df_final.iloc[0]["worker_name"], "이순신")

    def test_filter_empty_dataframe(self):
        """빈 데이터프레임 입력 시 안전 동작 검증"""
        empty_df = pd.DataFrame()
        df_final, df_base = get_cached_filtered_data(
            _df_raw=empty_df,
            selected_team="전체 팀",
            team_workers=(),
            selected_workers=(),
            selected_clients=(),
            selected_types=(),
            title_mode="전체 직급",
            selected_titles=(),
            night_only=False,
            weekend_only=False,
            selected_months=(),
            title_mappings_tuple=()
        )
        self.assertTrue(df_final.empty)
        self.assertTrue(df_base.empty)

    def test_clear_all_web_caches_preserves_collector_singleton(self):
        """캐시 초기화 시 백그라운드 수집기 싱글톤 모듈이 sys.modules에서 제거되지 않는지 검증"""
        import src.collector.kakao_auto_collector as kac_mod
        saved_modules = dict(sys.modules)
        try:
            clear_all_web_caches()
            self.assertIn("src.collector.kakao_auto_collector", sys.modules)
            self.assertIs(sys.modules["src.collector.kakao_auto_collector"], kac_mod)
        finally:
            sys.modules.update(saved_modules)

    def test_mon_sun_week_label_and_cross_month_overwork_aggregation(self):
        """월 경계 주간(11/30~12/06)이 월~일 7일 연속 단위로 정확히 합산되는지 검증"""
        from src.common.time_utils import get_mon_sun_week_label, build_mon_sun_overwork_df

        # 1. 월 경계 라벨 검증 (ISO-8601 목요일 귀속월)
        self.assertEqual(get_mon_sun_week_label("2026-11-30 09:00:00"), "2026-12 1주차 (11/30~12/06)")
        self.assertEqual(get_mon_sun_week_label("2026-12-04 09:00:00"), "2026-12 1주차 (11/30~12/06)")
        self.assertEqual(get_mon_sun_week_label("2026-10-26 09:00:00"), "2026-10 5주차 (10/26~11/01)")
        self.assertEqual(get_mon_sun_week_label("2026-11-01 10:00:00"), "2026-10 5주차 (10/26~11/01)")
        self.assertEqual(get_mon_sun_week_label("2026-12-07 09:00:00"), "2026-12 2주차 (12/07~12/13)")

        # 2. 12월만 필터된 df_filtered(36h) + 전체 df_full(11/30 9h 포함) => 45.0h 합산 검증
        df_full = pd.DataFrame([
            {"msg_hash": "m1", "worker_name": "김경현", "start_time": "2026-11-30 09:00:00", "actual_hours": 9.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-11 6주차 (11/30~11/30)"},
            {"msg_hash": "m2", "worker_name": "김경현", "start_time": "2026-12-01 09:00:00", "actual_hours": 9.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
            {"msg_hash": "m3", "worker_name": "김경현", "start_time": "2026-12-02 09:00:00", "actual_hours": 9.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
            {"msg_hash": "m4", "worker_name": "김경현", "start_time": "2026-12-03 09:00:00", "actual_hours": 9.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
            {"msg_hash": "m5", "worker_name": "김경현", "start_time": "2026-12-04 09:00:00", "actual_hours": 9.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
            # 타 팀원(필터 외) 및 미래 예정(SCHEDULED)은 제외되어야 함
            {"msg_hash": "m6", "worker_name": "타팀원", "start_time": "2026-12-01 09:00:00", "actual_hours": 60.0, "status": "COMPLETED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
            {"msg_hash": "m7", "worker_name": "김경현", "start_time": "2026-12-05 09:00:00", "actual_hours": 8.0, "status": "SCHEDULED", "log_type": "작업", "week_label": "2026-12 1주차 (12/01~12/06)"},
        ])
        df_dec_only = df_full[(df_full["worker_name"] == "김경현") & (df_full["start_time"].str.startswith("2026-12")) & (df_full["status"] == "COMPLETED")].copy()

        res = build_mon_sun_overwork_df(df_dec_only, df_full)
        self.assertEqual(len(res), 5)
        self.assertEqual(round(res["actual_hours"].sum(), 1), 45.0)
        self.assertTrue((res["week_label"] == "2026-12 1주차 (11/30~12/06)").all())
        self.assertIn("2026-11 6주차 (11/30~11/30)", set(res["orig_week_label"]))

if __name__ == "__main__":
    unittest.main()
