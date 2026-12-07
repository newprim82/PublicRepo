import io
import re
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd

from ..common.time_utils import get_current_kst_time


KOREAN_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")

TECH_SUPPORT_FEE_DDL = """-- 기술지원료 사이트별 월간 정산 내역 테이블 (worktime_tech_support_fees)
CREATE TABLE IF NOT EXISTS public.worktime_tech_support_fees (
    id BIGSERIAL PRIMARY KEY,
    billing_ym VARCHAR(7) NOT NULL,
    row_seq INTEGER NOT NULL,
    site_name TEXT NOT NULL,
    sales_dept VARCHAR(100) DEFAULT '',
    sales_rep VARCHAR(100) DEFAULT '',
    author_dept VARCHAR(100) DEFAULT '',
    author_name VARCHAR(100) DEFAULT '',
    job_title VARCHAR(50) DEFAULT '',
    grade VARCHAR(50) DEFAULT '',
    unit_price BIGINT DEFAULT 0,
    support_type VARCHAR(150) DEFAULT '',
    task_name TEXT DEFAULT '',
    work_date DATE NOT NULL,
    work_weekday VARCHAR(10) NOT NULL,
    support_hours NUMERIC(10, 2) DEFAULT 0,
    task_count INTEGER DEFAULT 0,
    total_amount BIGINT DEFAULT 0,
    adj_support_hours NUMERIC(10, 2) DEFAULT 0,
    adj_task_count INTEGER DEFAULT 0,
    adj_total_amount BIGINT DEFAULT 0,
    note TEXT DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (billing_ym, row_seq)
);

CREATE INDEX IF NOT EXISTS idx_wt_tsf_billing_ym ON public.worktime_tech_support_fees (billing_ym DESC);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_work_date ON public.worktime_tech_support_fees (work_date DESC);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_site_name ON public.worktime_tech_support_fees (site_name);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_author ON public.worktime_tech_support_fees (author_dept, author_name);

ALTER TABLE public.worktime_tech_support_fees ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_tech_support_fees" ON public.worktime_tech_support_fees;
CREATE POLICY "Allow all access to worktime_tech_support_fees"
ON public.worktime_tech_support_fees FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);"""

# 캡처 지정 18개 원본 컬럼 + 작업일 직후 요일 컬럼(총 19개 표시 컬럼)
DISPLAY_COLUMN_SPECS: List[Tuple[str, str]] = [
    ("site_name", "사이트명"),
    ("sales_dept", "사업본부 구분"),
    ("sales_rep", "영업 담당자"),
    ("author_dept", "작성 부서명"),
    ("author_name", "작성자명"),
    ("job_title", "직급"),
    ("grade", "등급"),
    ("unit_price", "단가"),
    ("support_type", "지원유형"),
    ("task_name", "작업명"),
    ("work_date", "작업일"),
    ("work_weekday", "요일"),
    ("support_hours", "지원공수"),
    ("task_count", "작업 건"),
    ("total_amount", "합계"),
    ("adj_support_hours", "[금액조정] 지원공수"),
    ("adj_task_count", "[금액조정] 작업 건"),
    ("adj_total_amount", "[금액조정] 합계2"),
    ("note", "[금액조정] 비고"),
]


def _norm_header(val: Any) -> str:
    return re.sub(r"\s+", "", str(val or "")).strip()


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        return 0.0 if pd.isna(val) else float(val)
    cleaned = str(val).replace(",", "").strip()
    if not cleaned:
        return default
    try:
        return float(cleaned)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    return int(round(_safe_float(val, float(default))))


def parse_work_date_and_weekday(val: Any) -> Tuple[str, str]:
    """작업일 값을 YYYY-MM-DD 문자열과 한국어 요일('월'~'일')로 변환"""
    dt: Optional[date] = None

    if isinstance(val, datetime):
        dt = val.date()
    elif isinstance(val, date):
        dt = val
    elif isinstance(val, (int, float)) and not pd.isna(val) and float(val) > 20000:
        # Excel serial date (1899-12-30 origin)
        dt = (datetime(1899, 12, 30) + timedelta(days=float(val))).date()
    else:
        raw = _safe_str(val)
        if raw:
            # 괄호 요일이 이미 포함된 문자열(예: '2026-01-28 (수)')도 날짜만 안전 추출
            m = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", raw)
            if m:
                dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                parsed = pd.to_datetime(raw, errors="coerce")
                if not pd.isna(parsed):
                    dt = parsed.date()

    if dt is None:
        return "", ""
    return dt.strftime("%Y-%m-%d"), KOREAN_WEEKDAYS[dt.weekday()]


