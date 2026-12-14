"""Provider-agnostic LLM client interface using Python stdlib."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
import json
import os
from pathlib import Path
import secrets
import stat
import threading
from typing import Any, Callable, Iterator, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from studio.core.reasoning import reasoning_fields, reasoning_profile, validate_format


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
    reasoning_effort: str | None = None  # None inherits the default model's setting; "" omits controls.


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


def validate_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    try:
        parsed = urlparse(url)
        if (parsed.scheme in {"http", "https"} and parsed.hostname
                and not any(c.isspace() or ord(c) < 32 for c in url)):
            _ = parsed.port  # Also validate port syntax and range.
            return url
    except ValueError:
        pass
    raise ValueError("baseUrl must use http:// or https:// with a valid host")


def _provider_endpoint(base_url: str, suffix: str) -> str:
    parsed = urlparse(base_url)
    path = parsed.path.rstrip("/").removesuffix("/chat/completions")
    return parsed._replace(path=path + suffix, fragment="").geturl()


def _provider_error(exc: HTTPError, request: Request) -> RuntimeError:
    # Never echo upstream error bodies (some include credentials or the prompt).
    exc.close()
    message = f"LLM HTTP error: status {exc.code}"
    if exc.code in (400, 422):
        controls = {"reasoning_effort", "thinking", "enable_thinking", "chat_template_kwargs"}
        if controls.intersection(json.loads(request.data)):
            message += " · API 설정에서 추론 요청 형식을 확인하거나 추론을 기본값으로 변경해 보세요."
    return RuntimeError(message)


def _normalize_model(item: dict[str, Any], model_id: str) -> dict[str, Any]:
    caps = item.get("capabilities")
    caps = caps if isinstance(caps, dict) else {}
    length = item.get("context_length") or item.get("context_window") or caps.get("context_length")
    return {"id": model_id, "ownedBy": str(item.get("owned_by") or ""),
            **reasoning_profile(item, model_id), "contextLength": length if type(length) is int else None}


def discover_models(base_url: str, *, api_key: str = "", timeout: float = 10.0) -> list[dict[str, Any]]:
    url = _provider_endpoint(validate_base_url(base_url), "/models")
    request = Request(url, headers={"Accept": "application/json"})
    if api_key:
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as exc:
        exc.close()
        raise RuntimeError(f"Model discovery failed with HTTP {exc.code}") from None
    except (OSError, HTTPException, ValueError):
        raise RuntimeError("Cannot read the model catalog from this endpoint") from None
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) and isinstance(payload, dict):
        items = payload.get("models")
    if not isinstance(items, list):
        raise RuntimeError("Endpoint returned an invalid model catalog")
    models = []
    for item in items:
        if isinstance(item, dict):
            model_id = item.get("id") or item.get("name") or item.get("model")
            if isinstance(model_id, str) and model_id.strip():
                models.append(_normalize_model(item, model_id.strip()))
    return models


_CONFIG_NAME = "studio_llm_config.json"


@contextmanager
def _config_directory(root: Path, *, create: bool):
    directory = root / "state"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Symlinked state directory is forbidden")
    fd = None
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        path = directory / _CONFIG_NAME if fd is None else Path(_CONFIG_NAME)
        try:
            mode = os.stat(path, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(mode):
                raise ValueError("LLM config must be a regular file")
        yield path, fd
    finally:
        if fd is not None:
            os.close(fd)


def load_llm_config(workspace_root: Path) -> dict[str, str] | None:
    try:
        with _config_directory(workspace_root, create=False) as (path, parent):
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(path, flags, dir_fd=parent), encoding="utf-8") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError("LLM config must be a regular file")
                config = json.load(handle)
    except FileNotFoundError:
        return None
    if not isinstance(config, dict) or not all(isinstance(v, str) for v in config.values()):
        raise ValueError("Invalid saved LLM configuration")
    return config


def save_llm_config(workspace_root: Path, config: dict[str, str]) -> Path:
    with _config_directory(workspace_root, create=True) as (target, parent):
        tmp = target.with_name(f".{_CONFIG_NAME}.{secrets.token_hex(12)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(config, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
    return workspace_root / "state" / _CONFIG_NAME


class OpenAICompatibleClient:
    """Stdlib HTTP client for OpenAI-compatible endpoints (OpenAI, Ollama, LM Studio, OpenRouter)."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        default_model: str = "",
        default_reasoning_effort: str = "",
        reasoning_format: str = "auto",
        timeout: float = 60.0,
    ) -> None:
        self._lock = threading.Lock()
        self._api_key = ""
        self.configure(base_url=base_url, api_key=api_key, reasoning_format=reasoning_format,
                       default_model=default_model, default_reasoning_effort=default_reasoning_effort)
        self.timeout = float(timeout)

    def configure(self, *, base_url: str | None = None, api_key: str | None = None,
                  clear_api_key: bool = False, default_model: str | None = None,
                  default_reasoning_effort: str | None = None, reasoning_format: str | None = None) -> None:
        if reasoning_format is not None:
            reasoning_format = validate_format(reasoning_format)
        if api_key and (not api_key.isascii() or any(not c.isprintable() for c in api_key)):
            raise ValueError("Invalid API key")
        with self._lock:
            if base_url is not None:
                self.base_url = validate_base_url(base_url)
            if clear_api_key:
                self._api_key = ""
            elif api_key:
                self._api_key = api_key
            if default_model is not None:
                self.default_model = default_model.strip()
            if reasoning_format is not None:
                self.reasoning_format = reasoning_format
            if default_reasoning_effort is not None:
                self.default_reasoning_effort = default_reasoning_effort.strip().lower()

    def private_config(self) -> dict[str, str]:
        """Coherent settings for provider requests and the private config file."""
        with self._lock:
            return {"baseUrl": self.base_url, "apiKey": self._api_key,
                    "defaultModel": self.default_model, "defaultReasoningEffort": self.default_reasoning_effort,
                    **({"reasoningFormat": self.reasoning_format} if self.reasoning_format != "auto" else {})}

    def public_config(self, *, health: bool = False) -> dict[str, Any]:
        config = self.private_config()
        key = config.pop("apiKey")
        parsed = urlparse(config["baseUrl"])
        path = parsed.path
        if health and path not in {"", "/v1", "/api/v1", "/v1/chat/completions"}:
            path = ""  # Custom endpoint paths may contain credentials.
        config["baseUrl"] = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], path=path,
                                             query="", fragment="", params="").geturl()
        if key:
            config = {k: v.replace(key, "[redacted]") for k, v in config.items()}
        preview = ""
        if key:
            preview = "••••"
            if len(key) > 8:
                preview = ("sk-" if key.startswith("sk-") else "") + preview + key[-4:]
        return {**config, "provider": "openai_compatible", "apiKeyPreview": preview, "hasApiKey": bool(key),
                "configured": bool(config["defaultModel"] and (parsed.hostname != "api.openai.com" or key))}

    def _build_request(self, request: LLMRequest, *, stream: bool) -> Request:
        config = self.private_config()
        model = (request.model or config["defaultModel"]).strip()
        if not model:
            raise ValueError("LLM model must be specified")
        payload = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        use_default = model == config["defaultModel"]
        effort = request.reasoning_effort
        if effort is None:
            effort = config["defaultReasoningEffort"] if use_default else ""
        mode = config.get("reasoningFormat", "auto") if use_default else "auto"
        fields = reasoning_fields(model, effort, mode)
        if fields:
            payload.update(fields)
        else:
            payload["temperature"] = request.temperature
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(_provider_endpoint(config["baseUrl"], "/chat/completions"), data=data, headers=headers, method="POST")
        if config["apiKey"]:
            req.add_unredirected_header("Authorization", f"Bearer {config['apiKey']}")
        return req

    def complete(self, request: LLMRequest) -> LLMResponse:
        http_req = self._build_request(request, stream=False)
        try:
            with urlopen(http_req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            raise _provider_error(exc, http_req) from None
        except URLError as exc:
            raise RuntimeError(f"LLM connection failed: {exc.reason}") from None
        choices = raw.get("choices") or []
        if not choices:
            raise RuntimeError("LLM response contained no choices")
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "")
        return LLMResponse(
            content=content,
            model=str(raw.get("model") or json.loads(http_req.data)["model"]),
            usage=dict(raw.get("usage") or {}),
        )

    def stream(self, request: LLMRequest) -> Iterator[str]:
        http_req = self._build_request(request, stream=True)
        try:
            resp = urlopen(http_req, timeout=self.timeout)
        except HTTPError as exc:
            raise _provider_error(exc, http_req) from None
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
