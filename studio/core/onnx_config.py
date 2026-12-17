"""Discover local embedding models and manage the vault's canonical retrieval settings."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import runpy
import time
from typing import Any, Callable

from studio.core.model_preferences import FILENAME, preferences, profile_name, write_json
from studio.core.retrieval import WikiBootstrapBinding, _linked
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
    if _linked(path.parent) or _linked(path):
        raise ValueError("검색 설정 경로에 심볼릭 링크를 사용할 수 없습니다.")
    if path.exists() and not path.is_file():
        raise ValueError("검색 설정 경로는 일반 파일이어야 합니다.")
    return path


_PREFERENCE_LOCK = threading.RLock()


@contextmanager
def _config_write_lock(root: Path):
    with _PREFERENCE_LOCK, _index_lock(root):
        yield


def _index_lock(root: Path):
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
    saved = preferences(workspace_root)
    profiles = [{"name": name, **{v: settings.get(k) for k, v in _API_KEYS.items()}}
                for name, settings in sorted(saved["profiles"].items())]
    return {**config, "activeProfile": status.get("activeProfile"), "disabled": saved["disabled"],
            "profiles": profiles, "configured": status["modelConfigured"], "envOverrides": overrides, "status": status,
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


def _validated_config(workspace_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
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
    return config


def save_onnx_config(workspace_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Write named settings and the compatible active model under the workspace lock."""
    path = _config_path(workspace_root)
    catalog = path.with_name(FILENAME)
    save_only = payload.get("saveOnly", False)
    if type(save_only) is not bool or (save_only and "profileName" not in payload):
        raise ValueError("프로필만 저장하려면 이름이 필요합니다.")
    actions = [k for k in ("activateProfile", "deleteProfile", "disabled", "clear") if k in payload]
    if len(actions) > 1 or (actions and ("profileName" in payload or "modelPath" in payload)):
        raise ValueError("한 번에 한 가지 모델 작업만 요청하세요.")
    with _config_write_lock(workspace_root):
        saved = preferences(workspace_root)
        updated = {**saved, "profiles": dict(saved["profiles"])}
        profiles = updated["profiles"]
        config = None
        if "disabled" in actions:
            if type(payload["disabled"]) is not bool:
                raise ValueError("disabled must be a boolean")
            updated["disabled"] = payload["disabled"]
        elif "clear" in actions:
            if payload["clear"] is not True:
                raise ValueError("clear must be true")
            updated["active"] = None
        elif "deleteProfile" in actions:
            name = profile_name(payload["deleteProfile"])
            if name not in profiles:
                raise ValueError("저장된 프로필이 없습니다.")
            del profiles[name]
            if updated["active"] == name:
                updated["active"] = None
        else:
            if "activateProfile" in actions:
                name = profile_name(payload["activateProfile"])
                if name not in profiles:
                    raise ValueError("저장된 프로필이 없습니다.")
                payload = {v: profiles[name].get(k) for k, v in _API_KEYS.items()}
            else:
                name = profile_name(payload["profileName"]) if "profileName" in payload else None
            config = _validated_config(workspace_root, payload)
            if name:
                profiles[name] = config
            if save_only:
                if name == saved["active"]:
                    raise ValueError("적용 중인 프로필과 다른 이름을 입력하세요.")
                config = None
            else:
                updated.update(active=name, disabled=False)

        existed = catalog.exists()
        if updated != saved:
            write_json(catalog, updated)
        try:
            if "clear" in actions:
                path.unlink(missing_ok=True)
            elif config is not None:
                write_json(path, config)
        except Exception:
            if updated != saved:
                if existed:
                    write_json(catalog, saved)
                else:
                    catalog.unlink(missing_ok=True)
            raise
    if "disabled" in actions and payload.get("disabled") is True:
        # Ensure raw keyword FTS is fresh immediately when switching to keyword-only mode.
        try:
            WikiBootstrapBinding.refresh_raw_fts_index(workspace_root)
        except Exception:
            pass
    return load_onnx_config_state(workspace_root)


