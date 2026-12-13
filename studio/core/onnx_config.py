"""Discover local embedding models and manage the vault's canonical retrieval settings."""
from __future__ import annotations

import argparse
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Any

from studio.core.retrieval import WikiBootstrapBinding
from studio.core.retrieval_refresh import refresh_wiki_retrieval_index


_SCHEMA = Path("templates/llm-wiki-three-layer/sqlite_operational.schema.sql")
_IGNORED_DIRS = {"node_modules", "__pycache__", "venv"}
_METADATA_BYTES = 1024 * 1024
_API_KEYS = {
    "model_path": "modelPath", "tokenizer_path": "tokenizerPath", "pooling": "pooling",
    "max_sequence_length": "maxSequenceLength", "batch_size": "batchSize",
    "output_index": "outputIndex", "query_prefix": "queryPrefix",
    "document_prefix": "documentPrefix", "pad_token_id": "padTokenId",
}


def _regular(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _metadata(directories: tuple[Path, ...], relative: str) -> dict:
    for directory in directories:
        path = directory / relative
        if path.parent.is_symlink() or not _regular(path):
            continue
        try:
            if path.stat().st_size > _METADATA_BYTES:
                continue
            with path.open("rb") as stream:
                data = stream.read(_METADATA_BYTES + 1)
            if len(data) <= _METADATA_BYTES:
                obj = json.loads(data)
                if isinstance(obj, dict):
                    return obj
        except (OSError, ValueError, RecursionError):
            continue
    return {}


def _model_folder(model: Path, tokenizer: Path | None) -> Path:
    directory = model.parent
    if directory.name.lower() == "onnx" or (tokenizer and tokenizer.parent == directory.parent):
        return directory.parent
    return directory


def _model_candidate(model: Path, root: Path) -> dict[str, Any] | None:
    try:
        file_info = model.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(file_info.st_mode):
        return None
    directory = model.parent
    tokenizer = next((path for path in (
        directory / "tokenizer.json", directory.parent / "tokenizer.json",
        directory / "tokenizer" / "tokenizer.json",
    ) if not path.parent.is_symlink() and _regular(path)), None)
    if tokenizer is None:
        return None
    folder = _model_folder(model, tokenizer)
    name = folder.name.lower()
    directories = (directory, directory.parent)
    pooling = _metadata(directories, "1_Pooling/config.json")
    config = _metadata(directories, "config.json")
    cls = pooling.get("pooling_mode_cls_token") is True and pooling.get("pooling_mode_mean_tokens") is not True
    length = config.get("max_position_embeddings")
    pad_id = config.get("pad_token_id")
    query_prefix, document_prefix = "", ""
    if "e5" in name:
        query_prefix, document_prefix = "query: ", "passage: "
    elif "nomic-embed" in name:
        query_prefix, document_prefix = "search_query: ", "search_document: "
    return {
        "name": " / ".join(model.relative_to(root).parts),
        "sizeBytes": file_info.st_size,
        "folderPath": str(folder), "modelPath": str(model), "tokenizerPath": str(tokenizer),
        "suggestedPooling": "cls" if cls or "bge" in name or "snowflake-arctic" in name else "attention_mask_mean",
        "suggestedMaxSequenceLength": min(1024, max(128, length)) if type(length) is int else 512,
        "suggestedPadTokenId": pad_id if type(pad_id) is int and pad_id >= 0 else None,
        "suggestedQueryPrefix": query_prefix, "suggestedDocumentPrefix": document_prefix,
        "quantized": any(tok in model.name.lower() for tok in ("quant", "int8", "uint8", "q4", "q8", "fp16", "bnb")),
    }


def scan_onnx_folder(folder_path: str | Path, *, max_depth: int = 3, max_models: int = 50) -> dict[str, Any]:
    if not isinstance(folder_path, (Path, str)) or not str(folder_path).strip():
        raise ValueError("모델 폴더 경로를 입력하세요.")
    try:
        selection = Path(folder_path).expanduser()
        if selection.is_symlink() or not selection.is_dir():
            raise ValueError("모델 폴더는 심볼릭 링크가 아닌 기존 디렉터리여야 합니다.")
        root = selection.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("모델 폴더를 열 수 없습니다.") from exc
    models = []
    truncated = False
    for visited, (current, dirs, files) in enumerate(os.walk(root, followlinks=False), 1):
        directory = Path(current)
        if len(directory.relative_to(root).parts) >= max_depth:
            dirs.clear()
        else:
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _IGNORED_DIRS
                             and not (directory / d).is_symlink())
        for filename in sorted(files):
            model = directory / filename
            if model.suffix.lower() != ".onnx":
                continue
            candidate = _model_candidate(model, root)
            if candidate is not None:
                if len(models) >= max_models:
                    truncated = True
                    break
                models.append(candidate)
        if visited >= 500 or truncated:
            truncated = True
            break
    models.sort(key=lambda m: (m["folderPath"], m["modelPath"]))
    return {"folderPath": str(root), "models": models, "truncated": truncated}


def _config_path(workspace_root: Path) -> Path:
    path = workspace_root / "state" / "retrieval_config.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("검색 설정 경로에 심볼릭 링크를 사용할 수 없습니다.")
    if path.exists() and not path.is_file():
        raise ValueError("검색 설정 경로는 일반 파일이어야 합니다.")
    return path


def _config_write_lock(root: Path):
    # SQLite-enabled vaults share their writer lock with the CLI and vector rebuilds.
    if _regular(root / _SCHEMA):
        mod = WikiBootstrapBinding._load_module(root)
        if mod:
            return mod.indexer.sqlite_write_lock(root)
    return nullcontext()


