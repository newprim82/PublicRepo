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
INTERNAL_WORK_CATEGORY = "내부업무"
TECH_SUPPORT_PARSER_VERSION = "2026.12.07-v3"

TECH_SUPPORT_FEE_DDL = """-- 기술지원료 사이트·전담 월간 정산 내역 테이블 (worktime_tech_support_fees)
CREATE TABLE IF NOT EXISTS public.worktime_tech_support_fees (
    id BIGSERIAL PRIMARY KEY,
    billing_ym VARCHAR(7) NOT NULL,
    fee_category VARCHAR(20) NOT NULL DEFAULT '사이트',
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
    end_date DATE,
    work_weekday VARCHAR(10) NOT NULL,
    support_hours NUMERIC(10, 2) DEFAULT 0,
    task_count INTEGER DEFAULT 0,
    support_unit VARCHAR(20) DEFAULT '',
    total_amount BIGINT DEFAULT 0,
    rate_multiplier NUMERIC(10, 4),
    adj_support_hours NUMERIC(10, 2) DEFAULT 0,
    adj_task_count INTEGER DEFAULT 0,
    adj_total_amount BIGINT DEFAULT 0,
    note TEXT DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_wt_tsf_ym_cat_seq UNIQUE (billing_ym, fee_category, row_seq)
);

ALTER TABLE public.worktime_tech_support_fees
    ADD COLUMN IF NOT EXISTS fee_category VARCHAR(20) NOT NULL DEFAULT '사이트',
    ADD COLUMN IF NOT EXISTS end_date DATE,
    ADD COLUMN IF NOT EXISTS support_unit VARCHAR(20) DEFAULT '',
    ADD COLUMN IF NOT EXISTS rate_multiplier NUMERIC(10, 4);

ALTER TABLE public.worktime_tech_support_fees
    DROP CONSTRAINT IF EXISTS worktime_tech_support_fees_billing_ym_row_seq_key;
ALTER TABLE public.worktime_tech_support_fees
    DROP CONSTRAINT IF EXISTS uq_wt_tsf_ym_cat_seq;
ALTER TABLE public.worktime_tech_support_fees
    ADD CONSTRAINT uq_wt_tsf_ym_cat_seq UNIQUE (billing_ym, fee_category, row_seq);

CREATE INDEX IF NOT EXISTS idx_wt_tsf_billing_ym ON public.worktime_tech_support_fees (billing_ym DESC);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_cat ON public.worktime_tech_support_fees (fee_category);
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


def _locate_jeondam_header_and_columns(ws) -> Optional[Tuple[int, Dict[str, int]]]:
    """'전담' 시트 상단 2행 헤더를 탐지해 컬럼 인덱스 매핑 반환"""
    rows_cache = list(ws.iter_rows(min_row=1, max_row=15, max_col=30, values_only=True))
    sub_row_idx = -1
    for idx_0, row in enumerate(rows_cache):
        norms = [_norm_header(c) for c in row]
        if "지원내용" in norms and "시작일" in norms:
            sub_row_idx = idx_0 + 1
            break

    if sub_row_idx < 1:
        return None

    sub_row = rows_cache[sub_row_idx - 1]
    top_row = rows_cache[sub_row_idx - 2] if sub_row_idx >= 2 else []

    col_map: Dict[str, int] = {}
    name_cols: List[int] = []

    max_len = max(len(sub_row), len(top_row))
    for col_i in range(max_len):
        top_norm = _norm_header(top_row[col_i]) if col_i < len(top_row) else ""
        sub_norm = _norm_header(sub_row[col_i]) if col_i < len(sub_row) else ""

        if top_norm == "사이트" or sub_norm == "사이트":
            col_map.setdefault("site_name", col_i)
        if sub_norm == "사업본부":
            col_map.setdefault("sales_hq", col_i)
        elif sub_norm == "사업본부팀":
            col_map.setdefault("sales_dept", col_i)
        elif sub_norm == "이름":
            name_cols.append(col_i)
        elif sub_norm == "팀":
            col_map.setdefault("author_dept", col_i)
        elif sub_norm == "직급":
            col_map.setdefault("job_title", col_i)
        elif sub_norm == "등급":
            col_map.setdefault("grade", col_i)
        elif sub_norm == "지원내용":
            col_map.setdefault("task_name", col_i)
        elif sub_norm == "시작일":
            col_map.setdefault("work_date", col_i)
        elif sub_norm == "종료일":
            col_map.setdefault("end_date", col_i)
        elif sub_norm == "단위":
            col_map.setdefault("support_unit", col_i)
        elif sub_norm == "지원(a)":
            col_map.setdefault("support_hours", col_i)
        elif sub_norm.startswith("M/M") or sub_norm.startswith("M/D"):
            col_map.setdefault("support_type", col_i)
        elif sub_norm.startswith("단가"):
            col_map.setdefault("unit_price", col_i)

        if "할증요율" in top_norm or "할증요율" in sub_norm:
            col_map.setdefault("rate_multiplier", col_i)
        elif "기술지원료" in top_norm or "기술지원료" in sub_norm:
            col_map.setdefault("adj_total_amount", col_i)
        elif top_norm == "지원날짜" or sub_norm == "지원날짜":
            col_map.setdefault("date_note", col_i)
        elif top_norm == "비고" or sub_norm == "비고":
            col_map.setdefault("note", col_i)

    if len(name_cols) >= 2:
        col_map["sales_rep"] = name_cols[0]
        col_map["author_name"] = name_cols[1]
    elif len(name_cols) == 1:
        col_map["author_name"] = name_cols[0]

    if not all(k in col_map for k in ("site_name", "task_name", "adj_total_amount")):
        return None

    return sub_row_idx, col_map


def _parse_site_worksheet(ws) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], int]:
    """3번째 탭('사이트') 워크시트 파싱"""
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

        if no_val in ("총합계", "합계") or _norm_header(site_val) in ("총합계", "총계"):
            excel_totals = {
                "adj_support_hours": round(_safe_float(_cell(row, "adj_support_hours")), 2),
                "adj_task_count": _safe_int(_cell(row, "adj_task_count")),
                "adj_total_amount": _safe_int(_cell(row, "adj_total_amount")),
            }
            continue

        if not site_val:
            continue

        if site_val.endswith("요약") or _norm_header(site_val).endswith("요약"):
            skipped_summary_rows += 1
            continue

        work_date_str, weekday_str = parse_work_date_and_weekday(_cell(row, "work_date"))
        if not work_date_str:
            continue

        records.append({
            "fee_category": "사이트",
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
            "end_date": "",
            "work_weekday": weekday_str,
            "support_hours": round(_safe_float(_cell(row, "support_hours")), 2),
            "task_count": _safe_int(_cell(row, "task_count")),
            "support_unit": "",
            "total_amount": _safe_int(_cell(row, "total_amount")),
            "rate_multiplier": None,
            "adj_support_hours": round(_safe_float(_cell(row, "adj_support_hours")), 2),
            "adj_task_count": _safe_int(_cell(row, "adj_task_count")),
            "adj_total_amount": _safe_int(_cell(row, "adj_total_amount")),
            "note": _safe_str(_cell(row, "note")),
        })

    return records, excel_totals, skipped_summary_rows


def _parse_jeondam_worksheet(ws, fallback_ym: str = "") -> Tuple[List[Dict[str, Any]], Optional[int], int]:
    """4번째 탭('전담') 워크시트 파싱"""
    located = _locate_jeondam_header_and_columns(ws)
    if located is None:
        return [], None, 0

    header_row_idx, col_map = located
    max_needed_col = max(col_map.values()) + 1

    records: List[Dict[str, Any]] = []
    jeondam_excel_total: Optional[int] = None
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
        raw_site = _cell(row, "site_name")
        if isinstance(raw_site, bool):
            continue
        site_val = _safe_str(raw_site)
        if not site_val:
            continue

        norm_site = _norm_header(site_val)
        if norm_site in ("합계", "총합계", "총계"):
            jeondam_excel_total = _safe_int(_cell(row, "adj_total_amount"))
            continue

        if site_val.endswith("요약") or norm_site.endswith("요약"):
            skipped_summary_rows += 1
            continue

        adj_amount = _safe_int(_cell(row, "adj_total_amount"))
        task_val = _safe_str(_cell(row, "task_name"))
        if not task_val and adj_amount == 0:
            continue

        work_date_str, weekday_str = parse_work_date_and_weekday(_cell(row, "work_date"))
        if not work_date_str and fallback_ym:
            work_date_str, weekday_str = parse_work_date_and_weekday(f"{fallback_ym}-01")
        end_date_str, _ = parse_work_date_and_weekday(_cell(row, "end_date"))

        sales_rep = _safe_str(_cell(row, "sales_rep"))
        author_name = _safe_str(_cell(row, "author_name"))
        if not author_name and sales_rep == "공통":
            author_name = "공통"

        sales_dept = _safe_str(_cell(row, "sales_dept")) or _safe_str(_cell(row, "sales_hq"))
        raw_support_type = _safe_str(_cell(row, "support_type"))
        if raw_support_type and "전담" not in raw_support_type:
            support_type = f"전담지원({raw_support_type})"
        else:
            support_type = raw_support_type or "전담지원"

        support_qty = round(_safe_float(_cell(row, "support_hours")), 2)
        unit_price = _safe_int(_cell(row, "unit_price"))
        raw_mult = _cell(row, "rate_multiplier")
        rate_mult = round(_safe_float(raw_mult), 4) if raw_mult not in (None, "") else None

        orig_amount = int(round(support_qty * unit_price)) if (support_qty > 0 and unit_price > 0) else adj_amount

        date_note_raw = _cell(row, "date_note")
        if isinstance(date_note_raw, datetime):
            date_note = date_note_raw.strftime("%Y-%m-%d")
        else:
            date_note = _safe_str(date_note_raw)
        plain_note = _safe_str(_cell(row, "note"))
        note_parts = []
        if date_note:
            note_parts.append(f"지원날짜: {date_note}")
        if plain_note:
            note_parts.append(plain_note)

        records.append({
            "fee_category": "전담",
            "row_seq": len(records) + 1,
            "site_name": site_val,
            "sales_dept": sales_dept,
            "sales_rep": sales_rep,
            "author_dept": _safe_str(_cell(row, "author_dept")),
            "author_name": author_name,
            "job_title": _safe_str(_cell(row, "job_title")),
            "grade": _safe_str(_cell(row, "grade")),
            "unit_price": unit_price,
            "support_type": support_type,
            "task_name": task_val,
            "work_date": work_date_str,
            "end_date": end_date_str,
            "work_weekday": weekday_str,
            "support_hours": support_qty,
            "task_count": 1,
            "support_unit": _safe_str(_cell(row, "support_unit")),
            "total_amount": orig_amount,
            "rate_multiplier": rate_mult,
            "adj_support_hours": support_qty,
            "adj_task_count": 1,
            "adj_total_amount": adj_amount,
            "note": " | ".join(note_parts),
        })

    return records, jeondam_excel_total, skipped_summary_rows


def _norm_key_compact(val: Any) -> str:
    """헤더명 비교용: 공백/마침표/중간구두점 제거"""
    return re.sub(r"[\s.]+", "", str(val or "")).strip()


def _locate_internal_header_and_columns(ws) -> Optional[Tuple[int, Dict[str, int]]]:
    """'내부업무' 단독 시트 또는 '가공' 시트의 상단 헤더 행 탐지 및 컬럼 매핑"""
    header_row_idx = -1
    header_cells: List[Any] = []

    for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=25, max_col=35, values_only=True), start=1):
        compacts = [_norm_key_compact(c) for c in row]
        has_worker = any(k in compacts for k in ("ㅇ5수행자", "작성자명", "수행자", "이름"))
        has_task_or_site = any(
            k in compacts for k in ("ㅇ1사이트명(수작업)", "사이트명", "ㅇ10처리내역", "처리내역", "작업명", "지원내용")
        )
        has_time_or_date = any(
            k in compacts for k in ("ㅇ12지원시간", "지원시간", "지원공수", "ㅇ11수행일자", "수행일자", "작업일")
        )
        if has_worker and has_task_or_site and has_time_or_date:
            header_row_idx = r_idx
            header_cells = list(row)
            break

    if header_row_idx < 0:
        return None

    col_map: Dict[str, int] = {}
    support_hours_cols: List[int] = []
    task_count_cols: List[int] = []

    for idx, raw_name in enumerate(header_cells):
        comp = _norm_key_compact(raw_name)
        if not comp:
            continue

        if comp in ("NO", "번호", "#"):
            col_map.setdefault("no", idx)
        elif comp == "ㅇ1사이트명(수작업)":
            col_map["site_name"] = idx
        elif comp == "사이트명":
            col_map.setdefault("raw_site_name", idx)
            col_map.setdefault("site_name", idx)
        elif comp in ("ㅇ2소속", "사업본부구분", "사업본부", "소속"):
            col_map.setdefault("sales_dept", idx)
        elif comp == "ㅇ3영업담당":
            col_map.setdefault("sales_rep_raw", idx)
        elif comp in ("영업담당자", "영업담당"):
            col_map.setdefault("sales_rep", idx)
        elif comp in ("ㅇ4수행부서", "작성부서명", "수행부서", "소속팀", "팀", "부서"):
            col_map.setdefault("author_dept", idx)
        elif comp in ("ㅇ5수행자", "작성자명", "수행자"):
            col_map["author_name"] = idx
        elif comp in ("담당자", "이름"):
            col_map.setdefault("author_name", idx)
        elif comp in ("ㅇ6직급", "직급"):
            col_map.setdefault("job_title", idx)
        elif comp in ("ㅇ7등급", "등급"):
            col_map.setdefault("grade", idx)
        elif comp in ("ㅇ8단가", "단가"):
            col_map.setdefault("unit_price", idx)
        elif comp in ("9업무구분상세", "ㅇ9업무구분상세", "업무구분상세", "지원유형", "작업구분", "업무구분"):
            col_map.setdefault("support_type", idx)
        elif comp in ("ㅇ10처리내역", "처리내역", "작업명", "지원내용", "업무내용"):
            col_map.setdefault("task_name", idx)
        elif comp in ("ㅇ11수행일자", "수행일자", "작업일", "일자", "날짜"):
            col_map.setdefault("work_date", idx)
        elif comp in ("ㅇ12지원시간", "지원시간", "지원공수", "조정공수", "시간"):
            support_hours_cols.append(idx)
        elif comp in ("작업건", "건수"):
            task_count_cols.append(idx)
        elif comp in ("지원금액", "금액", "환산금액", "환산액"):
            col_map.setdefault("total_amount", idx)
            col_map.setdefault("adj_total_amount", idx)
        elif comp == "합계":
            col_map.setdefault("total_amount", idx)
        elif comp == "합계2":
            col_map["adj_total_amount"] = idx
        elif comp in ("비고", "수정사항", "메모"):
            col_map.setdefault("note", idx)

    if support_hours_cols:
        col_map["support_hours"] = support_hours_cols[0]
        col_map["adj_support_hours"] = support_hours_cols[1] if len(support_hours_cols) >= 2 else support_hours_cols[0]
    if task_count_cols:
        col_map["task_count"] = task_count_cols[0]
        col_map["adj_task_count"] = task_count_cols[1] if len(task_count_cols) >= 2 else task_count_cols[0]

    if "author_name" not in col_map and "task_name" not in col_map:
        return None

    return header_row_idx, col_map


def _parse_internal_worksheet(
    ws,
    require_internal_filter: bool,
    fallback_ym: str = "",
) -> Tuple[List[Dict[str, Any]], int]:
    """'내부업무' 단독 시트 또는 '가공' 시트 내 '내부업무' 분류 행 파싱"""
    located = _locate_internal_header_and_columns(ws)
    if located is None:
        return [], 0

    header_row_idx, col_map = located
    max_needed_col = max(col_map.values()) + 1

    records: List[Dict[str, Any]] = []
    skipped_summary_rows = 0

    def _cell(row_tuple: Tuple[Any, ...], key: str) -> Any:
        idx = col_map.get(key)
        if idx is None or idx >= len(row_tuple):
            return None
        return row_tuple[idx]

    for row in ws.iter_rows(
        min_row=header_row_idx + 1,
        max_col=max_needed_col,
        values_only=True,
    ):
        no_raw = _safe_str(_cell(row, "no"))
        no_norm = _norm_header(no_raw)
        site_val = _safe_str(_cell(row, "site_name"))
        site_norm = _norm_header(site_val)

        if no_norm in ("총합계", "총계", "합계", "소계") or site_norm in ("총합계", "총계", "합계", "소계"):
            skipped_summary_rows += 1
            continue

        if site_val.endswith("요약") or site_norm.endswith("요약"):
            skipped_summary_rows += 1
            continue

        sales_dept_val = _safe_str(_cell(row, "sales_dept"))
        sales_rep_raw_val = _safe_str(_cell(row, "sales_rep_raw"))
        is_internal_row = (
            site_norm == INTERNAL_WORK_CATEGORY
            or ("기술본부" in _norm_header(sales_dept_val) and "내부업" in _norm_header(sales_rep_raw_val))
        )
        if require_internal_filter and not is_internal_row:
            continue

        author_name = _safe_str(_cell(row, "author_name"))
        task_name = _safe_str(_cell(row, "task_name"))
        if not author_name and not task_name:
            continue

        work_date_str, weekday_str = parse_work_date_and_weekday(_cell(row, "work_date"))
        if not work_date_str:
            if not re.match(r"^\d{4}-\d{2}$", fallback_ym):
                continue
            work_date_str, weekday_str = parse_work_date_and_weekday(f"{fallback_ym}-01")

        hours_orig = round(_safe_float(_cell(row, "support_hours")), 2)
        hours_adj = round(_safe_float(_cell(row, "adj_support_hours"), hours_orig), 2)
        unit_price = _safe_int(_cell(row, "unit_price"))
        amt_orig = _safe_int(_cell(row, "total_amount"))
        amt_adj = _safe_int(_cell(row, "adj_total_amount"), amt_orig)
        if amt_adj <= 0 and unit_price > 0 and hours_adj > 0:
            amt_adj = int(round(unit_price * hours_adj))
        if amt_orig <= 0:
            amt_orig = amt_adj

        task_cnt_orig = _safe_int(_cell(row, "task_count"), 1) or 1
        task_cnt_adj = _safe_int(_cell(row, "adj_task_count"), task_cnt_orig) or 1

        sales_rep = _safe_str(_cell(row, "sales_rep")) or _safe_str(_cell(row, "sales_rep_raw"))
        raw_site = _safe_str(_cell(row, "raw_site_name"))
        note_raw = _safe_str(_cell(row, "note"))

        meta_parts: List[str] = []
        if no_raw:
            meta_parts.append(no_raw if no_raw.startswith("#") else f"#{no_raw}")
        if raw_site and _norm_header(raw_site) != INTERNAL_WORK_CATEGORY:
            meta_parts.append(f"원사이트: {raw_site}")

        if meta_parts:
            meta_prefix = f"[{' | '.join(meta_parts)}]"
            merged_note = f"{meta_prefix} {note_raw}".strip() if note_raw else meta_prefix
        else:
            merged_note = note_raw

        records.append({
            "fee_category": INTERNAL_WORK_CATEGORY,
            "row_seq": len(records) + 1,
            "site_name": INTERNAL_WORK_CATEGORY,
            "sales_dept": _safe_str(_cell(row, "sales_dept")) or "기술본부",
            "sales_rep": sales_rep,
            "author_dept": _safe_str(_cell(row, "author_dept")),
            "author_name": author_name,
            "job_title": _safe_str(_cell(row, "job_title")),
            "grade": _safe_str(_cell(row, "grade")),
            "unit_price": unit_price,
            "support_type": _safe_str(_cell(row, "support_type")) or INTERNAL_WORK_CATEGORY,
            "task_name": task_name,
            "work_date": work_date_str,
            "end_date": "",
            "work_weekday": weekday_str,
            "support_hours": hours_orig,
            "task_count": task_cnt_orig,
            "support_unit": "",
            "total_amount": amt_orig,
            "rate_multiplier": None,
            "adj_support_hours": hours_adj,
            "adj_task_count": task_cnt_adj,
            "adj_total_amount": amt_adj,
            "note": merged_note,
        })

    return records, skipped_summary_rows


def parse_tech_support_excel(
    file_bytes: bytes,
    filename: str = "",
    include_jeondam: bool = True,
    include_internal: bool = True,
) -> Dict[str, Any]:
    """
    월별 기술지원료 엑셀의 '사이트' + '전담' + '내부업무'('내부업무' 시트 우선, 없으면 '가공' 시트 필터)를 통합 파싱하고 검산.
    """
    if not file_bytes:
        raise ValueError("업로드된 파일 내용이 비어 있습니다.")

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    try:
        sheet_names = list(wb.sheetnames)
        if "사이트" in sheet_names:
            site_sheet = "사이트"
        elif len(sheet_names) >= 3:
            site_sheet = sheet_names[2]
        else:
            raise ValueError(f"엑셀 워크북에 3번째 탭('사이트')이 존재하지 않습니다. (현재 시트: {sheet_names})")

        site_records, site_excel_totals, site_skipped = _parse_site_worksheet(wb[site_sheet])
        if not site_records:
            raise ValueError(f"시트 '{site_sheet}'에서 저장 가능한 상세 작업 행을 찾지 못했습니다.")

        suggested_ym = infer_billing_ym(filename, site_records)

        jeondam_sheet = ""
        jeondam_records: List[Dict[str, Any]] = []
        jeondam_excel_total: Optional[int] = None
        jeondam_skipped = 0

        if include_jeondam:
            if "전담" in sheet_names:
                jeondam_sheet = "전담"
            elif len(sheet_names) >= 4:
                jeondam_sheet = sheet_names[3]

            if jeondam_sheet:
                jeondam_records, jeondam_excel_total, jeondam_skipped = _parse_jeondam_worksheet(
                    wb[jeondam_sheet], fallback_ym=suggested_ym
                )

        internal_sheet = ""
        internal_source = ""
        internal_records: List[Dict[str, Any]] = []
        internal_skipped = 0

        if include_internal:
            def _find_sheet_by_kw(kw: str) -> Optional[str]:
                for s_name in sheet_names:
                    if _norm_header(s_name) == kw:
                        return s_name
                for s_name in sheet_names:
                    sn_norm = _norm_header(s_name)
                    if kw in sn_norm and "요약" not in sn_norm:
                        return s_name
                return None

            cand_internal = _find_sheet_by_kw(INTERNAL_WORK_CATEGORY)
            if cand_internal:
                internal_sheet = cand_internal
                internal_source = f"시트: {internal_sheet}"
                internal_records, internal_skipped = _parse_internal_worksheet(
                    wb[internal_sheet], require_internal_filter=False, fallback_ym=suggested_ym
                )
            else:
                cand_gago = _find_sheet_by_kw("가공")
                if cand_gago:
                    internal_sheet = cand_gago
                    internal_source = f"시트: {internal_sheet}(내부업무 필터)"
                    internal_records, internal_skipped = _parse_internal_worksheet(
                        wb[internal_sheet], require_internal_filter=True, fallback_ym=suggested_ym
                    )
    finally:
        wb.close()

    all_records = site_records + jeondam_records + internal_records
    for rec in all_records:
        rec["billing_ym"] = suggested_ym

    parsed_adj_hours = round(sum(r["adj_support_hours"] for r in site_records), 2)
    parsed_adj_count = sum(r["adj_task_count"] for r in site_records)
    parsed_adj_amount = sum(r["adj_total_amount"] for r in site_records)
    parsed_orig_amount = sum(r["total_amount"] for r in site_records)

    is_matched = None
    if site_excel_totals is not None:
        is_matched = (
            abs(parsed_adj_hours - site_excel_totals["adj_support_hours"]) < 0.01
            and parsed_adj_count == site_excel_totals["adj_task_count"]
            and parsed_adj_amount == site_excel_totals["adj_total_amount"]
        )

    jeondam_amount = sum(r["adj_total_amount"] for r in jeondam_records)
    jeondam_matched = None
    if jeondam_excel_total is not None:
        jeondam_matched = (jeondam_amount == jeondam_excel_total)

    internal_hours = round(sum(r["adj_support_hours"] for r in internal_records), 2)
    internal_amount = sum(r["adj_total_amount"] for r in internal_records)

    return {
        "sheet_name": site_sheet,
        "jeondam_sheet_name": jeondam_sheet if jeondam_records else "",
        "internal_sheet_name": internal_sheet if internal_records else "",
        "internal_source": internal_source,
        "suggested_billing_ym": suggested_ym,
        "records": all_records,
        "site_records": site_records,
        "jeondam_records": jeondam_records,
        "internal_records": internal_records,
        "skipped_summary_rows": site_skipped + jeondam_skipped + internal_skipped,
        "excel_totals": site_excel_totals,
        "jeondam_excel_total": jeondam_excel_total,
        "reconciliation": {
            "parser_version": TECH_SUPPORT_PARSER_VERSION,
            "detail_rows": len(all_records),
            "site_rows": len(site_records),
            "jeondam_rows": len(jeondam_records),
            "internal_rows": len(internal_records),
            "internal_hours": internal_hours,
            "internal_amount": internal_amount,
            "parsed_adj_hours": parsed_adj_hours,
            "parsed_adj_count": parsed_adj_count,
            "parsed_adj_amount": parsed_adj_amount,
            "parsed_orig_amount": parsed_orig_amount,
            "jeondam_amount": jeondam_amount,
            "combined_amount": parsed_adj_amount + jeondam_amount,
            "is_matched": is_matched,
            "jeondam_matched": jeondam_matched,
        },
    }


def parse_site_sheet_excel(file_bytes: bytes, filename: str = "") -> Dict[str, Any]:
    """기존 호환용: 월별 기술지원료 엑셀의 3번째 탭('사이트') 단독 파싱"""
    return parse_tech_support_excel(file_bytes, filename=filename, include_jeondam=False, include_internal=False)


def build_display_dataframe(
    df: pd.DataFrame,
    include_billing_ym: bool = False,
    include_category: bool = False,
) -> pd.DataFrame:
    """DB DataFrame을 화면 표시 순서(캡처 18개 + 작업일 뒤 요일)로 정제"""
    if df is None or df.empty:
        prefix = (["귀속연월"] if include_billing_ym else []) + (["구분"] if include_category else [])
        cols = prefix + [label for _, label in DISPLAY_COLUMN_SPECS]
        return pd.DataFrame(columns=cols)

    work = df.copy()
    if "work_weekday" not in work.columns or work["work_weekday"].fillna("").eq("").any():
        parsed_pairs = work.get("work_date", pd.Series("", index=work.index)).apply(parse_work_date_and_weekday)
        work["work_date"] = parsed_pairs.apply(lambda x: x[0])
        work["work_weekday"] = parsed_pairs.apply(lambda x: x[1])

    selected_cols: List[Tuple[str, str]] = []
    if include_billing_ym and "billing_ym" in work.columns:
        selected_cols.append(("billing_ym", "귀속연월"))
    if include_category and "fee_category" in work.columns:
        selected_cols.append(("fee_category", "구분"))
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
    disp_df = build_display_dataframe(df, include_billing_ym=True, include_category=True)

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
            elif h_name in ("귀속연월", "구분", "직급", "등급", "작업일", "요일"):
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
        "귀속연월": 11, "구분": 8, "사이트명": 22, "사업본부 구분": 15, "영업 담당자": 11,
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
