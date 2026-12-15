"""Vision OCR contract and local HTTP integration, without external API calls."""
import base64
from contextlib import nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest import skipUnless
from unittest.mock import Mock, patch

from studio.__main__ import main
from studio.core import local_ocr, vision_ocr
from studio.core.extractors import extraction_issues
from studio.core.llm import (
    LLMCancelledError, LLMMessage, LLMRequest, LLMResponse, OpenAICompatibleClient,
    _estimate_prompt_tokens, load_llm_config, save_llm_config,
)
from studio.core.outlook_mail import AttachmentData, EmailMessage
from studio.core.vision_ocr import vision_ocr_identity, vision_ocr_image, vision_ocr_pdf_pages
from tests.test_studio_v2_llm_settings import StudioHTTPTestCase
from tests.test_studio_v2_multiformat import pdf

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAE0lEQVR4nGP8//8/AwMDEwMYAAAkBgMBXaJOiAAAAABJRU5ErkJggg==")
_MAIN = "http://localhost/v1"
_OTHER = "https://vision.example/v1"


class VisionOCRTest(StudioHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / "image.png"
        self.path.write_bytes(_PNG)
        self.client = OpenAICompatibleClient(_MAIN, api_key="main-secret", default_model="chat",
                                              ocr_mode="llm", ocr_model="vision")

    def test_multimodal_wire_and_bounded_token_estimate(self):
        parts = [{"type": "text", "text": "한글" * 60},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 300000}}]
        req = LLMRequest([LLMMessage("system", "abcd"), LLMMessage("user", parts + parts)])
        self.assertEqual(_estimate_prompt_tokens(req), 122 + 2048)
        payload = json.loads(self.client._build_request(req, stream=False).data)
        self.assertEqual(payload["messages"][1]["content"], parts + parts)

    def test_key_and_rate_limiter_scope(self):
        self.assertIs(self.client.resolve_ocr_client(), self.client)
        self.assertTrue(self.client.public_config()["ocrUsingMainKey"])
        self.client.configure(ocr_base_url=_MAIN + "/", ocr_model="")
        self.assertEqual(self.client.public_config()["ocrEffectiveModel"], "chat")
        self.assertIs(self.client.resolve_ocr_client(), self.client)
        self.client.configure(ocr_api_key="separate-secret")
        first = self.client.resolve_ocr_client()
        self.assertIsNot(first._limiter, self.client._limiter)
        self.assertIs(first, self.client.resolve_ocr_client())
        self.client.configure(ocr_base_url=_OTHER)
        second = self.client.resolve_ocr_client()
        self.assertIsNot(first, second)
        self.assertEqual(second.private_config()["apiKey"], "")
        self.client.configure(ocr_reuse_main_key=True)
        self.assertEqual(self.client.resolve_ocr_client().private_config()["apiKey"], "main-secret")
        self.assertEqual(self.client.private_config()["ocrReuseMainKey"], "1")
        self.client.configure(ocr_base_url="https://different.example")
        self.assertFalse(self.client.public_config()["ocrUsingMainKey"])
        self.assertEqual(self.client.resolve_ocr_client().private_config()["apiKey"], "")

    def test_private_round_trip_and_sanitized_public_fields(self):
        secret = "sk-vision-private-4321"
        self.client.configure(ocr_base_url=f"https://user:pass@vision.example/{secret}?q=hidden",
                              ocr_model="vision-" + secret, ocr_api_key=secret, ocr_reuse_main_key=True)
        for health in (False, True):
            public = self.client.public_config(health=health)
            self.assertNotIn("ocrApiKey", public)
            self.assertEqual(public["ocrApiKeyPreview"], "sk-••••4321")
            self.assertTrue(public["ocrHasApiKey"])
            self.assertFalse(public["ocrUsingMainKey"])
            for value in (secret, "main-secret", "user:pass", "hidden"):
                self.assertNotIn(value, str(public))
        saved = self.client.private_config()
        self.assertTrue(all(isinstance(value, str) for value in saved.values()))
        save_llm_config(self.root, saved)
        with patch("studio.__main__.create_server") as create, redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--root", str(self.root)]), 0)
        self.assertEqual(create.call_args.args[0].llm.private_config(), saved)

    def test_transcription_cache_blank_and_cancel(self):
        complete = self.client.complete = Mock(side_effect=[
            LLMResponse("```text\n금액 5,000원\n```", "vision"), LLMResponse(" nO_tExT ", "vision2"),
        ])
        for model, expected in (("vision", "금액 5,000원"), ("vision2", "")):
            for _ in range(2):
                self.assertEqual(vision_ocr_image(self.path, self.client, model=model, workspace_root=self.root),
                                 (expected, []))
            engine = vision_ocr_identity(_MAIN, model)
            self.assertRegex(engine, r"^vision-llm-[a-f0-9]{16}$")
            cache = self.root / "state/ocr_cache" / engine / (hashlib.sha256(_PNG).hexdigest() + ".json")
            self.assertEqual(json.loads(cache.read_text())["text"], expected)
        self.assertEqual(complete.call_count, 2)
        req = complete.call_args_list[0].args[0]
        self.assertEqual((req.model, req.temperature, req.max_tokens, req.reasoning_effort), ("vision", 0, 4096, "off"))
        self.assertIn("NO_TEXT", req.messages[0].content)
        self.assertTrue(req.messages[1].content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        with self.assertRaises(LLMCancelledError):
            vision_ocr_image(self.path, self.client, cancel_check=lambda: True)

    def test_reasoning_retry_and_uncached_errors(self):
        self.client.complete = Mock(side_effect=[
            RuntimeError("LLM HTTP error: status 422"), LLMResponse("NO_TEXT is printed", "gpt-5"),
            RuntimeError("LLM HTTP error: status 401"), LLMResponse("ok", "other"),
        ])
        self.assertEqual(vision_ocr_image(self.path, self.client, model="gpt-5"), ("NO_TEXT is printed", []))
        self.assertEqual([c.args[0].reasoning_effort for c in self.client.complete.call_args_list], ["off", "low"])
        self.assertEqual(vision_ocr_image(self.path, self.client, workspace_root=self.root), ("", ["OCR_FAILED"]))
        self.assertEqual(vision_ocr_image(self.path, self.client, workspace_root=self.root), ("ok", []))

    def test_invalid_file_and_oversize_are_never_sent(self):
        self.client.complete = Mock()
        link = self.root / "link.png"
        link.symlink_to(self.path)
        for invalid in (link, self.root, self.root / "absent"):
            self.assertEqual(vision_ocr_image(invalid, self.client), ("", ["OCR_FAILED"]))
        self.path.write_bytes(b"bad")
        self.assertEqual(vision_ocr_image(self.path, self.client), ("", ["OCR_FAILED"]))
        with self.path.open("wb") as handle:
            handle.truncate(25_000_001)
        self.assertEqual(vision_ocr_image(self.path, self.client), ("", ["OCR_LIMIT"]))
        self.client.complete.assert_not_called()

    def test_cache_rejects_directory_and_file_symlinks(self):
        outside = self.root / "other"
        outside.mkdir()
        self.client.complete = Mock(return_value=LLMResponse("real", "chat"))
        engine = vision_ocr_identity(_MAIN, "chat")
        cache = self.root / "state/ocr_cache" / engine
        for directory in (self.root / "state", self.root / "state/ocr_cache", cache):
            directory.symlink_to(outside, target_is_directory=True)
            self.assertEqual(vision_ocr_image(self.path, self.client, workspace_root=self.root), ("real", []))
            self.assertEqual(list(outside.iterdir()), [])
            directory.unlink()
            directory.mkdir()
        target = outside / "secret"
        target.write_text('{"text":"forged"}')
        link = cache / (hashlib.sha256(_PNG).hexdigest() + ".json")
        link.symlink_to(target)
        self.assertEqual(vision_ocr_image(self.path, self.client, workspace_root=self.root), ("real", []))
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), '{"text":"forged"}')

    def test_optional_pillow_fallback(self):
        self.client.complete = Mock(return_value=LLMResponse("ok", "chat"))
        with patch.dict(sys.modules, {"PIL": None}):
            self.assertEqual(vision_ocr_image(self.path, self.client), ("ok", []))
            self.path.write_bytes(b"GIF89a")
            self.assertEqual(vision_ocr_image(self.path, self.client), ("", ["OCR_FAILED"]))
            self.path.write_bytes(_PNG + bytes(4_000_000))
            self.assertEqual(vision_ocr_image(self.path, self.client), ("", ["OCR_LIMIT"]))
        self.client.complete.assert_called_once()

    def test_resize_and_convert(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow optional")
        for fmt in ("BMP", "GIF", "JPEG", "PNG", "WEBP"):
            original = io.BytesIO()
            Image.new("RGB", (3200, 160)).save(original, fmt)
            mime, data = vision_ocr._encode_image(original.getvalue())
            self.assertEqual(mime, "jpeg" if fmt == "JPEG" else "png")
            with Image.open(io.BytesIO(data)) as image:
                self.assertEqual(image.size, (1600, 80))

    def test_pdf_missing_renderer_and_bounded_missing_pages(self):
        path = self.root / "scan.pdf"
        path.write_bytes(pdf("first", ""))
        with patch("shutil.which", return_value=None), patch.dict(sys.modules, {"pypdfium2": None}):
            self.assertEqual(vision_ocr_pdf_pages(path, ["first", ""], self.client), (["first", ""], ["NEEDS_OCR"]))
        with (patch("shutil.which", return_value="renderer"), patch("subprocess.run") as run,
              patch.object(vision_ocr, "vision_ocr_image", return_value=("scan", []))):
            result, issues = vision_ocr_pdf_pages(path, ["first"] + [""] * 13, self.client)
            self.assertEqual(result, ["first"] + ["scan"] * 12 + [""])
            self.assertEqual(issues, ["OCR_LIMIT"])
            self.assertEqual([call.args[0][2] for call in run.call_args_list], list(map(str, range(2, 14))))

    @skipUnless(shutil.which("pdftoppm"), "Poppler optional")
    def test_real_pdf_render(self):
        path = self.root / "scan.pdf"
        path.write_bytes(pdf("first", ""))
        self.client.complete = Mock(return_value=LLMResponse("second", "chat"))
        self.assertEqual(vision_ocr_pdf_pages(path, ["first", ""], self.client), (["first", "second"], []))

    def test_ocr_catalog_and_configuration_over_http(self):
        url = self.provider()
        self.remote.catalog = {"data": [{"id": "vision", "owned_by": "sk-dedicated-secret"}]}
        self.studio(self.client)
        settings = {"ocrBaseUrl": url, "ocrMode": "llm", "ocrModel": "vision-x"}
        for fields, auth in (({}, None), ({"ocrReuseMainKey": True}, "Bearer main-secret"),
                             ({"ocrApiKey": "sk-dedicated-secret"}, "Bearer sk-dedicated-secret")):
            status, probe = self.request("llm/models", {"target": "ocr", **settings, **fields})
            self.assertEqual((status, probe["baseUrl"], probe["models"][0]["id"]), (200, url, "vision"))
            self.assertEqual(self.remote.requests[-1][1], auth)
            if fields.get("ocrApiKey"):
                self.assertNotIn("sk-dedicated-secret", str(probe))
        self.assertIsNone(load_llm_config(self.root))
        status, public = self.request("llm/config", {**settings, "ocrApiKey": "sk-dedicated-secret"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("llm/config")[1], public)
        self.assertEqual(load_llm_config(self.root)["ocrApiKey"], "sk-dedicated-secret")
        self.assertEqual(public["ocrEffectiveModel"], "vision-x")
        self.assertNotIn("sk-dedicated-secret", str((public, self.request("health"))))
        self.request("llm/models", {"target": "ocr", "ocrApiKey": ""})
        self.assertEqual(self.remote.requests[-1][1], "Bearer sk-dedicated-secret")
        self.request("llm/config", {"clearOcrApiKey": True, "ocrReuseMainKey": True})
        self.assertEqual(load_llm_config(self.root)["ocrReuseMainKey"], "1")
        self.request("llm/models", {"target": "ocr", "ocrBaseUrl": url + "/other"})
        self.assertIsNone(self.remote.requests[-1][1])
        for bad in ({"ocrMode": "bad"}, {"ocrBaseUrl": "file:///root"}, {"ocrApiKey": "한글"},
                    {"clearOcrApiKey": 1}, {"ocrReuseMainKey": "1"}, {"ocrModel": False}):
            self.assertEqual(self.request("llm/config", bad)[0], 400)
        self.assertEqual(self.request("llm/models", {"target": "bad"})[0], 400)

    def test_dedicated_ocr_wire_uses_only_approved_key(self):
        url = self.provider()
        self.studio(self.client)
        self.request("llm/models", {"target": "ocr", "baseUrl": url, "ocrBaseUrl": url})
        self.assertIsNone(self.remote.requests[-1][1])
        for i, (fields, auth) in enumerate([({}, None), ({"ocrApiKey": "vision-secret"}, "Bearer vision-secret"),
                                            ({"clearOcrApiKey": True, "ocrReuseMainKey": True}, "Bearer main-secret")]):
            self.request("llm/config", {"ocrBaseUrl": url, "ocrModel": f"vision-{i}", **fields})
            _, issues = self.app.active_ocr_provider().ocr_image(self.path)
            self.assertEqual(issues, [])
            route, key, payload = self.remote.requests[-1]
            self.assertEqual((route, key), ("/v1/chat/completions", auth))
            self.assertEqual((payload["model"], payload["max_tokens"], payload["temperature"],
                              payload["reasoning_effort"]), (f"vision-{i}", 4096, 0.0, "off"))
            self.assertEqual(payload["messages"][1]["content"][1]["type"], "image_url")

    def test_intake_upload_folder_and_freshness(self):
        self.studio(self.client)
        self.client.complete = Mock(return_value=LLMResponse("월별 비용", "vision"))
        image = {"name": "chart.png", "contentBase64": base64.b64encode(_PNG).decode(), "dedupeByHash": True}
        status, entry = self.request("files/upload", image)
        self.assertEqual(status, 201)
        engine = vision_ocr_identity(_MAIN, "vision")
        self.assertEqual(self.request("health")[1]["extraction"]["ocr"], engine)
        self.assertEqual(entry["extractionEngine"], engine)
        self.assertEqual(entry["extractionIssues"], [])
        path = entry["path"]
        self.assertEqual(extraction_issues(self.root, path, ocr_id=engine), [])
        self.assertEqual(self.request("files/read?path=" + path)[1]["extractionIssues"], [])
        self.assertEqual(self.request("ingest/sources")[1]["sources"][0]["extractionIssues"], [])
        self.assertEqual(self.request("ingest/impact?path=" + path)[1]["status"], "no_baseline")
        self.assertTrue(self.request("files/upload-batch", {"files": [image]})[1]["skipped"])
        self.request("llm/config", {"ocrModel": "second"})
        self.assertIn("STALE_EXTRACTION", self.request("ingest/sources")[1]["sources"][0]["extractionIssues"])
        refreshed = self.request("files/upload", image)[1]
        self.assertTrue(refreshed["reextracted"])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "another.png").write_bytes(_PNG)
            imported = self.request("files/import-folder", {"folderPath": str(Path(folder).resolve())})[1]
        self.assertEqual(imported["imported"][0]["extractionIssues"], [])
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertEqual(self.client.complete.call_args.args[0].model, "second")

    def test_project_ocr_no_writes_and_explicit_local_mode(self):
        self.studio(self.client, mode="project")
        self.client.complete = Mock(return_value=LLMResponse("text", "vision"))
        self.assertEqual(self.app.active_ocr_provider().ocr_image(self.path), ("text", []))
        with patch.dict(os.environ, {"STUDIO_OCR": "0"}), patch.object(local_ocr, "_settings", side_effect=OSError):
            self.request("llm/config", {"ocrMode": "tesseract"})
            self.assertEqual(self.app.active_ocr_provider().identity, "unavailable")
            self.request("llm/config", {"ocrMode": "off"})
            self.assertEqual(self.app.active_ocr_provider().identity, "off")
            os.environ["STUDIO_OCR"] = "1"
            self.assertEqual(self.app.active_ocr_provider().identity, "unavailable")
        self.assertFalse((self.root / "state").exists())

    def test_mail_export_and_sse_use_selected_engine_only_on_opt_in(self):
        self.studio(self.client)
        self.client.complete = Mock(return_value=LLMResponse("비용 합계", "vision"))
        service = Mock(fetch_errors=[])
        self.app._outlook_factory = lambda: nullcontext(service)
        for i, (route, enabled) in enumerate([("export", False), ("export", True), ("export/stream", True)]):
            service.iter_messages.return_value = iter([EmailMessage(
                str(i), "store", "inbox", "chart", body_text="보고",
                attachments=[AttachmentData("image.png", content_bytes=_PNG)],
            )])
            status, result = self.request("outlook/" + route, {"folder": "inbox", "minImageBytes": 0,
                                                                "enableOcr": enabled})
            self.assertEqual(status, 200)
            if isinstance(result, list):
                result = result[-1]
            self.assertEqual(result["exported"], 1, result)
            markdown = (self.root / result["exportedPaths"][0]).read_text(encoding="utf-8")
            self.assertEqual("비용 합계" in markdown, enabled)
            self.assertEqual(self.client.complete.call_count, int(enabled))
        self.assertEqual(self.client.complete.call_args.args[0].model, "vision")

    def test_review_hardening_temperature_retired_ocr_empty_model_and_inline_fence(self):
        # 1. Reasoning-effort requests omit temperature even for multimodal payloads,
        #    while non-reasoning models still send temperature=0.0.
        mm_msgs = [LLMMessage("user", [{"type": "text", "text": "ocr"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}])]
        reasoning_payload = json.loads(
            self.client._build_request(LLMRequest(mm_msgs, model="o3", temperature=0.0, reasoning_effort="low"), stream=False).data
        )
        self.assertEqual(reasoning_payload.get("reasoning_effort"), "low")
        self.assertNotIn("temperature", reasoning_payload)
        plain_payload = json.loads(
            self.client._build_request(LLMRequest(mm_msgs, model="gpt-4o-mini", temperature=0.0, reasoning_effort="off"), stream=False).data
        )
        self.assertEqual(plain_payload.get("temperature"), 0.0)

        # 2. Reconfiguring retires the cached separate OCR client's generation.
        self.client.configure(ocr_base_url=_OTHER, ocr_api_key="sep-key")
        retired = self.client.resolve_ocr_client()
        gen_before = retired._config_generation
        self.client.configure(ocr_base_url=_MAIN)
        self.assertGreater(retired._config_generation, gen_before)

        # 3. Inline closing fence without trailing newline is stripped cleanly.
        self.client.complete = Mock(return_value=LLMResponse("```markdown\n표 합계 100```", "vision"))
        self.assertEqual(vision_ocr_image(self.path, self.client, model="vision"), ("표 합계 100", []))

        # 4. Empty effective model in llm mode reports unconfigured without calling the model.
        empty_client = OpenAICompatibleClient(_MAIN, default_model="", ocr_mode="llm", ocr_model="")
        self.studio(empty_client)
        provider = self.app.active_ocr_provider()
        self.assertEqual(provider.identity, "unconfigured")
        self.assertEqual(provider.ocr_image(self.path), ("", ["NEEDS_OCR"]))
