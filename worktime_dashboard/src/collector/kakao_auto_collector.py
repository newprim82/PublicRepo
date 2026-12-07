import os
import re
import sys
import time
import threading
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional, Any
from pathlib import Path

from ..config import config
from ..parser.kakao_parser import RawKakaoMessage, KakaoMessageParser
from ..parser.reply_matcher import WorkLogMatcher, WorkLogRecord, get_current_kst_time
from ..database.supabase_client import db_manager
from ..services.collector_status_service import CollectorStatusService

# Windows 전용 모듈 안전 임포트
import ctypes
import urllib.request
import ssl

try:
    import win32gui
    import win32process
    import win32con
    import win32clipboard
    import win32api
    import pythoncom
    import uiautomation as auto
    WIN32_AVAILABLE = True
    # DPI 가상화 오차 방지 (해상도 및 윈도우 배율 125%/150% 변경 대응)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
except ImportError:
    WIN32_AVAILABLE = False

# Windows 전원 관리 절전 방지 플래그
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

def enable_windows_keep_alive():
    """대시보드 및 카톡 수집기가 실행되는 동안 Windows 시스템이 절전 모드(Sleep)로 진입하는 것을 차단"""
    try:
        if sys.platform == "win32":
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)
            log_trace("[🛡️ 절전 방지 활성화] Windows 시스템 절전 모드 진입이 원천 차단되었습니다. (24시간 상시 가동)")
    except Exception as e:
        log_trace(f"[절전 방지 설정 알림]: {e}")

def ping_streamlit_cloud_app():
    """10분마다 Streamlit Cloud 웹사이트로 가벼운 HTTP Ping을 전송하여 슬립 모드 진입을 원천 차단"""
    app_url = config.STREAMLIT_APP_URL
    if not app_url:
        return
    try:
        import requests
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        res = requests.get(
            app_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WorkLogCollector KeepAlive/1.0"},
            timeout=10,
            verify=False
        )
        log_trace(f"[🌐 Streamlit Cloud Keep-Alive] URL '{app_url}' 핑 성공 (상태 코드: {res.status_code})")
    except Exception as e:
        log_trace(f"[🌐 Streamlit Cloud 핑 알림]: {e}")



def safe_print(msg: str):
    """Windows 콘솔 cp949 인코딩 에러 방지 안전 출력 함수"""
    try:
        print(msg)
    except UnicodeEncodeError:
        try:
            print(msg.encode(sys.stdout.encoding or 'utf-8', errors='replace').decode(sys.stdout.encoding or 'utf-8'))
        except Exception:
            pass


MAX_LOG_FILE_BYTES = 5 * 1024 * 1024  # 5MB
KEEP_LOG_FILE_BYTES = 1 * 1024 * 1024  # 1MB


