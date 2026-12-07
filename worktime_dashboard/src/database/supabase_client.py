import sqlite3
import json
import threading
import time
from pathlib import Path
from typing import List, Dict, Any, Optional
import pandas as pd
from datetime import datetime, timedelta

from ..config import config
from ..parser.reply_matcher import (
    WorkLogRecord,
    get_pending_timeout_hours,
    check_is_night_work,
    check_is_weekend_work
)
from ..parser.multiday_splitter import split_multiday_record, is_multiday_record
from ..common.time_utils import get_current_kst_time, to_naive_kst
from .outlook_models import OutlookScheduleRecord

try:
    from supabase import create_client, Client
except ImportError:
    Client = None


class DatabaseManager:
    """
    Supabase 클라우드 DB & 로컬 SQLite 하이브리드 데이터베이스 매니저
    - Supabase 설정 시: 다중 PC 실시간 클라우드 동기화 (우선) + 로컬 백업
    - Supabase 미설정 시: 로컬 SQLite 단독 모드
    """
    
    OUTLOOK_CACHE_TTL: float = 30.0
    COST_CACHE_TTL: float = 30.0

    def __init__(self):
        self.supabase: Optional[Client] = None
        self.use_supabase = False
        self._outlook_cache: Dict[ Any, Any ] = {}
        self._cost_cache_lock = threading.RLock()
        self._rates_cache: Optional[tuple] = None
        self._adjusted_cache: Optional[tuple] = None
        self._init_connection()
        self._init_local_db()

    def clear_outlook_cache(self):
        """아웃룩 일정 인메모리 캐시 즉시 초기화"""
        self._outlook_cache.clear()

    def clear_cost_cache(self):
        """직급별 단가 및 보정 레코드 인메모리 캐시 즉시 초기화"""
        with self._cost_cache_lock:
            self._rates_cache = None
            self._adjusted_cache = None

    def _init_connection(self):
        """Supabase 클라우드 연결 초기화"""
        if config.is_supabase_configured() and Client is not None:
            try:
                self.supabase = create_client(config.SUPABASE_URL, config.SUPABASE_KEY)
                self.use_supabase = True
                print("[DB] Supabase Cloud DB connected successfully. (Multi-PC Real-Time Sync Mode)")
            except Exception as e:
                print(f"[DB Warning] Supabase connection failed: {e}. Fallback to local SQLite.")
                self.use_supabase = False
        else:
            print("[DB Info] Supabase not configured. Running in local SQLite mode.")
            self.use_supabase = False

    def _init_local_db(self):
        """로컬 SQLite 테이블 초기화 (오프라인 백업 및 캐시용, WAL 동시성 모드 적용)"""
        db_path = config.LOCAL_DB_PATH
        db_path.parent.mkdir(parents=True, exist_ok=True)
        
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
        except Exception:
            pass
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS work_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_hash TEXT UNIQUE NOT NULL,
                log_type TEXT,
                worker_name TEXT NOT NULL,
                worker_title TEXT,
                worker_team TEXT,
                client_name TEXT NOT NULL,
                task_description TEXT NOT NULL,
                estimated_minutes INTEGER DEFAULT 0,
                actual_minutes INTEGER DEFAULT 0,
                start_time TEXT NOT NULL,
                end_time TEXT,
                status TEXT DEFAULT 'COMPLETED',
                is_night_work INTEGER DEFAULT 0,
                is_weekend_work INTEGER DEFAULT 0,
                raw_start_message TEXT,
                raw_end_message TEXT,
                created_at TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wl_start_time ON work_logs(start_time DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wl_status ON work_logs(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wl_worker ON work_logs(worker_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wl_client ON work_logs(client_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_wl_worker_time ON work_logs(worker_name, start_time DESC)")

        # 📅 아웃룩 스케줄 테이블 생성 (로컬 백업 및 캐시용)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS outlook_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT UNIQUE NOT NULL,
                worker_name TEXT NOT NULL,
                worker_team TEXT DEFAULT '미배정',
                subject TEXT NOT NULL,
                schedule_type TEXT DEFAULT '작업',
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                duration_hours REAL DEFAULT 0.0,
                is_all_day INTEGER DEFAULT 0,
                is_leave INTEGER DEFAULT 0,
                leave_type TEXT,
                location TEXT,
                body TEXT,
                color_tag TEXT DEFAULT '#0284c7',
                created_by TEXT,
                synced_at TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_os_start_time ON outlook_schedules(start_time)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_os_worker ON outlook_schedules(worker_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_os_is_leave ON outlook_schedules(is_leave)")

        # 💰 직급별 시간당 단가 테이블 생성
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS hourly_rates (
                job_title TEXT PRIMARY KEY,
                hourly_rate INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        default_rates = [
            ("수석", 80000),
            ("과장", 60000),
            ("대리", 50000),
            ("사원", 35000)
        ]
        cursor.executemany("INSERT OR IGNORE INTO hourly_rates (job_title, hourly_rate) VALUES (?, ?)", default_rates)

        # ⏱️ 작업 시간 보정(수정) 오버라이드 테이블 생성
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS adjusted_work_logs (
                msg_hash TEXT PRIMARY KEY,
                adjusted_hours REAL NOT NULL,
                original_hours REAL DEFAULT 0.0,
                note TEXT DEFAULT '',
                updated_at TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_awl_updated_at ON adjusted_work_logs(updated_at DESC)")

        # 🕒 작업 시간 수정 감사 이력 (Audit History) 테이블 생성
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS adjust_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_hash TEXT NOT NULL,
                work_date TEXT DEFAULT '',
                worker_name TEXT NOT NULL,
                worker_title TEXT DEFAULT '',
                client_name TEXT DEFAULT '',
                task_description TEXT DEFAULT '',
                before_hours REAL NOT NULL,
                after_hours REAL NOT NULL,
                diff_hours REAL NOT NULL,
                note TEXT DEFAULT '',
                adjusted_by TEXT DEFAULT '관리자',
                created_at TEXT DEFAULT (datetime('now', 'localtime'))
            )
        """)
        try:
            cursor.execute("ALTER TABLE adjust_history ADD COLUMN work_date TEXT DEFAULT ''")
        except Exception:
            pass
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ah_created_at ON adjust_history(created_at DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_ah_msg_hash ON adjust_history(msg_hash)")

        # 🧾 기술지원료 사이트·전담 월간 정산 내역 테이블 (로컬 SQLite 미러)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tech_support_fees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                billing_ym TEXT NOT NULL,
                fee_category TEXT NOT NULL DEFAULT '사이트',
                row_seq INTEGER NOT NULL,
                site_name TEXT NOT NULL,
                sales_dept TEXT DEFAULT '',
                sales_rep TEXT DEFAULT '',
                author_dept TEXT DEFAULT '',
                author_name TEXT DEFAULT '',
                job_title TEXT DEFAULT '',
                grade TEXT DEFAULT '',
                unit_price INTEGER DEFAULT 0,
                support_type TEXT DEFAULT '',
                task_name TEXT DEFAULT '',
                work_date TEXT NOT NULL,
                end_date TEXT DEFAULT '',
                work_weekday TEXT NOT NULL,
                support_hours REAL DEFAULT 0.0,
                task_count INTEGER DEFAULT 0,
                support_unit TEXT DEFAULT '',
                total_amount INTEGER DEFAULT 0,
                rate_multiplier REAL,
                adj_support_hours REAL DEFAULT 0.0,
                adj_task_count INTEGER DEFAULT 0,
                adj_total_amount INTEGER DEFAULT 0,
                note TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now', 'localtime')),
                UNIQUE(billing_ym, fee_category, row_seq)
            )
        """)
        # 구버전(fee_category 미포함) SQLite 테이블 자동 무손실 마이그레이션
        cursor.execute("PRAGMA table_info(tech_support_fees)")
        tsf_cols = [c[1] for c in cursor.fetchall()]
        if "fee_category" not in tsf_cols:
            cursor.execute("""
                CREATE TABLE tech_support_fees_migrated (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    billing_ym TEXT NOT NULL,
                    fee_category TEXT NOT NULL DEFAULT '사이트',
                    row_seq INTEGER NOT NULL,
                    site_name TEXT NOT NULL,
                    sales_dept TEXT DEFAULT '',
                    sales_rep TEXT DEFAULT '',
                    author_dept TEXT DEFAULT '',
                    author_name TEXT DEFAULT '',
                    job_title TEXT DEFAULT '',
                    grade TEXT DEFAULT '',
                    unit_price INTEGER DEFAULT 0,
                    support_type TEXT DEFAULT '',
                    task_name TEXT DEFAULT '',
                    work_date TEXT NOT NULL,
                    end_date TEXT DEFAULT '',
                    work_weekday TEXT NOT NULL,
                    support_hours REAL DEFAULT 0.0,
                    task_count INTEGER DEFAULT 0,
                    support_unit TEXT DEFAULT '',
                    total_amount INTEGER DEFAULT 0,
                    rate_multiplier REAL,
                    adj_support_hours REAL DEFAULT 0.0,
                    adj_task_count INTEGER DEFAULT 0,
                    adj_total_amount INTEGER DEFAULT 0,
                    note TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now', 'localtime')),
                    UNIQUE(billing_ym, fee_category, row_seq)
                )
            """)
            cursor.execute("""
                INSERT INTO tech_support_fees_migrated (
                    id, billing_ym, fee_category, row_seq, site_name, sales_dept, sales_rep,
                    author_dept, author_name, job_title, grade, unit_price,
                    support_type, task_name, work_date, end_date, work_weekday,
                    support_hours, task_count, support_unit, total_amount, rate_multiplier,
                    adj_support_hours, adj_task_count, adj_total_amount, note, created_at
                )
                SELECT
                    id, billing_ym, '사이트', row_seq, site_name, sales_dept, sales_rep,
                    author_dept, author_name, job_title, grade, unit_price,
                    support_type, task_name, work_date, '', work_weekday,
                    support_hours, task_count, '', total_amount, NULL,
                    adj_support_hours, adj_task_count, adj_total_amount, note, created_at
                FROM tech_support_fees
            """)
            cursor.execute("DROP TABLE tech_support_fees")
            cursor.execute("ALTER TABLE tech_support_fees_migrated RENAME TO tech_support_fees")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tsf_billing_ym ON tech_support_fees(billing_ym DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tsf_cat ON tech_support_fees(fee_category)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tsf_work_date ON tech_support_fees(work_date DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tsf_site_name ON tech_support_fees(site_name)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tsf_author ON tech_support_fees(author_dept, author_name)")

        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        conn.commit()
        conn.close()

    def clear_all_data(self) -> bool:
        """
        데이터베이스 전체 초기화
        """
        success = True
        if self.use_supabase and self.supabase:
            try:
                self.supabase.table("worktime_work_logs").delete().neq("id", 0).execute()
                print("[DB] [Cloud] Supabase work_logs 데이터 전체 삭제 완료")
            except Exception as e:
                print(f"[DB 오류] Supabase 데이터 삭제 실패: {e}")
                success = False

        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            cursor.execute("DELETE FROM work_logs")
            conn.commit()
            conn.close()
            print("[DB] [Local] 로컬 SQLite 데이터 전체 삭제 완료")
        except Exception as e:
            print(f"[DB 오류] 로컬 SQLite 데이터 삭제 실패: {e}")
            success = False

        return success

    def save_work_logs(self, records: List[WorkLogRecord]) -> int:
        """
        파싱된 WorkLogRecord 리스트를 Supabase(클라우드) 및 로컬 SQLite에 동시 Upsert 저장
        (다일 작업 2days, 3days 등 감지 시 일자별 9.0시간 레코드로 자동 분할하여 저장)
        """
        if not records:
            return 0

        # 🌟 다일(Multi-day) 작업 자동 분할 (2days -> 일자별 9h씩 2건 전개)
        expanded_records: List[WorkLogRecord] = []
        for r in records:
            r_dict = r.to_dict()
            if is_multiday_record(r_dict):
                splits = split_multiday_record(r_dict)
                for s in splits:
                    st_p = pd.to_datetime(s["start_time"]).to_pydatetime()
                    ed_p = pd.to_datetime(s["end_time"]).to_pydatetime() if s.get("end_time") else None
                    expanded_records.append(WorkLogRecord(
                        msg_hash=s["msg_hash"],
                        log_type=s.get("log_type") or "작업",
                        worker_name=s.get("worker_name") or "",
                        worker_title=s.get("worker_title") or "",
                        worker_team=s.get("worker_team") or "",
                        client_name=s.get("client_name") or "",
                        task_description=s.get("task_description") or "",
                        estimated_minutes=int(s.get("estimated_minutes") or 540),
                        actual_minutes=int(s.get("actual_minutes") or 540),
                        start_time=st_p,
                        end_time=ed_p,
                        status=s.get("status") or "COMPLETED",
                        is_night_work=False,
                        is_weekend_work=bool(s.get("is_weekend_work")),
                        raw_start_message=str(s.get("raw_start_message") or ""),
                        raw_end_message=str(s.get("raw_end_message") or "")
                    ))
            else:
                expanded_records.append(r)
        records = expanded_records

        # 1. Supabase 클라우드 DB 저장
        if self.use_supabase and self.supabase:
            try:
                payloads = []
                for r in records:
                    st_str = r.start_time.strftime("%Y-%m-%d %H:%M") if hasattr(r.start_time, "strftime") else str(r.start_time)[:16]
                    ed_str = (r.end_time.strftime("%Y-%m-%d %H:%M") if hasattr(r.end_time, "strftime") else str(r.end_time)[:16]) if r.end_time else None
                    payloads.append({
                        "msg_hash": r.msg_hash,
                        "log_type": r.log_type,
                        "worker_name": r.worker_name,
                        "worker_title": r.worker_title,
                        "worker_team": r.worker_team,
                        "client_name": r.client_name,
                        "task_description": r.task_description,
                        "estimated_minutes": r.estimated_minutes,
                        "actual_minutes": r.actual_minutes,
                        "start_time": st_str,
                        "end_time": ed_str,
                        "status": r.status,
                        "is_night_work": r.is_night_work,
                        "is_weekend_work": r.is_weekend_work,
                        "raw_start_message": r.raw_start_message,
                        "raw_end_message": r.raw_end_message
                    })
                
                # 🛡️ 완료(COMPLETED) 작업의 진행중(PENDING) 강등/원복 원천 차단 가드:
                # 이미 COMPLETED로 확정된 레코드가 신규 수집기의 PENDING에 의해 덮어써지지 않도록 기존 완료 상태 보존
                pending_hashes = [p["msg_hash"] for p in payloads if p.get("status") == "PENDING"]
                if pending_hashes:
                    try:
                        # 100개 단위로 기존 COMPLETED 레코드 조회
                        completed_map = {}
                        for i in range(0, len(pending_hashes), 100):
                            sub_hashes = pending_hashes[i:i+100]
                            res_c = self.supabase.table("worktime_work_logs") \
                                .select("msg_hash, status, end_time, actual_minutes, raw_end_message") \
                                .in_("msg_hash", sub_hashes) \
                                .eq("status", "COMPLETED") \
                                .execute()
                            if res_c.data:
                                for r_c in res_c.data:
                                    completed_map[r_c["msg_hash"]] = r_c
                        
                        # 이미 COMPLETED인 레코드는 PENDING으로 다운그레이드되지 않도록 복원
                        if completed_map:
                            for p in payloads:
                                h = p.get("msg_hash")
                                if h in completed_map and p.get("status") == "PENDING":
                                    old_c = completed_map[h]
                                    p["status"] = "COMPLETED"
                                    p["end_time"] = old_c.get("end_time")
                                    p["actual_minutes"] = old_c.get("actual_minutes") or p.get("estimated_minutes") or 0
                                    p["raw_end_message"] = old_c.get("raw_end_message") or p.get("raw_end_message") or ""
                    except Exception as e_guard:
                        print(f"[Supabase 완료 보호 가드 알림]: {e_guard}")

                # 100개 단위 배치 Upsert
                for i in range(0, len(payloads), 100):
                    batch = payloads[i:i+100]
                    self.supabase.table("worktime_work_logs").upsert(batch, on_conflict="msg_hash").execute()
                print(f"[DB] [Cloud] Supabase에 {len(records)}건 Upsert 완료")
            except Exception as e:
                print(f"[DB 오류] Supabase 저장 실패 (로컬 DB 백업 유지): {e}")

        # 2. 로컬 SQLite 백업 저장
        saved_count = 0
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            for r in records:
                st_str = r.start_time.strftime("%Y-%m-%d %H:%M") if hasattr(r.start_time, "strftime") else str(r.start_time)[:16]
                ed_str = (r.end_time.strftime("%Y-%m-%d %H:%M") if hasattr(r.end_time, "strftime") else str(r.end_time)[:16]) if r.end_time else None
                cursor.execute("""
                    INSERT INTO work_logs (
                        msg_hash, log_type, worker_name, worker_title, worker_team,
                        client_name, task_description, estimated_minutes, actual_minutes,
                        start_time, end_time, status, is_night_work, is_weekend_work,
                        raw_start_message, raw_end_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(msg_hash) DO UPDATE SET
                        actual_minutes = CASE WHEN work_logs.status = 'COMPLETED' AND excluded.status = 'PENDING' THEN work_logs.actual_minutes ELSE excluded.actual_minutes END,
                        end_time = CASE WHEN work_logs.status = 'COMPLETED' AND excluded.status = 'PENDING' THEN work_logs.end_time ELSE excluded.end_time END,
                        status = CASE WHEN work_logs.status = 'COMPLETED' AND excluded.status = 'PENDING' THEN work_logs.status ELSE excluded.status END,
                        raw_end_message = CASE WHEN work_logs.status = 'COMPLETED' AND excluded.status = 'PENDING' THEN work_logs.raw_end_message ELSE excluded.raw_end_message END,
                        is_night_work = excluded.is_night_work,
                        worker_title = CASE WHEN excluded.worker_title != '' THEN excluded.worker_title ELSE work_logs.worker_title END,
                        worker_team = CASE WHEN excluded.worker_team != '' THEN excluded.worker_team ELSE work_logs.worker_team END
                """, (
                    r.msg_hash, r.log_type, r.worker_name, r.worker_title, r.worker_team,
                    r.client_name, r.task_description, r.estimated_minutes, r.actual_minutes,
                    st_str, ed_str,
                    r.status, 1 if r.is_night_work else 0, 1 if r.is_weekend_work else 0,
                    r.raw_start_message, r.raw_end_message
                ))
            conn.commit()
            conn.close()
            saved_count = len(records)
        except Exception as e:
            print(f"[DB 오류] 로컬 SQLite 저장 실패: {e}")

        return saved_count

    def resolve_expired_pending_tasks(self, df_source: Optional[pd.DataFrame] = None) -> List[WorkLogRecord]:
        """
        DB에 존재하는 PENDING(진행 중) 레코드 중 시작 시각으로부터
        48시간(다일 작업은 예정일수*24h + 48h)이 경과한 작업을
        시작 보고 기준 COMPLETED(완료)로 자동 승격하여 Supabase 및 로컬 DB에 영구 반영
        """
        try:
            if df_source is not None and not df_source.empty:
                if "status" in df_source.columns:
                    pend_rows = df_source[df_source["status"] == "PENDING"]
                else:
                    return []
            else:
                # DB 직접 조회 (Supabase 우선, 없으면 SQLite)
                if self.use_supabase and self.supabase:
                    res = self.supabase.table("worktime_work_logs").select("*").eq("status", "PENDING").execute()
                    pend_rows = pd.DataFrame(res.data or [])
                else:
                    conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
                    pend_rows = pd.read_sql_query("SELECT * FROM work_logs WHERE status='PENDING'", conn)
                    conn.close()

            if pend_rows.empty:
                return []

            now = get_current_kst_time()
            resolved_records: List[WorkLogRecord] = []

            for _, r in pend_rows.iterrows():
                st = r.get("start_time")
                if pd.isna(st) or not st:
                    continue
                if isinstance(st, str):
                    try:
                        st = datetime.fromisoformat(st.replace("Z", ""))
                    except Exception:
                        continue
                elif hasattr(st, "to_pydatetime"):
                    st = st.to_pydatetime()
                if hasattr(st, "tzinfo") and st.tzinfo:
                    st = st.replace(tzinfo=None)

                raw_msg = str(r.get("raw_start_message", "") or "")
                est_mins = int(r.get("estimated_minutes", 0) or 0)

                threshold_hours = get_pending_timeout_hours(raw_msg, est_mins)
                elapsed_hours = (now - st).total_seconds() / 3600.0

                if elapsed_hours >= threshold_hours:
                    auto_actual = est_mins if est_mins > 0 else 60
                    auto_end_time = st + timedelta(minutes=auto_actual)
                    is_night = check_is_night_work(st, auto_end_time, raw_msg, est_mins, auto_actual)
                    is_weekend = check_is_weekend_work(st, auto_end_time, raw_msg, est_mins, auto_actual)

                    resolved_record = WorkLogRecord(
                        msg_hash=str(r.get("msg_hash", "")),
                        log_type=str(r.get("log_type", "작업")),
                        worker_name=str(r.get("worker_name", "")),
                        worker_title=str(r.get("worker_title", "")),
                        worker_team=str(r.get("worker_team", "")),
                        client_name=str(r.get("client_name", "")),
                        task_description=str(r.get("task_description", "")),
                        estimated_minutes=est_mins,
                        actual_minutes=auto_actual,
                        start_time=st,
                        end_time=auto_end_time,
                        status="COMPLETED",
                        is_night_work=is_night,
                        is_weekend_work=is_weekend,
                        raw_start_message=raw_msg,
                        raw_end_message=f"[자동완료] {int(threshold_hours)}시간 경과로 시작보고 기준 완료 처리"
                    )
                    resolved_records.append(resolved_record)

            if resolved_records:
                print(f"[DB] [자동완료 배치] {len(resolved_records)}건의 48시간 만료 미완료 작업을 COMPLETED로 승격 저장합니다.")
                self.save_work_logs(resolved_records)
                return resolved_records

            return []
        except Exception as e:
            print(f"[DB 오류] 자동완료 배치 예외: {e}")
            return []

    def resolve_stale_pending_tasks(self, msg_hashes: List[str], custom_minutes_map: Optional[Dict[str, int]] = None) -> int:
        """
        24시간 이상 방치된 미완료(PENDING) 작업들을 관리자가 수동 또는 예정시간 기준으로 즉시 완료(COMPLETED) 마감
        """
        if not msg_hashes:
            return 0

        updated_count = 0
        now = get_current_kst_time()
        now_str = now.strftime("%Y-%m-%d %H:%M")
        minutes_map = custom_minutes_map or {}

        # 1. 대상 레코드 정보 조회 (예정시간 등 파악)
        if self.use_supabase and self.supabase:
            try:
                res = self.supabase.table("worktime_work_logs").select("*").in_("msg_hash", msg_hashes).execute()
                records = res.data or []
                for r in records:
                    m_hash = r.get("msg_hash")
                    custom_mins = minutes_map.get(m_hash)
                    est_m = int(r.get("estimated_minutes") or 0)
                    act_m = custom_mins if (custom_mins is not None and custom_mins > 0) else (est_m if est_m > 0 else 60)
                    
                    st_str = r.get("start_time")
                    try:
                        st_dt = pd.to_datetime(st_str).to_pydatetime()
                        end_dt = st_dt + timedelta(minutes=act_m)
                        end_str = end_dt.strftime("%Y-%m-%d %H:%M")
                    except Exception:
                        end_str = now_str
                        st_dt = now
                        end_dt = now

                    is_night = check_is_night_work(st_dt, end_dt, r.get("raw_start_message", ""), est_m, act_m)
                    is_weekend = check_is_weekend_work(st_dt, end_dt, r.get("raw_start_message", ""), est_m, act_m)

                    up_payload = {
                        "status": "COMPLETED",
                        "actual_minutes": act_m,
                        "end_time": end_str,
                        "is_night_work": is_night,
                        "is_weekend_work": is_weekend,
                        "raw_end_message": f"[관리자 수동 마감] {round(act_m / 60.0, 1)}시간 완료 처리 ({now_str})"
                    }
                    self.supabase.table("worktime_work_logs").update(up_payload).eq("msg_hash", m_hash).execute()
                    updated_count += 1
            except Exception as e:
                print(f"[DB 오류] Supabase 미마감 작업 정리 실패: {e}")

        # 2. 로컬 SQLite 동기화
        for db_file in [config.LOCAL_DB_PATH, "kakao_work.db", "data/kakao_work.db"]:
            if Path(str(db_file)).exists():
                try:
                    conn = sqlite3.connect(str(db_file))
                    c = conn.cursor()
                    for m_hash in msg_hashes:
                        c.execute("SELECT estimated_minutes, start_time, raw_start_message FROM work_logs WHERE msg_hash=?", (m_hash,))
                        row = c.fetchone()
                        if row:
                            custom_mins = minutes_map.get(m_hash)
                            est_m = int(row[0] or 0)
                            act_m = custom_mins if (custom_mins is not None and custom_mins > 0) else (est_m if est_m > 0 else 60)
                            st_str = row[1]
                            raw_msg = str(row[2] or "")
                            try:
                                st_dt = pd.to_datetime(st_str).to_pydatetime()
                                end_dt = st_dt + timedelta(minutes=act_m)
                                end_str = end_dt.strftime("%Y-%m-%d %H:%M")
                            except Exception:
                                end_str = now_str
                                st_dt = now
                                end_dt = now
                            is_night = int(check_is_night_work(st_dt, end_dt, raw_msg, est_m, act_m))
                            is_weekend = int(check_is_weekend_work(st_dt, end_dt, raw_msg, est_m, act_m))
                            c.execute("""
                                UPDATE work_logs 
                                SET status='COMPLETED', actual_minutes=?, end_time=?, is_night_work=?, is_weekend_work=?, raw_end_message=?
                                WHERE msg_hash=?
                            """, (act_m, end_str, is_night, is_weekend, f"[관리자 수동 마감] {round(act_m / 60.0, 1)}시간 완료 처리 ({now_str})", m_hash))
                            if not (self.use_supabase and self.supabase):
                                updated_count += 1
                    conn.commit()
                    conn.close()
                except Exception as e:
                    print(f"[DB 오류] SQLite 미마감 작업 정리 실패: {e}")

        return updated_count

    def fetch_all_work_logs(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> pd.DataFrame:
        """
        Supabase 클라우드 DB에서 데이터를 최우선 조회 (오프라인 시 로컬 SQLite 조회)
        - start_date, end_date 지정 시 기간 범위 최적화 쿼리 적용
        - 48시간 경과한 PENDING 작업은 자동으로 COMPLETED 승격 처리
        """
        df = None
        if self.use_supabase and self.supabase:
            try:
                # Supabase 페이지네이션을 통해 10,000건 이상도 전수 조회
                all_data = []
                page_size = 1000
                start = 0
                while True:
                    query = self.supabase.table("worktime_work_logs")\
                        .select("*")\
                        .order("start_time", desc=True)
                    if start_date:
                        query = query.gte("start_time", f"{start_date} 00:00:00")
                    if end_date:
                        query = query.lte("start_time", f"{end_date} 23:59:59")
                    res = query.range(start, start + page_size - 1).execute()
                    rows = res.data or []
                    all_data.extend(rows)
                    if len(rows) < page_size:
                        break
                    start += page_size
                    
                df = pd.DataFrame(all_data)

                # 💾 로컬 SQLite 오프라인 백업 DB에도 최신 데이터 자동 동기화 (전체 조회 시에만)
                if not df.empty and not start_date and not end_date:
                    self._sync_to_local_sqlite(df)
            except Exception as e:
                print(f"[DB 오류] Supabase 조회 실패, 로컬 SQLite로 대체: {e}")

        # 로컬 SQLite Fallback
        if df is None:
            try:
                conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
                sql = "SELECT * FROM work_logs WHERE 1=1"
                params = []
                if start_date:
                    sql += " AND start_time >= ?"
                    params.append(f"{start_date} 00:00:00")
                if end_date:
                    sql += " AND start_time <= ?"
                    params.append(f"{end_date} 23:59:59")
                sql += " ORDER BY start_time DESC"
                df = pd.read_sql_query(sql, conn, params=params)
                conn.close()
            except Exception as e:
                print(f"[DB 오류] SQLite 데이터 조회 실패: {e}")
                return self._process_dataframe(pd.DataFrame())

        # 48시간 이상 경과한 잔여 PENDING 작업 검사 및 자동 완료 승격
        if not df.empty and "status" in df.columns and (df["status"] == "PENDING").any():
            try:
                resolved_records = self.resolve_expired_pending_tasks(df)
                if resolved_records:
                    for rec in resolved_records:
                        mask = df["msg_hash"] == rec.msg_hash
                        if mask.any():
                            df.loc[mask, "status"] = "COMPLETED"
                            df.loc[mask, "actual_minutes"] = rec.actual_minutes
                            ed_str = rec.end_time.strftime("%Y-%m-%d %H:%M") if rec.end_time else None
                            df.loc[mask, "end_time"] = ed_str
                            df.loc[mask, "raw_end_message"] = rec.raw_end_message
                            df.loc[mask, "is_night_work"] = rec.is_night_work
                            df.loc[mask, "is_weekend_work"] = rec.is_weekend_work
            except Exception as e:
                print(f"[DB 오류] PENDING 자동승격 반영 오류: {e}")

        return self._process_dataframe(df)

    def _sync_to_local_sqlite(self, df: pd.DataFrame):
        """Supabase에서 조회한 최신 데이터를 로컬 SQLite에 고속 일괄 동기화 (executemany 최적화)"""
        if df.empty:
            return
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            
            def _col_list(col_name: str, default: Any) -> list:
                if col_name in df.columns:
                    return df[col_name].tolist()
                return [default] * len(df)

            msg_hashes = _col_list("msg_hash", "")
            log_types = _col_list("log_type", "작업")
            worker_names = _col_list("worker_name", "")
            worker_titles = _col_list("worker_title", "")
            worker_teams = _col_list("worker_team", "")
            client_names = _col_list("client_name", "")
            task_descs = _col_list("task_description", "")
            est_mins = _col_list("estimated_minutes", 0)
            act_mins = _col_list("actual_minutes", 0)
            start_times = _col_list("start_time", "")
            end_times = _col_list("end_time", None)
            statuses = _col_list("status", "COMPLETED")
            is_nights = _col_list("is_night_work", False)
            is_weekends = _col_list("is_weekend_work", False)
            raw_starts = _col_list("raw_start_message", "")
            raw_ends = _col_list("raw_end_message", "")

            batch_data = []
            for (
                msg_hash, log_type, worker_name, worker_title, worker_team,
                client_name, task_desc, est_m, act_m, st_raw, ed_raw,
                status, is_night, is_weekend, raw_s, raw_e
            ) in zip(
                msg_hashes, log_types, worker_names, worker_titles, worker_teams,
                client_names, task_descs, est_mins, act_mins, start_times, end_times,
                statuses, is_nights, is_weekends, raw_starts, raw_ends
            ):
                if not msg_hash:
                    continue
                st_val = str(st_raw if pd.notna(st_raw) else "")[:16]
                ed_val = str(ed_raw)[:16] if pd.notna(ed_raw) and ed_raw else ""
                est_i = int(est_m) if pd.notna(est_m) and est_m else 0
                act_i = int(act_m) if pd.notna(act_m) and act_m else 0
                batch_data.append((
                    str(msg_hash),
                    str(log_type if pd.notna(log_type) else "작업"),
                    str(worker_name if pd.notna(worker_name) else ""),
                    str(worker_title if pd.notna(worker_title) else ""),
                    str(worker_team if pd.notna(worker_team) else ""),
                    str(client_name if pd.notna(client_name) else ""),
                    str(task_desc if pd.notna(task_desc) else ""),
                    est_i,
                    act_i,
                    st_val,
                    ed_val,
                    str(status if pd.notna(status) else "COMPLETED"),
                    1 if bool(is_night) and pd.notna(is_night) else 0,
                    1 if bool(is_weekend) and pd.notna(is_weekend) else 0,
                    str(raw_s if pd.notna(raw_s) else ""),
                    str(raw_e if pd.notna(raw_e) else ""),
                ))
                
            if batch_data:
                cursor.executemany("""
                    INSERT INTO work_logs (
                        msg_hash, log_type, worker_name, worker_title, worker_team,
                        client_name, task_description, estimated_minutes, actual_minutes,
                        start_time, end_time, status, is_night_work, is_weekend_work,
                        raw_start_message, raw_end_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(msg_hash) DO UPDATE SET
                        actual_minutes=excluded.actual_minutes,
                        end_time=excluded.end_time,
                        status=excluded.status,
                        is_night_work=excluded.is_night_work,
                        raw_end_message=excluded.raw_end_message
                """, batch_data)
                conn.commit()
            conn.close()
        except Exception:
            pass

    def _process_dataframe(self, df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return pd.DataFrame(columns=[
                "id", "msg_hash", "log_type", "worker_name", "worker_title", "worker_team",
                "client_name", "task_description", "estimated_minutes", "actual_minutes",
                "start_time", "end_time", "status", "is_night_work", "is_weekend_work",
                "actual_hours", "estimated_hours", "month_str", "date_str", "week_str", "week_label"
            ])
        
        # T와 공백이 혼재되어도 NaT로 증발하지 않도록 공백으로 정규화 후 안전 파싱
        df["start_time"] = pd.to_datetime(df["start_time"].astype(str).str.replace("T", " "), errors="coerce")
        if "end_time" in df.columns:
            df["end_time"] = pd.to_datetime(df["end_time"].astype(str).str.replace("T", " "), errors="coerce")
            
        df["actual_minutes"] = pd.to_numeric(df.get("actual_minutes", 0), errors="coerce").fillna(0).astype(int)
        df["estimated_minutes"] = pd.to_numeric(df.get("estimated_minutes", 0), errors="coerce").fillna(0).astype(int)
        
        if "status" not in df.columns:
            df["status"] = "COMPLETED"
        else:
            df["status"] = df["status"].fillna("COMPLETED").astype(str)
        
        df["actual_hours"] = (df["actual_minutes"] / 60.0).round(1)
        df["estimated_hours"] = (df["estimated_minutes"] / 60.0).round(1)
        
        valid_dates = df["start_time"].dropna()
        if not valid_dates.empty:
            df["month_str"] = df["start_time"].dt.strftime("%Y-%m")
            df["date_str"] = df["start_time"].dt.strftime("%Y-%m-%d")
            
            # 주차 레이블 생성 (고유 날짜(date_str)별로 1회만 계산하여 매핑 -> 수천 건 루프 제거)
            import calendar
            from datetime import date as d_date, timedelta as d_timedelta
            def _calc_week_label_from_str(d_str: str) -> str:
                if not d_str or pd.isna(d_str):
                    return "미정"
                try:
                    parts = str(d_str)[:10].split("-")
                    y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
                    target_date = d_date(y, m, d)
                    last_day_num = calendar.monthrange(y, m)[1]
                    cur_start = d_date(y, m, 1)
                    week_num = 1
                    while cur_start.day <= last_day_num:
                        days_to_sun = 6 - cur_start.weekday()
                        cur_sun = cur_start + d_timedelta(days=days_to_sun)
                        cur_end = min(cur_sun, d_date(y, m, last_day_num))
                        if cur_start <= target_date <= cur_end:
                            return f"{y:04d}-{m:02d} {week_num}주차 ({cur_start.strftime('%m/%d')}~{cur_end.strftime('%m/%d')})"
                        cur_start = cur_end + d_timedelta(days=1)
                        week_num += 1
                        if cur_start.month != m:
                            break
                    return f"{y:04d}-{m:02d} 1주차"
                except Exception:
                    return "미정"

            unique_dates = df["date_str"].dropna().unique()
            date_to_week_map = {ds: _calc_week_label_from_str(ds) for ds in unique_dates}
            df["week_label"] = df["date_str"].map(date_to_week_map).fillna("미정")
            df["week_str"] = df["start_time"].dt.strftime("%Y-%U주")
        else:
            now_kst = get_current_kst_time()
            df["month_str"] = now_kst.strftime("%Y-%m")
            df["date_str"] = now_kst.strftime("%Y-%m-%d")
            df["week_label"] = f"{now_kst.strftime('%Y-%m')} 1주차"
            df["week_str"] = now_kst.strftime("%Y-%U주")

        df["is_night_work"] = df.get("is_night_work", 0).astype(bool)
        df["is_weekend_work"] = df.get("is_weekend_work", 0).astype(bool)

        # 정부 지정 임시공휴일 등록분이 기존 수집된 작업에도 즉시 반영되도록 동적 체크
        try:
            from ..services.holiday_service import HolidayService
            custom_holidays = HolidayService.get_custom_holidays()
            if custom_holidays and "date_str" in df.columns:
                custom_h_dates = {str(h.get("holiday_date", "")).strip() for h in custom_holidays if h.get("holiday_date")}
                if custom_h_dates:
                    work_mins = pd.to_numeric(df.get("actual_minutes", 0), errors="coerce").fillna(0)
                    est_mins = pd.to_numeric(df.get("estimated_minutes", 0), errors="coerce").fillna(0)
                    eff_mins = work_mins.where(work_mins > 0, est_mins)
                    task_desc = df.get("task_description", pd.Series("", index=df.index)).astype(str)
                    is_leave = task_desc.str.contains("연차|반차|휴가|공가|병가", regex=True, na=False)
                    custom_h_mask = df["date_str"].isin(custom_h_dates) & (eff_mins >= 60) & (~is_leave)
                    if custom_h_mask.any():
                        df.loc[custom_h_mask, "is_weekend_work"] = True
        except Exception:
            pass
        
        return df

    def save_outlook_schedules(
        self,
        records: List[OutlookScheduleRecord],
        sync_delete: bool = True,
        sync_meta: Optional[Dict[str, Any]] = None
    ) -> int:
        """
        아웃룩 일정 레코드들을 Supabase(클라우드) 및 로컬 SQLite에 Upsert 저장하고,
        아웃룩에서 삭제된 일정(동기화 대상 기간 및 작업자 범위 내)을 DB에서도 감지하여 자동 삭제합니다.
        """
        if not records:
            return 0

        # 1. Supabase Cloud DB Upsert (200개 단위 안전 배치 처리)
        if self.use_supabase and self.supabase:
            try:
                rows = [r.to_dict() for r in records]
                for i in range(0, len(rows), 200):
                    batch = rows[i:i + 200]
                    self.supabase.table("worktime_outlook_schedules").upsert(batch, on_conflict="entry_id").execute()
                print(f"[DB] [Cloud] Supabase worktime_outlook_schedules에 {len(records)}건 Upsert 완료")
            except Exception as e:
                print(f"[DB 오류] Supabase 아웃룩 스케줄 저장 실패: {e}")

        # 2. 로컬 SQLite 백업 저장
        saved_count = 0
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
            cursor = conn.cursor()
            for r in records:
                cursor.execute("""
                    INSERT INTO outlook_schedules (
                        entry_id, worker_name, worker_team, subject, schedule_type,
                        start_time, end_time, duration_hours, is_all_day, is_leave,
                        leave_type, location, body, color_tag, created_by, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(entry_id) DO UPDATE SET
                        worker_name=excluded.worker_name,
                        worker_team=excluded.worker_team,
                        subject=excluded.subject,
                        schedule_type=excluded.schedule_type,
                        start_time=excluded.start_time,
                        end_time=excluded.end_time,
                        duration_hours=excluded.duration_hours,
                        is_all_day=excluded.is_all_day,
                        is_leave=excluded.is_leave,
                        leave_type=excluded.leave_type,
                        location=excluded.location,
                        body=excluded.body,
                        color_tag=excluded.color_tag,
                        created_by=excluded.created_by,
                        synced_at=excluded.synced_at
                """, (
                    r.entry_id, r.worker_name, r.worker_team, r.subject, r.schedule_type,
                    r.start_time, r.end_time, r.duration_hours,
                    1 if r.is_all_day else 0, 1 if r.is_leave else 0,
                    r.leave_type, r.location, r.body, r.color_tag, r.created_by, r.synced_at
                ))
            conn.commit()
            conn.close()
            saved_count = len(records)
        except Exception as e:
            print(f"[DB 오류] 로컬 SQLite 아웃룩 스케줄 저장 실패: {e}")

        # 3. 🗑️ 아웃룩에서 삭제된 일정 감지 및 DB 삭제 (동기화)
        if sync_delete and sync_meta and records:
            try:
                self._delete_removed_outlook_schedules(records, sync_meta)
            except Exception as e_del:
                print(f"[DB 오류] 아웃룩 삭제 일정 동기화 처리 중 오류: {e_del}")

        self.clear_outlook_cache()
        return saved_count

    def _delete_removed_outlook_schedules(
        self,
        current_records: List[OutlookScheduleRecord],
        sync_meta: Dict[str, Any]
    ) -> int:
        """
        아웃룩 수집 범위(동기화 대상 기간 및 대상 작업자) 내에서,
        더 이상 아웃룩에 존재하지 않는(사용자가 아웃룩에서 삭제한) 일정을 찾아
        로컬 SQLite 및 Supabase에서 동기화 삭제합니다.
        """
        start_time = sync_meta.get("start_time")
        end_time = sync_meta.get("end_time")
        target_workers = sync_meta.get("target_workers", [])

        if not start_time or not end_time or not target_workers:
            return 0

        current_entry_ids = set(r.entry_id for r in current_records if r.entry_id)
        if not current_entry_ids:
            return 0

        deleted_entry_ids = set()

        # 1. 로컬 SQLite에서 수집 범위 내 기존 entry_id 조회하여 삭제 대상 식별
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            placeholders = ",".join(["?"] * len(target_workers))
            sql = f"""
                SELECT entry_id FROM outlook_schedules
                WHERE start_time >= ? AND start_time <= ?
                AND worker_name IN ({placeholders})
            """
            cursor.execute(sql, [start_time, end_time] + list(target_workers))
            rows = cursor.fetchall()
            for row in rows:
                eid = row[0]
                if eid and eid not in current_entry_ids:
                    deleted_entry_ids.add(eid)

            if deleted_entry_ids:
                del_list = list(deleted_entry_ids)
                chunk_size = 100
                for i in range(0, len(del_list), chunk_size):
                    chunk = del_list[i:i + chunk_size]
                    del_placeholders = ",".join(["?"] * len(chunk))
                    cursor.execute(
                        f"DELETE FROM outlook_schedules WHERE entry_id IN ({del_placeholders})",
                        chunk
                    )
                conn.commit()
                print(f"[DB] [Local SQLite] [삭제 동기화] 아웃룩 삭제 감지: {len(deleted_entry_ids)}건 삭제 완료")
            conn.close()
        except Exception as e:
            print(f"[DB 오류] 로컬 SQLite 삭제 동기화 실패: {e}")

        # 2. Supabase Cloud DB에서도 삭제 대상 레코드 조회 및 삭제 (1,000건 이상 페이지네이션 대응)
        if self.use_supabase and self.supabase:
            try:
                page_size = 1000
                start_idx = 0
                while True:
                    query = self.supabase.table("worktime_outlook_schedules").select("entry_id")
                    query = query.gte("start_time", start_time).lte("start_time", end_time)
                    query = query.in_("worker_name", target_workers)
                    res = query.range(start_idx, start_idx + page_size - 1).execute()
                    rows = res.data or []
                    for item in rows:
                        eid = item.get("entry_id")
                        if eid and eid not in current_entry_ids:
                            deleted_entry_ids.add(eid)
                    if len(rows) < page_size:
                        break
                    start_idx += page_size

                if deleted_entry_ids:
                    del_list = list(deleted_entry_ids)
                    chunk_size = 50
                    for i in range(0, len(del_list), chunk_size):
                        chunk = del_list[i:i + chunk_size]
                        self.supabase.table("worktime_outlook_schedules").delete().in_("entry_id", chunk).execute()
                    print(f"[DB] [Cloud] [삭제 동기화] Supabase 아웃룩 삭제 감지: {len(deleted_entry_ids)}건 삭제 완료")
            except Exception as e:
                print(f"[DB 오류] Supabase 삭제 동기화 실패: {e}")

        return len(deleted_entry_ids)


    def fetch_outlook_schedules(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> pd.DataFrame:
        """
        아웃룩 일정 데이터프레임 조회 (30초 인메모리 캐시 + Supabase 1,000건 페이지네이션, Fallback 로컬 SQLite)
        """
        import time as _time
        now_ts = _time.time()
        cache_key = (start_date or "", end_date or "")

        # 1. 정확히 일치하는 캐시 히트 확인
        cached_item = self._outlook_cache.get(cache_key)
        if cached_item is not None and (now_ts - cached_item[0] < self.OUTLOOK_CACHE_TTL):
            return cached_item[1].copy()

        # 2. 전체 조회 캐시(("", ""))가 살아있다면 부분 날짜 조회도 메모리 슬라이싱으로 즉시 반환
        full_cached = self._outlook_cache.get(("", ""))
        if full_cached is not None and (now_ts - full_cached[0] < self.OUTLOOK_CACHE_TTL) and (start_date or end_date):
            full_df = full_cached[1]
            if full_df.empty or "start_time" not in full_df.columns:
                return full_df.copy()
            sub_df = full_df
            if start_date:
                sub_df = sub_df[sub_df["start_time"] >= pd.to_datetime(f"{start_date} 00:00:00")]
            if end_date:
                sub_df = sub_df[sub_df["start_time"] <= pd.to_datetime(f"{end_date} 23:59:59")]
            return sub_df.reset_index(drop=True).copy()

        df = pd.DataFrame()
        if self.use_supabase and self.supabase:
            try:
                all_rows = []
                page_size = 1000
                start_idx = 0
                while True:
                    query = self.supabase.table("worktime_outlook_schedules").select("*")
                    if start_date:
                        query = query.gte("start_time", f"{start_date} 00:00:00")
                    if end_date:
                        query = query.lte("start_time", f"{end_date} 23:59:59")
                    res = query.order("start_time").range(start_idx, start_idx + page_size - 1).execute()
                    rows = res.data or []
                    all_rows.extend(rows)
                    if len(rows) < page_size:
                        break
                    start_idx += page_size
                if all_rows:
                    df = pd.DataFrame(all_rows)
            except Exception as e:
                # 테이블이 아직 Supabase에 없을 경우 등 조용히 로컬 SQLite fallback
                df = pd.DataFrame()

        if df.empty:
            try:
                conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
                sql = "SELECT * FROM outlook_schedules WHERE 1=1"
                params = []
                if start_date:
                    sql += " AND start_time >= ?"
                    params.append(f"{start_date} 00:00:00")
                if end_date:
                    sql += " AND start_time <= ?"
                    params.append(f"{end_date} 23:59:59")
                sql += " ORDER BY start_time ASC"
                df = pd.read_sql_query(sql, conn, params=params)
                conn.close()
            except Exception as e:
                print(f"[DB 오류] 로컬 SQLite 아웃룩 스케줄 조회 실패: {e}")
                df = pd.DataFrame()

        if not df.empty:
            if "start_time" in df.columns:
                df["start_time"] = pd.to_datetime(df["start_time"], errors="coerce")
            if "end_time" in df.columns:
                df["end_time"] = pd.to_datetime(df["end_time"], errors="coerce")
            if "is_all_day" in df.columns:
                df["is_all_day"] = df["is_all_day"].astype(bool)
            if "is_leave" in df.columns:
                df["is_leave"] = df["is_leave"].astype(bool)

            # 🛡️ 다일 분할 일정(일일 9.0h)과 중복되는 과거 미분할 통짜 다일 일정(81.0h 등) 원천 차단
            if "start_time" in df.columns and "end_time" in df.columns and "duration_hours" in df.columns:
                df["duration_hours"] = pd.to_numeric(df["duration_hours"], errors="coerce").fillna(0.0)
                bad_mask = (df["start_time"].dt.date != df["end_time"].dt.date) & (df["duration_hours"] > 9.0)
                if bad_mask.any():
                    df = df[~bad_mask].reset_index(drop=True)
            if "duration_hours" in df.columns:
                df["duration_hours"] = pd.to_numeric(df["duration_hours"], errors="coerce").fillna(0.0)

        self._outlook_cache[cache_key] = (now_ts, df.copy())
        return df

    # -------------------------------------------------------------
    # 💰 예상 비용산정: 직급별 시간당 단가 (hourly_rates) 관리
    # -------------------------------------------------------------
    def get_hourly_rates(self) -> Dict[str, int]:
        """
        직급별 시간당 단가(원/h) 딕셔너리 반환 (30초 TTL 인메모리 캐시 지원)
        - 금고 언락 상태: 암호화된 단가를 RAM에서 즉시 복호화하여 반환
        - 금고 잠금 상태 (보안 금고 활성화 시): 보안 유지를 위해 0원 마스킹 반환
        - 금고 미설정 상태: 기존 평문 기본값 반환
        """
        from ..services.cost_vault_service import CostVaultService
        rates = {}
        is_vault_init = CostVaultService.is_vault_initialized()
        is_unlocked = CostVaultService.is_unlocked()
        now_ts = time.time()

        with self._cost_cache_lock:
            if self._rates_cache is not None:
                c_ts, c_init, c_unlock, c_data = self._rates_cache
                if (now_ts - c_ts) < self.COST_CACHE_TTL and c_init == is_vault_init and c_unlock == is_unlocked:
                    return dict(c_data)

        # 1. Supabase 시도
        if self.use_supabase and self.supabase:
            try:
                res = self.supabase.table("worktime_hourly_rates").select("job_title, hourly_rate").execute()
                if res.data:
                    # 암호화된 전용 페이로드 레코드(-99998) 탐색
                    for r in res.data:
                        jt = str(r.get("job_title", "")).strip()
                        val = int(r.get("hourly_rate", 0))
                        if val == -99998 and jt.startswith("__VAULT_RATES__:"):
                            if is_unlocked:
                                try:
                                    enc_payload = jt[len("__VAULT_RATES__:"):]
                                    dec_json = CostVaultService.decrypt_str(enc_payload)
                                    if dec_json:
                                        rates = json.loads(dec_json)
                                        rates = {k: int(v) for k, v in rates.items()}
                                        self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(rates))
                                        return rates
                                except Exception as e_dec:
                                    print(f"[CostVault] Supabase 단가 복호화 실패: {e_dec}")
                            elif is_vault_init:
                                # 잠겨 있는 경우 0원 마스킹
                                masked = {"수석": 0, "과장": 0, "대리": 0, "사원": 0}
                                self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(masked))
                                return masked
                    
                    # 일반 평문 레코드 폴백
                    for r in res.data:
                        t = str(r.get("job_title", "")).strip()
                        val = int(r.get("hourly_rate", 0))
                        if t and val >= 0 and not t.startswith("__"):
                            rates[t] = val
                    if rates and not is_vault_init:
                        self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(rates))
                        return rates
            except Exception:
                pass

        # 2. 로컬 SQLite 조회
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            cursor.execute("SELECT job_title, hourly_rate FROM hourly_rates")
            for t, val in cursor.fetchall():
                t = str(t).strip()
                if not t or t.startswith("__"):
                    continue
                if isinstance(val, str) and val.startswith("ENC:"):
                    if is_unlocked:
                        rates[t] = CostVaultService.decrypt_int(val, fallback=0)
                    elif is_vault_init:
                        rates[t] = 0
                else:
                    try:
                        rates[t] = int(val)
                    except ValueError:
                        rates[t] = 0
            conn.close()
            if rates:
                if is_vault_init and not is_unlocked:
                    masked = {"수석": 0, "과장": 0, "대리": 0, "사원": 0}
                    self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(masked))
                    return masked
                self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(rates))
                return rates
        except Exception as e:
            print(f"[DB 오류] 직급별 단가 로컬 조회 실패: {e}")

        # 기본 폴백값 (사원, 대리, 과장, 수석 4가지 고정)
        if is_vault_init and not is_unlocked:
            masked = {"수석": 0, "과장": 0, "대리": 0, "사원": 0}
            self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(masked))
            return masked

        default_fallback = {
            "수석": 80000,
            "과장": 60000,
            "대리": 50000,
            "사원": 35000
        }
        valid_titles = ["수석", "과장", "대리", "사원"]
        clean_rates = {k: rates.get(k, default_fallback[k]) for k in valid_titles}
        self._rates_cache = (now_ts, is_vault_init, is_unlocked, dict(clean_rates))
        return clean_rates

    def save_hourly_rates(self, rates: Dict[str, int]) -> bool:
        """
        직급별 시간당 단가 저장 (제로-트러스트 암호화 적용)
        - 금고 언락 상태: 암호화된 페이로드 및 로컬 암호문 저장, Supabase 평문은 0원 마스킹
        """
        if not rates:
            return False

        from ..services.cost_vault_service import CostVaultService
        is_unlocked = CostVaultService.is_unlocked()

        # 1. Supabase 저장 시도
        if self.use_supabase and self.supabase:
            try:
                if is_unlocked:
                    # 보안 모드: 단가 원본을 암호화하여 특수 레코드(-99998)에 보관
                    enc_payload = CostVaultService.encrypt_str(json.dumps(rates))
                    vault_record_key = f"__VAULT_RATES__:{enc_payload}"
                    self.supabase.table("worktime_hourly_rates").delete().eq("hourly_rate", -99998).execute()
                    self.supabase.table("worktime_hourly_rates").insert({"job_title": vault_record_key, "hourly_rate": -99998}).execute()

                    # 일반 레코드는 0원으로 마스킹 업서트 (해킹당해도 0원만 노출)
                    masked_payloads = [{"job_title": k.strip(), "hourly_rate": 0} for k, _ in rates.items() if k.strip()]
                    self.supabase.table("worktime_hourly_rates").upsert(masked_payloads).execute()
                else:
                    # 금고 미사용 시 기존 평문 저장
                    payloads = [{"job_title": k.strip(), "hourly_rate": int(v)} for k, v in rates.items() if k.strip()]
                    self.supabase.table("worktime_hourly_rates").upsert(payloads).execute()
            except Exception as e:
                print(f"[DB 오류] 직급별 단가 Supabase 저장 알림: {e}")

        # 2. 로컬 SQLite 저장
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            for k, v in rates.items():
                k_clean = str(k).strip()
                if not k_clean or k_clean.startswith("__"):
                    continue
                # 금고 언락 상태이면 로컬 SQLite에도 암호화하여 보관
                stored_val = CostVaultService.encrypt_int(v) if is_unlocked else int(v)
                cursor.execute("""
                    INSERT INTO hourly_rates (job_title, hourly_rate, updated_at)
                    VALUES (?, ?, datetime('now', 'localtime'))
                    ON CONFLICT(job_title) DO UPDATE SET
                        hourly_rate=excluded.hourly_rate,
                        updated_at=excluded.updated_at
                """, (k_clean, stored_val))
            conn.commit()
            conn.close()
            self.clear_cost_cache()
            return True
        except Exception as e:
            print(f"[DB 오류] 직급별 단가 로컬 SQLite 저장 실패: {e}")
            self.clear_cost_cache()
            return False

    # -------------------------------------------------------------
    # ⏱️ 예상 비용산정: 작업 시간 보정(수정) 오버라이드 관리
    # -------------------------------------------------------------
    def get_adjusted_hours_map(self) -> Dict[str, float]:
        """
        작업 고유 키(msg_hash)별 보정 인정 시간(h) 매핑 반환
        - 금고 언락 상태: 암호화된 시간 정상 복호화
        - 금고 잠금 상태: 암호화된 보정분은 오버라이드하지 않고 원본 공수 보존
        """
        rec_map = self.get_adjusted_records_map()
        return {k: v.get("adjusted_hours", 0.0) for k, v in rec_map.items()}

    def get_adjusted_records_map(self) -> Dict[str, Dict[str, Any]]:
        """
        작업 고유 키(msg_hash)별 보정 전체 레코드 매핑 반환 (30초 TTL 인메모리 캐시 지원)
        반환: {msg_hash: {"adjusted_hours": float, "original_hours": float, "note": str}}
        - 금고 언락 상태: 암호화된 note(ENC_ADJ:...)에서 원본 복호화
        - 금고 잠금 상태: 암호화된 보정 레코드는 건너뛰어 일반 대시보드에서 원본 공수가 0.0h로 증발하는 현상 방지
        """
        from ..services.cost_vault_service import CostVaultService
        is_vault_init = CostVaultService.is_vault_initialized()
        is_unlocked = CostVaultService.is_unlocked()
        now_ts = time.time()

        with self._cost_cache_lock:
            if self._adjusted_cache is not None:
                c_ts, c_init, c_unlock, c_data = self._adjusted_cache
                if (now_ts - c_ts) < self.COST_CACHE_TTL and c_init == is_vault_init and c_unlock == is_unlocked:
                    return {k: dict(v) for k, v in c_data.items()}

        rec_map = {}
        # 1. Supabase 시도 (1,000건 이상 전수 페이지네이션)
        if self.use_supabase and self.supabase:
            try:
                all_rows = []
                page_size = 1000
                start_idx = 0
                while True:
                    res = self.supabase.table("worktime_adjusted_work_logs") \
                        .select("msg_hash, adjusted_hours, original_hours, note") \
                        .range(start_idx, start_idx + page_size - 1) \
                        .execute()
                    rows = res.data or []
                    all_rows.extend(rows)
                    if len(rows) < page_size:
                        break
                    start_idx += page_size

                if all_rows:
                    for r in all_rows:
                        h_key = str(r.get("msg_hash", "")).strip()
                        raw_note = str(r.get("note", ""))
                        if not h_key:
                            continue

                        # 암호화된 페이로드 확인 (실패/잠금 시 절대 평문 분기로 누수되지 않도록 continue 보장)
                        if raw_note.startswith("ENC_ADJ:"):
                            if is_unlocked:
                                try:
                                    dec_json = CostVaultService.decrypt_str(raw_note[len("ENC_ADJ:"):])
                                    if dec_json:
                                        payload = json.loads(dec_json)
                                        rec_map[h_key] = {
                                            "adjusted_hours": float(payload.get("adjusted_hours", 0.0)),
                                            "original_hours": float(payload.get("original_hours", 0.0)),
                                            "note": str(payload.get("note", ""))
                                        }
                                except Exception:
                                    pass
                            continue

                        # 기존 평문 데이터
                        if not is_vault_init or is_unlocked:
                            rec_map[h_key] = {
                                "adjusted_hours": float(r.get("adjusted_hours", 0.0)),
                                "original_hours": float(r.get("original_hours", 0.0)),
                                "note": raw_note
                            }
                    if rec_map:
                        with self._cost_cache_lock:
                            self._adjusted_cache = (now_ts, is_vault_init, is_unlocked, {k: dict(v) for k, v in rec_map.items()})
                        return rec_map
            except Exception:
                pass

        # 2. 로컬 SQLite 조회
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
            cursor = conn.cursor()
            cursor.execute("SELECT msg_hash, adjusted_hours, original_hours, note FROM adjusted_work_logs")
            for h_key, adj_h, orig_h, note_val in cursor.fetchall():
                h_key = str(h_key).strip()
                if not h_key:
                    continue
                raw_note = str(note_val or "")
                if raw_note.startswith("ENC_ADJ:"):
                    if is_unlocked:
                        try:
                            dec_json = CostVaultService.decrypt_str(raw_note[len("ENC_ADJ:"):])
                            if dec_json:
                                payload = json.loads(dec_json)
                                rec_map[h_key] = {
                                    "adjusted_hours": float(payload.get("adjusted_hours", 0.0)),
                                    "original_hours": float(payload.get("original_hours", 0.0)),
                                    "note": str(payload.get("note", ""))
                                }
                        except Exception:
                            pass
                    continue

                # 기존 평문 레코드
                if not is_vault_init or is_unlocked:
                    rec_map[h_key] = {
                        "adjusted_hours": float(adj_h or 0.0),
                        "original_hours": float(orig_h or 0.0),
                        "note": raw_note
                    }
            conn.close()
        except Exception as e:
            print(f"[DB 오류] 보정 레코드 로컬 조회 실패: {e}")

        with self._cost_cache_lock:
            self._adjusted_cache = (now_ts, is_vault_init, is_unlocked, {k: dict(v) for k, v in rec_map.items()})
        return rec_map

    def save_adjusted_work_log(
        self,
        msg_hash: str,
        adjusted_hours: float,
        original_hours: float = 0.0,
        note: str = ""
    ) -> bool:
        """
        단건 작업 시간 보정 저장 (제로-트러스트 암호화 적용)
        """
        msg_hash = str(msg_hash).strip()
        if not msg_hash:
            return False

        from ..services.cost_vault_service import CostVaultService
        is_unlocked = CostVaultService.is_unlocked()

        # 암호화 페이로드 준비
        stored_note = str(note)
        stored_adj = float(adjusted_hours)
        stored_orig = float(original_hours)
        if is_unlocked:
            payload = {
                "adjusted_hours": float(adjusted_hours),
                "original_hours": float(original_hours),
                "note": str(note)
            }
            enc_str = CostVaultService.encrypt_str(json.dumps(payload))
            stored_note = f"ENC_ADJ:{enc_str}"
            stored_adj = 0.0
            stored_orig = 0.0

        # 1. Supabase 저장
        if self.use_supabase and self.supabase:
            try:
                self.supabase.table("worktime_adjusted_work_logs").upsert({
                    "msg_hash": msg_hash,
                    "adjusted_hours": stored_adj,
                    "original_hours": stored_orig,
                    "note": stored_note
                }).execute()
            except Exception as e:
                print(f"[DB 오류] 시간 보정 Supabase 저장 알림: {e}")

        # 2. 로컬 SQLite 저장 및 원본 테이블 동기화
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO adjusted_work_logs (msg_hash, adjusted_hours, original_hours, note, updated_at)
                VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                ON CONFLICT(msg_hash) DO UPDATE SET
                    adjusted_hours=excluded.adjusted_hours,
                    original_hours=excluded.original_hours,
                    note=excluded.note,
                    updated_at=excluded.updated_at
            """, (msg_hash, stored_adj, stored_orig, stored_note))

            conn.commit()
            conn.close()
            self.clear_cost_cache()
            return True
        except Exception as e:
            print(f"[DB 오류] 시간 보정 로컬 저장 실패: {e}")
            self.clear_cost_cache()
            return False

    def batch_save_adjusted_work_logs(self, records: List[Dict[str, Any]]) -> int:
        """
        다건 작업 시간 일괄 보정 저장 (제로-트러스트 암호화 적용)
        records: [{"msg_hash": str, "adjusted_hours": float, "original_hours": float, "note": str}, ...]
        """
        if not records:
            return 0

        from ..services.cost_vault_service import CostVaultService
        is_unlocked = CostVaultService.is_unlocked()

        # 1. Supabase 저장 시도
        if self.use_supabase and self.supabase:
            try:
                payloads = []
                for r in records:
                    mh = str(r.get("msg_hash", "")).strip()
                    if not mh:
                        continue
                    adj_h = float(r.get("adjusted_hours", 0.0))
                    orig_h = float(r.get("original_hours", 0.0))
                    note_val = str(r.get("note", ""))

                    if is_unlocked:
                        p_dict = {"adjusted_hours": adj_h, "original_hours": orig_h, "note": note_val}
                        enc_str = CostVaultService.encrypt_str(json.dumps(p_dict))
                        payloads.append({
                            "msg_hash": mh,
                            "adjusted_hours": 0.0,
                            "original_hours": 0.0,
                            "note": f"ENC_ADJ:{enc_str}"
                        })
                    else:
                        payloads.append({
                            "msg_hash": mh,
                            "adjusted_hours": adj_h,
                            "original_hours": orig_h,
                            "note": note_val
                        })
                if payloads:
                    self.supabase.table("worktime_adjusted_work_logs").upsert(payloads).execute()
            except Exception as e:
                print(f"[DB 오류] 다건 시간 보정 Supabase 저장 알림: {e}")

        # 2. 로컬 SQLite 일괄 트랜잭션 저장
        saved_count = 0
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            for r in records:
                mh = str(r.get("msg_hash", "")).strip()
                if not mh:
                    continue
                adj_h = float(r.get("adjusted_hours", 0.0))
                orig_h = float(r.get("original_hours", 0.0))
                note_val = str(r.get("note", ""))

                if is_unlocked:
                    p_dict = {"adjusted_hours": adj_h, "original_hours": orig_h, "note": note_val}
                    enc_str = CostVaultService.encrypt_str(json.dumps(p_dict))
                    st_adj, st_orig, st_note = 0.0, 0.0, f"ENC_ADJ:{enc_str}"
                else:
                    st_adj, st_orig, st_note = adj_h, orig_h, note_val

                cursor.execute("""
                    INSERT INTO adjusted_work_logs (msg_hash, adjusted_hours, original_hours, note, updated_at)
                    VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                    ON CONFLICT(msg_hash) DO UPDATE SET
                        adjusted_hours=excluded.adjusted_hours,
                        original_hours=excluded.original_hours,
                        note=excluded.note,
                        updated_at=excluded.updated_at
                """, (mh, st_adj, st_orig, st_note))

                saved_count += 1

            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[DB 오류] 다건 시간 보정 로컬 저장 실패: {e}")

        self.clear_cost_cache()
        return saved_count

    # -------------------------------------------------------------
    # 🕒 예상 비용산정: 작업 시간 수정 감사 이력 (Audit History) 관리
    # -------------------------------------------------------------
    def save_adjust_history(self, history_records: List[Dict[str, Any]]) -> int:
        """
        작업 시간 수정 감사 이력 다건 저장 (Supabase 및 로컬 SQLite)
        """
        if not history_records:
            return 0

        # 1. Supabase 저장 시도
        if self.use_supabase and self.supabase:
            try:
                self.supabase.table("worktime_adjust_history").insert(history_records).execute()
            except Exception as e:
                print(f"[DB] Supabase 감사 이력 저장 알림 (로컬 저장 유지): {e}")

        # 2. 로컬 SQLite 저장
        saved = 0
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            cursor = conn.cursor()
            for r in history_records:
                cursor.execute("""
                    INSERT INTO adjust_history (
                        msg_hash, work_date, worker_name, worker_title, client_name, task_description,
                        before_hours, after_hours, diff_hours, note, adjusted_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                """, (
                    str(r.get("msg_hash", "")),
                    str(r.get("work_date", "")),
                    str(r.get("worker_name", "")),
                    str(r.get("worker_title", "")),
                    str(r.get("client_name", "")),
                    str(r.get("task_description", "")),
                    float(r.get("before_hours", 0.0)),
                    float(r.get("after_hours", 0.0)),
                    float(r.get("diff_hours", 0.0)),
                    str(r.get("note", "")),
                    str(r.get("adjusted_by", "관리자"))
                ))
                saved += 1
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[DB 오류] 감사 이력 로컬 저장 실패: {e}")

        return saved

    def fetch_adjust_history(self, limit: int = 300) -> pd.DataFrame:
        """
        작업 시간 수정 감사 이력 조회 (최신순)
        """
        # 1. Supabase 시도
        if self.use_supabase and self.supabase:
            try:
                res = self.supabase.table("worktime_adjust_history")\
                    .select("*")\
                    .order("created_at", desc=True)\
                    .limit(limit)\
                    .execute()
                if res.data:
                    df = pd.DataFrame(res.data)
                    return df
            except Exception:
                pass

        # 2. 로컬 SQLite 조회
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH))
            sql = f"SELECT * FROM adjust_history ORDER BY id DESC LIMIT {int(limit)}"
            df = pd.read_sql_query(sql, conn)
            conn.close()
            return df
        except Exception as e:
            print(f"[DB 오류] 감사 이력 로컬 조회 실패: {e}")
            return pd.DataFrame()

    # -------------------------------------------------------------
    # 🧾 비용산정 > 기술지원료 (사이트 탭) 월간 정산 내역 CRUD
    # -------------------------------------------------------------
    TECH_SUPPORT_FEE_TABLE = "worktime_tech_support_fees"

    def check_tech_support_table_ready(self) -> tuple[bool, str]:
        """Supabase worktime_tech_support_fees 테이블 및 전담 확장 컬럼 준비 여부 진단"""
        if not (self.use_supabase and self.supabase):
            return False, "Supabase 클라우드 DB 미연결 (로컬 SQLite 모드)"
        try:
            self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                .select("id, fee_category, end_date, support_unit, rate_multiplier")\
                .limit(1)\
                .execute()
            return True, "OK"
        except Exception as e:
            return False, str(e)

    def replace_tech_support_fees_by_month(
        self,
        billing_ym: str,
        records: List[Dict[str, Any]],
        fee_category: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        특정 귀속연월(billing_ym)의 기술지원료 상세 내역(사이트·전담)을 DB에 일괄 교체(Replace) 저장.
        - fee_category가 지정되면 해당 구분만 교체, None이면 해당 월 전체를 새 파일 내역으로 교체.
        """
        ym = str(billing_ym or "").strip()
        if not ym or not records:
            return {
                "saved_count": 0,
                "supabase_synced": False,
                "local_saved": False,
                "error": "귀속연월 또는 저장할 레코드가 비어 있습니다."
            }

        normalized_rows: List[Dict[str, Any]] = []
        per_cat_seq: Dict[str, int] = {}
        for r in records:
            cat = str(r.get("fee_category") or fee_category or "사이트").strip() or "사이트"
            per_cat_seq[cat] = per_cat_seq.get(cat, 0) + 1
            raw_seq = r.get("row_seq")
            row_seq = int(raw_seq) if raw_seq is not None and int(raw_seq) > 0 else per_cat_seq[cat]
            work_date_val = str(r.get("work_date") or "").strip() or f"{ym}-01"
            end_date_val = str(r.get("end_date") or "").strip() or None
            raw_mult = r.get("rate_multiplier")
            mult_val = round(float(raw_mult), 4) if raw_mult not in (None, "") else None

            normalized_rows.append({
                "billing_ym": ym,
                "fee_category": cat,
                "row_seq": row_seq,
                "site_name": str(r.get("site_name") or "").strip(),
                "sales_dept": str(r.get("sales_dept") or "").strip(),
                "sales_rep": str(r.get("sales_rep") or "").strip(),
                "author_dept": str(r.get("author_dept") or "").strip(),
                "author_name": str(r.get("author_name") or "").strip(),
                "job_title": str(r.get("job_title") or "").strip(),
                "grade": str(r.get("grade") or "").strip(),
                "unit_price": int(round(float(r.get("unit_price") or 0))),
                "support_type": str(r.get("support_type") or "").strip(),
                "task_name": str(r.get("task_name") or "").strip(),
                "work_date": work_date_val,
                "end_date": end_date_val,
                "work_weekday": str(r.get("work_weekday") or "").strip(),
                "support_hours": round(float(r.get("support_hours") or 0.0), 2),
                "task_count": int(round(float(r.get("task_count") or 0))),
                "support_unit": str(r.get("support_unit") or "").strip(),
                "total_amount": int(round(float(r.get("total_amount") or 0))),
                "rate_multiplier": mult_val,
                "adj_support_hours": round(float(r.get("adj_support_hours") or 0.0), 2),
                "adj_task_count": int(round(float(r.get("adj_task_count") or 0))),
                "adj_total_amount": int(round(float(r.get("adj_total_amount") or 0))),
                "note": str(r.get("note") or "").strip(),
            })

        supabase_synced = False
        sb_error = ""
        if self.use_supabase and self.supabase:
            backup_rows: List[Dict[str, Any]] = []
            try:
                prev_query = self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                    .select("*")\
                    .eq("billing_ym", ym)
                if fee_category:
                    prev_query = prev_query.eq("fee_category", fee_category)
                prev_res = prev_query.limit(5000).execute()
                for row in (prev_res.data or []):
                    cleaned = {k: v for k, v in row.items() if k not in ("id", "created_at")}
                    backup_rows.append(cleaned)

                del_query = self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                    .delete()\
                    .eq("billing_ym", ym)
                if fee_category:
                    del_query = del_query.eq("fee_category", fee_category)
                del_query.execute()

                chunk_size = 500
                for start in range(0, len(normalized_rows), chunk_size):
                    chunk = normalized_rows[start:start + chunk_size]
                    self.supabase.table(self.TECH_SUPPORT_FEE_TABLE).insert(chunk).execute()
                supabase_synced = True
            except Exception as e:
                sb_error = str(e)
                print(f"[DB 오류] 기술지원료 Supabase 저장 실패: {e}")
                if backup_rows:
                    try:
                        rb_del = self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                            .delete()\
                            .eq("billing_ym", ym)
                        if fee_category:
                            rb_del = rb_del.eq("fee_category", fee_category)
                        rb_del.execute()
                        for start in range(0, len(backup_rows), 500):
                            self.supabase.table(self.TECH_SUPPORT_FEE_TABLE).insert(backup_rows[start:start + 500]).execute()
                    except Exception:
                        pass

        # 로컬 SQLite 원자적 교체
        local_saved = False
        local_count = 0
        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
            cursor = conn.cursor()
            if fee_category:
                cursor.execute(
                    "DELETE FROM tech_support_fees WHERE billing_ym = ? AND fee_category = ?",
                    (ym, fee_category),
                )
            else:
                cursor.execute("DELETE FROM tech_support_fees WHERE billing_ym = ?", (ym,))
            cursor.executemany("""
                INSERT INTO tech_support_fees (
                    billing_ym, fee_category, row_seq, site_name, sales_dept, sales_rep,
                    author_dept, author_name, job_title, grade, unit_price,
                    support_type, task_name, work_date, end_date, work_weekday,
                    support_hours, task_count, support_unit, total_amount, rate_multiplier,
                    adj_support_hours, adj_task_count, adj_total_amount, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (
                    r["billing_ym"], r["fee_category"], r["row_seq"], r["site_name"], r["sales_dept"], r["sales_rep"],
                    r["author_dept"], r["author_name"], r["job_title"], r["grade"], r["unit_price"],
                    r["support_type"], r["task_name"], r["work_date"], r["end_date"] or "", r["work_weekday"],
                    r["support_hours"], r["task_count"], r["support_unit"], r["total_amount"], r["rate_multiplier"],
                    r["adj_support_hours"], r["adj_task_count"], r["adj_total_amount"], r["note"]
                )
                for r in normalized_rows
            ])
            local_count = len(normalized_rows)
            conn.commit()
            conn.close()
            local_saved = True
        except Exception as e:
            print(f"[DB 오류] 기술지원료 로컬 SQLite 저장 실패: {e}")
            if not sb_error:
                sb_error = str(e)

        return {
            "saved_count": local_count if local_saved else (len(normalized_rows) if supabase_synced else 0),
            "supabase_synced": supabase_synced,
            "local_saved": local_saved,
            "error": sb_error,
        }

    def fetch_tech_support_fees(
        self,
        billing_yms: Optional[List[str]] = None,
        fee_category: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Supabase 우선(폴백: 로컬 SQLite) 기술지원료 내역 조회.
        """
        yms = [str(y).strip() for y in (billing_yms or []) if str(y).strip()]
        cat = str(fee_category or "").strip()

        if self.use_supabase and self.supabase:
            try:
                all_rows: List[Dict[str, Any]] = []
                page_size = 1000
                start = 0
                while True:
                    query = self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                        .select("*")\
                        .order("billing_ym", desc=True)\
                        .order("fee_category", desc=False)\
                        .order("row_seq", desc=False)\
                        .order("id", desc=False)
                    if yms:
                        query = query.in_("billing_ym", yms)
                    if cat:
                        query = query.eq("fee_category", cat)
                    res = query.range(start, start + page_size - 1).execute()
                    rows = res.data or []
                    all_rows.extend(rows)
                    if len(rows) < page_size:
                        break
                    start += page_size
                return pd.DataFrame(all_rows)
            except Exception as e:
                print(f"[DB 알림] 기술지원료 Supabase 조회 실패 (로컬 폴백): {e}")

        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
            sql = "SELECT * FROM tech_support_fees WHERE 1=1"
            params: List[Any] = []
            if yms:
                placeholders = ",".join("?" for _ in yms)
                sql += f" AND billing_ym IN ({placeholders})"
                params.extend(yms)
            if cat:
                sql += " AND fee_category = ?"
                params.append(cat)
            sql += " ORDER BY billing_ym DESC, fee_category ASC, row_seq ASC"
            df = pd.read_sql_query(sql, conn, params=params)
            conn.close()
            return df
        except Exception as e:
            print(f"[DB 오류] 기술지원료 로컬 조회 실패: {e}")
            return pd.DataFrame()

    def delete_tech_support_fees_by_month(self, billing_ym: str) -> bool:
        """특정 귀속연월(billing_ym) 기술지원료 데이터 삭제"""
        ym = str(billing_ym or "").strip()
        if not ym:
            return False

        ok = True
        if self.use_supabase and self.supabase:
            try:
                self.supabase.table(self.TECH_SUPPORT_FEE_TABLE)\
                    .delete()\
                    .eq("billing_ym", ym)\
                    .execute()
            except Exception as e:
                print(f"[DB 오류] 기술지원료 Supabase 월별 삭제 실패: {e}")
                ok = False

        try:
            conn = sqlite3.connect(str(config.LOCAL_DB_PATH), timeout=15.0)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM tech_support_fees WHERE billing_ym = ?", (ym,))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[DB 오류] 기술지원료 로컬 월별 삭제 실패: {e}")
            ok = False

        return ok


db_manager = DatabaseManager()

def fetch_outlook_schedules(start_date: Optional[str] = None, end_date: Optional[str] = None) -> pd.DataFrame:
    """모듈 레벨 안전 헬퍼"""
    return db_manager.fetch_outlook_schedules(start_date, end_date)

def save_outlook_schedules(
    records: List[OutlookScheduleRecord],
    sync_delete: bool = True,
    sync_meta: Optional[Dict[str, Any]] = None
) -> int:
    """모듈 레벨 안전 헬퍼"""
    return db_manager.save_outlook_schedules(records, sync_delete=sync_delete, sync_meta=sync_meta)

