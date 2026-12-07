"""Git 커밋 및 버전 상수(APP_VERSION, DEPLOY_BUILD_ID) 이력을 기반으로 WEEKLY_HISTORY.md를 자동 갱신합니다."""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

KST = timezone(timedelta(hours=9))
DEFAULT_CUTOFF_ISO = "2026-12-07T11:32:00+09:00"
AUTO_START_MARKER = "<!-- AUTO-WEEKLY-START -->"
AUTO_END_MARKER = "<!-- AUTO-WEEKLY-END -->"
PLACEHOLDER_LINE = (
    "*(2026-12-07 11:32 KST 이후 새로운 커밋이 `main`에 반영되면 주차별로 자동 기록됩니다.)*"
)
VERSION_TARGET_PATH = "worktime_dashboard/src/dashboard/app.py"

CATEGORY_ORDER: Tuple[Tuple[str, str], ...] = (
    ("feat", "신규 기능"),
    ("fix", "버그 수정"),
    ("perf_refactor", "성능·구조 개선"),
    ("style", "UI·스타일"),
    ("other", "테스트·문서·기타"),
)


@dataclass(frozen=True)
class CommitEntry:
    """파싱된 단일 Git 커밋 정보."""

    full_hash: str
    short_hash: str
    committed_at: datetime
    subject: str


@dataclass(frozen=True)
class VersionChange:
    """특정 커밋에서 변경된 앱 버전 및 배포 빌드 ID."""

    app_version: Optional[str] = None
    deploy_build_id: Optional[str] = None


