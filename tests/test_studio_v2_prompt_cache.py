"""Regression coverage for Studio v2 ingest prompt caching and usage."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from studio.core import llm
from studio.core.store import StudioStore
from studio.core.units import split_source_units
from studio.graphs.ingest_graph import WikiIngestGraph
from studio.graphs.state import IngestState


OPENAI_USAGE = {
    "prompt_tokens": 100,
    "prompt_tokens_details": {"cached_tokens": 60},
    "completion_tokens": 20,
    "total_tokens": 120,
}
ANTHROPIC_USAGE = {
    "input_tokens": 50,
    "cache_read_input_tokens": 15,
    "cache_creation_input_tokens": 10,
    "output_tokens": 5,
}


class UsageSummaryTests(unittest.TestCase):
    def test_normalizes_openai_and_anthropic_counts(self):
        self.assertEqual(llm.extract_usage_summary(OPENAI_USAGE), {
            "promptTokens": 100, "cachedTokens": 60, "cacheCreationTokens": 0,
            "completionTokens": 20, "totalTokens": 120,
        })
        self.assertEqual(llm.extract_usage_summary(ANTHROPIC_USAGE), {
            "promptTokens": 50, "cachedTokens": 15, "cacheCreationTokens": 10,
            "completionTokens": 5, "totalTokens": 55,
        })
        summary = llm.merge_usage_summary({}, OPENAI_USAGE)
        self.assertEqual(llm.merge_usage_summary(summary, ANTHROPIC_USAGE), {
            "calls": 2, "promptTokens": 150, "cachedTokens": 75, "cacheCreationTokens": 10,
            "completionTokens": 25, "totalTokens": 175, "cacheHitRate": 0.5,
        })

    def test_handles_missing_and_malformed_usage(self):
        zeros = {
            "promptTokens": 0, "cachedTokens": 0, "cacheCreationTokens": 0,
            "completionTokens": 0, "totalTokens": 0,
        }
        malformed = {
            "prompt_tokens": -1, "input_tokens": False, "prompt_tokens_details": ["cached_tokens"],
            "cache_read_input_tokens": -9, "cache_creation_input_tokens": {"tokens": 3},
            "completion_tokens": 4.5, "output_tokens": "3", "total_tokens": float("nan"),
        }
        for usage in (None, "invalid", [], {}, malformed):
            with self.subTest(usage=usage):
                self.assertEqual(llm.extract_usage_summary(usage), zeros)
        self.assertEqual(llm.merge_usage_summary({}, None), {"calls": 1, **zeros, "cacheHitRate": 0.0})
        summary = llm.merge_usage_summary({}, {
            "prompt_tokens": -1, "input_tokens": 3, "prompt_tokens_details": {"cached_tokens": True},
            "cache_read_input_tokens": 1, "completion_tokens": 2, "total_tokens": -6,
        })
        self.assertEqual(summary, {
            "calls": 1, "promptTokens": 3, "cachedTokens": 1, "cacheCreationTokens": 0,
            "completionTokens": 2, "totalTokens": 5, "cacheHitRate": 0.3333,
        })
        oversized = llm.merge_usage_summary({}, {
            "prompt_tokens": 1, "prompt_tokens_details": {"cached_tokens": 10**400},
        })
        self.assertEqual(oversized["cachedTokens"], 0)
        self.assertEqual(oversized["cacheHitRate"], 0.0)


class PromptCacheClientTests(unittest.TestCase):
    first_url = "http://127.0.0.1:10001/v1"
    second_url = "http://127.0.0.1:10002/v1"

    def setUp(self):
        self.client = llm.OpenAICompatibleClient(
            self.first_url, api_key="test-credential", default_model="local-model", max_rpm=0, max_tpm=0,
            max_retries_429=0, max_retries_transient=0,
        )
        self.request = llm.LLMRequest(
            [llm.LLMMessage("user", "Draft this.")], prompt_cache_key="  " + "k" * 68 + "  ",
        )

    @staticmethod
    def _complete_response():
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "drafted"}}]}).encode())

    @staticmethod
    def _http_error(request, status, message):
        body = io.BytesIO(json.dumps({"error": {"message": message}}).encode())
        return HTTPError(request.full_url, status, "Bad request", {}, body)

    def test_sends_trimmed_key_and_falls_back_once_then_remembers_url(self):
        for status in (400, 422):
            with self.subTest(status=status):
                # Use a fresh URL for each provider rejection.
                url = f"{self.first_url}/{status}"
                self.client.configure(base_url=url)
                limiter = self.client._limiter

                def open_request(request, timeout):
                    if "prompt_cache_key" in json.loads(request.data):
                        raise self._http_error(request, status, "Unsupported parameter: prompt_cache_key")
                    return self._complete_response()

                with (
                    patch.object(llm, "urlopen", side_effect=open_request) as upstream,
                    patch.object(limiter, "acquire", wraps=limiter.acquire) as acquire,
                    patch.object(limiter, "release", wraps=limiter.release) as release,
                ):
                    self.assertEqual(self.client.complete(self.request).content, "drafted")
                    self.assertEqual(self.client.complete(self.request).content, "drafted")
                sent = [call.args[0] for call in upstream.call_args_list]
                payloads = [json.loads(request.data) for request in sent]
                self.assertEqual([request.full_url for request in sent], [f"{url}/chat/completions"] * 3)
                self.assertTrue(all(request.unredirected_hdrs.get("Authorization") == "Bearer test-credential"
                                    for request in sent))
                self.assertEqual(payloads[0].pop("prompt_cache_key"), "k" * 64)
                self.assertEqual(payloads[1:], [payloads[0], payloads[0]])
                self.assertEqual(acquire.call_count, 3)
                release.assert_called_once()

    def test_ordinary_bad_request_propagates_and_does_not_disable_key(self):
        def reject(request, timeout):
            raise self._http_error(request, 400, "Invalid max_tokens")

        with patch.object(llm, "urlopen", side_effect=reject) as upstream:
            with self.assertRaisesRegex(RuntimeError, r"LLM HTTP error: status 400$"):
                self.client.complete(self.request)
            upstream.assert_called_once()

        with patch.object(llm, "urlopen", return_value=self._complete_response()) as upstream:
            self.client.complete(self.request)
            self.assertIn("prompt_cache_key", json.loads(upstream.call_args.args[0].data))
        with patch.object(llm, "urlopen", return_value=self._complete_response()) as upstream:
            self.client.complete(replace(self.request, prompt_cache_key="  "))
            self.assertNotIn("prompt_cache_key", json.loads(upstream.call_args.args[0].data))

    def test_validation_error_echo_does_not_disable_key(self):
        def reject(request, timeout):
            body = {"detail": [{"loc": ["body", "model"], "msg": "Invalid model", "input": json.loads(request.data)}]}
            raise HTTPError(request.full_url, 422, "Bad request", {}, io.BytesIO(json.dumps(body).encode()))

        with patch.object(llm, "urlopen", side_effect=reject) as upstream:
            with self.assertRaisesRegex(RuntimeError, r"LLM HTTP error: status 422$"):
                self.client.complete(self.request)
            upstream.assert_called_once()
        with patch.object(llm, "urlopen", return_value=self._complete_response()) as upstream:
            self.client.complete(self.request)
            self.assertIn("prompt_cache_key", json.loads(upstream.call_args.args[0].data))

    def test_reconfigure_during_rejection_aborts_stale_retry_and_scopes_memory(self):
        def reject_and_switch(request, timeout):
            self.client.configure(base_url=self.second_url, api_key="new-credential")
            raise self._http_error(request, 400, "Unknown field prompt_cache_key")

        with patch.object(llm, "urlopen", side_effect=reject_and_switch) as upstream:
            with self.assertRaisesRegex(RuntimeError, "configuration changed"):
                self.client.complete(self.request)
            upstream.assert_called_once()

        for url, expects_key in ((self.second_url, True), (self.first_url, False)):
            with self.subTest(url=url), patch.object(llm, "urlopen", return_value=self._complete_response()) as upstream:
                self.client.configure(base_url=url)
                self.client.complete(self.request)
                request = upstream.call_args.args[0]
                self.assertEqual(request.full_url, f"{url}/chat/completions")
                self.assertEqual("prompt_cache_key" in json.loads(request.data), expects_key)

    def test_cancellation_between_rejection_and_fallback_prevents_dispatch(self):
        cancelled = False

        def reject_and_cancel(request, _timeout, _cancel_check):
            nonlocal cancelled
            cancelled = True
            raise self._http_error(request, 400, "Unknown field prompt_cache_key")

        with patch.object(llm, "_open_cancellable", side_effect=reject_and_cancel) as upstream:
            with self.assertRaises(llm.LLMCancelledError):
                self.client.complete(replace(self.request, cancel_check=lambda: cancelled))
            upstream.assert_called_once()

    def test_config_change_after_fallback_reservation_prevents_dispatch(self):
        limiter = self.client._limiter
        original_acquire = limiter.acquire
        reservations = []

        def acquire_then_switch(*args, **kwargs):
            reservation = original_acquire(*args, **kwargs)
            reservations.append(reservation)
            if len(reservations) == 2:
                self.client.configure(base_url=self.second_url, api_key="new-credential")
            return reservation

        def reject(request, timeout):
            raise self._http_error(request, 400, "Unknown field prompt_cache_key")

        with (
            patch.object(limiter, "acquire", side_effect=acquire_then_switch),
            patch.object(limiter, "release", wraps=limiter.release) as release,
            patch.object(llm, "urlopen", side_effect=reject) as upstream,
        ):
            with self.assertRaisesRegex(RuntimeError, "configuration changed"):
                self.client.complete(self.request)
            upstream.assert_called_once()
        self.assertEqual(len(reservations), 2)
        self.assertEqual([call.args[0] for call in release.call_args_list], reservations)

    def test_stream_records_usage_from_trailing_sse_chunk(self):
        chunks = [
            {"choices": [{"delta": {"content": "drafted"}, "finish_reason": "stop"}], "usage": None},
            {"choices": [], "usage": OPENAI_USAGE},
        ]
        frames = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        with patch.object(llm, "urlopen", return_value=io.BytesIO(frames.encode())) as upstream:
            self.assertEqual(list(self.client.stream(self.request)), ["drafted"])
        self.assertEqual(json.loads(upstream.call_args.args[0].data)["prompt_cache_key"], "k" * 64)
        self.assertEqual(self.client.last_stream_meta()["usage"], llm.extract_usage_summary(OPENAI_USAGE))
        self.assertEqual(self.client.last_stream_meta()["finishReason"], "stop")


class IngestPromptCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "wiki").mkdir()
        self.store = StudioStore(self.root / "state" / "studio.db", workspace_root=self.root)
        self.addCleanup(self.store.close)

    def _source(self, path, content):
        source = self.root / path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(content, encoding="utf-8")
        return path

    def _graph(self, respond):
        client = Mock(spec=llm.LLMClient)
        client.complete.side_effect = respond
        graph = WikiIngestGraph(self.root, client, self.store, max_unit_bytes=64)
        self.addCleanup(graph.close)
        return graph, client

    def test_parallel_ingest_prompts_keys_and_completed_usage(self):
        document = self._source("raw/notes/note.md", "# Note\n\nA note.")
        sibling = self._source("raw/notes/other.md", "# Other\n\nAnother note.")
        email = self._source("raw/outlook/inbox/mail.md", "# Mail\n\nEmail contents.")
        chunked = self._source("raw/notes/budget.md", "# Budget\n" + "a" * 40 + "\n## Costs\n" + "b" * 40 + "\n")
        target = "wiki/sources/budget.md"

        def respond(request):
            system = request.messages[0].content
            usage = OPENAI_USAGE
            if "semantic merge worker" in system:
                content = json.dumps({"merged_markdown": "# Budget\n\n[Missing](missing.md)"})
                usage = ANTHROPIC_USAGE
            elif "repair worker" in system:
                content = json.dumps({"files": {target: "# Budget\n\nComplete budget."}})
                usage = {"prompt_tokens": 30, "completion_tokens": 7}
            else:
                content = "# Draft\n\nSummarized source."
            return llm.LLMResponse(content, "local-model", usage)

        graph, client = self._graph(respond)
        events = list(graph.start_stream([sibling, email, chunked, document], parallelism=3))
        state = events[-1][1]
        self.assertEqual(state.status, "certified", state.gate_errors)
        self.assertEqual(state.repair_attempts, 1)
        self.assertIn("wiki/outlook/inbox/mail.md", state.written_targets)
        self.assertIn("wiki/sources/note.md", state.written_targets)

        requests = [call.args[0] for call in client.complete.call_args_list]
        drafts = [request for request in requests if request.prompt_cache_key.startswith("doctology:ingest:draft:")]
        self.assertEqual(len(drafts), 5)
        self.assertEqual(len({request.messages[0].content.encode("utf-8") for request in drafts}), 1)
        chunk_drafts = [request for request in drafts if f"Source: {chunked}\n" in request.messages[-1].content]
        self.assertEqual(len(chunk_drafts), 2)
        first, second = sorted(request.messages[-1].content for request in chunk_drafts)
        self.assertTrue(first.startswith("Source Kind: document\nDocument Mode: chunk\n"))
        self.assertEqual(first.split("Unit Position:", 1)[0], second.split("Unit Position:", 1)[0])
        for position, prompt in enumerate((first, second), 1):
            self.assertIn("Document Outline:\nBudget\nCosts\n", prompt)
            labels = ["Document Outline:", f"Unit Position: {position}/2", "Unit ID:", "Heading Path:", "--- UNIT CONTENT ---"]
            offsets = [prompt.index(label) for label in labels]
            self.assertEqual(offsets, sorted(offsets))

        ws_hash = hashlib.sha256(str(self.root).encode()).hexdigest()[:12]
        draft_prefix = f"doctology:ingest:draft:{ws_hash}:"
        src_hash = hashlib.sha256(chunked.encode()).hexdigest()[:12]
        self.assertEqual({request.prompt_cache_key for request in chunk_drafts}, {draft_prefix + src_hash})
        singles = {
            request.messages[-1].content.split("\nSource: ", 1)[1].splitlines()[0]: request
            for request in drafts
            if "Document Mode: single\n" in request.messages[-1].content
        }
        self.assertEqual(set(singles), {document, sibling, email})
        self.assertEqual(singles[document].prompt_cache_key, singles[sibling].prompt_cache_key)
        self.assertNotEqual(singles[document].prompt_cache_key, singles[email].prompt_cache_key)
        self.assertTrue(singles[email].messages[-1].content.startswith("Source Kind: outlook_email\n"))
        self.assertEqual([request.prompt_cache_key for request in requests if request not in drafts],
                         [f"doctology:ingest:merge:{ws_hash}", f"doctology:ingest:repair:{ws_hash}"])

        expected = {
            "calls": 7, "promptTokens": 580, "cachedTokens": 315, "cacheCreationTokens": 10,
            "completionTokens": 112, "totalTokens": 692, "cacheHitRate": 0.5431,
        }
        self.assertEqual(state.llm_usage, expected)
        certified, = [event for event, _ in events if event.event_type == "certified"]
        self.assertEqual(certified.data["llmUsage"], expected)
        record = self.store.get_graph_run(state.run_id)["state"]
        self.assertEqual(IngestState.from_record(record).llm_usage, expected)
        record.pop("llm_usage")
        self.assertEqual(IngestState.from_record(record).llm_usage, {})

    def test_routes_pending_units_folder_then_document_then_chunk(self):
        document = self._source("raw/docs/plan.md", "# Plan\n" + "x" * 40 + "\n## Stage\n" + "y" * 40 + "\n")
        a = self._source("raw/docs/a.md", "# A")
        m1 = self._source("raw/outlook/inbox/a.md", "# A")
        m2 = self._source("raw/outlook/inbox/b.md", "# B")
        skip = self._source("raw/00-done.md", "# Done")
        planned = [unit.to_dict() for path in (m2, document, skip, m1, a)
                   for unit in split_source_units(self.root, path, max_unit_bytes=64)]
        done, = [unit["unitId"] for unit in planned if unit["sourcePath"] == skip]

        graph, _ = self._graph(None)
        sends = graph._route_fan_out_drafts({"run_id": "route", "planned_units": planned, "completed_unit_ids": [done]})
        self.assertEqual(
            [(send.arg["unit"]["sourcePath"], send.arg["unit_index"]) for send in sends],
            [(a, 1), (document, 1), (document, 2), (m1, 1), (m2, 1)],
        )

    def test_stopped_run_keeps_usage_and_counts_only_remaining_calls_after_resume(self):
        source = self._source("raw/long.md", "".join(f"# {i}\n" + "x" * 40 + "\n" for i in range(3)))
        run_id = "usage-resume"

        def stop_after_response(_request):
            graph.controls.cancel(run_id)
            return llm.LLMResponse("# Draft", "local-model", OPENAI_USAGE)

        graph, _ = self._graph(stop_after_response)
        stopped = graph.start([source], run_id=run_id, parallelism=1)
        self.assertEqual((stopped.status, len(stopped.completed_unit_ids)), ("cancelled", 1))
        self.assertEqual(stopped.llm_usage, llm.merge_usage_summary({}, OPENAI_USAGE))

        resumed_graph, client = self._graph(lambda _: llm.LLMResponse("# Draft", "local-model", OPENAI_USAGE))
        finished = resumed_graph.resume(run_id)
        self.assertEqual(finished.status, "certified", finished.gate_errors)
        self.assertEqual(client.complete.call_count, 3)  # Remaining two chunks and their merge.
        self.assertEqual(finished.llm_usage["calls"], 4)
        self.assertEqual(finished.llm_usage["cachedTokens"], 240)

    def test_review_resume_keeps_usage_in_native_checkpoint(self):
        source = self._source("raw/review.md", "# Review\n\nSource document.")
        graph, client = self._graph(lambda _: llm.LLMResponse("# Review draft", "local-model", OPENAI_USAGE))
        review = graph.start([source], require_review=True)
        self.assertEqual(review.status, "interrupted")
        self.assertEqual(review.llm_usage, llm.merge_usage_summary({}, OPENAI_USAGE))
        client.complete.assert_called_once()

        resumed_graph, resumed_client = self._graph(lambda _: llm.LLMResponse("# Unneeded draft", "local-model"))
        final = resumed_graph.resume(review.run_id, decision="approve")
        self.assertEqual(final.status, "certified", final.gate_errors)
        self.assertEqual(final.llm_usage, review.llm_usage)
        resumed_client.complete.assert_not_called()