def load_onnx_config_state(workspace_root: Path) -> dict[str, Any]:
    _config_path(workspace_root)
    mod = WikiBootstrapBinding._load_module(workspace_root)
    status = WikiBootstrapBinding.probe_onnx_status(workspace_root)
    settings = mod.ONNX_SETTINGS if mod else {}
    overrides = {env: _API_KEYS[key] for key, (env, _) in settings.items()
                 if key in _API_KEYS and os.environ.get(env)}
    values = {key: default for key, (_, default) in settings.items()}
    if mod is not None:
        try:
            values = vars(mod.resolve_onnx_config(workspace_root, argparse.Namespace()))
        except (mod.SemanticLaneUnavailable, RecursionError):
            # The probe carries the resolver's diagnostic for malformed settings.
            pass
    config = {_API_KEYS[key]: values.get(key) for key in _API_KEYS}
    for key in ("modelPath", "tokenizerPath"):
        config[key] = str(config[key] or "")
    tokenizer = Path(config["tokenizerPath"]) if config["tokenizerPath"] else None
    folder = _model_folder(Path(config["modelPath"]), tokenizer) if config["modelPath"] else None
    config["folderPath"] = str(folder) if folder else ""
    return {**config, "configured": status["modelConfigured"], "envOverrides": overrides, "status": status,
            "sqliteConfigured": (workspace_root / _SCHEMA).is_file()}


def _artifact(root: Path, value: Any, suffix: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 경로를 입력하세요.")
    try:
        path = root / Path(value).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"{key} 경로를 확인하세요.") from exc
    if path.suffix.lower() != suffix or not _regular(path) or any(p.is_symlink() for p in path.parents):
        raise ValueError(f"{key} 경로에는 실제 {suffix} 파일이 필요합니다.")
    return str(path.resolve(strict=True))


def _integer(payload: dict[str, Any], key: str, default: int, minimum: int, maximum: int | None = None) -> int:
    value = payload.get(key, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum}..{maximum}" if maximum is not None else f"{minimum} 이상"
        raise ValueError(f"{key} 값은 정수여야 합니다 (허용 범위 {bounds}).")
    return value


def save_onnx_config(workspace_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    path = _config_path(workspace_root)
    pooling = payload.get("pooling", "attention_mask_mean")
    if pooling not in ("attention_mask_mean", "cls"):
        raise ValueError("pooling 값은 attention_mask_mean 또는 cls여야 합니다.")
    config = {
        "model_path": _artifact(workspace_root, payload.get("modelPath"), ".onnx", "modelPath"),
        "tokenizer_path": _artifact(workspace_root, payload.get("tokenizerPath"), ".json", "tokenizerPath"),
        "pooling": pooling,
        "max_sequence_length": _integer(payload, "maxSequenceLength", 512, 1, 8192),
        "batch_size": _integer(payload, "batchSize", 16, 1, 128),
        "output_index": _integer(payload, "outputIndex", 0, 0),
        "pad_token_id": None if payload.get("padTokenId") is None else _integer(payload, "padTokenId", 0, 0),
    }
    for key in ("query_prefix", "document_prefix"):
        prefix = payload.get(_API_KEYS[key], "")
        if not isinstance(prefix, str):
            raise ValueError(f"{_API_KEYS[key]} 값은 문자열이어야 합니다.")
        config[key] = prefix
    with _config_write_lock(workspace_root):
        path.parent.mkdir(exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".retrieval_config-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(config, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return load_onnx_config_state(workspace_root)


def clear_onnx_config(workspace_root: Path) -> dict[str, Any]:
    path = _config_path(workspace_root)
    with _config_write_lock(workspace_root):
        path.unlink(missing_ok=True)
        return load_onnx_config_state(workspace_root)


def rebuild_onnx_vectors(workspace_root: Path) -> dict[str, Any]:
    if not (workspace_root / _SCHEMA).is_file():
        return {"status": "skipped", "reason": "sqlite_not_configured",
                "error": "이 워크스페이스에는 SQLite 검색 스키마가 구성되어 있지 않습니다."}
    try:
        _config_path(workspace_root)
        status = WikiBootstrapBinding.probe_onnx_status(workspace_root)
        if not status["packages"]["allReady"]:
            missing = [k for k in ("onnx", "onnxruntime", "tokenizers", "numpy") if not status["packages"].get(k)]
            return {"status": "error", "error": "필요한 패키지: " + ", ".join(missing)}
        if not status["modelPresent"]:
            return {"status": "error", "error": f"ONNX 모델과 토크나이저 설정을 확인하세요. ({status['reason']})"}
        t0 = time.monotonic()
        refresh = refresh_wiki_retrieval_index(workspace_root)
        if refresh["status"] != "refreshed":
            return {"status": "error", "error": refresh.get("error") or refresh["reason"]}
        mod = WikiBootstrapBinding._load_module(workspace_root)
        with mod.indexer.sqlite_write_lock(workspace_root):
            mod.require_ready(workspace_root)
            with (closing(mod.semantic_provider(argparse.Namespace(), workspace_root)) as provider,
                  closing(mod.open_writable_index(workspace_root)) as connection):
                model = provider.model_path.name
                result = mod.persist_embeddings(connection, provider, provider.model_identity,
                                                provider.tokenizer_identity, provider.preprocessing_identity)
            return {"status": "ready", "pages": refresh["pages"], "chunks": refresh["chunks"],
                    "vectors": result["embedded_chunks"] + result["reused_chunks"],
                    "dimensions": result["dimensions"], "model": model,
                    "durationMs": round((time.monotonic() - t0) * 1000),
                    "onnx": load_onnx_config_state(workspace_root)}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
