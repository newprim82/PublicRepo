"""WEEKLY_HISTORY.md 자동 생성/갱신 스크립트 단위 테스트."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from src.scripts.update_weekly_history import (
    AUTO_END_MARKER,
    AUTO_START_MARKER,
    PLACEHOLDER_LINE,
    render_auto_weekly_section,
    replace_auto_section,
    update_weekly_history,
)


class TestWeeklyHistoryUpdater(unittest.TestCase):
    def test_replace_auto_section_preserves_archive(self) -> None:
        original = (
            "# Title\n\n"
            "<!-- ARCHIVE-WEEKLY-START -->\n"
            "## 1주차\n- 고정 아카이브\n"
            "<!-- ARCHIVE-WEEKLY-END -->\n\n"
            f"{AUTO_START_MARKER}\n"
            "old content\n"
            f"{AUTO_END_MARKER}\n"
        )
        updated = replace_auto_section(original, "### `2026-W51`\n- 신규")
        self.assertIn("## 1주차\n- 고정 아카이브", updated)
        self.assertNotIn("old content", updated)
        self.assertIn("### `2026-W51`\n- 신규", updated)

    def test_replace_auto_section_missing_markers_raises(self) -> None:
        with self.assertRaises(ValueError):
            replace_auto_section("# No markers here", "body")

    def test_render_empty_returns_placeholder(self) -> None:
        self.assertEqual(render_auto_weekly_section([], {}), PLACEHOLDER_LINE)

    def test_git_integration_groups_weeks_tracks_versions_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.name", "Test User"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=repo,
                check=True,
                capture_output=True,
            )

            app_py = repo / "worktime_dashboard" / "src" / "dashboard" / "app.py"
            app_py.parent.mkdir(parents=True, exist_ok=True)
            history_md = repo / "WEEKLY_HISTORY.md"
            history_md.write_text(
                "# History\n"
                "<!-- ARCHIVE-WEEKLY-START -->\n"
                "## 1~11주차 고정\n"
                "<!-- ARCHIVE-WEEKLY-END -->\n\n"
                f"{AUTO_START_MARKER}\n{PLACEHOLDER_LINE}\n{AUTO_END_MARKER}\n",
                encoding="utf-8",
            )

            def _commit(
                msg: str,
                iso_date: str,
                app_ver: str,
                build_id: str,
                allow_empty: bool = False,
            ) -> None:
                app_py.write_text(
                    f'APP_VERSION = "{app_ver}"\nDEPLOY_BUILD_ID = "{build_id}"\n',
                    encoding="utf-8",
                )
                subprocess.run(
                    ["git", "add", "."],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                )
                env = os.environ.copy()
                env["GIT_AUTHOR_DATE"] = iso_date
                env["GIT_COMMITTER_DATE"] = iso_date
                cmd = ["git", "commit", "-m", msg]
                if allow_empty:
                    cmd.append("--allow-empty")
                subprocess.run(
                    cmd,
                    cwd=repo,
                    env=env,
                    check=True,
                    capture_output=True,
                )

            # 1) cutoff 이전 커밋 (제외 대상)
            _commit(
                "fix(ui): old commit before cutoff",
                "2026-12-07T11:04:00+09:00",
                "v2.6.3",
                "20261207_1105_OLD",
            )
            # 2) W50 (cutoff 이후)
            _commit(
                "feat(report): add export option",
                "2026-12-08T09:30:00+09:00",
                "v2.6.3",
                "20261208_0930_EXPORT",
            )
            # 3) W51 + APP_VERSION 업그레이드
            _commit(
                "fix(sync): resolve edge case",
                "2026-12-14T10:15:00+09:00",
                "v2.7.0",
                "20261214_1015_SYNC",
            )
            # 4) 자동 문서 커밋 (제외 대상)
            _commit(
                "chore(docs): auto-update weekly history [skip ci]",
                "2026-12-14T10:20:00+09:00",
                "v2.7.0",
                "20261214_1015_SYNC",
                allow_empty=True,
            )

            changed1, body1 = update_weekly_history(repo, history_md)
            self.assertTrue(changed1)
            self.assertIn("2026-W50", body1)
            self.assertIn("2026-W51", body1)
            self.assertIn("feat(report): add export option", body1)
            self.assertIn("fix(sync): resolve edge case", body1)
            self.assertIn("APP_VERSION=v2.7.0", body1)
            self.assertIn("DEPLOY_BUILD_ID=20261208_0930_EXPORT", body1)
            self.assertNotIn("old commit before cutoff", body1)
            self.assertNotIn("auto-update weekly history", body1)

            content = history_md.read_text(encoding="utf-8")
            self.assertIn("## 1~11주차 고정", content)

            # 두 번째 실행 시 변경 없음 (멱등성)
            changed2, _ = update_weekly_history(repo, history_md)
            self.assertFalse(changed2)


if __name__ == "__main__":
    unittest.main()
