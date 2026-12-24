"""Regression tests for Windows Py3.12 stat stamps, recency scan/filtering, ranking, and today injection."""
from __future__ import annotations

from datetime import date, timedelta
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import studio.core.retrieval as retrieval_mod
from studio.core.chat_tools import (
    extract_document_meta,
    parse_query_directives,
    tool_filter_meta,
    tool_grep_literal,
    tool_peek_outline,
    tool_read_lines,
)
from studio.core.llm import LLMClient, LLMRequest, LLMResponse
from studio.core.retrieval import UnifiedRetrieval, _file_stamp, _read_regular_snapshot
from studio.core.sleek_ranking import RankedCandidate, rank_sleek_v3
from studio.graphs.chat_agent_lanes import BulkRuntime, _map_worker
from studio.graphs.chat_graph import WikiChatGraph
from studio.graphs.state import ChatState


class _CaptureLLM(LLMClient):
    def __init__(self, responses: list[str] | None = None) -> None:
        self.requests: list[LLMRequest] = []
        self._responses = list(responses or ['["요약"]'])

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        content = self._responses.pop(0) if self._responses else '["요약"]'
        return LLMResponse(content=content, model=request.model or "stub", usage={})

    def stream(self, request: LLMRequest):
        self.requests.append(request)
        yield "테스트 답변 [S1]"


class WindowsStatStampTests(unittest.TestCase):
    def test_windows_file_stamp_ignores_ctime_divergence_between_lstat_and_fstat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "note.md"
            payload = b"# Title\nHello Windows 3.12\n"
            doc.write_bytes(payload)
            real = doc.lstat()
            lstat_info = SimpleNamespace(
                st_mode=real.st_mode, st_dev=real.st_dev, st_ino=real.st_ino,
                st_size=real.st_size, st_mtime_ns=real.st_mtime_ns,
                st_ctime_ns=1_000_000_005, st_birthtime_ns=1_000_000_000,
            )
            fstat_info = SimpleNamespace(
                st_mode=real.st_mode, st_dev=real.st_dev, st_ino=real.st_ino,
                st_size=real.st_size, st_mtime_ns=real.st_mtime_ns,
                st_ctime_ns=1_000_000_999, st_birthtime_ns=1_000_000_000,
            )
            with patch.object(retrieval_mod, "_WINDOWS", True):
                self.assertEqual(_file_stamp(lstat_info), _file_stamp(fstat_info))
                with patch.object(os, "fstat", return_value=fstat_info), \
                        patch.object(Path, "lstat", return_value=lstat_info):
                    self.assertEqual(_read_regular_snapshot(doc.resolve(), lstat_info), payload)

    def test_windows_file_stamp_still_rejects_birthtime_or_size_change(self) -> None:
        base = SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644, st_dev=1, st_ino=2, st_size=10,
            st_mtime_ns=100, st_ctime_ns=5, st_birthtime_ns=50,
        )
        changed_birth = SimpleNamespace(**{**base.__dict__, "st_birthtime_ns": 51})
        changed_mtime = SimpleNamespace(**{**base.__dict__, "st_mtime_ns": 101})
        changed_size = SimpleNamespace(**{**base.__dict__, "st_size": 11})
        changed_ctime = SimpleNamespace(**{**base.__dict__, "st_ctime_ns": 99})
        with patch.object(retrieval_mod, "_WINDOWS", True):
            self.assertNotEqual(_file_stamp(base), _file_stamp(changed_birth))
            self.assertNotEqual(_file_stamp(base), _file_stamp(changed_mtime))
            self.assertNotEqual(_file_stamp(base), _file_stamp(changed_size))
            self.assertEqual(_file_stamp(base), _file_stamp(changed_ctime))
        with patch.object(retrieval_mod, "_WINDOWS", False):
            self.assertNotEqual(_file_stamp(base), _file_stamp(changed_ctime))

    def test_tools_succeed_after_utime_modification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wiki = root / "wiki"
            wiki.mkdir()
            doc = wiki / "2026-12-20-report.md"
            doc.write_text("---\ndate: 2026-12-20\ntitle: 보고서\n---\n# 보고서\n본문 키워드 Alpha\n", encoding="utf-8")
            os.utime(doc, (1_700_000_000, 1_700_000_000))
            ret = UnifiedRetrieval(root, mode="wiki")
            inv = ret.inventory()
            meta = extract_document_meta(ret, inv, "wiki/2026-12-20-report.md")
            self.assertIsNotNone(meta)
            self.assertEqual(meta.date, "2026-12-20")
            self.assertEqual(tool_grep_literal(ret, inv, "Alpha")["hits"], 1)
            self.assertEqual(tool_peek_outline(ret, inv, "wiki/2026-12-20-report.md")["headings"][0]["title"], "보고서")
            self.assertIn("Alpha", tool_read_lines(ret, inv, "wiki/2026-12-20-report.md", 1, 10).excerpt)


