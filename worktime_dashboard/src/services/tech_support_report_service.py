import io
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd


DEFAULT_JOB_HOURLY_RATES: Dict[str, int] = {
    "수석": 80000,
    "과장": 65000,
    "대리": 50000,
    "사원": 35000,
}

PERIOD_LABELS: Dict[str, str] = {
    "annual": "연간",
    "H1": "상반기",
    "H2": "하반기",
    "Q1": "1분기",
    "Q2": "2분기",
    "Q3": "3분기",
    "Q4": "4분기",
}

PERIOD_MONTHS: Dict[str, List[int]] = {
    "annual": list(range(1, 13)),
    "H1": [1, 2, 3, 4, 5, 6],
    "H2": [7, 8, 9, 10, 11, 12],
    "Q1": [1, 2, 3],
    "Q2": [4, 5, 6],
    "Q3": [7, 8, 9],
    "Q4": [10, 11, 12],
}

DETAIL_HEADERS_24 = [
    "정산월", "구분", "원본시트", "NO.", "PJ CODE", "사이트명", "사업본부 구분",
    "영업담당자", "작성부서명", "작성자명", "직급", "등급", "단가", "지원유형",
    "작업명(지원내용)", "작업일(시작일)", "종료일(전담)", "원본공수(시간/량)",
    "건수/단위", "원본합계", "할증요율(전담)", "조정공수(시간)", "확정금액(합계2)",
    "비고/수정사항",
]


def normalize_team_key(team_name: str) -> str:
    """'기술 1팀', '기술지원1팀' 등 표기 차이를 비교용 정규 키로 변환"""
    return re.sub(r"[\s지원]+", "", str(team_name or "")).strip()


def resolve_worker_team(
    author_name: str,
    raw_dept: str,
    team_mappings: Optional[Dict[str, str]] = None,
) -> str:
    """팀원 소속 관리 매핑을 우선 적용해 작성자의 소속 팀명을 반환"""
    name = str(author_name or "").strip()
    if team_mappings and name in team_mappings:
        mapped = str(team_mappings[name] or "").strip()
        if mapped and mapped not in ("미지정", "미배정"):
            return mapped
    dept = str(raw_dept or "").strip()
    return dept or "미지정"


def resolve_worker_hourly_rate(
    df_worker: pd.DataFrame,
    job_title: str = "",
    hourly_rates: Optional[Dict[str, int]] = None,
) -> int:
    """작성자의 최신 '사이트' 단가 또는 직급 표준 단가 조회"""
    if df_worker is not None and not df_worker.empty and "unit_price" in df_worker.columns:
        sub = df_worker
        if "fee_category" in sub.columns:
            site_only = sub[sub["fee_category"] == "사이트"]
            if not site_only.empty:
                sub = site_only
        if "billing_ym" in sub.columns:
            sub = sub.sort_values(["billing_ym", "work_date"], ascending=[False, False])
        prices = pd.to_numeric(sub["unit_price"], errors="coerce").dropna()
        valid_prices = prices[prices > 0]
        if not valid_prices.empty:
            return int(round(float(valid_prices.iloc[0])))

    jt = str(job_title or "").strip()
    if hourly_rates and jt in hourly_rates and int(hourly_rates[jt]) > 0:
        return int(hourly_rates[jt])
    return int(DEFAULT_JOB_HOURLY_RATES.get(jt, 50000))


def _sanitize_sheet_title(title: str, existing_titles: set) -> str:
    """Excel 시트명 31자/금지문자 제한 및 중복 방지"""
    cleaned = re.sub(r"[\\/*?:\[\]]", "_", str(title or "Sheet")).strip() or "Sheet"
    candidate = cleaned[:31]
    seq = 2
    while candidate in existing_titles:
        suffix = f"_{seq}"
        candidate = f"{cleaned[:31 - len(suffix)]}{suffix}"
        seq += 1
    existing_titles.add(candidate)
    return candidate


def _prepare_report_dataframe(
    df_all: pd.DataFrame,
    year: int,
    period_key: str,
    team_mappings: Optional[Dict[str, str]] = None,
    author_name: Optional[str] = None,
    team_name: Optional[str] = None,
) -> Tuple[pd.DataFrame, List[int], int]:
    """
    지정 연도/기간 및 대상(작성자 또는 팀)에 해당하는 DB 데이터를 필터링하고
    (필터링된 DF, 기간 내 월 목록, 해당 연도 DB 실적 최대월 수) 반환.
    """
    months_in_period = PERIOD_MONTHS.get(period_key, list(range(1, 13)))
    if df_all is None or df_all.empty:
        return pd.DataFrame(), months_in_period, 0

    work = df_all.copy()
    work["billing_ym"] = work["billing_ym"].astype(str).str.strip()
    year_prefix = f"{int(year):04d}-"
    work_year = work[work["billing_ym"].str.startswith(year_prefix)].copy()
    if work_year.empty:
        return pd.DataFrame(), months_in_period, 0

    work_year["month_num"] = pd.to_numeric(
        work_year["billing_ym"].str.slice(5, 7), errors="coerce"
    ).fillna(0).astype(int)
    work_year = work_year[work_year["month_num"].between(1, 12)]

    # 전담 '공통' 및 '(비어 있음)' 비실명 행은 개인/팀 실적 요약에서 제외
    work_year["author_name"] = work_year["author_name"].fillna("").astype(str).str.strip()
    work_year = work_year[~work_year["author_name"].isin(["", "공통", "(비어 있음)", "nan", "None", "-"])]

    # 연도 기준 실제 DB 적재 완료 월 개수 (1~10월 적재 시 10)
    all_loaded_months_in_year = sorted(work_year["month_num"].unique().tolist())
    max_loaded_month = max(all_loaded_months_in_year) if all_loaded_months_in_year else 0

    work_year["resolved_team"] = work_year.apply(
        lambda r: resolve_worker_team(r.get("author_name", ""), r.get("author_dept", ""), team_mappings),
        axis=1,
    )

    df_period = work_year[work_year["month_num"].isin(months_in_period)].copy()
    if author_name:
        target_author = str(author_name).strip()
        df_period = df_period[df_period["author_name"] == target_author]
    elif team_name:
        target_key = normalize_team_key(team_name)
        df_period = df_period[
            df_period["resolved_team"].apply(normalize_team_key) == target_key
        ]

    if not df_period.empty:
        sort_cols = [c for c in ("month_num", "work_date", "fee_category", "row_seq") if c in df_period.columns]
        df_period = df_period.sort_values(sort_cols, ascending=True).reset_index(drop=True)

    return df_period, months_in_period, max_loaded_month


# ==============================================================================
# Excel 스타일 팔레트 (첨부 양식 100% 준수)
# ==============================================================================
_FONT_NAME = "맑은 고딕"
_SIDE_THIN = Side(style="thin", color="CBD5E1")
_SIDE_MED_NAVY = Side(style="medium", color="1F4E79")
_SIDE_DOTTED = Side(style="dotted", color="94A3B8")

