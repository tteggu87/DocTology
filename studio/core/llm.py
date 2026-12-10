"""Provider-agnostic LLM client interface using Python stdlib."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable, Iterator, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


@dataclass(frozen=True, slots=True)
class LLMMessage:
    role: str
    content: str


@dataclass(frozen=True, slots=True)
class LLMRequest:
    messages: tuple[LLMMessage, ...] | list[LLMMessage]
    model: str = ""
    temperature: float = 0.0
    max_tokens: int = 2048


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class LLMClient(Protocol):
    def complete(self, request: LLMRequest) -> LLMResponse:
        ...

    def stream(self, request: LLMRequest) -> Iterator[str]:
        ...


class CallableLLMClient:
    """Deterministic adapter wrapping a callable for tests or local stubs."""

    def __init__(self, handler: Callable[[LLMRequest], str], *, model: str = "stub-model") -> None:
        self._handler = handler
        self._model = model

    def complete(self, request: LLMRequest) -> LLMResponse:
        content = str(self._handler(request))
        return LLMResponse(content=content, model=request.model or self._model)

    def stream(self, request: LLMRequest) -> Iterator[str]:
        content = str(self._handler(request))
        if not content:
            return
        chunk_size = 24
        for index in range(0, len(content), chunk_size):
            yield content[index : index + chunk_size]


class OpenAICompatibleClient:
    """Stdlib HTTP client for OpenAI-compatible endpoints (OpenAI, Ollama, LM Studio, OpenRouter)."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        default_model: str = "",
        timeout: float = 60.0,
    ) -> None:
        parsed = urlparse(base_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("base_url must use http:// or https:// with a valid host")
        self.base_url = base_url.strip().rstrip("/")
        self._api_key = api_key
        self.default_model = default_model
        self.timeout = float(timeout)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _build_request(self, request: LLMRequest, *, stream: bool) -> Request:
        model = (request.model or self.default_model).strip()
        if not model:
            raise ValueError("LLM model must be specified")
        payload = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return Request(self._endpoint(), data=data, headers=headers, method="POST")

    def complete(self, request: LLMRequest) -> LLMResponse:
        http_req = self._build_request(request, stream=False)
        try:
            with urlopen(http_req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            raise RuntimeError(f"LLM HTTP error: status {exc.code}") from None
        except URLError as exc:
            raise RuntimeError(f"LLM connection failed: {exc.reason}") from None
        choices = raw.get("choices") or []
        if not choices:
            raise RuntimeError("LLM response contained no choices")
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "")
        return LLMResponse(
            content=content,
            model=str(raw.get("model") or request.model or self.default_model),
            usage=dict(raw.get("usage") or {}),
        )

    def stream(self, request: LLMRequest) -> Iterator[str]:
        http_req = self._build_request(request, stream=True)
        try:
            resp = urlopen(http_req, timeout=self.timeout)
        except HTTPError as exc:
            raise RuntimeError(f"LLM HTTP error: status {exc.code}") from None
        except URLError as exc:
            raise RuntimeError(f"LLM connection failed: {exc.reason}") from None
        with resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload_str = line[5:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if isinstance(text, str) and text:
                    yield text
