#!/usr/bin/env python3
"""Agent-facing CLI for repository orientation, drift, and completion checks."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import posixpath
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from functools import cache
from pathlib import Path

# Dynamic imports must not create bytecode in an installed skill or the target.
sys.dont_write_bytecode = True

SCHEMA_VERSION = "repo-docs-cli/v1"
HELP_SCHEMA_VERSION = "repo-docs-cli-help/v1"
EXIT_CODES = {
    "ok": 0,
    "error": 1,
    "usage_error": 2,
    "drift_detected": 3,
    "gate_blocked": 4,
    "stale_receipt": 5,
}
COMMANDS = {
    "orient": ("[R]", "Compile the context to read before editing."),
    "impact": ("[R]", "Classify changes and recommend a verification gear."),
    "drift": ("[R]", "Find discrepancies between live code and current docs."),
    "gate": ("[L]", "Run checks and validate or verify completion."),
    "bootstrap": ("[M]", "Create the missing Repo Docs scaffold."),
    "search": ("[R]", "Find candidate Markdown passages in the local index."),
    "traverse": ("[R]", "Follow links through the local Markdown index."),
    "index": ("[R]", "Check or rebuild the local Markdown index."),
    "dogfood": ("[R]", "Verify the Repo Docs inventory and read-only behavior."),
}
RECIPE = "orient -> edit -> impact -> gate --finalize"
SAFETY_LEGEND = "[R] read-only | [L] local state | [M] repository mutation"
SCRIPTS = Path(__file__).resolve().parent
CHANGED_LIST = "state/repo-docs-changed.txt"
DEFAULT_RECEIPT = "state/repo_docs_finalize.json"
DEFAULT_HARNESS = "intelligence/policies/harness.yaml"
DEFAULT_DATABASE = "state/repo_docs_index.sqlite"
REDACTED = "[REDACTED]"
SECRET_KEY = (
    r"(?:api[_-]?key|access[_-]?key|private[_-]?key|authorization|"
    r"cookies?|secrets?|tokens?|password|passwd|bearer|credentials?|"
    r"desktop[_-]?ticket|dpapi[_-]?blob|session[_-]?key)"
)
SECRET_KEY_RE = re.compile(rf"(?:^|[_-]){SECRET_KEY}(?:$|[_-])", re.IGNORECASE)
SECRET_ASSIGNMENT = re.compile(
    rf"""(?<![\w-])(["']?(?:[\w-]*[_-])?{SECRET_KEY}["']?\s*[:=]\s*)"""
    r"""("(?:\\.|[^"\\\r\n])*(?:"|$)|'(?:\\.|[^'\\\r\n])*(?:'|$)|(?:(?:bearer|basic)\s+)?[^\s,;\x22\x27\[\]{}]+)""",
    re.IGNORECASE | re.MULTILINE,
)
SECRET_TOKEN = re.compile(
    r"(?<![\w-])(?:Bearer[ \t]+[A-Za-z0-9._~+/=-]+|"
    r"sk-[A-Za-z0-9_-]+|ghp_[A-Za-z0-9_]+|AIza[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


class CliError(Exception):
    def __init__(self, code, message, status="error"):
        super().__init__(message)
        self.code = code
        self.status = status


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CliError("invalid_arguments", message, "usage_error")


def scrub_secrets(value):
    """Scrub both structured secret fields and credentials embedded in text."""
    if isinstance(value, dict):
        return {
            scrub_secrets(key): REDACTED if SECRET_KEY_RE.search(str(key)) else scrub_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_secrets(item) for item in value]
    if isinstance(value, str):
        value = SECRET_ASSIGNMENT.sub(lambda match: match[1] + REDACTED, value)
        return SECRET_TOKEN.sub(REDACTED, value)
    return value


def action(command, intent, safety):
    return {"command": command, "intent": intent, "safety": safety}


def envelope(command, safety, root, status, data=None, diagnostics=None, next_actions=None, error=None):
    payload = {
        "schema_version": SCHEMA_VERSION,
        "ok": status == "ok",
        "status": status,
        "exit_code": EXIT_CODES[status],
        "command": command,
        "safety": safety,
        "repo_root": str(root),
        "data": data if data is not None else {},
        "diagnostics": diagnostics if diagnostics is not None else {},
        "next_actions": next_actions if next_actions is not None else [],
    }
    if status != "ok":
        payload["error"] = error or {
            "code": status,
            "message": {
                "drift_detected": "Code and current repository documentation differ.",
                "gate_blocked": "A required check blocked completion.",
                "stale_receipt": "The finalization receipt no longer matches repository state.",
            }.get(status, "The command failed."),
        }
    return scrub_secrets(payload)


def emit_json(payload, compact):
    if compact:
        print(json.dumps(payload, separators=(",", ":")))
    else:
        print(json.dumps(payload, indent=2))


def emit_text(payload):
    print(f"{payload['command']} {payload['safety']} {payload['status']} ({payload['exit_code']})")
    if "error" in payload:
        print(payload["error"]["message"])
    if payload["data"]:
        emit_json(payload["data"], compact=False)
    if payload["diagnostics"]:
        print("Diagnostics")
        emit_json(payload["diagnostics"], compact=False)
    for item in payload["next_actions"]:
        print(f"  {item['safety']} {item['command']} - {item['intent']}")


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return number


def positive_int(value):
    number = nonnegative_int(value)
    if not number:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def common_parser():
    parser = Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--repo-root", default=".", metavar="PATH", help="Repository root (default: .).")
    parser.add_argument("--format", choices=("json", "text"), default="json", help="Output format (default: json).")
    parser.add_argument("--compact", action="store_true", help="Write JSON on a single line.")
    parser.add_argument("--help-json", action="store_true", help="Print the machine-readable command schema.")
    return parser


def build_parser(common):
    parser = Parser(
        prog="repo_docs.py", parents=[common], allow_abbrev=False,
        description="Repo Docs CLI. " + SAFETY_LEGEND,
        epilog=f"Recipe: {RECIPE}",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub = {}
    for name, (badge, summary) in COMMANDS.items():
        sub[name] = commands.add_parser(
            name, parents=[common], allow_abbrev=False, help=f"{badge} {summary}",
            description=f"{badge} {summary} {safety_override(name)}".rstrip(),
            epilog=f"Recipe: {RECIPE}",
        )

    orient_parser = sub["orient"]
    orient_parser.add_argument("--task", help="Work description to search in the index.")
    orient_parser.add_argument("--paths", nargs="+", metavar="PATH", help="Paths to classify.")
    orient_parser.add_argument("--max-chars", type=positive_int, default=8000, help="Maximum serialized context size.")
    orient_parser.add_argument("--log-entries", type=nonnegative_int, default=5, help="Recent log entry limit.")
    orient_parser.add_argument("--search-limit", type=nonnegative_int, default=5, help="Retrieval candidate limit.")

    impact_parser = sub["impact"]
    impact_parser.add_argument("--changed-files", metavar="PATH", help="Newline-delimited input path list.")
    impact_parser.add_argument("--write-changed-list", nargs="?", const=CHANGED_LIST, metavar="PATH",
                               help=f"Write the normalized list under state/ (default: {CHANGED_LIST}).")

    sub["drift"].add_argument("--include-tests", action="store_true", help="Include test directories in the mapping check.")

    gate_parser = sub["gate"]
    gate_parser.add_argument("--gear", choices=("auto", "fast", "full"), default="auto", help="Check gear (default: auto).")
    gate_parser.add_argument("--harness", metavar="PATH", help=f"Repository harness policy (default: {DEFAULT_HARNESS}).")
    gate_parser.add_argument("--skip-harness", action="store_true", help="Run the validator only.")
    gate_parser.add_argument("--changed-files", metavar="PATH", help="Newline-delimited input path list.")
    gate_parser.add_argument("--receipt", default=DEFAULT_RECEIPT, metavar="PATH", help="Finalize receipt under state/.")
    finalization = gate_parser.add_mutually_exclusive_group()
    finalization.add_argument("--finalize", action="store_true", help="Require full validation and write a receipt.")
    finalization.add_argument("--verify-finalized", action="store_true", help="Verify the existing receipt.")

    bootstrap_parser = sub["bootstrap"]
    bootstrap_parser.add_argument("--profile", choices=("minimal", "full"), default="full", help="Scaffold profile.")
    bootstrap_parser.add_argument("--retrieval", choices=("on", "off"), default="on", help="Include retrieval scripts.")
    bootstrap_parser.add_argument("--intelligence", choices=("on", "off"), help="Include intelligence scaffold.")
    bootstrap_parser.add_argument("--dry-run", action="store_true", help="Preview scaffold files.")
    bootstrap_parser.add_argument("--skip-validate", action="store_true", help="Skip bootstrap post-validation.")

    search_parser = sub["search"]
    search_parser.add_argument("query", help="Markdown search query.")
    search_parser.add_argument("--mode", choices=("terms", "literal"), default="terms", help="Query matching mode.")
    search_parser.add_argument("--limit", type=positive_int, default=10, help="Result limit (maximum 100).")

    traverse_parser = sub["traverse"]
    traverse_parser.add_argument("start", help="Repository-relative Markdown seed path.")
    traverse_parser.add_argument("--hops", type=positive_int, default=2, help="Link hop limit (maximum 2).")
    traverse_parser.add_argument("--limit", type=positive_int, default=12, help="Page limit (maximum 12).")

    index_parser = sub["index"]
    index_parser.add_argument("action", choices=("status", "rebuild", "doctor"), help="Index operation.")
    index_parser.add_argument("--no-trigram", action="store_true", help="Rebuild with token FTS only.")
    for name in ("search", "traverse", "index"):
        sub[name].add_argument("--database", metavar="PATH", help=f"SQLite index path (default: {DEFAULT_DATABASE}).")

    dogfood_parser = sub["dogfood"]
    dogfood_parser.add_argument("--include-build-dirs", action="store_true", help="Fingerprint build and dependency directories.")
    dogfood_parser.add_argument("--require-surface", action="append", help="Require an inventory surface. Repeatable.")
    dogfood_parser.add_argument("--allow-validator-error-code", action="append", help="Accept named target drift. Repeatable.")
    return parser, sub


def safety_override(command):
    return {
        "impact": "[L] with --write-changed-list.",
        "bootstrap": "[R] with --dry-run.",
        "index": "[L] for rebuild.",
    }.get(command, "")


def command_safety(args):
    if args.command == "impact" and args.write_changed_list is not None:
        return "[L]"
    if args.command == "bootstrap" and args.dry_run:
        return "[R]"
    if args.command == "index" and args.action == "rebuild":
        return "[L]"
    return COMMANDS[args.command][0]


def help_params(parser):
    params = []
    for item in parser._actions:
        if item.dest in ("help", "command"):
            continue
        spec = {
            "name": item.dest,
            "opts": item.option_strings,
            "kind": "option" if item.option_strings else "argument",
            "required": item.required,
            "default": item.default,
            "type": ("boolean" if isinstance(item.default, bool)
                     else "integer" if item.type in (positive_int, nonnegative_int) else "string"),
            "nargs": item.nargs,
            "help": item.help or "",
        }
        if item.choices is not None:
            spec["choices"] = list(item.choices)
        if item.const is not None:
            spec["const"] = item.const
        params.append(spec)
    return params


def help_payload(command, parser):
    commands = {
        name: {"safety": badge, "summary": summary, "safety_override": safety_override(name)}
        for name, (badge, summary) in COMMANDS.items()
    }
    badge, summary = COMMANDS.get(command, ("[R]", "Repo Docs command reference."))
    return {
        "schema_version": HELP_SCHEMA_VERSION,
        "command": command or "repo_docs",
        "safety": badge,
        "safety_override": safety_override(command),
        "safety_legend": SAFETY_LEGEND,
        "summary": summary,
        "recipe": RECIPE,
        "params": help_params(parser),
        "commands": commands,
        "exit_codes": EXIT_CODES,
        "envelope_schema": {
            "schema_version": SCHEMA_VERSION,
            "fields": [
                "schema_version", "ok", "status", "exit_code", "command", "safety",
                "repo_root", "data", "diagnostics", "next_actions", "error",
            ],
            "error_required_when": "ok=false",
        },
    }


@cache
def load_sibling(stem):
    spec = importlib.util.spec_from_file_location(stem, SCRIPTS / f"{stem}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[stem] = module
    spec.loader.exec_module(module)
    return module


def run_script(root, basename, argv):
    python = [sys.executable, "-B"]
    if sys.flags.no_site:
        python.append("-S")
    completed = subprocess.run(
        [*python, str(SCRIPTS / basename), "--repo-root", str(root), *argv],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    diagnostics = {"delegate_exit_code": completed.returncode}
    if completed.stderr:
        diagnostics["stderr_tail"] = scrub_secrets(completed.stderr)[-1000:]
    try:
        data = json.loads(completed.stdout)
        if isinstance(data, dict):
            return completed.returncode, data, diagnostics
    except ValueError:
        pass
    if completed.stdout:
        diagnostics["stdout_tail"] = scrub_secrets(completed.stdout)[-1000:]
    diagnostics["delegate_json_missing"] = True
    return completed.returncode or 1, {}, diagnostics


def state_path(root, path):
    """Resolve a writable path inside the repository's local state directory."""
    state = root / "state"
    resolved = (root / path).resolve()
    if state.resolve() != state or state not in resolved.parents:
        raise CliError("state_path_required", f"Writable path must stay under state/: {path}", "usage_error")
    return resolved


def atomic_replace(src: Path, dst: Path):
    if os.name == "nt":
        for delay in (0.02, 0.04, 0.08, 0.16):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                time.sleep(delay)
    os.replace(src, dst)


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(content)
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def normalized_changes(root, paths):
    normalized = set()
    for path in paths:
        value = path.strip().replace("\\", "/")
        if not value:
            continue
        if Path(value).is_absolute():
            try:
                value = Path(value).relative_to(root).as_posix()
            except ValueError:
                raise CliError("invalid_changed_path", f"Path is outside the repository: {path}", "usage_error") from None
        value = posixpath.normpath(value)
        if (value in (".", "..") or value.startswith("../") or re.match(r"^[A-Za-z]:", value)
                or any(character in value for character in "\0\r\n")):
            raise CliError("invalid_changed_path", f"Invalid repository file path: {path}", "usage_error")
        normalized.add(value)
    return sorted(normalized)


def changed_files(root, source=None):
    if source is None:
        paths, git_status = load_sibling("validate_repo_docs_intelligence").collect_git_changed_files(root)
        if paths is None and git_status != "not_git":
            raise CliError("git_changed_files_unavailable", f"Cannot collect Git changes ({git_status}).")
        paths = paths or []
    else:
        paths = (root / source).read_text(encoding="utf-8").splitlines()
    return [path for path in normalized_changes(root, paths) if not path.startswith("state/")]


def is_entrypoint_path(path):
    return path.startswith(("scripts/", "bin/")) or Path(path).name in {
        "pyproject.toml", "package.json", "Cargo.toml", "cli.py", "main.py", "serve.py", "server.py", "app.py",
    }


def is_test_path(path):
    parts = Path(path).parts
    stem = Path(path).stem
    return (bool({"test", "tests", "__tests__"}.intersection(parts[:-1]))
            or stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec")))


def impact_data(root, changed):
    validator = load_sibling("validate_repo_docs_intelligence")
    canonical = [path for path in changed if path == "AGENTS.md" or path.startswith(("docs/", "intelligence/"))]
    entrypoints = [path for path in changed if is_entrypoint_path(path)]
    sources = [
        path for path in changed if path.endswith(validator.CODE_SOURCE_EXTENSIONS)
        and not path.startswith(("docs/", "intelligence/", "wiki/")) and not is_test_path(path)
    ]
    contracts = [
        path for path in changed if Path(path).suffix.lower() in {".sql", ".yaml", ".yml"} and not is_test_path(path)
    ]
    reasons = []
    surfaces = set()
    if entrypoints:
        reasons.append("Entrypoint or package registration changed.")
        surfaces.update(("docs/CURRENT_STATE.md", "docs/repo-map/ENTRYPOINTS.md"))
    if len(sources) >= 3:
        reasons.append(f"{len(sources)} non-test source files changed.")
        surfaces.update(("docs/repo-map/MODULES.md", "docs/repo-map/SYMBOL_GRAPH.md"))
    if canonical:
        reasons.append("Canonical documentation or intelligence changed.")
        surfaces.update(canonical)
        surfaces.add("wiki/_meta/log.md")
    if contracts:
        reasons.append("A non-test SQL or YAML contract changed.")
        surfaces.update(("docs/CURRENT_STATE.md", "intelligence/"))
    if any(path.startswith("intelligence/handlers/") for path in changed):
        surfaces.add("intelligence/manifests/actions.yaml")
    if "intelligence/manifests/actions.yaml" in changed:
        surfaces.add("intelligence/registry/capabilities.yaml")
    full = bool(reasons)
    if full:
        surfaces.add("docs/IMPACT_SUMMARY.md")
    else:
        reasons.append("No changes meet the full gate criteria.")
    data = {
        "changed_files": changed,
        "recommended_gear": "full_gate" if full else "fast_path",
        "reasons": reasons,
        "required_doc_surfaces": sorted(surfaces),
    }
    summary = root / "docs/IMPACT_SUMMARY.md"
    if summary.is_file():
        section = validator.extract_impact_section(summary.read_text(encoding="utf-8"), "changed")
        declared = set()
        for candidate in re.findall(r"`([^`\r\n]+)`", section):
            if candidate.startswith(("--", "http://", "https://")):
                continue
            try:
                declared.update(normalized_changes(root, [candidate]))
            except CliError:
                continue
        data["impact_summary_diff"] = {
            "missing_in_summary": sorted(set(changed) - declared),
            "extra_in_summary": sorted(declared - set(changed)),
        }
    return data


def impact(root, args):
    files = changed_files(root, args.changed_files)
    data = impact_data(root, files)
    if args.write_changed_list is not None:
        destination = state_path(root, args.write_changed_list)
        atomic_write(destination, "".join(f"{path}\n" for path in files))
        data["changed_list_path"] = destination.relative_to(root).as_posix()
    if data["recommended_gear"] == "full_gate":
        actions = [action("repo_docs.py gate --finalize", "Sync the listed surfaces, then run the full gate.", "[L]")]
    else:
        python = "python" if os.name == "nt" else "python3"
        actions = [
            action(f"{python} -m unittest <focused-tests>", "Run the tests that cover the local edit.", "[R]"),
            action("repo_docs.py drift", "Check current docs and code without writing state.", "[R]"),
            action("repo_docs.py gate --gear fast --skip-harness", "Run the Repo Docs validator alone.", "[L]"),
        ]
    return "ok", data, {}, actions


READING_ORDER = (
    "AGENTS.md",
    "docs/README.md",
    "docs/CURRENT_STATE.md",
    "docs/repo-map/README.md",
    "wiki/_meta/index.md",
    "wiki/_meta/log.md",
)
TEST_DIRECTORIES = {"test", "tests"}
UNMAPPED_EXCLUDED = {
    "docs", "wiki", "intelligence", "state", "benchmarks", "branding",
    "templates", "raw", "evals", "examples", "fixtures",
}


def in_repo(root, path):
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved.is_relative_to(root) else None


def read_repo_document(root, path):
    resolved = in_repo(root, path)
    if resolved is None or not resolved.is_file():
        return None
    return resolved.read_text(encoding="utf-8", errors="replace")


def registered_entrypoints(root, validator):
    entries = []
    manifests = (
        ("python", "pyproject.toml", validator.extract_console_scripts),
        ("node", "package.json", validator.extract_package_bins),
        ("cargo", "Cargo.toml", validator.extract_cargo_bins),
    )
    for ecosystem, manifest, extract in manifests:
        manifest_path = in_repo(root, root / manifest)
        if manifest_path is None or not manifest_path.is_file():
            continue
        for name, target in extract(root if ecosystem == "python" else manifest_path):
            if ecosystem == "python":
                module, symbol = validator.resolve_python_target(root, target)
                path = in_repo(root, module) if module else None
                resolved = bool(
                    path and path.is_file() and symbol
                    and validator.module_exposes_symbol(path, symbol)
                )
            else:
                path = in_repo(root, root / target)
                resolved = bool(path and path.is_file())
            entries.append({
                "ecosystem": ecosystem,
                "manifest": manifest,
                "name": name,
                "target": target,
                "path": path.relative_to(root).as_posix() if path else None,
                "resolved": resolved,
            })
    return entries


def lifecycle_records(root, validator, patterns, fields, active_only=False):
    paths = {path for pattern in patterns for path in root.glob(pattern)}
    records = []
    for path in sorted(paths):
        if path.name.lower() == "readme.md":
            continue
        text = read_repo_document(root, path)
        if text is None:
            continue
        metadata = validator.parse_lifecycle_metadata(text)
        if (
            active_only
            and str(metadata.get("status", "")).strip().lower() not in {"active", "in_progress"}
            and not validator.metadata_values(metadata.get("next_action"))
        ):
            continue
        record = {"path": path.relative_to(root).as_posix()}
        for field in fields:
            values = validator.metadata_values(metadata.get(field))
            if values:
                record[field] = "; ".join(values)
        records.append(record)
    return records


def recent_log(root, validator, limit):
    log = read_repo_document(root, root / "wiki/_meta/log.md")
    if not log or not limit:
        return []
    lines = log.splitlines()
    visible = validator.strip_markdown_code(log).split("\n")
    if lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
        lines = lines[end + 1:]
        visible = visible[end + 1:]
    dates = re.compile(r"^(?:[-+*]\s+|\d+[.)]\s+|#{2,6}\s+)?(\d{4}-\d{2}-\d{2})\b")
    heading = re.compile(r"^#{2,6}\s+")
    bullet = re.compile(r"^(?:[-+*]\s+|\d+[.)]\s+)")
    starts = []
    for marker in (dates, heading, bullet):
        starts = [position for position, line in enumerate(visible) if marker.match(line)]
        if starts:
            break
    entries = [
        " ".join(line.strip() for line in lines[start:end] if line.strip())
        for start, end in zip(starts, [*starts[1:], len(lines)])
    ]
    entries.sort(key=lambda item: match.group(1) if (match := dates.match(item)) else "", reverse=True)
    cleaned = [scrub_secrets(item) for item in entries[:limit]]
    return [item if len(item) <= 600 else item[:597].rstrip() + "..." for item in cleaned]


def intelligence_inventory(root, validator, diagnostics):
    directory = root / "intelligence"
    yaml_keys = {}
    files = []
    if validator.yaml is None:
        diagnostics["pyyaml_unavailable"] = "PyYAML is unavailable. Showing file paths."
    if in_repo(root, directory) is None:
        return {"files": files, "yaml_keys": yaml_keys}
    for path in sorted(directory.rglob("*")):
        resolved = in_repo(root, path)
        if resolved is None or not resolved.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        files.append(relative)
        if validator.yaml is None or path.suffix.lower() not in {".yaml", ".yml"}:
            continue
        try:
            payload = validator.yaml.safe_load(resolved.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, RecursionError, validator.yaml.YAMLError):
            diagnostics.setdefault("unparsed_intelligence", []).append(relative)
            continue
        if isinstance(payload, dict):
            yaml_keys[relative] = sorted(str(key) for key in payload)
    return {"files": files, "yaml_keys": yaml_keys}


def orient_retrieval(root, task, limit, diagnostics):
    retrieval = load_sibling("repo_docs_retrieval")
    database = root / retrieval.DEFAULT_DB
    if in_repo(root, database) is None:
        return {"status": "unavailable", "results": []}
    health = retrieval.health(root, database)
    result = {"status": health.pop("state"), **health, "results": []}
    if task and limit > 0 and result["status"] in {"ready", "stale"}:
        try:
            discovered = retrieval.search(root, database, task, min(limit, retrieval.MAX_RESULTS))
        except (OSError, sqlite3.Error, retrieval.RetrievalError) as exc:
            diagnostics["retrieval_search"] = str(exc)
        else:
            result["results"] = [{**item, "freshness": "unchecked"} for item in discovered["results"]]
    return result


def target_context(root, paths, entries):
    registered = {entry["path"] for entry in entries if entry["resolved"]}
    targets = []
    for raw_path in paths:
        path = root / raw_path.replace("\\", "/")
        resolved = in_repo(root, path)
        lexical = Path(os.path.abspath(path))
        relative = lexical.relative_to(root).as_posix() if lexical.is_relative_to(root) else raw_path
        parts = Path(relative).parts
        first_part = parts[0] if parts else ""
        if is_test_path(relative) or first_part in TEST_DIRECTORIES:
            category = "test"
        elif first_part in {"docs", "wiki", "intelligence"}:
            category = first_part
        elif relative in registered or is_entrypoint_path(relative):
            category = "entrypoint"
        elif Path(relative).suffix.lower() == ".md":
            category = "docs"
        else:
            category = "code"
        targets.append({
            "path": relative,
            "exists": resolved is not None and resolved.exists(),
            "category": category,
        })
    return targets


def orient(root, args):
    validator = load_sibling("validate_repo_docs_intelligence")
    diagnostics = {}
    reading_order = [
        relative for relative in READING_ORDER
        if (path := in_repo(root, root / relative)) is not None and path.is_file()
    ]
    entries = registered_entrypoints(root, validator)
    data = {
        "reading_order": reading_order,
        "entrypoints": entries,
        "live_legacy_dependencies": [
            path.relative_to(root).as_posix()
            for path in validator.collect_live_legacy_dependencies(root)
        ],
        "active_adrs": lifecycle_records(
            root, validator, ("docs/adr/*.md", "docs/ADR*.md"),
            ("decision_id", "decision_status", "implementation_status", "title"),
        ),
        "active_plans": lifecycle_records(
            root, validator, ("docs/plans/*.md", "docs/*PLAN*.md"),
            ("plan_id", "status", "title", "next_action"), active_only=True,
        ),
        "recent_log_entries": recent_log(root, validator, args.log_entries),
        "intelligence_summary": intelligence_inventory(root, validator, diagnostics),
        "retrieval": orient_retrieval(root, args.task, args.search_limit, diagnostics),
        "target_paths_context": target_context(root, args.paths or (), entries),
    }
    next_actions = []
    for path in reading_order:
        absolute_path = str(root / path)
        if os.name == "nt":
            command = f"type {subprocess.list2cmdline([absolute_path])}"
        else:
            command = f"cat {shlex.quote(absolute_path)}"
        next_actions.append(action(command, f"Read {path}.", "[R]"))
    next_actions.append(action("repo_docs.py drift", "Check documentation against live code.", "[R]"))
    return "ok", data, diagnostics, next_actions


def trim_orient(envelope, max_chars, compact=False):
    def fits():
        options = {"separators": (",", ":")} if compact else {"indent": 2}
        return len(json.dumps(envelope, ensure_ascii=True, **options)) + 1 <= max_chars

    if fits():
        return
    envelope["diagnostics"]["truncated"] = True
    data = envelope["data"]
    snippets = [result["snippet"] for result in data["retrieval"]["results"]]

    def shorten_snippets(length):
        for result, snippet in zip(data["retrieval"]["results"], snippets):
            result["snippet"] = snippet[:length]

    shorten_snippets(0)
    if fits():
        first, last = 0, max(map(len, snippets), default=0)
        while first < last:
            mid = (first + last + 1) // 2
            shorten_snippets(mid)
            if fits():
                first = mid
            else:
                last = mid - 1
        shorten_snippets(first)
        return

    def trim_prefix(container, key):
        values = container[key]
        container[key] = []
        if not fits():
            return False
        first, last = 0, len(values)
        while first < last:
            mid = (first + last + 1) // 2
            container[key] = values[:mid]
            if fits():
                first = mid
            else:
                last = mid - 1
        container[key] = values[:first]
        return True

    for container, key in (
        (data, "recent_log_entries"),
        (data, "active_adrs"),
        (data["retrieval"], "results"),
        (data, "active_plans"),
        (data["intelligence_summary"], "files"),
        (envelope, "next_actions"),
        (data, "target_paths_context"),
        (data, "live_legacy_dependencies"),
        (data, "entrypoints"),
        (data, "reading_order"),
    ):
        if trim_prefix(container, key):
            return
    if not fits():
        envelope["data"] = {}
        envelope["diagnostics"] = {"truncated": True}
        if not fits():
            raise CliError(
                "max_chars_too_small", "The budget is smaller than the required response envelope.", "usage_error"
            )


def markdown_link_targets(text, validator):
    # Remove fences inside Markdown list and quote containers before the
    # validator's ordinary fenced, indented, and inline code handling.
    lines = []
    fence = ""
    fence_quotes = 0
    for line in text.splitlines():
        prefix = re.match(r"^(?:[ \t]*>[ \t]?)*", line)[0]
        quotes = prefix.count(">")
        content = line[len(prefix):]
        mark = re.match(r"^\s*(?:(?:[-+*]|\d+[.)])\s+)?(`{3,}|~{3,})(.*)$", content)
        if fence and quotes < fence_quotes and line.strip():
            fence = ""
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
            lines.append("")
        elif mark and not (mark[1].startswith("`") and "`" in mark[2]):
            fence, fence_quotes = mark[1], quotes
            lines.append("")
        else:
            lines.append(line)
    visible = validator.strip_markdown_code("\n".join(lines))
    visible = re.sub(r"(`+)(?:(?!\1).)*\1", "", visible)
    visible = re.sub(r"(?<!\\)((?:\\\\)*)\\\[", r"\1", visible)
    destinations = validator.markdown_inline_destinations(visible)
    targets = set()
    for destination in destinations:
        target = destination.strip()
        if not target:
            continue
        if target.startswith("<") and ">" in target:
            target = target[1:target.index(">")]
        else:
            target = target.split(maxsplit=1)[0]
        target = target.replace(r"\(", "(").replace(r"\)", ")")
        try:
            url = urllib.parse.urlsplit(target)
        except ValueError:
            continue
        if not url.scheme and not url.netloc and url.path:
            targets.add(urllib.parse.unquote(url.path))
    return sorted(targets)


def local_link(root, source, target):
    candidate = root / target.lstrip("/") if target.startswith("/") else source.parent / target
    return in_repo(root, candidate)


def module_has_source(root, directory, validator, include_tests):
    ignored = validator.IGNORED_SCAN_DIRS | UNMAPPED_EXCLUDED
    if not include_tests:
        ignored = ignored | TEST_DIRECTORIES
    for folder, subdirectories, files in os.walk(directory):
        subdirectories[:] = [
            name for name in subdirectories if name not in ignored and not name.startswith(".")
        ]
        for file in files:
            path = Path(folder) / file
            if (
                path.suffix.lower() in validator.CODE_SOURCE_EXTENSIONS
                and not file.startswith(".")
                and (include_tests or not is_test_path(path.relative_to(root).as_posix()))
                and (resolved := in_repo(root, path)) is not None
                and resolved.is_file()
            ):
                return True
    return False


def entrypoint_drifts(entries, surfaces, validator):
    undocumented = []
    for entry in entries:
        target = entry["target"]
        targets = [target]
        if entry["ecosystem"] != "python":
            targets.append(target.removeprefix("./") if target.startswith("./") else f"./{target}")
        if surfaces and not any(
            validator.entrypoint_is_documented(content, entry["name"], spelling)
            for content in surfaces.values()
            for spelling in targets
        ):
            undocumented.append({**entry, "missing_from": list(surfaces)})
    return undocumented


def drift(root, args):
    validator = load_sibling("validate_repo_docs_intelligence")
    current_path = "docs/CURRENT_STATE.md"
    entrypoint_map = "docs/repo-map/ENTRYPOINTS.md"
    module_map = "docs/repo-map/MODULES.md"
    docs = {}
    paths = [root / current_path, *sorted((root / "docs/repo-map").glob("*.md"))]
    for path in paths:
        text = read_repo_document(root, path)
        if text is not None:
            docs[path.relative_to(root).as_posix()] = text

    entries = registered_entrypoints(root, validator)
    undocumented = entrypoint_drifts(
        entries,
        {path: docs[path] for path in (current_path, entrypoint_map) if path in docs},
        validator,
    )
    ghost_references = []
    module_links = set()
    for path, content in docs.items():
        for target in markdown_link_targets(content, validator):
            linked = local_link(root, root / path, target)
            if linked is None or not linked.exists():
                ghost_references.append({"source": path, "target": target})
            if path == module_map and linked is not None:
                module_links.add(linked)

    unmapped = []
    if module_map in docs:
        excluded = validator.IGNORED_SCAN_DIRS | UNMAPPED_EXCLUDED
        if not args.include_tests:
            excluded = excluded | TEST_DIRECTORIES
        for directory in sorted(root.iterdir()):
            name = directory.name
            if name.startswith(".") or name in excluded or not directory.is_dir():
                continue
            resolved = in_repo(root, directory)
            if (
                resolved is not None
                and resolved not in module_links
                and not re.search(rf"(?<![\w.-]){re.escape(name)}/", docs[module_map])
                and module_has_source(root, directory, validator, args.include_tests)
            ):
                unmapped.append(name + "/")

    current_text = docs.get(current_path)
    unrecorded = []
    if current_text is not None:
        unrecorded = [
            path.relative_to(root).as_posix()
            for path in validator.collect_live_legacy_dependencies(root)
            if path.relative_to(root).as_posix() not in current_text
        ]
    data = {
        "undocumented_entrypoints": undocumented,
        "unresolved_entrypoints": [entry for entry in entries if not entry["resolved"]],
        "ghost_references": ghost_references,
        "unmapped_directories": unmapped,
        "unrecorded_live_legacy": unrecorded,
    }
    next_actions = []
    if any(data.values()):
        next_actions = [
            action("repo_docs.py orient", "Open current docs and trace the reported drift.", "[R]"),
            action("repo_docs.py impact", "Check documentation surfaces after edits.", "[R]"),
        ]
        return "drift_detected", data, {}, next_actions
    return "ok", data, {}, next_actions


HARNESS_SECTIONS = ("fast_checks", "full_checks", "benchmarks")
HARNESS_CHECK_FIELDS = {
    "name", "cmd", "timeout_seconds", "required", "cwd",
    "expect_json_field", "min_value", "max_value",
}
HARNESS_SUMMARY_PATH = "state/repo_docs_harness_last.json"


def finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def harness_checks(path, gear):
    raw = path.read_text(encoding="utf-8-sig")
    try:
        import yaml
    except ImportError:
        yaml = None
    try:
        data = load_sibling("repo_docs_yaml").parse_simple_yaml(raw) if yaml is None else yaml.safe_load(raw)
    except Exception as exc:
        if yaml is None or isinstance(exc, yaml.YAMLError):
            raise ValueError(f"Invalid harness YAML: {exc}") from exc
        raise
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Harness root must be a mapping.")

    checks = []
    sections = HARNESS_SECTIONS if gear == "full" else HARNESS_SECTIONS[:1]
    for section in sections:
        entries = data.get(section)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ValueError(f"{section} must be a list of mappings.")
        for index, entry in enumerate(entries, 1):
            where = f"{section}[{index}]"
            if not isinstance(entry, dict) or entry.keys() - HARNESS_CHECK_FIELDS:
                raise ValueError(f"{where} must use supported check fields.")
            check = {"timeout_seconds": 60, "required": True, "cwd": ".", **entry}
            for key in ("name", "cmd", "cwd"):
                if not isinstance(check.get(key), str) or not check[key].strip():
                    raise ValueError(f"{where}.{key} must be a non-empty string.")
            if not isinstance(check["required"], bool):
                raise ValueError(f"{where}.required must be a boolean.")
            timeout = check["timeout_seconds"]
            if not finite_number(timeout) or timeout <= 0:
                raise ValueError(f"{where}.timeout_seconds must be a positive number.")
            field = check.get("expect_json_field")
            bounds = [key for key in ("min_value", "max_value") if key in check]
            if "expect_json_field" in check or bounds:
                if section != "benchmarks":
                    raise ValueError(f"{where} can only use metric expectations in benchmarks.")
                if not isinstance(field, str) or not all(part.strip() for part in field.split(".")):
                    raise ValueError(f"{where}.expect_json_field must be a dot-separated key.")
                if any(not finite_number(check[key]) for key in bounds):
                    raise ValueError(f"{where} metric bounds must be finite numbers.")
                if len(bounds) == 2 and check["min_value"] > check["max_value"]:
                    raise ValueError(f"{where}.min_value must not exceed max_value.")
            checks.append((section, check))
    return checks


def output_tail(output):
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    return scrub_secrets(output or "")[-1000:]


def benchmark_metric(stdout, check):
    field = check["expect_json_field"]
    try:
        value = json.loads(stdout)
        for key in field.split("."):
            value = value[key]
    except (ValueError, KeyError, TypeError, RecursionError):
        return {"field": field}, f"JSON output is missing metric {field}."

    metric = {"field": field, **{key: check[key] for key in ("min_value", "max_value") if key in check}}
    if not finite_number(value):
        return metric, f"JSON metric {field} must be a finite number."
    metric["value"] = value
    if "min_value" in check and value < check["min_value"]:
        return metric, f"JSON metric {field} is below min_value."
    if "max_value" in check and value > check["max_value"]:
        return metric, f"JSON metric {field} exceeds max_value."
    return metric, None


def run_harness_check(root, section, check):
    result = {
        "name": check["name"], "section": section, "required": check["required"],
        "status": "failed", "executed": False, "stdout_tail": "", "stderr_tail": "",
    }
    try:
        cwd = (root / check["cwd"]).resolve()
        result["cwd"] = cwd.relative_to(root).as_posix()
        if not cwd.is_dir():
            raise ValueError("working directory does not exist")
    except (OSError, RuntimeError, ValueError) as exc:
        result.update(code="harness.invalid_cwd", message=f"Invalid harness cwd: {exc}")
        return result

    try:
        completed = subprocess.run(
            check["cmd"], shell=True, cwd=cwd, timeout=check["timeout_seconds"],
            capture_output=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired as exc:
        result.update(
            status="timed_out", executed=True, code="harness.timeout",
            message=f"Check timed out after {check['timeout_seconds']} seconds.",
            stdout_tail=output_tail(exc.stdout), stderr_tail=output_tail(exc.stderr),
        )
        return result
    except (OSError, OverflowError, ValueError) as exc:
        result.update(code="harness.execution_failed", message=f"Could not run check: {exc}")
        return result

    result.update(
        executed=True, returncode=completed.returncode,
        stdout_tail=output_tail(completed.stdout), stderr_tail=output_tail(completed.stderr),
    )
    if completed.returncode != 0:
        result.update(code="harness.nonzero_exit", message=f"Check exited with {completed.returncode}.")
    elif check.get("expect_json_field"):
        result["metric"], error = benchmark_metric(completed.stdout, check)
        if error:
            result.update(code="harness.metric_failed", message=error)
    if "code" not in result:
        result["status"] = "passed"
    return result


def run_harness(root, args, gear):
    path = root / (args.harness or DEFAULT_HARNESS)
    report = {"path": str(path), "status": "skipped", "checks": []}
    if args.skip_harness:
        return report, []
    if args.harness is None and not path.exists() and not path.is_symlink():
        report["status"] = "missing"
        return report, []
    try:
        checks = harness_checks(path, gear)
    except (OSError, ValueError) as exc:
        report["status"] = "failed"
        return report, [{"source": "harness", "code": "harness.config_invalid", "message": str(exc)}]

    report["checks"] = [run_harness_check(root, section, check) for section, check in checks]
    blockers = [
        {
            "source": "harness", "code": check["code"], "message": check["message"],
            "name": check["name"], "section": check["section"],
        }
        for check in report["checks"]
        if check["required"] and check["status"] != "passed"
    ]
    report["status"] = "failed" if blockers else "passed"
    return report, blockers


def gate(root, args):
    final_gate = args.finalize or args.verify_finalized
    receipt = state_path(root, args.receipt or DEFAULT_RECEIPT) if final_gate else args.receipt
    changed_list = (root / args.changed_files).resolve() if args.changed_files else None

    if final_gate:
        if changed_list is None:
            changed_list = state_path(root, CHANGED_LIST)
        if receipt == changed_list or receipt == (root / HARNESS_SUMMARY_PATH).resolve():
            raise CliError("gate.path_conflict", "Receipt and other gate artifacts must use distinct paths.", "usage_error")
        if not args.skip_harness:
            policy = (root / (args.harness or DEFAULT_HARNESS)).resolve()
            if receipt == policy or (not args.changed_files and changed_list == policy):
                raise CliError("gate.path_conflict", "Harness policy and gate outputs must use distinct paths.", "usage_error")

    gear = args.gear
    if final_gate:
        gear = "full"
    elif gear == "auto":
        recommended = impact_data(root, changed_files(root, args.changed_files))["recommended_gear"]
        gear = {"fast_path": "fast", "full_gate": "full"}[recommended]

    harness, blockers = run_harness(root, args, gear)
    if not args.verify_finalized and any(check["executed"] for check in harness["checks"]):
        try:
            summary = state_path(root, HARNESS_SUMMARY_PATH)
            if changed_list == summary or Path(harness["path"]).resolve() == summary:
                raise CliError("gate.path_conflict", "Harness summary must use a distinct path.")
            atomic_write(summary, json.dumps(scrub_secrets({"gear": gear, **harness}), ensure_ascii=True, indent=2) + "\n")
        except (CliError, OSError) as exc:
            blockers.append({"source": "harness", "code": "harness.summary_write_failed", "message": str(exc)})
        else:
            harness["summary_path"] = str(summary)

    if final_gate and not args.changed_files:
        observed, git_status = load_sibling("validate_repo_docs_intelligence").collect_git_changed_files(root)
        if observed is None:
            blockers.append({
                "source": "git", "code": "gate.changes_unavailable",
                "message": f"Could not collect current changes ({git_status}). Supply --changed-files.",
            })
            changed_list = None
        else:
            exclusions = {HARNESS_SUMMARY_PATH}
            exclusions.update(path.relative_to(root).as_posix() for path in (changed_list, receipt))
            paths = normalized_changes(root, observed - exclusions)
            content = "".join(path + "\n" for path in paths)
            try:
                if not changed_list.is_file() or changed_list.read_text(encoding="utf-8") != content:
                    atomic_write(changed_list, content)
            except (OSError, UnicodeError) as exc:
                blockers.append({"source": "git", "code": "gate.changed_list_write_failed", "message": str(exc)})
                changed_list = None

    argv = ["--format", "json"]
    if receipt:
        argv.extend(("--receipt", str(receipt)))
    if changed_list is not None:
        argv.extend(("--changed-files", str(changed_list)))
    if args.verify_finalized:
        argv.append("--verify-finalized")
    elif args.finalize and not blockers:
        argv.append("--finalize")
    validator_code, validator, diagnostics = run_script(root, "validate_repo_docs_intelligence.py", argv)
    if validator_code:
        errors = validator.get("errors") or [{
            "code": "gate.validator_failed",
            "message": f"Repo Docs validator exited with {validator_code}.",
        }]
        blockers.extend({**issue, "source": "validator"} for issue in errors)

    data = {"gear": gear, "harness": harness, "validator": validator, "blockers": blockers}
    if changed_list is not None:
        data["changed_list_path"] = str(changed_list)
    if args.verify_finalized and any(blocker["code"] == "finalize.receipt_stale" for blocker in blockers):
        return "stale_receipt", data, diagnostics, [
            action("repo_docs.py impact", "Inspect changes since the receipt was written.", "[R]"),
            action("repo_docs.py gate --finalize", "Write a receipt after synchronizing affected surfaces.", "[L]"),
        ]
    if blockers:
        mode = " --verify-finalized" if args.verify_finalized else " --finalize" if args.finalize else ""
        return "gate_blocked", data, diagnostics, [
            action(f"repo_docs.py gate --gear {gear}{mode}", "Resolve the listed blockers and rerun the gate.", "[L]")
        ]
    return "ok", data, diagnostics, []


def dispatch(root, args):
    command = args.command
    if command == "bootstrap":
        argv = ["--format", "json", "--profile", args.profile, "--retrieval", args.retrieval]
        if args.intelligence is not None:
            argv.extend(("--intelligence", args.intelligence))
        for flag in ("dry-run", "skip-validate"):
            if getattr(args, flag.replace("-", "_")):
                argv.append(f"--{flag}")
        script = "bootstrap_repo_docs.py"
    elif command == "dogfood":
        argv = ["--include-build-dirs"] if args.include_build_dirs else []
        dogfood_module = load_sibling("repo_docs_dogfood")
        for value in args.require_surface or ():
            if value not in dogfood_module.SURFACES:
                raise CliError("invalid_surface", f"Unknown inventory surface: {value}", "usage_error")
            argv.extend(("--require-surface", value))
        for value in args.allow_validator_error_code or ():
            argv.extend(("--allow-validator-error-code", value))
        script = "repo_docs_dogfood.py"
    else:
        argv = []
        database = args.database
        if command == "index" and args.action == "rebuild":
            database = str(state_path(root, database or DEFAULT_DATABASE))
        if database is not None:
            argv.extend(("--database", database))
        if command == "search":
            if args.limit > 100:
                raise CliError("invalid_limit", "Search limit must be between 1 and 100.", "usage_error")
            argv.extend(("search", "--mode", args.mode, "--limit", str(args.limit), "--", args.query))
        elif command == "traverse":
            if args.hops > 2 or args.limit > 12:
                raise CliError("invalid_traversal_bounds", "Traverse accepts at most 2 hops and 12 pages.", "usage_error")
            argv.extend(("traverse", "--hops", str(args.hops), "--limit", str(args.limit), "--", args.start))
        else:
            argv.append(args.action)
            if args.no_trigram:
                if args.action != "rebuild":
                    raise CliError("invalid_index_option", "--no-trigram requires index rebuild.", "usage_error")
                argv.append("--no-trigram")
        script = "repo_docs_retrieval.py"
    code, data, diagnostics = run_script(root, script, argv)
    actions = []
    status = "ok" if code == 0 else "error"
    if command in {"search", "traverse"} and code != 0:
        actions.append(action("repo_docs.py index status", "Check local index availability.", "[R]"))
    return status, data, diagnostics, actions


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass
    argv = sys.argv[1:] if argv is None else argv
    common = common_parser()
    parser, sub = build_parser(common)
    settings = argparse.Namespace(repo_root=".", format="json", compact=False, help_json=False)
    command = "repo_docs"
    safety = "[R]"
    root = Path.cwd()
    try:
        settings, remaining = common.parse_known_args(argv, namespace=settings)
        command = remaining[0] if remaining and remaining[0] in sub else "repo_docs"
        if settings.help_json:
            emit_json(help_payload(command, sub.get(command, parser)), settings.compact)
            return EXIT_CODES["ok"]
        safety = COMMANDS.get(command, ("[R]", ""))[0]
        root = Path(settings.repo_root).resolve()
        args = parser.parse_args(remaining)
        command = args.command
        safety = command_safety(args)
        if not root.is_dir():
            raise CliError("repo_root_missing", "Repository root must be an existing directory.", "usage_error")
        handler = {"orient": orient, "impact": impact, "drift": drift, "gate": gate}.get(command, dispatch)
        status, data, diagnostics, actions = handler(root, args)
        payload = envelope(command, safety, root, status, data, diagnostics, actions)
        if command == "orient":
            trim_orient(payload, args.max_chars, settings.format == "json" and settings.compact)
    except CliError as exc:
        payload = envelope(command, safety, root, exc.status, error={"code": exc.code, "message": str(exc)})
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        payload = envelope(command, safety, root, "error", error={"code": "command_failed", "message": str(exc)})
    if settings.format == "text":
        emit_text(payload)
    else:
        emit_json(payload, settings.compact)
    return payload["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
