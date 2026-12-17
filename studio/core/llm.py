"""Provider-agnostic LLM client interface using Python stdlib."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import datetime as dt
from email.utils import parsedate_to_datetime
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import stat
import threading
import time
from typing import Any, Callable, Iterator, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener, urlopen

from studio.core.reasoning import reasoning_fields, reasoning_profile, validate_format

_DEFAULT_REMOTE_MAX_RPM = 45.0
_DEFAULT_REMOTE_MAX_TPM = 450_000
_MAX_RETRY_WAIT_SECONDS = 65.0
_MAX_COOLDOWN_SECONDS = 300.0
_MAX_EXACT_JSON_INTEGER = (1 << 53) - 1
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)", re.IGNORECASE)


class LLMCancelledError(RuntimeError):
    """Raised when the caller cancels an LLM request."""


class _CancellableSocketReader(io.RawIOBase):
    def __init__(self, sock, cancel_check: Callable[[], bool]) -> None:
        super().__init__()
        self._socket = sock
        # Keep ownership of the socket descriptor after urllib closes its
        # connection handle. Read directly to retry polling timeouts safely.
        self._owner = sock.makefile("rb", buffering=0)
        self._cancel_check = cancel_check
        self._timeout = sock.gettimeout()
        sock.settimeout(min(0.1, self._timeout) if self._timeout is not None else 0.1)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        started = time.monotonic()
        while True:
            if self._cancel_check():
                raise LLMCancelledError("LLM request cancelled")
            try:
                return self._socket.recv_into(buffer)
            except TimeoutError:
                if self._timeout is not None and time.monotonic() - started >= self._timeout:
                    raise

    def close(self) -> None:
        self._owner.close()
        super().close()


class _CancellableResponse(HTTPResponse):
    def __init__(self, sock, *, cancel_check, **kwargs):
        super().__init__(sock, **kwargs)
        owner = self.fp
        self.fp = io.BufferedReader(_CancellableSocketReader(sock, cancel_check))
        owner.close()

    def begin(self) -> None:
        try:
            super().begin()
        except BaseException:
            self.close()
            raise


def _open_cancellable(request: Request, timeout: float, cancel_check: Callable[[], bool]):
    def connection(kind, host, **kwargs):
        conn = kind(host, **kwargs)
        conn.response_class = partial(_CancellableResponse, cancel_check=cancel_check)
        return conn

    class CancellableHTTPHandler(HTTPHandler):
        def http_open(self, req):
            return self.do_open(partial(connection, HTTPConnection), req)

    class CancellableHTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(partial(connection, HTTPSConnection), req, context=self._context)

    return build_opener(CancellableHTTPHandler(), CancellableHTTPSHandler()).open(request, timeout=timeout)


@dataclass(frozen=True, slots=True)
class LLMMessage:
    role: str
    content: str | list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class LLMRequest:
    messages: tuple[LLMMessage, ...] | list[LLMMessage]
    model: str = ""
    temperature: float = 0.0
    max_tokens: int = 16384
    reasoning_effort: str | None = None  # None inherits the default model's setting; "" omits controls.
    cancel_check: Callable[[], bool] | None = None
    status_callback: Callable[[dict[str, Any]], None] | None = None
    prompt_cache_key: str = ""


def _emit_status(callback: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
    if callback is None:
        return
    try:
        callback(payload)
    except Exception:
        pass


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)


def _first_token_count(*values: Any, default: int = 0) -> int:
    for value in values:
        if type(value) is int and 0 <= value <= _MAX_EXACT_JSON_INTEGER:
            return value
    return default


def extract_usage_summary(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """Normalize provider usage without treating malformed counters as tokens."""
    usage = usage if isinstance(usage, Mapping) else {}
    details = usage.get("prompt_tokens_details")
    nested_cached = details.get("cached_tokens") if isinstance(details, Mapping) else None
    prompt = _first_token_count(usage.get("prompt_tokens"), usage.get("input_tokens"))
    completion = _first_token_count(usage.get("completion_tokens"), usage.get("output_tokens"))
    return {
        "promptTokens": prompt,
        "cachedTokens": _first_token_count(nested_cached, usage.get("cache_read_input_tokens")),
        "cacheCreationTokens": _first_token_count(usage.get("cache_creation_input_tokens")),
        "completionTokens": completion,
        "totalTokens": _first_token_count(usage.get("total_tokens"), default=prompt + completion),
    }


def merge_usage_summary(acc: dict[str, Any], usage: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return the accumulated token counts after one provider response."""
    merged = {
        key: acc.get(key, 0) + value
        for key, value in extract_usage_summary(usage).items()
    }
    prompt = merged["promptTokens"]
    return {
        "calls": acc.get("calls", 0) + 1,
        **merged,
        "cacheHitRate": round(merged["cachedTokens"] / prompt, 4) if prompt > 0 else 0.0,
    }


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


_TEXT_CONTENT_TYPES = frozenset({"text", "output_text"})
_REASONING_CONTENT_TYPES = frozenset({"thinking", "reasoning", "thought"})


