#!/usr/bin/env python3
"""Create a Repo Docs scaffold without overwriting existing repository files."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]
ASSETS = SKILL_ROOT / "assets"
SCRIPTS = SKILL_ROOT / "scripts"

COMMON_DOCS = (
    "AGENTS.md",
    "docs/README.md",
    "docs/CURRENT_STATE.md",
    "docs/IMPACT_SUMMARY.md",
    "docs/repo-map/README.md",
    "docs/repo-map/ENTRYPOINTS.md",
    "docs/repo-map/MODULES.md",
    "docs/repo-map/DATA_FLOW.md",
    "docs/repo-map/SYMBOL_GRAPH.md",
    "docs/adr/README.md",
    "docs/plans/README.md",
    "docs/evidence/README.md",
    "docs/reviews/README.md",
    "docs/archive/README.md",
    "wiki/decisions/README.md",
    "wiki/_meta/index.md",
    "wiki/_meta/log.md",
)
FULL_DOCS = (
    "docs/ARCHITECTURE.md",
    "docs/LAYERS.md",
    "docs/SKILLS_INTEGRATION.md",
    "docs/ROADMAP.md",
)
WIKI_DIRS = ("wiki/analyses", "wiki/sources", "wiki/concepts", "wiki/projects")
MANIFESTS = (
    ("glossary", "intelligence/glossary.yaml", "terms"),
    ("actions", "intelligence/manifests/actions.yaml", "actions"),
    ("entities", "intelligence/manifests/entities.yaml", "entities"),
    ("datasets", "intelligence/manifests/datasets.yaml", "datasets"),
    ("capabilities", "intelligence/registry/capabilities.yaml", "capabilities"),
)
RETRIEVAL_FILES = (
    "repo_docs_retrieval.py",
    "repo_docs_query.sh",
    "repo_docs_query.ps1",
    "repo_docs_search.sql",
    "repo_docs_traverse.sql",
)
EXECUTABLES = {"scripts/repo_docs_query.sh", "scripts/repo_docs_retrieval.py"}
WIKILINK = re.compile(r"\[\[[^\]\r\n]+\]\]")
AGENTS_WORKFLOW_HEADING = "### Workflow (Repo Docs CLI)"


def path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def agents_workflow_snippet(template: bytes) -> str:
    _, heading, body = template.decode("utf-8").partition(f"\n{AGENTS_WORKFLOW_HEADING}\n")
    lines = body.lstrip("\n").split("\n\n", 1)[0].splitlines()
    if not heading or len(lines) != 2 or any(not line.startswith("- ") for line in lines):
        raise ValueError("Expected two workflow bullets in AGENTS.template.md")
    return "\n".join((AGENTS_WORKFLOW_HEADING[1:], *lines))


def detect_legacy(root: Path) -> dict[str, object]:
    def files(directory: str, pattern: str, *, recursive: bool = False) -> list[Path]:
        base = root / directory
        if not base.is_dir() or base.is_symlink():
            return []
        matches = base.rglob(pattern) if recursive else base.glob(pattern)
        return sorted(
            (path for path in matches if path.is_file() and not path.is_symlink()),
            key=Path.as_posix,
        )

    intelligence_files = files("intelligence", "*", recursive=True)
    markdown = [
        path for path in (
            files("docs", "*", recursive=True)
            + files("wiki", "*", recursive=True)
            + intelligence_files
        )
        if path.suffix.lower() == ".md"
    ]
    agents = root / "AGENTS.md"
    if agents.is_file() and not agents.is_symlink():
        markdown.append(agents)
    return {
        "flat_adrs": [
            path.relative_to(root).as_posix() for path in files("docs", "ADR*.md")
        ],
        "flat_plans": [
            path.relative_to(root).as_posix() for path in files("docs", "*PLAN*.md")
        ],
        "intelligence_files": [
            path.relative_to(root).as_posix()
            for path in intelligence_files
        ],
        "wikilinks": sum(
            len(WIKILINK.findall(path.read_text(encoding="utf-8", errors="replace")))
            for path in markdown
        ),
    }


def scaffold_files(
    root: Path, profile: str, retrieval: str, intelligence: str
) -> dict[str, bytes]:
    today = datetime.now(timezone.utc).date().isoformat()
    docs = COMMON_DOCS + (FULL_DOCS if profile == "full" else ())
    absent_optional_docs = [
        Path(path) for path in FULL_DOCS if path not in docs and not (root / path).is_file()
    ]
    files: dict[str, bytes] = {}
    for path in docs:
        template = (ASSETS / path).with_suffix(".template.md")
        body = template.read_text(encoding="utf-8").replace("YYYY-MM-DD", today)
        if path in {"docs/README.md", "wiki/_meta/index.md"}:
            optional_links = [
                f"]({os.path.relpath(target, start=Path(path).parent).replace(os.sep, '/')})"
                for target in absent_optional_docs
            ]
            body = "".join(
                line for line in body.splitlines(keepends=True)
                if not any(link in line for link in optional_links)
            )
        if path == "wiki/_meta/index.md":
            body = body.replace(
                "- When `docs/repo-map/README.md` exists, add it here as a descriptive relative\n"
                "  Markdown link. Do not emit a link to an optional target before it exists.\n",
                "- [Repository map](../../docs/repo-map/README.md)\n",
            )
        files[path] = body.encode("utf-8")

    for directory in WIKI_DIRS:
        marker = f"{directory}/.gitkeep"
        if not path_exists(root / directory) or path_exists(root / marker):
            files[marker] = b""
        elif not (root / directory).is_dir():
            raise NotADirectoryError(f"Scaffold directory is blocked by {directory}")

    if intelligence == "on":
        for name, path, collection in MANIFESTS:
            template = ASSETS / "intelligence" / f"{name}.template.yaml"
            body = template.read_text(encoding="utf-8").replace("YYYY-MM-DD", today)
            metadata, separator, _ = body.partition(f"\n{collection}:")
            if not separator:
                raise ValueError(f"Expected top-level {collection!r} in {template.name}")
            files[path] = f"{metadata}\n{collection}: []\n".encode("utf-8")

    if retrieval == "on":
        for name in RETRIEVAL_FILES:
            contents = (SCRIPTS / name).read_bytes()
            if name.endswith(".sh"):
                contents = contents.replace(b"\r\n", b"\n")
            files[f"scripts/{name}"] = contents
    return files


def check_destination(root: Path, target: Path) -> None:
    parent = target.parent.resolve()
    if not parent.is_relative_to(root) or parent.is_relative_to(SKILL_ROOT):
        raise ValueError(f"Scaffold path leaves the target repository: {target.relative_to(root)}")
    for directory in target.parents:
        if directory == root:
            break
        if path_exists(directory) and not directory.is_dir():
            raise NotADirectoryError(f"Scaffold directory is blocked by {directory.relative_to(root)}")


def create_file(target: Path, contents: bytes, *, executable: bool) -> bool:
    """Publish a missing file exclusively and remove an incomplete write on failure."""
    try:
        handle = target.open("xb")
    except FileExistsError:
        return False
    file_stat = os.fstat(handle.fileno())
    try:
        with handle:
            handle.write(contents)
            handle.flush()
            if executable:
                if os.name == "posix":
                    os.fchmod(handle.fileno(), 0o755)
                else:
                    target.chmod(0o755)
    except OSError:
        try:
            if os.path.samestat(file_stat, target.lstat()):
                target.unlink()
        except OSError:
            pass
        raise
    return True


def validate(root: Path) -> dict[str, object]:
    python = [sys.executable, "-S"] if sys.flags.no_site else [sys.executable]
    try:
        process = subprocess.run(
            [
                *python,
                str(SCRIPTS / "validate_repo_docs_intelligence.py"),
                "--repo-root",
                str(root),
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            check=False,
        )
        report = json.loads(process.stdout)
        return {"summary": report["summary"], "errors": report["errors"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        detail = str(exc)
        if isinstance(exc, json.JSONDecodeError) and process.stderr.strip():
            detail = process.stderr.strip()
        return {
            "summary": {"status": "failed", "errors": 1, "warnings": 0},
            "errors": [{"code": "bootstrap.validator_failed", "message": detail}],
        }


def print_result(result: dict[str, object], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    print(f"Repo root: {result['repo_root']}")
    print(
        f"Profile: {result['profile']} "
        f"(retrieval {result['retrieval']}, intelligence {result['intelligence']})"
    )
    print(f"Status: {result['status']}")
    writes = ("Would create", result["planned"]) if result["dry_run"] else ("Created", result["created"])
    for label, paths in (writes, ("Skipped existing", result["skipped_existing"])):
        print(f"{label}: {len(paths)}")
        for path in paths:
            print(f"- {path}")
    if "agents_workflow_snippet" in result:
        print("Optional AGENTS.md guidance")
        print(result["agents_workflow_snippet"])
    print("Detected legacy:")
    for key, value in result["detected_legacy"].items():
        detail = (", ".join(value) or "none") if isinstance(value, list) else value
        print(f"- {key}: {detail}")
    if result["post_validation"] is not None:
        validation = result["post_validation"]
        summary = validation["summary"]
        print(f"Post-validation: {summary['errors']} errors, {summary['warnings']} warnings")
        for issue in validation["errors"]:
            print(f"- [{issue['code']}] {issue['message']}")
    if "error" in result:
        print(f"Error: {result['error']}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--profile", choices=("full", "minimal"), default="full")
    parser.add_argument("--retrieval", choices=("on", "off"), default="on")
    parser.add_argument("--intelligence", choices=("on", "off"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--skip-validate", action="store_true")
    args = parser.parse_args(argv)

    try:
        root = args.repo_root.resolve()
    except (OSError, RuntimeError) as exc:
        parser.error(f"Cannot resolve --repo-root: {exc}")
    if not root.is_dir():
        parser.error("--repo-root must be an existing directory")
    if root.is_relative_to(SKILL_ROOT):
        parser.error("--repo-root must be outside the skill directory")

    intelligence = args.intelligence or ("on" if args.profile == "full" else "off")
    planned: list[str] = []
    created: list[str] = []
    skipped_existing: list[str] = []
    result = {
        "repo_root": str(root),
        "profile": args.profile,
        "retrieval": args.retrieval,
        "intelligence": intelligence,
        "dry_run": args.dry_run,
        "planned": planned,
        "created": created,
        "skipped_existing": skipped_existing,
        "detected_legacy": {},
        "post_validation": None,
        "status": "planned" if args.dry_run else "passed",
    }
    try:
        result["detected_legacy"] = detect_legacy(root)
        files = scaffold_files(root, args.profile, args.retrieval, intelligence)
        snippet = agents_workflow_snippet(files["AGENTS.md"])
        for path in sorted(files):
            if path_exists(root / path):
                skipped_existing.append(path)
            else:
                check_destination(root, root / path)
                planned.append(path)

        if not args.dry_run:
            for path in planned:
                target = root / path
                check_destination(root, target)
                target.parent.mkdir(parents=True, exist_ok=True)
                if create_file(target, files[path], executable=path in EXECUTABLES):
                    created.append(path)
                else:
                    skipped_existing.append(path)
            if not args.skip_validate:
                report = validate(root)
                result["post_validation"] = report
                if report["summary"]["errors"]:
                    result["status"] = "failed"
    except (OSError, RuntimeError, ValueError) as exc:
        result["status"] = "failed"
        result["error"] = str(exc)

    skipped_existing.sort()
    if "AGENTS.md" in skipped_existing:
        result["agents_workflow_snippet"] = snippet
    print_result(result, args.format)
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
