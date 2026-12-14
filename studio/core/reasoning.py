"""Reasoning controls for OpenAI-compatible chat endpoints.

Catalog data takes precedence over guesses based on model IDs. A format prefix
on a selected level preserves the wire protocol across chat, ingest and resume
without fetching the catalog again or persisting a provider's whole response.
"""
from __future__ import annotations

import re
from typing import Any


_QWEN_BUDGET = {"low": 1024, "medium": 4096, "high": 8192}
_INFERRED_EFFORTS = ("low", "medium", "high")
_LEVELS = {
    # Only explicit manual mode or an advertised catalog level offers max.
    "effort": (*_INFERRED_EFFORTS, "max"),
    "deepseek": ("off", "low", "high", "max"),
    "thinking": ("off", "on"),
    "qwen": ("off", "on", *_QWEN_BUDGET),
    "vllm": ("off", "on"),
    "off": (),
}


def validate_format(value: str) -> str:
    if isinstance(value, str):
        value = value.strip().lower()
        if value == "auto" or value in _LEVELS:
            return value
    raise ValueError("Invalid reasoningFormat")


def _infer(model_id: str) -> tuple[str, tuple[str, ...]]:
    # Accommodate namespaced and locally quantized models, but do not infer
    # hybrid controls for fixed-thinking, instruction-only or distilled models.
    name = model_id.lower().replace("_", "-")
    if re.search(r"(?<![a-z0-9])deepseek-?(?:v4|flash)(?![a-z0-9])", name):
        return "deepseek", _LEVELS["deepseek"]
    if re.search(r"(?<![a-z0-9])deepseek-?v3\.[12](?![a-z0-9])", name):
        return "thinking", _LEVELS["thinking"]
    if re.search(r"(?<![a-z0-9])qwen-(?:plus(?:-latest)?|flash)$", name):
        return "qwen", _LEVELS["qwen"]
    if re.search(r"(?<![a-z0-9])qwen-?[34](?![a-z0-9])", name):
        if re.search(r"\b(?:instruct|thinking|distill|coder|embedding|reranker|guard|asr|tts)\b", name):
            return "off", ()
        if re.search(r"qwen-?4-(?:max|35b-a3b)\b", name):
            return "effort", ("none", "low", "high", "xhigh")
        if re.search(r"qwen-?3\.(?:8-(?:max|flash|2\.4t-a95b|27b|omni-flash)|6-flash)\b", name):
            return "effort", ("none", "low", "medium", "xhigh")
        if re.search(r"qwen-?3\b", name):
            return "qwen", _LEVELS["qwen"]
    return "off", ()


def _catalog_levels(item: dict[str, Any], caps: dict[str, Any]) -> tuple[list[str], str]:
    default = item.get("default_reasoning_effort")
    for obj in (item, caps):
        for key in ("reasoning_efforts", "supported_reasoning_efforts", "reasoning_effort", "effort", "reasoning"):
            source = obj.get(key)
            if isinstance(source, dict):
                default = source.get("default_level") or source.get("default") or default
                source = source.get("supported_levels") or source.get("levels") or source.get("values")
            if not isinstance(source, list):
                continue
            levels = []
            for option in source:
                value = option.get("value") if isinstance(option, dict) else option
                if not isinstance(value, str):
                    continue
                value = value.strip().lower()
                # Colons are reserved for Studio's own protocol prefixes.
                if value and ":" not in value and value not in levels:
                    levels.append(value)
                    if isinstance(option, dict) and option.get("default") is True:
                        default = value
            if levels:
                return levels, default.strip().lower() if isinstance(default, str) else ""
    return [], default.strip().lower() if isinstance(default, str) else ""


def reasoning_profile(item: dict[str, Any], model_id: str, format_name: str = "auto") -> dict[str, Any]:
    """Return UI options for catalog entries, typed IDs, or explicit gateway settings."""
    mode = validate_format(format_name)
    default = ""
    if mode != "auto":
        levels = list(_LEVELS[mode])
    else:
        caps = item.get("capabilities")
        caps = caps if isinstance(caps, dict) else {}
        flags = [obj.get(key) for obj in (item, caps)
                 for key in ("supports_reasoning_effort", "supports_reasoning", "reasoning_effort", "reasoning")]
        levels, default = _catalog_levels(item, caps)
        inferred, fallback = _infer(model_id)
        if any(flag is False for flag in flags):
            levels = []
        elif levels:
            # DeepSeek's own catalog separates its mode switch from its effort
            # list. A gateway publishing ordinary effort levels owns its schema.
            if inferred == "deepseek" and isinstance(item.get("effort"), dict):
                mode = "deepseek"
                if not {"off", "none"}.intersection(levels):
                    levels.insert(0, "off")
            elif inferred != "off":
                mode = "effort"
        elif any(obj.get(key) is True for obj in (item, caps)
                 for key in ("supports_reasoning_effort", "reasoning_effort")):
            levels = list(_INFERRED_EFFORTS)
            if inferred != "off":
                mode = "effort"
        elif fallback:
            levels = list(fallback)
            mode = inferred
        elif any(flag is True for flag in flags) or re.search(
            r"(?<![a-z0-9])(?:o[134]|gpt-[56])(?![a-z0-9])", model_id, re.I
        ):
            levels = list(_INFERRED_EFFORTS)
    profile = {"supportsReasoningEffort": bool(levels), "reasoningEfforts": levels,
               "defaultReasoningEffort": default if default in levels else ""}
    if mode != "auto":
        profile["reasoningFormat"] = mode
    return profile


def reasoning_fields(model_id: str, effort: str, mode: str = "auto") -> dict[str, Any]:
    """Translate the selected level into exactly one provider's request fields."""
    level = effort.strip().lower()
    if not level or mode == "off":
        return {}
    if ":" in level:
        prefix, level = level.split(":", 1)
        mode = validate_format(prefix)
        if mode in {"auto", "off"} or not level or ":" in level:
            raise ValueError("Invalid reasoning selection")
    if mode == "auto":
        mode = _infer(model_id)[0]
        if mode == "off":
            # Preserve explicitly supplied OpenAI-compatible effort strings
            # for private aliases, including those without a model catalog.
            mode = "effort"
    if mode == "effort":
        return {"reasoning_effort": level}
    if mode == "deepseek":
        level = {"none": "off", "minimal": "low", "medium": "high", "xhigh": "high", "ultra": "max"}.get(level, level)
    if level not in _LEVELS[mode]:
        raise ValueError("Unsupported level for this reasoning format")
    enabled = level != "off"
    if mode == "vllm":
        return {"chat_template_kwargs": {"enable_thinking": enabled}}
    if mode == "qwen":
        fields: dict[str, Any] = {"enable_thinking": enabled}
        if level in _QWEN_BUDGET:
            fields["thinking_budget"] = _QWEN_BUDGET[level]
        return fields
    fields = {"thinking": {"type": "enabled" if enabled else "disabled"}}
    if mode == "deepseek" and enabled:
        fields["reasoning_effort"] = level
    return fields