class ScanCapAndDateDirectiveTests(unittest.TestCase):
    def test_filter_meta_and_search_reach_newest_files_beyond_400_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mail_dir = root / "raw" / "outlook" / "inbox"
            mail_dir.mkdir(parents=True)
            start = date(2025, 1, 1)
            for idx in range(420):
                day = (start + timedelta(days=idx)).isoformat()
                f = mail_dir / f"{day}-msg-{idx:03d}.md"
                marker = "NEEDLE-LATEST-419" if idx == 419 else "공통 안내"
                body = f"---\ndate: {day}\nsubject: 메일 {idx}\n---\n# 메일 {idx}\n{marker} 메일입니다.\n"
                f.write_text(body, encoding="utf-8")
            ret = UnifiedRetrieval(root, mode="wiki")
            inv = ret.inventory()
            self.assertEqual(len(inv), 420)
            res = tool_filter_meta(ret, inv, after="2026-02-20", limit=10)
            self.assertTrue(res["truncated"])
            self.assertGreater(res["hits"], 0)
            self.assertEqual(res["items"][0]["date"], (start + timedelta(days=419)).isoformat())

            grep_res = tool_grep_literal(ret, inv, "NEEDLE-LATEST-419")
            self.assertEqual(grep_res["hits"], 1)
            self.assertTrue(grep_res["matches"][0]["path"].endswith("msg-419.md"))

            search_res = ret.search("최근 메일 안내", lexical_only=True, limit=5, prefer_recent=True,
                                    today=date(2026, 2, 25))
            self.assertTrue(search_res.candidates)
            self.assertGreaterEqual(search_res.candidates[0].date, "2026-02-01")

    def test_parse_query_directives_extended_dates_and_recency(self) -> None:
        today = date(2026, 12, 24)
        cases = [
            ("오늘 받은 메일", ("2026-12-24", "2026-12-24", True)),
            ("어제 회의록", ("2026-12-23", "2026-12-23", True)),
            ("그제 보고서", ("2026-12-22", "2026-12-22", True)),
            ("today updates", ("2026-12-24", "2026-12-24", True)),
            ("yesterday mail", ("2026-12-23", "2026-12-23", True)),
            ("최근 2주 메일", ("2026-12-11", "2026-12-24", True)),
            ("지난 3개월 이슈", ("2026-09-24", "2026-12-24", True)),
            ("올해 실적", ("2026-01-01", "2026-12-31", True)),
            ("작년 감사", ("2025-01-01", "2025-12-31", True)),
            ("2026.12.20 회의", ("2026-12-20", "2026-12-20", False)),
            ("2026/12/21 메일", ("2026-12-21", "2026-12-21", False)),
            ("2026년 12월 22일 공지", ("2026-12-22", "2026-12-22", False)),
            ("12월 15일 일정", ("2026-12-15", "2026-12-15", False)),
            ("26년 12월 이메일 없나?", ("2026-12-01", "2026-12-31", False)),
            ("'26년 12월 보고서", ("2026-12-01", "2026-12-31", False)),
            ("12월 이메일", ("2026-12-01", "2026-12-31", False)),
            ("최근 한달 메일", ("2026-11-24", "2026-12-24", True)),
            ("최근 한 달 메일", ("2026-11-24", "2026-12-24", True)),
            ("최근 일주일 메일", ("2026-12-18", "2026-12-24", True)),
            ("지난 두 달 이슈", ("2026-10-24", "2026-12-24", True)),
            ("최근 석 달 보고", ("2026-09-24", "2026-12-24", True)),
            ("최근 사흘 공지", ("2026-12-22", "2026-12-24", True)),
            ("최근 반년 점검", ("2026-06-24", "2026-12-24", True)),
            ("last two weeks updates", ("2026-12-11", "2026-12-24", True)),
            ("최근 메일 뭐 왔어?", ("", "", True)),
            ("latest news", ("", "", True)),
            ("최근 7일 2025-01 스펙 메일", ("2026-12-18", "2026-12-24", True)),
        ]
        for query, (exp_after, exp_before, exp_recent) in cases:
            with self.subTest(query=query):
                d = parse_query_directives(query, today=today)
                self.assertEqual((d["after"], d["before"], d["prefer_recent"]), (exp_after, exp_before, exp_recent))
        # Standalone month in January resolves to previous year's December
        jan_d = parse_query_directives("12월 이메일", today=date(2027, 1, 10))
        self.assertEqual((jan_d["after"], jan_d["before"]), ("2026-12-01", "2026-12-31"))

    def test_search_after_before_hard_filters_and_handles_date_only_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mail_dir = root / "raw" / "outlook" / "inbox"
            mail_dir.mkdir(parents=True)
            (mail_dir / "2026-12-20-dec.md").write_text(
                "---\ndate: 2026-12-20\nsubject: 안전보건 점검\n---\n# 안전보건 점검\n점검 결과 공유드립니다.\n",
                encoding="utf-8",
            )
            (mail_dir / "2025-11-10-old.md").write_text(
                "---\ndate: 2025-11-10\nsubject: 26년 12월 이메일 계획\n---\n# 계획\n26년 12월 이메일 초안입니다.\n",
                encoding="utf-8",
            )
            ret = UnifiedRetrieval(root, mode="wiki")
            d = parse_query_directives("26년 12월 이메일 없나?", today=date(2026, 12, 24))
            res = ret.search(
                "26년 12월 이메일 없나?", lexical_only=True, limit=8,
                after=d["after"], before=d["before"], today=date(2026, 12, 24),
            )
            self.assertEqual([c.path for c in res.candidates], ["raw/outlook/inbox/2026-12-20-dec.md"])
            self.assertFalse(res.metadata.get("dateFilterFallback"))

            # 0 docs in requested window -> soft fallback with dateFilterFallback=True
            empty_res = ret.search(
                "이메일", lexical_only=True, limit=8,
                after="2026-06-01", before="2026-06-30", today=date(2026, 12, 24),
            )
            self.assertTrue(empty_res.candidates)
            self.assertTrue(empty_res.metadata.get("dateFilterFallback"))

    def test_augment_investigation_date_window_hard_filter_and_zero_hit_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mail_dir = root / "raw" / "outlook" / "inbox"
            mail_dir.mkdir(parents=True)
            (mail_dir / "2026-12-23-new.md").write_text(
                "---\ndate: 2026-12-23\nsubject: 안전점검\n---\n# 안전점검\n어제 안전점검 완료\n", encoding="utf-8",
            )
            (mail_dir / "2025-05-01-old.md").write_text(
                "---\ndate: 2025-05-01\nsubject: 과거 안전점검\n---\n# 과거 안전점검\n작년 안전점검 기록\n", encoding="utf-8",
            )
            ret = UnifiedRetrieval(root, mode="wiki")
            inv = ret.inventory()
            graph = WikiChatGraph(ret, _CaptureLLM(), today_fn=lambda: date(2026, 12, 24))

            # In-window hit exists -> out-of-window candidate is filtered out
            state = ChatState(
                run_id="r1", conversation_id="c1", workspace_root=str(root), mode="wiki",
                query="어제 안전점검", lane="investigate",
            )
            state.candidate_paths = ["raw/outlook/inbox/2025-05-01-old.md", "raw/outlook/inbox/2026-12-23-new.md"]
            state.retrieval_usage["candidateSources"] = {p: ["lexical_scan"] for p in state.candidate_paths}
            state.retrieval_usage["timings"] = {"nodes": {}, "channels": {}}
            ctx = {
                "inventory": inv,
                "directives": parse_query_directives("어제 안전점검", today=date(2026, 12, 24)),
                "seed_scores": {},
                "legacy_email_targets": (),
                "cancel_event": None,
                "search_query": "어제 안전점검",
            }
            graph._augment_investigation(ctx, state, metadata=True)
            self.assertEqual(state.candidate_paths, ["raw/outlook/inbox/2026-12-23-new.md"])
            self.assertFalse(state.retrieval_usage.get("dateFilterFallback"))

            # 0 in-window hits -> soft fallback preserves existing candidates and sets flag
            state2 = ChatState(
                run_id="r2", conversation_id="c2", workspace_root=str(root), mode="wiki",
                query="오늘 안전점검", lane="investigate",
            )
            state2.candidate_paths = ["raw/outlook/inbox/2025-05-01-old.md"]
            state2.retrieval_usage["candidateSources"] = {"raw/outlook/inbox/2025-05-01-old.md": ["lexical_scan"]}
            state2.retrieval_usage["timings"] = {"nodes": {}, "channels": {}}
            ctx2 = {**ctx, "directives": parse_query_directives("오늘 안전점검", today=date(2026, 12, 24)),
                    "seed_scores": {}, "search_query": "오늘 안전점검"}
            graph._augment_investigation(ctx2, state2, metadata=True)
            self.assertEqual(state2.candidate_paths, ["raw/outlook/inbox/2025-05-01-old.md"])
            self.assertTrue(state2.retrieval_usage.get("dateFilterFallback"))


