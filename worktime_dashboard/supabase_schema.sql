-- ==============================================================================
-- 🚀 기술본부 업무 관리 시스템 Supabase 테이블 그룹핑 스키마 (worktime_ 접두사)
-- Supabase 대시보드의 [SQL Editor]에 복사하여 붙여넣고 [Run]을 실행하세요.
-- ==============================================================================

-- [OPTION A: 기존 테이블이 있는 경우 -> 0.01초 만에 이름 변경 및 데이터 100% 보존]
ALTER TABLE IF EXISTS public.work_logs RENAME TO worktime_work_logs;
ALTER TABLE IF EXISTS public.team_members RENAME TO worktime_team_members;
ALTER TABLE IF EXISTS public.reward_leave_logs RENAME TO worktime_reward_leave_logs;

-- ==============================================================================
-- [OPTION B: 신규 생성 (테이블이 없을 때 자동 생성)]
-- ==============================================================================

-- 1. 작업 로그 테이블 (worktime_work_logs)
CREATE TABLE IF NOT EXISTS public.worktime_work_logs (
    id BIGSERIAL PRIMARY KEY,
    msg_hash TEXT UNIQUE NOT NULL,                       -- 중복 방지용 고유 해시
    log_type VARCHAR(50) DEFAULT '작업',                 -- 작업 / 지원 / 점검 / 장애대응 등
    worker_name VARCHAR(100) NOT NULL,                   -- 담당자 이름 (예: 김태현)
    worker_company VARCHAR(100) DEFAULT '',              -- 소속 회사 (예: 상상인)
    worker_title VARCHAR(50) DEFAULT '',                 -- 직급 (예: 사원)
    worker_team VARCHAR(100) DEFAULT '',                 -- 팀명 (예: 기술 1팀)
    client_name VARCHAR(150) NOT NULL,                   -- 고객사명 (예: 국도화학)
    task_description TEXT NOT NULL,                      -- 상세 작업 내용
    estimated_minutes INTEGER DEFAULT 0,                 -- 예정 소요 시간(분)
    actual_minutes INTEGER DEFAULT 0,                    -- 실제 소요 시간(분)
    start_time TIMESTAMPTZ NOT NULL,                     -- 시작/보고 일시
    end_time TIMESTAMPTZ,                                -- 완료 일시
    status VARCHAR(30) DEFAULT 'COMPLETED',              -- COMPLETED(완료) / PENDING(진행중)
    is_night_work BOOLEAN DEFAULT FALSE,                 -- 야간 작업 여부 (22시~06시)
    is_weekend_work BOOLEAN DEFAULT FALSE,               -- 주말 작업 여부 (토/일)
    raw_start_message TEXT,                              -- 원본 시작 보고 메시지
    raw_end_message TEXT,                                -- 원본 완료 보고 메시지
    created_at TIMESTAMPTZ DEFAULT NOW(),                -- DB 등록 일시
    updated_at TIMESTAMPTZ DEFAULT NOW()                 -- DB 수정 일시
);

-- 검색 최적화 인덱스
CREATE INDEX IF NOT EXISTS idx_worktime_logs_start_time ON public.worktime_work_logs (start_time);
CREATE INDEX IF NOT EXISTS idx_worktime_logs_worker_name ON public.worktime_work_logs (worker_name);
CREATE INDEX IF NOT EXISTS idx_worktime_logs_client_name ON public.worktime_work_logs (client_name);
CREATE INDEX IF NOT EXISTS idx_worktime_logs_status ON public.worktime_work_logs (status);

-- RLS 활성화 및 권한 정책
ALTER TABLE public.worktime_work_logs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_work_logs" ON public.worktime_work_logs;
CREATE POLICY "Allow all access to worktime_work_logs"
ON public.worktime_work_logs FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);


-- 2. 팀원 소속 관리 테이블 (worktime_team_members)
CREATE TABLE IF NOT EXISTS public.worktime_team_members (
    worker_name VARCHAR(100) PRIMARY KEY,
    team_name VARCHAR(100) NOT NULL,
    job_title VARCHAR(50) DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

ALTER TABLE public.worktime_team_members ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_team_members" ON public.worktime_team_members;
CREATE POLICY "Allow all access to worktime_team_members"
ON public.worktime_team_members FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);


