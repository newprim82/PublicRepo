# -*- coding: utf-8 -*-
"""
🕒 [프로젝트 불변 절대 규칙] 표준 시간 동기화 모듈 (Single Source of Truth)
- 시간 기준: time.bora.net (LGU+ 타임서버, NTP)
- 타임존: 한국 표준시 (KST, UTC+9) 고정
- 연산 안전성: Pandas/DB 연산 시 TypeError 방지를 위해 기본적으로 tz-naive KST datetime 반환
- 이 원칙은 프로젝트 전체 생명주기 동안 영구히 유지됩니다.
"""

import socket
import struct
import time
from datetime import datetime, date, timezone, timedelta
from typing import Optional, Any
import pandas as pd

# 🇰🇷 한국 표준시 (KST, UTC+9) 절대 불변 정의
KST_TIMEZONE = timezone(timedelta(hours=9))
KST = KST_TIMEZONE

_ntp_offset: Optional[float] = None
_ntp_last_sync: float = 0.0


def get_bora_ntp_timestamp() -> float:
    """
    time.bora.net (LGU+ 타임서버) NTP 기준 정확한 타임스탬프(초) 반환
    - 1시간 캐싱 오프셋 적용으로 0ms 즉시 응답 (네트워크 부하 0)
    - NTP 쿼리 실패 시 직전 오프셋 또는 시스템 시각으로 안전 Fallback
    """
    global _ntp_offset, _ntp_last_sync
    now = time.time()
    if _ntp_offset is None or (now - _ntp_last_sync > 3600):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(0.8)
                # NTP 프로토콜 헤더 (v3 client)
                data = b'\x1b' + 47 * b'\0'
                client.sendto(data, ('time.bora.net', 123))
                resp, _ = client.recvfrom(1024)
                if resp:
                    # 1900-01-01 기준 초 단위 -> 1970-01-01 Unix epoch 변환 (2208988800 초 차이)
                    t = struct.unpack('!12I', resp)[10] - 2208988800
                    _ntp_offset = float(t) - now
                    _ntp_last_sync = now
        except Exception:
            if _ntp_offset is None:
                _ntp_offset = 0.0
    return now + (_ntp_offset or 0.0)


def get_current_kst_time(naive: bool = True) -> datetime:
    """
    ⭐ [프로젝트 표준 함수] time.bora.net 기준 한국 표준시(KST, UTC+9) 현재 시각 반환
    - naive=True (기본값): tzinfo가 없는 순수 KST datetime 반환 (Pandas 뺄셈, SQLite/Supabase 연산 시 TypeError 100% 방지)
    - naive=False: tzinfo=KST가 포함된 tz-aware datetime 반환
    """
    ts = get_bora_ntp_timestamp()
    dt_kst = datetime.fromtimestamp(ts, tz=KST_TIMEZONE)
    if naive:
        return dt_kst.replace(tzinfo=None)
    return dt_kst


def get_current_kst_time_aware() -> datetime:
    """tzinfo=KST가 포함된 tz-aware KST datetime 반환"""
    return get_current_kst_time(naive=False)


def to_naive_kst(val: Any) -> Any:
    """
    어떤 형식의 날짜값(ISO 문자열, tz-aware/tz-naive Timestamp, datetime 등)이 들어와도
    순수 KST 기준 tz-naive datetime으로 안전하게 변환하는 헬퍼
    """
    if pd.isna(val) or not val:
        return pd.NaT
    if isinstance(val, str):
        clean_str = val.replace("T", " ").replace("Z", "")
        if "+" in clean_str:
            clean_str = clean_str.split("+")[0]
        return pd.to_datetime(clean_str.strip(), errors="coerce")
    if hasattr(val, "tz_localize") and getattr(val, "tz", None) is not None:
        return val.tz_localize(None)
    if hasattr(val, "replace") and getattr(val, "tzinfo", None) is not None:
        return val.replace(tzinfo=None)
    return pd.to_datetime(val, errors="coerce")