def infer_billing_ym(filename: str, records: List[Dict[str, Any]]) -> str:
    """파일명 또는 작업일 최빈값을 기반으로 귀속연월(YYYY-MM) 추론"""
    fname = str(filename or "")
    # 예: "'26년_1월_...", "2026년 01월", "26년1월"
    m_kor = re.search(r"(?:20)?(\d{2})\s*년\s*[_ ]?\s*(1[0-2]|0?[1-9])\s*월", fname)
    if m_kor:
        return f"20{m_kor.group(1)}-{int(m_kor.group(2)):02d}"

    # 예: "2026-01", "2026_01", "2026.01"
    m_iso = re.search(r"(20\d{2})\s*[-_.]\s*(1[0-2]|0?[1-9])(?:\b|[^0-9])", fname)
    if m_iso:
        return f"{m_iso.group(1)}-{int(m_iso.group(2)):02d}"

    ym_counts = Counter(
        str(r.get("work_date", ""))[:7]
        for r in records
        if len(str(r.get("work_date", ""))) >= 7
    )
    if ym_counts:
        return ym_counts.most_common(1)[0][0]

    return get_current_kst_time().strftime("%Y-%m")


def _locate_header_and_columns(ws) -> Tuple[int, Dict[str, int]]:
    """시트 상단에서 헤더 행을 찾고 18개 비즈니스 컬럼 + NO. 컬럼 인덱스를 매핑"""
    header_row_idx = -1
    header_cells: List[Any] = []

    for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=25, max_col=35, values_only=True), start=1):
        norm_vals = [_norm_header(c) for c in row]
        if "사이트명" in norm_vals and "작업일" in norm_vals and "지원유형" in norm_vals:
            header_row_idx = r_idx
            header_cells = list(row)
            break

    if header_row_idx < 0:
        raise ValueError("엑셀 3번째 탭에서 필수 헤더('사이트명', '작업일', '지원유형')를 찾을 수 없습니다.")

    col_map: Dict[str, int] = {}
    support_hours_cols: List[int] = []
    task_count_cols: List[int] = []

    for idx, raw_name in enumerate(header_cells):
        norm = _norm_header(raw_name)
        if not norm:
            continue
        if norm in ("NO.", "NO", "번호"):
            col_map.setdefault("no", idx)
        elif norm == "사이트명":
            col_map.setdefault("site_name", idx)
        elif norm == "사업본부구분":
            col_map.setdefault("sales_dept", idx)
        elif norm == "영업담당자":
            col_map.setdefault("sales_rep", idx)
        elif norm == "작성부서명":
            col_map.setdefault("author_dept", idx)
        elif norm == "작성자명":
            col_map.setdefault("author_name", idx)
        elif norm == "직급":
            col_map.setdefault("job_title", idx)
        elif norm == "등급":
            col_map.setdefault("grade", idx)
        elif norm == "단가":
            col_map.setdefault("unit_price", idx)
        elif norm == "지원유형":
            col_map.setdefault("support_type", idx)
        elif norm == "작업명":
            col_map.setdefault("task_name", idx)
        elif norm == "작업일":
            col_map.setdefault("work_date", idx)
        elif norm == "지원공수":
            support_hours_cols.append(idx)
        elif norm == "작업건":
            task_count_cols.append(idx)
        elif norm == "합계":
            col_map.setdefault("total_amount", idx)
        elif norm == "합계2":
            col_map.setdefault("adj_total_amount", idx)
        elif norm == "비고":
            col_map.setdefault("note", idx)

    if support_hours_cols:
        col_map["support_hours"] = support_hours_cols[0]
        col_map["adj_support_hours"] = support_hours_cols[1] if len(support_hours_cols) >= 2 else support_hours_cols[0]
    if task_count_cols:
        col_map["task_count"] = task_count_cols[0]
        col_map["adj_task_count"] = task_count_cols[1] if len(task_count_cols) >= 2 else task_count_cols[0]

    required_keys = ("site_name", "work_date", "adj_total_amount")
    missing = [k for k in required_keys if k not in col_map]
    if missing:
        raise ValueError(f"필수 컬럼 매핑에 실패했습니다: {', '.join(missing)}")

    return header_row_idx, col_map


