import io
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import xlsxwriter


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


def _excel_round_half_up(value: float) -> int:
    """Excel ROUND(val, 0)과 동일한 반올림"""
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def _fmt_hours_text(hours_val: float) -> str:
    """Excel IF(x=INT(x), TEXT(x,"#,##0"), TEXT(x,"#,##0.##")) 와 동일한 시간 포맷"""
    rounded = round(float(hours_val or 0.0), 2)
    if abs(rounded - int(rounded)) < 1e-9:
        return f"{int(rounded):,}"
    s = f"{rounded:,.2f}".rstrip("0").rstrip(".")
    return s


def _build_internal_task_summary(
    sub_internal: pd.DataFrame,
    include_author: bool = False,
    max_items: Optional[int] = None,
) -> Tuple[str, int]:
    """해당 월 내부업무 원래 작업명 목록을 시간과 함께 요약 문자열 및 줄 수로 반환"""
    if sub_internal is None or sub_internal.empty:
        return "-", 1

    grouped: Dict[Tuple[str, str], float] = {}
    order_keys: List[Tuple[str, str]] = []
    for _, row in sub_internal.iterrows():
        raw_task = re.sub(r"\s+", " ", str(row.get("task_name") or "")).strip() or "내부업무"
        author = str(row.get("author_name") or "").strip() if include_author else ""
        key = (author, raw_task)
        hrs = float(pd.to_numeric(row.get("adj_support_hours"), errors="coerce") or 0.0)
        if key not in grouped:
            grouped[key] = 0.0
            order_keys.append(key)
        grouped[key] = round(grouped[key] + hrs, 2)

    lines: List[str] = []
    display_keys = order_keys[:max_items] if (max_items and len(order_keys) > max_items) else order_keys
    for author, task_txt in display_keys:
        hrs_txt = _fmt_hours_text(grouped[(author, task_txt)])
        prefix = f"{author}: " if author else ""
        if len(order_keys) == 1:
            lines.append(f"{prefix}{task_txt} ({hrs_txt}h)")
        else:
            lines.append(f"• {prefix}{task_txt} ({hrs_txt}h)")

    if max_items and len(order_keys) > max_items:
        lines.append(f"• 외 {len(order_keys) - max_items}건")

    return ("\n".join(lines) if lines else "-"), max(1, len(lines))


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


def _build_formats(wb: xlsxwriter.Workbook) -> Dict[str, Any]:
    """XlsxWriter 공통 셀 서식 팔레트"""
    font = "맑은 고딕"
    base = {"font_name": font, "font_size": 10, "font_color": "#222222", "border": 1, "border_color": "#CBD5E1"}

    def f(extra: Dict[str, Any]) -> Any:
        merged = dict(base)
        merged.update(extra)
        return wb.add_format(merged)

    return {
        "title": wb.add_format({"font_name": font, "font_size": 14, "bold": True, "font_color": "#FFFFFF", "bg_color": "#1F4E79", "align": "left", "valign": "vcenter", "indent": 1}),
        "subtitle": wb.add_format({"font_name": font, "font_size": 10, "font_color": "#1F3864", "bg_color": "#D9E1F2", "align": "left", "valign": "vcenter", "indent": 1}),
        "param_hdr": f({"font_size": 9.5, "bold": True, "font_color": "#1F3864", "bg_color": "#E9EDF4", "align": "center", "valign": "vcenter"}),
        "param_val": f({"bold": True, "font_color": "#1F3864", "bg_color": "#FFFFFF", "align": "center", "valign": "vcenter", "num_format": "#,##0"}),
        "param_input": wb.add_format({"font_name": font, "font_size": 10.5, "bold": True, "font_color": "#9C0006", "bg_color": "#FFF2CC", "border": 2, "border_color": "#D97706", "align": "center", "valign": "vcenter", "num_format": "#,##0"}),
        "param_muted": f({"font_size": 9.5, "italic": True, "font_color": "#475569", "bg_color": "#FFFFFF", "align": "left", "valign": "vcenter"}),
        "section": f({"font_size": 10.5, "bold": True, "font_color": "#1F4E79", "bg_color": "#EDF2F8", "align": "left", "valign": "vcenter"}),
        "tbl_hdr": f({"bold": True, "font_color": "#FFFFFF", "bg_color": "#1F4E79", "align": "center", "valign": "vcenter", "text_wrap": True}),
        "body": f({"bg_color": "#FFFFFF", "align": "left", "valign": "vcenter"}),
        "body_wrap": f({"bg_color": "#FFFFFF", "align": "left", "valign": "vcenter", "text_wrap": True}),
        "body_center": f({"bg_color": "#FFFFFF", "align": "center", "valign": "vcenter"}),
        "body_num": f({"bg_color": "#FFFFFF", "align": "right", "valign": "vcenter", "num_format": "#,##0"}),
        "body_hrs": f({"bg_color": "#FFFFFF", "align": "right", "valign": "vcenter", "num_format": "#,##0.##"}),
        "body_bold": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "left", "valign": "vcenter"}),
        "body_bold_num": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "right", "valign": "vcenter", "num_format": "#,##0"}),
        "muted": f({"font_size": 9.5, "italic": True, "font_color": "#475569", "bg_color": "#FFFFFF", "align": "left", "valign": "vcenter"}),
        "muted_bold": f({"font_size": 9.5, "italic": True, "font_color": "#475569", "bg_color": "#F2F5F9", "align": "left", "valign": "vcenter"}),
        "sub_center": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "center", "valign": "vcenter", "top": 1, "top_color": "#1F4E79", "bottom": 6, "bottom_color": "#1F4E79"}),
        "sub_num": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "right", "valign": "vcenter", "num_format": "#,##0", "top": 1, "top_color": "#1F4E79", "bottom": 6, "bottom_color": "#1F4E79"}),
        "sub_hrs": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "right", "valign": "vcenter", "num_format": "#,##0.##", "top": 1, "top_color": "#1F4E79", "bottom": 6, "bottom_color": "#1F4E79"}),
        "sub_left": f({"bold": True, "font_color": "#1F3864", "bg_color": "#F2F5F9", "align": "left", "valign": "vcenter", "top": 1, "top_color": "#1F4E79", "bottom": 6, "bottom_color": "#1F4E79"}),
        "fc_center": f({"bg_color": "#FFF9E6", "align": "center", "valign": "vcenter"}),
        "fc_num": f({"bg_color": "#FFF9E6", "align": "right", "valign": "vcenter", "num_format": "#,##0"}),
        "fc_hrs": f({"bg_color": "#FFF9E6", "align": "right", "valign": "vcenter", "num_format": "#,##0.##"}),
        "fc_left": f({"bg_color": "#FFF9E6", "align": "left", "valign": "vcenter"}),
        "tot_center": f({"font_size": 11, "bold": True, "font_color": "#1F4E79", "bg_color": "#D9E1F2", "align": "center", "valign": "vcenter", "top": 2, "top_color": "#1F4E79", "bottom": 2, "bottom_color": "#1F4E79"}),
        "tot_num": f({"font_size": 11, "bold": True, "font_color": "#1F4E79", "bg_color": "#D9E1F2", "align": "right", "valign": "vcenter", "num_format": "#,##0", "top": 2, "top_color": "#1F4E79", "bottom": 2, "bottom_color": "#1F4E79"}),
        "tot_hrs": f({"font_size": 11, "bold": True, "font_color": "#1F4E79", "bg_color": "#D9E1F2", "align": "right", "valign": "vcenter", "num_format": "#,##0.##", "top": 2, "top_color": "#1F4E79", "bottom": 2, "bottom_color": "#1F4E79"}),
        "tot_left": f({"font_size": 11, "bold": True, "font_color": "#1F4E79", "bg_color": "#D9E1F2", "align": "left", "valign": "vcenter", "top": 2, "top_color": "#1F4E79", "bottom": 2, "bottom_color": "#1F4E79"}),
        "tot_pct": f({"bold": True, "font_color": "#1F3864", "bg_color": "#D9E1F2", "align": "right", "valign": "vcenter", "num_format": "0.0%", "top": 2, "top_color": "#1F4E79", "bottom": 2, "bottom_color": "#1F4E79"}),
        "pct": f({"bg_color": "#FFFFFF", "align": "right", "valign": "vcenter", "num_format": "0.0%"}),
        "msg": wb.add_format({"font_name": font, "font_size": 10, "font_color": "#222222", "align": "left", "valign": "vcenter"}),
        "msg_bold": wb.add_format({"font_name": font, "font_size": 10, "bold": True, "font_color": "#1F3864", "align": "left", "valign": "vcenter"}),
        "det_banner": wb.add_format({"font_name": font, "font_size": 9.5, "bold": True, "font_color": "#1F3864", "bg_color": "#FFF9E6", "align": "left", "valign": "vcenter", "indent": 1}),
        "manual": wb.add_format({"font_name": font, "font_size": 10, "font_color": "#222222", "bg_color": "#F8FAFC", "border": 4, "border_color": "#94A3B8", "align": "center", "valign": "vcenter"}),
        "manual_num": wb.add_format({"font_name": font, "font_size": 10, "font_color": "#222222", "bg_color": "#F8FAFC", "border": 4, "border_color": "#94A3B8", "align": "right", "valign": "vcenter", "num_format": "#,##0"}),
    }


