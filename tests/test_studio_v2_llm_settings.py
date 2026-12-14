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


class LLMSettingsTest(unittest.TestCase):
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
                                  "defaultModel": "ocx", "defaultReasoningEffort": "high"})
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
                             ("/v1/chat/completions", effort, 2048))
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
