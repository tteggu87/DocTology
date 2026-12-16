"""HTTP route handlers for LLM and ONNX model settings."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from studio.api.intake import _server_attr
from studio.core.llm import CallableLLMClient, LLMClient, OpenAICompatibleClient
from studio.core.onnx_config import (
    get_onnx_reindex_status,
    load_onnx_config_state,
    rebuild_onnx_vectors,
    refresh_lexical_fts,
    save_onnx_config,
    scan_onnx_folder,
)
from studio.core.reasoning import reasoning_profile

if TYPE_CHECKING:
    from studio.api.server import StudioServerApp


def _requested_reasoning_effort(body: dict[str, Any]) -> str | None:
    effort = body.get("reasoningEffort")
    return None if effort is None else str(effort)


def _llm_health(client: LLMClient) -> dict[str, Any]:
    provider, model, base_url, configured = "unconfigured", "", "", False
    effort, has_key = "", False
    ocr = {}
    if isinstance(client, OpenAICompatibleClient):
        config = client.public_config(health=True)
        if config["ocrMode"] != "off":
            ocr = {key: config[key] for key in ("ocrMode", "ocrEffectiveModel", "ocrConfigured")}
        provider, model = "openai-compatible", config["defaultModel"]
        base_url = config["baseUrl"]
        configured = config["configured"]
        effort, has_key = config["defaultReasoningEffort"], config["hasApiKey"]
    elif isinstance(client, CallableLLMClient):
        provider, model, configured = "callable", client._model, callable(client._handler)
    return {
        **ocr,
        "provider": provider,
        "defaultModel": model,
        "baseUrl": base_url,
        "configured": configured,
        "defaultReasoningEffort": effort,
        "hasApiKey": has_key,
    }


def _send_llm_models(handler: Any, app: "StudioServerApp", body: dict[str, Any]) -> None:
    try:
        handler._send_json(app.model_catalog(body))
    except ValueError as exc:
        handler._send_json({"ok": False, "error": str(exc)}, code=400)
    except RuntimeError as exc:
        handler._send_json({"ok": False, "error": str(exc)}, code=502)


def handle_settings_get(handler: Any, app: "StudioServerApp", route: str) -> bool:
    if route == "/api/v2/llm/config":
        handler._send_json(app.llm_config())
        return True
    if route == "/api/v2/llm/models":
        _send_llm_models(handler, app, {})
        return True
    if route == "/api/v2/onnx/config":
        try:
            handler._send_json(load_onnx_config_state(app.workspace_root))
        except (OSError, ValueError) as exc:
            handler._send_json({"error": str(exc)}, code=400)
        return True
    if route == "/api/v2/onnx/reindex/status":
        if app.mode != "wiki":
            handler._send_json({"error": "ONNX settings require wiki mode"}, code=403)
            return True
        handler._send_json(get_onnx_reindex_status(app.workspace_root))
        return True
    return False


def handle_settings_post(handler: Any, app: "StudioServerApp", route: str) -> bool:
    if route == "/api/v2/retrieval/refresh-fts":
        if app.mode != "wiki":
            handler.close_connection = True
            handler._send_json({"error": "FTS refresh requires wiki mode"}, code=403)
            return True
        body = handler._read_json_body()
        if body is None:
            return True
        if body.get("expectedRoot") is None:
            handler._send_json({"error": "expectedRoot is required"}, code=400)
            return True
        try:
            handler._send_json(refresh_lexical_fts(app.workspace_root))
        except (OSError, ValueError) as exc:
            handler._send_json({"error": str(exc)}, code=400)
        return True

    if route in {"/api/v2/onnx/config", "/api/v2/onnx/reindex", "/api/v2/onnx/scan-folder"}:
        if app.mode != "wiki":
            handler.close_connection = True
            handler._send_json({"error": "ONNX settings require wiki mode"}, code=403)
            return True
        body = handler._read_json_body()
        if body is None:
            return True
        rebuild_fn = _server_attr("rebuild_onnx_vectors", rebuild_onnx_vectors)
        try:
            if route.endswith("/scan-folder"):
                handler._send_json(scan_onnx_folder(body.get("folderPath", "")))
                return True
            if body.get("expectedRoot") is None:
                handler._send_json({"error": "expectedRoot is required"}, code=400)
                return True
            if route.endswith("/reindex"):
                if "passages" in body:
                    if type(body["passages"]) is not bool:
                        raise ValueError("passages must be a boolean")
                    handler._send_json(rebuild_fn(app.workspace_root, passages=body["passages"]))
                    return True
                handler._send_json(rebuild_fn(app.workspace_root))
                return True
            handler._send_json(save_onnx_config(app.workspace_root, body))
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
        except RuntimeError as exc:
            handler._send_json({"error": str(exc)}, code=409)
        except OSError as exc:
            handler._send_json({"error": str(exc)}, code=500)
        return True

    if route == "/api/v2/llm/reasoning":
        # Local only. A company gateway may not expose a model catalog.
        body = handler._read_json_body()
        if body is None:
            return True
        model_id = body.get("model")
        if not isinstance(model_id, str) or not model_id.strip():
            handler._send_json({"error": "model is required"}, code=400)
            return True
        try:
            profile = reasoning_profile({}, model_id.strip(), body.get("reasoningFormat", "auto"))
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True
        handler._send_json(profile)
        return True

    if route in {"/api/v2/llm/config", "/api/v2/llm/models"}:
        body = handler._read_json_body(allow_empty=route.endswith("/models"))
        if body is None:
            return True
        if route.endswith("/models"):
            _send_llm_models(handler, app, body)
            return True
        try:
            config = app.configure_llm(body)
        except ValueError as exc:
            handler._send_json({"error": str(exc)}, code=400)
            return True
        except PermissionError:
            if app.mode != "wiki":
                handler._send_json({"error": "Project mode requires persist=false"}, code=403)
            else:
                handler._send_json({"error": "Cannot save workspace LLM settings"}, code=500)
            return True
        except OSError:
            handler._send_json({"error": "Cannot save workspace LLM settings"}, code=500)
            return True
        handler._send_json(config)
        return True

    return False