_BORDER_CELL = Border(left=_SIDE_THIN, right=_SIDE_THIN, top=_SIDE_THIN, bottom=_SIDE_THIN)
_BORDER_INPUT = Border(
    left=Side(style="medium", color="D97706"),
    right=Side(style="medium", color="D97706"),
    top=Side(style="medium", color="D97706"),
    bottom=Side(style="medium", color="D97706"),
)
_BORDER_SUBTOTAL = Border(
    left=_SIDE_THIN, right=_SIDE_THIN,
    top=Side(style="thin", color="1F4E79"),
    bottom=Side(style="double", color="1F4E79"),
)
_BORDER_TOTAL = Border(
    left=_SIDE_THIN, right=_SIDE_THIN,
    top=_SIDE_MED_NAVY, bottom=_SIDE_MED_NAVY,
)
_BORDER_DOTTED = Border(left=_SIDE_DOTTED, right=_SIDE_DOTTED, top=_SIDE_DOTTED, bottom=_SIDE_DOTTED)

_FILL_NAVY = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
_FILL_SUBHEADER = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
_FILL_PARAM_HDR = PatternFill(start_color="E9EDF4", end_color="E9EDF4", fill_type="solid")
_FILL_SECTION = PatternFill(start_color="EDF2F8", end_color="EDF2F8", fill_type="solid")
_FILL_WHITE = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
_FILL_SUBTOTAL = PatternFill(start_color="F2F5F9", end_color="F2F5F9", fill_type="solid")
_FILL_FORECAST = PatternFill(start_color="FFF9E6", end_color="FFF9E6", fill_type="solid")
_FILL_INPUT = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
_FILL_MANUAL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

_FONT_TITLE = Font(name=_FONT_NAME, size=14, bold=True, color="FFFFFF")
_FONT_SUBTITLE = Font(name=_FONT_NAME, size=10, bold=False, color="1F3864")
_FONT_PARAM_HDR = Font(name=_FONT_NAME, size=9.5, bold=True, color="1F3864")
_FONT_SECTION = Font(name=_FONT_NAME, size=10.5, bold=True, color="1F4E79")
_FONT_TBL_HDR = Font(name=_FONT_NAME, size=10, bold=True, color="FFFFFF")
_FONT_BODY = Font(name=_FONT_NAME, size=10, bold=False, color="222222")
_FONT_BODY_BOLD = Font(name=_FONT_NAME, size=10, bold=True, color="1F3864")
_FONT_TOTAL = Font(name=_FONT_NAME, size=11, bold=True, color="1F4E79")
_FONT_INPUT = Font(name=_FONT_NAME, size=10.5, bold=True, color="9C0006")
_FONT_MUTED = Font(name=_FONT_NAME, size=9.5, italic=True, color="475569")