def refresh_lexical_fts(workspace_root: Path) -> dict[str, Any]:
    """Rebuild lexical SQLite FTS indexes (raw + wiki) without requiring ONNX embeddings."""
    root = Path(workspace_root).resolve()
    raw_refresh = WikiBootstrapBinding.refresh_raw_fts_index(root)
    wiki_refresh: dict[str, Any] = {"status": "skipped", "reason": "sqlite_not_configured"}
    schema = root / _SCHEMA
    if not _linked(schema) and schema.is_file():
        mod = WikiBootstrapBinding._load_module(root)
        if mod is None:
            wiki_refresh = {"status": "error", "error": "retrieval_binding_unavailable"}
        else:
            try:
                pages, chunks, _ = mod.indexer.rebuild(root, mod.indexer.DEFAULT_CHUNK_THRESHOLD)
                wiki_refresh = {
                    "status": "refreshed",
                    "pages": pages,
                    "chunks": chunks,
                    "dbPath": "state/wiki_index.sqlite",
                }
            except Exception as exc:
                wiki_refresh = {"status": "error", "error": str(exc)}
    ok = raw_refresh.get("status") != "error" and wiki_refresh.get("status") != "error"
    return {
        "status": "refreshed" if ok else "error",
        "rawIndexRefresh": raw_refresh,
        "wikiIndexRefresh": wiki_refresh,
    }


def clear_onnx_config(workspace_root: Path) -> dict[str, Any]:
    return save_onnx_config(workspace_root, {"clear": True})


def _check_index_paths(root: Path) -> Path:
    """Reject redirected inputs and outputs before touching a previously unindexed vault."""
    if _linked(root / "wiki") or not (root / "wiki").is_dir():
        raise ValueError("위키 작업 폴더가 필요합니다.")
    schema = root
    for part in _SCHEMA.parts:
        schema /= part
        if _linked(schema):
            raise ValueError("색인 경로에 심볼릭 링크를 사용할 수 없습니다.")
    if schema.exists() and (not schema.is_file() or not schema.stat().st_size):
        raise ValueError(f"기존 검색 스키마 파일을 확인하세요. {_SCHEMA}")
    state = root / "state"
    if _linked(state) or any(_linked(state / name) for name in (
        "retrieval.lock", "wiki_index.sqlite", "wiki_index.sqlite-wal", "wiki_index.sqlite-shm",
        "wiki_index.sqlite-journal",
    )):
        raise ValueError("검색 색인에 연결된 경로를 사용할 수 없습니다.")
    return schema


def _ensure_schema(root: Path) -> bool:
    """Initialize only a missing schema, coordinating with CLI mode changes and other first runs."""
    schema = _check_index_paths(root)
    if schema.is_file():
        return False
    scripts = Path(__file__).resolve().parents[2] / ".agents/skills/llm-wiki-bootstrap/scripts"
    lock = runpy.run_path(str(scripts / "vault_config_lock.py"))["retrieval_lock"]
    with lock(root):
        if _check_index_paths(root).is_file():
            return False
        sql = runpy.run_path(str(scripts / "bootstrap_llm_wiki.py"))["sqlite_operational_schema_sql"]()
        schema.parent.mkdir(parents=True, exist_ok=True)
        # Publish a complete SQL file even if Studio exits during the first write.
        fd, name = tempfile.mkstemp(dir=schema.parent, prefix=".schema-")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(sql)
            if _check_index_paths(root).is_file():
                return False
            os.replace(temp, schema)
        finally:
            temp.unlink(missing_ok=True)
        return True


_REINDEX_LOCK = threading.RLock()
_REINDEX_PROGRESS: dict[str, dict[str, Any]] = {}
_REINDEX_WRITERS: dict[str, threading.Lock] = {}
_Progress = Callable[[dict[str, Any]], None]
_Refresh = Callable[[_Progress], dict[str, Any]]
_PENDING_REFRESHES: dict[str, _Refresh | None] = {}
_QUEUED_LABEL = "원문 벡터 색인 대기 중"


def _progress_key(workspace_root: Path) -> str:
    try:
        return str(Path(workspace_root).resolve())
    except OSError:
        return str(workspace_root)


