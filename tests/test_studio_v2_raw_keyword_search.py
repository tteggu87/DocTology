"""Regression tests for ONNX-OFF raw keyword search, FTS refresh endpoint, and author credits."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.api.server import StudioServerApp, create_server
from studio.core.llm import CallableLLMClient
from studio.core.onnx_config import refresh_lexical_fts, save_onnx_config
from studio.core.retrieval import UnifiedRetrieval, WikiBootstrapBinding
from studio.core.search_profiles import index_identity, save_profile


class TestStudioV2RawKeywordSearch(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith("WIKI_ONNX_") or key == "WIKI_TOKENIZER":
                del os.environ[key]

    def _write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _start_server(self, root: Path, mode: str = "wiki") -> tuple[StudioServerApp, str]:
        app = StudioServerApp(workspace_root=root, mode=mode, llm=CallableLLMClient(lambda _: "ok"))
        self.addCleanup(app.close)
        server = create_server(app)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return app, f"http://127.0.0.1:{server.server_port}"

    def _post_json(self, base_url: str, token: str, path: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": base_url,
                "X-Studio-Token": token,
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as err:
            with err as response:
                return response.code, json.load(response)

    def test_onnx_off_raw_compound_korean_and_alphanumeric_beyond_scan_cap(self) -> None:
        for idx in range(6):
            self._write(f"raw/{idx:02d}_noise.md", f"# 일반 메모 {idx}\n별도 기록 없음\n")
        self._write("raw/90_korean_compound.md", "# 주간 현황\n이번 주 위클리리포트 요약입니다.\n")
        self._write("raw/91_attached_alnum.md", "# 메모리 로드맵\n삼성HBM4 양산 일정과 PKG_DDR5 검증.\n")

        # Turning ONNX off automatically refreshes raw_index.sqlite.
        save_onnx_config(self.root, {"disabled": True})
        self.assertTrue((self.root / "state" / "raw_index.sqlite").is_file())

        retrieval = UnifiedRetrieval(self.root)
        ko_result = retrieval.search("리포트", scope="raw", max_scan_files=2)
        self.assertFalse(ko_result.metadata["onnxUsed"])
        self.assertEqual([c.path for c in ko_result.candidates], ["raw/90_korean_compound.md"])

        hbm_result = retrieval.search("HBM4", scope="raw", max_scan_files=2)
        self.assertEqual([c.path for c in hbm_result.candidates], ["raw/91_attached_alnum.md"])

        ddr_result = retrieval.search("DDR5", scope="raw", max_scan_files=2)
        self.assertEqual([c.path for c in ddr_result.candidates], ["raw/91_attached_alnum.md"])

    def test_onnx_off_ko_mixed_raw_scope_preserves_live_fts_and_rejects_stale_ghost(self) -> None:
        for idx in range(5):
            self._write(f"raw/{idx:02d}_noise.md", f"# 일반 {idx}\n무관한 내용\n")
        target = self._write("raw/99_target.md", "# 삼성HBM4 이슈\nPKG_DDR5 시험 결과 정리\n")
        save_onnx_config(self.root, {"disabled": True})
        save_profile(
            self.root,
            "ko_mixed",
            {
                "queries": 10,
                "falseVerifications": 0,
                "baselineTop1": 0.5,
                "top1": 0.8,
                "baselineRecall": 0.7,
                "recall": 0.9,
            },
            index_identity(self.root),
        )

        retrieval = UnifiedRetrieval(self.root)
        live = retrieval.search("DDR5", scope="raw", max_scan_files=2)
        self.assertTrue(live.metadata["fieldScoring"])
        self.assertEqual([c.path for c in live.candidates], ["raw/99_target.md"])

        # Edit live file without rebuilding FTS: stale FTS entry must NOT be returned.
        target.write_text("# 수정된 문서\n관련 없는 내용으로 변경됨\n", encoding="utf-8")
        stale = retrieval.search("DDR5", scope="raw", max_scan_files=2)
        self.assertEqual(stale.candidates, [])

    def test_refresh_fts_endpoint_rebuilds_raw_index_with_onnx_disabled_and_guards_modes(self) -> None:
        for idx in range(5):
            self._write(f"raw/{idx:02d}_noise.md", f"# 잡담 {idx}\n내용 없음\n")
        save_onnx_config(self.root, {"disabled": True})
        # Simulate user dropping a new raw file directly via OS explorer after disabling ONNX.
        self._write("raw/99_dropped.md", "# 외부 복사\n신규HBM5 시료 입고 완료\n")

        app, base_url = self._start_server(self.root, mode="wiki")
        code_missing, _ = self._post_json(base_url, app.token, "/api/v2/retrieval/refresh-fts", {})
        self.assertEqual(code_missing, 400)

        code_mismatch, _ = self._post_json(
            base_url,
            app.token,
            "/api/v2/retrieval/refresh-fts",
            {"expectedRoot": str(self.root / "other")},
        )
        self.assertEqual(code_mismatch, 409)

        code_ok, payload = self._post_json(
            base_url,
            app.token,
            "/api/v2/retrieval/refresh-fts",
            {"expectedRoot": str(self.root)},
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(payload["status"], "refreshed")
        self.assertEqual(payload["rawIndexRefresh"]["status"], "refreshed")

        retrieval = UnifiedRetrieval(self.root)
        found = retrieval.search("HBM5", scope="raw", max_scan_files=2)
        self.assertEqual([c.path for c in found.candidates], ["raw/99_dropped.md"])

        # Project mode must reject FTS refresh with 403.
        project_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (project_root / "README.md").write_text("# Project\n", encoding="utf-8")
        proj_app, proj_url = self._start_server(project_root, mode="project")
        code_proj, _ = self._post_json(
            proj_url,
            proj_app.token,
            "/api/v2/retrieval/refresh-fts",
            {"expectedRoot": str(project_root)},
        )
        self.assertEqual(code_proj, 403)

    def test_refresh_lexical_fts_helper_skips_unconfigured_wiki_and_refreshes_raw(self) -> None:
        self._write("raw/doc.md", "# 원문\n키워드 테스트\n")
        result = refresh_lexical_fts(self.root)
        self.assertEqual(result["status"], "refreshed")
        self.assertEqual(result["rawIndexRefresh"]["status"], "refreshed")
        self.assertEqual(result["wikiIndexRefresh"]["status"], "skipped")
        self.assertEqual(WikiBootstrapBinding.refresh_raw_fts_index(self.root)["status"], "refreshed")

    def test_author_credit_and_refresh_fts_button_present_in_ui_assets(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        html = (repo_root / "studio" / "web" / "index.html").read_text(encoding="utf-8")
        app_js = (repo_root / "studio" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn('class="intro-credit"', html)
        self.assertIn('class="brand-credit"', html)
        self.assertIn('class="opening-credit"', html)
        self.assertGreaterEqual(html.count("황성환"), 3)
        self.assertIn('id="refresh-fts-btn"', html)
        self.assertIn("/api/v2/retrieval/refresh-fts", app_js)


if __name__ == "__main__":
    unittest.main()