def _write_detail_sheet(
    wb: openpyxl.Workbook,
    sheet_title: str,
    df_detail: pd.DataFrame,
    header_label: str,
    default_author_info: Optional[Dict[str, Any]] = None,
) -> int:
    """[전체내역] 시트 생성 (A~X 24열 + 하단 20행 수동 내부업무 입력 영역). 참조 가능한 끝 행 번호 반환."""
    ws = wb.create_sheet(sheet_title)

    row_count = len(df_detail) if df_detail is not None else 0
    manual_rows = 20
    data_start = 5
    data_end = max(data_start + row_count + manual_rows + 50, 1000)

    # 1행 타이틀
    ws.merge_cells("A1:X1")
    c1 = ws.cell(1, 1, header_label)
    c1.fill = _FILL_NAVY
    c1.font = _FONT_TITLE
    c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    # 2행 안내
    ws.merge_cells("A2:X2")
    c2 = ws.cell(
        2, 1,
        f"※ 원본 데이터 {row_count:,}건입니다. 추후 연차·교육 등 내부업무 추가 시 맨 아래 연한 점선 행에 "
        "[정산월(숫자) / 구분='내부업무' / 작업명 / 조정공수(시간)]을 입력하면 요약 시트에 자동 합산됩니다.",
    )
    c2.fill = _FILL_SUBHEADER
    c2.font = _FONT_SUBTITLE
    c2.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 21

    # 3행 동적 요약 바
    ws.cell(3, 1, "전체 요약").font = _FONT_BODY_BOLD
    ws.cell(3, 2, f'=COUNTA(B{data_start}:B{data_end})&"건"').font = _FONT_BODY_BOLD
    ws.merge_cells("C3:U3")
    ws.cell(
        3, 3,
        f'="사이트: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"사이트"),"#,##0")&"원  |  "'
        f'&"전담: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"전담"),"#,##0")&"원  |  "'
        f'&"내부업무: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0")&"원 ("'
        f'&IF(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무")=INT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무")),'
        f'TEXT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0"),'
        f'TEXT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0.##"))&"시간)"',
    ).font = _FONT_BODY_BOLD
    ws.cell(3, 22, f"=SUM(V{data_start}:V{data_end})").font = _FONT_BODY_BOLD
    ws.cell(3, 22).number_format = "#,##0.##"
    ws.cell(3, 23, f"=SUM(W{data_start}:W{data_end})").font = _FONT_BODY_BOLD
    ws.cell(3, 23).number_format = "#,##0"
    for c_i in range(1, 25):
        ws.cell(3, c_i).fill = _FILL_SUBTOTAL
        ws.cell(3, c_i).border = _BORDER_CELL
    ws.row_dimensions[3].height = 22

    # 4행 헤더
    for col_i, h_text in enumerate(DETAIL_HEADERS_24, start=1):
        cell = ws.cell(4, col_i, h_text)
        cell.fill = _FILL_NAVY
        cell.font = _FONT_TBL_HDR
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER_CELL
    ws.row_dimensions[4].height = 24

    # 데이터 행 기록
    cur_row = data_start
    if df_detail is not None and not df_detail.empty:
        for _, r in df_detail.iterrows():
            cat = str(r.get("fee_category") or "사이트").strip()
            month_num = int(r.get("month_num") or str(r.get("billing_ym", ""))[5:7] or 1)
            unit_or_cnt: Any = str(r.get("support_unit") or "").strip() if cat == "전담" else int(r.get("task_count") or 0)
            if cat == "전담" and not unit_or_cnt:
                unit_or_cnt = int(r.get("task_count") or 1)

            raw_mult = r.get("rate_multiplier")
            mult_val = float(raw_mult) if raw_mult not in (None, "") and not pd.isna(raw_mult) else None

            end_date_val = str(r.get("end_date") or "").strip()
            dept_disp = str(r.get("resolved_team") or r.get("author_dept") or "").strip()

            row_vals = [
                month_num,
                cat,
                cat,
                str(r.get("row_seq") or ""),
                "",
                str(r.get("site_name") or ""),
                str(r.get("sales_dept") or ""),
                str(r.get("sales_rep") or ""),
                dept_disp,
                str(r.get("author_name") or ""),
                str(r.get("job_title") or ""),
                str(r.get("grade") or ""),
                int(round(float(r.get("unit_price") or 0))),
                str(r.get("support_type") or ""),
                str(r.get("task_name") or ""),
                str(r.get("work_date") or ""),
                end_date_val or None,
                round(float(r.get("support_hours") or 0.0), 2),
                unit_or_cnt,
                int(round(float(r.get("total_amount") or 0))),
                mult_val,
                round(float(r.get("adj_support_hours") or 0.0), 2),
                int(round(float(r.get("adj_total_amount") or 0))),
                str(r.get("note") or ""),
            ]
            for c_i, val in enumerate(row_vals, start=1):
                cell = ws.cell(cur_row, c_i, val)
                cell.font = _FONT_BODY
                cell.border = _BORDER_CELL
                if c_i in (1, 2, 3, 4, 11, 12, 16, 17, 19):
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif c_i in (13, 20, 23):
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif c_i in (18, 21, 22):
                    cell.number_format = "#,##0.##"
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")
            cur_row += 1

    # 하단 수동 내부업무 입력 영역
    banner_row = cur_row
    ws.merge_cells(start_row=banner_row, start_column=1, end_row=banner_row, end_column=24)
    b_cell = ws.cell(
        banner_row, 1,
        "▼ 추후 추가 내부업무(연차·교육·강연 등) 수동 입력 영역 — [정산월(1~12), 구분='내부업무', 작업명, 작업일, 조정공수(시간)] 입력 시 요약 시트 자동 반영",
    )
    b_cell.fill = _FILL_FORECAST
    b_cell.font = _FONT_PARAM_HDR
    b_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[banner_row].height = 20

    def_info = default_author_info or {}
    for offset in range(1, manual_rows + 1):
        mr = banner_row + offset
        ws.cell(mr, 9, def_info.get("team", ""))
        ws.cell(mr, 10, def_info.get("name", ""))
        ws.cell(mr, 11, def_info.get("job_title", ""))
        ws.cell(mr, 12, def_info.get("grade", ""))
        ws.cell(mr, 13, def_info.get("hourly_rate", 0) or None).number_format = "#,##0"
        ws.cell(
            mr, 23,
            f'=IF(AND(B{mr}<>"",ISNUMBER(V{mr}),ISNUMBER(M{mr})),ROUND(V{mr}*M{mr},0),"")',
        ).number_format = "#,##0"
        for c_i in range(1, 25):
            cell = ws.cell(mr, c_i)
            cell.fill = _FILL_MANUAL
            cell.border = _BORDER_DOTTED
            cell.font = _FONT_BODY

    col_widths = {
        "A": 8.0, "B": 10.0, "C": 10.0, "D": 10.0, "E": 13.0, "F": 22.0,
        "G": 15.0, "H": 14.0, "I": 13.0, "J": 10.0, "K": 8.0, "L": 9.0,
        "M": 11.0, "N": 24.0, "O": 44.0, "P": 13.0, "Q": 13.0, "R": 12.0,
        "S": 10.0, "T": 13.0, "U": 11.0, "V": 12.0, "W": 15.0, "X": 28.0,
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width
    ws.freeze_panes = "A5"

    return data_end


def _write_summary_sheet(
    wb: openpyxl.Workbook,
    sheet_title: str,
    target_title: str,
    subtitle_line: str,
    subject_label: str,
    year: int,
    period_key: str,
    months_in_period: List[int],
    max_loaded_month: int,
    hourly_rate: int,
    annual_b_target: Optional[int],
    detail_sheet_name: str,
    detail_end_row: int,
    author_filter: Optional[str] = None,
    team_members_meta: Optional[List[Dict[str, Any]]] = None,
    note_source_text: str = "",
):
    """[업적요약] 또는 [팀_업적요약] 시트 생성 (전 수식 detail_sheet_name과 연동)"""
    ws = wb.create_sheet(sheet_title)
    is_annual = (period_key == "annual")
    period_name = PERIOD_LABELS.get(period_key, period_key)

    # 연 단위는 DB 실적 마감 월(max_loaded_month)까지 실적, 이후 잔여 월은 예상. 분기/반기는 확정 실적만 표시.
    if is_annual:
        effective_last_actual = max(1, min(12, max_loaded_month)) if max_loaded_month > 0 else 12
        actual_months = [m for m in months_in_period if m <= effective_last_actual]
        forecast_months = [m for m in months_in_period if m > effective_last_actual]
        base_month_count = max(1, len(actual_months))
    else:
        actual_months = list(months_in_period)
        forecast_months = []
        loaded_in_period = [m for m in months_in_period if m <= max_loaded_month] if max_loaded_month > 0 else months_in_period
        base_month_count = max(1, len(loaded_in_period))

    ds = detail_sheet_name
    d_end = detail_end_row
    author_cond = f',{ds}!$J$5:$J${d_end},"{author_filter}"' if author_filter else ""

    def _sumifs(sum_col: str, month_num: int, cat: str) -> str:
        return f'=SUMIFS({ds}!${sum_col}$5:${sum_col}${d_end},{ds}!$A$5:$A${d_end},{month_num},{ds}!$B$5:$B${d_end},"{cat}"{author_cond})'

    # 열 너비 & A열 여백
    col_widths = {"A": 2.5, "B": 22.0, "C": 17.0, "D": 15.0, "E": 17.0, "F": 14.0, "G": 17.0, "H": 17.0, "I": 12.0, "J": 46.0}
    for col_l, w in col_widths.items():
        ws.column_dimensions[col_l].width = w

    # R2: 대제목 / R3: 부제목
    ws.merge_cells("B2:J2")
    ws["B2"] = target_title
    ws["B2"].fill = _FILL_NAVY
    ws["B2"].font = _FONT_TITLE
    ws["B2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 30

    ws.merge_cells("B3:J3")
    ws["B3"] = subtitle_line
    ws["B3"].fill = _FILL_SUBHEADER
    ws["B3"].font = _FONT_SUBTITLE
    ws["B3"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[3].height = 22

    # R5~R6: 파라미터 블록
    param_headers = [
        (2, "시간당 단가 (원)"), (3, "월평균 기준월수"), (4, "연 C등급 기준 (70%)"),
        (5, "연 B등급 기준 (입력)"), (6, "월 초과달성 지표 (110%)"),
        (8, "초과달성 횟수"), (10, "S등급 초과달성 기준 (월 110% × 10회)"),
    ]
    ws.merge_cells("F5:G5")
    ws.merge_cells("H5:I5")
    for col_i, txt in param_headers:
        ws.cell(5, col_i, txt).font = _FONT_PARAM_HDR
    for col_i in range(2, 11):
        c = ws.cell(5, col_i)
        c.fill = _FILL_PARAM_HDR
        c.border = _BORDER_CELL
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[5].height = 22

    ws.merge_cells("F6:G6")
    ws.merge_cells("H6:I6")
    ws["B6"] = hourly_rate
    ws["B6"].number_format = "#,##0"
    ws["C6"] = base_month_count
    ws["C6"].number_format = "#,##0"
    ws["D6"] = '=IF(ISNUMBER(E6),ROUND(E6*0.7,0),"-")'
    ws["D6"].number_format = "#,##0"
    ws["E6"] = int(annual_b_target) if annual_b_target and int(annual_b_target) > 0 else None
    ws["E6"].number_format = "#,##0"
    ws["F6"] = '=IF(ISNUMBER(E6),ROUND(E6/12*1.1,0),"기준 미입력")'
    ws["F6"].number_format = "#,##0"

    for col_i in range(2, 11):
        c = ws.cell(6, col_i)
        c.border = _BORDER_CELL
        c.font = _FONT_BODY_BOLD
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.fill = _FILL_WHITE
    ws["E6"].fill = _FILL_INPUT
    ws["E6"].font = _FONT_INPUT
    ws["E6"].border = _BORDER_INPUT
    ws.row_dimensions[6].height = 24

    # 월별 상세표가 배치될 행 번호를 사전 계산해 R8~R19 요약 블록과 R6 수식을 정확히 연결
    # 상단 요약 블록 높이 결정 (연간+예상월 있으면 R8..R19 사용, 없으면 R8..R12 사용)
    has_forecast = bool(forecast_months)
    if has_forecast:
        tbl_header_banner_row = 21
    else:
        tbl_header_banner_row = 14

    tbl_hdr_row = tbl_header_banner_row + 1
    actual_start_row = tbl_hdr_row + 1
    actual_end_row = actual_start_row + len(actual_months) - 1
    r_subtotal = actual_end_row + 1

    if has_forecast:
        forecast_start_row = r_subtotal + 1
        forecast_end_row = forecast_start_row + len(forecast_months) - 1
        r_total = forecast_end_row + 1
        month_row_map = {
            **{m: actual_start_row + i for i, m in enumerate(actual_months)},
            **{m: forecast_start_row + i for i, m in enumerate(forecast_months)},
        }
        ach_count_expr = f'(COUNTIF(I{actual_start_row}:I{actual_end_row},"달성")+COUNTIF(I{forecast_start_row}:I{forecast_end_row},"달성"))'
        miss_count_expr = f'(COUNTIF(I{actual_start_row}:I{actual_end_row},"미달")+COUNTIF(I{forecast_start_row}:I{forecast_end_row},"미달"))'
    else:
        forecast_start_row = -1
        forecast_end_row = -1
        r_total = r_subtotal  # 분기/반기: 소계 자체가 기간 합계
        month_row_map = {m: actual_start_row + i for i, m in enumerate(actual_months)}
        ach_count_expr = f'COUNTIF(I{actual_start_row}:I{actual_end_row},"달성")'
        miss_count_expr = f'COUNTIF(I{actual_start_row}:I{actual_end_row},"미달")'

    miss_parts = "&".join(f'IF(I{month_row_map[m]}="미달","{m}월 ","")' for m in months_in_period)
    ws["H6"] = f'=IF(ISNUMBER(F6),{ach_count_expr}&"회 달성","-")'
    ws["J6"] = (
        f'=IF(ISNUMBER(F6),'
        f'IF({miss_count_expr}=0,"전월 초과 달성 지표 월 "&TEXT(F6/10000,"#,##0")&"만원 "&{ach_count_expr}&"회 달성",'
        f'SUBSTITUTE(TRIM({miss_parts})," ",", ")&" 제외 초과 달성 지표 월 "&TEXT(F6/10000,"#,##0")&"만원 "&{ach_count_expr}&"회 달성"),'
        f'"← E6 셀에 연 B기준(원) 입력 시 자동 집계")'
    )
    ws["J6"].font = _FONT_MUTED
    ws["J6"].alignment = Alignment(horizontal="left", vertical="center")

    # 상단 실적 요약 블록 (R8~)
    actual_span_txt = (
        f"{actual_months[0]}~{actual_months[-1]}월"
        if len(actual_months) > 1
        else f"{actual_months[0]}월"
    )
    period_span_txt = (
        f"{months_in_period[0]}~{months_in_period[-1]}월"
        if len(months_in_period) > 1
        else f"{months_in_period[0]}월"
    )

    def _style_section_bar(row_idx: int, text: str):
        ws.merge_cells(start_row=row_idx, start_column=2, end_row=row_idx, end_column=10)
        c = ws.cell(row_idx, 2, text)
        c.fill = _FILL_SECTION
        c.font = _FONT_SECTION
        c.alignment = Alignment(horizontal="left", vertical="center")
        for ci in range(2, 11):
            ws.cell(row_idx, ci).fill = _FILL_SECTION
            ws.cell(row_idx, ci).border = _BORDER_CELL
        ws.row_dimensions[row_idx].height = 22

    def _write_kv_row(row_idx: int, label: str, formula: str, note_formula: str, bold: bool = False):
        ws.merge_cells(start_row=row_idx, start_column=4, end_row=row_idx, end_column=10)
        ws.cell(row_idx, 2, label).font = _FONT_BODY_BOLD if bold else _FONT_BODY
        c_val = ws.cell(row_idx, 3, formula)
        c_val.font = _FONT_BODY_BOLD if bold else _FONT_BODY
        c_val.number_format = "#,##0"
        c_val.alignment = Alignment(horizontal="right", vertical="center")
        ws.cell(row_idx, 4, note_formula).font = _FONT_MUTED
        for ci in range(2, 11):
            ws.cell(row_idx, ci).border = _BORDER_CELL
            ws.cell(row_idx, ci).fill = _FILL_SUBTOTAL if bold else _FILL_WHITE
        ws.row_dimensions[row_idx].height = 20

    _style_section_bar(8, f"■ {actual_span_txt} 실적 합계" if has_forecast else f"■ {year}년 {period_name}({period_span_txt}) 확정 실적 합계")
    _write_kv_row(
        9, "• 기존 매출 합계", f"=E{r_subtotal}",
        f'="월평균 "&TEXT(ROUND(C9/$C$6,0),"#,##0")&"원 (사이트 "&TEXT(C{r_subtotal},"#,##0")&"원 + 전담 "&TEXT(D{r_subtotal},"#,##0")&"원)"',
    )
    _write_kv_row(
        10, "• 내부업무 환산액", f"=G{r_subtotal}",
        f'="총 "&IF(F{r_subtotal}=INT(F{r_subtotal}),TEXT(F{r_subtotal},"#,##0"),TEXT(F{r_subtotal},"#,##0.##"))&"시간 × "&TEXT($B$6,"#,##0")&"원"',
    )
    _write_kv_row(11, f"• {actual_span_txt} 합산 업적", "=C9+C10", "기존 매출 합계 + 내부업무 환산액", bold=True)

    if has_forecast:
        f_span_txt = f"{forecast_months[0]}~{forecast_months[-1]}월" if len(forecast_months) > 1 else f"{forecast_months[0]}월"
        _style_section_bar(12, f"■ {f_span_txt} 예상 실적 ({actual_span_txt} 월평균 기준)")
        # 잔여 월이 여러 개인 경우에도 상단 요약에는 대표 첫/마지막 예상 월 및 합계 표시 (행 절약을 위해 R13..R15 고정 스타일)
        if len(forecast_months) == 2:
            _write_kv_row(13, f"• {forecast_months[0]}월 예상 매출", f"=E{forecast_start_row}", '=$C$6&"개월 월평균 기준"')
            _write_kv_row(14, f"• {forecast_months[1]}월 예상 매출", f"=E{forecast_end_row}", '=$C$6&"개월 월평균 기준"')
            _write_kv_row(15, f"• {f_span_txt} 예상 합계", "=C13+C14", f"{forecast_months[0]}월 예상 매출 + {forecast_months[1]}월 예상 매출", bold=True)
        else:
            _write_kv_row(13, f"• 월별 예상 매출 (평균)", f"=E{forecast_start_row}", '=$C$6&"개월 월평균 기준"')
            _write_kv_row(14, f"• 예상 적용 개월수", f"{len(forecast_months)}", f"{f_span_txt} ({len(forecast_months)}개월)")
            ws.cell(14, 3).number_format = "#,##0"
            _write_kv_row(15, f"• {f_span_txt} 예상 합계", f"=SUM(E{forecast_start_row}:E{forecast_end_row})", "잔여 월 예상 매출 합계", bold=True)

        _style_section_bar(16, f"■ 1~12월 {period_name} 총 합산")
        _write_kv_row(17, "• 기존/예상 매출 총합", "=C9+C15", f"{actual_span_txt} 기존 매출 + {f_span_txt} 예상 합계")
        _write_kv_row(18, "• 내부업무 환산 총합", f"=G{r_total}", f'="총 "&IF(F{r_total}=INT(F{r_total}),TEXT(F{r_total},"#,##0"),TEXT(F{r_total},"#,##0.##"))&"시간"')
        _write_kv_row(19, "• 연간 총 업적 합계", "=C17+C18", "연간 기존/예상 매출 총합 + 내부업무 환산 총합", bold=True)

    # 월별 상세 요약표
    _style_section_bar(tbl_header_banner_row, f"■ [월별 상세 요약표 ({period_span_txt}, {ds} 시트 자동 연동)]")
    tbl_cols = ["구분(월)", "기본매출(사이트)", "기본매출(전담)", "기본매출 소계", "내부업무(H)", "내부업무 환산액", "합산 업적", "초과달성", "내부업무 주요 내역"]
    for idx_c, h_txt in enumerate(tbl_cols, start=2):
        c = ws.cell(tbl_hdr_row, idx_c, h_txt)
        c.fill = _FILL_NAVY
        c.font = _FONT_TBL_HDR
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = _BORDER_CELL
    ws.row_dimensions[tbl_hdr_row].height = 24

    for i, m in enumerate(actual_months):
        r = actual_start_row + i
        ws.cell(r, 2, f"{m}월").alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(r, 3, _sumifs("W", m, "사이트")).number_format = "#,##0"
        ws.cell(r, 4, _sumifs("W", m, "전담")).number_format = "#,##0"
        ws.cell(r, 5, f"=C{r}+D{r}").number_format = "#,##0"
        ws.cell(r, 6, _sumifs("V", m, "내부업무")).number_format = "#,##0.##"
        ws.cell(r, 7, _sumifs("W", m, "내부업무")).number_format = "#,##0"
        ws.cell(r, 8, f"=E{r}+G{r}").number_format = "#,##0"
        ws.cell(r, 9, f'=IF(NOT(ISNUMBER($F$6)),"-",IF(H{r}>=$F$6,"달성","미달"))').alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(r, 10, "-")
        for ci in range(2, 11):
            ws.cell(r, ci).border = _BORDER_CELL
            ws.cell(r, ci).fill = _FILL_WHITE
            if ci not in (2, 9):
                ws.cell(r, ci).font = _FONT_BODY
            else:
                ws.cell(r, ci).font = _FONT_BODY
        ws.row_dimensions[r].height = 20

    # 실적 소계(또는 분기/반기 합계) 행
    sub_label = f"{actual_span_txt} 실적 소계" if has_forecast else f"{period_name} ({period_span_txt}) 합계"
    ws.cell(r_subtotal, 2, sub_label).alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(r_subtotal, 3, f"=SUM(C{actual_start_row}:C{actual_end_row})").number_format = "#,##0"
    ws.cell(r_subtotal, 4, f"=SUM(D{actual_start_row}:D{actual_end_row})").number_format = "#,##0"
    ws.cell(r_subtotal, 5, f"=SUM(E{actual_start_row}:E{actual_end_row})").number_format = "#,##0"
    ws.cell(r_subtotal, 6, f"=SUM(F{actual_start_row}:F{actual_end_row})").number_format = "#,##0.##"
    ws.cell(r_subtotal, 7, f"=SUM(G{actual_start_row}:G{actual_end_row})").number_format = "#,##0"
    ws.cell(r_subtotal, 8, f"=SUM(H{actual_start_row}:H{actual_end_row})").number_format = "#,##0"
    ws.cell(r_subtotal, 9, f'=IF(ISNUMBER($F$6),COUNTIF(I{actual_start_row}:I{actual_end_row},"달성")&"회","-")').alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(r_subtotal, 10, f'="월평균 기본매출: "&TEXT(ROUND(E{r_subtotal}/$C$6,0),"#,##0")&"원 ("&$C$6&"개월 기준)"')
    for ci in range(2, 11):
        ws.cell(r_subtotal, ci).fill = _FILL_SUBTOTAL
        ws.cell(r_subtotal, ci).font = _FONT_BODY_BOLD
        ws.cell(r_subtotal, ci).border = _BORDER_SUBTOTAL if has_forecast else _BORDER_TOTAL
    ws.row_dimensions[r_subtotal].height = 22

    # 연간 예상 행 + 연간 총 합계 행
    if has_forecast:
        for i, m in enumerate(forecast_months):
            r = forecast_start_row + i
            ws.cell(r, 2, f"{m}월 (예상)").alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(r, 3, "-").alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(r, 4, "-").alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(r, 5, f"=ROUND($E${r_subtotal}/$C$6,0)").number_format = "#,##0"
            ws.cell(r, 6, _sumifs("V", m, "내부업무")).number_format = "#,##0.##"
            ws.cell(r, 7, _sumifs("W", m, "내부업무")).number_format = "#,##0"
            ws.cell(r, 8, f"=E{r}+G{r}").number_format = "#,##0"
            ws.cell(r, 9, f'=IF(NOT(ISNUMBER($F$6)),"-",IF(H{r}>=$F$6,"달성","미달"))').alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(r, 10, '=$C$6&"개월 월평균 예상매출 적용"')
            for ci in range(2, 11):
                ws.cell(r, ci).fill = _FILL_FORECAST
                ws.cell(r, ci).font = _FONT_BODY
                ws.cell(r, ci).border = _BORDER_CELL
            ws.row_dimensions[r].height = 20

        ws.cell(r_total, 2, "1~12월 연간 합계").alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(r_total, 3, f"=C{r_subtotal}").number_format = "#,##0"
        ws.cell(r_total, 4, f"=D{r_subtotal}").number_format = "#,##0"
        ws.cell(r_total, 5, f"=E{r_subtotal}+SUM(E{forecast_start_row}:E{forecast_end_row})").number_format = "#,##0"
        ws.cell(r_total, 6, f"=F{r_subtotal}+SUM(F{forecast_start_row}:F{forecast_end_row})").number_format = "#,##0.##"
        ws.cell(r_total, 7, f"=G{r_subtotal}+SUM(G{forecast_start_row}:G{forecast_end_row})").number_format = "#,##0"
        ws.cell(r_total, 8, f"=E{r_total}+G{r_total}").number_format = "#,##0"
        ws.cell(r_total, 9, f'=IF(ISNUMBER($F$6),{ach_count_expr}&"회","-")').alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(r_total, 10, f"연간 총 업적 ({actual_span_txt} 실적 + {f_span_txt} 예상 + 내부업무)")
        for ci in range(2, 11):
            ws.cell(r_total, ci).fill = _FILL_SUBHEADER
            ws.cell(r_total, ci).font = _FONT_TOTAL
            ws.cell(r_total, ci).border = _BORDER_TOTAL
        ws.row_dimensions[r_total].height = 24

    cur_r = r_total + 2

    # 팀 요약일 경우 팀원별 실적 비교표 블록 추가
    if team_members_meta:
        _style_section_bar(cur_r, f"■ [소속 팀원별 실적 비교표 ({period_span_txt}, {ds} 시트 자동 연동)]")
        cur_r += 1
        member_hdrs = ["팀원명", "직급", "사이트 매출", "전담 매출", "기본매출 합계", "내부업무(H)", "내부업무 환산액", "합산 업적", "팀 내 비중(%)"]
        for idx_c, h_txt in enumerate(member_hdrs, start=2):
            c = ws.cell(cur_r, idx_c, h_txt)
            c.fill = _FILL_NAVY
            c.font = _FONT_TBL_HDR
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = _BORDER_CELL
        ws.row_dimensions[cur_r].height = 23
        m_start = cur_r + 1

        for m_idx, member in enumerate(team_members_meta):
            mr = m_start + m_idx
            m_name = member["name"]
            m_title = member.get("job_title", "")
            ws.cell(mr, 2, m_name).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(mr, 3, m_title).alignment = Alignment(horizontal="center", vertical="center")
            ws.cell(mr, 4, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"사이트")').number_format = "#,##0"
            ws.cell(mr, 5, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"전담")').number_format = "#,##0"
            ws.cell(mr, 6, f"=D{mr}+E{mr}").number_format = "#,##0"
            ws.cell(mr, 7, f'=SUMIFS({ds}!$V$5:$V${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"내부업무")').number_format = "#,##0.##"
            ws.cell(mr, 8, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"내부업무")').number_format = "#,##0"
            ws.cell(mr, 9, f"=F{mr}+H{mr}").number_format = "#,##0"
            for ci in range(2, 11):
                ws.cell(mr, ci).border = _BORDER_CELL
                ws.cell(mr, ci).fill = _FILL_WHITE
                ws.cell(mr, ci).font = _FONT_BODY
            ws.row_dimensions[mr].height = 20

        m_end = m_start + len(team_members_meta) - 1
        m_sum_row = m_end + 1
        for mr in range(m_start, m_end + 1):
            ws.cell(mr, 10, f"=IF($I${m_sum_row}>0,I{mr}/$I${m_sum_row},0)").number_format = "0.0%"
            ws.cell(mr, 10).alignment = Alignment(horizontal="right", vertical="center")

        ws.cell(m_sum_row, 2, f"팀 합계 ({len(team_members_meta)}명)").alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(m_sum_row, 3, "-").alignment = Alignment(horizontal="center", vertical="center")
        for ci, fmt in ((4, "#,##0"), (5, "#,##0"), (6, "#,##0"), (7, "#,##0.##"), (8, "#,##0"), (9, "#,##0")):
            col_l = get_column_letter(ci)
            ws.cell(m_sum_row, ci, f"=SUM({col_l}{m_start}:{col_l}{m_end})").number_format = fmt
        ws.cell(m_sum_row, 10, f"=SUM(J{m_start}:J{m_end})").number_format = "0.0%"
        ws.cell(m_sum_row, 10).alignment = Alignment(horizontal="right", vertical="center")
        for ci in range(2, 11):
            ws.cell(m_sum_row, ci).fill = _FILL_SUBHEADER
            ws.cell(m_sum_row, ci).font = _FONT_BODY_BOLD
            ws.cell(m_sum_row, ci).border = _BORDER_TOTAL
        ws.row_dimensions[m_sum_row].height = 22
        cur_r = m_sum_row + 2

    # 직급별 평가 기준 및 참고 사항
    _style_section_bar(cur_r, "■ 직급별 평가 기준 및 참고 사항")
    r_crit1 = cur_r + 1
    r_crit2 = cur_r + 2
    r_crit3 = cur_r + 3
    r_crit4 = cur_r + 4

    for rr in (r_crit1, r_crit2, r_crit3, r_crit4):
        ws.merge_cells(start_row=rr, start_column=3, end_row=rr, end_column=10)
        for ci in range(2, 11):
            ws.cell(rr, ci).border = _BORDER_CELL
            ws.cell(rr, ci).fill = _FILL_WHITE
        ws.row_dimensions[rr].height = 21

    ws.cell(r_crit1, 2, "달성 기준").font = _FONT_BODY_BOLD
    ws.cell(
        r_crit1, 3,
        f'=IF(ISNUMBER($E$6),"{subject_label}: "&TEXT($D$6/10000,"#,##0")&"미만(D)/"&TEXT($D$6/10000,"#,##0")&"(C)/"&TEXT($E$6/10000,"#,##0")&"(B)  [초과 달성 지표 : 월 "&TEXT($F$6/10000,"#,##0")&"만원]",'
        f'"{subject_label} 기준 미입력 — 상단 E6 셀에 연 B기준 금액(원) 입력 시 D/C/B 및 월 초과 달성 지표가 자동 표시됩니다.")',
    ).font = _FONT_BODY
    ws.cell(r_crit2, 2, "S등급 초과달성 기준").font = _FONT_BODY_BOLD
    ws.cell(r_crit2, 3, "S: [초과 달성 기준 — 직급별 달성 금액 110% 초과 달성 10회]").font = _FONT_BODY
    ws.cell(r_crit3, 2, "초과 달성 현황").font = _FONT_BODY_BOLD
    ws.cell(r_crit3, 3, "=J6").font = _FONT_BODY_BOLD
    ws.cell(r_crit4, 2, "데이터 기준 / 비고").font = _FONT_BODY_BOLD
    ws.cell(
        r_crit4, 3,
        note_source_text or f"• 원본 출처: DB 적재 {year}년 {period_span_txt} 기술지원료(사이트 + 전담) 기준  • 연차·교육 등 내부업무는 [{ds}] 하단에 추가 입력 시 자동 합산",
    ).font = _FONT_MUTED

    # 하단 메신저/보고용 텍스트 서식 상세 요약
    cur_r = r_crit4 + 2
    _style_section_bar(cur_r, "■ [이미지 서식 상세 요약 (메신저/보고용 — 수식 자동 연동)]")
    cur_r += 1

    def _msg_line(row_idx: int, text_or_formula: Any, bold: bool = False):
        ws.merge_cells(start_row=row_idx, start_column=2, end_row=row_idx, end_column=10)
        c = ws.cell(row_idx, 2, text_or_formula)
        c.font = _FONT_BODY_BOLD if bold else _FONT_BODY
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row_idx].height = 19

    _msg_line(cur_r, target_title, bold=True)
    cur_r += 2
    _msg_line(cur_r, f"■ {actual_span_txt} 실적 합계", bold=True)
    cur_r += 1
    _msg_line(cur_r, '="• 기존 매출 합계: "&TEXT(C9,"#,##0")&"원 (월평균 "&TEXT(ROUND(C9/$C$6,0),"#,##0")&"원)"')
    cur_r += 1
    _msg_line(cur_r, f'="• 내부업무 환산액: "&TEXT(C10,"#,##0")&"원 (총 "&IF(F{r_subtotal}=INT(F{r_subtotal}),TEXT(F{r_subtotal},"#,##0"),TEXT(F{r_subtotal},"#,##0.##"))&"시간 × "&TEXT($B$6,"#,##0")&"원)"')
    cur_r += 1
    _msg_line(cur_r, f'="• {actual_span_txt} 합산 업적: "&TEXT(C11,"#,##0")&"원"', bold=True)
    cur_r += 2

    if has_forecast:
        f_span_txt = f"{forecast_months[0]}~{forecast_months[-1]}월" if len(forecast_months) > 1 else f"{forecast_months[0]}월"
        _msg_line(cur_r, f"■ {f_span_txt} 예상 실적 ({actual_span_txt} 월평균 기준)", bold=True)
        cur_r += 1
        for m in forecast_months:
            mr = month_row_map[m]
            _msg_line(cur_r, f'="• {m}월 예상 매출: "&TEXT(E{mr},"#,##0")&"원"')
            cur_r += 1
        _msg_line(cur_r, f'="• {f_span_txt} 예상 합계: "&TEXT(C15,"#,##0")&"원"', bold=True)
        cur_r += 2

        _msg_line(cur_r, f"■ 1~12월 {period_name} 총 합산", bold=True)
        cur_r += 1
        _msg_line(cur_r, '="• 기존/예상 매출 총합: "&TEXT(C17,"#,##0")&"원"')
        cur_r += 1
        _msg_line(cur_r, f'="• 내부업무 환산 총합: "&TEXT(C18,"#,##0")&"원 ("&IF(F{r_total}=INT(F{r_total}),TEXT(F{r_total},"#,##0"),TEXT(F{r_total},"#,##0.##"))&"시간)"')
        cur_r += 1
        _msg_line(cur_r, '="• 연간 총 업적 합계: "&TEXT(C19,"#,##0")&"원"', bold=True)
        cur_r += 2

    _msg_line(cur_r, "[월별 상세 내역 (매출 / 내부업무 구분)]", bold=True)
    cur_r += 2
    for m in months_in_period:
        mr = month_row_map[m]
        is_fc = m in forecast_months
        m_title = f"{m}월 (예상)" if is_fc else f"{m}월"
        m_rev_label = "예상매출" if is_fc else "기본매출"
        m_rev_suffix = f" ({actual_span_txt} 평균)" if is_fc else ""
        _msg_line(cur_r, f'="[{m_title}] 합산 업적: "&TEXT(H{mr},"#,##0")&"원"', bold=True)
        _msg_line(cur_r + 1, f'="• {m_rev_label}: "&TEXT(E{mr},"#,##0")&"원{m_rev_suffix}"')
        _msg_line(cur_r + 2, f'="• 내부업무: "&TEXT(G{mr},"#,##0")&"원 (총 "&IF(F{mr}=INT(F{mr}),TEXT(F{mr},"#,##0"),TEXT(F{mr},"#,##0.##"))&"시간)"')
        cur_r += 4

    _msg_line(cur_r, f"=C{r_crit1}")
    _msg_line(cur_r + 1, f"=C{r_crit2}")
    _msg_line(cur_r + 2, f"=C{r_crit3}", bold=True)


def generate_author_achievement_excel(
    df_all: pd.DataFrame,
    author_name: str,
    year: int,
    period_key: str = "annual",
    team_mappings: Optional[Dict[str, str]] = None,
    hourly_rates: Optional[Dict[str, int]] = None,
    hourly_rate_override: Optional[int] = None,
    annual_b_target: Optional[int] = None,
) -> bytes:
    """특정 작성자 기준 분기/반기/연 업적 요약 엑셀([업적요약] + [전체내역]) 생성"""
    df_period, months_in_period, max_loaded_month = _prepare_report_dataframe(
        df_all=df_all,
        year=year,
        period_key=period_key,
        team_mappings=team_mappings,
        author_name=author_name,
    )

    # 소속/직급/등급/단가 메타 추출
    resolved_team = resolve_worker_team(
        author_name,
        str(df_period["author_dept"].iloc[0]) if not df_period.empty else "",
        team_mappings,
    )
    job_title = str(df_period["job_title"].replace("", pd.NA).dropna().iloc[0]) if (not df_period.empty and not df_period["job_title"].replace("", pd.NA).dropna().empty) else ""
    grade = str(df_period["grade"].replace("", pd.NA).dropna().iloc[0]) if (not df_period.empty and not df_period["grade"].replace("", pd.NA).dropna().empty) else ""
    hourly_rate = int(hourly_rate_override) if hourly_rate_override and int(hourly_rate_override) > 0 else resolve_worker_hourly_rate(
        df_period, job_title=job_title, hourly_rates=hourly_rates
    )

    period_name = PERIOD_LABELS.get(period_key, period_key)
    span_txt = f"{months_in_period[0]}~{min(max_loaded_month, months_in_period[-1]) if (period_key == 'annual' and max_loaded_month > 0) else months_in_period[-1]}월"
    display_person = f"{author_name} {job_title}".strip()

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # 전체내역 시트를 먼저 만들어 end_row를 구한 뒤 순서를 [업적요약, 전체내역]으로 배치
    detail_end_row = _write_detail_sheet(
        wb=wb,
        sheet_title="전체내역",
        df_detail=df_period,
        header_label=f"[전체 지원 내역] — {display_person} ({resolved_team} / {year}년 {span_txt})",
        default_author_info={
            "team": resolved_team,
            "name": author_name,
            "job_title": job_title,
            "grade": grade,
            "hourly_rate": hourly_rate,
        },
    )

    _write_summary_sheet(
        wb=wb,
        sheet_title="업적요약",
        target_title=f"[{period_name} 매출 및 내부업무 업적 요약] — {display_person}",
        subtitle_line=f"소속: {resolved_team}  |  등급: {grade or '-'}  |  시간당 단가: {hourly_rate:,}원  |  집계 기준: {year}년 {span_txt} ({period_name})",
        subject_label=job_title or author_name,
        year=year,
        period_key=period_key,
        months_in_period=months_in_period,
        max_loaded_month=max_loaded_month,
        hourly_rate=hourly_rate,
        annual_b_target=annual_b_target,
        detail_sheet_name="전체내역",
        detail_end_row=detail_end_row,
        author_filter=None,
    )

    # 시트 순서: [업적요약, 전체내역]
    wb._sheets = [wb["업적요약"], wb["전체내역"]]

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_team_achievement_excel(
    df_all: pd.DataFrame,
    team_name: str,
    year: int,
    period_key: str = "annual",
    team_mappings: Optional[Dict[str, str]] = None,
    hourly_rates: Optional[Dict[str, int]] = None,
    annual_b_target: Optional[int] = None,
) -> bytes:
    """
    팀 기준 분기/반기/연 업적 요약 엑셀 생성 (옵션 3-B):
    - [팀_업적요약] (팀 전체 + 팀원별 비교표)
    - [팀원1_요약], [팀원2_요약], ... (팀 소속 인원별 개별 요약 시트)
    - [전체내역] (팀 전체 상세, 전 시트 SUMIFS 실시간 연동)
    """
    df_period, months_in_period, max_loaded_month = _prepare_report_dataframe(
        df_all=df_all,
        year=year,
        period_key=period_key,
        team_mappings=team_mappings,
        team_name=team_name,
    )

    # 팀 소속 인원 목록 (DB 실적 보유 인원 우선 + 팀 매핑 등록 인원 합집합 중 실적 보유 인원 순서 정렬)
    members_meta: List[Dict[str, Any]] = []
    if not df_period.empty:
        grouped_authors = (
            df_period.groupby("author_name", as_index=False)["adj_total_amount"]
            .sum()
            .sort_values("adj_total_amount", ascending=False)
        )
        for a_name in grouped_authors["author_name"].tolist():
            sub = df_period[df_period["author_name"] == a_name]
            jt = str(sub["job_title"].replace("", pd.NA).dropna().iloc[0]) if not sub["job_title"].replace("", pd.NA).dropna().empty else ""
            gr = str(sub["grade"].replace("", pd.NA).dropna().iloc[0]) if not sub["grade"].replace("", pd.NA).dropna().empty else ""
            rate = resolve_worker_hourly_rate(sub, job_title=jt, hourly_rates=hourly_rates)
            members_meta.append({"name": a_name, "job_title": jt, "grade": gr, "hourly_rate": rate})

    avg_team_rate = (
        int(round(sum(m["hourly_rate"] for m in members_meta) / len(members_meta)))
        if members_meta
        else 65000
    )

    period_name = PERIOD_LABELS.get(period_key, period_key)
    span_txt = f"{months_in_period[0]}~{min(max_loaded_month, months_in_period[-1]) if (period_key == 'annual' and max_loaded_month > 0) else months_in_period[-1]}월"

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    used_titles = set()
    team_summary_title = _sanitize_sheet_title("팀_업적요약", used_titles)
    detail_title = _sanitize_sheet_title("전체내역", used_titles)

    detail_end_row = _write_detail_sheet(
        wb=wb,
        sheet_title=detail_title,
        df_detail=df_period,
        header_label=f"[전체 지원 내역] — {team_name} ({len(members_meta)}명 / {year}년 {span_txt})",
        default_author_info={"team": team_name, "name": "", "job_title": "", "grade": "", "hourly_rate": avg_team_rate},
    )

    _write_summary_sheet(
        wb=wb,
        sheet_title=team_summary_title,
        target_title=f"[{team_name} {period_name} 매출 및 내부업무 업적 요약]",
        subtitle_line=f"소속: {team_name} ({len(members_meta)}명)  |  평균 시간당 단가: {avg_team_rate:,}원  |  집계 기준: {year}년 {span_txt} ({period_name})",
        subject_label=team_name,
        year=year,
        period_key=period_key,
        months_in_period=months_in_period,
        max_loaded_month=max_loaded_month,
        hourly_rate=avg_team_rate,
        annual_b_target=annual_b_target,
        detail_sheet_name=detail_title,
        detail_end_row=detail_end_row,
        author_filter=None,
        team_members_meta=members_meta,
    )

    member_sheets: List[str] = []
    for member in members_meta:
        m_name = member["name"]
        m_title = _sanitize_sheet_title(f"{m_name}_요약", used_titles)
        m_person = f"{m_name} {member['job_title']}".strip()
        _write_summary_sheet(
            wb=wb,
            sheet_title=m_title,
            target_title=f"[{period_name} 매출 및 내부업무 업적 요약] — {m_person}",
            subtitle_line=f"소속: {team_name}  |  등급: {member['grade'] or '-'}  |  시간당 단가: {member['hourly_rate']:,}원  |  집계 기준: {year}년 {span_txt} ({period_name})",
            subject_label=member["job_title"] or m_name,
            year=year,
            period_key=period_key,
            months_in_period=months_in_period,
            max_loaded_month=max_loaded_month,
            hourly_rate=member["hourly_rate"],
            annual_b_target=annual_b_target,
            detail_sheet_name=detail_title,
            detail_end_row=detail_end_row,
            author_filter=m_name,
        )
        member_sheets.append(m_title)

    ordered = [wb[team_summary_title]] + [wb[s] for s in member_sheets] + [wb[detail_title]]
    wb._sheets = ordered

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_authors_zip_bundle(
    df_all: pd.DataFrame,
    author_names: List[str],
    year: int,
    period_key: str = "annual",
    team_mappings: Optional[Dict[str, str]] = None,
    hourly_rates: Optional[Dict[str, int]] = None,
    annual_b_target: Optional[int] = None,
) -> bytes:
    """여러 작성자의 개인별 업적 요약 엑셀 파일을 하나의 ZIP으로 묶어 생성"""
    period_name = PERIOD_LABELS.get(period_key, period_key)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in author_names:
            clean_name = re.sub(r'[\\/:*?"<>|\s]+', "", str(name))
            xlsx_bytes = generate_author_achievement_excel(
                df_all=df_all,
                author_name=name,
                year=year,
                period_key=period_key,
                team_mappings=team_mappings,
                hourly_rates=hourly_rates,
                annual_b_target=annual_b_target,
            )
            zf.writestr(f"업적요약_{year}년_{period_name}_{clean_name}.xlsx", xlsx_bytes)
    return buf.getvalue()
