"""Regression tests for sender display department parsing and zero-LLM SQLite department refresh."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from studio.api.routes_tracker import _write_tracker
from studio.core.llm import CallableLLMClient
from studio.core.store import StudioStore
from studio.core.tracker_projection import refresh_tracker_departments, tracker_department_hint
from studio.core.weekly_tracker import TrackerSourceInventory, get_tracker_state, sync_tracker


TODAY = date(2026, 12, 24)


class TrackerDepartmentParsingAndRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "wiki").mkdir(parents=True, exist_ok=True)
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        self.workspace = str(self.root)
        self.store = StudioStore(self.root / "state" / "studio.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def write(self, rel_path: str, content: str) -> Path:
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def by_title(self) -> dict[str, dict]:
        state = get_tracker_state(self.root, self.store, preset="all", today=TODAY, include_alibi=False)
        return {item["title"]: item for item in state["items"]}

    def test_sender_display_skips_parenthesized_person_name_and_uses_trailing_department(self) -> None:
        inbox_folder = "raw/outlook/받은_편지함"
        path = f"{inbox_folder}/2026-12-18_real_sender.md"

        # Real corporate Outlook format: "홍길동(hong gildong) 안전보건 <mail>"
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(hong gildong) 안전보건 <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "안전보건",
        )
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", '"홍길동(Hong Gildong) 안전보건 과장" <hong@corp.com>',
                "", {}, source_folders=[inbox_folder],
            ),
            "안전보건",
        )
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(Hong, Gildong) 안전보건팀/팀장 <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "안전보건팀",
        )
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "Hong Gildong(홍길동) 안전보건 <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "안전보건",
        )
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(hong gildong) EHS <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "EHS",
        )
        # Parenthesized English person name with no trailing department must NOT become a department
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(hong gildong) <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "미분류",
        )
        # Real parenthesized department / acronym still works
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(안전보건) <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "안전보건",
        )
        self.assertEqual(
            tracker_department_hint(
                path, "주간업무 공유", "홍길동(QA) <hong@corp.com>",
                "", {}, source_folders=[inbox_folder],
            ),
            "QA",
        )

    def test_refresh_tracker_departments_and_sync_fix_stale_sqlite_department_without_llm(self) -> None:
        inbox_folder = "raw/outlook/받은_편지함"
        self.store.save_tracker_config(self.workspace, {"source_folders": [inbox_folder]})
        rel_path = f"{inbox_folder}/2026-12-18_safety_report.md"
        self.write(
            rel_path,
            '---\nsource: "outlook"\nsubject: "12월 3주차 주간업무 공유"\n'
            'from: "홍길동(hong gildong) 안전보건 <hong@corp.com>"\n'
            'received_at: "2026-12-18T09:00:00+09:00"\n---\n'
            "# 12월 3주차 주간업무 공유\n\n## 본문\n\n- 보호구 착용 점검 완료 예정\n",
        )

        llm_calls = []

        def complete(request):
            llm_calls.append(request)
            return json.dumps({
                "items": [{
                    "title": "보호구 착용 점검",
                    "owner": "",
                    "department": "",
                    "analysis_status": "in_progress",
                    "summary": "진행 중",
                    "next_action": "현장 확인",
                    "due_date": "",
                    "evidence_quote": "보호구 착용 점검 완료 예정",
                }]
            }, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
        self.assertEqual(res["completed"], 1)
        self.assertEqual(len(llm_calls), 1)
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "안전보건")

        def corrupt_to_stale_dept() -> None:
            with self.store._tracker_write():
                self.store._conn.execute(
                    """UPDATE tracker_processed_sources
                       SET department = 'hong gildong', raw_department = 'hong gildong'
                       WHERE workspace_root = ? AND source_path = ?""",
                    (self.workspace, rel_path),
                )
                self.store._conn.execute(
                    """UPDATE tracker_observations
                       SET department = 'hong gildong'
                       WHERE workspace_root = ? AND source_path = ?""",
                    (self.workspace, rel_path),
                )
                self.store._project_tracker(self.workspace)

        # Path 1: Explicit zero-LLM refresh_tracker_departments repairs SQLite & reprojects
        corrupt_to_stale_dept()
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "hong gildong")

        refreshed = refresh_tracker_departments(self.root, self.store)
        self.assertEqual(refreshed["checkedSources"], 1)
        self.assertEqual(refreshed["updatedSources"], 1)
        self.assertEqual(refreshed["updatedPaths"], [rel_path])
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "안전보건")

        # Path 2: HTTP route action "departments/refresh" repairs stale SQLite without LLM
        corrupt_to_stale_dept()
        fake_app = SimpleNamespace(
            workspace_root=self.root,
            tracker_store=self.store,
            tracker_source_inventory=TrackerSourceInventory(),
        )
        route_res = _write_tracker(fake_app, "departments/refresh", None, {"expectedRoot": self.workspace})
        self.assertTrue(route_res["ok"])
        self.assertEqual(route_res["updatedSources"], 1)
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "안전보건")

        # Path 3: Normal sync_tracker repairs same-SHA stale department with 0 LLM calls
        corrupt_to_stale_dept()
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "hong gildong")

        res2 = sync_tracker(self.root, self.store, None, parallelism=1)
        self.assertEqual(res2["completed"], 0)
        self.assertEqual(res2["skipped"], 1)
        self.assertEqual(len(llm_calls), 1)
        self.assertEqual(self.by_title()["보호구 착용 점검"]["department"], "안전보건")


if __name__ == "__main__":
    unittest.main()
