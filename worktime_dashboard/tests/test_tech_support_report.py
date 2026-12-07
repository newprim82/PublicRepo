import io
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pandas as pd

from src.config import config
from src.database.supabase_client import DatabaseManager
from src.services.tech_support_fee_service import parse_tech_support_excel
from src.services.tech_support_report_service import (
    build_team_author_groups,
    expand_selected_author_tokens,
    generate_author_achievement_excel,
    generate_authors_zip_bundle,
    generate_team_achievement_excel,
)


def _create_site_and_jeondam_workbook_bytes() -> bytes:
    """3번째 탭('사이트') + 4번째 탭('전담')이 모두 포함된 테스트 워크북 생성"""
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "재경팀"
    ws2 = wb.create_sheet("본부별요약")

    ws_site = wb.create_sheet("사이트")
    ws_site.cell(3, 18, "금액조정 기술지원료")
    site_hdr = [
        None, "NO.", "PJ CODE", "사이트명", "사업본부\n구분", "영업\n담당자",
        "작성\n부서명", "작성자명", "직급", "등급", "단가", "지원유형", "작업명",
        "작업일", "지원공수", "작업 건", "합계", "지원공수", "작업 건", "합계2", "비고",
    ]
    for ci, txt in enumerate(site_hdr[1:], start=2):
        ws_site.cell(4, ci, txt)

    ws_site_row = [
        "#100-1", "2026-TN-001", "테스트고객사", "사업1본부1팀", "곽담당",
        "기술본부", "홍길동", "수석", "S/E-B", 80000, "신규설치",
        "스위치 증설", datetime(2026, 1, 15), 4, 1, 320000, 4, 1, 320000, None,
    ]
    for ci, val in enumerate(ws_site_row, start=2):
        ws_site.cell(5, ci, val)
    ws_site.cell(6, 2, "총합계")
    ws_site.cell(6, 18, 4)
    ws_site.cell(6, 19, 1)
    ws_site.cell(6, 20, 320000)

    ws_jd = wb.create_sheet("전담")
    ws_jd.cell(5, 2, "사이트")
    ws_jd.cell(5, 17, "전담지원\n할증요율(c)")
    ws_jd.cell(5, 18, "기술지원료\n(a)*(b)*(c) ")
    ws_jd.cell(5, 19, "지원날짜")
    ws_jd.cell(5, 20, "비고")
    sub_hdr = [
        None, None, "사업본부", "사업본부 팀", "이름", "팀", "이름",
        "직급", "등급", "지원내용", "시작일", "종료일", "단위", "지원(a)",
        "M/M\nor M/D", "단가(b)",
    ]
    for ci, txt in enumerate(sub_hdr[1:], start=2):
        if txt is not None:
            ws_jd.cell(6, ci, txt)

    # 공통 행 1건 + 개인 행 1건 + 요약행 + 합계행
    common_row = [
        "상상인그룹", "경영기획부", "경영기획부", "공통", None, None, None, None,
        "본사 유지보수", datetime(2026, 1, 1), datetime(2026, 1, 31),
        None, None, None, None, None, 300000, "M/M(1/1~1/31)", None,
    ]
    for ci, val in enumerate(common_row, start=2):
        ws_jd.cell(7, ci, val)

    personal_row = [
        "한화손해보험", "사업3본부", "사업3본부2팀", "황담당", "기술지원1팀", "홍길동",
        "수석", "S/E-B", "상주 대체근무", datetime(2026, 1, 17), datetime(2026, 1, 18),
        "일", 2, "M/D", 610000, 1.1, 1342000.0000000002, "1/17~18", "비고메모",
    ]
    for ci, val in enumerate(personal_row, start=2):
        ws_jd.cell(8, ci, val)

    ws_jd.cell(9, 2, "한화손해보험 요약")
    ws_jd.cell(9, 18, 1342000)
    ws_jd.cell(10, 2, "합계")
    ws_jd.cell(10, 18, 1642000)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_sample_db_df() -> pd.DataFrame:
    rows = []
    # 홍길동 (기술 1팀): 1~10월 사이트 + 9~10월 전담
    for m in range(1, 11):
        rows.append({
            "billing_ym": f"2026-{m:02d}",
            "fee_category": "사이트",
            "row_seq": m,
            "site_name": "AKIS",
            "sales_dept": "사업1본부1팀",
            "sales_rep": "곽담당",
            "author_dept": "기술본부",
            "author_name": "홍길동",
            "job_title": "수석",
            "grade": "S/E-B",
            "unit_price": 80000,
            "support_type": "점검",
            "task_name": f"{m}월 작업",
            "work_date": f"2026-{m:02d}-10",
            "end_date": "",
            "work_weekday": "화",
            "support_hours": 10.0,
            "task_count": 1,
            "support_unit": "",
            "total_amount": 800000,
            "rate_multiplier": None,
            "adj_support_hours": 10.0,
            "adj_task_count": 1,
            "adj_total_amount": 800000,
            "note": "",
        })
    rows.append({
        "billing_ym": "2026-09",
        "fee_category": "전담",
        "row_seq": 1,
        "site_name": "한화손해보험",
        "sales_dept": "사업3본부2팀",
        "sales_rep": "황담당",
        "author_dept": "기술지원1팀",
        "author_name": "홍길동",
        "job_title": "수석",
        "grade": "S/E-B",
        "unit_price": 610000,
        "support_type": "전담지원(M/D)",
        "task_name": "대체근무",
        "work_date": "2026-09-17",
        "end_date": "2026-09-18",
        "work_weekday": "목",
        "support_hours": 2.0,
        "task_count": 1,
        "support_unit": "일",
        "total_amount": 1220000,
        "rate_multiplier": 1.1,
        "adj_support_hours": 2.0,
        "adj_task_count": 1,
        "adj_total_amount": 1342000,
        "note": "지원날짜: 9/17~18",
    })
    # 이순신 (기술 1팀): 1~10월 사이트
    for m in range(1, 11):
        rows.append({
            "billing_ym": f"2026-{m:02d}",
            "fee_category": "사이트",
            "row_seq": m + 100,
            "site_name": "모아저축은행",
            "sales_dept": "사업1본부1팀",
            "sales_rep": "김담당",
            "author_dept": "기술본부",
            "author_name": "이순신",
            "job_title": "대리",
            "grade": "J/E",
            "unit_price": 50000,
            "support_type": "신규설치",
            "task_name": f"{m}월 지원",
            "work_date": f"2026-{m:02d}-15",
            "end_date": "",
            "work_weekday": "목",
            "support_hours": 5.0,
            "task_count": 1,
            "support_unit": "",
            "total_amount": 250000,
            "rate_multiplier": None,
            "adj_support_hours": 5.0,
            "adj_task_count": 1,
            "adj_total_amount": 250000,
            "note": "",
        })
    # 공통 전담 건 (개인/팀 집계에서 제외되어야 함)
    rows.append({
        "billing_ym": "2026-01",
        "fee_category": "전담",
        "row_seq": 99,
        "site_name": "상상인그룹",
        "sales_dept": "경영기획부",
        "sales_rep": "공통",
        "author_dept": "",
        "author_name": "공통",
        "job_title": "",
        "grade": "",
        "unit_price": 0,
        "support_type": "전담지원",
        "task_name": "공통유지보수",
        "work_date": "2026-01-01",
        "end_date": "2026-01-31",
        "work_weekday": "목",
        "support_hours": 0.0,
        "task_count": 1,
        "support_unit": "",
        "total_amount": 300000,
        "rate_multiplier": None,
        "adj_support_hours": 0.0,
        "adj_task_count": 1,
        "adj_total_amount": 300000,
        "note": "",
    })
    return pd.DataFrame(rows)


