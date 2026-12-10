"""Non-blocking post-ingest retrieval index refresh for SQLite-enabled wiki vaults."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

_REPO_REINDEX_SCRIPT = (
    Path(__file__).resolve().parent.parent.parent
    / ".agents"
    / "skills"
    / "llm-wiki-bootstrap"
    / "scripts"
    / "reindex_sqlite_operational.py"
)
_LOADED_REINDEX_MODULES: dict[str, Any] = {}


def _resolve_reindex_script(workspace_root: Path) -> Path | None:
    vault_local = workspace_root / "scripts" / "reindex_sqlite_operational.py"
    skill_local = (
        workspace_root
        / ".agents"
        / "skills"
        / "llm-wiki-bootstrap"
        / "scripts"
        / "reindex_sqlite_operational.py"
    )
    for candidate in (vault_local, skill_local, _REPO_REINDEX_SCRIPT):
        try:
            if candidate.is_file() and not candidate.is_symlink():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _load_reindex_module(script: Path) -> Any | None:
    key = str(script)
    cached = _LOADED_REINDEX_MODULES.get(key)
    if cached is not None:
        return cached
    scripts_dir = str(script.parent)
    added = False
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
        added = True
    try:
        mod_name = f"_doctology_reindex_sqlite_{abs(hash(key))}"
        spec = importlib.util.spec_from_file_location(mod_name, script)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        _LOADED_REINDEX_MODULES[key] = mod
        return mod
    finally:
        if added and scripts_dir in sys.path:
            try:
                sys.path.remove(scripts_dir)
            except ValueError:
                pass


def refresh_wiki_retrieval_index(workspace_root: Path) -> dict[str, Any]:
    """Refresh state/wiki_index.sqlite if the vault is SQLite-enabled.

    Never raises: returns a structured dict with status in {'refreshed', 'skipped', 'error'}.
    """
    root = Path(workspace_root).resolve()
    schema_path = root / "templates" / "llm-wiki-three-layer" / "sqlite_operational.schema.sql"
    try:
        if schema_path.is_symlink() or not schema_path.is_file():
            return {"status": "skipped", "reason": "sqlite_not_configured"}
    except OSError as exc:
        return {"status": "error", "error": str(exc)}

    script = _resolve_reindex_script(root)
    if script is None:
        return {"status": "skipped", "reason": "reindex_script_unavailable"}

    try:
        mod = _load_reindex_module(script)
        if mod is None:
            return {"status": "error", "error": "failed_to_load_reindex_module"}
        threshold = int(getattr(mod, "DEFAULT_CHUNK_THRESHOLD", 65536))
        page_count, chunk_count, db_path = mod.rebuild(root, threshold)
        rel_db = (
            db_path.resolve().relative_to(root).as_posix()
            if db_path.resolve().is_relative_to(root)
            else str(db_path)
        )
        return {
            "status": "refreshed",
            "pages": int(page_count),
            "chunks": int(chunk_count),
            "dbPath": rel_db,
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