def _set_reindex_progress(root_key: str, started: float, **fields: Any) -> None:
    completed = fields.get("completed")
    total = fields.get("total")
    percent = None
    if isinstance(completed, int) and isinstance(total, int) and total > 0:
        percent = max(0, min(100, round(completed * 100 / total)))
    entry = {
        "running": bool(fields.get("running", True)),
        "stage": str(fields.get("stage", "prepare")),
        "stageIndex": int(fields.get("stageIndex", 0) or 0),
        "stageTotal": int(fields.get("stageTotal", 0) or 0),
        "label": str(fields.get("label", "")),
        "completed": int(completed or 0),
        "total": total if isinstance(total, int) and total >= 0 else None,
        "percent": percent,
        "embedded": fields.get("embedded"),
        "reused": fields.get("reused"),
        "_started": started,
        "elapsedMs": round((time.monotonic() - started) * 1000),
    }
    with _REINDEX_LOCK:
        _REINDEX_PROGRESS[root_key] = entry


def get_onnx_reindex_status(workspace_root: Path) -> dict[str, Any]:
    root_key = _progress_key(workspace_root)
    with _REINDEX_LOCK:
        entry = _REINDEX_PROGRESS.get(root_key)
        if not entry or (not entry["running"] and _PENDING_REFRESHES.get(root_key) is not None):
            queued = _PENDING_REFRESHES.get(root_key) is not None
            return {
                "running": queued, "stage": "queued" if queued else "idle", "stageIndex": 0, "stageTotal": 0,
                "label": _QUEUED_LABEL if queued else "", "completed": 0, "total": None, "percent": None, "elapsedMs": 0,
            }
        snapshot = {k: v for k, v in entry.items() if k != "_started"}
        if snapshot["running"]:
            snapshot["elapsedMs"] = round((time.monotonic() - entry["_started"]) * 1000)
        return snapshot


def _reindex_writer(root_key: str):
    with _REINDEX_LOCK:
        if root_key not in _REINDEX_WRITERS:
            _REINDEX_WRITERS[root_key] = threading.Lock()
        return _REINDEX_WRITERS[root_key]


def onnx_reindex_writer(workspace_root: Path):
    return _reindex_writer(_progress_key(workspace_root))


def queue_onnx_refresh(workspace_root: Path, refresh: _Refresh) -> None:
    """Serialize intake refreshes with manual reindex, coalescing pending work per workspace."""
    root_key = _progress_key(workspace_root)

    def run() -> None:
        writer = _reindex_writer(root_key)
        while True:
            with writer:
                with _REINDEX_LOCK:
                    pending = _PENDING_REFRESHES[root_key]
                    if pending is None:
                        del _PENDING_REFRESHES[root_key]
                        return
                    _PENDING_REFRESHES[root_key] = None
                    started = time.monotonic()
                    _set_reindex_progress(root_key, started, stage="prepare", label="원문 벡터 색인 준비 중")

                def progress(payload: dict[str, Any]) -> None:
                    _set_reindex_progress(root_key, started, **payload)

                try:
                    result = pending(progress)
                    stage = {"ready": "done", "empty": "done", "off": "skipped"}.get(result.get("status"), "error")
                except Exception:
                    stage = "error"
                labels = {"done": "원문 벡터 생성 완료", "skipped": "임베딩이 꺼져 있습니다.", "error": "원문 벡터 생성 실패"}
                with _REINDEX_LOCK:
                    prev = _REINDEX_PROGRESS[root_key]
                    total = prev["total"]
                    _set_reindex_progress(
                        root_key, started, running=False, stage=stage, label=labels[stage],
                        stageIndex=prev["stageIndex"], stageTotal=prev["stageTotal"],
                        completed=total if stage == "done" and total is not None else prev["completed"],
                        total=total, embedded=prev["embedded"], reused=prev["reused"],
                    )

    with _REINDEX_LOCK:
        active = root_key in _PENDING_REFRESHES
        _PENDING_REFRESHES[root_key] = refresh
        if active:
            return
        started = time.monotonic()
        if not _REINDEX_PROGRESS.get(root_key, {}).get("running"):
            _set_reindex_progress(root_key, started, stage="queued", label=_QUEUED_LABEL)
        try:
            threading.Thread(target=run, name="studio-onnx-refresh", daemon=True).start()
        except RuntimeError:
            del _PENDING_REFRESHES[root_key]
            if _REINDEX_PROGRESS.get(root_key, {}).get("stage") == "queued":
                _set_reindex_progress(root_key, started, running=False, stage="error", label="원문 벡터 생성 실패")
            raise


