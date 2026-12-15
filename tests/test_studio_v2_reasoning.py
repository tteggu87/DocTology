"""Reasoning provider contracts tested against a loopback, ID-only inference server."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
from threading import Thread
import unittest

from studio.core.llm import LLMMessage, LLMRequest, OpenAICompatibleClient, discover_models
from studio.core.reasoning import reasoning_fields, reasoning_profile


class ReasoningTest(unittest.TestCase):
    def test_generic_manual_effort_is_independent_of_model_and_catalog(self):
        unavailable = {"supports_reasoning_effort": False}
        for model in ("internal-v1", "qwen3-8b", "deepseek-v4-pro"):
            with self.subTest(model=model):
                self.assertFalse(reasoning_profile(unavailable, model)["supportsReasoningEffort"])
                profile = reasoning_profile(unavailable, model, "effort")
                self.assertEqual(profile["reasoningEfforts"], ["low", "medium", "high", "max"])
                for level in profile["reasoningEfforts"]:
                    self.assertEqual(reasoning_fields(model, "effort:" + level), {"reasoning_effort": level})
                self.assertEqual(reasoning_fields(model, "", "effort"), {})

    def test_composer_offers_overrides_without_claiming_catalog_support(self):
        script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
const src = fs.readFileSync("studio/web/app.js", "utf8");
class Option {
  constructor(text, value) { Object.assign(this, {text, value}); }
}
class Control {
  children = [];
  replaceChildren(...items) { this.children = items; }
  append(option) { this.children.push(option); }
  add(option) { this.append(option); }
  get values() { return this.children.flatMap(node => node.values || [node.value]); }
}
const composer = new Control();
const draft = new Control();
const state = {legacyServer: false};
const profile = JSON.parse(process.argv[2]);
const render = Function("state", "$", "document", "Option", "apiPost",
  src.slice(src.indexOf("const reasoningHints ="), src.indexOf("function renderComposerModel(")) +
  "\nreturn renderReasoning;")(state, () => composer, {createElement: () => new Control()}, Option,
    async (_url, payload) => ({ok:true, body:payload.reasoningFormat === "effort" ? profile : {reasoningEfforts:[]}}));
const manual = profile.reasoningEfforts.map(x => "effort:" + x);
const unsupported = {supportsReasoningEffort:false, reasoningEfforts:[]};
for (const model of [undefined, unsupported]) {
  await render(composer, model, "alias", "auto", "", () => {});
  assert.equal(composer.disabled, false);
  assert.equal(composer.value, "");
  assert.deepEqual(composer.values, ["", ...manual]);
}
await render(composer, {reasoningFormat:"qwen", reasoningEfforts:["off", "low"]},
             "Qwen3", "auto", "effort:max", () => {});
assert.equal(composer.value, "effort:max");
assert.ok(composer.values.includes("qwen:low"));
await render(composer, {reasoningEfforts:["low", "high"]}, "alias", "auto", "effort:high", () => {});
assert.equal(composer.value, "effort:high");
assert.ok(composer.values.includes("effort:high"));
await render(draft, unsupported, "alias", "auto", "", () => {});
assert.equal(draft.disabled, true);
await render(draft, unsupported, "alias", "effort", "effort:max", () => {});
assert.equal(draft.value, "effort:max");
assert.deepEqual(draft.values, ["", ...manual]);
state.legacyServer = true;
await render(composer, unsupported, "alias", "auto", "", () => {});
assert.equal(composer.disabled, true);
"""
        profile = reasoning_profile({}, "alias", "effort")
        subprocess.run(["node", "--input-type=module", "-", json.dumps(profile)], check=True,
                       input=script, text=True, cwd=Path(__file__).resolve().parents[1], timeout=10)

    def test_id_inference_is_conservative(self):
        for model, expected in [
            ("internal/DeepSeek-V4.1-Flash-Q4", ["off", "low", "high", "max"]),
            ("deepseek-flash", ["off", "low", "high", "max"]),
            ("DeepSeek_V3.2-Exp", ["off", "on"]),
            ("company/Qwen3.5-27B-AWQ", ["off", "on", "low", "medium", "high"]),
            ("qwen3:8b", ["off", "on", "low", "medium", "high"]),
            ("qwen-plus", ["off", "on", "low", "medium", "high"]),
            ("qwen-flash", ["off", "on", "low", "medium", "high"]),
            ("qwen3.8-max", ["none", "low", "medium", "xhigh"]),
            ("qwen4-max", ["none", "low", "high", "xhigh"]),
            ("deepseek-r1", []), ("deepseek-chat", []), ("deepseek-reasoner", []),
            ("DeepSeek-R1-Distill-Qwen3-32B", []), ("Qwen3-30B-A3B-Instruct-2507", []),
            ("Qwen3-Embedding-8B", []), ("Qwen3-VL-8B-Thinking", []), ("Qwen2.5", []),
            ("myqwen3", []), ("custom", []),
        ]:
            with self.subTest(model=model):
                profile = reasoning_profile({}, model)
                self.assertEqual(profile["reasoningEfforts"], expected)
                self.assertEqual(profile["supportsReasoningEffort"], bool(expected))
                for level in expected:
                    self.assertTrue(reasoning_fields(model, level))

    def test_provider_overrides_id_and_default(self):
        self.assertEqual(reasoning_profile({}, "o3"), {
            "supportsReasoningEffort": True, "reasoningEfforts": ["low", "medium", "high"],
            "defaultReasoningEffort": "",
        })
        deepseek = {"effort": {"supported_levels": ["low", "high"], "default_level": "high"}}
        profile = reasoning_profile(deepseek, "deepseek-v4-pro")
        self.assertEqual(profile["reasoningFormat"], "deepseek")
        self.assertEqual(profile["reasoningEfforts"], ["off", "low", "high"])
        self.assertEqual(profile["defaultReasoningEffort"], "high")
        gateway = {"capabilities": {"supported_reasoning_efforts": [
            {"value": " LOW ", "default": True}, "low", "xhigh", "qwen:on", None,
        ]}}
        profile = reasoning_profile(gateway, "qwen3.5")
        self.assertEqual(profile["reasoningFormat"], "effort")
        self.assertEqual(profile["reasoningEfforts"], ["low", "xhigh"])
        self.assertEqual(profile["defaultReasoningEffort"], "low")
        explicit = reasoning_profile({"supports_reasoning_effort": True}, "qwen3-8b")
        self.assertEqual(explicit["reasoningFormat"], "effort")
        self.assertEqual(explicit["reasoningEfforts"], ["low", "medium", "high"])
        for item in ({"supports_reasoning_effort": False}, {"capabilities": {"supports_reasoning": False}}):
            with self.subTest(item=item):
                self.assertEqual(reasoning_profile(item, "qwen3")["reasoningEfforts"], [])
                self.assertTrue(reasoning_profile(item, "qwen3", "vllm")["supportsReasoningEffort"])

    def test_provider_specific_controls_are_mutually_exclusive(self):
        for level, budget in [("low", 1024), ("medium", 4096), ("high", 8192)]:
            self.assertEqual(reasoning_fields("alias", "qwen:" + level),
                             {"enable_thinking": True, "thinking_budget": budget})
        self.assertEqual(reasoning_fields("Qwen3", "off"), {"enable_thinking": False})
        self.assertEqual(reasoning_fields("Qwen3", "on"), {"enable_thinking": True})
        self.assertEqual(reasoning_fields("Qwen3", "vllm:on"), {"chat_template_kwargs": {"enable_thinking": True}})
        self.assertEqual(reasoning_fields("Qwen3.8-max", "xhigh"), {"reasoning_effort": "xhigh"})
        self.assertEqual(reasoning_fields("DeepSeek-V3.2", "on"), {"thinking": {"type": "enabled"}})
        self.assertEqual(reasoning_fields("DeepSeek-V4-Pro", "off"), {"thinking": {"type": "disabled"}})
        self.assertEqual(reasoning_fields("DeepSeek-V4-Pro", "medium"),
                         {"thinking": {"type": "enabled"}, "reasoning_effort": "high"})
        self.assertEqual(reasoning_fields("DeepSeek-V4-Pro", "effort:medium"), {"reasoning_effort": "medium"})
        self.assertEqual(reasoning_fields("Qwen3", "qwen:low", "off"), {})
        for invalid in ("vllm:high", "thinking:low", "unsupported:low", "qwen:", "qwen:high:max", "qwen:max"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reasoning_fields("alias", invalid)

    def test_format_config_is_model_scoped_and_empty_reverts_to_server_defaults(self):
        client = OpenAICompatibleClient("http://localhost/v1", default_model="company-1",
                                        default_reasoning_effort="medium", reasoning_format="qwen")
        self.assertEqual(client.private_config()["reasoningFormat"], "qwen")
        self.assertEqual(client.public_config()["reasoningFormat"], "qwen")
        with self.assertRaises(ValueError):
            client.configure(default_model="other", reasoning_format="unknown")
        self.assertEqual(client.private_config()["defaultModel"], "company-1")

        def payload(**options):
            req = client._build_request(LLMRequest(messages=[], **options), stream=False)
            return json.loads(req.data)

        self.assertEqual(payload()["thinking_budget"], 4096)
        self.assertEqual(payload(model="other", reasoning_effort="low")["reasoning_effort"], "low")
        for body in (payload(reasoning_effort=""), payload(model="other")):
            self.assertEqual(set(body), {"messages", "model", "temperature", "max_tokens", "stream"})
        client.configure(reasoning_format="auto")
        self.assertNotIn("reasoningFormat", client.private_config())
        self.assertEqual(payload()["reasoning_effort"], "medium")

    def test_catalog_and_actual_http_payloads(self):
        sent = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data":[{"id":"qwen3.5"},{"id":"deepseek-flash"},'
                                 b'{"id":"qwen3-8b","reasoning_efforts":["low","high"]}]}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sent.append(body)
                if body["model"] == "reject":
                    self.send_error(422, "private upstream detail")
                    return
                self.send_response(200)
                self.end_headers()
                if body["stream"]:
                    self.wfile.write(b'data: {"choices":[{"delta":{"reasoning_content":"private"}}]}\n\n'
                                     b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
                else:
                    self.wfile.write(b'{"choices":[{"message":{"content":"ok","reasoning_content":"private"}}]}')

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/v1"
                client = OpenAICompatibleClient(url)
                models = discover_models(url)
                self.assertEqual([m["reasoningFormat"] for m in models], ["qwen", "deepseek", "effort"])
                for model, expected in zip(models, [
                    {"enable_thinking": True, "thinking_budget": 8192},
                    {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                    {"reasoning_effort": "high"},
                ], strict=True):
                    request = LLMRequest([LLMMessage("user", "hello")], model=model["id"],
                                         reasoning_effort=model["reasoningFormat"] + ":high")
                    self.assertEqual(client.complete(request).content, "ok")
                    self.assertEqual(list(client.stream(request)), ["ok"])
                    for stream, body in zip((False, True), sent[-2:], strict=True):
                        self.assertEqual(body, {"model": model["id"], "messages": [{"role": "user", "content": "hello"}],
                                                "max_tokens": 16384, "stream": stream, **expected})
                for send in (client.complete, lambda req: list(client.stream(req))):
                    before = len(sent)
                    with self.assertRaisesRegex(RuntimeError, "422.*추론") as error:
                        send(LLMRequest([], model="reject", reasoning_effort="vllm:on"))
                    self.assertNotIn("private upstream detail", str(error.exception))
                    self.assertEqual(len(sent), before + 1)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
