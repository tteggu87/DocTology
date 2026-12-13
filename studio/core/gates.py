"""Pure-Python verification gates and llm-wiki-loop skill binding for Studio v2."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
from typing import Any

from studio.core import extractors

try:
    import fcntl as _fcntl
except ModuleNotFoundError:  # Windows
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ModuleNotFoundError:  # POSIX
    _msvcrt = None

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_H1_RE = re.compile(r"^#\s+\S+", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class GateResult:
    passed: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "checks": dict(self.checks),
        }


class LoopSkillBinding:
    """One-way adapter binding to the bundled .agents/skills/llm-wiki-loop skill."""

    def __init__(self, repo_root: Path | None = None) -> None:
        self.repo_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else Path(__file__).resolve().parent.parent.parent
        )
        self.skill_root = self.repo_root / ".agents" / "skills" / "llm-wiki-loop"
        self.entrypoint = self.skill_root / "scripts" / "wiki_loop.py"
        self._loop: Any = None
        self._workflow: Any = None
        self._batch: Any = None

    @property
    def available(self) -> bool:
        return self.entrypoint.is_file()

    def _ensure_loaded(self) -> None:
        if self._loop is not None:
            return
        if not self.entrypoint.is_file():
            raise RuntimeError(f"Bundled llm-wiki-loop entrypoint not found: {self.entrypoint}")
        spec = importlib.util.spec_from_file_location("studio_v2_loop_backend", self.entrypoint)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load llm-wiki-loop module from {self.entrypoint}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._loop = module
        self._workflow = module.workflow
        self._batch = module.load_sibling("wiki_batch")

    @property
    def workflow(self) -> Any:
        self._ensure_loaded()
        return self._workflow

    @property
    def batch(self) -> Any:
        self._ensure_loaded()
        return self._batch


_DEFAULT_BINDING = LoopSkillBinding()


def file_digest(path: Path) -> str:
    """Compute canonical sha256:<hex> digest, delegating to llm-wiki-loop when available."""
    if _DEFAULT_BINDING.available:
        return str(_DEFAULT_BINDING.workflow.file_digest(path))
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def canonical_digest(payload: Any) -> str:
    if _DEFAULT_BINDING.available:
        return str(_DEFAULT_BINDING.workflow.canonical_digest(payload))
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _check_no_symlinks_under(root: Path, rel_parts: tuple[str, ...]) -> Path:
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlinked path component is forbidden: {cur}")
    return cur


def validate_source_path(workspace_root: Path, rel_path: str) -> tuple[Path, str]:
    root = Path(workspace_root).resolve()
    raw = Path(rel_path)
    candidate = raw if raw.is_absolute() else (root / raw)
    try:
        rel_parts = candidate.relative_to(root).parts
    except ValueError:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Source path escapes workspace root: {rel_path}")
        rel_parts = resolved.relative_to(root).parts
    checked = _check_no_symlinks_under(root, rel_parts)
    resolved = checked.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Source path escapes workspace root: {rel_path}")
    if not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: {rel_path}")
    return resolved, resolved.relative_to(root).as_posix()


def validate_wiki_target_path(workspace_root: Path, rel_path: str) -> tuple[Path, str]:
    """Validate that a target wiki path stays inside wiki/, has no symlinks, and ends with .md."""
    root = Path(workspace_root).resolve()
    normalized = str(rel_path).replace("\\", "/").lstrip("/")
    if not normalized.startswith("wiki/") or not normalized.endswith(".md"):
        raise ValueError(f"Wiki target path must be under wiki/ and end with .md: {rel_path!r}")
    parts = Path(normalized).parts
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe path traversal in wiki target: {rel_path!r}")
    checked = _check_no_symlinks_under(root, parts)
    resolved_parent = checked.parent.resolve()
    wiki_root = (root / "wiki").resolve()
    if not (resolved_parent == wiki_root or resolved_parent.is_relative_to(wiki_root)):
        raise ValueError(f"Wiki target escapes wiki/ directory: {rel_path!r}")
    return checked, "/".join(parts)


class WriterLock:
    """Short-lived exclusive writer lock held ONLY during apply -> gate -> seal."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.lock_dir = self.workspace_root / "state" / "studio_ingest"
        self.lock_path = self.lock_dir / ".writer.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        state_dir = self.workspace_root / "state"
        for check in (state_dir, self.lock_dir, self.lock_path):
            if check.is_symlink():
                raise ValueError(f"Writer lock path must not be a symlink: {check}")
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            elif _msvcrt is not None:
                _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            elif _msvcrt is not None:
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def __enter__(self) -> "WriterLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def check_extraction(workspace_root: Path, source: str) -> str | None:
    """A valid Markdown hash alone cannot establish complete source extraction."""
    if Path(source).suffix.lower() in extractors.CONVERTIBLE_SOURCE_EXTS:
        return f"extraction_required: {source} — 원본을 가져온 뒤 .extracted.md 파일을 선택하세요."
    try:
        issues = extractors.extraction_issues(workspace_root, source)
    except (OSError, ValueError) as exc:
        return f"source_unavailable: {source} ({exc})"
    if issues:
        return f"extraction_incomplete: {source} ({', '.join(issues)}) — 원본을 확인하고 다시 추출하세요."
    return None


