"""Exercise Studio settings, discovery and graph requests against a local provider."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from studio.__main__ import main
from studio.api.server import StudioServerApp, create_server
from studio.core.llm import (
    CallableLLMClient, LLMMessage, LLMRequest, OpenAICompatibleClient, discover_models, load_llm_config, save_llm_config,
)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization"), self.headers["Accept"]))
        self.send_response(self.server.model_status)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.catalog).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("Authorization"), body))
        self.send_response(200)
        self.end_headers()
        if body["stream"]:
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"answer"}}]}\n\ndata: [DONE]\n\n')
        else:
            if "wiki repair worker" in body["messages"][0]["content"]:
                content = {"files": {"wiki/source.md": "# Repaired\n"}}
            else:
                content = {"action": "project", "target_path": "wiki/source.md",
                           "markdown": "# Source\n[Missing](missing.md)"}
            self.wfile.write(json.dumps({"choices": [{"message": {"content": json.dumps(content)}}]}).encode())


class StudioHTTPTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def start_server(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def provider(self):
        self.remote = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.remote.requests = []
        self.remote.catalog = {"data": []}
        self.remote.model_status = 200
        self.start_server(self.remote)
        return f"http://127.0.0.1:{self.remote.server_port}/v1"

    def studio(self, llm=None, *, mode="wiki"):
        self.app = StudioServerApp(workspace_root=self.root, mode=mode, llm=llm or CallableLLMClient(lambda req: "ok"))
        self.addCleanup(self.app.close)
        server = create_server(self.app)
        self.port = server.server_port
        self.start_server(server)

    def request(self, route, body=None, *, token=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET" if body is None else "POST", "/api/v2/" + route,
                         body=None if body is None else json.dumps(body),
                         headers={"X-Studio-Token": self.app.token if token is None else token})
            resp = conn.getresponse()
            data = resp.read().decode()
            if resp.getheader("Content-Type", "").startswith("text/event-stream"):
                return resp.status, [json.loads(line[6:]) for line in data.splitlines() if line.startswith("data: ")]
            return resp.status, json.loads(data)
        finally:
            conn.close()


class LLMSettingsTest(StudioHTTPTestCase):
    def test_typed_profiles_and_gateway_aliases_use_local_policy(self):
        url = self.provider()
        self.studio(OpenAICompatibleClient(url, default_model="corp-private"))
        (self.root / "wiki").mkdir()
        (self.root / "raw").mkdir()
        (self.root / "raw/note.md").write_text("# Heading\nOne source.\n", encoding="utf-8")
        query = {"model": "Qwen/Qwen3-8B"}
        self.assertEqual(self.request("llm/reasoning", query, token="invalid")[0], 403)
        self.assertEqual(self.request("llm/reasoning", query)[1]["reasoningFormat"], "qwen")
        self.assertEqual(self.request("llm/reasoning", {**query, "reasoningFormat": "wrong"})[0], 400)
        self.assertFalse(self.remote.requests)
        for mode, level, fields in (
            ("effort", "max", {"reasoning_effort": "max"}),
            ("qwen", "medium", {"enable_thinking": True, "thinking_budget": 4096}),
            ("vllm", "off", {"chat_template_kwargs": {"enable_thinking": False}}),
            ("deepseek", "max", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
        ):
            with self.subTest(mode=mode):
                settings = {"reasoningFormat": mode, "defaultReasoningEffort": f"{mode}:{level}"}
                code, config = self.request("llm/config", settings)
                self.assertEqual((code, config["reasoningFormat"]), (200, mode))
                self.assertEqual(load_llm_config(self.root)["reasoningFormat"], mode)
                self.assertEqual(self.request("chat/stream", {"query": "summary"})[0], 200)
                sent = self.remote.requests[-1][2]
                self.assertEqual({key: sent[key] for key in fields}, fields)
                if mode == "effort":
                    self.assertEqual(load_llm_config(self.root)["defaultReasoningEffort"], "effort:max")
                    override = {"reasoningEffort": "effort:max", "model": "qwen3-32b"}
                    _, run = self.request("ingest/start", {
                        **override, "sourcePaths": ["raw/note.md"], "requireReview": True,
                    })
                    self.assertEqual(run["status"], "interrupted")
                    self.assertEqual(run["reasoning_effort"], "effort:max")
                    payload = self.remote.requests[-1][2]
                    self.assertEqual(payload["reasoning_effort"], "max")
                    self.assertNotIn("thinking_budget", payload)
                    self.assertNotIn("enable_thinking", payload)
        self.assertEqual(self.request("llm/config", {"reasoningFormat": "invalid"})[0], 400)
        self.assertEqual(self.request("llm/config")[1]["reasoningFormat"], "deepseek")
        config = self.request("llm/config", {"defaultModel": "other"})[1]
        self.assertNotIn("reasoningFormat", config)
        self.assertEqual(config["defaultReasoningEffort"], "")

    def test_project_settings_are_session_only_even_for_older_clients(self):
        self.studio(OpenAICompatibleClient("http://localhost/v1"), mode="project")
        status, config = self.request("llm/config", {"defaultModel": "temporary", "apiKey": "sample"})
        self.assertEqual((status, config["source"]), (200, "runtime"))
        self.assertEqual(self.request("llm/config", {"persist": True, "defaultModel": "bad"})[0], 403)
        self.assertEqual(self.request("llm/config")[1], config)
        status, config = self.request("llm/config", {"persist": False, "clearApiKey": True})
        self.assertEqual((status, config["hasApiKey"]), (200, False))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_http_settings_preserve_clear_and_mask_keys(self):
        url = self.provider()
        self.studio()
        self.assertEqual(self.request("llm/config")[1]["source"], "stub")
        key = "sk-test-private-1234"
        body = {"baseUrl": url, "apiKey": key, "defaultModel": "ocx", "defaultReasoningEffort": "HIGH"}
        self.assertEqual(self.request("llm/config", body, token="")[0], 403)
        self.assertIsNone(load_llm_config(self.root))
        status, config = self.request("llm/config", body)
        self.assertEqual(status, 200)
        self.assertEqual(config, {"source": "saved", "provider": "openai_compatible", "baseUrl": url,
                                  "configured": True, "apiKeyPreview": "sk-••••1234", "hasApiKey": True,
                                  "defaultModel": "ocx", "defaultReasoningEffort": "high",
                                  "ocrMode": "off", "ocrBaseUrl": "", "ocrModel": "", "ocrEffectiveBaseUrl": url,
                                  "ocrEffectiveModel": "", "ocrHasApiKey": False, "ocrApiKeyPreview": "",
                                  "ocrUsingMainKey": False, "ocrReuseMainKey": False, "ocrConfigured": False})
        self.assertEqual(self.request("llm/config")[1], config)
        client = self.app.llm
        updated = self.request("llm/config", {"defaultModel": "second", "apiKey": ""})[1]
        self.assertIs(self.app.llm, client)
        self.assertEqual(updated["apiKeyPreview"], config["apiKeyPreview"])
        self.assertEqual(load_llm_config(self.root)["apiKey"], key)
        self.assertEqual(load_llm_config(self.root)["defaultModel"], "second")
        status, health = self.request("health")
        self.assertEqual((status, health["llm"]["hasApiKey"], health["llm"]["defaultReasoningEffort"]),
                         (200, True, "high"))
        self.assertNotIn(key, str((config, updated, health)))
        status, runtime = self.request("llm/config", {"apiKey": "abc", "persist": False})
        self.assertEqual((status, runtime["source"], runtime["apiKeyPreview"]), (200, "runtime", "••••"))
        self.assertEqual(load_llm_config(self.root)["apiKey"], key)
        for bad in ({"baseUrl": "file:///tmp"}, {"clearApiKey": "false"}, {"apiKey": ["bad"]}):
            self.assertEqual(self.request("llm/config", bad)[0], 400)
        self.assertEqual(self.request("llm/config")[1], runtime)
        cleared = self.request("llm/config", {"clearApiKey": True})[1]
        self.assertFalse(cleared["hasApiKey"])
        self.assertEqual(load_llm_config(self.root)["apiKey"], "")

    def test_discovery_http_formats_authentication_and_errors(self):
        url = self.provider()
        self.studio(OpenAICompatibleClient(url + "/chat/completions/", api_key="local-secret"))
        levels = ["low", "medium", "high", "xhigh", "max", "ultra"]
        self.remote.catalog = {"data": [
            {"id": "ocx", "owned_by": "local", "context_length": 8000,
             "reasoning_efforts": [{"value": level, "default": level == "xhigh"} for level in levels]},
            {"id": "caps", "capabilities": {"reasoning_effort": ["minimal", "high"]}},
            {"id": "o3"}, {"id": "custom", "capabilities": {"supports_reasoning": True}},
            {"id": "plain"}, {}, None,
        ]}
        self.assertEqual(self.request("llm/models", {}, token="bad")[0], 403)
        self.assertEqual(self.remote.requests, [])
        status, response = self.request("llm/models")
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(response["models"][0], {"id": "ocx", "ownedBy": "local", "contextLength": 8000,
                         "supportsReasoningEffort": True, "reasoningEfforts": levels, "defaultReasoningEffort": "xhigh"})
        self.assertEqual([m["reasoningEfforts"] for m in response["models"][1:]],
                         [["minimal", "high"], levels[:3], levels[:3], []])
        self.assertEqual(self.remote.requests[-1], ("/v1/models", "Bearer local-secret", "application/json"))
        self.remote.catalog = {"models": [{"name": "ollama-model"}]}
        for body, auth in (({"baseUrl": url, "apiKey": ""}, "Bearer local-secret"),
                           ({"apiKey": "override"}, "Bearer override"), ({"clearApiKey": True}, None)):
            status, response = self.request("llm/models", body)
            self.assertEqual((status, response["models"][0]["id"]), (200, "ollama-model"))
            self.assertEqual(self.remote.requests[-1][1], auth)
        self.remote.model_status = 401
        status, result = self.request("llm/models")
        self.assertEqual((status, result["ok"]), (502, False))
        self.assertNotIn("local-secret", str(result))
        self.assertEqual(self.request("llm/models", {"baseUrl": "https://invalid:port"})[0], 400)
        self.remote.model_status = 200
        self.remote.catalog = {}
        with self.assertRaises(RuntimeError):
            discover_models(url)

    def test_concurrent_partial_edits_and_failed_save(self):
        client = OpenAICompatibleClient("http://localhost/v1", api_key="first-key", default_model="first")
        self.studio(client)
        edits = [{"defaultModel": "second"}, {"apiKey": "second-key"}, {"defaultReasoningEffort": "high"}]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda body: self.request("llm/config", body), edits))
        self.assertTrue(all(status == 200 for status, _ in results))
        expected = {"baseUrl": "http://localhost/v1", "apiKey": "second-key",
                    "defaultModel": "second", "defaultReasoningEffort": "high"}
        self.assertEqual(load_llm_config(self.root), expected)
        self.assertEqual(client.private_config(), expected)
        with patch("studio.core.llm.os.replace", side_effect=OSError("private filesystem error")):
            self.assertEqual(self.request("llm/config", {"defaultModel": "failed"})[0], 500)
        self.assertEqual(client.private_config(), expected)
        self.assertEqual(load_llm_config(self.root), expected)

    def test_chat_and_ingest_forward_effort_including_resumed_repairs(self):
        url = self.provider()
        client = OpenAICompatibleClient(url, default_model="reasoner", default_reasoning_effort="medium")
        self.studio(client)
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        (self.root / "raw/note.md").write_text("# Heading\nOne source.\n", encoding="utf-8")
        for body, effort in (({"query": "summary"}, "medium"), ({"query": "summary", "reasoningEffort": "HIGH"}, "high")):
            status, events = self.request("chat/stream", body)
            self.assertEqual((status, events[-1]["status"]), (200, "completed"))
            path, _, payload = self.remote.requests[-1]
            self.assertEqual((path, payload["reasoning_effort"], payload["max_tokens"]),
                             ("/v1/chat/completions", effort, 16384))
            self.assertNotIn("temperature", payload)
        for route, override in (("ingest/start", {}), ("ingest/start/stream", {"reasoningEffort": "low"})):
            status, state = self.request(route, {"sourcePaths": ["raw/note.md"], "requireReview": True,
                                                 "reasoningEffort": "max"})
            if isinstance(state, list):
                state = state[-1]
            self.assertEqual(state["status"], "interrupted")
            self.assertEqual(self.remote.requests[-1][2]["reasoning_effort"], "max")
            status, finished = self.request("ingest/resume", {"runId": state["run_id"], "decision": "approve", **override})
            self.assertEqual((status, finished["status"]), (200, "certified"))
            expected = override.get("reasoningEffort", "max")
            self.assertEqual(finished["reasoning_effort"], expected)
            self.assertEqual(self.remote.requests[-1][2]["reasoning_effort"], expected)
            self.assertIn("wiki repair worker", self.remote.requests[-1][2]["messages"][0]["content"])
        client.configure(default_reasoning_effort="")
        client.complete(LLMRequest(messages=[LLMMessage("user", "hi")], temperature=0.4))
        self.assertNotIn("reasoning_effort", self.remote.requests[-1][2])
        self.assertEqual(self.remote.requests[-1][2]["temperature"], 0.4)

    def test_empty_effort_disables_provider_default_through_chat_ingest_and_resume(self):
        self.studio(OpenAICompatibleClient(self.provider(), default_model="reasoner", default_reasoning_effort="high"))
        (self.root / "raw").mkdir()
        (self.root / "wiki").mkdir()
        (self.root / "raw/note.md").write_text("# Note\nSource.\n", encoding="utf-8")
        alternate = {"model": "plain", "reasoningEffort": ""}
        status, events = self.request("chat/stream", {"query": "summary", **alternate})
        self.assertEqual((status, events[-1]["status"]), (200, "completed"))
        payload = self.remote.requests[-1][2]
        self.assertEqual(payload["model"], "plain")
        self.assertNotIn("reasoning_effort", payload)

        source = {"sourcePaths": ["raw/note.md"], "requireReview": True}
        for route, start, resume in (("ingest/start", alternate, {}),
                                     ("ingest/start/stream", {}, alternate)):
            with self.subTest(route=route):
                status, state = self.request(route, {**source, **start})
                if isinstance(state, list):
                    state = state[-1]
                self.assertEqual(state["status"], "interrupted")
                draft = self.remote.requests[-1][2]
                self.assertEqual(state["reasoning_effort"], start.get("reasoningEffort"))
                if start:
                    self.assertEqual(draft["model"], "plain")
                    self.assertNotIn("reasoning_effort", draft)
                else:
                    self.assertEqual(draft["reasoning_effort"], "high")
                status, state = self.request("ingest/resume", {"runId": state["run_id"], "decision": "approve", **resume})
                self.assertEqual((status, state["status"], state["reasoning_effort"]), (200, "certified", ""))
                repair = self.remote.requests[-1][2]
                self.assertIn("wiki repair worker", repair["messages"][0]["content"])
                self.assertEqual(repair["model"], "plain")
                self.assertNotIn("reasoning_effort", repair)

    def test_file_permissions_atomic_failure_and_symlinks(self):
        config = {"apiKey": "secret"}
        path = save_llm_config(self.root, config)
        self.assertEqual(path, self.root / "state/studio_llm_config.json")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with patch("studio.core.llm.os.replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            save_llm_config(self.root, {"apiKey": "replacement"})
        self.assertEqual(load_llm_config(self.root), config)
        self.assertEqual(list(path.parent.iterdir()), [path])
        original = self.root / "original.json"
        path.rename(original)
        path.symlink_to(original)
        for action in (lambda: load_llm_config(self.root), lambda: save_llm_config(self.root, {})):
            with self.assertRaises((ValueError, OSError)):
                action()
        path.unlink()
        path.parent.rename(self.root / "real-state")
        path.parent.symlink_to(self.root / "real-state", target_is_directory=True)
        for action in (lambda: load_llm_config(self.root), lambda: save_llm_config(self.root, {})):
            with self.assertRaises((ValueError, OSError)):
                action()
        self.assertEqual(json.loads(original.read_text()), config)
        self.assertEqual(list((self.root / "real-state").iterdir()), [])

    def test_launcher_precedence_and_explicit_empty_effort(self):
        def launch(*args):
            with patch("studio.__main__.create_server") as create, redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root", str(self.root), *args]), 0)
                app = create.call_args.args[0]
                return app.llm.private_config(), app.llm_config()["source"]

        env = {"OPENAI_BASE_URL": "http://env/v1", "OPENAI_API_KEY": "env-key",
               "STUDIO_MODEL": "env", "STUDIO_REASONING_EFFORT": "low"}
        with patch.dict(os.environ, {}, clear=True):
            defaults, _ = launch()
        self.assertEqual(defaults, {"baseUrl": "https://api.openai.com/v1", "apiKey": "",
                                     "defaultModel": "gpt-4o-mini", "defaultReasoningEffort": ""})
        with patch.dict(os.environ, env):
            settings, source = launch()
            self.assertEqual((settings, source), ({"baseUrl": "http://env/v1", "apiKey": "env-key",
                            "defaultModel": "env", "defaultReasoningEffort": "low"}, "runtime"))
            saved = {"baseUrl": "http://saved/v1", "apiKey": "", "defaultModel": "saved",
                     "defaultReasoningEffort": "high"}
            save_llm_config(self.root, saved)
            self.assertEqual(launch(), (saved, "saved"))
            saved.update(reasoningFormat="qwen", defaultReasoningEffort="qwen:high")
            save_llm_config(self.root, saved)
            self.assertEqual(launch(), (saved, "saved"))
            alternate, _ = launch("--model", "new")
            self.assertNotIn("reasoningFormat", alternate)
            self.assertEqual(alternate["defaultReasoningEffort"], "")
            settings, source = launch("--base-url", "http://cli/v1", "--model", "cli", "--reasoning-effort", "")
            self.assertEqual((settings, source), ({"baseUrl": "http://cli/v1", "defaultModel": "cli",
                            "defaultReasoningEffort": "", "apiKey": ""}, "runtime"))

    def test_429_and_503_retry_after_shared_cooldown_and_fail_fast_400(self):
        from email.message import Message
        from urllib.error import HTTPError
        from studio.core import llm as llm_mod

        self.assertEqual(llm_mod._parse_retry_after({"Retry-After": "4"}), 4.0)
        self.assertEqual(llm_mod._parse_retry_after({"x-ratelimit-reset-requests": "500ms"}), 0.5)
        self.assertEqual(llm_mod._parse_retry_after({"x-ratelimit-reset-tokens": "1m5s"}), 65.0)

        def make_http_error(code: int, headers_dict: dict[str, str] | None = None) -> HTTPError:
            hdrs = Message()
            for k, v in (headers_dict or {}).items():
                hdrs[k] = v
            return HTTPError("https://corp.llm/v1/chat/completions", code, "err", hdrs, io.BytesIO(b"secret"))

        class FakeResp:
            def __init__(self, text: str) -> None:
                self._payload = json.dumps({
                    "choices": [{"message": {"content": text}}],
                    "usage": {"total_tokens": 320},
                }).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self) -> bytes:
                return self._payload

        client = OpenAICompatibleClient(
            "http://127.0.0.1:9999/v1",
            default_model="corp-model",
            max_rpm=0,
            max_tpm=0,
            max_retries_429=3,
            max_retries_transient=2,
        )
        req = LLMRequest(messages=[LLMMessage(role="user", content="hello")])

        # 1. Two 429s + one 503 then success -> retries succeed, adaptive spacing activates, shared cooldown updated
        outcomes = [
            make_http_error(429, {"Retry-After": "1.5"}),
            make_http_error(429, {"x-ratelimit-reset-requests": "2s"}),
            make_http_error(503),
            FakeResp("recovered"),
        ]
        slept: list[float] = []

        def fake_urlopen(_req, timeout=60.0):
            nxt = outcomes.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        fake_now = [2000.0]

        def fake_sleep(seconds: float, _cancel=None, **_kw) -> None:
            slept.append(seconds)
            fake_now[0] += seconds

        with (
            patch.object(llm_mod.time, "monotonic", side_effect=lambda: fake_now[0]),
            patch.object(llm_mod, "urlopen", side_effect=fake_urlopen),
            patch.object(llm_mod, "_sleep_cancellable", side_effect=fake_sleep),
        ):
            resp = client.complete(req)
        self.assertEqual(resp.content, "recovered")
        self.assertEqual(len(outcomes), 0)
        self.assertGreaterEqual(len(slept), 3)
        self.assertGreater(client._limiter._adaptive_interval, 0.0)
        self.assertGreater(client._limiter._cooldown_until, 0.0)

        # 2. HTTP 400 fails immediately without retrying
        calls_400 = 0

        def fail_400(_req, timeout=60.0):
            nonlocal calls_400
            calls_400 += 1
            raise make_http_error(400)

        client._limiter.reset()
        with (
            patch.object(llm_mod, "urlopen", side_effect=fail_400),
            patch.object(llm_mod, "_sleep_cancellable"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                client.complete(req)
        self.assertEqual(calls_400, 1)
        self.assertIn("LLM HTTP error: status 400", str(ctx.exception))

        # 3. Exhausted 429 includes status 429 and Korean rate-limit guidance
        def always_429(_req, timeout=60.0):
            raise make_http_error(429, {"Retry-After": "1"})

        client._limiter.reset()
        with (
            patch.object(llm_mod.time, "monotonic", side_effect=lambda: fake_now[0]),
            patch.object(llm_mod, "urlopen", side_effect=always_429),
            patch.object(llm_mod, "_sleep_cancellable", side_effect=fake_sleep),
        ):
            with self.assertRaises(RuntimeError) as ctx_429:
                client.complete(req)
        self.assertIn("LLM HTTP error: status 429", str(ctx_429.exception))
        self.assertIn("RPM/TPM", str(ctx_429.exception))

    def test_429_backoff_respects_cancel_check_immediately(self):
        from email.message import Message
        import time
        from urllib.error import HTTPError
        from studio.core import llm as llm_mod

        cancel_flag = threading.Event()
        client = OpenAICompatibleClient(
            "http://127.0.0.1:9999/v1",
            default_model="corp-model",
            max_rpm=0,
            max_tpm=0,
            max_retries_429=5,
        )

        def raise_long_429(_req, _timeout, _cancel_check):
            hdrs = Message()
            hdrs["Retry-After"] = "30"
            threading.Timer(0.05, cancel_flag.set).start()
            raise HTTPError("http://127.0.0.1:9999/v1/chat/completions", 429, "limit", hdrs, io.BytesIO(b""))

        req = LLMRequest(
            messages=[LLMMessage(role="user", content="hello")],
            cancel_check=cancel_flag.is_set,
        )
        t0 = time.monotonic()
        with patch.object(llm_mod, "_open_cancellable", side_effect=raise_long_429):
            with self.assertRaises(llm_mod.LLMCancelledError):
                client.complete(req)
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_remote_endpoint_defaults_to_45_rpm_and_450k_tpm_while_loopback_is_unthrottled(self):
        from studio.core import llm as llm_mod

        limiter = llm_mod._RateLimiter()
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(limiter._effective_limits("https://llm.corp.internal/v1/chat/completions"), (45.0, 450_000))
            self.assertEqual(limiter._effective_limits("http://127.0.0.1:11434/v1/chat/completions"), (0.0, 0))
            self.assertEqual(limiter._effective_limits("http://127.0.0.2:11434/v1/chat/completions"), (0.0, 0))
            self.assertEqual(limiter._effective_limits("http://localhost.:8000/v1/chat/completions"), (0.0, 0))
            self.assertEqual(limiter._effective_limits("http://[::1]:8000/v1/chat/completions"), (0.0, 0))
        with patch.dict(os.environ, {"STUDIO_LLM_MAX_RPM": "30", "STUDIO_LLM_MAX_TPM": "250000"}):
            self.assertEqual(limiter._effective_limits("http://127.0.0.1:11434/v1/chat/completions"), (30.0, 250_000))
        with patch.dict(os.environ, {"STUDIO_LLM_MAX_RPM": "inf", "STUDIO_LLM_MAX_TPM": "nan"}):
            self.assertEqual(limiter._effective_limits("https://llm.corp.internal/v1/chat/completions"), (45.0, 450_000))
        self.assertIsNone(llm_mod._parse_duration_seconds("inf"))
        self.assertIsNone(llm_mod._parse_duration_seconds("nan"))

    def test_permit_at_dispatch_cooldown_recheck_tpm_cancel_and_debounce(self):
        from studio.core import llm as llm_mod

        # 1. Virtual clock: 440k used, 50k cancelled request must NOT block a 1k request
        fake_now = [1000.0]

        def fake_mono() -> float:
            return fake_now[0]

        def fake_sleep(seconds: float, cancel_check=None, *, wake_cond=None, abort_check=None) -> None:
            if cancel_check is not None and cancel_check():
                raise llm_mod.LLMCancelledError("cancelled")
            if abort_check is not None and abort_check():
                raise RuntimeError("aborted")
            fake_now[0] += seconds

        limiter = llm_mod._RateLimiter(max_rpm=45.0, max_tpm=450_000)
        with (
            patch.object(llm_mod.time, "monotonic", side_effect=fake_mono),
            patch.object(llm_mod, "_sleep_cancellable", side_effect=fake_sleep),
        ):
            r1 = limiter.acquire("https://corp.llm/v1", 440_000)
            self.assertEqual(r1, 1)
            fake_now[0] += 2.0
            # Cancel the 50k request when it hits sleep
            called_sleep = [False]

            def cancel_on_sleep(seconds, cancel_check=None, **_kw):
                called_sleep[0] = True
                raise llm_mod.LLMCancelledError("cancelled")

            with patch.object(llm_mod, "_sleep_cancellable", side_effect=cancel_on_sleep):
                with self.assertRaises(llm_mod.LLMCancelledError):
                    limiter.acquire("https://corp.llm/v1", 50_000)
            self.assertTrue(called_sleep[0])
            t_before = fake_now[0]
            # 1k request fits within remaining 10k TPM -> dispatched immediately with 0 extra wait!
            limiter.acquire("https://corp.llm/v1", 1_000)
            self.assertEqual(fake_now[0], t_before)

            # 2. Debounced adaptive slowdown: 3 simultaneous 429s only tighten once
            limiter.record_rate_limit("https://corp.llm/v1", 0, 10.0)
            first_interval = limiter._adaptive_interval
            limiter.record_rate_limit("https://corp.llm/v1", 0, 10.0)
            limiter.record_rate_limit("https://corp.llm/v1", 0, 10.0)
            self.assertEqual(limiter._adaptive_interval, first_interval)

            # 3. Waiting thread re-checks cooldown before dispatching
            cooldown_end = limiter._cooldown_until
            limiter.acquire("https://corp.llm/v1", 1_000)
            self.assertGreaterEqual(fake_now[0], cooldown_end)

    def test_large_retry_after_final_429_cooldown_config_swap_and_stream_usage(self):
        from email.message import Message
        from urllib.error import HTTPError
        from studio.core import llm as llm_mod

        # 1. Full max_tokens estimation (no 2048 truncation)
        big_req = LLMRequest(messages=[LLMMessage(role="user", content="x" * 400)], max_tokens=12_000)
        self.assertGreaterEqual(llm_mod._estimate_request_tokens(big_req), 12_200)

        # 2. Retry-After > 65s fails fast without early retry, yet records shared cooldown
        client = OpenAICompatibleClient("http://127.0.0.1:9999/v1", default_model="m", max_rpm=0, max_tpm=0, max_retries_429=5)
        calls = 0

        def long_retry_429(_req, timeout=60.0):
            nonlocal calls
            calls += 1
            hdrs = Message()
            hdrs["Retry-After"] = "120"
            raise HTTPError("http://127.0.0.1:9999/v1/chat/completions", 429, "limit", hdrs, io.BytesIO(b""))

        with patch.object(llm_mod, "urlopen", side_effect=long_retry_429), patch.object(llm_mod, "_sleep_cancellable"):
            with self.assertRaises(RuntimeError) as ctx:
                client.complete(LLMRequest(messages=[LLMMessage(role="user", content="hi")]))
        self.assertEqual(calls, 1)
        self.assertIn("status 429", str(ctx.exception))
        self.assertGreater(client._limiter._cooldown_until, 0.0)

        # 3. Changing base_url isolates new limiter and aborts stale retries
        client2 = OpenAICompatibleClient("http://127.0.0.1:9999/v1", default_model="m", max_rpm=0, max_tpm=0, max_retries_429=5)
        stale_calls = 0

        def swap_during_429(_req, timeout=60.0):
            nonlocal stale_calls
            stale_calls += 1
            client2.configure(base_url="http://127.0.0.1:9998/v1")
            raise HTTPError("http://127.0.0.1:9999/v1/chat/completions", 429, "limit", Message(), io.BytesIO(b""))

        with patch.object(llm_mod, "urlopen", side_effect=swap_during_429), patch.object(llm_mod, "_sleep_cancellable"):
            with self.assertRaises(RuntimeError):
                client2.complete(LLMRequest(messages=[LLMMessage(role="user", content="hi")]))
        self.assertEqual(stale_calls, 1)
        self.assertEqual(client2._limiter._cooldown_until, 0.0)

        # 4. ConnectionResetError is retried and stream() settles usage.total_tokens
        class FakeSSE:
            def __init__(self):
                self._lines = [
                    b'data: {"choices":[{"delta":{"content":"hello "}}]}\n',
                    b'data: {"choices":[{"delta":{"content":"world"}}],"usage":{"total_tokens":777}}\n',
                    b"data: [DONE]\n",
                ]

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter(self._lines)

        client3 = OpenAICompatibleClient("https://corp.llm/v1", default_model="m", max_rpm=45, max_tpm=450_000)
        attempts = 0

        def reset_then_stream(_req, timeout=60.0):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionResetError("reset by peer")
            return FakeSSE()

        fake_now = [3000.0]

        def advance_sleep(seconds: float, _cancel=None, **_kw) -> None:
            fake_now[0] += seconds

        with (
            patch.object(llm_mod.time, "monotonic", side_effect=lambda: fake_now[0]),
            patch.object(llm_mod, "urlopen", side_effect=reset_then_stream),
            patch.object(llm_mod, "_sleep_cancellable", side_effect=advance_sleep),
        ):
            out = "".join(client3.stream(LLMRequest(messages=[LLMMessage(role="user", content="hi")])))
        self.assertEqual(out, "hello world")
        self.assertEqual(attempts, 2)
        self.assertEqual(client3._limiter._window[-1][2], 777)

    def test_chat_graph_cancels_immediately_during_429_backoff(self):
        from email.message import Message
        import time
        from urllib.error import HTTPError
        from studio.core import llm as llm_mod
        from studio.core.retrieval import UnifiedRetrieval
        from studio.graphs.chat_graph import WikiChatGraph

        (self.root / "wiki").mkdir()
        (self.root / "wiki" / "note.md").write_text("# Note\n\nTargetKeyword details.\n", encoding="utf-8")
        client = OpenAICompatibleClient("http://127.0.0.1:9999/v1", default_model="m", max_rpm=0, max_tpm=0, max_retries_429=5)
        graph = WikiChatGraph(UnifiedRetrieval(self.root), client)
        cancel_ev = threading.Event()

        def long_429(_req, _timeout, _cancel_check):
            hdrs = Message()
            hdrs["Retry-After"] = "30"
            threading.Timer(0.05, cancel_ev.set).start()
            raise HTTPError("http://127.0.0.1:9999/v1/chat/completions", 429, "limit", hdrs, io.BytesIO(b""))

        t0 = time.monotonic()
        with patch.object(llm_mod, "_open_cancellable", side_effect=long_429):
            states = [
                st
                for _ev, st in graph.run_stream(
                    query="TargetKeyword", conversation_id="conv_cancel", cancel_event=cancel_ev
                )
            ]
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(states[-1].status, "cancelled")

    def test_stream_handles_content_blocks_non_sse_json_and_reasoning_empty_recovery(self):
        from studio.core import llm as llm_mod
        from studio.core.retrieval import UnifiedRetrieval
        from studio.graphs.chat_graph import WikiChatGraph

        # 1. List-typed delta.content blocks
        class ListBlockSSE:
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter([
                    b'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n',
                    b'data: {"choices":[{"delta":{"content":[{"type":"text","text":"Weekly "},{"type":"text","text":"summary"}]}}]}\n',
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ])

        client = OpenAICompatibleClient("http://127.0.0.1:9999/v1", default_model="m", max_rpm=0, max_tpm=0)
        with patch.object(llm_mod, "urlopen", return_value=ListBlockSSE()):
            text = "".join(client.stream(LLMRequest([LLMMessage("user", "hi")])))
        self.assertEqual(text, "Weekly summary")
        self.assertEqual(client.last_stream_meta(), {"finishReason": "stop", "sawReasoning": True})

        # 2. Non-SSE JSON fallback when gateway ignores stream=true
        class JsonResp:
            headers = {"Content-Type": "application/json; charset=utf-8"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": "Non-SSE answer"}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 120},
                }).encode("utf-8")

        with patch.object(llm_mod, "urlopen", return_value=JsonResp()):
            text2 = "".join(client.stream(LLMRequest([LLMMessage("user", "hi")])))
        self.assertEqual(text2, "Non-SSE answer")

        # 3. ChatGraph recovers automatically when stream exhausts max_tokens on reasoning_content only
        (self.root / "wiki").mkdir(exist_ok=True)
        (self.root / "wiki" / "weekly.md").write_text("# Weekly\n\nWeeklySummaryPoint alpha.\n", encoding="utf-8")
        graph = WikiChatGraph(UnifiedRetrieval(self.root), client)
        call_payloads: list[dict] = []

        class ReasoningOnlySSE:
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter([
                    b'data: {"choices":[{"delta":{"reasoning_content":"long internal reasoning..."}}]}\n',
                    b'data: {"choices":[{"delta":{"content":""},"finish_reason":"length"}]}\n',
                    b"data: [DONE]\n",
                ])

        class CompleteRecoveryResp:
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{"message": {"content": "주간 요약 결과입니다. [S1]"}}],
                    "usage": {"total_tokens": 450},
                }).encode("utf-8")

        def fake_urlopen(req, timeout=60.0):
            body = json.loads(req.data.decode("utf-8"))
            call_payloads.append(body)
            return ReasoningOnlySSE() if body.get("stream") else CompleteRecoveryResp()

        with patch.object(llm_mod, "urlopen", side_effect=fake_urlopen):
            events = list(graph.run_stream(query="WeeklySummaryPoint 요약", conversation_id="conv_rec", reasoning_effort="high"))
        final_state = events[-1][1]
        self.assertEqual(final_state.status, "completed")
        self.assertIn("주간 요약 결과입니다.", final_state.draft_answer)
        self.assertEqual(len(call_payloads), 2)
        self.assertTrue(call_payloads[0]["stream"])
        self.assertEqual(call_payloads[0]["max_tokens"], 16384)
        self.assertFalse(call_payloads[1]["stream"])
        self.assertEqual(call_payloads[1]["max_tokens"], 16384)
        self.assertNotIn("reasoning_effort", call_payloads[1])

    def test_thinking_blocks_excluded_snapshot_deduped_text_plain_json_and_complete_tpm_settle(self):
        from studio.core import llm as llm_mod

        # 1. thinking/reasoning blocks must NEVER leak into content, and trailing message snapshot must not duplicate
        class MixedBlockAndSnapshotSSE:
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter([
                    b'data: {"choices":[{"delta":{"content":[{"type":"thinking","text":"SECRET_THOUGHT"},{"type":"reasoning","text":"MORE_THOUGHT"},{"type":"text","text":"An"}]}}]}\n',
                    b'data: {"choices":[{"delta":{"content":"swer"}}]}\n',
                    b'data: {"choices":[{"delta":{},"message":{"content":"Answer"},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ])

        client = OpenAICompatibleClient("https://corp.llm/v1", default_model="m", max_rpm=45, max_tpm=450_000)
        with patch.object(llm_mod, "urlopen", return_value=MixedBlockAndSnapshotSSE()):
            out = "".join(client.stream(LLMRequest([LLMMessage("user", "hi")])))
        self.assertEqual(out, "Answer")
        self.assertTrue(client.last_stream_meta()["sawReasoning"])

        # 2. text/plain JSON non-SSE fallback
        class TextPlainJson:
            headers = {"Content-Type": "text/plain"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def __iter__(self):
                return iter([
                    b'{"choices":[{"message":{"content":[{"type":"thinking","text":"HIDDEN"},{"type":"text","text":"PlainJSON"}]}}]}\n'
                ])

        with patch.object(llm_mod, "urlopen", return_value=TextPlainJson()), patch.object(llm_mod, "_sleep_cancellable"):
            out2 = "".join(client.stream(LLMRequest([LLMMessage("user", "hi")])))
        self.assertEqual(out2, "PlainJSON")
        self.assertTrue(client.last_stream_meta()["sawReasoning"])

        # 3. complete() without usage settles TPM far below 16384 reservation
        class NoUsageResp:
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "short ok"}}]}).encode("utf-8")

        client2 = OpenAICompatibleClient("https://corp.llm/v1", default_model="m", max_rpm=45, max_tpm=450_000)
        with patch.object(llm_mod, "urlopen", return_value=NoUsageResp()):
            resp = client2.complete(LLMRequest([LLMMessage("user", "hi")]))
        self.assertEqual(resp.content, "short ok")
        self.assertLess(client2._limiter._window[-1][2], 1000)