def rebuild_onnx_vectors(workspace_root: Path, *, passages: bool | None = None) -> dict[str, Any]:
    root_key = _progress_key(workspace_root)
    with _reindex_writer(root_key):
        return _rebuild_onnx_vectors(workspace_root, root_key, passages=passages)


def _rebuild_onnx_vectors(workspace_root: Path, root_key: str, *, passages: bool | None) -> dict[str, Any]:
    t0 = time.monotonic()
    final_stage = "error"
    final_label = "벡터 생성 실패"
    try:
        _set_reindex_progress(root_key, t0, running=True, stage="prepare", label="모델 및 검색 색인 준비 중",
                              completed=0, total=None)
        _config_path(workspace_root)
        # Environment-provided models have no saved retrieval_config.json.
        # Probe the effective settings before deciding whether to initialize SQLite.
        status = WikiBootstrapBinding.probe_onnx_status(workspace_root)
        if status["state"] == "disabled":
            final_stage, final_label = "skipped", "임베딩이 꺼져 있습니다."
            return {"status": "skipped", "reason": "embeddings_disabled", "error": "임베딩이 꺼져 있습니다."}
        if status["reason"] == "onnx_not_configured":
            return {"status": "error", "reason": "onnx_not_configured",
                    "error": "모델과 토크나이저를 선택해 ‘저장 및 적용’을 누르거나 저장된 프로필을 적용하세요."}
        if not status["packages"]["allReady"]:
            missing = [k for k in ("onnx", "onnxruntime", "tokenizers", "numpy") if not status["packages"].get(k)]
            return {"status": "error", "error": "필요한 패키지: " + ", ".join(missing)}
        if not status["modelPresent"]:
            return {"status": "error", "error": f"ONNX 모델과 토크나이저 설정을 확인하세요. ({status['reason']})"}
        created = _ensure_schema(workspace_root)
        t0 = time.monotonic()
        refresh = refresh_wiki_retrieval_index(
            workspace_root,
            passages=passages,
            on_progress=lambda payload: _set_reindex_progress(root_key, t0, running=True, **payload),
        )
        if refresh["status"] != "refreshed":
            return {"status": "error", "error": refresh.get("error") or refresh["reason"]}
        if refresh["semanticStatus"] == "empty":
            final_stage, final_label = "skipped", "색인할 문서가 없습니다."
            return {"status": "skipped", "reason": "no_indexable_documents", "schemaCreated": created,
                    "error": "검색 색인을 준비했습니다. 위키 파일 추가에서 원문을 추가하세요."}
        if refresh["semanticStatus"] != "ready":
            return {"status": "error", "error": refresh["semanticReason"] or "semantic_index_not_ready"}
        details = refresh.get("passages")
        if details and "error" in details:
            return {"status": "error", "error": "기본 색인 완료, 긴 문서 색인 실패 · " + details["error"]}
        extra = refresh.get("extra") or {}
        if extra.get("overflow"):
            details = dict(details or {}, windows=(details or {}).get("windows", 0) +
                           extra["windows"] - extra["documents"])
        final_stage, final_label = "done", "벡터 생성 완료"
        return {"status": "ready", "schemaCreated": created, "passages": details, "extra": extra,
                "pages": refresh["pages"], "chunks": refresh["chunks"],
                "vectors": refresh["embedded"] + refresh["reused"], "dimensions": refresh["dimensions"],
                "model": status["model"], "durationMs": round((time.monotonic() - t0) * 1000),
                "onnx": load_onnx_config_state(workspace_root)}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    finally:
        with _REINDEX_LOCK:
            prev = _REINDEX_PROGRESS.get(root_key) or {}
        _set_reindex_progress(
            root_key, t0, running=False, stage=final_stage,
            stageIndex=prev.get("stageIndex", 0), stageTotal=prev.get("stageTotal", 0),
            label=final_label,
            completed=prev.get("total") if final_stage == "done" and prev.get("total") is not None else prev.get("completed", 0),
            total=prev.get("total"),
        )