def check_source_freshness(workspace_root: Path, source_hashes: dict[str, str]) -> list[str]:
    """Recheck both the exact ingest inputs and any originals they represent."""
    errors = []
    for source, expected in sorted(source_hashes.items()):
        try:
            path, relative = validate_source_path(workspace_root, source)
            digest = file_digest(path)
        except (OSError, ValueError) as exc:
            errors.append(f"source_unavailable: {source} ({exc})")
            continue
        if expected != digest:
            errors.append(f"stale_source: {relative} changed during run (expected {expected}, got {digest})")
        elif error := check_extraction(workspace_root, relative):
            errors.append(error)
    return errors


def check_target_freshness(
    workspace_root: Path,
    base_target_hashes: dict[str, str],
) -> list[str]:
    """Fail-closed optimistic lock check for existing wiki targets before apply."""
    root = Path(workspace_root).resolve()
    errors: list[str] = []
    for target_rel, expected_hash in sorted(base_target_hashes.items()):
        try:
            target_abs, norm_target = validate_wiki_target_path(root, target_rel)
        except ValueError as exc:
            errors.append(f"invalid_target_path: {target_rel} ({exc})")
            continue
        if expected_hash == "__absent__":
            if target_abs.exists():
                errors.append(f"stale_target: {norm_target} was created externally during run")
        else:
            if not target_abs.is_file():
                errors.append(f"stale_target: {norm_target} was deleted externally during run")
                continue
            live_hash = file_digest(target_abs)
            if live_hash != expected_hash:
                errors.append(
                    f"stale_target: {norm_target} changed during run (expected {expected_hash}, got {live_hash})"
                )
    return errors


_REPAIR_HINTS: dict[str, str] = {
    "missing_h1_heading": "Add a top-level Markdown H1 heading (`# Title`) at the beginning of the page (after YAML frontmatter if present).",
    "empty_wiki_page": "Populate the wiki page with structured Markdown content starting with `# Title`.",
    "unclosed_frontmatter": "Close the YAML frontmatter block with a matching `---` line before the `# Title` heading.",
    "broken_markdown_link": "Replace or remove the broken relative `.md` link so it points to an existing file under `wiki/`.",
    "unmapped_units": "Map every missing unit ID either by projecting into a valid wiki page or adding it to `omitted_units` with a concrete reason.",
    "unindexed_wiki_page": "Ensure the page is registered in `wiki/_meta/index.md`.",
}