def parse_site_sheet_excel(file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
    """
    월별 기술지원료 엑셀 파일의 3번째 탭('사이트')을 파싱하고 원본 총합계와 자동 검산.
    """
    if not file_bytes:
        raise ValueError("업로드된 파일 내용이 비어 있습니다.")

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    try:
        sheet_names = list(wb.sheetnames)
        if "사이트" in sheet_names:
            target_sheet = "사이트"
        elif len(sheet_names) >= 3:
            target_sheet = sheet_names[2]
        else:
            raise ValueError(f"엑셀 워크북에 3번째 탭('사이트')이 존재하지 않습니다. (현재 시트: {sheet_names})")

        ws = wb[target_sheet]
        header_row_idx, col_map = _locate_header_and_columns(ws)
        max_needed_col = max(col_map.values()) + 1

        records: List[Dict[str, Any]] = []
        excel_totals: Optional[Dict[str, Any]] = None
        skipped_summary_rows = 0

        def _cell(row_tuple: Tuple[Any, ...], key: str) -> Any:
            idx = col_map.get(key)
            if idx is None or idx >= len(row_tuple):
                return None
            return row_tuple[idx]

        for row in ws.iter_rows(
            min_row=header_row_idx + 1,
            max_col=max_needed_col,
            values_only=True
        ):
            no_val = _norm_header(_cell(row, "no"))
            site_val = _safe_str(_cell(row, "site_name"))

            # 맨 아래 총합계 행 감지
            if no_val in ("총합계", "합계") or _norm_header(site_val) in ("총합계", "총계"):
                excel_totals = {
                    "adj_support_hours": round(_safe_float(_cell(row, "adj_support_hours")), 2),
                    "adj_task_count": _safe_int(_cell(row, "adj_task_count")),
                    "adj_total_amount": _safe_int(_cell(row, "adj_total_amount")),
                }
                continue

            if not site_val:
                continue

            # 사이트별 중간 소계 행 ('... 요약') 필터링
            if site_val.endswith("요약") or _norm_header(site_val).endswith("요약"):
                skipped_summary_rows += 1
                continue

            work_date_str, weekday_str = parse_work_date_and_weekday(_cell(row, "work_date"))
            if not work_date_str:
                continue

            records.append({
                "row_seq": len(records) + 1,
                "site_name": site_val,
                "sales_dept": _safe_str(_cell(row, "sales_dept")),
                "sales_rep": _safe_str(_cell(row, "sales_rep")),
                "author_dept": _safe_str(_cell(row, "author_dept")),
                "author_name": _safe_str(_cell(row, "author_name")),
                "job_title": _safe_str(_cell(row, "job_title")),
                "grade": _safe_str(_cell(row, "grade")),
                "unit_price": _safe_int(_cell(row, "unit_price")),
                "support_type": _safe_str(_cell(row, "support_type")),
                "task_name": _safe_str(_cell(row, "task_name")),
                "work_date": work_date_str,
                "work_weekday": weekday_str,
                "support_hours": round(_safe_float(_cell(row, "support_hours")), 2),
                "task_count": _safe_int(_cell(row, "task_count")),
                "total_amount": _safe_int(_cell(row, "total_amount")),
                "adj_support_hours": round(_safe_float(_cell(row, "adj_support_hours")), 2),
                "adj_task_count": _safe_int(_cell(row, "adj_task_count")),
                "adj_total_amount": _safe_int(_cell(row, "adj_total_amount")),
                "note": _safe_str(_cell(row, "note")),
            })
    finally:
        wb.close()

    if not records:
        raise ValueError(f"시트 '{target_sheet}'에서 저장 가능한 상세 작업 행을 찾지 못했습니다.")

    suggested_ym = infer_billing_ym(filename, records)
    for rec in records:
        rec["billing_ym"] = suggested_ym

    parsed_adj_hours = round(sum(r["adj_support_hours"] for r in records), 2)
    parsed_adj_count = sum(r["adj_task_count"] for r in records)
    parsed_adj_amount = sum(r["adj_total_amount"] for r in records)
    parsed_orig_amount = sum(r["total_amount"] for r in records)

    is_matched = None
    if excel_totals is not None:
        is_matched = (
            abs(parsed_adj_hours - excel_totals["adj_support_hours"]) < 0.01
            and parsed_adj_count == excel_totals["adj_task_count"]
            and parsed_adj_amount == excel_totals["adj_total_amount"]
        )

    return {
        "sheet_name": target_sheet,
        "suggested_billing_ym": suggested_ym,
        "records": records,
        "skipped_summary_rows": skipped_summary_rows,
        "excel_totals": excel_totals,
        "reconciliation": {
            "detail_rows": len(records),
            "parsed_adj_hours": parsed_adj_hours,
            "parsed_adj_count": parsed_adj_count,
            "parsed_adj_amount": parsed_adj_amount,
            "parsed_orig_amount": parsed_orig_amount,
            "is_matched": is_matched,
        },
    }


def build_display_dataframe(df: pd.DataFrame, include_billing_ym: bool = False) -> pd.DataFrame:
    """DB DataFrame을 화면 표시 순서(캡처 18개 + 작업일 뒤 요일)로 정제"""
    if df is None or df.empty:
        cols = (["귀속연월"] if include_billing_ym else []) + [label for _, label in DISPLAY_COLUMN_SPECS]
        return pd.DataFrame(columns=cols)

    work = df.copy()
    if "work_weekday" not in work.columns or work["work_weekday"].fillna("").eq("").any():
        parsed_pairs = work.get("work_date", pd.Series("", index=work.index)).apply(parse_work_date_and_weekday)
        work["work_date"] = parsed_pairs.apply(lambda x: x[0])
        work["work_weekday"] = parsed_pairs.apply(lambda x: x[1])

    selected_cols: List[Tuple[str, str]] = []
    if include_billing_ym and "billing_ym" in work.columns:
        selected_cols.append(("billing_ym", "귀속연월"))
    selected_cols.extend(DISPLAY_COLUMN_SPECS)

    out = pd.DataFrame(index=work.index)
    for db_col, disp_col in selected_cols:
        if db_col in work.columns:
            out[disp_col] = work[db_col]
        else:
            out[disp_col] = ""

    for int_col in ("단가", "작업 건", "합계", "[금액조정] 작업 건", "[금액조정] 합계2"):
        if int_col in out.columns:
            out[int_col] = pd.to_numeric(out[int_col], errors="coerce").fillna(0).astype(int)
    for flt_col in ("지원공수", "[금액조정] 지원공수"):
        if flt_col in out.columns:
            out[flt_col] = pd.to_numeric(out[flt_col], errors="coerce").fillna(0.0).round(2)

    return out


def export_tech_support_excel(df: pd.DataFrame, title_label: str = "기술지원료_사이트내역") -> bytes:
    """기술지원료 조회 결과를 원본 2단 헤더 양식(+요일 컬럼)으로 엑셀 내보내기"""
    disp_df = build_display_dataframe(df, include_billing_ym=True)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "사이트_DB조회"

    thin_side = Side(style="thin", color="94A3B8")
    border_all = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    fill_teal = PatternFill(start_color="00B0B9", end_color="00B0B9", fill_type="solid")
    fill_gold = PatternFill(start_color="FFC000", end_color="FFC000", fill_type="solid")
    fill_total = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    font_header = Font(name="맑은 고딕", size=10, bold=True, color="0F172A")
    font_body = Font(name="맑은 고딕", size=9.5, color="1E293B")
    font_bold = Font(name="맑은 고딕", size=10, bold=True, color="0F172A")

    ws.cell(1, 1, f"[기술본부] 기술지원료 사이트 내역 ({title_label})").font = Font(name="맑은 고딕", size=12, bold=True, color="002D42")

    # 2행: 그룹 헤더 (마지막 4개 컬럼 = 금액조정 기술지원료)
    total_cols = len(disp_df.columns)
    adj_start_col = total_cols - 3  # [금액조정] 지원공수, 작업 건, 합계2, 비고
    ws.merge_cells(start_row=2, start_column=adj_start_col, end_row=2, end_column=total_cols)
    grp_cell = ws.cell(2, adj_start_col, "금액조정 기술지원료")
    grp_cell.fill = fill_gold
    grp_cell.font = font_header
    grp_cell.alignment = Alignment(horizontal="center", vertical="center")
    for c_i in range(adj_start_col, total_cols + 1):
        ws.cell(2, c_i).fill = fill_gold
        ws.cell(2, c_i).border = border_all

    # 3행: 컬럼 헤더
    headers = [c.replace("[금액조정] ", "") for c in disp_df.columns]
    for c_idx, h_text in enumerate(headers, start=1):
        cell = ws.cell(3, c_idx, h_text)
        cell.fill = fill_gold if c_idx >= adj_start_col else fill_teal
        cell.font = font_header
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border_all

    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 26

    # 데이터 행 (4행~)
    int_cols = {"단가", "작업 건", "합계", "합계2"}
    flt_cols = {"지원공수"}

    for r_offset, row_vals in enumerate(disp_df.itertuples(index=False, name=None), start=4):
        for c_idx, val in enumerate(row_vals, start=1):
            cell = ws.cell(r_offset, c_idx, val)
            cell.font = font_body
            cell.border = border_all
            h_name = headers[c_idx - 1]
            if h_name in int_cols or (c_idx >= adj_start_col and h_name in ("작업 건", "합계2")):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif h_name in flt_cols:
                cell.number_format = "#,##0.##"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif h_name in ("귀속연월", "직급", "등급", "작업일", "요일"):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

    # 하단 합계 행
    sum_row = len(disp_df) + 4
    ws.cell(sum_row, 1, "총합계").font = font_bold
    ws.cell(sum_row, 1).alignment = Alignment(horizontal="center", vertical="center")
    for c_idx, col_name in enumerate(disp_df.columns, start=1):
        cell = ws.cell(sum_row, c_idx)
        cell.fill = fill_total
        cell.border = border_all
        if col_name in ("지원공수", "작업 건", "합계", "[금액조정] 지원공수", "[금액조정] 작업 건", "[금액조정] 합계2"):
            total_v = float(disp_df[col_name].sum()) if not disp_df.empty else 0
            cell.value = round(total_v, 2) if "지원공수" in col_name else int(round(total_v))
            cell.font = font_bold
            cell.number_format = "#,##0.##" if "지원공수" in col_name else "#,##0"
            cell.alignment = Alignment(horizontal="right", vertical="center")

    # 열 너비 자동 맞춤
    col_widths = {
        "귀속연월": 11, "사이트명": 22, "사업본부 구분": 15, "영업 담당자": 11,
        "작성 부서명": 14, "작성자명": 11, "직급": 8, "등급": 8, "단가": 11,
        "지원유형": 22, "작업명": 42, "작업일": 13, "요일": 6,
        "지원공수": 10, "작업 건": 9, "합계": 13,
        "[금액조정] 지원공수": 11, "[금액조정] 작업 건": 10, "[금액조정] 합계2": 14, "[금액조정] 비고": 22,
    }
    for c_idx, col_name in enumerate(disp_df.columns, start=1):
        ws.column_dimensions[get_column_letter(c_idx)].width = col_widths.get(col_name, 14)

    ws.freeze_panes = "A4"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_export_filename(
    selected_yms: Optional[List[str]] = None,
    selected_authors: Optional[List[str]] = None,
) -> Tuple[str, str]:
    """조회 기준(귀속연월, 작성자명)을 반영한 엑셀 다운로드 파일명 및 타이틀 라벨 생성"""
    clean_yms = [re.sub(r'[\\/:*?"<>|\s]+', "", str(y)) for y in (selected_yms or []) if str(y).strip()]
    ym_tag = "_".join(clean_yms) if clean_yms else "전체누적"

    clean_authors = [re.sub(r'[\\/:*?"<>|\s]+', "", str(a)) for a in (selected_authors or []) if str(a).strip()]
    if clean_authors:
        author_tag = (
            "_".join(clean_authors)
            if len(clean_authors) <= 3
            else f"{clean_authors[0]}_외{len(clean_authors) - 1}명"
        )
        tag = f"{ym_tag}_{author_tag}"
    else:
        tag = ym_tag

    return f"기술지원료_사이트내역_{tag}.xlsx", tag
