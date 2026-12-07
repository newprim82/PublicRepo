import io
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pandas as pd

from src.config import config
from src.database.supabase_client import DatabaseManager
from src.services.tech_support_fee_service import (
    DISPLAY_COLUMN_SPECS,
    build_display_dataframe,
    build_export_filename,
    export_tech_support_excel,
    infer_billing_ym,
    parse_site_sheet_excel,
    parse_work_date_and_weekday,
)


def _create_sample_workbook_bytes() -> bytes:
    """실제 기술지원료 3번째 탭('사이트')과 동일한 2단 헤더 구조의 테스트 엑셀 생성"""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "재경팀"
    ws1["A1"] = "요약1"

    ws2 = wb.create_sheet("본부별요약")
    ws2["A1"] = "요약2"

    ws3 = wb.create_sheet("사이트")
    # 3행: 금액조정 기술지원료 병합 그룹 헤더 (R~U: 18~21열)
    ws3.cell(3, 18, "금액조정 기술지원료")

    # 4행: 실제 컬럼 헤더 (B=2열 NO. ~ U=21열 비고, V=22열 제외대상 본부)
    headers = [
        None, "NO.", "PJ CODE", "사이트명", "사업본부\n구분", "영업\n담당자",
        "작성\n부서명", "작성자명", "직급", "등급", "단가", "지원유형", "작업명",
        "작업일", "지원공수", "작업 건", "합계", "지원공수", "작업 건", "합계2", "비고", "본부",
    ]
    for col_idx, text in enumerate(headers[1:], start=2):
        ws3.cell(4, col_idx, text)

    # 5~6행: 18개 표시 컬럼 값이 완전히 동일하지만 NO.만 다른 별개 작업 2건
    identical_row = [
        "2026-TN-0001", "아이아이컴바인드", "사업2본부1팀", "김대현",
        "기술지원2팀", "문영민", "과장", "S/E-B", 65000, "점검",
        "정기 점검", datetime(2026, 1, 28), 2, 1, 100000, 2, 1, 100000, None, "사업2본부",
    ]
    ws3.cell(5, 2, "#29347-1")
    for offset, val in enumerate(identical_row, start=3):
        ws3.cell(5, offset, val)

    ws3.cell(6, 2, "#29348-1")
    for offset, val in enumerate(identical_row, start=3):
        ws3.cell(6, offset, val)

    # 7행: 주말 공수 조정 행 (2026-01-31 토요일)
    weekend_row = [
        "#29400-1", "2026-TN-0090", "AKIS", "사업1본부1팀", "곽준혁",
        "기술본부", "이건주", "대리", "J/E", 50000, "신규설치",
        "주말 증설작업", datetime(2026, 1, 31), 3, 1, 150000, 4.5, 1, 225000, "주말공수조정(*1.5배)", "사업1본부",
    ]
    for offset, val in enumerate(weekend_row, start=2):
        ws3.cell(7, offset, val)

    # 8행: 사이트별 중간 요약 소계 행 (필터링 제외 대상)
    ws3.cell(8, 4, "AKIS 요약")
    ws3.cell(8, 18, 4.5)
    ws3.cell(8, 19, 1)
    ws3.cell(8, 20, 225000)

    # 9행: 하단 총합계 행 (검산용 추출 후 적재 제외 대상)
    ws3.cell(9, 2, "총합계")
    ws3.cell(9, 18, 8.5)
    ws3.cell(9, 19, 3)
    ws3.cell(9, 20, 425000)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestTechSupportFee(unittest.TestCase):
    def test_parse_work_date_and_weekday(self):
        d1, w1 = parse_work_date_and_weekday(datetime(2026, 1, 28, 0, 0))
        self.assertEqual((d1, w1), ("2026-01-28", "수"))

        d2, w2 = parse_work_date_and_weekday("2026-01-31")
        self.assertEqual((d2, w2), ("2026-01-31", "토"))

        d3, w3 = parse_work_date_and_weekday("2026-02-01 00:00:00")
        self.assertEqual((d3, w3), ("2026-02-01", "일"))

    def test_infer_billing_ym_from_filename_and_records(self):
        self.assertEqual(
            infer_billing_ym("'26년_1월_기술본부-기술지원료_26026_v0.5_(재경팀_발송용).xlsx", []),
            "2026-01",
        )
        self.assertEqual(
            infer_billing_ym("tech_support_2026-02_final.xlsx", []),
            "2026-02",
        )
        self.assertEqual(
            infer_billing_ym("monthly_file.xlsx", [{"work_date": "2026-03-15"}]),
            "2026-03",
        )

    def test_parse_site_sheet_preserves_identical_rows_and_reconciles(self):
        raw_bytes = _create_sample_workbook_bytes()
        parsed = parse_site_sheet_excel(
            raw_bytes,
            filename="'26년_1월_기술본부-기술지원료_26026_v0.5.xlsx",
        )

        self.assertEqual(parsed["sheet_name"], "사이트")
        self.assertEqual(parsed["suggested_billing_ym"], "2026-01")
        self.assertEqual(parsed["skipped_summary_rows"], 1)

        records = parsed["records"]
        self.assertEqual(len(records), 3)
        self.assertEqual([r["row_seq"] for r in records], [1, 2, 3])
        self.assertEqual(records[0]["work_weekday"], "수")
        self.assertEqual(records[2]["work_weekday"], "토")
        self.assertEqual(records[2]["adj_support_hours"], 4.5)
        self.assertEqual(records[2]["adj_total_amount"], 225000)

        recon = parsed["reconciliation"]
        self.assertTrue(recon["is_matched"])
        self.assertEqual(recon["parsed_adj_hours"], 8.5)
        self.assertEqual(recon["parsed_adj_count"], 3)
        self.assertEqual(recon["parsed_adj_amount"], 425000)

        disp_df = build_display_dataframe(pd.DataFrame(records), include_billing_ym=False)
        self.assertEqual(list(disp_df.columns), [label for _, label in DISPLAY_COLUMN_SPECS])
        date_idx = list(disp_df.columns).index("작업일")
        self.assertEqual(list(disp_df.columns)[date_idx + 1], "요일")
        self.assertEqual(disp_df.iloc[2]["요일"], "토")

        xlsx_bytes = export_tech_support_excel(pd.DataFrame(records), title_label="2026-01")
        self.assertGreater(len(xlsx_bytes), 1000)

    def test_local_sqlite_replace_fetch_and_delete_month(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = Path(tmpdir) / "test_tsf.db"
            with patch.object(config, "LOCAL_DB_PATH", tmp_db), \
                 patch.object(config, "is_supabase_configured", return_value=False):
                dm = DatabaseManager()
                parsed = parse_site_sheet_excel(_create_sample_workbook_bytes(), filename="26년_1월.xlsx")

                res1 = dm.replace_tech_support_fees_by_month("2026-01", parsed["records"])
                self.assertTrue(res1["local_saved"])
                self.assertEqual(res1["saved_count"], 3)

                # 동일 월 재적재 시 3건이 누적 6건이 아니라 3건으로 깨끗하게 교체되어야 함
                res2 = dm.replace_tech_support_fees_by_month("2026-01", parsed["records"])
                self.assertEqual(res2["saved_count"], 3)

                df = dm.fetch_tech_support_fees(["2026-01"])
                self.assertEqual(len(df), 3)
                self.assertEqual(int(df["adj_total_amount"].sum()), 425000)
                self.assertEqual(list(df["work_weekday"]), ["수", "수", "토"])

                # 다른 월 추가 적재 후 다중 월 누적 조회
                feb_records = [dict(r, billing_ym="2026-02") for r in parsed["records"][:1]]
                dm.replace_tech_support_fees_by_month("2026-02", feb_records)
                df_all = dm.fetch_tech_support_fees()
                self.assertEqual(len(df_all), 4)

                self.assertTrue(dm.delete_tech_support_fees_by_month("2026-02"))
                df_after_del = dm.fetch_tech_support_fees()
                self.assertEqual(len(df_after_del), 3)

    def test_build_export_filename_with_authors(self):
        fname_no_author, _ = build_export_filename(["2026-10", "2026-09"], [])
        self.assertEqual(fname_no_author, "기술지원료_사이트내역_2026-10_2026-09.xlsx")

        fname_one_author, _ = build_export_filename(["2026-10", "2026-09"], ["이건주"])
        self.assertEqual(fname_one_author, "기술지원료_사이트내역_2026-10_2026-09_이건주.xlsx")

        fname_many_authors, _ = build_export_filename(["2026-01"], ["가", "나", "다", "라"])
        self.assertEqual(fname_many_authors, "기술지원료_사이트내역_2026-01_가_외3명.xlsx")


if __name__ == "__main__":
    unittest.main()