def _extract_content_and_reasoning(value: Any) -> tuple[str, int]:
    """Extract user-facing text and count hidden reasoning characters from string or typed content blocks."""
    if isinstance(value, str):
        return value, 0
    if isinstance(value, list):
        parts: list[str] = []
        reasoning_chars = 0
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = str(item.get("type") or "").strip().lower()
                if kind in _REASONING_CONTENT_TYPES:
                    for key in ("text", "thinking", "reasoning", "content"):
                        val = item.get(key)
                        if isinstance(val, str):
                            reasoning_chars += len(val)
                    continue
                if kind and kind not in _TEXT_CONTENT_TYPES:
                    continue
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts), reasoning_chars
    return "", 0


def _extract_text_content(value: Any) -> str:
    return _extract_content_and_reasoning(value)[0]


def _reasoning_field_chars(obj: dict[str, Any]) -> int:
    total = 0
    for key in ("reasoning_content", "reasoning", "thought"):
        val = obj.get(key)
        if isinstance(val, str):
            total += len(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    total += len(item)
                elif isinstance(item, dict):
                    for subkey in ("text", "thinking", "reasoning", "content"):
                        sub = item.get(subkey)
                        if isinstance(sub, str):
                            total += len(sub)
    return total


def _provider_error(exc: HTTPError, request: Request) -> RuntimeError:
    # Never echo upstream error bodies (some include credentials or the prompt).
    exc.close()
    message = f"LLM HTTP error: status {exc.code}"
    if exc.code == 429:
        message += " · 요청 한도(RPM/TPM) 초과 — 병렬 워커 수를 낮추거나 잠시 후 다시 시도하세요."
    elif exc.code in (400, 422):
        controls = {"reasoning_effort", "thinking", "enable_thinking", "chat_template_kwargs"}
        if controls.intersection(json.loads(request.data)):
            message += " · API 설정에서 추론 요청 형식을 확인하거나 추론을 기본값으로 변경해 보세요."
    return RuntimeError(message)


def _rejects_prompt_cache_key(exc: HTTPError) -> bool:
    try:
        body = exc.read(64 * 1024).decode("utf-8", errors="replace") if exc.fp is not None else ""
    except (OSError, HTTPException, ValueError):
        return False
    try:
        diagnostic = json.loads(body)
    except ValueError:
        if body.lstrip().startswith(("{", "[")):
            return False
        diagnostic = body
    except RecursionError:
        return False

    # Validation responses can echo the entire request in an input/body field.
    # Inspect diagnostic fields only so an unrelated 400 does not disable caching.
    pending = [diagnostic]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and "prompt_cache_key" in item.lower():
            return True
        if isinstance(item, list):
            pending.extend(item)
        if isinstance(item, dict):
            pending.extend(item.get(key) for key in ("error", "errors", "detail", "message", "msg", "param", "loc", "code"))
    return False


def _without_prompt_cache_key(request: Request) -> Request:
    payload = json.loads(request.data)
    del payload["prompt_cache_key"]
    retry = Request(request.full_url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers=request.headers, method=request.get_method())
    authorization = request.unredirected_hdrs.get("Authorization")
    if authorization:
        retry.add_unredirected_header("Authorization", authorization)
    return retry


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _env_float(name: str) -> float | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, val)


def _parse_duration_seconds(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) and val >= 0.0 else None
    except ValueError:
        pass
    matches = list(_DURATION_TOKEN_RE.finditer(text))
    if not matches or "".join(m.group(0) for m in matches).replace(" ", "") != text.replace(" ", ""):
        return None
    total = 0.0
    for match in matches:
        amount = float(match.group(1))
        unit = match.group(2).lower()
        if unit == "ms":
            total += amount / 1000.0
        elif unit == "s":
            total += amount
        elif unit == "m":
            total += amount * 60.0
        elif unit == "h":
            total += amount * 3600.0
    return total if math.isfinite(total) else None


def _parse_retry_after(headers: Any) -> float | None:
    """Parse Retry-After or OpenAI-style x-ratelimit-reset-* headers into uncapped positive seconds."""
    if headers is None:
        return None
    retry_after = headers.get("Retry-After")
    if retry_after:
        parsed = _parse_duration_seconds(str(retry_after))
        if parsed is not None:
            return max(0.25, parsed)
        try:
            when = parsedate_to_datetime(str(retry_after))
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            delta = (when - dt.datetime.now(dt.timezone.utc)).total_seconds()
            if math.isfinite(delta) and delta > 0.0:
                return max(0.25, delta)
        except (TypeError, ValueError, OverflowError):
            pass
    best: float | None = None
    for header in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        val = headers.get(header)
        if not val:
            continue
        parsed = _parse_duration_seconds(str(val))
        if parsed is not None and parsed > 0.0:
            best = parsed if best is None else max(best, parsed)
    return max(0.25, best) if best is not None else None