-- 3. 보상 휴가 관리 테이블 (worktime_reward_leave_logs)
CREATE TABLE IF NOT EXISTS public.worktime_reward_leave_logs (
    worker_name VARCHAR(100) NOT NULL,
    week_label VARCHAR(100) NOT NULL,
    leave_hours NUMERIC DEFAULT 0,
    note TEXT DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (worker_name, week_label)
);

ALTER TABLE public.worktime_reward_leave_logs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_reward_leave_logs" ON public.worktime_reward_leave_logs;
CREATE POLICY "Allow all access to worktime_reward_leave_logs"
ON public.worktime_reward_leave_logs FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);


-- 4. 메일 발송 이력 관리 테이블 (worktime_email_dispatch_logs)
CREATE TABLE IF NOT EXISTS public.worktime_email_dispatch_logs (
    id BIGSERIAL PRIMARY KEY,
    dispatch_type VARCHAR(50) NOT NULL,                 -- MANUAL_IMMEDIATE / AUTO_WEEKLY / AUTO_MONTHLY
    recipient_emails TEXT NOT NULL,                     -- 수신자 이메일 목록
    sender_email VARCHAR(150) NOT NULL,                 -- 발신 계정
    selected_team VARCHAR(100) DEFAULT '',              -- 대상 팀명 (예: 기술 1팀)
    period_label VARCHAR(150) DEFAULT '',               -- 대상 기간 라벨 (예: 기술 1팀 - 2026-09 월간 전체)
    subject TEXT DEFAULT '',                            -- 메일 제목
    status VARCHAR(30) NOT NULL,                        -- SUCCESS / FAILED
    created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (NOW() AT TIME ZONE 'Asia/Seoul') -- 발송 시각 (초 단위 KST 한국 시간, +00 없음)
);

-- 검색 최적화 인덱스
CREATE INDEX IF NOT EXISTS idx_worktime_email_logs_created_at ON public.worktime_email_dispatch_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_worktime_email_logs_dispatch_type ON public.worktime_email_dispatch_logs (dispatch_type);

-- RLS 활성화 및 권한 정책
ALTER TABLE public.worktime_email_dispatch_logs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_email_dispatch_logs" ON public.worktime_email_dispatch_logs;
CREATE POLICY "Allow all access to worktime_email_dispatch_logs"
ON public.worktime_email_dispatch_logs FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);

-- 5. 아웃룩 스케줄 관리 테이블 (worktime_outlook_schedules)
CREATE TABLE IF NOT EXISTS public.worktime_outlook_schedules (
    id BIGSERIAL PRIMARY KEY,
    entry_id TEXT UNIQUE NOT NULL,                       -- 아웃룩 고유 항목 ID
    worker_name VARCHAR(100) NOT NULL,                   -- 담당자 이름 (예: 김시우)
    worker_team VARCHAR(100) DEFAULT '미배정',            -- 팀명 (예: 기술 1팀)
    subject TEXT NOT NULL,                               -- 일정/약속 제목
    schedule_type VARCHAR(50) DEFAULT '작업',             -- 작업 / 회의 / 지원 / 기타
    start_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,     -- 시작 일시 (KST)
    end_time TIMESTAMP WITHOUT TIME ZONE NOT NULL,       -- 종료 일시 (KST)
    duration_hours NUMERIC DEFAULT 0.0,                  -- 소요 시간(시간)
    is_all_day BOOLEAN DEFAULT FALSE,                    -- 종일 일정 여부
    is_leave BOOLEAN DEFAULT FALSE,                      -- 휴가/연차/반차 여부
    leave_type VARCHAR(50) DEFAULT '',                   -- 연차 / 오전반차 / 오후반차 / 공가 등
    location TEXT DEFAULT '',                            -- 장소
    body TEXT DEFAULT '',                                -- 상세 본문
    color_tag VARCHAR(30) DEFAULT '#0284c7',             -- 표시 배지 색상
    created_by VARCHAR(100) DEFAULT '',                  -- 등록자/캘린더 소유자
    synced_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (NOW() AT TIME ZONE 'Asia/Seoul') -- 동기화 일시
);

-- 검색 최적화 인덱스
CREATE INDEX IF NOT EXISTS idx_worktime_outlook_start_time ON public.worktime_outlook_schedules (start_time);
CREATE INDEX IF NOT EXISTS idx_worktime_outlook_worker_name ON public.worktime_outlook_schedules (worker_name);
CREATE INDEX IF NOT EXISTS idx_worktime_outlook_is_leave ON public.worktime_outlook_schedules (is_leave);