def get_mon_sun_week_label(dt: Any) -> str:
    """
    법정 근로시간(주 40h/52h) 산정용 월~일 7일 연속 주차 라벨 반환 (ISO-8601 목요일 귀속월 기준)
    - 월 경계 미포함 주(예: 12/07~12/13): '2026-12 2주차 (12/07~12/13)'
    - 월 경계 포함 주(예: 11/30~12/06): '2026-12 1주차 (11/30~12/06)' (월~일 7일 연속 통합)
    """
    if pd.isna(dt) or dt is None:
        return ""
    try:
        if isinstance(dt, str):
            dt = to_naive_kst(dt)
            if pd.isna(dt):
                return ""
        d = dt.date() if hasattr(dt, "date") else dt
        if not isinstance(d, date):
            return ""
        mon = d - timedelta(days=d.weekday())
        sun = mon + timedelta(days=6)
        thu = mon + timedelta(days=3)  # 7일 중 과반수(4일 이상)가 속한 연-월 귀속
        y, m = thu.year, thu.month
        first_day = date(y, m, 1)
        first_mon = first_day - timedelta(days=first_day.weekday())
        if (first_mon + timedelta(days=3)).month != m:
            first_mon += timedelta(days=7)
        week_num = ((mon - first_mon).days // 7) + 1
        return f"{y:04d}-{m:02d} {week_num}주차 ({mon.strftime('%m/%d')}~{sun.strftime('%m/%d')})"
    except Exception:
        return ""


def build_mon_sun_overwork_df(
    df_filtered: pd.DataFrame,
    df_full: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    선택 기간(df_filtered)에 속한 대상 팀원 및 월~일 주간 집합을 기준으로
    df_full(월 필터 전 전체 통합 데이터)에서 월 경계(예: 11/30~12/06)가 끊기지 않은
    월~일 7일 완결 작업 DataFrame을 생성합니다.
    - status는 COMPLETED/PENDING만 유지 (미래 SCHEDULED 제외)
    - 기존 week_label은 orig_week_label 컬럼에 보존하여 보상휴가 키 하위 호환 지원
    """
    if df_filtered is None or df_filtered.empty or "start_time" not in df_filtered.columns:
        return pd.DataFrame()

    f_st = pd.to_datetime(df_filtered["start_time"], errors="coerce").dropna()
    if f_st.empty:
        return pd.DataFrame()

    # 고유 날짜별 1회 계산 후 매핑 (수천 건 반복 날짜 계산 제거)
    week_label_cache: dict = {}
    for d in f_st.dt.date.unique():
        week_label_cache[d] = get_mon_sun_week_label(d)

    target_weeks = {lbl for lbl in week_label_cache.values() if lbl}
    if not target_weeks:
        return pd.DataFrame()

    active_workers = (
        set(df_filtered["worker_name"].dropna().unique())
        if "worker_name" in df_filtered.columns
        else set()
    )

    src = df_full if (df_full is not None and not df_full.empty and "start_time" in df_full.columns) else df_filtered
    work = src.copy()

    if active_workers and "worker_name" in work.columns:
        work = work[work["worker_name"].isin(active_workers)]
    if work.empty:
        return pd.DataFrame()

    if "status" in work.columns:
        work = work[work["status"].isin(["COMPLETED", "PENDING"])]
    if work.empty:
        return pd.DataFrame()

    work["start_time"] = pd.to_datetime(work["start_time"], errors="coerce")
    work["orig_week_label"] = work["week_label"] if "week_label" in work.columns else ""

    work_dates = work["start_time"].dt.date
    for d in work_dates.dropna().unique():
        if d not in week_label_cache:
            week_label_cache[d] = get_mon_sun_week_label(d)
    work["week_label"] = work_dates.map(week_label_cache).fillna("")
    work = work[work["week_label"].isin(target_weeks)].copy()

    if "msg_hash" in work.columns and not work.empty:
        work = work.drop_duplicates(subset=["msg_hash"])

    return work.reset_index(drop=True)