def _estimate_prompt_tokens(request: LLMRequest) -> int:
    chars = images = 0
    for message in request.messages:
        if isinstance(message.content, str):
            chars += len(message.content)
            continue
        for part in message.content:
            if part.get("type") == "image_url":
                images += 1
            elif part.get("type") == "text":
                chars += len(part.get("text", ""))
    # Conservative prompt estimate (~2 chars/token for Korean/English mixed text).
    return max(32, chars // 2 + 1024 * images)


def _estimate_request_tokens(request: LLMRequest) -> int:
    return max(64, _estimate_prompt_tokens(request) + max(0, int(request.max_tokens)))


def _sleep_cancellable(
    seconds: float,
    cancel_check: Callable[[], bool] | None,
    *,
    wake_cond: threading.Condition | None = None,
    abort_check: Callable[[], bool] | None = None,
) -> None:
    if seconds <= 0.0:
        if cancel_check is not None and cancel_check():
            raise LLMCancelledError("LLM request cancelled")
        if abort_check is not None and abort_check():
            raise RuntimeError("LLM configuration changed while request was waiting")
        return
    deadline = time.monotonic() + seconds
    while True:
        if cancel_check is not None and cancel_check():
            raise LLMCancelledError("LLM request cancelled")
        if abort_check is not None and abort_check():
            raise RuntimeError("LLM configuration changed while request was waiting")
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return
        step = min(0.25, remaining)
        if wake_cond is not None:
            with wake_cond:
                notified = wake_cond.wait(timeout=step)
            if notified:
                # Re-evaluate immediately under caller's permit-at-dispatch loop.
                return
        else:
            time.sleep(step)


class _RateLimiter:
    """Permit-at-dispatch RPM/TPM sliding-window pacer with shared 429 cooldown and debounced slowdown."""

    def __init__(self, *, max_rpm: float | None = None, max_tpm: int | None = None) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._explicit_rpm = max_rpm
        self._explicit_tpm = max_tpm
        self._window: deque[list[Any]] = deque()  # [id, actual_dispatch_ts, tokens]
        self._next_id = 0
        self._last_dispatch = 0.0
        self._cooldown_until = 0.0
        self._last_tighten_until = 0.0
        self._adaptive_interval = 0.0
        self._consecutive_ok = 0

    def reset(self) -> None:
        with self._lock:
            self._window.clear()
            self._last_dispatch = 0.0
            self._cooldown_until = 0.0
            self._last_tighten_until = 0.0
            self._adaptive_interval = 0.0
            self._consecutive_ok = 0
            self._cond.notify_all()

    def wake_waiters(self) -> None:
        with self._lock:
            self._cond.notify_all()

    def _effective_limits(self, base_url: str) -> tuple[float, int]:
        rpm = self._explicit_rpm
        if rpm is None:
            rpm = _env_float("STUDIO_LLM_MAX_RPM")
        if rpm is None:
            rpm = 0.0 if _is_loopback_url(base_url) else _DEFAULT_REMOTE_MAX_RPM
        tpm = self._explicit_tpm
        if tpm is None:
            env_tpm = _env_float("STUDIO_LLM_MAX_TPM")
            tpm = int(env_tpm) if env_tpm is not None else None
        if tpm is None:
            tpm = 0 if _is_loopback_url(base_url) else _DEFAULT_REMOTE_MAX_TPM
        return max(0.0, float(rpm)), max(0, int(tpm))

    def acquire(
        self,
        base_url: str,
        estimated_tokens: int,
        cancel_check: Callable[[], bool] | None = None,
        *,
        abort_check: Callable[[], bool] | None = None,
        on_wait: Callable[[float], None] | None = None,
    ) -> int:
        effective_rpm, effective_tpm = self._effective_limits(base_url)
        base_interval = (60.0 / effective_rpm) if effective_rpm > 0.0 else 0.0
        capped_tokens = min(estimated_tokens, effective_tpm) if effective_tpm > 0 else estimated_tokens
        was_waiting = False
        last_notified_delay: float | None = None

        while True:
            if cancel_check is not None and cancel_check():
                raise LLMCancelledError("LLM request cancelled")
            if abort_check is not None and abort_check():
                raise RuntimeError("LLM configuration changed while request was waiting")

            with self._lock:
                now = time.monotonic()
                cutoff = now - 60.0
                while self._window and self._window[0][1] < cutoff:
                    self._window.popleft()

                wait_until = max(now, self._cooldown_until)
                spacing = max(base_interval, self._adaptive_interval)
                if spacing > 0.0 and self._last_dispatch > 0.0:
                    wait_until = max(wait_until, self._last_dispatch + spacing)

                if effective_rpm > 0.0:
                    rpm_cap = max(1, int(effective_rpm))
                    if len(self._window) >= rpm_cap:
                        oldest_blocking = self._window[len(self._window) - rpm_cap][1]
                        wait_until = max(wait_until, oldest_blocking + 60.05)

                if effective_tpm > 0 and self._window:
                    used = sum(entry[2] for entry in self._window)
                    if used + capped_tokens > effective_tpm:
                        freed = 0
                        need = (used + capped_tokens) - effective_tpm
                        for entry in self._window:
                            freed += entry[2]
                            if freed >= need:
                                wait_until = max(wait_until, entry[1] + 60.05)
                                break

                delay = wait_until - now
                if delay <= 0.0:
                    self._next_id += 1
                    res_id = self._next_id
                    if spacing > 0.0:
                        self._last_dispatch = now
                    if effective_rpm > 0.0 or effective_tpm > 0 or spacing > 0.0:
                        self._window.append([res_id, now, capped_tokens])
                    acquired = True
                else:
                    acquired = False

            if acquired:
                if was_waiting and on_wait is not None:
                    try:
                        on_wait(0.0)
                    except Exception:
                        pass
                return res_id

            if on_wait is not None and delay >= 0.25:
                if last_notified_delay is None or delay > last_notified_delay + 0.5 or abs(delay - last_notified_delay) >= 2.0:
                    was_waiting = True
                    last_notified_delay = delay
                    try:
                        on_wait(delay)
                    except Exception:
                        pass
            _sleep_cancellable(delay, cancel_check, wake_cond=self._cond, abort_check=abort_check)

    def release(self, res_id: int) -> None:
        with self._lock:
            for idx, entry in enumerate(self._window):
                if entry[0] == res_id:
                    del self._window[idx]
                    self._cond.notify_all()
                    break

    def record_success(self, res_id: int, actual_tokens: int | None = None) -> None:
        with self._lock:
            shrunk = False
            if actual_tokens is not None and actual_tokens > 0:
                for entry in self._window:
                    if entry[0] == res_id:
                        shrunk = int(actual_tokens) < entry[2]
                        entry[2] = int(actual_tokens)
                        break
            self._consecutive_ok += 1
            if self._adaptive_interval > 0.0 and self._consecutive_ok >= 8:
                self._consecutive_ok = 0
                self._adaptive_interval *= 0.85
                if self._adaptive_interval < 0.25:
                    self._adaptive_interval = 0.0
            if shrunk:
                self._cond.notify_all()

    def record_rate_limit(
        self,
        base_url: str,
        attempt: int,
        retry_after_s: float | None,
    ) -> float:
        effective_rpm, _ = self._effective_limits(base_url)
        base_interval = (60.0 / effective_rpm) if effective_rpm > 0.0 else 0.0
        base_delay = retry_after_s if retry_after_s is not None else min(30.0, 2.0 * (2 ** attempt))
        jitter = random.uniform(0.15, 0.75)
        delay = max(0.25, base_delay) + jitter
        cooldown_delay = min(_MAX_COOLDOWN_SECONDS, delay)
        now = time.monotonic()
        with self._lock:
            self._consecutive_ok = 0
            target = now + cooldown_delay
            self._cooldown_until = max(self._cooldown_until, target)
            # Debounce adaptive slowdown so simultaneous 429s from parallel workers only tighten once per cooldown.
            if now >= self._last_tighten_until:
                self._last_tighten_until = target
                if self._adaptive_interval <= 0.0:
                    self._adaptive_interval = max(1.35, base_interval * 1.25)
                else:
                    self._adaptive_interval = min(6.0, self._adaptive_interval * 1.35)
        return delay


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


def _public_url(url: str, health: bool) -> str:
    parsed = urlparse(url)
    path = parsed.path
    if health and path not in {"", "/v1", "/api/v1", "/v1/chat/completions"}:
        path = ""  # Custom endpoint paths may contain credentials.
    return parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], path=path,
                           query="", fragment="", params="").geturl()


