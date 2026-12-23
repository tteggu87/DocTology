"""Weekly Action Radar regressions using temporary vaults and no network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode

from studio.api.server import StudioServerApp, _make_handler
from studio.core.llm import CallableLLMClient
from studio.core.retrieval import UnifiedRetrieval
from studio.core.store import StudioStore
from studio.core.tracker_risks import TrackerAlibiSearch, invalidate_tracker_alibis
from studio.core.weekly_tracker import (
    build_followup_draft,
    get_tracker_state,
    set_tracker_source_excluded,
    sync_tracker,
    validate_tracker_path,
)


TODAY = date(2026, 12, 17)
WEEKLY = "raw/outlook/weekly"


class TrackerFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = str(self.root)
        self.db = self.root / "state" / "studio_v2.sqlite"
        self.store = StudioStore(self.db, workspace_root=self.root)
        self.addCleanup(self.store.close)
        self.store.save_tracker_config(self.workspace, {"source_folders": [WEEKLY]})
        self.extractions = {}
        self.requests = []

    def write(self, path, contents):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents, encoding="utf-8")
        return file

    def source(self, day, department, items=(), *, folder=WEEKLY, conversation_id="", body=None, received_at=None):
        path = f"{folder}/{day}-{department}.md"
        title = f"[{department}] 주간 보고 {day}"
        received_at = received_at if received_at is not None else f"{day}T09:00:00+09:00"
        content = (
            f"---\nsubject: {json.dumps(title, ensure_ascii=False)}\n"
            f"received_at: {received_at}\n"
            f"department: {department}\n"
        )
        if conversation_id:
            content += f"conversation_id: {conversation_id}\n"
        content += f"---\n# {title}\n\n"
        if body is None:
            body = "\n".join(item["evidence_quote"] for item in items) or "신규 안건 없음"
        self.write(path, content + body + "\n")
        self.extractions[day, department] = list(items)
        return path

    @staticmethod
    def action(title, *, summary="표본 검증 진행 중", next_action="다음 검증 계속", due="", department="",
               owner="", status="in_progress", evidence=None):
        return {
            "title": title, "summary": summary, "next_action": next_action,
            "due_date": due, "department": department, "owner": owner, "analysis_status": status,
            "evidence_quote": evidence or " ".join(filter(None, (title, summary, next_action, due, owner))),
        }

    def model(self, *, tie_break=None, on_extract=None):
        def complete(request):
            payload = json.loads(request.messages[-1].content)
            self.requests.append(payload)
            if "pairs" in payload:
                self.assertIsNotNone(tie_break, "High/low-confidence pairs should skip the model")
                return json.dumps(tie_break(payload["pairs"]))
            self.assertNotIn("previous_items", payload)
            self.assertNotIn("open_items", payload)
            self.assertNotIn("continues_id", request.messages[0].content)
            if on_extract:
                on_extract(payload)
            key = (payload["report_date"], payload["department"])
            return json.dumps({"items": self.extractions[key]}, ensure_ascii=False)

        return CallableLLMClient(complete)

    def sync(self, **options):
        model = options.pop("model", None) or self.model()
        return sync_tracker(self.root, self.store, model, **options)

    def state(self, **options):
        return get_tracker_state(self.root, self.store, preset="all", today=TODAY, **options)

    def by_title(self, **options):
        return {item["title"]: item for item in self.state(**options)["items"]}

    def ledger(self):
        with sqlite3.connect(self.db) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(
                "SELECT * FROM tracker_observations ORDER BY report_date, line_start, observation_id"
            )]

    def test_extracts_four_reports_concurrently_caches_and_quarantines_each_bad_item(self):
        reports = {
            "2026-11-19": ("품질", "광학 검증", "-----Original Message-----\n오래된 회신만 있는 내용"),
            "2026-11-20": ("장비", "가스 계측", "보낸 사람: 다른 담당자\n오래된 회신만 있는 내용"),
            "2026-11-21": ("소재", "도전재 입고", "> 오래된 회신만 있는 내용\n> 과거 답장"),
            "2026-11-22": ("생산", "현장 시운전", "-- \n오래된 회신만 있는 내용"),
        }
        first = "2026-11-19"
        self.store.save_tracker_config(self.workspace, {"department_aliases": {"생산기술": "공정기술팀"}})
        paths = {}
        for day, (department, title, quoted) in reports.items():
            good = self.action(title, department="생산기술", evidence=f"{title} 진행률 40%")
            bad = self.action("회신 작업", evidence="오래된 회신만 있는 내용")
            body = f"■ 생산기술\n| **{title}** | 진행률 40% |\n\n{quoted}"
            paths[day] = self.source(day, department, [good, bad], conversation_id=f"thread-{day}", body=body)

        gate = threading.Barrier(4)
        workers = set()
        progress = []

        def extracting(payload):
            workers.add(threading.get_ident())
            self.assertIn("진행률 40%", payload["report"])
            self.assertNotIn("오래된 회신만 있는 내용", payload["report"])
            gate.wait(timeout=5)

        result = self.sync(model=self.model(on_extract=extracting), on_progress=progress.append)
        self.assertEqual((result["total"], result["completed"], result["cancelled"]), (4, 4, False))
        self.assertEqual(len(workers), 4)
        self.assertEqual([event["completed"] for event in progress], [1, 2, 3, 4])
        self.assertCountEqual([event["sourcePath"] for event in progress], paths.values())

        rows = self.ledger()
        self.assertEqual(len(rows), 4)
        for row in rows:
            source = self.root / row["source_path"]
            line = source.read_text(encoding="utf-8").splitlines()[row["line_start"] - 1]
            self.assertEqual(row["raw_department"], "생산기술")
            self.assertEqual(row["department"], "공정기술팀")
            self.assertEqual(row["conversation_id"], f"thread-{row['report_date']}")
            self.assertIn(f"**{row['title']}**", line)
        state = self.state()
        self.assertEqual(len(state["items"]), 4)
        for item in state["items"]:
            mention, = item["mentions"]
            row = next(row for row in rows if row["source_path"] == mention["sourcePath"])
            self.assertEqual(mention["lineStart"], row["line_start"])
            self.assertEqual(mention["sourceSha256"], row["source_sha256"])
        for source in self.store.tracker_snapshot(self.workspace)["sources"]:
            self.assertEqual(source["skipped_count"], 1)
            self.assertEqual(len(json.loads(source["warnings_json"])), 1)
        self.assertTrue(all(source["skippedCount"] == 1 for source in state["sources"]))

        self.requests.clear()
        self.assertEqual(self.sync()["completed"], 0)
        self.assertEqual(self.requests, [])
        changed = self.root / paths[first]
        original = changed.read_bytes()
        changed.write_bytes(original.replace(b"40%", b"60%"))
        self.extractions[first, "품질"][0]["evidence_quote"] = "광학 검증 진행률 60%"
        self.assertEqual(self.sync()["completed"], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.ledger()), 5, "A new hash must keep older extraction facts intact")
        changed.write_bytes(original)
        self.requests.clear()
        self.assertEqual(self.sync()["completed"], 1, "A previously processed hash should rejoin the projection")
        self.assertEqual(self.requests, [])
        self.assertEqual(len(self.ledger()), 5)
        resumed = self.by_title()["광학 검증"]
        self.assertIn("40%", resumed["mentions"][0]["evidenceQuote"])

    def test_identical_bytes_share_extraction_and_keep_each_source_metadata(self):
        action = self.action("공정 데이터 분석")
        contents = f"# 주간 보고\n{action['evidence_quote']}\n"
        self.extractions["", ""] = [action]
        self.write(f"{WEEKLY}/A팀/2026-12-01-first.md", contents)
        self.write(f"{WEEKLY}/B팀/2026-12-08-second.md", contents)
        self.assertEqual(self.sync()["completed"], 2)
        self.assertEqual(len(self.requests), 1)

        self.write(f"{WEEKLY}/C팀/2026-12-15-third.md", contents)
        self.assertEqual(sync_tracker(self.root, self.store, None)["completed"], 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(
            [(row["department"], row["report_date"], row["line_start"]) for row in self.ledger()],
            [("A팀", "2026-12-01", 2), ("B팀", "2026-12-08", 2), ("C팀", "2026-12-15", 2)],
        )

    def test_keeps_per_item_departments_and_grounded_owner_due_in_one_report(self):
        self.store.save_tracker_config(self.workspace, {"department_aliases": {"생산기술": "공정기술팀"}})
        body = (
            "■ 품질팀\n- 수입 검사 검토\n\n"
            "[생산기술]\n| **정전기 방지 공정** | 김도윤 | 2026-12-30 |"
        )
        self.source("2026-12-15", "현장", [
            self.action("수입 검사 검토", department="품질팀", owner="김도윤",
                        due="2026-12-30", evidence="수입 검사 검토"),
            self.action("정전기 방지 공정", department="생산기술", owner="김도윤",
                        due="2026-12-30", evidence="정전기 방지 공정"),
        ], body=body)
        self.sync()
        items = self.by_title()
        quality = items["수입 검사 검토"]
        production = items["정전기 방지 공정"]
        self.assertEqual((quality["department"], quality["owner"], quality["dueDate"]), ("품질팀", "", ""))
        self.assertEqual((production["department"], production["owner"], production["dueDate"]),
                         ("공정기술팀", "김도윤", "2026-12-30"))
        submitted = {row["department"] for row in self.state()["departments"] if row["deptLatestWeek"] == "2026-W51"}
        self.assertTrue({"품질팀", "공정기술팀"} <= submitted)

    def test_stage_b_auto_links_cross_department_without_model_and_records_handoff(self):
        original = "HBM package thermal qualification"
        title = original + " final review"
        a = self.source("2026-11-24", "품질", [self.action(original)], conversation_id="shared")
        b = self.source("2026-12-01", "생산", [
            self.action(title, summary="생산 인수"),
            self.action("독립 분진계 점검"),
        ], conversation_id="shared")
        self.source("2026-12-08", "생산", [self.action(title, summary="시운전 준비")])
        self.assertEqual(self.sync()["completed"], 3)
        self.assertEqual(len(self.requests), 3)
        items = self.by_title()
        self.assertEqual(len(items), 2)
        self.assertEqual(len(items["독립 분진계 점검"]["mentions"]), 1)
        item = next(row for row in items.values() if len(row["mentions"]) == 3)
        self.assertEqual(item["handoffHistory"], ["품질", "생산"])
        self.assertEqual(item["department"], "생산")
        self.assertEqual([row["sourcePath"] for row in item["mentions"]][:2], [a, b])

    def test_different_action_identifiers_do_not_merge_in_the_same_outlook_thread(self):
        first = "설비 상태 공통 점검 항목 ID-101"
        second = "설비 상태 공통 점검 항목 ID-102"
        self.source("2026-12-01", "생산", [self.action(first)], conversation_id="shared")
        self.source("2026-12-08", "품질", [self.action(second)], conversation_id="shared")
        self.assertEqual(self.sync()["completed"], 2)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(set(self.by_title()), {first, second})

    def test_borderline_pairs_send_one_batch_and_reproject_without_a_model(self):
        self.source("2026-12-01", "품질", [
            self.action("HBM package thermal qualification"),
            self.action("Optical alignment controller calibration"),
        ])
        self.source("2026-12-08", "생산", [
            self.action("HBM package thermal qualification final review"),
            self.action("Optical alignment controller calibration final test"),
        ])

        def accept(pairs):
            self.assertEqual(len(pairs), 2)
            self.assertTrue(all("current" in pair and "previous" in pair for pair in pairs))
            # Accept the weaker comparison and reject a pair whose lexical
            # score alone would merge it during deterministic reprojection.
            approved = [pair["pair_id"] for pair in pairs if pair["current"]["title"].startswith("HBM")]
            self.assertEqual(len(approved), 1)
            return {"links": approved}

        self.sync(model=self.model(tie_break=accept))
        self.assertEqual(sum("pairs" in req for req in self.requests), 1)
        items = self.state()["items"]
        self.assertEqual(sorted(len(item["mentions"]) for item in items), [1, 1, 2])
        self.requests.clear()

        self.store.save_tracker_config(self.workspace, {"department_aliases": {"생산": "양산"}})
        changed = self.state()["items"]
        self.assertEqual({item["id"] for item in changed}, {item["id"] for item in items})
        handoff, = [item for item in changed if len(item["mentions"]) == 2]
        self.assertEqual(handoff["handoffHistory"], ["품질", "양산"])
        self.assertEqual(self.requests, [])

    def test_borderline_semantic_match_persists_only_after_tie_break_approval(self):
        from math import sqrt
        from unittest.mock import patch

        first, second = "침지 공정 이상", "장비 오작동 조치"
        self.source("2026-12-01", "품질", [self.action(first)])
        self.source("2026-12-08", "품질", [self.action(second)])
        # With zero lexical overlap, the cosine produces a match score of 0.828.
        vectors = {first: (1.0, 0.0), second: (0.92, sqrt(1.0 - 0.92**2))}

        def decisions():
            with sqlite3.connect(self.db) as conn:
                return conn.execute(
                    "SELECT previous_id, current_id, linked FROM tracker_match_decisions"
                ).fetchall()

        with patch("studio.core.store.tracker_title_vectors", return_value=vectors):
            with patch("studio.core.tracker_projection._MAX_TIE_BREAK_PAIRS", 0):
                self.assertEqual(self.sync()["completed"], 2)
            self.assertFalse(any("pairs" in request for request in self.requests))
            self.assertEqual(decisions(), [])

            for completion in (
                Mock(side_effect=TimeoutError("model timed out")),
                Mock(return_value=SimpleNamespace(content="invalid JSON")),
            ):
                with self.subTest(side_effect=completion.side_effect):
                    llm = SimpleNamespace(complete=completion)
                    self.store.reproject_tracker(self.workspace, llm=llm)
                    completion.assert_called_once()
                    self.assertEqual(decisions(), [])

            self.store.reproject_tracker(self.workspace)
            self.assertEqual(set(self.by_title()), {first, second})

            model = self.model(tie_break=lambda pairs: {"links": [pairs[0]["pair_id"]]})
            self.store.reproject_tracker(self.workspace, llm=model)

        ids = sorted(row["observation_id"] for row in self.ledger())
        self.assertEqual(decisions(), [(*ids, 1)])
        self.store.reproject_tracker(self.workspace)
        item, = self.state()["items"]
        self.assertEqual(len(item["mentions"]), 2)

    def test_zero_llm_reprojection_preserves_manual_edits_merge_pin_and_suppression(self):
        self.source("2026-12-01", "품질", [
            self.action("진공 펌프 교체"),
            self.action("냉각 라인 확장"),
            self.action("불필요한 사내 공지"),
        ])
        b = self.source("2026-12-08", "생산", [self.action("진공 펌프 교체")])
        self.sync()
        before = self.ledger()
        items = self.by_title()
        target = items["진공 펌프 교체"]["id"]
        merge = items["냉각 라인 확장"]["id"]
        noise = items["불필요한 사내 공지"]["id"]
        self.requests.clear()
        self.store.update_tracker_item(self.workspace, target, {
            "title": "펌프 교체 승인", "department": "유지보수", "owner": "수동 담당자",
            "due_date": "2026-12-30", "manual_status": "done", "pinned": True, "note": "점검 완료",
        })
        self.store.merge_tracker_items(self.workspace, target, [merge])
        self.store.delete_tracker_item(self.workspace, noise)
        self.store.save_tracker_config(self.workspace, {"department_aliases": {"생산": "양산", "품질": "QA"}})
        set_tracker_source_excluded(self.root, self.store, b, True)
        excluded, = self.state()["items"]
        self.assertNotIn(b, [row["sourcePath"] for row in excluded["mentions"]])
        set_tracker_source_excluded(self.root, self.store, b, False)
        item, = self.state()["items"]
        self.assertEqual(item["id"], target)
        self.assertEqual(item["title"], "펌프 교체 승인")
        self.assertEqual(item["department"], "유지보수")
        self.assertEqual(item["owner"], "수동 담당자")
        self.assertEqual(item["dueDate"], "2026-12-30")
        self.assertEqual(item["manualStatus"], item["status"])
        self.assertEqual(item["status"], "done")
        self.assertTrue(item["pinned"])
        self.assertEqual(item["note"], "점검 완료")
        self.assertEqual(len(item["mentions"]), 3)
        self.assertEqual(self.ledger(), before, "Reprojection must leave extraction facts intact")
        self.assertEqual(self.requests, [])

        self.source("2026-12-15", "품질", [self.action("불필요한 사내 공지")])
        self.sync()
        self.assertNotIn("불필요한 사내 공지", self.by_title())
        self.store.delete_tracker_item(self.workspace, noise, restore=True)
        restored = self.by_title()["불필요한 사내 공지"]
        self.assertEqual(restored["id"], noise)
        self.assertEqual(len(restored["mentions"]), 2)

    def test_copy_paste_requires_consecutive_weeks_and_unchanged_numeric_tokens(self):
        for day, progress in (("2026-12-01", 40), ("2026-12-08", 60), ("2026-12-15", 70)):
            self.source(day, "품질", [
                self.action("초음파 장비 납품", summary="주문 승인 대기"),
                self.action("웨이퍼 이송 검사", summary=f"진행률 {progress}%"),
            ])
        self.sync()
        items = self.by_title()
        stalled = items["초음파 장비 납품"]
        self.assertEqual(stalled["status"], "copy_paste_stalled")
        self.assertEqual(stalled["copyPasteDiff"]["prevWeek"], "2026-W50")
        self.assertEqual(stalled["copyPasteDiff"]["currWeek"], "2026-W51")
        self.assertIn("주문 승인 대기", stalled["copyPasteDiff"]["prevText"])
        self.assertEqual(stalled["copyPasteDiff"]["similarity"], 1.0)
        advancing = items["웨이퍼 이송 검사"]
        self.assertNotEqual(advancing["status"], "copy_paste_stalled")
        self.assertFalse(advancing.get("copyPasteDiff"))

        self.store.save_tracker_config(self.workspace, {"stalled_weeks": 4})
        self.assertNotEqual(self.by_title()["초음파 장비 납품"]["status"], "copy_paste_stalled")

    def test_copy_paste_catches_date_bumped_repeats_and_survives_one_week_holiday_gap(self):
        for day, stamp in (("2026-12-01", "12/01"), ("2026-12-15", "12/15"), ("2026-12-22", "12/22")):
            self.source(day, "품질", [
                self.action("포장 라인 센서 교정", summary=f"{stamp} 기준 검토 중, 차주 재확인"),
            ])
        self.sync()
        item = self.by_title()["포장 라인 센서 교정"]
        self.assertEqual(item["status"], "copy_paste_stalled")
        self.assertEqual(item["copyPasteDiff"]["similarity"], 1.0)

    def test_semantic_pool_links_beyond_80_observations_and_tie_breaks_in_multiple_batches(self):
        from studio.core.tracker_projection import cluster_tracker_observations, resolve_tracker_pairs

        observations = [
            {
                "observation_id": "id_first", "source_path": "raw/outlook/weekly/w0.md",
                "title": "A라인 수율 저하 개선", "conversation_id": "", "order": 0,
                "department": "품질", "owner": "", "summary": "", "next_action": "",
            },
        ]
        vectors = {"A라인 수율 저하 개선": (1.0, 0.0)}
        for idx in range(1, 90):
            title = f"별개 과제 {idx}"
            observations.append({
                "observation_id": f"id_{idx}", "source_path": f"raw/outlook/weekly/w{idx}.md",
                "title": title, "conversation_id": "", "order": idx,
                "department": "생산", "owner": "", "summary": "", "next_action": "",
            })
            vectors[title] = (0.0, 1.0)
        observations.append({
            "observation_id": "id_match", "source_path": "raw/outlook/weekly/w90.md",
            "title": "1라인 불량률 조치", "conversation_id": "", "order": 90,
            "department": "품질", "owner": "", "summary": "", "next_action": "",
        })
        vectors["1라인 불량률 조치"] = (0.99, 0.14)
        groups, _, semantic_links = cluster_tracker_observations(observations, {}, vectors)
        linked_group = next(g for g in groups if any(row["observation_id"] == "id_first" for row in g))
        self.assertIn("id_match", [row["observation_id"] for row in linked_group])
        self.assertIn(("id_first", "id_match"), semantic_links)

        pairs = [
            {"pair_id": f"p{i}", "edge": (f"a{i}", f"b{i}"), "previous": {"title": f"prev {i}"},
             "current": {"title": f"curr {i}"}}
            for i in range(14)
        ]
        batch_sizes = []

        class BatchModel:
            def complete(self, request):
                payload = json.loads(request.messages[1].content)
                batch_sizes.append(len(payload["pairs"]))
                return type("Resp", (), {
                    "content": json.dumps({"links": [p["pair_id"] for p in payload["pairs"][:2]]}),
                })()

        resolved = resolve_tracker_pairs(BatchModel(), pairs)
        self.assertEqual(batch_sizes, [10, 4])
        self.assertEqual(len(resolved), 14)
        self.assertEqual(sum(resolved.values()), 4)

    def test_alibi_accepts_semantic_hybrid_hits_without_exact_title_word_overlap(self):
        self.source("2026-12-01", "품질", [self.action("A라인 수율 저하 개선")])
        self.source("2026-12-08", "품질", [self.action("기타 정기 점검")])
        paraphrased = "raw/outlook/Inbox/2026-12-06-mail.md"
        self.write(paraphrased, "---\ndate: 2026-12-06\n---\n# 1라인 불량률 조치 완료\n현장 적용 끝났습니다.\n")
        self.sync()
        retrieval = UnifiedRetrieval(
            self.root,
            profile="baseline",
            semantic_search_fn=lambda query, limit: [
                {"path": paraphrased, "score": 0.91, "snippet": "1라인 불량률 조치 완료", "title": "1라인 불량률 조치 완료"},
            ],
        )
        items = self.by_title(retrieval=retrieval)
        alibi = items["A라인 수율 저하 개선"]["alibi"]
        self.assertEqual(alibi["status"], "activity_detected")
        self.assertEqual([hit["path"] for hit in alibi["hits"]], [paraphrased])

    def test_alibi_gates_lexical_blend_on_raw_cosine_similarity(self):
        title = "ALPHA 수율 저하 개선"
        weak = "raw/outlook/Inbox/2026-12-06-recap.md"
        strong = "raw/outlook/Inbox/2026-12-06-followup.md"
        self.write(weak, "---\ndate: 2026-12-06\n---\n# ALPHA 회의\n정기 일정 공유\n")
        self.write(strong, "---\ndate: 2026-12-06\n---\n# 불량률 조치\n현장 적용 완료\n")
        retrieval = UnifiedRetrieval(
            self.root,
            profile="baseline",
            semantic_search_fn=lambda query, limit: [
                {"path": weak, "score": 0.24, "title": "ALPHA 회의"},
                {"path": strong, "score": 0.45, "title": "불량률 조치"},
            ],
        )
        blend = retrieval.search(title)
        candidates = {candidate.path: candidate for candidate in blend.candidates}
        self.assertEqual(blend.metadata["fusionMode"], "lexical_blend")
        self.assertGreater(candidates[weak].score, 0.45)
        self.assertEqual(candidates[weak].semantic_score, 0.24)
        self.assertEqual(candidates[strong].semantic_score, 0.45)

        self.source("2026-12-01", "품질", [self.action(title)])
        self.source("2026-12-08", "품질")
        self.sync()
        alibi = self.by_title(retrieval=retrieval)[title]["alibi"]
        self.assertEqual([hit["path"] for hit in alibi["hits"]], [strong])

    def test_cross_dept_same_title_respects_tie_break_rejection(self):
        self.source("2026-12-01", "품질", [self.action("정기 안전 점검", status="in_progress")])
        self.source("2026-12-08", "생산", [self.action("정기 안전 점검", status="done")])
        self.sync(model=self.model(tie_break=lambda pairs: {"links": []}))
        items = self.state()["items"]
        self.assertEqual(len(items), 2)
        statuses = {item["department"]: item["status"] for item in items}
        self.assertEqual(statuses["생산"], "done")
        self.assertNotEqual(statuses["품질"], "done")

    def test_duplicate_titles_in_one_report_preserve_pin_on_reextract(self):
        a = self.action("설비 점검", evidence="A동 설비 점검 진행 중")
        b = self.action("설비 점검", evidence="B동 설비 점검 진행 중")
        path = self.source("2026-12-01", "설비", [a, b], body="A동 설비 점검 진행 중\nB동 설비 점검 진행 중")
        self.sync()
        items = self.state()["items"]
        self.assertEqual(len(items), 2)
        target = next(item for item in items if "A동" in item["mentions"][0]["evidenceQuote"])
        self.store.update_tracker_item(self.workspace, target["id"], {"pinned": True, "note": "중요"})
        # Modify report bytes slightly to force a new sha256 re-extraction.
        self.write(path, (self.root / path).read_text(encoding="utf-8") + "\n추가 메모\n")
        self.sync()
        reloaded = {item["id"]: item for item in self.state()["items"]}
        self.assertIn(target["id"], reloaded)
        self.assertTrue(reloaded[target["id"]]["pinned"])
        self.assertEqual(reloaded[target["id"]]["note"], "중요")

    def test_progress_fraction_not_stripped_as_date_and_yearless_korean_due_date_accepted(self):
        self.source("2026-12-01", "품질", [
            self.action("체크리스트 검증", summary="완료 5/10 진행"),
            self.action("장비 납품", evidence="장비 납품 12월 20일까지 완료 예정", due="2026-12-20"),
        ], body="보낸 사람: 품질팀장\n\n체크리스트 검증 완료 5/10 진행\n장비 납품 12월 20일까지 완료 예정")
        self.source("2026-12-08", "품질", [
            self.action("체크리스트 검증", summary="완료 6/10 진행"),
        ])
        self.source("2026-12-15", "품질", [
            self.action("체크리스트 검증", summary="완료 7/10 진행"),
        ])
        self.sync()
        by_title = self.by_title()
        self.assertNotEqual(by_title["체크리스트 검증"]["status"], "copy_paste_stalled")
        self.assertEqual(by_title["장비 납품"]["dueDate"], "2026-12-20")

    def test_due_date_slips_across_weeks_have_count_and_cumulative_days(self):
        due_dates = ["2026-12-20", "2026-12-27", "2027-01-03"]
        for n, (day, due) in enumerate(zip(("2026-12-01", "2026-12-08", "2026-12-15"), due_dates)):
            self.source(day, "설비", [self.action("싱글챔버 설치", summary=f"검사 {n}회차", due=due)])
        self.sync()
        item, = self.state()["items"]
        self.assertEqual(item["status"], "due_date_slipped")
        self.assertEqual(item["dueSlipCount"], 2)
        self.assertEqual(item["dueSlipDays"], 14)
        self.assertEqual(item["dueHistory"], due_dates)

    def test_format_one_missing_department_suppresses_absence_and_due_alerts(self):
        self.source("2026-11-24", "품질", [self.action("검수 승인", due="2026-12-10")])
        self.source("2026-12-01", "품질")
        self.source("2026-12-08", "생산")
        self.sync()
        state = self.state()
        quality = next(row for row in state["departments"] if row["department"] == "품질")
        self.assertEqual(state["globalLatestWeek"], "2026-W50")
        self.assertEqual(quality["deptLatestWeek"], "2026-W49")
        self.assertTrue(quality["missingCurrentWeek"])
        item, = state["items"]
        self.assertNotEqual(item["status"], "silent_drop")
        self.assertNotIn("alibi", item)

        self.source("2026-12-08", "품질")
        self.sync()
        state = self.state()
        quality = next(row for row in state["departments"] if row["department"] == "품질")
        self.assertFalse(quality["missingCurrentWeek"])
        self.assertEqual(quality["deptLatestWeek"], state["globalLatestWeek"])
        self.assertEqual(state["items"][0]["status"], "silent_drop")

    def test_monthly_state_uses_actual_report_dates_for_cross_month_week(self):
        self.source("2026-09-01", "품질", [self.action("검수 승인")])
        self.source("2026-11-30", "품질")
        self.source("2026-12-02", "품질", [self.action("신규 검수")])
        self.sync()
        self.source("2026-12-03", "품질")  # Unprocessed reports do not advance coverage.

        state = self.state(include_alibi=False)
        self.assertEqual(state["range"]["density"], "month")
        self.assertEqual(state["globalLatestWeek"], "2026-W49")
        self.assertEqual(state["globalLatestDate"], "2026-12-02")
        self.assertEqual(state["departments"][0]["latestDate"], "2026-12-02")
        items = {item["title"]: item for item in state["items"]}
        self.assertEqual(items["검수 승인"]["status"], "silent_drop")
        self.assertEqual(items["검수 승인"]["tailWeek"], "2026-W49")
        self.assertEqual(items["검수 승인"]["tailDate"], "2026-12-02")
        self.assertEqual(items["신규 검수"]["tailDate"], "")

        through_november = self.state(date_to="2026-11-30", include_alibi=False)
        self.assertEqual(through_november["globalLatestDate"], "2026-12-02")
        self.assertEqual(through_november["items"][0]["tailDate"], "2026-12-02")

    def test_overdue_tail_uses_today_even_when_it_is_in_the_latest_report_week(self):
        self.source("2026-11-30", "품질", [self.action("검수 승인", due="2026-12-01")])
        self.sync()
        state = get_tracker_state(self.root, self.store, today=date(2026, 12, 2), include_alibi=False)
        item, = state["items"]
        self.assertEqual(item["status"], "overdue")
        self.assertEqual(item["tailWeek"], state["globalLatestWeek"])
        self.assertEqual(state["globalLatestDate"], "2026-11-30")
        self.assertEqual(item["tailDate"], "2026-12-02")

    def test_alibi_queries_only_dropped_items_and_uses_strict_dates_and_folder_boundaries(self):
        active = "사진 분석 회의"
        title = "마그네틱 실드 인수"
        silent = "분진 계측기 수리"
        self.source("2026-12-01", "품질", [self.action(title, owner="이지윤"), self.action(silent)])
        self.source("2026-12-08", "품질", [self.action(active)])
        self.source("2026-12-09", "품질", body=f"{title}\n{silent}", folder=f"{WEEKLY}/archive")
        general = "raw/outlook/weekly-followups/2026-12-05-mail.md"
        wiki = "wiki/concepts/shield.md"
        for path, day, body in (
            (general, "2026-12-05", f"{title} 이지윤 확인 완료"),
            (wiki, "2026-12-06", f"{title} 이지윤 별도 공유"),
            ("raw/outlook/Inbox/2026-12-01-mail.md", "2026-12-01", f"{title}\n{silent}"),
            ("wiki/concepts/older.md", "2026-11-30", f"{title}\n{silent}"),
        ):
            self.write(path, f"---\ndate: {day}\n---\n# {body}\n{body}\n")
        self.write("wiki/concepts/older-windows.md",
                   f"\ufeff---\r\nreport_date: 2026-11-30\r\n---\r\n# {silent}\r\n")
        self.sync()
        self.requests.clear()

        retrieval = UnifiedRetrieval(self.root, profile="baseline")
        retrieval.search = Mock(wraps=retrieval.search)
        items = self.by_title(retrieval=retrieval)
        self.assertEqual(retrieval.search.call_count, 2)
        self.assertTrue(all(not call.kwargs["lexical_only"] for call in retrieval.search.call_args_list))
        self.assertNotIn("alibi", items[active])
        self.assertEqual(items[silent]["alibi"], {"status": "silent", "count": 0, "hits": []})
        alibi = items[title]["alibi"]
        self.assertEqual(alibi["status"], "activity_detected")
        self.assertEqual(alibi["count"], 2)
        self.assertCountEqual([hit["path"] for hit in alibi["hits"]], [general, wiki])
        self.assertTrue(all(hit["date"] > items[title]["lastSeenDate"] and hit["snippet"] for hit in alibi["hits"]))
        self.state(retrieval=retrieval, departments=["품질"], date_from="2026-12-06", status="silent_drop")
        self.assertEqual(retrieval.search.call_count, 2)
        self.store.update_tracker_item(self.workspace, items[title]["id"], {"owner": "정현우"})
        self.state(retrieval=retrieval)
        self.assertGreater(retrieval.search.call_count, 2)
        self.assertEqual(self.requests, [])

    def test_alibi_compares_same_day_receipt_times_and_falls_back_to_dates(self):
        day = "2026-12-01"
        timed_title = "마그네틱 실드 인수"
        date_only_title = "계측 장비 교정"
        self.source(day, "품질", [self.action(timed_title)])
        date_only_path = self.source(day, "설비", [self.action(date_only_title)], received_at=day)
        self.source("2026-12-08", "품질")
        self.source("2026-12-08", "설비")

        afternoon = f"raw/outlook/Inbox/{day}-afternoon.md"
        for path, receipt in (
            (afternoon, "2026-12-01T07:00:00Z"),
            (f"raw/outlook/Inbox/{day}-earlier.md", "2026-12-01T08:00:00+09:00"),
            (f"raw/outlook/Inbox/{day}-same-time.md", "2026-11-30T19:00:00-05:00"),
            (f"raw/outlook/Inbox/{day}-date-only.md", day),
        ):
            self.write(path, f"---\ndate: {day}\nreceived_at: {receipt}\n---\n# {timed_title}\n{date_only_title}\n")
        self.sync()

        items = self.by_title()
        self.assertEqual([hit["path"] for hit in items[timed_title]["alibi"]["hits"]], [afternoon])
        self.assertEqual(items[date_only_title]["alibi"]["status"], "silent")

        source = (self.root / date_only_path).read_text(encoding="utf-8")
        self.write(date_only_path, source.replace(f"received_at: {day}\n", f"received_at: {day}T00:00:00Z\n"))
        self.assertEqual(self.by_title()[date_only_title]["alibi"]["status"], "silent")

    def test_alibi_cache_lookup_releases_lock_and_cannot_repopulate_retired_generation(self):
        cache = TrackerAlibiSearch(self.root, self.store, 1, ()).cache
        started = threading.Event()
        release = threading.Event()

        def slow_lookup():
            started.set()
            if not release.wait(5):
                raise TimeoutError("Alibi lookup was not released")
            return "stale"

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(cache.search, self.workspace, 1, "first", "2026-12-01", slow_lookup)
            try:
                self.assertTrue(started.wait(2))
                other = executor.submit(cache.search, self.workspace, 1, "second", "2026-12-01", lambda: "parallel")
                self.assertEqual(other.result(timeout=2), "parallel")
                executor.submit(invalidate_tracker_alibis, self.store).result(timeout=2)
                fresh_cache = TrackerAlibiSearch(self.root, self.store, 1, ()).cache
                self.assertIsNot(cache, fresh_cache)
                self.assertEqual(fresh_cache.search(self.workspace, 1, "first", "2026-12-01", lambda: "fresh"), "fresh")
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2), "stale")

        self.assertFalse(cache.revisions)
        unexpected_lookup = Mock(side_effect=AssertionError("Expected the current generation's cached result"))
        self.assertEqual(fresh_cache.search(self.workspace, 1, "first", "2026-12-01", unexpected_lookup), "fresh")

    def test_cancellation_keeps_committed_progress_and_resumes_missing_sources(self):
        for day, title in (("2026-12-01", "연삭기 교정"), ("2026-12-08", "엑스선 검사")):
            self.source(day, "품질", [self.action(title)])
        stop = threading.Event()
        result = self.sync(cancel_check=stop.is_set, on_progress=lambda _: stop.set())
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["completed"], 1)
        self.assertEqual(len(self.ledger()), 1)
        self.assertEqual(self.sync()["completed"], 1)
        self.assertEqual(len(self.ledger()), 2)

    def test_lifecycle_changes_only_the_ledger_and_keeps_originals_immutable(self):
        wiki_folder = "wiki/outlook/weekly"
        self.store.save_tracker_config(self.workspace, {"source_folders": [WEEKLY, wiki_folder]})
        a = self.source("2026-12-01", "품질", [self.action("장비 승인", status="not_analyzed")])
        b = self.source("2026-12-08", "설비", [self.action("입고 이관")], folder=wiki_folder)
        self.write("wiki/concepts/read-only.md", "# Wiki page\n참고")
        self.write("raw/outlook/inbox/read-only.md", "# General email\n참고")

        def originals():
            return {
                str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_mtime_ns)
                for folder in ("raw", "wiki")
                for path in (self.root / folder).rglob("*") if path.is_file()
            }

        before = originals()
        self.sync()
        self.requests.clear()
        self.assertEqual(self.sync(source_path=b)["completed"], 1)
        self.assertEqual(len(self.requests), 1, "Explicit re-extraction must bypass the hash cache")
        set_tracker_source_excluded(self.root, self.store, b, True)
        set_tracker_source_excluded(self.root, self.store, b, False)
        item = self.by_title()["장비 승인"]
        agenda = build_followup_draft(self.root, self.store, item_ids=[item["id"]], today=TODAY)
        self.assertIn("- [ ] 장비 승인", agenda)
        self.store.delete_tracker_item(self.workspace, item["id"])
        self.store.delete_tracker_item(self.workspace, item["id"], restore=True)
        self.store.purge_tracker(self.workspace, date_from="2026-12-01", date_to="2026-12-01")
        self.assertEqual({row["source_path"] for row in self.ledger()}, {b})
        self.assertEqual(self.sync()["completed"], 1)
        self.store.purge_tracker(self.workspace, source_path=b)
        self.assertEqual({row["source_path"] for row in self.ledger()}, {a})
        self.store.purge_tracker(self.workspace, reset_all=True)
        self.assertEqual(self.ledger(), [])
        self.assertEqual(self.state()["items"], [])
        self.assertEqual(originals(), before)

    def test_source_path_blocks_traversal_and_symlinks(self):
        self.source("2026-12-08", "품질")
        outside = self.write("outside.md", "# External")
        (self.root / WEEKLY / "link.md").symlink_to(outside)
        for path in ("raw/outlook/weekly/link.md", "raw/outlook/weekly/../../../outside.md", "wiki/other.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_tracker_path(self.root, path)


class MemoryConnection:
    """Minimal socket adapter for HTTP messages without binding a port."""

    def __init__(self, request):
        self.input = BytesIO(request)
        self.output = BytesIO()

    def makefile(self, *_args):
        return self.input

    def sendall(self, data):
        self.output.write(data)


class TrackerHTTPGuards(unittest.TestCase):
    port = 14593
    host = f"localhost:{port}"
    token = "fixture-token"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def server(self, mode):
        app = StudioServerApp(
            workspace_root=self.root, mode=mode, token=self.token,
            llm=CallableLLMClient(lambda _: self.fail("guarded routes must make zero model calls")),
        )
        self.addCleanup(app.close)
        return app, _make_handler(app)

    def request(self, handler, method, endpoint, *, body=None, root=True, token=True, origin=None, host=None):
        path = f"/api/v2/tracker/{endpoint}"
        if method == "GET" and root is not None:
            path += "?" + urlencode({"expectedRoot": str(self.root) if root is True else root})
        headers = {"Host": host or self.host, "Connection": "close"}
        if token:
            headers["X-Studio-Token"] = self.token if token is True else token
        if origin is not None:
            headers["Origin"] = origin
        payload = b""
        if method == "POST":
            payload_body = dict(body or {})
            if root is not None:
                payload_body["expectedRoot"] = str(self.root) if root is True else root
            payload = json.dumps(payload_body).encode()
            headers["Content-Length"] = str(len(payload))
            headers["Content-Type"] = "application/json"
        header_lines = "\r\n".join(f"{key}: {value}" for key, value in headers.items())
        connection = MemoryConnection(f"{method} {path} HTTP/1.1\r\n{header_lines}\r\n\r\n".encode("latin-1") + payload)
        handler(connection, ("127.0.0.1", 0), SimpleNamespace(server_port=self.port))
        response = connection.output.getvalue()
        head, _, content = response.partition(b"\r\n\r\n")
        code = int(head.split(b" ", 2)[1])
        return code, head, content

    def test_get_post_guards_and_strict_served_csp(self):
        _, handler = self.server("wiki")
        for method, endpoint in (("GET", "state"), ("GET", "folders"), ("POST", "config")):
            for params, expected in (
                ({}, 200),
                ({"token": False}, 403),
                ({"token": "wrong-token"}, 403),
                ({"token": "tökén"}, 403),
                ({"origin": "https://untrusted.example"}, 403),
                ({"origin": f"http://{self.host}"}, 200),
                ({"root": "/incorrect"}, 409),
                ({"root": None}, 400),
                ({"host": "unsupported.local"}, 403),
            ):
                with self.subTest(method=method, endpoint=endpoint, params=params):
                    code, headers, content = self.request(handler, method, endpoint, **params)
                    self.assertEqual(code, expected, content)
                    csp = next(line for line in headers.splitlines() if line.startswith(b"Content-Security-Policy:"))
                    self.assertIn(b"style-src 'self'", csp)
                    self.assertNotIn(b"'unsafe-inline'", csp)
            self.assertEqual(self.request(handler, "DELETE", endpoint)[0], 501)

    def test_ledger_refuses_links_into_raw_or_wiki_without_touching_originals(self):
        app, handler = self.server("wiki")
        ledger = self.root / "state" / "studio_v2.sqlite"
        for layer, link_name, create_link in (
            ("raw", ledger.name, Path.symlink_to),
            ("wiki", ledger.name, Path.hardlink_to),
            ("raw", ledger.name + "-wal", Path.symlink_to),
            ("wiki", ledger.name + "-journal", Path.hardlink_to),
        ):
            with self.subTest(layer=layer, state_file=link_name):
                target = self.root / layer / f"original-{link_name}"
                target.parent.mkdir(exist_ok=True)
                with sqlite3.connect(target) as conn:
                    conn.execute("CREATE TABLE preserved(data TEXT)")
                    conn.execute("INSERT INTO preserved VALUES ('untouched')")
                before = target.read_bytes(), target.stat().st_mtime_ns
                linked = ledger.with_name(link_name)
                create_link(linked, target)
                try:
                    self.assertEqual(self.request(handler, "GET", "state")[0], 400)
                    self.assertEqual(self.request(handler, "POST", "config")[0], 400)
                    self.assertIsNone(app._tracker_store)
                    self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)
                finally:
                    linked.unlink()

    def test_project_mode_denies_routes_before_creating_tracker_ledger(self):
        app, handler = self.server("project")
        routes = (
            ("GET", "state"), ("GET", "folders"), ("POST", "config"),
            ("POST", "sync/stream"), ("POST", "sync/cancel"), ("POST", "items/merge"),
            ("POST", "items/example"), ("POST", "items/example/delete"), ("POST", "sources/exclude"),
            ("POST", "purge"), ("POST", "followup-draft"),
        )
        for method, endpoint in routes:
            with self.subTest(method=method, endpoint=endpoint):
                self.assertEqual(self.request(handler, method, endpoint)[0], 403)
        self.assertIsNone(app._tracker_store)
        self.assertFalse((self.root / "state" / "studio_v2.sqlite").exists())


    def test_sync_stream_rejects_invalid_parallelism(self):
        app, handler = self.server("wiki")
        for bad in (0, 9, "fast", True):
            with self.subTest(parallelism=bad):
                status = self.request(
                    handler, "POST", "sync/stream",
                    body={"expectedRoot": str(self.root), "parallelism": bad},
                )[0]
                self.assertEqual(status, 400)


class TrackerLangGraphUpgradeTests(TrackerFixture):
    def test_extract_forces_no_reasoning_and_4096_max_tokens(self):
        self.source("2026-12-10", "품질팀", body="- 라인 A 센서 교체 진행 중")
        captured = []

        def complete(request):
            captured.append(request)
            return json.dumps({
                "items": [self.action("라인 A 센서 교체", summary="진행 중", evidence="라인 A 센서 교체 진행 중")]
            }, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
        self.assertEqual(res["completed"], 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].reasoning_effort, "")
        self.assertEqual(captured[0].max_tokens, 4096)

    def test_empty_boilerplate_report_skipped_with_zero_llm_calls(self):
        self.source("2026-12-10", "품질팀", body="금주 특이사항 없음.")
        self.source("2026-12-10", "설비팀", body="- 냉각기 필터 교체 예정 (12/20)")
        calls = []

        def complete(request):
            calls.append(request)
            return json.dumps({
                "items": [self.action("냉각기 필터 교체", summary="예정", due="2026-12-20", evidence="냉각기 필터 교체 예정 (12/20)")]
            }, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
        self.assertEqual(res["emptySkipped"], 1)
        self.assertEqual(res["completed"], 2)
        self.assertEqual(len(calls), 1)

    def test_micro_batch_extraction_and_malformed_fallback(self):
        paths = []
        for idx in range(1, 5):
            rel = self.source(f"2026-12-1{idx}", "품질팀", body=f"- 설비 {idx}번 점검 완료")
            paths.append(rel)

        batch_calls = 0

        def batch_complete(request):
            nonlocal batch_calls
            batch_calls += 1
            payload = json.loads(request.messages[-1].content)
            self.assertIn("reports", payload)
            return json.dumps({
                "reports": [
                    {
                        "source_id": entry["source_id"],
                        "items": [self.action(f"설비 {i}번 점검", summary="완료", status="done", evidence=f"설비 {i}번 점검 완료")],
                    }
                    for i, entry in enumerate(payload["reports"], 1)
                ]
            }, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(batch_complete), parallelism=1, batch_size=4)
        self.assertEqual(res["batches"], 1)
        self.assertEqual(res["completed"], 4)
        self.assertEqual(batch_calls, 1)

        fallback_calls = 0

        def malformed_batch_then_single(request):
            nonlocal fallback_calls
            fallback_calls += 1
            payload = json.loads(request.messages[-1].content)
            if "reports" in payload:
                return json.dumps({"bad_key": True})
            body = payload.get("body", "")
            for i in range(1, 5):
                if f"설비 {i}번 점검 완료" in body:
                    return json.dumps({
                        "items": [self.action(f"설비 {i}번 점검", summary="완료", status="done", evidence=f"설비 {i}번 점검 완료")]
                    }, ensure_ascii=False)
            return json.dumps({"items": []})

        res2 = sync_tracker(
            self.root, self.store, CallableLLMClient(malformed_batch_then_single),
            force_reprocess=True, parallelism=1, batch_size=4,
        )
        self.assertEqual(res2["completed"], 4)
        self.assertEqual(res2["failures"], [])
        self.assertEqual(fallback_calls, 5)

    def test_sqlite_title_vector_cache_skips_reembedding_cached_titles(self):
        self.source("2026-12-03", "품질팀", body="- 펌프 진동 측정 진행")
        model_file = self.write("models/fake.onnx", "onnx")
        tok_file = self.write("models/tokenizer.json", "{}")
        embedded_batches: list[list[str]] = []

        class FakeProvider:
            def embed_documents(self, texts):
                embedded_batches.append(list(texts))
                return [[1.0, 0.0, 0.0, float(len(t) % 5)] for t in texts]
            def close(self):
                pass

        fake_mod = SimpleNamespace(
            resolve_onnx_config=lambda root, ns: SimpleNamespace(model_path=str(model_file), tokenizer_path=str(tok_file)),
            provider_from_config=lambda cfg: FakeProvider(),
        )

        def complete(request):
            raw = request.messages[-1].content
            if "펌프 진동 측정" in raw:
                return json.dumps({"items": [self.action("펌프 진동 측정", summary="진행", evidence="펌프 진동 측정 진행")]}, ensure_ascii=False)
            return json.dumps({"items": [self.action("밸브 교체 작업", summary="착수", evidence="밸브 교체 작업 착수")]}, ensure_ascii=False)

        with unittest.mock.patch("studio.core.model_preferences.disabled", return_value=False), unittest.mock.patch("studio.core.retrieval.WikiBootstrapBinding._load_module", return_value=fake_mod):
            res1 = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
            self.assertEqual(res1["embedStats"]["embeddedVectors"], 1)
            self.assertEqual(res1["embedStats"]["cachedVectors"], 0)

            self.source("2026-12-10", "품질팀", body="- 밸브 교체 작업 착수")
            res2 = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
            self.assertEqual(res2["embedStats"]["cachedVectors"], 1)
            self.assertEqual(res2["embedStats"]["embeddedVectors"], 1)
            self.assertEqual(embedded_batches[-1], ["밸브 교체 작업"])

    def test_langgraph_6_stage_events_emitted(self):
        self.source("2026-12-10", "품질팀", body="- 열교환기 세척 완료")
        events: list[tuple[str, dict]] = []

        def complete(request):
            return json.dumps({
                "items": [self.action("열교환기 세척", summary="완료", status="done", evidence="열교환기 세척 완료")]
            }, ensure_ascii=False)

        res = sync_tracker(
            self.root, self.store, CallableLLMClient(complete), parallelism=2,
            on_event=lambda etype, payload: events.append((etype, payload)),
        )
        self.assertEqual(res["completed"], 1)
        node_ends = {p.get("node") for t, p in events if t == "node_end"}
        self.assertTrue({"scan_and_batch", "verify_and_store", "embed_and_cluster", "tie_break_links", "project_radar"}.issubset(node_ends))
        self.assertTrue(any(t == "unit_started" and p.get("workerSlot") in (1, 2) for t, p in events))
        self.assertTrue(any(t == "unit_done" for t, p in events))

    def test_report_meta_stat_cache_skips_rereading_unchanged_files(self):
        from studio.core import weekly_tracker as wt

        p1 = self.source("2026-12-03", "품질팀", body="- 과제 1 진행")
        p2 = self.source("2026-12-10", "설비팀", body="- 과제 2 진행")
        config = self.store.tracker_config(self.workspace)

        first = list(wt._reports(self.root, config))
        self.assertEqual(len(first), 2)

        with unittest.mock.patch.object(wt, "_read_report", wraps=wt._read_report) as spy:
            second = list(wt._reports(self.root, config))
            self.assertEqual(len(second), 2)
            self.assertEqual(spy.call_count, 0)

            target = self.root / p2
            target.write_text(target.read_text(encoding="utf-8") + "\n- 추가 내용\n", encoding="utf-8")
            third = list(wt._reports(self.root, config))
            self.assertEqual(len(third), 2)
            self.assertEqual(spy.call_count, 1)

    def test_state_include_alibi_false_and_get_tracker_alibis(self):
        from studio.core.weekly_tracker import get_tracker_alibis

        self.source("2026-11-26", "품질팀", [self.action("패키지 수율 개선", evidence="패키지 수율 개선 진행")])
        self.source("2026-12-10", "품질팀", [self.action("신규 라인 점검", evidence="신규 라인 점검 착수")])
        self.sync()
        self.write(
            "raw/outlook/general/2026-12-12-followup.md",
            "---\nsubject: Re: 패키지 수율 개선\nreceived_at: 2026-12-12T14:00:00+09:00\n---\n패키지 수율 개선 작업 완료했습니다.\n",
        )

        fast_state = get_tracker_state(self.root, self.store, preset="all", today=TODAY, include_alibi=False)
        drop = next(it for it in fast_state["items"] if it["title"] == "패키지 수율 개선")
        self.assertEqual(drop["status"], "silent_drop")
        self.assertNotIn("alibi", drop)

        alibi_res = get_tracker_alibis(self.root, self.store, item_ids=[drop["id"]], today=TODAY)
        self.assertIn(drop["id"], alibi_res["alibis"])
        self.assertEqual(alibi_res["alibis"][drop["id"]]["status"], "activity_detected")

    def test_inbox_folder_never_becomes_department_and_real_hints_win(self):
        from studio.core.tracker_projection import tracker_department_hint

        inbox_folder = "raw/outlook/받은_편지함"
        self.store.save_tracker_config(self.workspace, {"source_folders": [inbox_folder]})

        # Direct helper priority checks
        self.assertEqual(
            tracker_department_hint(
                f"{inbox_folder}/2026-12-18_abc_mail.md",
                "[주간보고] 품질팀 12월 3주차",
                "홍길동 <hong@corp.com>",
                "",
                {},
                source_folders=[inbox_folder],
            ),
            "품질팀",
        )
        self.assertEqual(
            tracker_department_hint(
                f"{inbox_folder}/2026-12-18_abc_gal.md",
                "12월 3주차 업무 공유",
                "김영희 <kim@corp.com>",
                "",
                {},
                sender_department="공정기술팀",
                source_folders=[inbox_folder],
            ),
            "공정기술팀",
        )
        self.assertEqual(
            tracker_department_hint(
                f"{inbox_folder}/2026-12-18_abc_disp.md",
                "주간업무 공유",
                "박철수/설비보전팀/과장 <park@corp.com>",
                "",
                {},
                source_folders=[inbox_folder],
            ),
            "설비보전팀",
        )
        self.assertEqual(
            tracker_department_hint(
                f"{inbox_folder}/2026-12-18_abc_unknown.md",
                "금주 업무 보고",
                "external@partner.com",
                "",
                {},
                source_folders=[inbox_folder],
            ),
            "미분류",
        )
        self.assertEqual(
            tracker_department_hint(
                f"{inbox_folder}/반도체품질팀/2026-12-18_abc_sub.md",
                "금주 업무 보고",
                "external@partner.com",
                "",
                {},
                source_folders=[inbox_folder],
            ),
            "반도체품질팀",
        )

        # End-to-end report without department frontmatter under raw/outlook/받은_편지함
        self.write(
            f"{inbox_folder}/2026-12-18_aaaa_report.md",
            '---\nsource: "outlook"\nsubject: "[주간보고] 품질팀 12월 3주차"\n'
            'from: "홍길동 <hong@corp.com>"\nreceived_at: "2026-12-18T09:00:00+09:00"\n---\n'
            "# [주간보고] 품질팀 12월 3주차\n\n## 본문\n\n- 수입검사 기준 개정 진행 중\n",
        )
        self.write(
            f"{inbox_folder}/2026-12-18_bbbb_gal.md",
            '---\nsource: "outlook"\nsubject: "금주 보고 공유"\n'
            'from: "김영희 <kim@corp.com>"\nsender_department: "설비기술팀"\n'
            'received_at: "2026-12-18T10:00:00+09:00"\n---\n'
            "# 금주 보고 공유\n\n## 본문\n\n- 냉각기 배관 점검 완료\n",
        )
        # Attachment companions must never be scanned as weekly reports.
        self.write(
            f"{inbox_folder}/attachments/abc_01_doc.pdf.extracted.md",
            '---\nsubject: "첨부 문서"\nreceived_at: "2026-12-18T11:00:00+09:00"\n---\n# 첨부\n\n- 무시돼야 함\n',
        )

        def complete(request):
            raw = request.messages[-1].content
            if "수입검사 기준 개정" in raw:
                return json.dumps({"items": [self.action("수입검사 기준 개정", department="", summary="진행 중", evidence="수입검사 기준 개정 진행 중")]}, ensure_ascii=False)
            return json.dumps({"items": [self.action("냉각기 배관 점검", department="", summary="완료", status="done", evidence="냉각기 배관 점검 완료")]}, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
        self.assertEqual(res["completed"], 2)
        state = get_tracker_state(self.root, self.store, preset="all", today=TODAY, include_alibi=False)
        dept_names = {d["department"] for d in state["departments"]}
        self.assertNotIn("받은_편지함", dept_names)
        self.assertEqual(dept_names, {"품질팀", "설비기술팀"})

    def test_forwarded_report_unwraps_body_and_preserves_line_start(self):
        path = f"{WEEKLY}/2026-12-18-fw.md"
        content = (
            "---\n"
            'subject: "FW: [품질팀] 주간보고"\n'
            'received_at: "2026-12-18T09:00:00+09:00"\n'
            "---\n"
            "# FW: [품질팀] 주간보고\n\n"
            "| 항목 | 내용 |\n"
            "| --- | --- |\n"
            "| 보낸 사람 | 팀장 <lead@corp.com> |\n\n"
            "## 본문\n\n"
            "공유드립니다.\n\n"
            "--- 원본 메시지 ---\n"
            "보낸 사람: 홍길동 <hong@corp.com>\n"
            "보낸 날짜: 2026-12-18 오전 8:30\n"
            "제목: [품질팀] 주간보고\n\n"
            "- 센서 교체 일정 확정 진행 중\n"
        )
        self.write(path, content)
        expected_line = next(i for i, line in enumerate(content.splitlines(), 1) if "센서 교체 일정 확정" in line)

        def complete(request):
            payload = json.loads(request.messages[-1].content)
            self.assertIn("센서 교체 일정 확정 진행 중", payload["report"])
            return json.dumps({
                "items": [self.action("센서 교체 일정 확정", summary="진행 중", evidence="센서 교체 일정 확정 진행 중")]
            }, ensure_ascii=False)

        res = sync_tracker(self.root, self.store, CallableLLMClient(complete), parallelism=1)
        self.assertEqual(res["emptySkipped"], 0)
        self.assertEqual(res["completed"], 1)
        item = self.by_title()["센서 교체 일정 확정"]
        self.assertEqual(item["mentions"][0]["lineStart"], expected_line)

    def test_overdue_separated_from_silent_drop_and_skips_alibi(self):
        self.source("2026-12-08", "품질", [self.action("기한 지난 과제", due="2026-12-10")])
        self.source("2026-12-01", "품질", [self.action("사라진 과제")])
        self.sync()
        state = get_tracker_state(self.root, self.store, preset="all", today=date(2026, 12, 12), include_alibi=True)
        by_title = {item["title"]: item for item in state["items"]}
        self.assertEqual(by_title["기한 지난 과제"]["status"], "overdue")
        self.assertNotIn("alibi", by_title["기한 지난 과제"])
        self.assertEqual(by_title["사라진 과제"]["status"], "silent_drop")
        self.assertIn("alibi", by_title["사라진 과제"])
        self.assertEqual(state["kpi"]["overdue"], 1)
        self.assertEqual(state["kpi"]["silent_drop"], 1)

    def test_batch_isolation_dynamic_max_tokens_and_title_vector_model_key(self):
        from studio.core import weekly_tracker as wt
        from studio.core import tracker_projection as tp

        entries = [
            {"source": {"source_path": "a.md"}, "char_len": 500},
            {"source": {"source_path": "big.md"}, "char_len": 4500},
            {"source": {"source_path": "b.md"}, "char_len": 500},
            {"source": {"source_path": "c.md"}, "char_len": 500},
        ]
        batches = wt._build_extraction_batches(entries, max_reports=4)
        self.assertEqual([[e["source"]["source_path"] for e in g] for g in batches], [["a.md"], ["big.md"], ["b.md", "c.md"]])

        for idx in range(1, 5):
            self.source(f"2026-12-1{idx}", "품질팀", body=f"- 장비 {idx} 점검")
        seen_tokens = []
        def capture(request):
            seen_tokens.append(request.max_tokens)
            return json.dumps({"reports": [{"source_id": f"R{i}", "items": []} for i in range(1, 5)]})
        sync_tracker(self.root, self.store, CallableLLMClient(capture), parallelism=1, batch_size=4)
        self.assertEqual(seen_tokens, [8192])

        model_file = self.write("models/m.onnx", "onnx")
        tok_file = self.write("models/t.json", "{}")
        seen_keys = []
        orig_get = self.store.get_tracker_title_vectors
        def spy_get(root, model_key, hashes):
            seen_keys.append(model_key)
            return orig_get(root, model_key, hashes)
        class FakeProv:
            def embed_documents(self, texts): return [[1.0, 0.0] for _ in texts]
            def close(self): pass
        def make_mod(prefix):
            return SimpleNamespace(
                resolve_onnx_config=lambda r, ns: SimpleNamespace(
                    model_path=str(model_file), tokenizer_path=str(tok_file),
                    pooling="mean", passage_prefix=prefix,
                ),
                provider_from_config=lambda cfg: FakeProv(),
            )
        with unittest.mock.patch.object(self.store, "get_tracker_title_vectors", side_effect=spy_get), \
             unittest.mock.patch("studio.core.model_preferences.disabled", return_value=False):
            with unittest.mock.patch("studio.core.retrieval.WikiBootstrapBinding._load_module", return_value=make_mod("passage: ")):
                tp.tracker_title_vectors(self.root, ["테스트"], store=self.store)
            with unittest.mock.patch("studio.core.retrieval.WikiBootstrapBinding._load_module", return_value=make_mod("doc: ")):
                tp.tracker_title_vectors(self.root, ["테스트"], store=self.store)
        self.assertEqual(len(seen_keys), 2)
        self.assertNotEqual(seen_keys[0], seen_keys[1])


if __name__ == "__main__":
    unittest.main()