-- RLS 활성화 및 권한 정책 (익명/로그인 모두 읽기/쓰기 허용)
ALTER TABLE public.worktime_outlook_schedules ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_outlook_schedules" ON public.worktime_outlook_schedules;
CREATE POLICY "Allow all access to worktime_outlook_schedules"
ON public.worktime_outlook_schedules FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);


-- 6. 기술지원료 사이트·전담 월간 정산 내역 테이블 (worktime_tech_support_fees)
CREATE TABLE IF NOT EXISTS public.worktime_tech_support_fees (
    id BIGSERIAL PRIMARY KEY,
    billing_ym VARCHAR(7) NOT NULL,                      -- 정산 귀속연월 (예: '2026-01')
    fee_category VARCHAR(20) NOT NULL DEFAULT '사이트',   -- 구분 ('사이트' | '전담')
    row_seq INTEGER NOT NULL,                            -- 해당 월·구분 시트 내 상세행 순번 (1..N)
    site_name TEXT NOT NULL,                             -- 사이트명
    sales_dept VARCHAR(100) DEFAULT '',                  -- 사업본부 구분
    sales_rep VARCHAR(100) DEFAULT '',                   -- 영업 담당자
    author_dept VARCHAR(100) DEFAULT '',                 -- 작성 부서명
    author_name VARCHAR(100) DEFAULT '',                 -- 작성자명
    job_title VARCHAR(50) DEFAULT '',                    -- 직급
    grade VARCHAR(50) DEFAULT '',                        -- 등급
    unit_price BIGINT DEFAULT 0,                         -- 단가
    support_type VARCHAR(150) DEFAULT '',                -- 지원유형 (사이트: 작업구분 / 전담: M/M, M/D 등)
    task_name TEXT DEFAULT '',                           -- 작업명 / 지원내용
    work_date DATE NOT NULL,                             -- 작업일 / 시작일 (YYYY-MM-DD)
    end_date DATE,                                       -- 종료일 (전담 전용, YYYY-MM-DD)
    work_weekday VARCHAR(10) NOT NULL,                   -- 요일 ('월'~'일')
    support_hours NUMERIC(10, 2) DEFAULT 0,              -- 원본 지원공수 / 전담 지원량(a)
    task_count INTEGER DEFAULT 0,                        -- 원본 작업 건
    support_unit VARCHAR(20) DEFAULT '',                 -- 전담 단위 ('일', '개월' 등)
    total_amount BIGINT DEFAULT 0,                       -- 원본 합계
    rate_multiplier NUMERIC(10, 4),                      -- 전담 할증요율(c)
    adj_support_hours NUMERIC(10, 2) DEFAULT 0,          -- 금액조정 기술지원료 > 지원공수
    adj_task_count INTEGER DEFAULT 0,                    -- 금액조정 기술지원료 > 작업 건
    adj_total_amount BIGINT DEFAULT 0,                   -- 금액조정 기술지원료 > 합계2 / 전담 확정금액
    note TEXT DEFAULT '',                                -- 비고
    created_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_wt_tsf_ym_cat_seq UNIQUE (billing_ym, fee_category, row_seq)
);

-- 기존 '사이트' 단독 테이블 보유 시 무손실 확장 마이그레이션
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

-- 검색 및 월별/누적 분석 최적화 인덱스
CREATE INDEX IF NOT EXISTS idx_wt_tsf_billing_ym ON public.worktime_tech_support_fees (billing_ym DESC);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_cat ON public.worktime_tech_support_fees (fee_category);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_work_date ON public.worktime_tech_support_fees (work_date DESC);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_site_name ON public.worktime_tech_support_fees (site_name);
CREATE INDEX IF NOT EXISTS idx_wt_tsf_author ON public.worktime_tech_support_fees (author_dept, author_name);

-- RLS 활성화 및 권한 정책 (익명/로그인 모두 읽기/쓰기 허용)
ALTER TABLE public.worktime_tech_support_fees ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "Allow all access to worktime_tech_support_fees" ON public.worktime_tech_support_fees;
CREATE POLICY "Allow all access to worktime_tech_support_fees"
ON public.worktime_tech_support_fees FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);



