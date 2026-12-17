"""Studio chat uses certified Outlook provenance and never commits a failed empty turn."""

from io import BytesIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from studio.api.routes_graphs import handle_chat_stream
from studio.api.server import StudioServerApp
from studio.core.gates import file_digest
from studio.core.llm import CallableLLMClient, OpenAICompatibleClient
from studio.core.source_status import outlook_wiki_targets
from studio.graphs.chat_graph import WikiChatGraph


_LEGACY = "wiki/sources/legacy-weekly.md"
_OUTLOOK = "raw/outlook/inbox/weekly.md"
_GENERAL = "wiki/concepts/general.md"
_QUERY = "WeeklyKeyword 요약"


def _stream_without_answer():
    stream = BytesIO(
        b'data: {"choices":[{"delta":{"reasoning_content":"hidden reasoning"}}]}\n'
        b'data: {"choices":[{"delta":{"content":" "},"finish_reason":"length"}]}\n'
        b"data: [DONE]\n"
    )
    stream.headers = {"Content-Type": "text/event-stream"}
    return stream


def _completion(content):
    return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8"))


class StudioChatRecoveryAndLegacyScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.write(_GENERAL, "# General\n\nWeeklyKeyword 일반 위키입니다.\n")

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def app(self, client):
        app = StudioServerApp(workspace_root=self.root, llm=client)
        self.addCleanup(app.close)
        return app

    def certify(self, app, target=_LEGACY, *, run_id="old-ingest", include_hashes=True):
        source_digest = file_digest(self.root / _OUTLOOK)
        receipt = {
            "rawPath": _OUTLOOK, "rawSha256": source_digest, "totalUnits": 1,
            "deferredUnits": 0, "projectedUnits": 1, "omittedUnits": 0, "unitIds": ["mail-unit"],
        }
        if include_hashes:
            receipt["targetHashes"] = {target: file_digest(self.root / target)}
        app.store.save_graph_run(
            run_id=run_id, graph_id="wiki_ingest", status="certified",
            state_record={
                "source_hashes": {_OUTLOOK: source_digest}, "coverage_receipts": [receipt],
                "unit_mappings": [{"unitId": "mail-unit", "sourcePath": _OUTLOOK,
                                   "status": "projected", "targetPath": target}],
            },
        )

    def post_chat(self, app, conversation="chat", **body):
        events = []

        def send_event(event, data):
            events.append((event, data))
            return True

        handler = SimpleNamespace(
            _read_json_body=lambda: {"query": _QUERY, "conversationId": conversation, **body},
            _start_sse=Mock(),
            _send_sse_event=send_event,
            _send_json=Mock(side_effect=AssertionError("Expected an SSE response")),
        )
        handle_chat_stream(handler, app)
        handler._start_sse.assert_called_once()
        return events

    def test_legacy_wiki_target_and_persisted_history_follow_email_scope(self):
        prompts = []

        def respond(request):
            prompts.append(request.messages)
            return "주간 요약 결과입니다."

        app = self.app(CallableLLMClient(respond))
        self.write(_LEGACY, "# Legacy mail\n\nWeeklyKeyword 이메일 위키입니다.\n")
        self.write(_OUTLOOK, "# Outlook mail\n\nWeeklyKeyword 이메일 원문입니다.\n")
        self.certify(app)
        for conversation, paths in (("pure", [_LEGACY]), ("mixed", [_GENERAL, _LEGACY])):
            app.store.append_turn_atomic(
                conversation_id=conversation, workspace_root=str(self.root),
                user_content="이전 질문", assistant_content=f"이전 이메일 답변 {conversation}",
                receipts=[{"path": paths[0]}], warnings=[],
                run_record={"run_id": f"prior-{conversation}", "read_receipts": [{"path": p} for p in paths]},
            )

        for email, conversation, expected_path, prior_answer in (
            (False, "mixed", _GENERAL, None),
            (True, "pure", _LEGACY, "이전 이메일 답변 pure"),
        ):
            with self.subTest(email=email):
                events = self.post_chat(app, conversation, sourceScope={
                    "general": not email, "email": email, "wiki": True, "raw": False,
                })
                self.assertEqual(events[-1][0], "done")
                self.assertEqual([
                    data["path"] for event, data in events
                    if event == "tool_call" and data.get("tool") == "read_document"
                ], [expected_path])
                self.assertEqual([msg.content for msg in prompts[-1] if msg.role == "assistant"],
                                 [prior_answer] if prior_answer else [])

    def test_target_lookup_uses_latest_complete_receipt_and_handles_empty_store(self):
        app = self.app(CallableLLMClient(lambda _: ""))
        self.assertEqual(outlook_wiki_targets(self.root, None), set())
        self.assertEqual(outlook_wiki_targets(self.root, app.store), set())
        self.write(_OUTLOOK, "# Outlook mail\n")
        self.write(_LEGACY, "# Old wiki target\n")
        self.certify(app)
        self.assertEqual(outlook_wiki_targets(self.root, app.store), {_LEGACY})
        replacement = "wiki/outlook/inbox/weekly.md"
        self.write(replacement, "# Current wiki target\n")
        self.certify(app, replacement, run_id="new-ingest", include_hashes=False)
        self.assertEqual(outlook_wiki_targets(self.root, app.store), {replacement})

    def test_reasoning_only_stream_recovers_with_model_specific_controls(self):
        for model, mode, effort, override, wire_fields in (
            ("Qwen3-32B", "auto", "high", "qwen:off", {"enable_thinking": False}),
            ("deepseek-v4-flash", "auto", "high", "deepseek:off", {"thinking": {"type": "disabled"}}),
            ("private-model", "vllm", "on", "vllm:off", {"chat_template_kwargs": {"enable_thinking": False}}),
            ("Qwen3.8-27B", "auto", "high", "effort:none", {"reasoning_effort": "none"}),
            ("private-model", "effort", "high", "effort:low", {"reasoning_effort": "low"}),
        ):
            with self.subTest(model=model, format=mode):
                client = OpenAICompatibleClient(
                    "http://localhost:9999/v1", default_model=model,
                    reasoning_format=mode, default_reasoning_effort=effort,
                )
                app = self.app(client)
                with (
                    patch("studio.core.llm._open_cancellable", side_effect=[_stream_without_answer(), _completion("복구 답변")]) as send,
                    patch.object(client, "complete", wraps=client.complete) as complete,
                ):
                    events = self.post_chat(app)
                self.assertEqual(events[-1][0], "done")
                self.assertEqual(app.store.get_conversation("chat")["messages"][-1]["content"], "복구 답변")
                self.assertEqual(complete.call_args.args[0].reasoning_effort, override)
                recovery = json.loads(send.call_args_list[1].args[0].data)
                self.assertFalse(recovery["stream"])
                self.assertEqual({key: recovery[key] for key in wire_fields}, wire_fields)
                app.store.delete_conversation("chat")

    def test_double_empty_fails_the_graph_and_leaves_the_conversation_unchanged(self):
        client = OpenAICompatibleClient("http://localhost:9999/v1", default_model="Qwen3-32B")
        app = self.app(client)
        run_stream = WikiChatGraph.run_stream
        final_states = []

        def observe_run(graph, **kwargs):
            for event, state in run_stream(graph, **kwargs):
                final_states.append(state)
                yield event, state

        with (
            patch("studio.core.llm._open_cancellable", side_effect=[_stream_without_answer(), _completion(" \n")]),
            patch.object(WikiChatGraph, "run_stream", observe_run),
        ):
            events = self.post_chat(app)
        self.assertEqual(final_states[-1].status, "failed")
        self.assertEqual(final_states[-1].draft_answer, "")
        self.assertEqual(events[-1][0], "error")
        message = events[-1][1]["error"]
        self.assertIn("복구 요청에도 빈 본문", message)
        self.assertIn("finishReason=length", message)
        self.assertIn("sawReasoning=True", message)
        self.assertIsNone(app.store.get_conversation("chat"))
        self.assertIsNone(app.store.get_graph_run(final_states[-1].run_id))

    def test_gateway_reasoning_rejection_retries_once_and_preserves_error(self):
        client = OpenAICompatibleClient("http://localhost:9999/v1", default_model="Qwen3-32B")
        app = self.app(client)
        for status, content in ((400, "복구 답변"), (422, " ")):
            with self.subTest(status=status):
                error = HTTPError("http://localhost:9999", status, "invalid", {}, None)
                with (
                    patch("studio.core.llm._open_cancellable", side_effect=[_stream_without_answer(), error, _completion(content)]) as send,
                    patch.object(client, "complete", wraps=client.complete) as complete,
                ):
                    events = self.post_chat(app, conversation=f"chat-{status}")
                self.assertEqual([call.args[0].reasoning_effort for call in complete.call_args_list], ["qwen:off", ""])
                self.assertNotIn("enable_thinking", json.loads(send.call_args_list[2].args[0].data))
                self.assertEqual(send.call_count, 3)
                if content.strip():
                    self.assertEqual(events[-1][0], "done")
                else:
                    self.assertEqual(events[-1][0], "error")
                    self.assertIn("LLM HTTP error: status 422", events[-1][1]["error"])
                    self.assertIsNone(app.store.get_conversation(f"chat-{status}"))

    def test_callable_client_keeps_empty_stub_behavior(self):
        app = self.app(CallableLLMClient(lambda _: ""))
        self.assertEqual(self.post_chat(app)[-1][0], "done")