def _run_git(repo_root: Path, args: List[str]) -> str:
    """Git 명령을 UTF-8로 안전하게 실행하고 표준 출력을 반환합니다."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def _is_auto_history_commit(subject: str) -> bool:
    """자동 히스토리 갱신 커밋이나 CI 스킵 커밋 여부를 판별합니다."""
    lowered = subject.lower()
    return "[skip ci]" in lowered or "auto-update weekly history" in lowered


def get_commits_after(repo_root: Path, cutoff_iso: str) -> List[CommitEntry]:
    """cutoff 시각 이후의 Git 커밋 목록(KST 변환, 자동 문서 커밋 제외)을 반환합니다."""
    cutoff_dt = datetime.fromisoformat(cutoff_iso).astimezone(KST)
    raw = _run_git(
        repo_root,
        [
            "log",
            f"--after={cutoff_dt.isoformat()}",
            "--reverse",
            "--date=iso",
            "--pretty=format:%H%x1f%ad%x1f%s",
        ],
    )
    commits: List[CommitEntry] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 2)
        if len(parts) != 3:
            continue
        full_hash, date_str, subject = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if _is_auto_history_commit(subject):
            continue
        dt = datetime.fromisoformat(date_str).astimezone(KST)
        if dt <= cutoff_dt:
            continue
        commits.append(
            CommitEntry(
                full_hash=full_hash,
                short_hash=full_hash[:7],
                committed_at=dt,
                subject=subject,
            )
        )
    return commits


def get_version_changes_after(
    repo_root: Path,
    cutoff_iso: str,
    target_rel_path: str = VERSION_TARGET_PATH,
) -> Dict[str, VersionChange]:
    """cutoff 이후 app.py diff에서 APP_VERSION / DEPLOY_BUILD_ID 변경분을 추출합니다."""
    cutoff_dt = datetime.fromisoformat(cutoff_iso).astimezone(KST)
    target_file = repo_root / target_rel_path
    if not target_file.exists():
        return {}

    raw = _run_git(
        repo_root,
        [
            "log",
            f"--after={cutoff_dt.isoformat()}",
            "--reverse",
            "-G",
            r"APP_VERSION\s*=|DEPLOY_BUILD_ID\s*=",
            "--pretty=format:@@COMMIT:%H",
            "-p",
            "--",
            target_rel_path,
        ],
    )

    changes: Dict[str, VersionChange] = {}
    current_hash: Optional[str] = None
    app_ver: Optional[str] = None
    build_id: Optional[str] = None

    def _flush() -> None:
        if current_hash and (app_ver or build_id):
            changes[current_hash] = VersionChange(
                app_version=app_ver,
                deploy_build_id=build_id,
            )

    for line in raw.splitlines():
        if line.startswith("@@COMMIT:"):
            _flush()
            current_hash = line.split(":", 1)[1].strip()
            app_ver = None
            build_id = None
            continue
        if line.startswith("+++") or not line.startswith("+"):
            continue
        m_app = re.match(r'^\+\s*APP_VERSION\s*=\s*["\']([^"\']+)["\']', line)
        if m_app:
            app_ver = m_app.group(1).strip()
        m_build = re.match(r'^\+\s*DEPLOY_BUILD_ID\s*=\s*["\']([^"\']+)["\']', line)
        if m_build:
            build_id = m_build.group(1).strip()

    _flush()
    return changes


def _categorize_subject(subject: str) -> str:
    """Conventional Commit 접두사 기준으로 변경 유형 키를 반환합니다."""
    m = re.match(r"^\s*([a-zA-Z]+)(?:\([^)]*\))?\s*:", subject)
    if not m:
        return "other"
    prefix = m.group(1).lower()
    if prefix == "feat":
        return "feat"
    if prefix == "fix":
        return "fix"
    if prefix in {"perf", "refactor"}:
        return "perf_refactor"
    if prefix in {"style", "ui"}:
        return "style"
    return "other"


def _iso_week_key(dt: datetime) -> Tuple[int, int, str]:
    """KST 날짜의 ISO 주차 정렬 키와 표시용 월~일 라벨을 반환합니다."""
    kst_dt = dt.astimezone(KST)
    iso_year, iso_week, _ = kst_dt.isocalendar()
    monday = kst_dt.date() - timedelta(days=kst_dt.weekday())
    sunday = monday + timedelta(days=6)
    label = f"{iso_year}-W{iso_week:02d} ({monday:%Y-%m-%d} ~ {sunday:%m-%d})"
    return (iso_year, iso_week, label)


def render_auto_weekly_section(
    commits: List[CommitEntry],
    version_changes: Dict[str, VersionChange],
) -> str:
    """주차별 커밋 및 버전 업 목록을 마크다운 문자열로 렌더링합니다."""
    if not commits:
        return PLACEHOLDER_LINE

    grouped: Dict[Tuple[int, int, str], List[CommitEntry]] = defaultdict(list)
    for c in commits:
        grouped[_iso_week_key(c.committed_at)].append(c)

    blocks: List[str] = []
    for key in sorted(grouped.keys()):
        _, _, label = key
        week_commits = grouped[key]
        start_d = week_commits[0].committed_at.strftime("%Y-%m-%d")
        end_d = week_commits[-1].committed_at.strftime("%Y-%m-%d")
        date_span = start_d if start_d == end_d else f"{start_d} ~ {end_d}"

        lines: List[str] = [
            f"### `{label}`",
            f"- **작업 요약**: 커밋 {len(week_commits)}건 ({date_span})",
        ]

        ver_items: List[str] = []
        for c in week_commits:
            vc = version_changes.get(c.full_hash)
            if not vc:
                continue
            tags: List[str] = []
            if vc.app_version:
                tags.append(f"`APP_VERSION={vc.app_version}`")
            if vc.deploy_build_id:
                tags.append(f"`DEPLOY_BUILD_ID={vc.deploy_build_id}`")
            if tags:
                ver_items.append(f"{' / '.join(tags)} (`{c.short_hash}`)")

        if ver_items:
            lines.append(f"- **버전 업**: {', '.join(ver_items)}")

        by_cat: Dict[str, List[CommitEntry]] = defaultdict(list)
        for c in week_commits:
            by_cat[_categorize_subject(c.subject)].append(c)

        for cat_key, cat_title in CATEGORY_ORDER:
            items = by_cat.get(cat_key)
            if not items:
                continue
            lines.append(f"- **{cat_title}**:")
            for c in items:
                lines.append(
                    f"  - `{c.short_hash}` {c.subject} ({c.committed_at:%m-%d %H:%M})"
                )

        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def replace_auto_section(original_text: str, new_body: str) -> str:
    """문서 내 AUTO-WEEKLY 마커 사이 내용만 멱등하게 교체합니다."""
    start_idx = original_text.find(AUTO_START_MARKER)
    end_idx = original_text.find(AUTO_END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        raise ValueError(
            f"필수 마커({AUTO_START_MARKER} / {AUTO_END_MARKER})를 찾을 수 없습니다."
        )

    before = original_text[: start_idx + len(AUTO_START_MARKER)]
    after = original_text[end_idx:]
    clean_body = new_body.strip()
    return f"{before}\n{clean_body}\n{after}"


def update_weekly_history(
    repo_root: Path,
    history_path: Path,
    cutoff_iso: str = DEFAULT_CUTOFF_ISO,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """WEEKLY_HISTORY.md를 갱신하고 (변경 여부, 갱신된 AUTO 본문)을 반환합니다."""
    original_text = history_path.read_text(encoding="utf-8")
    commits = get_commits_after(repo_root, cutoff_iso)
    version_changes = get_version_changes_after(repo_root, cutoff_iso)
    new_auto_body = render_auto_weekly_section(commits, version_changes)
    updated_text = replace_auto_section(original_text, new_auto_body)

    changed = updated_text != original_text
    if changed and not dry_run:
        with history_path.open("w", encoding="utf-8", newline="\n") as f:
            f.write(updated_text)
    return changed, new_auto_body


def main(argv: Optional[List[str]] = None) -> int:
    default_repo_root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(
        description="Git 커밋과 버전 상수 변화를 주차별로 WEEKLY_HISTORY.md에 자동 반영합니다."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=default_repo_root,
        help="Git 저장소 루트 경로 (기본값: work-time-dashboard 루트)",
    )
    parser.add_argument(
        "--history-file",
        type=Path,
        default=None,
        help="대상 마크다운 경로 (기본값: <repo-root>/WEEKLY_HISTORY.md)",
    )
    parser.add_argument(
        "--cutoff",
        default=DEFAULT_CUTOFF_ISO,
        help=f"자동 누적 시작 시각 ISO-8601 (기본값: {DEFAULT_CUTOFF_ISO})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="파일을 수정하지 않고 갱신 여부만 검사·출력합니다.",
    )

    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    history_path = (args.history_file or (repo_root / "WEEKLY_HISTORY.md")).resolve()

    if not history_path.exists():
        print(f"[ERROR] 대상 파일이 존재하지 않습니다: {history_path}", file=sys.stderr)
        return 1

    changed, auto_body = update_weekly_history(
        repo_root=repo_root,
        history_path=history_path,
        cutoff_iso=args.cutoff,
        dry_run=args.dry_run,
    )
    status = "CHANGED" if changed else "UNCHANGED"
    print(f"[OK] WEEKLY_HISTORY status={status} (dry_run={args.dry_run})")
    if args.dry_run:
        print("--- AUTO SECTION PREVIEW ---")
        print(auto_body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