def _has_unclosed_frontmatter(text: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        if line.strip() == "---":
            return False
    return True


def diagnose_gate_errors(errors: list[str]) -> list[dict[str, str]]:
    """Convert raw gate error strings into structured diagnostics with targeted repair hints."""
    diagnostics: list[dict[str, str]] = []
    for raw in errors:
        code, _, rest = raw.partition(":")
        code = code.strip()
        rest = rest.strip()
        target = ""
        if rest.startswith("wiki/"):
            target = rest.split(" ", 1)[0].rstrip(",)")
        diagnostics.append(
            {
                "code": code,
                "target": target,
                "message": raw,
                "hint": _REPAIR_HINTS.get(code, "Fix the reported gate violation while preserving factual content."),
            }
        )
    return diagnostics


def extract_failing_targets(errors: list[str]) -> set[str]:
    """Extract normalized wiki/ target paths implicated in target-level gate errors."""
    targets: set[str] = set()
    for diag in diagnose_gate_errors(errors):
        target = diag["target"]
        if target.startswith("wiki/") and target.endswith(".md"):
            targets.add(target)
    return targets


def verify_ingest_gates(
    workspace_root: Path,
    *,
    source_hashes: dict[str, str],
    planned_units: list[dict[str, Any]],
    unit_mappings: list[dict[str, Any]],
    written_targets: list[str],
    check_index_sync: bool = False,
) -> tuple[GateResult, list[dict[str, Any]], str]:
    """Deterministic pure-Python verification of source freshness, unit coverage, and wiki structure."""
    root = Path(workspace_root).resolve()
    errors = check_source_freshness(root, source_hashes)
    warnings: list[str] = []

    # 2. Exact unit-set coverage accounting
    planned_by_id: dict[str, dict[str, Any]] = {}
    for unit in planned_units:
        uid = str(unit.get("unitId") or "")
        if not uid:
            errors.append("invalid_planned_unit: missing unitId")
            continue
        planned_by_id[uid] = unit

    seen_ids: set[str] = set()
    mappings_by_source: dict[str, list[dict[str, Any]]] = {s: [] for s in source_hashes}
    projected_targets: set[str] = set()

    for mapping in unit_mappings:
        uid = str(mapping.get("unitId") or "")
        if uid not in planned_by_id:
            errors.append(f"unknown_unit_mapping: {uid!r}")
            continue
        if uid in seen_ids:
            errors.append(f"duplicate_unit_mapping: {uid}")
            continue
        seen_ids.add(uid)

        status = str(mapping.get("status") or "")
        src_rel = str(planned_by_id[uid]["sourcePath"])
        if src_rel != mapping.get("sourcePath") or src_rel not in source_hashes:
            errors.append(f"invalid_unit_source: {uid}")
            continue
        mappings_by_source.setdefault(src_rel, []).append(mapping)

        if status == "projected":
            target = str(mapping.get("targetPath") or "")
            try:
                target_abs, norm_target = validate_wiki_target_path(root, target)
                if not target_abs.is_file():
                    errors.append(f"missing_projected_target: {norm_target} (unit {uid})")
                else:
                    projected_targets.add(norm_target)
            except ValueError as exc:
                errors.append(f"invalid_projected_target: {uid} ({exc})")
        elif status == "omitted":
            reason = str(mapping.get("reason") or "").strip()
            if not reason:
                errors.append(f"missing_omit_reason: unit {uid} omitted without reason")
        else:
            errors.append(f"invalid_unit_status: unit {uid} has status {status!r} (deferred is not certifiable)")

    missing_units = sorted(set(planned_by_id.keys()) - seen_ids)
    if missing_units:
        errors.append(f"unmapped_units: {len(missing_units)} units missing ({', '.join(missing_units[:5])})")

    # 3. Structural & relative Markdown link validation for all written/projected targets
    targets_to_check = sorted(set(written_targets) | projected_targets)
    checked_targets: dict[str, str] = {}
    for target_rel in targets_to_check:
        try:
            target_abs, norm_target = validate_wiki_target_path(root, target_rel)
        except ValueError as exc:
            errors.append(f"invalid_target_path: {target_rel} ({exc})")
            continue
        if not target_abs.is_file():
            errors.append(f"missing_target_file: {norm_target}")
            continue
        try:
            raw = target_abs.read_bytes()
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"invalid_utf8: {norm_target}")
            continue
        if not text.strip():
            errors.append(f"empty_wiki_page: {norm_target}")
            continue
        if _has_unclosed_frontmatter(text):
            errors.append(f"unclosed_frontmatter: {norm_target}")
        if not _H1_RE.search(text):
            errors.append(f"missing_h1_heading: {norm_target}")
        checked_targets[norm_target] = "sha256:" + hashlib.sha256(raw).hexdigest()

        # Check relative .md links inside wiki/ (ignoring fenced and inline code spans)
        stripped_text = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))
        for match in _MD_LINK_RE.finditer(stripped_text):
            raw_link = match.group(1)
            if raw_link.startswith(("http://", "https://", "mailto:", "#")):
                continue
            link_path = raw_link.split("#", 1)[0]
            if not link_path or not link_path.endswith(".md"):
                continue
            resolved_link = (target_abs.parent / link_path).resolve()
            wiki_root = (root / "wiki").resolve()
            if not resolved_link.is_relative_to(wiki_root) or not resolved_link.is_file():
                errors.append(f"broken_markdown_link: {norm_target} -> {raw_link}")

    # 3b. Optional wiki/_meta/index.md sync check
    if check_index_sync:
        index_abs = root / "wiki" / "_meta" / "index.md"
        if index_abs.is_file():
            try:
                index_text = index_abs.read_text(encoding="utf-8")
                for norm_target in checked_targets:
                    if norm_target.startswith("wiki/_meta/"):
                        continue
                    rel_from_meta = "../" + norm_target[len("wiki/"):]
                    if rel_from_meta not in index_text and norm_target not in index_text:
                        errors.append(f"unindexed_wiki_page: {norm_target}")
            except OSError as exc:
                errors.append(f"index_unreadable: {exc}")

    # 4. Build per-source coverage receipts & corpus fingerprint
    receipts: list[dict[str, Any]] = []
    for src_rel, src_hash in sorted(source_hashes.items()):
        src_planned = [u for u in planned_units if u.get("sourcePath") == src_rel]
        src_maps = mappings_by_source.get(src_rel, [])
        target_hashes = {}
        reused = 0
        for mapping in src_maps:
            if mapping.get("status") != "projected":
                continue
            target = str(mapping.get("targetPath") or "")
            if target in checked_targets:
                target_hashes[target] = checked_targets[target]
            if mapping.get("reusedFromRunId"):
                reused += 1
                if (target in written_targets or not mapping.get("reusedTargetSha256")
                        or mapping["reusedTargetSha256"] != checked_targets.get(target)):
                    errors.append(f"stale_reused_target: {target}")
        projected_count = sum(1 for m in src_maps if m.get("status") == "projected")
        omitted_count = sum(1 for m in src_maps if m.get("status") == "omitted")
        deferred_count = len(src_planned) - projected_count - omitted_count
        if deferred_count != 0:
            errors.append(f"unbalanced_coverage: {src_rel} deferred={deferred_count}")
        receipts.append(
            {
                "rawPath": src_rel,
                "rawSha256": src_hash,
                "coverageMode": "full",
                "totalUnits": len(src_planned),
                "projectedUnits": projected_count,
                "omittedUnits": omitted_count,
                "deferredUnits": deferred_count,
                "unitIds": [u["unitId"] for u in src_planned],
                "targetHashes": target_hashes,
                "reusedUnits": reused,
            }
        )

    corpus_fingerprint = canonical_digest(
        {
            "sources": source_hashes,
            "targets": checked_targets,
            "receipts": receipts,
        }
    )

    result = GateResult(
        passed=(len(errors) == 0),
        errors=errors,
        warnings=warnings,
        checks={
            "sourceCount": len(source_hashes),
            "plannedUnitCount": len(planned_by_id),
            "mappedUnitCount": len(seen_ids),
            "checkedTargetCount": len(checked_targets),
            "loopSkillBound": _DEFAULT_BINDING.available,
        },
    )
    return result, receipts, corpus_fingerprint