def log_trace(msg: str):
    """자동화 동작 상세 로그 파일 기록 (@AutomationLog.txt, 5MB 초과 시 자동 정리)"""
    safe_print(msg)
    try:
        log_file = config.BASE_DIR / "@AutomationLog.txt"
        if log_file.exists() and log_file.stat().st_size > MAX_LOG_FILE_BYTES:
            try:
                raw_bytes = log_file.read_bytes()
                tail_text = raw_bytes[-KEEP_LOG_FILE_BYTES:].decode("utf-8", errors="ignore")
                log_file.write_text(tail_text, encoding="utf-8")
            except Exception:
                pass
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{get_current_kst_time().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


# 글로벌 수집기 상태 추적
COLLECTOR_STATUS = {
    "is_running": False,
    "last_run_time": None,
    "next_run_time": None,
    "last_status": "대기 중",
    "last_result": None,
    "total_cycles": 0,
    "last_log_message": ""
}

# 현재 활성 스레드 ID 관리 및 동기화 락
_ACTIVE_THREAD_TOKEN = 0
_cycle_lock = threading.Lock()
_collector_start_lock = threading.Lock()
_collector_stop_event = threading.Event()
_last_execution_timestamp = 0

from ..common.time_utils import get_current_kst_time, KST_TIMEZONE


def get_collector_countdown_info() -> Dict[str, Any]:
    """
    다음 자동 증분 수집까지 남은 시간(분) 및 예정 시각 정보를 한국 표준시(KST) 기준으로 계산하여 반환
    """
    now = get_current_kst_time()
    interval = config.COLLECTOR_INTERVAL_SECONDS # 10분 (600초)
    next_time = COLLECTOR_STATUS.get("next_run_time")
    last_time = COLLECTOR_STATUS.get("last_run_time")
    
    # next_time이 없거나 현재 시각보다 과거인 경우 현재 시각 기준으로 미래 시각 재계산
    if not next_time or next_time <= now:
        next_time = now + timedelta(seconds=interval)
        COLLECTOR_STATUS["next_run_time"] = next_time
        
    remaining_seconds = max(0, int((next_time - now).total_seconds()))
    remaining_minutes = max(1, (remaining_seconds + 59) // 60)
    
    if remaining_seconds <= 0:
        badge_text = "⚡ 증분 수집 진행 중..."
    else:
        badge_text = f"⏳ {remaining_minutes}분 뒤 자동수집"
        
    return {
        "is_running": COLLECTOR_STATUS.get("is_running", False),
        "remaining_minutes": remaining_minutes,
        "remaining_seconds": remaining_seconds,
        "target_timestamp": int(next_time.timestamp()),
        "next_run_str": next_time.strftime("%H:%M"),
        "last_run_str": last_time.strftime("%H:%M") if isinstance(last_time, datetime) else (str(last_time).split(" ")[-1][:5] if last_time else "없음"),
        "badge_text": badge_text
    }


def find_kakao_chat_window(chat_title_keyword: str) -> Optional[int]:
    """
    지정된 키워드(예: '[기술본부] 업무공유방')가 포함된 카카오톡 채팅방 창 핸들(HWND)을 정밀 검색
    """
    if not WIN32_AVAILABLE:
        log_trace("[탐색 실패] WIN32 모듈이 사용 불가능합니다.")
        return None

    found_hwnd = None
    target_clean = chat_title_keyword.replace("🚩", "").replace("✨", "").replace("🏳️", "").replace("⚑", "").strip().lower()

    def enum_windows_callback(hwnd, _):
        nonlocal found_hwnd
        if win32gui.IsWindow(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return True
                
            title_clean = title.replace("🚩", "").replace("✨", "").replace("🏳️", "").replace("⚑", "").strip().lower()
            
            if ("기술본부" in title_clean or "업무공유" in title_clean or target_clean in title_clean) and title != "카카오톡":
                found_hwnd = hwnd
                return False
        return True

    try:
        win32gui.EnumWindows(enum_windows_callback, None)
    except Exception as e:
        log_trace(f"[창 탐색 예외]: {e}")

    if found_hwnd:
        log_trace(f"[✓ 창 감지 성공] HWND={found_hwnd} | 제목='{win32gui.GetWindowText(found_hwnd)}'")
    else:
        log_trace(f"[-] 대상 창 미발견 (키워드: '{chat_title_keyword}')")

    return found_hwnd


def extract_text_from_kakao_window(hwnd: int, is_manual: bool = False) -> str:
    """
    열려 있는 카카오톡 창에서 대화 목록을 초고속 고신뢰성 Win32 네이티브 엔진으로 추출
    1. Windows API 네이티브 포커스 획득 & 최하단 End 스크롤 & 클립보드 안전 복사 (AttachThreadInput)
    2. UIAutomation SendKeys Fallback
    3. UIAutomation WalkTree Fallback
    """
    if not WIN32_AVAILABLE or not hwnd:
        return ""

    try:
        pythoncom.CoInitialize()
    except Exception:
        pass

    log_trace(f"[추출 시작] HWND={hwnd} 대상 텍스트 수집 가동 (is_manual={is_manual})")

    # 1. 자식 윈도우 중 대화 목록 리스트(EVA_VH_ListControl_RPC) 탐색
    list_hwnd = None
    child_hwnds = []
    
    def enum_child_proc(h, _):
        child_hwnds.append(h)
        return True

    try:
        win32gui.EnumChildWindows(hwnd, enum_child_proc, None)
        for ch in child_hwnds:
            c_name = win32gui.GetClassName(ch)
            if "EVA_VH_ListControl_RPC" in c_name:
                list_hwnd = ch
                break
    except Exception:
        pass

    # [1단계 메인 엔진] 포커스 획득 & End 스크롤 & 네이티브 복사 (Ctrl+A -> Ctrl+C)
    log_trace("[1단계 고신뢰 Win32 네이티브 복사 엔진 가동]")
    try:
        # 1. 카카오톡 창 안전 활성화 (Alt 키 탭으로 Foreground Lock 해제 & SW_RESTORE)
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            try:
                # Windows Foreground Lock 해제를 위한 가상 Alt 탭 (포그라운드 권한 100% 획득)
                win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
                win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            except Exception:
                pass
            try:
                ctypes.windll.user32.SwitchToThisWindow(hwnd, True)
            except Exception:
                pass
            win32gui.SetForegroundWindow(hwnd)
            win32gui.BringWindowToTop(hwnd)
            time.sleep(0.08)
        except Exception as e:
            log_trace(f"[창 활성화 알림]: {e}")

        # 클립보드 사전 백업 및 초기화 (기존 사용자의 복사 내용 보존 + 잔여 데이터 오염 방지)
        orig_clipboard_text: Optional[str] = None
        try:
            win32clipboard.OpenClipboard()
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                orig_clipboard_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            win32clipboard.EmptyClipboard()
            win32clipboard.CloseClipboard()
        except Exception:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

        def _restore_clipboard():
            if orig_clipboard_text is None:
                return
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(orig_clipboard_text, win32con.CF_UNICODETEXT)
                win32clipboard.CloseClipboard()
            except Exception:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass

        # 2. 대화목록 영역 하단(최신 메시지 영역)에 실제 OS 마우스 클릭으로 포커스 완벽 부여
        target_focus = list_hwnd if list_hwnd else hwnd
        if target_focus:
            orig_cursor = None
            try:
                rect = win32gui.GetClientRect(target_focus)
                click_x = max(10, rect[2] // 2)
                click_y = max(10, rect[3] - 40)
                
                # 가상 메시지 + 실제 화면 좌표 클릭 병행 (키보드 포커스 100% 획득)
                lparam = (click_y << 16) | click_x
                win32gui.PostMessage(target_focus, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
                win32gui.PostMessage(target_focus, win32con.WM_LBUTTONUP, 0, lparam)
                
                try:
                    orig_cursor = win32api.GetCursorPos()
                    screen_pt = win32gui.ClientToScreen(target_focus, (click_x, click_y))
                    win32api.SetCursorPos(screen_pt)
                    time.sleep(0.02)
                    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                    time.sleep(0.02)
                    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                    time.sleep(0.04)
                except Exception:
                    pass
                finally:
                    if orig_cursor:
                        try:
                            win32api.SetCursorPos(orig_cursor)
                        except Exception:
                            pass

                # 윈도우 메시지로 대화창 최하단 스크롤(SB_BOTTOM) 선제 전송 (DPI/포커스 무관)
                try:
                    win32gui.SendMessage(target_focus, win32con.WM_VSCROLL, win32con.SB_BOTTOM, 0)
                except Exception:
                    pass

                # 대화창을 무조건 '맨 아래(최신 메시지)'로 강제 스크롤 (VK_END)
                win32api.keybd_event(win32con.VK_END, 0, 0, 0)
                time.sleep(0.02)
                win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_KEYUP, 0)
                time.sleep(0.05)
            except Exception as e:
                log_trace(f"[클릭/스크롤 알림]: {e}")

        # 3. 네이티브 키 이벤트로 Ctrl+A -> Ctrl+C 전송
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        win32api.keybd_event(ord('A'), 0, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(ord('A'), 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)
        win32api.keybd_event(ord('C'), 0, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(ord('C'), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.1)

        # 안전한 클립보드 읽기 (최대 10회 재시도)
        copied_text = ""
        for retry in range(10):
            try:
                win32clipboard.OpenClipboard()
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    copied_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                win32clipboard.CloseClipboard()
                if copied_text and len(copied_text.strip()) > 10:
                    break
            except Exception:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
                time.sleep(0.05)

        if copied_text and len(copied_text.strip()) > 10:
            lines = copied_text.strip().split("\n")
            log_trace(f"[✓ Win32 네이티브 복사 성공] 총 {len(lines)}줄 ({len(copied_text)}자) 획득")
            _restore_clipboard()
            return copied_text.strip()
    except Exception as e:
        log_trace(f"[네이티브 복사 예외]: {e}")

    # [2단계 Fallback] UIAutomation SendKeys
    try:
        log_trace("[2단계 UIAutomation SendKeys Fallback]")
        auto.SendKeys('{End}', waitTime=0.05)
        auto.SendKeys('{Ctrl}a{Ctrl}c', waitTime=0.15)
        time.sleep(0.15)
        copied_text = ""
        try:
            win32clipboard.OpenClipboard()
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                copied_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            win32clipboard.CloseClipboard()
        except Exception:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass
        if copied_text and len(copied_text.strip()) > 10:
            log_trace(f"[✓ UIA SendKeys 복사 성공] {len(copied_text)}자 획득")
            try:
                _restore_clipboard()
            except Exception:
                pass
            return copied_text.strip()
    except Exception as e:
        log_trace(f"[SendKeys Fallback 예외]: {e}")

    try:
        _restore_clipboard()
    except Exception:
        pass
    log_trace("[-] 모든 텍스트 추출 방식 실패")
    return ""


def trigger_outlook_collection_safely(months_behind: int = 2, months_ahead: int = 2) -> Dict[str, Any]:
    """
    카카오톡 대화방 창 열림/로그인 상태와 100% 독립적으로 아웃룩 캘린더 일정을 안전하게 동기화
    """
    try:
        from .outlook_auto_collector import run_outlook_collection_cycle
        out_res = run_outlook_collection_cycle(months_behind=months_behind, months_ahead=months_ahead)
        if out_res.get("success"):
            log_trace(f"[📅 아웃룩 연동] 일정 {out_res.get('count', 0)}건 동기화 완료")
        return out_res
    except Exception as e_out:
        log_trace(f"[아웃룩 연동 알림]: {e_out}")
        return {"success": False, "error": str(e_out)}


_last_weekly_email_check_date: str = ""
_last_monthly_email_check_month: str = ""


def check_and_run_scheduled_emails():
    """
    📬 주간(매주 월요일 09:30~11:59 KST) 및 월간(매월 1일 09:30~11:59 KST) 정기 메일 백업 스케줄러
    - 08:00 KST GitHub Actions(항상 최신 main 코드)가 우선 발송하며, 클라우드 미발송 시에만 09:30 이후 백업 발송합니다.
    - Supabase 클라우드 발송 이력 기반으로 중복 발송을 100% 원천 차단합니다.
    """
    global _last_weekly_email_check_date, _last_monthly_email_check_month
    try:
        now_kst = get_current_kst_time()
        today_str = now_kst.strftime("%Y-%m-%d")
        ym_str = now_kst.strftime("%Y-%m")
        in_backup_window = (now_kst.hour == 9 and now_kst.minute >= 30) or (10 <= now_kst.hour < 12)

        # 1. 주간 정기 자동 발송 백업 (매주 월요일 09:30 ~ 11:59 KST)
        if now_kst.weekday() == 0 and in_backup_window and _last_weekly_email_check_date != today_str:
            from ..services.email_dispatch_service import EmailDispatchService
            from ..services.email_schedule_service import EmailScheduleService
            from ..services.email_sender import EmailSender
            if EmailDispatchService.has_weekly_auto_dispatched_this_week("기술 1팀"):
                _last_weekly_email_check_date = today_str
            else:
                active_emails = EmailScheduleService.get_active_recipient_emails()
                if active_emails:
                    log_trace(f"[📬 주간 정기 메일 백업 발송 가동] 대상: {', '.join(active_emails)}")
                    ok, msg = EmailSender.send_weekly_report(
                        recipient_emails=active_emails,
                        sender_email=config.SMTP_SENDER_EMAIL,
                        sender_password=config.SMTP_SENDER_PASSWORD,
                        selected_team="기술 1팀",
                        dispatch_type="AUTO_WEEKLY"
                    )
                    log_trace(f"[📬 주간 정기 메일 결과] {msg}")
                    if ok:
                        _last_weekly_email_check_date = today_str

        # 2. 월간 팀 전월 엑셀 원장 정기 발송 백업 (매월 1일 09:30 ~ 11:59 KST)
        if now_kst.day == 1 and in_backup_window and _last_monthly_email_check_month != ym_str:
            from ..services.monthly_worklog_service import MonthlyWorklogService
            target_month = MonthlyWorklogService.get_previous_month(now_kst)
            cfg = MonthlyWorklogService.get_team_config("기술 1팀")
            if not cfg.get("is_active", True):
                _last_monthly_email_check_month = ym_str
            elif MonthlyWorklogService.has_monthly_auto_dispatched("기술 1팀", target_month):
                _last_monthly_email_check_month = ym_str
            else:
                log_trace(f"[📑 월간 팀 원장 자동 발송 가동] 대상월: {target_month}")
                ok, msg = MonthlyWorklogService.send_monthly_team_report(
                    team_name="기술 1팀",
                    recipient_email=cfg.get("team_email", "GE101@sangsanginworld.co.kr"),
                    month_str=target_month,
                    dispatch_type="AUTO_MONTHLY"
                )
                log_trace(f"[📑 월간 팀 원장 결과] {msg}")
                if ok:
                    _last_monthly_email_check_month = ym_str
    except Exception as e_sched:
        log_trace(f"[정기 메일 스케줄러 알림]: {e_sched}")


def run_collection_cycle(is_manual: bool = False) -> Dict[str, Any]:
    """
    1회 증분 수집 사이클 실행: 아웃룩 독립 동기화 보장 + 카톡 창 탐색 -> 텍스트 추출 -> 파싱 -> DB Upsert
    """
    global _last_execution_timestamp
    
    if not WIN32_AVAILABLE or sys.platform != "win32":
        return {
            "status": "skipped",
            "message": "Non-Windows(리눅스/클라우드) 환경에서는 로컬 카카오톡 창 수집을 실행하지 않습니다.",
            "time": get_current_kst_time().strftime("%Y-%m-%d %H:%M:%S")
        }

    with _cycle_lock:
        now_ts = time.time()
        if not is_manual and (now_ts - _last_execution_timestamp < 120):
            return {"status": "throttled", "message": "쿨다운 대기 중"}
            
        _last_execution_timestamp = now_ts
        kst_now = get_current_kst_time()
        now_str = kst_now.strftime("%Y-%m-%d %H:%M:%S")
        target_chat = config.KAKAO_CHAT_TITLE
        
        COLLECTOR_STATUS["last_run_time"] = now_str
        COLLECTOR_STATUS["total_cycles"] += 1
        COLLECTOR_STATUS["next_run_time"] = kst_now + timedelta(seconds=config.COLLECTOR_INTERVAL_SECONDS)
        
        # 📅 1. 아웃룩 캘린더 동기화 (카카오톡 창 상태/로그인 여부와 100% 독립 실행)
        # 📅 1. 아웃룩 캘린더 동기화 & 정기 메일 스케줄러 점검 (카카오톡 창 상태/로그인 여부와 100% 독립 실행)
        trigger_outlook_collection_safely()
        check_and_run_scheduled_emails()

        try:
            log_trace(f"==================================================")
            log_trace(f"🤖 [{now_str}] 카카오톡 증분 수집 ({'⚡ 수동 즉시' if is_manual else '⏳ 10분 정기'}) 대상: '{target_chat}'")
            
            hwnd = find_kakao_chat_window(target_chat)
            if not hwnd:
                msg = f"'{target_chat}' 대화방 창이 PC 화면에 열려있지 않거나 카카오톡 로그인이 풀려있습니다."
                log_trace(f"[-] [{now_str}] {msg}")
                COLLECTOR_STATUS["last_status"] = "대화방 창 미열림 / 로그인 필요"
                COLLECTOR_STATUS["last_log_message"] = msg
                CollectorStatusService.report_status("LOGIN_REQUIRED_OR_WINDOW_CLOSED", msg)
                return {"status": "window_not_found", "message": msg, "time": now_str}
                
            raw_text = extract_text_from_kakao_window(hwnd, is_manual=is_manual)
            if not raw_text or len(raw_text.strip()) == 0:
                msg = "대화창에서 텍스트를 읽지 못했습니다. 카톡 대화방을 마우스로 클릭한 뒤 다시 시도해주세요."
                log_trace(f"[-] [{now_str}] {msg}")
                COLLECTOR_STATUS["last_status"] = "텍스트 추출 실패"
                COLLECTOR_STATUS["last_log_message"] = msg
                CollectorStatusService.report_status("TEXT_EXTRACT_FAILED", msg)
                return {"status": "no_text", "message": msg, "time": now_str}
                
            log_trace(f"[파싱 시작] 텍스트 크기: {len(raw_text)}자")
            records = WorkLogMatcher.parse_and_match_text(raw_text)
            # DB에 남아있는 48시간 이상 경과 미완료(PENDING) 작업 자동 완료 승격
            try:
                db_manager.resolve_expired_pending_tasks()
            except Exception as e_exp:
                log_trace(f"[PENDING 만료 처리 알림]: {e_exp}")

            if not records:
                msg = "새로 등록/완료할 작업 보고 메시지가 없습니다."
                log_trace(f"[✓] [{now_str}] {msg}")
                COLLECTOR_STATUS["last_status"] = "새 작업 없음"
                COLLECTOR_STATUS["last_log_message"] = msg
                CollectorStatusService.report_status("ONLINE", msg, 0, 0)
                return {"status": "no_records", "message": msg, "time": now_str}
                
            saved = db_manager.save_work_logs(records)
            COLLECTOR_STATUS["last_status"] = f"정상 동기화 ({saved}건 저장/갱신)"
            COLLECTOR_STATUS["last_result"] = {
                "total_records": len(records),
                "saved_records": saved
            }
            COLLECTOR_STATUS["last_log_message"] = f"🎉 {len(records)}건 분석 완료 (DB 저장: {saved}건)"
            CollectorStatusService.report_status("ONLINE", f"{len(records)}건 분석 완료 (DB 저장: {saved}건)", len(records), saved)
            log_trace(f"[✓] [{now_str}] 🎉 {len(records)}건 작업 분석 완료 (DB 저장: {saved}건)")
            return {
                "status": "success",
                "total_records": len(records),
                "saved_records": saved,
                "time": now_str
            }
        except Exception as e:
            log_trace(f"[수집 사이클 예외 발생]: {e}")
            COLLECTOR_STATUS["last_status"] = f"예외 발생: {e}"
            COLLECTOR_STATUS["last_log_message"] = str(e)
            CollectorStatusService.report_status("ERROR", f"수집 사이클 예외: {e}")
            return {"status": "error", "message": str(e), "time": now_str}


_COLLECTOR_THREAD_RUNNING = False

def background_collector_loop():
    """
    백그라운드에서 10분(600초)마다 1회씩 정확히 실행되는 영구 상시 데몬 루프
    """
    try:
        pythoncom.CoInitialize()
    except Exception:
        pass

    # Windows OS 시스템 절전 방지 활성화
    enable_windows_keep_alive()

    COLLECTOR_STATUS["is_running"] = True
    interval = config.COLLECTOR_INTERVAL_SECONDS  # 10분 (600초)
    COLLECTOR_STATUS["next_run_time"] = get_current_kst_time() + timedelta(seconds=interval)
    
    log_trace(f"🚀 [자동 수집 데몬 기동 완료] {interval}초 주기(10분)로 실행합니다.")
    ping_streamlit_cloud_app()

    # 1. 기동 즉시 1회 자동 수집 실행!
    try:
        log_trace("[초기 즉시 수집 가동]")
        run_collection_cycle(is_manual=False)
    except Exception as e:
        log_trace(f"[초기 수집 예외]: {e}")

    # 2. 영구 10분 루프 반복 실행 (Event 대기로 Graceful Shutdown 지원)
    while not _collector_stop_event.wait(timeout=interval):
        try:
            enable_windows_keep_alive()
            run_collection_cycle(is_manual=False)
            ping_streamlit_cloud_app()
        except Exception as e:
            log_trace(f"[수집기 데몬 주기 실행 예외]: {e}")


def start_background_collector():
    """
    프로세스 전체에서 단 1개의 백그라운드 수집기 스레드만 실행되도록 싱글톤 보장 (Race Condition 방어)
    Non-Windows 환경(리눅스/클라우드)에서는 수집 스레드를 기동하지 않음 (상태 플래핑 차단)
    """
    global _COLLECTOR_THREAD_RUNNING
    
    if not WIN32_AVAILABLE or sys.platform != "win32":
        log_trace("[환경 감지] Non-Windows(리눅스/클라우드) 환경이므로 카카오톡 백그라운드 수집 데몬을 비활성화합니다.")
        return False

    with _collector_start_lock:
        if _COLLECTOR_THREAD_RUNNING:
            return True
            
        _COLLECTOR_THREAD_RUNNING = True
        thread = threading.Thread(
            target=background_collector_loop,
            daemon=True,
            name="KakaoAutoCollectorDaemon"
        )
        thread.start()
        log_trace("[✓] 카카오톡 10분 자동 수집 백그라운드 데몬이 단독 기동되었습니다.")
        return True


if __name__ == "__main__":
    print("=" * 60)
    print("🚀 [독립 백그라운드 수집기] 카카오톡 자동 수집 프로세스 가동")
    print("=" * 60)
    enable_windows_keep_alive()
    background_collector_loop()