class TestTechSupportReport(unittest.TestCase):
    def test_parse_combined_site_and_jeondam_and_sqlite_save(self):
        raw_bytes = _create_site_and_jeondam_workbook_bytes()
        parsed = parse_tech_support_excel(raw_bytes, filename="26년_1월_기술지원료.xlsx", include_jeondam=True)
        recon = parsed["reconciliation"]

        self.assertEqual(recon["site_rows"], 1)
        self.assertEqual(recon["jeondam_rows"], 2)
        self.assertEqual(recon["parsed_adj_amount"], 320000)
        self.assertEqual(recon["jeondam_amount"], 1642000)
        self.assertEqual(recon["combined_amount"], 1962000)
        self.assertTrue(recon["is_matched"])
        self.assertTrue(recon["jeondam_matched"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = Path(tmpdir) / "test_combined.db"
            with patch.object(config, "LOCAL_DB_PATH", tmp_db), \
                 patch.object(config, "is_supabase_configured", return_value=False):
                dm = DatabaseManager()
                res = dm.replace_tech_support_fees_by_month("2026-01", parsed["records"])
                self.assertTrue(res["local_saved"])
                self.assertEqual(res["saved_count"], 3)

                df_all = dm.fetch_tech_support_fees(["2026-01"])
                self.assertEqual(len(df_all), 3)
                df_jd = dm.fetch_tech_support_fees(["2026-01"], fee_category="전담")
                self.assertEqual(len(df_jd), 2)
                self.assertEqual(int(df_jd["adj_total_amount"].sum()), 1642000)

    def test_author_annual_and_quarter_reports_with_formulas(self):
        df = _build_sample_db_df()
        team_map = {"홍길동": "기술 1팀", "이순신": "기술 1팀"}

        # 1) 연간(annual): 1~10월 실적 + 11~12월 예상 포함
        annual_bytes = generate_author_achievement_excel(
            df_all=df,
            author_name="홍길동",
            year=2026,
            period_key="annual",
            team_mappings=team_map,
            annual_b_target=120000000,
        )
        wb_ann = openpyxl.load_workbook(io.BytesIO(annual_bytes), data_only=False)
        self.assertEqual(wb_ann.sheetnames, ["업적요약", "전체내역"])
        ws_sum = wb_ann["업적요약"]
        self.assertEqual(ws_sum["B6"].value, 80000)
        self.assertEqual(ws_sum["C6"].value, 10)
        self.assertEqual(ws_sum["E6"].value, 120000000)
        self.assertIn('SUMIFS(전체내역!$W$5:$W$1000', str(ws_sum["C23"].value))
        self.assertEqual(ws_sum["B34"].value, "11월 (예상)")
        self.assertEqual(ws_sum["B35"].value, "12월 (예상)")
        self.assertEqual(ws_sum["B36"].value, "1~12월 연간 합계")

        ws_det = wb_ann["전체내역"]
        # 홍길동 10건(사이트) + 1건(전담) = 11건 -> 5..15행(9월 전담은 14행, 10월 사이트는 15행), 16행 배너, 17행부터 점선 수동입력
        self.assertEqual(ws_det.cell(5, 10).value, "홍길동")
        cats = [ws_det.cell(r, 2).value for r in range(5, 16)]
        self.assertEqual(cats.count("사이트"), 10)
        self.assertEqual(cats.count("전담"), 1)
        self.assertEqual(ws_det.cell(14, 2).value, "전담")
        self.assertIn("ROUND(V17*M17,0)", str(ws_det.cell(17, 23).value))

        # data_only=True 교차 검증: 뷰어/미리보기에서도 계산 결과값이 비어있지 않고 정확히 채워져 있어야 함
        wb_val = openpyxl.load_workbook(io.BytesIO(annual_bytes), data_only=True)
        ws_val = wb_val["업적요약"]
        # 1~10월 사이트 800,000 * 10 = 8,000,000원 + 9월 전담 1,342,000원 = 9,342,000원
        self.assertEqual(ws_val["C9"].value, 9342000)
        self.assertEqual(ws_val["C23"].value, 800000)
        self.assertEqual(ws_val["D31"].value, 1342000)
        self.assertEqual(ws_val["C33"].value, 8000000)
        self.assertEqual(ws_val["D33"].value, 1342000)
        self.assertEqual(ws_val["E33"].value, 9342000)
        self.assertEqual(ws_val["E34"].value, 934200)  # 월평균 예상
        self.assertIn("9,342,000원", str(ws_val["B48"].value))
        self.assertEqual(wb_val["전체내역"]["B3"].value, "11건")

        # 2) 분기(Q3 = 7~9월): 예상 매출 행 없이 확정 실적만 포함
        q3_bytes = generate_author_achievement_excel(
            df_all=df,
            author_name="홍길동",
            year=2026,
            period_key="Q3",
            team_mappings=team_map,
        )
        wb_q3 = openpyxl.load_workbook(io.BytesIO(q3_bytes), data_only=False)
        ws_q3 = wb_q3["업적요약"]
        self.assertIsNone(ws_q3["E6"].value)
        labels_q3 = [ws_q3.cell(r, 2).value for r in range(1, ws_q3.max_row + 1)]
        self.assertIn("7월", labels_q3)
        self.assertIn("8월", labels_q3)
        self.assertIn("9월", labels_q3)
        self.assertFalse(any("예상" in str(lb or "") for lb in labels_q3))

    def test_team_report_multi_sheets_and_zip_bundle(self):
        df = _build_sample_db_df()
        team_map = {"홍길동": "기술 1팀", "이순신": "기술 1팀"}

        # 반기(H2 = 7~12월) 팀 보고서 (옵션 3-B: 팀_업적요약 + 팀원별 시트 + 전체내역)
        team_bytes = generate_team_achievement_excel(
            df_all=df,
            team_name="기술 1팀",
            year=2026,
            period_key="H2",
            team_mappings=team_map,
        )
        wb_team = openpyxl.load_workbook(io.BytesIO(team_bytes), data_only=False)
        self.assertEqual(wb_team.sheetnames, ["팀_업적요약", "홍길동_요약", "이순신_요약", "전체내역"])

        ws_hong = wb_team["홍길동_요약"]
        self.assertIn('전체내역!$J$5:$J$1000,"홍길동"', str(ws_hong["C16"].value))
        ws_det = wb_team["전체내역"]
        authors_in_detail = {ws_det.cell(r, 10).value for r in range(5, 14)}
        self.assertEqual(authors_in_detail, {"홍길동", "이순신"})  # '공통'은 제외되어야 함

        # ZIP 일괄 번들 테스트
        zip_bytes = generate_authors_zip_bundle(
            df_all=df,
            author_names=["홍길동", "이순신"],
            year=2026,
            period_key="Q1",
            team_mappings=team_map,
        )
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 2)
            self.assertTrue(any("홍길동.xlsx" in n for n in names))
            self.assertTrue(any("이순신.xlsx" in n for n in names))

    def test_team_preset_expansion_and_dedup(self):
        df = _build_sample_db_df()
        team_map = {"홍길동": "기술 1팀", "이순신": "기술 1팀"}
        groups = build_team_author_groups(df, team_mappings=team_map, ordered_teams=["기술 1팀"])
        self.assertIn("🏢 [팀] 기술1팀 (2명)", groups)
        self.assertEqual(groups["🏢 [팀] 기술1팀 (2명)"], ["이순신", "홍길동"])

        # 팀 프리셋 + 중복 개별 작성자 혼합 시 중복 제거 전개 검증
        expanded, picked_teams = expand_selected_author_tokens(
            ["🏢 [팀] 기술1팀 (2명)", "홍길동"],
            groups,
        )
        self.assertEqual(expanded, ["이순신", "홍길동"])
        self.assertEqual(picked_teams, ["기술1팀"])

    def test_parse_internal_from_gago_and_priority_over_duplicate(self):
        # 1) '가공' 시트만 존재하는 월(1~8월 형태) 파싱
        wb = openpyxl.load_workbook(io.BytesIO(_create_site_and_jeondam_workbook_bytes()))
        ws_gago = wb.create_sheet("가공")
        gago_hdr = [
            "전담여부", "#", "사이트명", "ㅇ1.사이트명(수작업)", "ㅇ2.소속", "ㅇ3.영업담당",
            "영업담당", "T/F", "프로젝트코드", "9.업무구분 상세", "ㅇ4.수행부서", "ㅇ6.직급",
            "ㅇ5.수행자", "ㅇ7.등급", "ㅇ8.단가", "ㅇ11.수행일자", "ㅇ.10처리내역",
            "ㅇ12.지원시간", "검증", "검증2", "키워드", "키워드검사", "지원금액",
        ]
        ws_gago.append(gago_hdr)
        ws_gago.append([
            None, "#29401-1", "에스케이쉴더스(주)", "내부업무", "기술본부", "기술본부(내부업부)",
            "홍길동", False, "2026-TN-0030", "고객지원 교육", "기술지원1팀", "수석",
            "홍길동", "S/E-B", 80000, datetime(2026, 1, 10), "SK쉴더스 R&R 회신",
            "2.00", "2.00", "O", 0, "SK", 160000,
        ])
        ws_gago.append([
            None, "#29402-1", "홍길동", "내부업무", "기술본부", "기술본부(내부업부)",
            "이명노", False, "TNC004", "교육및세미나", "기술지원1팀", "수석",
            "홍길동", "S/E-B", 80000, datetime(2026, 1, 20), "익스트림 DCN 세미나",
            "3.50", "3.50", "O", 0, "익스트림", 0,  # 금액 0일 때 단가*시간 폴백 검증
        ])
        ws_gago.append([
            None, "#29999-1", "일반고객사", "일반고객사", "사업1본부1팀", "곽담당",
            "곽담당", False, "2026-TN-0001", "정기점검", "기술지원1팀", "수석",
            "홍길동", "S/E-B", 80000, datetime(2026, 1, 25), "정기점검 수행",
            "4.00", "4.00", "O", 0, "일반", 320000,
        ])

        buf1 = io.BytesIO()
        wb.save(buf1)
        parsed = parse_tech_support_excel(buf1.getvalue(), filename="26년_1월_기술지원료.xlsx")
        recon = parsed["reconciliation"]
        self.assertEqual(recon["site_rows"], 1)
        self.assertEqual(recon["jeondam_rows"], 2)
        self.assertEqual(recon["internal_rows"], 2)
        self.assertEqual(recon["internal_hours"], 5.5)
        self.assertEqual(recon["internal_amount"], 440000)
        self.assertEqual(recon["combined_amount"], 1962000)  # 재경팀 매출 검산(사이트+전담)에 내부업무 미포함
        self.assertTrue(all(r["fee_category"] == "내부업무" and r["site_name"] == "내부업무" for r in parsed["internal_records"]))
        self.assertIn("원사이트: 에스케이쉴더스(주)", parsed["internal_records"][0]["note"])
        self.assertIn("#29401-1", parsed["internal_records"][0]["note"])

        # 2) 별도 '내부업무' 시트 + '가공' 시트가 동시에 존재할 때 '내부업무' 시트 우선(중복 방지)
        ws_int = wb.create_sheet("내부업무")
        ws_int.append(["NO.", "사이트명", "작성부서명", "작성자명", "직급", "단가", "작업명", "작업일", "지원공수", "합계2"])
        ws_int.append(["1", "내부업무", "기술지원1팀", "이순신", "과장", 65000, "10월 사내 교육", datetime(2026, 10, 5), 2.0, 130000])
        buf2 = io.BytesIO()
        wb.save(buf2)
        parsed2 = parse_tech_support_excel(buf2.getvalue(), filename="26년_10월_기술지원료.xlsx")
        self.assertEqual(parsed2["internal_sheet_name"], "내부업무")
        self.assertEqual(parsed2["reconciliation"]["internal_rows"], 1)
        self.assertEqual(parsed2["internal_records"][0]["author_name"], "이순신")
        self.assertEqual(parsed2["internal_records"][0]["adj_total_amount"], 130000)

        # 3) 시트명 변형('가공(최종)') + 'ㅇ1.사이트명(수작업)'이 다르더라도 소속='기술본부' & 영업담당='기술본부(내부업부)' 보조 매칭
        wb3 = openpyxl.load_workbook(io.BytesIO(_create_site_and_jeondam_workbook_bytes()))
        ws_gago3 = wb3.create_sheet("가공(최종)")
        ws_gago3.append(gago_hdr)
        ws_gago3.append([
            None, "#30001-1", "김철수", "직접입력값", "기술본부", "기술본부(내부업부)",
            "박담당", False, "TNC004", "세미나", "기술지원1팀", "대리",
            "박영수", "J/E", 50000, datetime(2026, 3, 4), "보안 세미나 참석",
            "3.00", "3.00", "O", 0, "세미나", 150000,
        ])
        buf3 = io.BytesIO()
        wb3.save(buf3)
        parsed3 = parse_tech_support_excel(buf3.getvalue(), filename="26년_3월_기술지원료.xlsx")
        self.assertEqual(parsed3["internal_sheet_name"], "가공(최종)")
        self.assertEqual(parsed3["reconciliation"]["internal_rows"], 1)
        self.assertEqual(parsed3["internal_records"][0]["author_name"], "박영수")
        self.assertEqual(parsed3["internal_records"][0]["adj_total_amount"], 150000)

    def test_internal_work_report_caches_overachievement_and_task_descriptions(self):
        # 연 B기준 120,000,000 -> 월 초과달성 기준 F6 = 11,000,000
        # 홍길동 1월: 기본매출 10,600,000 (미만) + 내부업무 6h(480,000원) = 합산 11,080,000 -> 달성!
        df = pd.DataFrame([
            {
                "billing_ym": "2026-01", "fee_category": "사이트", "row_seq": 1,
                "site_name": "고객A", "sales_dept": "사업1", "sales_rep": "영업1",
                "author_dept": "기술지원1팀", "author_name": "홍길동", "job_title": "수석", "grade": "S/E-B",
                "unit_price": 80000, "support_type": "신규설치", "task_name": "네트워크 구축",
                "work_date": "2026-01-10", "end_date": "", "work_weekday": "토",
                "support_hours": 100.0, "task_count": 1, "support_unit": "", "total_amount": 10600000,
                "rate_multiplier": None, "adj_support_hours": 100.0, "adj_task_count": 1,
                "adj_total_amount": 10600000, "note": "",
            },
            {
                "billing_ym": "2026-01", "fee_category": "내부업무", "row_seq": 1,
                "site_name": "내부업무", "sales_dept": "기술본부", "sales_rep": "홍길동",
                "author_dept": "기술지원1팀", "author_name": "홍길동", "job_title": "수석", "grade": "S/E-B",
                "unit_price": 80000, "support_type": "고객지원 교육", "task_name": "경찰청 상부링 전환",
                "work_date": "2026-01-12", "end_date": "", "work_weekday": "월",
                "support_hours": 2.0, "task_count": 1, "support_unit": "", "total_amount": 160000,
                "rate_multiplier": None, "adj_support_hours": 2.0, "adj_task_count": 1,
                "adj_total_amount": 160000, "note": "[#29032-1]",
            },
            {
                "billing_ym": "2026-01", "fee_category": "내부업무", "row_seq": 2,
                "site_name": "내부업무", "sales_dept": "기술본부", "sales_rep": "홍길동",
                "author_dept": "기술지원1팀", "author_name": "홍길동", "job_title": "수석", "grade": "S/E-B",
                "unit_price": 80000, "support_type": "고객지원 교육", "task_name": "경찰청 상부링 전환",
                "work_date": "2026-01-13", "end_date": "", "work_weekday": "화",
                "support_hours": 3.0, "task_count": 1, "support_unit": "", "total_amount": 240000,
                "rate_multiplier": None, "adj_support_hours": 3.0, "adj_task_count": 1,
                "adj_total_amount": 240000, "note": "[#29033-1]",
            },
            {
                "billing_ym": "2026-01", "fee_category": "내부업무", "row_seq": 3,
                "site_name": "내부업무", "sales_dept": "기술본부", "sales_rep": "홍길동",
                "author_dept": "기술지원1팀", "author_name": "홍길동", "job_title": "수석", "grade": "S/E-B",
                "unit_price": 80000, "support_type": "세미나", "task_name": "익스트림 DCN 세미나",
                "work_date": "2026-01-15", "end_date": "", "work_weekday": "목",
                "support_hours": 1.0, "task_count": 1, "support_unit": "", "total_amount": 80000,
                "rate_multiplier": None, "adj_support_hours": 1.0, "adj_task_count": 1,
                "adj_total_amount": 80000, "note": "[#29326-1]",
            },
        ])

        team_map = {"홍길동": "기술지원1팀"}
        q1_bytes = generate_author_achievement_excel(
            df_all=df,
            author_name="홍길동",
            year=2026,
            period_key="Q1",
            team_mappings=team_map,
            annual_b_target=120000000,
        )
        wb_val = openpyxl.load_workbook(io.BytesIO(q1_bytes), data_only=True)
        ws = wb_val["업적요약"]
        # R10(내부업무 환산액), R11(합산 업적), R16(1월 행) 캐시값 검증
        self.assertEqual(ws["C10"].value, 480000)
        self.assertEqual(ws["C11"].value, 11080000)
        self.assertEqual(ws["F16"].value, 6.0)
        self.assertEqual(ws["G16"].value, 480000)
        self.assertEqual(ws["H16"].value, 11080000)
        self.assertEqual(ws["I16"].value, "달성")  # 내부업무 합산 기준 달성 캐시!
        # 첫번째 표 J열은 깔끔히 '-' 유지
        self.assertEqual(ws["J16"].value, "-")
        # 두번째 하단 [월별 상세 내역] 위치에 날짜별 내부업무 줄이 순서대로 들어가는지 확인
        b_col_texts = [str(ws.cell(r, 2).value or "") for r in range(1, ws.max_row + 1)]
        self.assertIn("  - 01/12 경찰청 상부링 전환 (2h)", b_col_texts)
        self.assertIn("  - 01/13 경찰청 상부링 전환 (3h)", b_col_texts)
        self.assertIn("  - 01/15 익스트림 DCN 세미나 (1h)", b_col_texts)
        # 마지막 평가 기준(=C21~23) 참조 행도 밀림 없이 정확히 유지되는지 확인
        self.assertTrue(any("10,600,000" in t or "11,080,000" in t for t in b_col_texts))

        ws_det = wb_val["전체내역"]
        self.assertIn("내부업무: 480,000원 (6시간)", str(ws_det["C3"].value or ""))


if __name__ == "__main__":
    unittest.main()