class RankingAndPromptTodayTests(unittest.TestCase):
    def test_recency_ranking_conditional_clamped_and_wiki_neutral(self) -> None:
        today = date(2026, 12, 24)
        lex = {
            "raw/old.md": RankedCandidate("raw/old.md", "Old", 10.0, "lexical_scan", lexical_score=10.0),
            "raw/new.md": RankedCandidate("raw/new.md", "New", 9.0, "lexical_scan", lexical_score=9.0),
            "raw/future.md": RankedCandidate("raw/future.md", "Future", 9.0, "lexical_scan", lexical_score=9.0),
            "wiki/guide.md": RankedCandidate("wiki/guide.md", "Guide", 9.0, "lexical_scan", lexical_score=9.0),
        }
        dates = {
            "raw/old.md": "2025-01-01",
            "raw/new.md": "2026-12-24",
            "raw/future.md": "2027-06-01",
            "wiki/guide.md": "",
        }
        # Non-temporal: old (10.0) stays first
        non_temporal = rank_sleek_v3(
            query="spec", terms=["spec"], lexical_candidates=lex, semantic_candidates={},
            doc_freq={"spec": 4}, corpus_size=4, adjacency={},
            doc_titles={k: v.title for k, v in lex.items()}, doc_snippets={},
            doc_dates=dates, today=today, recency_weight=0.0,
        )
        self.assertEqual(non_temporal.candidates[0].path, "raw/old.md")

        # Temporal: new (9.0 * 1.2 = 10.8) and future (clamped to same 10.8) outrank old (~10.0)
        temporal = rank_sleek_v3(
            query="최신 spec", terms=["spec"], lexical_candidates=lex, semantic_candidates={},
            doc_freq={"spec": 4}, corpus_size=4, adjacency={},
            doc_titles={k: v.title for k, v in lex.items()}, doc_snippets={},
            doc_dates=dates, today=today, recency_weight=0.20,
        )
        scores = {c.path: c.score for c in temporal.candidates}
        self.assertAlmostEqual(scores["raw/new.md"], scores["raw/future.md"], places=6)
        self.assertGreater(scores["raw/new.md"], scores["raw/old.md"])
        # Undated wiki gets neutral 0.5*w boost (9.0 * 1.1 = 9.9), strictly above raw 9.0
        self.assertAlmostEqual(scores["wiki/guide.md"], 9.9, places=6)

    def test_prompts_inject_today_in_user_message_and_keep_map_system_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wiki = root / "wiki"
            wiki.mkdir()
            long_doc = wiki / "2026-12-20-long.md"
            filler = "서론 문장입니다.\n" * 800
            long_doc.write_text(
                f"---\ndate: 2026-12-20\ntitle: 긴 문서\n---\n# 긴 문서\n{filler}\n핵심 타겟 ZZZ-999 결과\n",
                encoding="utf-8",
            )
            ret = UnifiedRetrieval(root, mode="wiki")
            receipt = ret.read_document("wiki/2026-12-20-long.md", limit=500, focus_query="ZZZ-999")
            self.assertEqual(receipt.date, "2026-12-20")
            self.assertGreater(receipt.offset, 0)  # frontmatter clipped out of excerpt
            # excerpt_sha256 remains valid
            verified_text, _ = ret.verified_receipt_text(receipt)
            self.assertIsNotNone(verified_text)
            self.assertEqual(verified_text[receipt.offset: receipt.offset + receipt.length], receipt.excerpt)

            llm = _CaptureLLM()
            graph = WikiChatGraph(ret, llm, today_fn=lambda: date(2026, 12, 24))
            state = ChatState(
                run_id="r1", conversation_id="c1", workspace_root=str(root), mode="wiki", query="ZZZ-999 최신 상태",
            )
            msgs = graph._build_messages(state, {"wiki/2026-12-20-long.md": receipt})
            self.assertNotIn("2026-12-24", msgs[0].content)
            self.assertIn("기준일(오늘): 2026-12-24", msgs[-1].content)
            self.assertIn("date: 2026-12-20", msgs[-1].content)

            bulk_msgs = graph._bulk_messages(state, {"wiki/2026-12-20-long.md": receipt}, {})
            self.assertNotIn("2026-12-24", bulk_msgs[0].content)
            self.assertIn("기준일(오늘): 2026-12-24", bulk_msgs[-1].content)
            self.assertIn("(2026-12-20)", bulk_msgs[-1].content)

            # _map_worker system prompt stays byte-identical across different dates
            inv = ret.inventory()
            state.retrieval_usage["mapReduce"] = {"batches": 1}
            llm1, llm2 = _CaptureLLM(), _CaptureLLM()
            rt1 = BulkRuntime(ret, llm1, inv, state, None, {}, False, lambda _: None, lambda: None,
                              today=date(2026, 12, 24))
            rt2 = BulkRuntime(ret, llm2, inv, state, None, {}, False, lambda _: None, lambda: None,
                              today=date(2026, 12, 25))
            with patch("studio.graphs.chat_agent_lanes.get_stream_writer", return_value=lambda _: None):
                _map_worker({"run_id": "r1", "batch_index": 0, "paths": ["wiki/2026-12-20-long.md"]}, rt1)
                _map_worker({"run_id": "r2", "batch_index": 0, "paths": ["wiki/2026-12-20-long.md"]}, rt2)
            self.assertEqual(llm1.requests[0].messages[0].content, llm2.requests[0].messages[0].content)
            payload1 = json.loads(llm1.requests[0].messages[1].content)
            payload2 = json.loads(llm2.requests[0].messages[1].content)
            self.assertEqual(payload1["today"], "2026-12-24")
            self.assertEqual(payload2["today"], "2026-12-25")
            self.assertEqual(payload1["dates"], ["2026-12-20"])


if __name__ == "__main__":
    unittest.main()