def _write_summary_sheet_xw(
    wb: xlsxwriter.Workbook,
    fmt: Dict[str, Any],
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
    df_scope: pd.DataFrame,
    author_filter: Optional[str] = None,
    team_members_meta: Optional[List[Dict[str, Any]]] = None,
    note_source_text: str = "",
):
    """[업적요약] 또는 [팀_업적요약] 시트 생성 — 모든 수식에 사전 계산값(value) 동시 기록"""
    ws = wb.add_worksheet(sheet_title)
    is_annual = (period_key == "annual")
    period_name = PERIOD_LABELS.get(period_key, period_key)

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

    # Python 사전 집계 (cached value 계산용)
    df_calc = df_scope.copy() if df_scope is not None else pd.DataFrame()
    if author_filter and not df_calc.empty:
        df_calc = df_calc[df_calc["author_name"] == author_filter]

    site_by_m: Dict[int, int] = {m: 0 for m in months_in_period}
    jd_by_m: Dict[int, int] = {m: 0 for m in months_in_period}
    internal_hrs_by_m: Dict[int, float] = {m: 0.0 for m in months_in_period}
    internal_amt_by_m: Dict[int, int] = {m: 0 for m in months_in_period}
    internal_desc_by_m: Dict[int, Tuple[str, int]] = {m: ("-", 1) for m in months_in_period}

    is_team_summary = bool(team_members_meta)
    if not df_calc.empty:
        cat_col = df_calc["fee_category"] if "fee_category" in df_calc.columns else pd.Series("사이트", index=df_calc.index)
        for m in months_in_period:
            sub_m = df_calc[df_calc["month_num"] == m]
            if not sub_m.empty:
                c_sub = cat_col.loc[sub_m.index]
                site_by_m[m] = int(round(float(pd.to_numeric(sub_m[c_sub == "사이트"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
                jd_by_m[m] = int(round(float(pd.to_numeric(sub_m[c_sub == "전담"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
                sub_int = sub_m[c_sub == "내부업무"]
                if not sub_int.empty:
                    internal_hrs_by_m[m] = round(float(pd.to_numeric(sub_int["adj_support_hours"], errors="coerce").fillna(0).sum()), 2)
                    internal_amt_by_m[m] = int(round(float(pd.to_numeric(sub_int["adj_total_amount"], errors="coerce").fillna(0).sum())))
                    internal_desc_by_m[m] = _build_internal_task_summary(
                        sub_int,
                        include_author=is_team_summary,
                        max_items=6 if is_team_summary else None,
                    )

    sum_site_actual = sum(site_by_m[m] for m in actual_months)
    sum_jd_actual = sum(jd_by_m[m] for m in actual_months)
    sum_base_actual = sum_site_actual + sum_jd_actual
    sum_internal_h_actual = round(sum(internal_hrs_by_m[m] for m in actual_months), 2)
    sum_internal_amt_actual = sum(internal_amt_by_m[m] for m in actual_months)
    sum_total_actual = sum_base_actual + sum_internal_amt_actual
    avg_monthly = _excel_round_half_up(sum_base_actual / base_month_count) if base_month_count > 0 else 0

    base_by_m: Dict[int, int] = {}
    total_by_m: Dict[int, int] = {}
    for m in actual_months:
        base_by_m[m] = site_by_m[m] + jd_by_m[m]
        total_by_m[m] = base_by_m[m] + internal_amt_by_m[m]
    for m in forecast_months:
        base_by_m[m] = avg_monthly
        total_by_m[m] = avg_monthly + internal_amt_by_m[m]

    sum_forecast = sum(base_by_m[m] for m in forecast_months)
    grand_base = sum_base_actual + sum_forecast
    sum_internal_h_all = round(sum(internal_hrs_by_m[m] for m in months_in_period), 2)
    sum_internal_amt_all = sum(internal_amt_by_m[m] for m in months_in_period)
    grand_total_all = grand_base + sum_internal_amt_all

    b_val = int(annual_b_target) if annual_b_target and int(annual_b_target) > 0 else None
    c_val_cache: Any = _excel_round_half_up(b_val * 0.7) if b_val is not None else "-"
    f6_cache: Any = _excel_round_half_up(b_val / 12.0 * 1.1) if b_val is not None else "기준 미입력"

    ach_status_by_m: Dict[int, str] = {}
    if isinstance(f6_cache, int):
        for m in months_in_period:
            ach_status_by_m[m] = "달성" if total_by_m[m] >= f6_cache else "미달"
        ach_actual_cnt = sum(1 for m in actual_months if ach_status_by_m[m] == "달성")
        ach_all_cnt = sum(1 for m in months_in_period if ach_status_by_m[m] == "달성")
        miss_labels = [f"{m}월" for m in months_in_period if ach_status_by_m[m] == "미달"]
        h6_cache = f"{ach_all_cnt}회 달성"
        f6_man = f"{_excel_round_half_up(f6_cache / 10000):,}"
        if not miss_labels:
            j6_cache = f"전월 초과 달성 지표 월 {f6_man}만원 {ach_all_cnt}회 달성"
        else:
            j6_cache = f"{', '.join(miss_labels)} 제외 초과 달성 지표 월 {f6_man}만원 {ach_all_cnt}회 달성"
        sub_ach_cache = f"{ach_actual_cnt}회"
        tot_ach_cache = f"{ach_all_cnt}회"
    else:
        for m in months_in_period:
            ach_status_by_m[m] = "-"
        h6_cache = "-"
        j6_cache = "← E6 셀에 연 B기준(원) 입력 시 자동 집계"
        sub_ach_cache = "-"
        tot_ach_cache = "-"

    ds = detail_sheet_name
    d_end = detail_end_row
    author_cond = f',{ds}!$J$5:$J${d_end},"{author_filter}"' if author_filter else ""

    def _sumifs(sum_col: str, month_num: int, cat: str) -> str:
        return f'=SUMIFS({ds}!${sum_col}$5:${sum_col}${d_end},{ds}!$A$5:$A${d_end},{month_num},{ds}!$B$5:$B${d_end},"{cat}"{author_cond})'

    # 열 너비 설정
    col_widths = {"A": 2.5, "B": 22.0, "C": 17.0, "D": 15.0, "E": 17.0, "F": 14.0, "G": 17.0, "H": 17.0, "I": 12.0, "J": 46.0}
    for col_l, w in col_widths.items():
        col_0 = ord(col_l) - ord("A")
        ws.set_column(col_0, col_0, w)

    # 1-based 행 번호 헬퍼 (작성 시 -1 처리)
    ws.merge_range("B2:J2", target_title, fmt["title"])
    ws.set_row(1, 30)
    ws.merge_range("B3:J3", subtitle_line, fmt["subtitle"])
    ws.set_row(2, 22)

    # R5~R6 파라미터 블록 (row index 4, 5)
    param_headers = [
        (2, "시간당 단가 (원)"), (3, "월평균 기준월수"), (4, "연 C등급 기준 (70%)"),
        (5, "연 B등급 기준 (입력)"),
    ]
    for ci, txt in param_headers:
        ws.write(4, ci - 1, txt, fmt["param_hdr"])
    ws.merge_range("F5:G5", "월 초과달성 지표 (110%)", fmt["param_hdr"])
    ws.merge_range("H5:I5", "초과달성 횟수", fmt["param_hdr"])
    ws.write(4, 9, "S등급 초과달성 기준 (월 110% × 10회)", fmt["param_hdr"])
    ws.set_row(4, 22)

    ws.write(5, 1, hourly_rate, fmt["param_val"])
    ws.write(5, 2, base_month_count, fmt["param_val"])
    ws.write_formula(5, 3, '=IF(ISNUMBER(E6),ROUND(E6*0.7,0),"-")', fmt["param_val"], c_val_cache)
    ws.write(5, 4, b_val, fmt["param_input"])
    ws.merge_range("F6:G6", "", fmt["param_val"])
    ws.write_formula(5, 5, '=IF(ISNUMBER(E6),ROUND(E6/12*1.1,0),"기준 미입력")', fmt["param_val"], f6_cache)

    has_forecast = bool(forecast_months)
    tbl_header_banner_row = 21 if has_forecast else 14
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
        r_total = r_subtotal
        month_row_map = {m: actual_start_row + i for i, m in enumerate(actual_months)}
        ach_count_expr = f'COUNTIF(I{actual_start_row}:I{actual_end_row},"달성")'
        miss_count_expr = f'COUNTIF(I{actual_start_row}:I{actual_end_row},"미달")'

    miss_parts = "&".join(f'IF(I{month_row_map[m]}="미달","{m}월 ","")' for m in months_in_period)
    ws.merge_range("H6:I6", "", fmt["param_val"])
    ws.write_formula(5, 7, f'=IF(ISNUMBER(F6),{ach_count_expr}&"회 달성","-")', fmt["param_val"], h6_cache)
    j6_formula = (
        f'=IF(ISNUMBER(F6),'
        f'IF({miss_count_expr}=0,"전월 초과 달성 지표 월 "&TEXT(F6/10000,"#,##0")&"만원 "&{ach_count_expr}&"회 달성",'
        f'SUBSTITUTE(TRIM({miss_parts})," ",", ")&" 제외 초과 달성 지표 월 "&TEXT(F6/10000,"#,##0")&"만원 "&{ach_count_expr}&"회 달성"),'
        f'"← E6 셀에 연 B기준(원) 입력 시 자동 집계")'
    )
    ws.write_formula(5, 9, j6_formula, fmt["param_muted"], j6_cache)
    ws.set_row(5, 24)

    actual_span_txt = f"{actual_months[0]}~{actual_months[-1]}월" if len(actual_months) > 1 else f"{actual_months[0]}월"
    period_span_txt = f"{months_in_period[0]}~{months_in_period[-1]}월" if len(months_in_period) > 1 else f"{months_in_period[0]}월"

    def _style_section_bar(row_1: int, text: str):
        ws.merge_range(row_1 - 1, 1, row_1 - 1, 9, text, fmt["section"])
        ws.set_row(row_1 - 1, 22)

    def _write_kv_row(row_1: int, label: str, formula: str, val_cache: Any, note_val_or_formula: str, note_cache: Any = None, bold: bool = False):
        r0 = row_1 - 1
        ws.write(r0, 1, label, fmt["body_bold"] if bold else fmt["body"])
        ws.write_formula(r0, 2, formula, fmt["body_bold_num"] if bold else fmt["body_num"], val_cache)
        ws.merge_range(r0, 3, r0, 9, "", fmt["muted_bold"] if bold else fmt["muted"])
        if isinstance(note_val_or_formula, str) and note_val_or_formula.startswith("="):
            ws.write_formula(r0, 3, note_val_or_formula, fmt["muted_bold"] if bold else fmt["muted"], note_cache)
        else:
            ws.write(r0, 3, note_val_or_formula, fmt["muted_bold"] if bold else fmt["muted"])
        ws.set_row(r0, 20)

    _style_section_bar(8, f"■ {actual_span_txt} 실적 합계" if has_forecast else f"■ {year}년 {period_name}({period_span_txt}) 확정 실적 합계")
    _write_kv_row(
        9, "• 기존 매출 합계", f"=E{r_subtotal}", sum_base_actual,
        f'="월평균 "&TEXT(ROUND(C9/$C$6,0),"#,##0")&"원 (사이트 "&TEXT(C{r_subtotal},"#,##0")&"원 + 전담 "&TEXT(D{r_subtotal},"#,##0")&"원)"',
        f"월평균 {avg_monthly:,}원 (사이트 {sum_site_actual:,}원 + 전담 {sum_jd_actual:,}원)",
    )
    _write_kv_row(
        10, "• 내부업무 환산액", f"=G{r_subtotal}", sum_internal_amt_actual,
        f'="총 "&IF(F{r_subtotal}=INT(F{r_subtotal}),TEXT(F{r_subtotal},"#,##0"),TEXT(F{r_subtotal},"#,##0.##"))&"시간 × "&TEXT($B$6,"#,##0")&"원"',
        f"총 {_fmt_hours_text(sum_internal_h_actual)}시간 × {hourly_rate:,}원",
    )
    _write_kv_row(11, f"• {actual_span_txt} 합산 업적", "=C9+C10", sum_total_actual, "기존 매출 합계 + 내부업무 환산액", bold=True)

    if has_forecast:
        f_span_txt = f"{forecast_months[0]}~{forecast_months[-1]}월" if len(forecast_months) > 1 else f"{forecast_months[0]}월"
        _style_section_bar(12, f"■ {f_span_txt} 예상 실적 ({actual_span_txt} 월평균 기준)")
        if len(forecast_months) == 2:
            _write_kv_row(13, f"• {forecast_months[0]}월 예상 매출", f"=E{forecast_start_row}", avg_monthly, '=$C$6&"개월 월평균 기준"', f"{base_month_count}개월 월평균 기준")
            _write_kv_row(14, f"• {forecast_months[1]}월 예상 매출", f"=E{forecast_end_row}", avg_monthly, '=$C$6&"개월 월평균 기준"', f"{base_month_count}개월 월평균 기준")
            _write_kv_row(15, f"• {f_span_txt} 예상 합계", "=C13+C14", sum_forecast, f"{forecast_months[0]}월 예상 매출 + {forecast_months[1]}월 예상 매출", bold=True)
        else:
            _write_kv_row(13, "• 월별 예상 매출 (평균)", f"=E{forecast_start_row}", avg_monthly, '=$C$6&"개월 월평균 기준"', f"{base_month_count}개월 월평균 기준")
            r14_0 = 13
            ws.write(r14_0, 1, "• 예상 적용 개월수", fmt["body"])
            ws.write(r14_0, 2, len(forecast_months), fmt["body_num"])
            ws.merge_range(r14_0, 3, r14_0, 9, f"{f_span_txt} ({len(forecast_months)}개월)", fmt["muted"])
            ws.set_row(r14_0, 20)
            _write_kv_row(15, f"• {f_span_txt} 예상 합계", f"=SUM(E{forecast_start_row}:E{forecast_end_row})", sum_forecast, "잔여 월 예상 매출 합계", bold=True)

        _style_section_bar(16, f"■ 1~12월 {period_name} 총 합산")
        _write_kv_row(17, "• 기존/예상 매출 총합", "=C9+C15", grand_base, f"{actual_span_txt} 기존 매출 + {f_span_txt} 예상 합계")
        _write_kv_row(18, "• 내부업무 환산 총합", f"=G{r_total}", sum_internal_amt_all, f'="총 "&IF(F{r_total}=INT(F{r_total}),TEXT(F{r_total},"#,##0"),TEXT(F{r_total},"#,##0.##"))&"시간"', f"총 {_fmt_hours_text(sum_internal_h_all)}시간")
        _write_kv_row(19, "• 연간 총 업적 합계", "=C17+C18", grand_total_all, "연간 기존/예상 매출 총합 + 내부업무 환산 총합", bold=True)

    # 월별 상세 요약표
    _style_section_bar(tbl_header_banner_row, f"■ [월별 상세 요약표 ({period_span_txt}, {ds} 시트 자동 연동)]")
    tbl_cols = ["구분(월)", "기본매출(사이트)", "기본매출(전담)", "기본매출 소계", "내부업무(H)", "내부업무 환산액", "합산 업적", "초과달성", "내부업무 주요 내역"]
    for idx_c, h_txt in enumerate(tbl_cols, start=2):
        ws.write(tbl_hdr_row - 1, idx_c - 1, h_txt, fmt["tbl_hdr"])
    ws.set_row(tbl_hdr_row - 1, 24)

    for i, m in enumerate(actual_months):
        r = actual_start_row + i
        r0 = r - 1
        desc_txt, desc_lines = internal_desc_by_m[m]
        ws.write(r0, 1, f"{m}월", fmt["body_center"])
        ws.write_formula(r0, 2, _sumifs("W", m, "사이트"), fmt["body_num"], site_by_m[m])
        ws.write_formula(r0, 3, _sumifs("W", m, "전담"), fmt["body_num"], jd_by_m[m])
        ws.write_formula(r0, 4, f"=C{r}+D{r}", fmt["body_num"], base_by_m[m])
        ws.write_formula(r0, 5, _sumifs("V", m, "내부업무"), fmt["body_hrs"], internal_hrs_by_m[m])
        ws.write_formula(r0, 6, _sumifs("W", m, "내부업무"), fmt["body_num"], internal_amt_by_m[m])
        ws.write_formula(r0, 7, f"=E{r}+G{r}", fmt["body_num"], total_by_m[m])
        ws.write_formula(r0, 8, f'=IF(NOT(ISNUMBER($F$6)),"-",IF(H{r}>=$F$6,"달성","미달"))', fmt["body_center"], ach_status_by_m[m])
        ws.write(r0, 9, desc_txt, fmt["body_wrap"] if desc_txt != "-" else fmt["body"])
        ws.set_row(r0, max(20, min(140, 15 * desc_lines + 6)) if desc_txt != "-" else 20)

    # 실적 소계(또는 분기/반기 합계) 행
    sub_label = f"{actual_span_txt} 실적 소계" if has_forecast else f"{period_name} ({period_span_txt}) 합계"
    sub_r0 = r_subtotal - 1
    sub_center_fmt = fmt["sub_center"] if has_forecast else fmt["tot_center"]
    sub_num_fmt = fmt["sub_num"] if has_forecast else fmt["tot_num"]
    sub_hrs_fmt = fmt["sub_hrs"] if has_forecast else fmt["tot_hrs"]
    sub_left_fmt = fmt["sub_left"] if has_forecast else fmt["tot_left"]

    ws.write(sub_r0, 1, sub_label, sub_center_fmt)
    ws.write_formula(sub_r0, 2, f"=SUM(C{actual_start_row}:C{actual_end_row})", sub_num_fmt, sum_site_actual)
    ws.write_formula(sub_r0, 3, f"=SUM(D{actual_start_row}:D{actual_end_row})", sub_num_fmt, sum_jd_actual)
    ws.write_formula(sub_r0, 4, f"=SUM(E{actual_start_row}:E{actual_end_row})", sub_num_fmt, sum_base_actual)
    ws.write_formula(sub_r0, 5, f"=SUM(F{actual_start_row}:F{actual_end_row})", sub_hrs_fmt, sum_internal_h_actual)
    ws.write_formula(sub_r0, 6, f"=SUM(G{actual_start_row}:G{actual_end_row})", sub_num_fmt, sum_internal_amt_actual)
    ws.write_formula(sub_r0, 7, f"=SUM(H{actual_start_row}:H{actual_end_row})", sub_num_fmt, sum_total_actual)
    ws.write_formula(sub_r0, 8, f'=IF(ISNUMBER($F$6),COUNTIF(I{actual_start_row}:I{actual_end_row},"달성")&"회","-")', sub_center_fmt, sub_ach_cache)
    ws.write_formula(
        sub_r0, 9,
        f'="월평균 기본매출: "&TEXT(ROUND(E{r_subtotal}/$C$6,0),"#,##0")&"원 ("&$C$6&"개월 기준)"',
        sub_left_fmt,
        f"월평균 기본매출: {avg_monthly:,}원 ({base_month_count}개월 기준)",
    )
    ws.set_row(sub_r0, 22)

    if has_forecast:
        f_span_txt = f"{forecast_months[0]}~{forecast_months[-1]}월" if len(forecast_months) > 1 else f"{forecast_months[0]}월"
        for i, m in enumerate(forecast_months):
            r = forecast_start_row + i
            r0 = r - 1
            ws.write(r0, 1, f"{m}월 (예상)", fmt["fc_center"])
            ws.write(r0, 2, "-", fmt["fc_center"])
            ws.write(r0, 3, "-", fmt["fc_center"])
            ws.write_formula(r0, 4, f"=ROUND($E${r_subtotal}/$C$6,0)", fmt["fc_num"], avg_monthly)
            ws.write_formula(r0, 5, _sumifs("V", m, "내부업무"), fmt["fc_hrs"], internal_hrs_by_m[m])
            ws.write_formula(r0, 6, _sumifs("W", m, "내부업무"), fmt["fc_num"], internal_amt_by_m[m])
            ws.write_formula(r0, 7, f"=E{r}+G{r}", fmt["fc_num"], total_by_m[m])
            ws.write_formula(r0, 8, f'=IF(NOT(ISNUMBER($F$6)),"-",IF(H{r}>=$F$6,"달성","미달"))', fmt["fc_center"], ach_status_by_m[m])
            ws.write_formula(r0, 9, '=$C$6&"개월 월평균 예상매출 적용"', fmt["fc_left"], f"{base_month_count}개월 월평균 예상매출 적용")
            ws.set_row(r0, 20)

        tot_r0 = r_total - 1
        ws.write(tot_r0, 1, "1~12월 연간 합계", fmt["tot_center"])
        ws.write_formula(tot_r0, 2, f"=C{r_subtotal}", fmt["tot_num"], sum_site_actual)
        ws.write_formula(tot_r0, 3, f"=D{r_subtotal}", fmt["tot_num"], sum_jd_actual)
        ws.write_formula(tot_r0, 4, f"=E{r_subtotal}+SUM(E{forecast_start_row}:E{forecast_end_row})", fmt["tot_num"], grand_base)
        ws.write_formula(tot_r0, 5, f"=F{r_subtotal}+SUM(F{forecast_start_row}:F{forecast_end_row})", fmt["tot_hrs"], sum_internal_h_all)
        ws.write_formula(tot_r0, 6, f"=G{r_subtotal}+SUM(G{forecast_start_row}:G{forecast_end_row})", fmt["tot_num"], sum_internal_amt_all)
        ws.write_formula(tot_r0, 7, f"=E{r_total}+G{r_total}", fmt["tot_num"], grand_total_all)
        ws.write_formula(tot_r0, 8, f'=IF(ISNUMBER($F$6),{ach_count_expr}&"회","-")', fmt["tot_center"], tot_ach_cache)
        ws.write(tot_r0, 9, f"연간 총 업적 ({actual_span_txt} 실적 + {f_span_txt} 예상 + 내부업무)", fmt["tot_left"])
        ws.set_row(tot_r0, 24)

    cur_r = r_total + 2

    # 팀 요약일 경우 팀원별 실적 비교표 블록 추가
    if team_members_meta:
        _style_section_bar(cur_r, f"■ [소속 팀원별 실적 비교표 ({period_span_txt}, {ds} 시트 자동 연동)]")
        cur_r += 1
        member_hdrs = ["팀원명", "직급", "사이트 매출", "전담 매출", "기본매출 합계", "내부업무(H)", "내부업무 환산액", "합산 업적", "팀 내 비중(%)"]
        for idx_c, h_txt in enumerate(member_hdrs, start=2):
            ws.write(cur_r - 1, idx_c - 1, h_txt, fmt["tbl_hdr"])
        ws.set_row(cur_r - 1, 23)
        m_start = cur_r + 1
        m_end = m_start + len(team_members_meta) - 1
        m_sum_row = m_end + 1

        team_site_tot = 0
        team_jd_tot = 0
        team_int_h_tot = 0.0
        team_int_amt_tot = 0
        member_calcs: List[Tuple[int, int, int, float, int, int]] = []
        for member in team_members_meta:
            m_name = member["name"]
            if not df_calc.empty:
                sub_w = df_calc[df_calc["author_name"] == m_name]
                cat_w = sub_w["fee_category"] if "fee_category" in sub_w.columns else pd.Series("사이트", index=sub_w.index)
                ms = int(round(float(pd.to_numeric(sub_w[cat_w == "사이트"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
                mj = int(round(float(pd.to_numeric(sub_w[cat_w == "전담"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
                mi_h = round(float(pd.to_numeric(sub_w[cat_w == "내부업무"]["adj_support_hours"], errors="coerce").fillna(0).sum()), 2)
                mi_amt = int(round(float(pd.to_numeric(sub_w[cat_w == "내부업무"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
            else:
                ms, mj, mi_h, mi_amt = 0, 0, 0.0, 0
            mb = ms + mj
            mt = mb + mi_amt
            team_site_tot += ms
            team_jd_tot += mj
            team_int_h_tot = round(team_int_h_tot + mi_h, 2)
            team_int_amt_tot += mi_amt
            member_calcs.append((ms, mj, mb, mi_h, mi_amt, mt))
        team_grand_tot = team_site_tot + team_jd_tot
        team_total_ach = team_grand_tot + team_int_amt_tot

        for m_idx, member in enumerate(team_members_meta):
            mr = m_start + m_idx
            mr0 = mr - 1
            m_name = member["name"]
            ms, mj, mb, mi_h, mi_amt, mt = member_calcs[m_idx]
            share_val = (mt / team_total_ach) if team_total_ach > 0 else 0.0

            ws.write(mr0, 1, m_name, fmt["body_center"])
            ws.write(mr0, 2, member.get("job_title", ""), fmt["body_center"])
            ws.write_formula(mr0, 3, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"사이트")', fmt["body_num"], ms)
            ws.write_formula(mr0, 4, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"전담")', fmt["body_num"], mj)
            ws.write_formula(mr0, 5, f"=D{mr}+E{mr}", fmt["body_num"], mb)
            ws.write_formula(mr0, 6, f'=SUMIFS({ds}!$V$5:$V${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"내부업무")', fmt["body_hrs"], mi_h)
            ws.write_formula(mr0, 7, f'=SUMIFS({ds}!$W$5:$W${d_end},{ds}!$J$5:$J${d_end},"{m_name}",{ds}!$B$5:$B${d_end},"내부업무")', fmt["body_num"], mi_amt)
            ws.write_formula(mr0, 8, f"=F{mr}+H{mr}", fmt["body_num"], mt)
            ws.write_formula(mr0, 9, f"=IF($I${m_sum_row}>0,I{mr}/$I${m_sum_row},0)", fmt["pct"], share_val)
            ws.set_row(mr0, 20)

        msum0 = m_sum_row - 1
        ws.write(msum0, 1, f"팀 합계 ({len(team_members_meta)}명)", fmt["tot_center"])
        ws.write(msum0, 2, "-", fmt["tot_center"])
        ws.write_formula(msum0, 3, f"=SUM(D{m_start}:D{m_end})", fmt["tot_num"], team_site_tot)
        ws.write_formula(msum0, 4, f"=SUM(E{m_start}:E{m_end})", fmt["tot_num"], team_jd_tot)
        ws.write_formula(msum0, 5, f"=SUM(F{m_start}:F{m_end})", fmt["tot_num"], team_grand_tot)
        ws.write_formula(msum0, 6, f"=SUM(G{m_start}:G{m_end})", fmt["tot_hrs"], team_int_h_tot)
        ws.write_formula(msum0, 7, f"=SUM(H{m_start}:H{m_end})", fmt["tot_num"], team_int_amt_tot)
        ws.write_formula(msum0, 8, f"=SUM(I{m_start}:I{m_end})", fmt["tot_num"], team_total_ach)
        ws.write_formula(msum0, 9, f"=SUM(J{m_start}:J{m_end})", fmt["tot_pct"], 1.0 if team_total_ach > 0 else 0.0)
        ws.set_row(msum0, 22)
        cur_r = m_sum_row + 2

    # 직급별 평가 기준 및 참고 사항
    _style_section_bar(cur_r, "■ 직급별 평가 기준 및 참고 사항")
    r_crit1 = cur_r + 1
    r_crit2 = cur_r + 2
    r_crit3 = cur_r + 3
    r_crit4 = cur_r + 4

    if b_val is not None and isinstance(c_val_cache, int) and isinstance(f6_cache, int):
        crit1_cache = (
            f"{subject_label}: {_excel_round_half_up(c_val_cache/10000):,}미만(D)/"
            f"{_excel_round_half_up(c_val_cache/10000):,}(C)/{_excel_round_half_up(b_val/10000):,}(B)  "
            f"[초과 달성 지표 : 월 {_excel_round_half_up(f6_cache/10000):,}만원]"
        )
    else:
        crit1_cache = f"{subject_label} 기준 미입력 — 상단 E6 셀에 연 B기준 금액(원) 입력 시 D/C/B 및 월 초과 달성 지표가 자동 표시됩니다."

    for rr in (r_crit1, r_crit2, r_crit3, r_crit4):
        ws.merge_range(rr - 1, 2, rr - 1, 9, "", fmt["body"])
        ws.set_row(rr - 1, 21)

    ws.write(r_crit1 - 1, 1, "달성 기준", fmt["body_bold"])
    ws.write_formula(
        r_crit1 - 1, 2,
        f'=IF(ISNUMBER($E$6),"{subject_label}: "&TEXT($D$6/10000,"#,##0")&"미만(D)/"&TEXT($D$6/10000,"#,##0")&"(C)/"&TEXT($E$6/10000,"#,##0")&"(B)  [초과 달성 지표 : 월 "&TEXT($F$6/10000,"#,##0")&"만원]",'
        f'"{subject_label} 기준 미입력 — 상단 E6 셀에 연 B기준 금액(원) 입력 시 D/C/B 및 월 초과 달성 지표가 자동 표시됩니다.")',
        fmt["body"], crit1_cache,
    )
    ws.write(r_crit2 - 1, 1, "S등급 초과달성 기준", fmt["body_bold"])
    ws.write(r_crit2 - 1, 2, "S: [초과 달성 기준 — 직급별 달성 금액 110% 초과 달성 10회]", fmt["body"])
    ws.write(r_crit3 - 1, 1, "초과 달성 현황", fmt["body_bold"])
    ws.write_formula(r_crit3 - 1, 2, "=J6", fmt["body_bold"], j6_cache)
    ws.write(r_crit4 - 1, 1, "데이터 기준 / 비고", fmt["body_bold"])
    ws.write(
        r_crit4 - 1, 2,
        note_source_text or f"• 원본 출처: DB 적재 {year}년 {period_span_txt} 기술지원료(사이트 + 전담 + 내부업무) 기준  • 추가 연차·교육 등은 [{ds}] 하단에 수동 입력 시 자동 합산",
        fmt["muted"],
    )

    # 하단 메신저/보고용 텍스트 서식 상세 요약 (모든 TEXT 수식에 사전 포맷 문자열 cache 기록)
    cur_r = r_crit4 + 2
    _style_section_bar(cur_r, "■ [이미지 서식 상세 요약 (메신저/보고용 — 수식 자동 연동)]")
    cur_r += 1

    def _msg_line(row_1: int, text_or_formula: str, cache_val: Any = None, bold: bool = False):
        r0 = row_1 - 1
        cell_fmt = fmt["msg_bold"] if bold else fmt["msg"]
        ws.merge_range(r0, 1, r0, 9, "", cell_fmt)
        if text_or_formula.startswith("="):
            ws.write_formula(r0, 1, text_or_formula, cell_fmt, cache_val)
        else:
            ws.write(r0, 1, text_or_formula, cell_fmt)
        ws.set_row(r0, 19)

    _msg_line(cur_r, target_title, bold=True)
    cur_r += 2
    _msg_line(cur_r, f"■ {actual_span_txt} 실적 합계", bold=True)
    cur_r += 1
    _msg_line(
        cur_r,
        '="• 기존 매출 합계: "&TEXT(C9,"#,##0")&"원 (월평균 "&TEXT(ROUND(C9/$C$6,0),"#,##0")&"원)"',
        f"• 기존 매출 합계: {sum_base_actual:,}원 (월평균 {avg_monthly:,}원)",
    )
    cur_r += 1
    _msg_line(
        cur_r,
        f'="• 내부업무 환산액: "&TEXT(C10,"#,##0")&"원 (총 "&IF(F{r_subtotal}=INT(F{r_subtotal}),TEXT(F{r_subtotal},"#,##0"),TEXT(F{r_subtotal},"#,##0.##"))&"시간 × "&TEXT($B$6,"#,##0")&"원)"',
        f"• 내부업무 환산액: {sum_internal_amt_actual:,}원 (총 {_fmt_hours_text(sum_internal_h_actual)}시간 × {hourly_rate:,}원)",
    )
    cur_r += 1
    _msg_line(
        cur_r,
        f'="• {actual_span_txt} 합산 업적: "&TEXT(C11,"#,##0")&"원"',
        f"• {actual_span_txt} 합산 업적: {sum_total_actual:,}원",
        bold=True,
    )
    cur_r += 2

    if has_forecast:
        f_span_txt = f"{forecast_months[0]}~{forecast_months[-1]}월" if len(forecast_months) > 1 else f"{forecast_months[0]}월"
        _msg_line(cur_r, f"■ {f_span_txt} 예상 실적 ({actual_span_txt} 월평균 기준)", bold=True)
        cur_r += 1
        for m in forecast_months:
            mr = month_row_map[m]
            _msg_line(cur_r, f'="• {m}월 예상 매출: "&TEXT(E{mr},"#,##0")&"원"', f"• {m}월 예상 매출: {avg_monthly:,}원")
            cur_r += 1
        _msg_line(
            cur_r,
            f'="• {f_span_txt} 예상 합계: "&TEXT(C15,"#,##0")&"원"',
            f"• {f_span_txt} 예상 합계: {sum_forecast:,}원",
            bold=True,
        )
        cur_r += 2

        _msg_line(cur_r, f"■ 1~12월 {period_name} 총 합산", bold=True)
        cur_r += 1
        _msg_line(cur_r, '="• 기존/예상 매출 총합: "&TEXT(C17,"#,##0")&"원"', f"• 기존/예상 매출 총합: {grand_base:,}원")
        cur_r += 1
        _msg_line(
            cur_r,
            f'="• 내부업무 환산 총합: "&TEXT(C18,"#,##0")&"원 ("&IF(F{r_total}=INT(F{r_total}),TEXT(F{r_total},"#,##0"),TEXT(F{r_total},"#,##0.##"))&"시간)"',
            f"• 내부업무 환산 총합: {sum_internal_amt_all:,}원 ({_fmt_hours_text(sum_internal_h_all)}시간)",
        )
        cur_r += 1
        _msg_line(cur_r, '="• 연간 총 업적 합계: "&TEXT(C19,"#,##0")&"원"', f"• 연간 총 업적 합계: {grand_total_all:,}원", bold=True)
        cur_r += 2

    _msg_line(cur_r, "[월별 상세 내역 (매출 / 내부업무 구분)]", bold=True)
    cur_r += 2
    for m in months_in_period:
        mr = month_row_map[m]
        is_fc = m in forecast_months
        m_title = f"{m}월 (예상)" if is_fc else f"{m}월"
        m_rev_label = "예상매출" if is_fc else "기본매출"
        m_rev_suffix = f" ({actual_span_txt} 평균)" if is_fc else ""
        m_amt = base_by_m[m]
        m_tot_amt = total_by_m[m]
        m_int_h = internal_hrs_by_m[m]
        m_int_amt = internal_amt_by_m[m]
        _msg_line(cur_r, f'="[{m_title}] 합산 업적: "&TEXT(H{mr},"#,##0")&"원"', f"[{m_title}] 합산 업적: {m_tot_amt:,}원", bold=True)
        _msg_line(cur_r + 1, f'="• {m_rev_label}: "&TEXT(E{mr},"#,##0")&"원{m_rev_suffix}"', f"• {m_rev_label}: {m_amt:,}원{m_rev_suffix}")
        _msg_line(cur_r + 2, f'="• 내부업무: "&TEXT(G{mr},"#,##0")&"원 (총 "&IF(F{mr}=INT(F{mr}),TEXT(F{mr},"#,##0"),TEXT(F{mr},"#,##0.##"))&"시간)"', f"• 내부업무: {m_int_amt:,}원 (총 {_fmt_hours_text(m_int_h)}시간)")
        cur_r += 4

    _msg_line(cur_r, f"=C{r_crit1}", crit1_cache)
    _msg_line(cur_r + 1, f"=C{r_crit2}", "S: [초과 달성 기준 — 직급별 달성 금액 110% 초과 달성 10회]")
    _msg_line(cur_r + 2, f"=C{r_crit3}", j6_cache, bold=True)


def _write_detail_sheet_xw(
    wb: xlsxwriter.Workbook,
    fmt: Dict[str, Any],
    sheet_title: str,
    df_detail: pd.DataFrame,
    header_label: str,
    detail_end_row: int,
    default_author_info: Optional[Dict[str, Any]] = None,
):
    """[전체내역] 시트 생성 (A~X 24열 + 하단 20행 수동 내부업무 입력 영역)"""
    ws = wb.add_worksheet(sheet_title)

    row_count = len(df_detail) if df_detail is not None else 0
    manual_rows = 20
    data_start = 5
    data_end = detail_end_row

    # 3행 요약 사전 계산
    site_sum = 0
    jd_sum = 0
    int_h_sum = 0.0
    int_amt_sum = 0
    adj_h_sum = 0.0
    adj_amt_sum = 0
    if df_detail is not None and not df_detail.empty:
        cat_col = df_detail["fee_category"] if "fee_category" in df_detail.columns else pd.Series("사이트", index=df_detail.index)
        site_sum = int(round(float(pd.to_numeric(df_detail[cat_col == "사이트"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
        jd_sum = int(round(float(pd.to_numeric(df_detail[cat_col == "전담"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
        int_h_sum = round(float(pd.to_numeric(df_detail[cat_col == "내부업무"]["adj_support_hours"], errors="coerce").fillna(0).sum()), 2)
        int_amt_sum = int(round(float(pd.to_numeric(df_detail[cat_col == "내부업무"]["adj_total_amount"], errors="coerce").fillna(0).sum())))
        adj_h_sum = round(float(pd.to_numeric(df_detail["adj_support_hours"], errors="coerce").fillna(0).sum()), 2)
        adj_amt_sum = int(round(float(pd.to_numeric(df_detail["adj_total_amount"], errors="coerce").fillna(0).sum())))

    ws.merge_range("A1:X1", header_label, fmt["title"])
    ws.set_row(0, 28)

    ws.merge_range(
        "A2:X2",
        f"※ 원본 데이터 {row_count:,}건입니다. 추후 연차·교육 등 내부업무 추가 시 맨 아래 연한 점선 행에 "
        "[정산월(숫자) / 구분='내부업무' / 작업명 / 조정공수(시간)]을 입력하면 요약 시트에 자동 합산됩니다.",
        fmt["subtitle"],
    )
    ws.set_row(1, 21)

    ws.write(2, 0, "전체 요약", fmt["body_bold"])
    ws.write_formula(2, 1, f'=COUNTA(B{data_start}:B{data_end})&"건"', fmt["body_bold"], f"{row_count:,}건")
    ws.merge_range("C3:U3", "", fmt["body_bold"])
    ws.write_formula(
        2, 2,
        f'="사이트: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"사이트"),"#,##0")&"원  |  "'
        f'&"전담: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"전담"),"#,##0")&"원  |  "'
        f'&"내부업무: "&TEXT(SUMIFS(W{data_start}:W{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0")&"원 ("'
        f'&IF(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무")=INT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무")),'
        f'TEXT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0"),'
        f'TEXT(SUMIFS(V{data_start}:V{data_end},B{data_start}:B{data_end},"내부업무"),"#,##0.##"))&"시간)"',
        fmt["body_bold"],
        f"사이트: {site_sum:,}원  |  전담: {jd_sum:,}원  |  내부업무: {int_amt_sum:,}원 ({_fmt_hours_text(int_h_sum)}시간)",
    )
    ws.write_formula(2, 21, f"=SUM(V{data_start}:V{data_end})", fmt["sub_hrs"], adj_h_sum)
    ws.write_formula(2, 22, f"=SUM(W{data_start}:W{data_end})", fmt["sub_num"], adj_amt_sum)
    ws.write(2, 23, "", fmt["body_bold"])
    ws.set_row(2, 22)

    for col_i, h_text in enumerate(DETAIL_HEADERS_24):
        ws.write(3, col_i, h_text, fmt["tbl_hdr"])
    ws.set_row(3, 24)

    cur_row = data_start
    if df_detail is not None and not df_detail.empty:
        for _, r in df_detail.iterrows():
            r0 = cur_row - 1
            cat = str(r.get("fee_category") or "사이트").strip()
            month_num = int(r.get("month_num") or str(r.get("billing_ym", ""))[5:7] or 1)
            unit_or_cnt: Any = str(r.get("support_unit") or "").strip() if cat == "전담" else int(r.get("task_count") or 0)
            if cat == "전담" and not unit_or_cnt:
                unit_or_cnt = int(r.get("task_count") or 1)

            raw_mult = r.get("rate_multiplier")
            mult_val = float(raw_mult) if raw_mult not in (None, "") and not pd.isna(raw_mult) else None
            end_date_val = str(r.get("end_date") or "").strip() or None
            dept_disp = str(r.get("resolved_team") or r.get("author_dept") or "").strip()

            row_vals = [
                month_num, cat, cat, str(r.get("row_seq") or ""), "",
                str(r.get("site_name") or ""), str(r.get("sales_dept") or ""), str(r.get("sales_rep") or ""),
                dept_disp, str(r.get("author_name") or ""), str(r.get("job_title") or ""), str(r.get("grade") or ""),
                int(round(float(r.get("unit_price") or 0))),
                str(r.get("support_type") or ""), str(r.get("task_name") or ""),
                str(r.get("work_date") or ""), end_date_val,
                round(float(r.get("support_hours") or 0.0), 2),
                unit_or_cnt,
                int(round(float(r.get("total_amount") or 0))),
                mult_val,
                round(float(r.get("adj_support_hours") or 0.0), 2),
                int(round(float(r.get("adj_total_amount") or 0))),
                str(r.get("note") or ""),
            ]
            for c_0, val in enumerate(row_vals):
                c_1 = c_0 + 1
                if c_1 in (1, 2, 3, 4, 11, 12, 16, 17, 19):
                    ws.write(r0, c_0, val, fmt["body_center"])
                elif c_1 in (13, 20, 23):
                    ws.write(r0, c_0, val, fmt["body_num"])
                elif c_1 in (18, 21, 22):
                    ws.write(r0, c_0, val, fmt["body_hrs"])
                else:
                    ws.write(r0, c_0, val, fmt["body"])
            cur_row += 1

    # 하단 수동 내부업무 입력 영역
    b0 = cur_row - 1
    ws.merge_range(
        b0, 0, b0, 23,
        "▼ 추후 추가 내부업무(연차·교육·강연 등) 수동 입력 영역 — [정산월(1~12), 구분='내부업무', 작업명, 작업일, 조정공수(시간)] 입력 시 요약 시트 자동 반영",
        fmt["det_banner"],
    )
    ws.set_row(b0, 20)

    def_info = default_author_info or {}
    def_rate = def_info.get("hourly_rate", 0) or None
    for offset in range(1, manual_rows + 1):
        mr = cur_row + offset
        mr0 = mr - 1
        for c_0 in range(24):
            ws.write(mr0, c_0, None, fmt["manual"])
        ws.write(mr0, 8, def_info.get("team", ""), fmt["manual"])
        ws.write(mr0, 9, def_info.get("name", ""), fmt["manual"])
        ws.write(mr0, 10, def_info.get("job_title", ""), fmt["manual"])
        ws.write(mr0, 11, def_info.get("grade", ""), fmt["manual"])
        ws.write(mr0, 12, def_rate, fmt["manual_num"])
        ws.write_formula(
            mr0, 22,
            f'=IF(AND(B{mr}<>"",ISNUMBER(V{mr}),ISNUMBER(M{mr})),ROUND(V{mr}*M{mr},0),"")',
            fmt["manual_num"], "",
        )

    col_widths = {
        "A": 8.0, "B": 10.0, "C": 10.0, "D": 10.0, "E": 13.0, "F": 22.0,
        "G": 15.0, "H": 14.0, "I": 13.0, "J": 10.0, "K": 8.0, "L": 9.0,
        "M": 11.0, "N": 24.0, "O": 44.0, "P": 13.0, "Q": 13.0, "R": 12.0,
        "S": 10.0, "T": 13.0, "U": 11.0, "V": 12.0, "W": 15.0, "X": 28.0,
    }
    for col_l, width in col_widths.items():
        col_0 = ord(col_l) - ord("A")
        ws.set_column(col_0, col_0, width)
    ws.freeze_panes(4, 0)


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

    resolved_team = resolve_worker_team(
        author_name,
        str(df_period["author_dept"].iloc[0]) if not df_period.empty else "",
        team_mappings,
    )
    jt_s = df_period["job_title"].replace("", pd.NA).dropna() if not df_period.empty else pd.Series(dtype=str)
    gr_s = df_period["grade"].replace("", pd.NA).dropna() if not df_period.empty else pd.Series(dtype=str)
    job_title = str(jt_s.iloc[0]) if not jt_s.empty else ""
    grade = str(gr_s.iloc[0]) if not gr_s.empty else ""
    hourly_rate = int(hourly_rate_override) if hourly_rate_override and int(hourly_rate_override) > 0 else resolve_worker_hourly_rate(
        df_period, job_title=job_title, hourly_rates=hourly_rates
    )

    period_name = PERIOD_LABELS.get(period_key, period_key)
    span_txt = f"{months_in_period[0]}~{min(max_loaded_month, months_in_period[-1]) if (period_key == 'annual' and max_loaded_month > 0) else months_in_period[-1]}월"
    display_person = f"{author_name} {job_title}".strip()

    detail_end_row = max(5 + len(df_period) + 20 + 50, 1000)

    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    wb.set_calc_mode("auto")
    fmt = _build_formats(wb)

    # 1. [업적요약] 시트 먼저 작성 (수식 + 계산값 동시 저장)
    _write_summary_sheet_xw(
        wb=wb,
        fmt=fmt,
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
        df_scope=df_period,
        author_filter=None,
    )

    # 2. [전체내역] 시트 작성
    _write_detail_sheet_xw(
        wb=wb,
        fmt=fmt,
        sheet_title="전체내역",
        df_detail=df_period,
        header_label=f"[전체 지원 내역] — {display_person} ({resolved_team} / {year}년 {span_txt})",
        detail_end_row=detail_end_row,
        default_author_info={
            "team": resolved_team,
            "name": author_name,
            "job_title": job_title,
            "grade": grade,
            "hourly_rate": hourly_rate,
        },
    )

    wb.close()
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

    members_meta: List[Dict[str, Any]] = []
    if not df_period.empty:
        grouped_authors = (
            df_period.groupby("author_name", as_index=False)["adj_total_amount"]
            .sum()
            .sort_values("adj_total_amount", ascending=False)
        )
        for a_name in grouped_authors["author_name"].tolist():
            sub = df_period[df_period["author_name"] == a_name]
            jt_s = sub["job_title"].replace("", pd.NA).dropna()
            gr_s = sub["grade"].replace("", pd.NA).dropna()
            jt = str(jt_s.iloc[0]) if not jt_s.empty else ""
            gr = str(gr_s.iloc[0]) if not gr_s.empty else ""
            rate = resolve_worker_hourly_rate(sub, job_title=jt, hourly_rates=hourly_rates)
            members_meta.append({"name": a_name, "job_title": jt, "grade": gr, "hourly_rate": rate})

    avg_team_rate = (
        int(round(sum(m["hourly_rate"] for m in members_meta) / len(members_meta)))
        if members_meta
        else 65000
    )

    period_name = PERIOD_LABELS.get(period_key, period_key)
    span_txt = f"{months_in_period[0]}~{min(max_loaded_month, months_in_period[-1]) if (period_key == 'annual' and max_loaded_month > 0) else months_in_period[-1]}월"
    detail_end_row = max(5 + len(df_period) + 20 + 50, 1000)

    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True})
    wb.set_calc_mode("auto")
    fmt = _build_formats(wb)

    used_titles = set()
    team_summary_title = _sanitize_sheet_title("팀_업적요약", used_titles)
    member_titles = [_sanitize_sheet_title(f"{m['name']}_요약", used_titles) for m in members_meta]
    detail_title = _sanitize_sheet_title("전체내역", used_titles)

    _write_summary_sheet_xw(
        wb=wb,
        fmt=fmt,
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
        df_scope=df_period,
        author_filter=None,
        team_members_meta=members_meta,
    )

    for member, m_title in zip(members_meta, member_titles):
        m_name = member["name"]
        m_person = f"{m_name} {member['job_title']}".strip()
        _write_summary_sheet_xw(
            wb=wb,
            fmt=fmt,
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
            df_scope=df_period,
            author_filter=m_name,
        )

    _write_detail_sheet_xw(
        wb=wb,
        fmt=fmt,
        sheet_title=detail_title,
        df_detail=df_period,
        header_label=f"[전체 지원 내역] — {team_name} ({len(members_meta)}명 / {year}년 {span_txt})",
        detail_end_row=detail_end_row,
        default_author_info={"team": team_name, "name": "", "job_title": "", "grade": "", "hourly_rate": avg_team_rate},
    )

    wb.close()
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


def build_team_author_groups(
    df_year: pd.DataFrame,
    team_mappings: Optional[Dict[str, str]] = None,
    ordered_teams: Optional[List[str]] = None,
) -> Dict[str, List[str]]:
    """
    연도 데이터에서 실적이 존재하는 작성자를 팀별로 묶어
    드랍다운용 팀 프리셋 매핑({'🏢 [팀] 기술1팀 (8명)': ['강성민', ...]}) 반환.
    """
    if df_year is None or df_year.empty:
        return {}

    non_persons = {"", "공통", "(비어 있음)", "nan", "None", "-"}
    work = df_year.copy()
    work["author_name"] = work["author_name"].fillna("").astype(str).str.strip()
    work = work[~work["author_name"].isin(non_persons)]
    if work.empty:
        return {}

    by_norm_key: Dict[str, Dict[str, Any]] = {}
    for a_name in sorted(work["author_name"].unique()):
        sub = work[work["author_name"] == a_name]
        raw_dept = str(sub["author_dept"].iloc[0]) if ("author_dept" in sub.columns and not sub.empty) else ""
        resolved = resolve_worker_team(a_name, raw_dept, team_mappings)
        if not resolved or resolved in ("미지정", "미배정"):
            continue
        t_key = normalize_team_key(resolved)
        if t_key not in by_norm_key:
            by_norm_key[t_key] = {"display": resolved, "members": []}
        by_norm_key[t_key]["members"].append(a_name)

    order_rank: Dict[str, int] = {}
    if ordered_teams:
        for idx, t_name in enumerate(ordered_teams):
            order_rank.setdefault(normalize_team_key(t_name), idx)

    sorted_items = sorted(
        by_norm_key.items(),
        key=lambda kv: (order_rank.get(kv[0], 9999), kv[1]["display"]),
    )

    result: Dict[str, List[str]] = {}
    for _, info in sorted_items:
        members = sorted(set(info["members"]))
        if not members:
            continue
        compact_name = re.sub(r"\s+", "", info["display"])
        label = f"🏢 [팀] {compact_name} ({len(members)}명)"
        result[label] = members
    return result


def expand_selected_author_tokens(
    selected_tokens: List[str],
    team_author_map: Dict[str, List[str]],
) -> Tuple[List[str], List[str]]:
    """
    드랍다운 선택 토큰(팀 프리셋 + 개별 이름)을 중복 없는 작성자 실명 목록과 선택 팀명 목록으로 전개.
    """
    expanded: List[str] = []
    seen = set()
    picked_teams: List[str] = []

    for tok in selected_tokens or []:
        if tok in team_author_map:
            m_clean = re.match(r"^🏢\s*\[팀\]\s*(.+?)\s*\(\d+명\)$", tok)
            picked_teams.append(m_clean.group(1) if m_clean else tok)
            for member in team_author_map[tok]:
                if member not in seen:
                    seen.add(member)
                    expanded.append(member)
        else:
            name = str(tok or "").strip()
            if name and name not in seen:
                seen.add(name)
                expanded.append(name)

    return sorted(expanded), picked_teams