def _key_preview(key: str) -> str:
    if len(key) > 8:
        return ("sk-" if key.startswith("sk-") else "") + "••••" + key[-4:]
    return "••••" if key else ""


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
        ocr_mode: str = "off",
        ocr_base_url: str = "",
        ocr_api_key: str = "",
        ocr_model: str = "",
        ocr_reuse_main_key: bool = False,
        timeout: float = 60.0,
        max_rpm: float | None = None,
        max_tpm: int | None = None,
        max_retries_429: int = 6,
        max_retries_transient: int = 3,
    ) -> None:
        self._lock = threading.Lock()
        self._unsupported_cache_key_urls: set[str] = set()
        self._api_key = ""
        self._ocr_api_key = ""
        self.ocr_mode = "off"
        self.ocr_model = ""
        self.ocr_base_url = ""
        self.ocr_reuse_main_key = False
        self._explicit_max_rpm = max_rpm
        self._explicit_max_tpm = max_tpm
        self._config_generation = 0
        self._limiter = _RateLimiter(max_rpm=max_rpm, max_tpm=max_tpm)
        self._stream_meta = threading.local()
        self.max_retries_429 = max(0, int(max_retries_429))
        self.max_retries_transient = max(0, int(max_retries_transient))
        self.configure(base_url=base_url, api_key=api_key, reasoning_format=reasoning_format,
                       default_model=default_model, default_reasoning_effort=default_reasoning_effort,
                       ocr_mode=ocr_mode, ocr_base_url=ocr_base_url, ocr_api_key=ocr_api_key,
                       ocr_model=ocr_model, ocr_reuse_main_key=ocr_reuse_main_key)
        self.timeout = float(timeout)

    def configure(self, *, base_url: str | None = None, api_key: str | None = None,
                  clear_api_key: bool = False, default_model: str | None = None,
                  default_reasoning_effort: str | None = None, reasoning_format: str | None = None,
                  ocr_mode: str | None = None, ocr_base_url: str | None = None, ocr_api_key: str | None = None,
                  ocr_model: str | None = None, ocr_reuse_main_key: bool | None = None) -> None:
        if reasoning_format is not None:
            reasoning_format = validate_format(reasoning_format)
        for key in (api_key, ocr_api_key):
            if key is not None and (not isinstance(key, str) or not key.isascii() or not key.isprintable()):
                raise ValueError("Invalid API key")
        if ocr_mode is not None and ocr_mode not in ("off", "llm", "tesseract"):
            raise ValueError("Invalid OCR mode")
        if ocr_reuse_main_key is not None and type(ocr_reuse_main_key) is not bool:
            raise ValueError("ocrReuseMainKey must be a boolean")
        if any(value is not None and not isinstance(value, str) for value in (ocr_base_url, ocr_model)):
            raise ValueError("OCR endpoint and model must be strings")
        if ocr_base_url is not None:
            ocr_base_url = validate_base_url(ocr_base_url) if ocr_base_url.strip() else ""
        retired_limiter: _RateLimiter | None = None
        retired_ocr: OpenAICompatibleClient | None = None
        with self._lock:
            old_endpoint = self.ocr_base_url or getattr(self, "base_url", "")
            url_changed = False
            auth_changed = False
            if base_url is not None:
                validated = validate_base_url(base_url)
                if getattr(self, "base_url", None) is not None and self.base_url != validated:
                    url_changed = True
                self.base_url = validated
            if clear_api_key:
                if self._api_key != "":
                    auth_changed = True
                self._api_key = ""
            elif api_key:
                if self._api_key != api_key:
                    auth_changed = True
                self._api_key = api_key
            if default_model is not None:
                self.default_model = default_model.strip()
            if reasoning_format is not None:
                self.reasoning_format = reasoning_format
            if default_reasoning_effort is not None:
                self.default_reasoning_effort = default_reasoning_effort.strip().lower()
            if ocr_mode is not None:
                self.ocr_mode = ocr_mode
            if ocr_model is not None:
                self.ocr_model = ocr_model.strip()
            if ocr_base_url is not None:
                self.ocr_base_url = ocr_base_url
            if old_endpoint != (self.ocr_base_url or self.base_url):
                self._ocr_api_key = ""
                self.ocr_reuse_main_key = False
            if ocr_api_key is not None:
                self._ocr_api_key = ocr_api_key
            if ocr_reuse_main_key is not None:
                self.ocr_reuse_main_key = ocr_reuse_main_key
            retired_ocr = getattr(self, "_ocr_client", None)
            self._ocr_client: OpenAICompatibleClient | None = None
            if url_changed or auth_changed:
                self._config_generation += 1
                retired_limiter = self._limiter
                self._limiter = _RateLimiter(max_rpm=self._explicit_max_rpm, max_tpm=self._explicit_max_tpm)
        if retired_limiter is not None:
            retired_limiter.wake_waiters()
        if retired_ocr is not None:
            with retired_ocr._lock:
                retired_ocr._config_generation += 1
                ocr_limiter = retired_ocr._limiter
            ocr_limiter.wake_waiters()

    def private_config(self) -> dict[str, str]:
        """Coherent settings for provider requests and the private config file."""
        with self._lock:
            return {"baseUrl": self.base_url, "apiKey": self._api_key,
                    "defaultModel": self.default_model, "defaultReasoningEffort": self.default_reasoning_effort,
                    **({"ocrMode": self.ocr_mode} if self.ocr_mode != "off" else {}),
                    **({"ocrBaseUrl": self.ocr_base_url} if self.ocr_base_url else {}),
                    **({"ocrApiKey": self._ocr_api_key} if self._ocr_api_key else {}),
                    **({"ocrModel": self.ocr_model} if self.ocr_model else {}),
                    **({"ocrReuseMainKey": "1"} if self.ocr_reuse_main_key else {}),
                    **({"reasoningFormat": self.reasoning_format} if self.reasoning_format != "auto" else {})}

    def resolve_ocr_client(self) -> OpenAICompatibleClient:
        """Share quota for the same credentials, even when the OCR model differs."""
        with self._lock:
            url = self.ocr_base_url or self.base_url
            key = self._ocr_api_key
            if not key and (url == self.base_url or self.ocr_reuse_main_key):
                key = self._api_key
            if (url, key) == (self.base_url, self._api_key):
                return self
            if self._ocr_client is None:
                self._ocr_client = OpenAICompatibleClient(
                    url, api_key=key, default_model=self.ocr_model or self.default_model,
                    timeout=self.timeout, max_rpm=self._explicit_max_rpm, max_tpm=self._explicit_max_tpm,
                    max_retries_429=self.max_retries_429, max_retries_transient=self.max_retries_transient,
                )
            return self._ocr_client

    def redact_catalog(self, models: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Catalog names and reasoning levels are untrusted provider output."""
        with self._lock:
            secrets = sorted((self._api_key, self._ocr_api_key), key=len, reverse=True)

        def clean(value: Any) -> Any:
            if isinstance(value, list):
                return [clean(item) for item in value]
            if isinstance(value, str):
                for key in secrets:
                    if key:
                        value = value.replace(key, "[redacted]")
            return value

        return [{k: clean(v) for k, v in model.items()} for model in models]

    def public_config(self, *, health: bool = False) -> dict[str, Any]:
        config = self.private_config()
        key, ocr_key = config.pop("apiKey"), config.pop("ocrApiKey", "")
        mode = config.get("ocrMode", "off")
        reuse = config.pop("ocrReuseMainKey", "") == "1"
        url = config["baseUrl"]
        ocr_url = config.get("ocrBaseUrl") or url
        using_main = bool(mode == "llm" and key and not ocr_key and (ocr_url == url or reuse))
        model = config.get("ocrModel", "") or (config["defaultModel"] if mode == "llm" else "")
        config.update(baseUrl=_public_url(url, health), ocrBaseUrl=_public_url(config.get("ocrBaseUrl", ""), health),
                      ocrMode=mode, ocrModel=config.get("ocrModel", ""), ocrEffectiveModel=model,
                      ocrEffectiveBaseUrl=_public_url(ocr_url, health))
        for secret in sorted((key, ocr_key), key=len, reverse=True):
            if secret:
                config = {k: v.replace(secret, "[redacted]") for k, v in config.items()}
        return {
            **config, "provider": "openai_compatible", "apiKeyPreview": _key_preview(key), "hasApiKey": bool(key),
            "configured": bool(config["defaultModel"] and (urlparse(url).hostname != "api.openai.com" or key)),
            "ocrReuseMainKey": reuse, "ocrHasApiKey": bool(ocr_key), "ocrApiKeyPreview": _key_preview(ocr_key),
            "ocrUsingMainKey": using_main,
            "ocrConfigured": mode == "tesseract" or bool(mode == "llm" and model and (
                urlparse(ocr_url).hostname != "api.openai.com" or ocr_key or using_main)),
        }

    def _snapshot_request(self, request: LLMRequest, *, stream: bool) -> tuple[Request, _RateLimiter, int, str, bool]:
        cache_key = request.prompt_cache_key.strip()[:64]
        with self._lock:
            config = {
                "baseUrl": self.base_url,
                "apiKey": self._api_key,
                "defaultModel": self.default_model,
                "defaultReasoningEffort": self.default_reasoning_effort,
                **({"reasoningFormat": self.reasoning_format} if self.reasoning_format != "auto" else {}),
            }
            limiter = self._limiter
            generation = self._config_generation
            send_cache_key = bool(cache_key) and self.base_url not in self._unsupported_cache_key_urls
        model = (request.model or config["defaultModel"]).strip()
        if not model:
            raise ValueError("LLM model must be specified")
        payload = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
            "max_tokens": request.max_tokens,
            "stream": stream,
        }
        if send_cache_key:
            payload["prompt_cache_key"] = cache_key
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        use_default = model == config["defaultModel"]
        effort = request.reasoning_effort
        if effort is None:
            effort = config["defaultReasoningEffort"] if use_default else ""
        mode = config.get("reasoningFormat", "auto") if use_default else "auto"
        fields = reasoning_fields(model, effort, mode)
        if fields:
            payload.update(fields)
        if not fields or (
            any(isinstance(m.content, list) for m in request.messages)
            and fields.get("reasoning_effort") in (None, "off", "none")
        ):
            payload["temperature"] = request.temperature
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(_provider_endpoint(config["baseUrl"], "/chat/completions"), data=data, headers=headers, method="POST")
        if config["apiKey"]:
            req.add_unredirected_header("Authorization", f"Bearer {config['apiKey']}")
        return req, limiter, generation, config["baseUrl"], send_cache_key

    def _build_request(self, request: LLMRequest, *, stream: bool) -> Request:
        req, *_ = self._snapshot_request(request, stream=stream)
        return req

    def _is_generation_stale(self, generation: int) -> bool:
        with self._lock:
            return self._config_generation != generation

    def _open_with_retry(self, request: LLMRequest, *, stream: bool) -> tuple[Any, Request, _RateLimiter, int]:
        http_req, limiter, generation, base_url, sent_cache_key = self._snapshot_request(request, stream=stream)
        est_tokens = _estimate_request_tokens(request)
        endpoint = http_req.full_url
        rate_limit_attempts = 0
        transient_attempts = 0

        def abort_check() -> bool:
            return self._is_generation_stale(generation)

        def on_limiter_wait(wait_sec: float) -> None:
            if wait_sec <= 0.0:
                _emit_status(request.status_callback, {"phase": "resumed"})
            else:
                _emit_status(
                    request.status_callback,
                    {"phase": "rate_limit_wait", "waitSeconds": round(wait_sec, 1)},
                )

        while True:
            res_id = limiter.acquire(
                endpoint,
                est_tokens,
                request.cancel_check,
                abort_check=abort_check,
                on_wait=on_limiter_wait if request.status_callback is not None else None,
            )
            try:
                if sent_cache_key:
                    with self._lock:
                        omit_cache_key = base_url in self._unsupported_cache_key_urls
                    if omit_cache_key:
                        http_req = _without_prompt_cache_key(http_req)
                        sent_cache_key = False
                if request.cancel_check is not None and request.cancel_check():
                    raise LLMCancelledError("LLM request cancelled")
                if abort_check():
                    limiter.release(res_id)
                    raise RuntimeError("LLM configuration changed while request was waiting")
                resp = (
                    _open_cancellable(http_req, self.timeout, request.cancel_check) if request.cancel_check is not None
                    else urlopen(http_req, timeout=self.timeout)
                )
                return resp, http_req, limiter, res_id
            except LLMCancelledError:
                limiter.release(res_id)
                raise
            except HTTPError as exc:
                limiter.release(res_id)
                if sent_cache_key and exc.code in (400, 422):
                    with exc:
                        rejects_cache_key = _rejects_prompt_cache_key(exc)
                    if rejects_cache_key:
                        with self._lock:
                            self._unsupported_cache_key_urls.add(base_url)
                        continue
                if exc.code == 429:
                    retry_after = _parse_retry_after(exc.headers)
                    delay = limiter.record_rate_limit(endpoint, rate_limit_attempts, retry_after)
                    if (
                        rate_limit_attempts < self.max_retries_429
                        and (retry_after is None or retry_after <= _MAX_RETRY_WAIT_SECONDS)
                        and not abort_check()
                    ):
                        exc.close()
                        rate_limit_attempts += 1
                        _emit_status(
                            request.status_callback,
                            {
                                "phase": "rate_limit",
                                "status": 429,
                                "attempt": rate_limit_attempts,
                                "maxRetries": self.max_retries_429,
                                "waitSeconds": round(delay, 1),
                                **({"retryAfter": round(retry_after, 1)} if retry_after is not None else {}),
                            },
                        )
                        _sleep_cancellable(delay, request.cancel_check, abort_check=abort_check)
                        continue
                    raise _provider_error(exc, http_req) from None
                if exc.code in _RETRYABLE_STATUSES and transient_attempts < self.max_retries_transient:
                    retry_after = _parse_retry_after(exc.headers)
                    if (retry_after is None or retry_after <= _MAX_RETRY_WAIT_SECONDS) and not abort_check():
                        exc.close()
                        delay = (
                            retry_after
                            if retry_after is not None
                            else min(15.0, (1.0 * (2 ** transient_attempts)) + random.uniform(0.1, 0.5))
                        )
                        transient_attempts += 1
                        _emit_status(
                            request.status_callback,
                            {
                                "phase": "retry",
                                "status": exc.code,
                                "attempt": transient_attempts,
                                "maxRetries": self.max_retries_transient,
                                "waitSeconds": round(delay, 1),
                            },
                        )
                        _sleep_cancellable(delay, request.cancel_check, abort_check=abort_check)
                        continue
                    raise _provider_error(exc, http_req) from None
                raise _provider_error(exc, http_req) from None
            except (URLError, TimeoutError, HTTPException, ConnectionError) as exc:
                limiter.release(res_id)
                if transient_attempts < self.max_retries_transient and not abort_check():
                    delay = min(10.0, (1.0 * (2 ** transient_attempts)) + random.uniform(0.1, 0.5))
                    transient_attempts += 1
                    _emit_status(
                        request.status_callback,
                        {
                            "phase": "retry",
                            "reason": "connection",
                            "attempt": transient_attempts,
                            "maxRetries": self.max_retries_transient,
                            "waitSeconds": round(delay, 1),
                        },
                    )
                    _sleep_cancellable(delay, request.cancel_check, abort_check=abort_check)
                    continue
                reason = exc.reason if isinstance(exc, URLError) else str(exc)
                raise RuntimeError(f"LLM connection failed: {reason}") from None

    def last_stream_meta(self) -> dict[str, Any]:
        info = getattr(self._stream_meta, "info", None)
        if not isinstance(info, dict):
            return {"finishReason": None, "sawReasoning": False}
        summary = dict(info)
        if "usage" in summary:
            summary["usage"] = dict(summary["usage"])
        return summary

    def complete(self, request: LLMRequest) -> LLMResponse:
        resp, http_req, limiter, res_id = self._open_with_retry(request, stream=False)
        prompt_est = _estimate_prompt_tokens(request)
        try:
            with resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (OSError, HTTPException, ValueError) as exc:
            # Keep the window entry because the upstream provider already accepted the request.
            raise RuntimeError(f"LLM response error: {exc}") from None
        raw_usage = raw.get("usage")
        usage = dict(raw_usage) if isinstance(raw_usage, Mapping) else {}
        total_tokens = _first_token_count(usage.get("total_tokens"))
        choices = raw.get("choices") or []
        if not choices:
            settled = total_tokens or max(64, prompt_est)
            limiter.record_success(res_id, settled)
            raise RuntimeError("LLM response contained no choices")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        content, block_reasoning = _extract_content_and_reasoning(message.get("content"))
        if not content:
            alt_text, alt_reasoning = _extract_content_and_reasoning(choice.get("text"))
            content = alt_text
            block_reasoning += alt_reasoning
        reasoning_chars = block_reasoning + _reasoning_field_chars(message)
        if total_tokens:
            settled = total_tokens
        else:
            settled = max(64, prompt_est + max(1, int((len(content) + reasoning_chars) / 2.0)))
        limiter.record_success(res_id, settled)
        return LLMResponse(
            content=content,
            model=str(raw.get("model") or json.loads(http_req.data)["model"]),
            usage=usage,
        )

    def stream(self, request: LLMRequest) -> Iterator[str]:
        stream_meta: dict[str, Any] = {"finishReason": None, "sawReasoning": False}
        self._stream_meta.info = stream_meta
        resp, _http_req, limiter, res_id = self._open_with_retry(request, stream=True)
        prompt_est = _estimate_prompt_tokens(request)
        streamed_chars = 0
        reasoning_chars = 0
        reported_tokens: int | None = None
        finish_reason: str | None = None
        saw_reasoning = False
        saw_delta_content = False
        headers = getattr(resp, "headers", None)
        content_type = str(headers.get("Content-Type") or "").lower() if headers is not None else ""

        def _consume_usage(usage: Any) -> None:
            nonlocal reported_tokens
            if isinstance(usage, Mapping):
                stream_meta["usage"] = extract_usage_summary(usage)
                total_tokens = _first_token_count(usage.get("total_tokens"))
                if total_tokens:
                    reported_tokens = total_tokens

        def _consume_json_body(raw_text: str) -> str:
            nonlocal finish_reason, saw_reasoning, reasoning_chars
            try:
                raw = json.loads(raw_text)
            except ValueError:
                return ""
            if not isinstance(raw, dict):
                return ""
            _consume_usage(raw.get("usage"))
            choices = raw.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                choice = choices[0]
                if isinstance(choice.get("finish_reason"), str):
                    finish_reason = choice["finish_reason"]
                message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                text, blk_r = _extract_content_and_reasoning(message.get("content"))
                if not text:
                    text, alt_r = _extract_content_and_reasoning(choice.get("text"))
                    blk_r += alt_r
                r_chars = blk_r + _reasoning_field_chars(message)
                if r_chars > 0:
                    saw_reasoning = True
                    reasoning_chars += r_chars
                return text
            return ""

        try:
            with resp:
                if "application/json" in content_type:
                    try:
                        body_text = resp.read().decode("utf-8", errors="replace")
                    except (OSError, HTTPException):
                        body_text = ""
                    text = _consume_json_body(body_text)
                    if text:
                        streamed_chars += len(text)
                        yield text
                else:
                    json_lines: list[str] | None = None
                    saw_any_line = False
                    for raw_line in resp:
                        if request.cancel_check is not None and request.cancel_check():
                            raise LLMCancelledError("LLM request cancelled")
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        if not saw_any_line:
                            saw_any_line = True
                            if line.startswith("{"):
                                json_lines = [line]
                                continue
                        if json_lines is not None:
                            json_lines.append(line)
                            continue
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if payload_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        _consume_usage(chunk.get("usage"))
                        choices = chunk.get("choices") or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        choice = choices[0]
                        if isinstance(choice.get("finish_reason"), str):
                            finish_reason = choice["finish_reason"]
                        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                        delta_text, delta_blk_r = _extract_content_and_reasoning(delta.get("content"))
                        if not delta_text:
                            alt_dt, alt_dr = _extract_content_and_reasoning(delta.get("text"))
                            delta_text = alt_dt
                            delta_blk_r += alt_dr
                        r_chars = delta_blk_r + _reasoning_field_chars(delta)
                        text = delta_text
                        if delta_text:
                            saw_delta_content = True
                        elif not saw_delta_content:
                            msg_text, msg_blk_r = _extract_content_and_reasoning(message.get("content"))
                            r_chars += msg_blk_r + _reasoning_field_chars(message)
                            text = msg_text
                        else:
                            r_chars += _reasoning_field_chars(message)
                        if r_chars > 0:
                            saw_reasoning = True
                            reasoning_chars += r_chars
                        if text:
                            streamed_chars += len(text)
                            yield text
                    if json_lines is not None:
                        text = _consume_json_body("\n".join(json_lines))
                        if text:
                            streamed_chars += len(text)
                            yield text
        finally:
            stream_meta.update(finishReason=finish_reason, sawReasoning=saw_reasoning)
            self._stream_meta.info = stream_meta
            if reported_tokens is not None and reported_tokens > 0:
                settled = reported_tokens
            else:
                settled = max(64, prompt_est + max(1, int((streamed_chars + reasoning_chars) / 2.0)))
            limiter.record_success(res_id, settled)
