#!/usr/bin/env python3
"""Agent-facing CLI for repository orientation, drift, and completion checks."""

from __future__ import annotations

import sys

# Read-only commands must leave the installed skill and target untouched.
sys.dont_write_bytecode = True

import argparse
import errno
import hashlib
import importlib.util
import json
import locale
import math
import os
import posixpath
import re
import shlex
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

SCHEMA_VERSION = "repo-docs-cli/v1"
HELP_SCHEMA_VERSION = "repo-docs-cli-help/v1"
EXIT_CODES = {
    "ok": 0,
    "error": 1,
    "usage_error": 2,
    "drift_detected": 3,
    "gate_blocked": 4,
    "stale_receipt": 5,
    "stuck_loop": 6,
}
COMMAND_GROUPS = {
    "core_loop": ("Core Loop (start here)", {
        "orient": ("[R]", "Compile the context to read before editing.",
                   ("orient --paths src/app.py", 'orient --task "check configuration"')),
        "impact": ("[R]", "Classify changes and recommend a verification gear.",
                   ("impact", "impact --changed-files state/changed.txt")),
        "verify": ("[L]", "Select and run configured feature checks. Defaults to impacted changes.",
                   ("verify --impacted --dry-run", "verify --feature repo-docs-harness")),
        "gate": ("[L]", "Run checks and validate or verify completion.",
                 ("gate --gear fast", "gate --gear full --finalize")),
    }),
    "governance_loop": ("Governance & Autonomous Loop", {
        "features": ("[R]", "Read the workflow and verification map.",
                     ("features", "features --path src/app.py")),
        "drift": ("[R]", "Find discrepancies between live code and current docs.",
                  ("drift", "drift --include-tests")),
        "loop": ("[L]", "Track verification rounds and stop on repeated blockers or exhausted budgets.",
                 ('loop start --goal "verify the configuration change"', "loop step --verify-impacted")),
        "review-packet": ("[R]", "Prepare a review packet with an excerpt of unstaged tracked edits.",
                          ("review-packet", "review-packet --max-diff-chars 4000")),
    }),
    "retrieval_setup": ("Retrieval & Setup", {
        "search": ("[R]", "Find candidate Markdown passages in the local index.",
                   ('search "configuration contract"', 'search --mode literal "API settings"')),
        "traverse": ("[R]", "Follow links through the local Markdown index.",
                     ("traverse docs/README.md", "traverse AGENTS.md --hops 1 --limit 5")),
        "index": ("[R]", "Check or rebuild the local Markdown index.",
                  ("index status", "index rebuild")),
        "bootstrap": ("[M]", "Create the missing Repo Docs scaffold.",
                      ("bootstrap --dry-run", "bootstrap --profile minimal --retrieval off")),
        "dogfood": ("[R]", "Verify the Repo Docs inventory and read-only behavior.",
                    ("dogfood", "dogfood --include-build-dirs")),
    }),
}
COMMANDS = {name: spec for _, commands in COMMAND_GROUPS.values() for name, spec in commands.items()}
LOOP_ACTIONS = {
    "start": ("[L]", "Start or replace a verification session with a goal and budgets.",
              ('loop start --goal "check documentation"', 'loop start --goal "check API" --max-rounds 3')),
    "step": ("[L]", "Run the next verification round and emit a turn.end continuation decision.",
             ("loop step --gear fast", "loop step --gear full --verify-impacted")),
    "steer": ("[L]", "Record human guidance, reset repeated-blocker state, and optionally extend budgets.",
              ('loop steer --note "switch to fixture database"',
               'loop steer --note "extend after root-cause fix" --add-rounds 2 --add-seconds 600')),
    "status": ("[R]", "Inspect the current session and its remaining budgets.",
               ("loop status", "loop status --format text")),
    "reset": ("[L]", "Clear the local loop state.",
              ("loop reset", "loop reset --format text")),
}
RECIPE = "orient -> edit -> impact -> gate --finalize -> gate --verify-finalized"
VERIFY_DEFAULT_MODE = "impacted"
SAFETY_LEGEND = "[R] read-only | [L] local state | [M] repository mutation"
SCRIPTS = Path(__file__).resolve().parent
CHANGED_LIST = "state/repo-docs-changed.txt"
DEFAULT_RECEIPT = "state/repo_docs_finalize.json"
DEFAULT_HARNESS = "intelligence/policies/harness.yaml"
DEFAULT_LESSONS = "intelligence/policies/lessons.yaml"
DEFAULT_DATABASE = "state/repo_docs_index.sqlite"
REDACTED = "[REDACTED]"
TRUNCATION_MARK = "\n...[truncated]...\n"
TRUNCATION_HEADER_RE = re.compile(r"^\[truncated \d+ chars, middle removed\]\n")
SECRET_KEY = (
    r"(?:api[_-]?key|access[_-]?key|private[_-]?key|authorization|"
    r"access[_-]?tokens?|refresh[_-]?tokens?|client[_-]?secrets?|"
    r"cookies?|secrets?|tokens?|password|passwd|bearer|credentials?|"
    r"desktop[_-]?ticket|dpapi[_-]?blob|session[_-]?key)"
)
SECRET_KEY_RE = re.compile(rf"(?:^|[_-]){SECRET_KEY}(?:$|[_-])", re.IGNORECASE)
SECRET_LIST_VALUE = r"""\[(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\]"'])*(?:\]|\Z)"""
SECRET_ASSIGNMENT = re.compile(
    rf"""(?<![\w-])(["']?(?:[\w-]*[_-])?{SECRET_KEY}["']?\s*[:=]\s*)"""
    rf"(?!{re.escape(TRUNCATION_MARK[1:])})"  # Preserve an excerpt seam after a clipped assignment.
    rf"""({SECRET_LIST_VALUE}|"(?:\\.|[^"\\\r\n])*(?:"|$)|'(?:\\.|[^'\\\r\n])*(?:'|$)|"""
    r"""(?:(?:bearer|basic)\s+)?[^\s,;\x22\x27\[\]{}]+)""",
    re.IGNORECASE | re.MULTILINE,
)
SECRET_TOKEN = re.compile(
    r"(?<![\w-])(?:Bearer[ \t]+[A-Za-z0-9._~+/=-]+|"
    r"sk-[A-Za-z0-9_-]+|ghp_[A-Za-z0-9_]+|AIza[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
SECRET_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)",
    re.DOTALL,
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
        value = SECRET_PRIVATE_KEY.sub(REDACTED, value)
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
                "stuck_loop": "The verification loop reached its blocker or budget limit.",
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


def common_parser(*, inherit=False):
    parser = Parser(add_help=False, allow_abbrev=False)
    def default(value):
        return argparse.SUPPRESS if inherit else value

    parser.add_argument("--repo-root", default=default("."), metavar="PATH", help="Repository root (default: .).")
    parser.add_argument("--format", choices=("json", "text"), default=default("json"), help="Output format (default: json).")
    parser.add_argument("--compact", action="store_true", default=default(False), help="Write JSON on a single line.")
    parser.add_argument("--help-json", action="store_true", default=default(False),
                        help="Print the machine-readable command schema.")
    return parser


def command_help(spec, override=""):
    badge, summary, examples = spec
    desc = f"{badge} {override}".rstrip()
    return {
        "allow_abbrev": False,
        "formatter_class": argparse.RawDescriptionHelpFormatter,
        "description": f"{desc}\nWhen to use: {summary}",
        "epilog": "Examples:\n" + "\n".join(f"  repo_docs.py {example}" for example in examples),
    }


def build_parser(common):
    groups = "\n\n".join(
        title + "\n" + "\n".join(f"  {name:<14} {spec[0]} {spec[1]}" for name, spec in members.items())
        for title, members in COMMAND_GROUPS.values()
    )
    exit_codes = " | ".join(f"{number} {status}" for status, number in EXIT_CODES.items())
    parser = Parser(
        prog="repo_docs.py", parents=[common], allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Repo Docs CLI. " + SAFETY_LEGEND,
        epilog=f"{groups}\n\nExit codes: {exit_codes}\nRecipe: {RECIPE}\n"
               "Use verify --impacted for configured checks and drift for structural discrepancies.\n"
               "Run 'repo_docs.py <command> --help' (or '<command> --help-json') for command details.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub = {
        name: commands.add_parser(name, parents=[common], **command_help(spec, safety_override(name)))
        for name, spec in COMMANDS.items()
    }

    orient_parser = sub["orient"]
    orient_parser.add_argument("--task", help="Work description to search in the index.")
    orient_parser.add_argument("--paths", nargs="+", metavar="PATH", help="Paths to classify.")
    orient_parser.add_argument("--max-chars", type=positive_int, default=8000, help="Maximum serialized context size.")
    orient_parser.add_argument("--log-entries", type=nonnegative_int, default=5, help="Recent log entry limit.")
    orient_parser.add_argument(
        "--active-plans", type=nonnegative_int, default=10, help="Active plan limit, newest first (default: 10)."
    )
    orient_parser.add_argument("--search-limit", type=nonnegative_int, default=5, help="Retrieval candidate limit.")

    impact_parser = sub["impact"]
    impact_parser.add_argument("--changed-files", metavar="PATH", help="Newline-delimited input path list.")
    impact_parser.add_argument("--write-changed-list", nargs="?", const=CHANGED_LIST, metavar="PATH",
                               help=f"Write the normalized list under state/ (default: {CHANGED_LIST}).")

    sub["drift"].add_argument("--include-tests", action="store_true", help="Include test directories in the mapping check.")

    features_parser = sub["features"]
    features_parser.add_argument("--path", action="append", metavar="PATH", help="Filter by related repository path. Repeatable.")
    features_parser.add_argument("--id", metavar="ID", help="Filter by feature identifier.")

    verify_parser = sub["verify"]
    verify_modes = verify_parser.add_mutually_exclusive_group()
    verify_modes.add_argument("--impacted", action="store_true", help="Select checks for changed paths (default).")
    verify_modes.add_argument("--feature", metavar="NAME", help="Select checks by feature or check name.")
    verify_modes.add_argument("--all", action="store_true", help="Select all configured feature checks.")
    verify_parser.add_argument("--changed-files", metavar="PATH", help="Newline-delimited input path list.")
    verify_parser.add_argument("--harness", metavar="PATH", help=f"Harness policy (default: {DEFAULT_HARNESS}).")
    verify_parser.add_argument("--dry-run", action="store_true", help="Preview selection without running checks or writing evidence.")

    loop_actions = sub["loop"].add_subparsers(dest="action", required=True)
    inherited_common = common_parser(inherit=True)
    loop_parsers = {
        name: loop_actions.add_parser(name, parents=[inherited_common], help=spec[1], **command_help(spec))
        for name, spec in LOOP_ACTIONS.items()
    }
    start_parser = loop_parsers["start"]
    start_parser.add_argument("--goal", required=True, help="Verification goal.")
    start_parser.add_argument("--max-rounds", type=positive_int, default=5, help="Round budget (default: 5).")
    start_parser.add_argument("--max-repeated-blockers", type=positive_int, default=2, help="Consecutive blocker limit (default: 2).")
    start_parser.add_argument("--time-budget-seconds", type=positive_int, default=1800, help="Time budget in seconds (default: 1800).")
    step_parser = loop_parsers["step"]
    step_parser.add_argument("--gear", choices=("auto", "fast", "full"), default="auto", help="Check gear (default: auto).")
    step_parser.add_argument("--verify-impacted", action="store_true", help="Run impacted feature checks before the gate.")
    step_parser.add_argument("--harness", metavar="PATH", help=f"Harness policy (default: {DEFAULT_HARNESS}).")
    step_parser.add_argument("--skip-harness", action="store_true", help="Run the validator alone in the gate.")
    step_parser.add_argument("--changed-files", metavar="PATH", help="Newline-delimited input path list.")
    step_parser.add_argument("--user-input-waiting", action="store_true",
                             help="Veto automatic continuation because user input is waiting.")
    steer_parser = loop_parsers["steer"]
    steer_parser.add_argument("--note", required=True, help="Human steering guidance.")
    steer_parser.add_argument("--add-rounds", type=nonnegative_int, default=0,
                              help="Additional rounds to add to max_rounds (default: 0).")
    steer_parser.add_argument("--add-seconds", type=nonnegative_int, default=0,
                              help="Additional seconds to add to time_budget_seconds (default: 0).")

    review_parser = sub["review-packet"]
    review_parser.add_argument("--changed-files", metavar="PATH",
                               help="Newline-delimited input path list for impact and invariants.")
    review_parser.add_argument("--max-diff-chars", type=nonnegative_int, default=12000, help="Redacted diff limit (default: 12000).")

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
    return parser, sub, loop_parsers


def safety_override(command):
    return {
        "impact": "[L] with --write-changed-list.",
        "gate": "[R] with --verify-finalized.",
        "verify": "[R] with --dry-run.",
        "loop": "[R] for status.",
        "bootstrap": "[R] with --dry-run.",
        "index": "[L] for rebuild.",
    }.get(command, "")


def command_safety(args):
    if args.command == "impact" and args.write_changed_list is not None:
        return "[L]"
    if args.command == "gate" and args.verify_finalized:
        return "[R]"
    if args.command == "verify" and args.dry_run:
        return "[R]"
    if args.command == "loop":
        return LOOP_ACTIONS[args.action][0]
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
            "default": None if item.default == argparse.SUPPRESS else item.default,
            "type": ("boolean" if isinstance(item.default, bool)
                     or isinstance(item.const, bool)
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


def help_payload(command, parser, loop_action=None, loop_parsers=None):
    grouped = [
        {"id": group, "title": title, "commands": [name for name in members if command in (None, name)]}
        for group, (title, members) in COMMAND_GROUPS.items()
        if command is None or command in members
    ]
    commands = {
        name: {
            "safety": COMMANDS[name][0],
            "summary": COMMANDS[name][1],
            "safety_override": safety_override(name),
            "group": group["id"],
            "examples": ["repo_docs.py " + example for example in COMMANDS[name][2]],
        }
        for group in grouped for name in group["commands"]
    }
    spec = LOOP_ACTIONS[loop_action] if loop_action else COMMANDS.get(
        command, ("[R]", "Repo Docs command reference.", ("--help-json", "orient --help"))
    )
    badge, summary, examples = spec
    payload = {
        "schema_version": HELP_SCHEMA_VERSION,
        "command": command or "repo_docs",
        "safety": badge,
        "safety_override": safety_override(command),
        "safety_legend": SAFETY_LEGEND,
        "summary": summary,
        "group": grouped[0]["id"] if command else None,
        "examples": ["repo_docs.py " + example for example in examples],
        "command_groups": grouped,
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
    if parser._mutually_exclusive_groups:
        payload["mutually_exclusive"] = [
            [item.dest for item in group._group_actions]
            for group in parser._mutually_exclusive_groups
        ]
    if command == "verify":
        payload["default_mode"] = VERIFY_DEFAULT_MODE
    if loop_action:
        payload["action"] = loop_action
        payload["safety_override"] = ""
        commands[command].update({
            key: payload[key] for key in ("safety", "safety_override", "summary", "examples")
        })
    elif command == "loop":
        payload["actions"] = {
            name: {
                "safety": badge, "summary": summary,
                "examples": ["repo_docs.py " + example for example in examples],
                "params": help_params(loop_parsers[name]),
            }
            for name, (badge, summary, examples) in LOOP_ACTIONS.items()
        }
    return payload


@cache
def load_sibling(stem):
    spec = importlib.util.spec_from_file_location(stem, SCRIPTS / f"{stem}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[stem] = module
    spec.loader.exec_module(module)
    return module


def run_script(root, basename, argv, ephemeral_path=None):
    python = [sys.executable, "-B"]
    if sys.flags.no_site:
        python.append("-S")
    completed = subprocess.run(
        [*python, str(SCRIPTS / basename), "--repo-root", str(root), *argv],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    stdout, stderr = completed.stdout, completed.stderr
    diagnostics = {"delegate_exit_code": completed.returncode}
    if ephemeral_path is not None:
        diagnostics["ephemeral_changed_list"] = True
        for alias in {str(ephemeral_path), ephemeral_path.as_posix()}:
            stdout = stdout.replace(alias, CHANGED_LIST)
            for ensure_ascii in (True, False):
                stdout = stdout.replace(json.dumps(alias, ensure_ascii=ensure_ascii)[1:-1], CHANGED_LIST)
            stderr = stderr.replace(alias, CHANGED_LIST)
    if stderr:
        diagnostics["stderr_tail"] = scrub_secrets(stderr)[-1000:]
    try:
        data = json.loads(stdout)
        if isinstance(data, dict):
            return completed.returncode, data, diagnostics
    except ValueError:
        pass
    if stdout:
        diagnostics["stdout_tail"] = scrub_secrets(stdout)[-1000:]
    diagnostics["delegate_json_missing"] = True
    return completed.returncode or 1, {}, diagnostics


def state_path(root, path):
    """Resolve a writable path inside the repository's local state directory."""
    state = root / "state"
    resolved = (root / path).resolve()
    if state.resolve() != state or state not in resolved.parents:
        raise CliError("state_path_required", f"Writable path must stay under state/: {path}", "usage_error")
    return resolved


def retry_windows_permission(operation, *args, **kwargs):
    if os.name == "nt":
        for delay in (0.02, 0.04, 0.08, 0.16):
            try:
                return operation(*args, **kwargs)
            except PermissionError:
                time.sleep(delay)
    return operation(*args, **kwargs)


def atomic_replace(src: Path, dst: Path):
    retry_windows_permission(os.replace, src, dst)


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


IMPACT_RATIO_RE = re.compile(r"^\d+/\d+$")
IMPACT_ROOT_EXTENSIONS = frozenset({
    ".md", ".py", ".toml", ".yaml", ".yml", ".json", ".txt", ".sh", ".ps1",
    ".js", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go", ".sql", ".cfg", ".ini",
    ".lock", ".html", ".css",
})


def is_impact_path_candidate(root, candidate, normalized, changed_set):
    if normalized in changed_set:
        return True
    resolved = in_repo(root, root / normalized)
    if resolved is not None and resolved.exists():
        return True
    if any(ch.isspace() for ch in candidate) or candidate.startswith(("+", "-")):
        return False
    if "/" in normalized:
        return not IMPACT_RATIO_RE.fullmatch(normalized) and any(ch.isalpha() for ch in normalized)
    return Path(normalized).suffix.lower() in IMPACT_ROOT_EXTENSIONS


def impact_data(root, changed):
    validator = load_sibling("validate_repo_docs_intelligence")
    canonical = [path for path in changed if path == "AGENTS.md" or path.startswith(("docs/", "intelligence/"))]
    entrypoints = [path for path in changed if validator.is_entrypoint_path(path)]
    sources = [
        path for path in changed if path.endswith(validator.CODE_SOURCE_EXTENSIONS)
        and not path.startswith(("docs/", "intelligence/", "wiki/")) and not validator.is_test_path(path)
    ]
    contracts = [
        path for path in changed if Path(path).suffix.lower() in {".sql", ".yaml", ".yml"}
        and not validator.is_test_path(path)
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
    features = read_features(root)
    if features is not None:
        data["impacted_features"] = impacted_features(features, changed)
    summary = read_repo_document(root, root / "docs/IMPACT_SUMMARY.md")
    if summary is not None:
        section = validator.extract_impact_section(summary, "changed")
        changed_set = set(changed)
        declared = set()
        for candidate in re.findall(r"`([^`\r\n]+)`", section):
            if candidate.startswith(("--", "http://", "https://")):
                continue
            try:
                normalized_list = normalized_changes(root, [candidate])
            except CliError:
                continue
            for item in normalized_list:
                if is_impact_path_candidate(root, candidate, item, changed_set):
                    declared.add(item)
        data["impact_summary_diff"] = {
            "missing_in_summary": sorted(changed_set - declared),
            "extra_in_summary": sorted(declared - changed_set),
        }
    return data


def impact(root, args):
    files = changed_files(root, args.changed_files)
    data = impact_data(root, files)
    diagnostics = {}
    matched_lessons = matched_lessons_for_paths(root, files, diagnostics)
    if matched_lessons is not None:
        data["matched_lessons"] = matched_lessons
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
    if data.get("impacted_features"):
        actions.insert(0, action("repo_docs.py verify --impacted", "Run checks for affected features.", "[L]"))
    return "ok", data, diagnostics, actions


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


def lifecycle_records(root, validator, patterns, fields, active_only=False, newest_first=False):
    paths = {path for pattern in patterns for path in root.glob(pattern)}
    dated_records = []
    date_re = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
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
        rel_path = path.relative_to(root).as_posix()
        record = {"path": rel_path}
        for field in fields:
            values = validator.metadata_values(metadata.get(field))
            if values:
                record[field] = "; ".join(values)
        date_key = ""
        if newest_first:
            for candidate in (*validator.metadata_values(metadata.get("last_updated")), rel_path):
                if match := date_re.search(candidate):
                    date_key = match.group(1)
                    break
        dated_records.append((date_key, rel_path, record))
    if newest_first:
        dated_records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in dated_records]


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
    if in_repo(root, directory) is None:
        return {"files": files, "yaml_keys": yaml_keys}
    if validator.yaml is not None:
        yaml_loader = validator.yaml.safe_load
        yaml_errors = (OSError, UnicodeError, RecursionError, validator.yaml.YAMLError)
    else:
        yaml_loader = load_sibling("repo_docs_yaml").parse_simple_yaml
        yaml_errors = (OSError, UnicodeError, RecursionError, ValueError)
    for path in sorted(directory.rglob("*")):
        resolved = in_repo(root, path)
        if resolved is None or not resolved.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        files.append(relative)
        if path.suffix.lower() not in {".yaml", ".yml"}:
            continue
        try:
            payload = yaml_loader(resolved.read_text(encoding="utf-8"))
        except yaml_errors:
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


def target_context(root, paths, entries, validator):
    registered = {entry["path"] for entry in entries if entry["resolved"]}
    targets = []
    for raw_path in paths:
        path = root / raw_path.replace("\\", "/")
        resolved = in_repo(root, path)
        lexical = Path(os.path.abspath(path))
        relative = lexical.relative_to(root).as_posix() if lexical.is_relative_to(root) else raw_path
        parts = Path(relative).parts
        first_part = parts[0] if parts else ""
        if validator.is_test_path(relative) or first_part in TEST_DIRECTORIES:
            category = "test"
        elif first_part in {"docs", "wiki", "intelligence"}:
            category = first_part
        elif relative in registered or validator.is_entrypoint_path(relative):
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
    adrs = lifecycle_records(
        root, validator, ("docs/adr/*.md", "docs/ADR*.md"),
        ("decision_id", "decision_status", "implementation_status", "title"),
    )
    all_active_plans = lifecycle_records(
        root, validator, ("docs/plans/*.md", "docs/*PLAN*.md"),
        ("plan_id", "status", "title", "next_action"), active_only=True, newest_first=True,
    )
    plan_limit = getattr(args, "active_plans", 10)
    active_plans = all_active_plans[:plan_limit]
    if len(all_active_plans) > len(active_plans):
        diagnostics["active_plans_limited"] = {
            "shown": len(active_plans),
            "total": len(all_active_plans),
        }
    data = {
        "reading_order": reading_order,
        "entrypoints": entries,
        "live_legacy_dependencies": [
            path.relative_to(root).as_posix()
            for path in validator.collect_live_legacy_dependencies(root)
        ],
        "active_adrs": [
            adr for adr in adrs if adr.get("decision_status", "").lower() not in {"superseded", "rejected"}
        ],
        "active_plans": active_plans,
        "recent_log_entries": recent_log(root, validator, args.log_entries),
        "intelligence_summary": intelligence_inventory(root, validator, diagnostics),
        "retrieval": orient_retrieval(root, args.task, args.search_limit, diagnostics),
        "target_paths_context": target_context(root, args.paths or (), entries, validator),
    }
    if args.paths:
        matched_lessons = matched_lessons_for_paths(
            root, [item["path"] for item in data["target_paths_context"]], diagnostics
        )
        if matched_lessons is not None:
            data["matched_lessons"] = matched_lessons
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
        (data, "matched_lessons"),
        (data["intelligence_summary"], "files"),
        (envelope, "next_actions"),
        (data, "target_paths_context"),
        (data, "live_legacy_dependencies"),
        (data, "entrypoints"),
        (data, "reading_order"),
    ):
        if key in container and trim_prefix(container, key):
            return
    if not fits():
        envelope["data"] = {}
        envelope["diagnostics"] = {"truncated": True}
        if not fits():
            raise CliError(
                "max_chars_too_small", "The budget is smaller than the required response envelope.", "usage_error"
            )


def strip_container_fences(text):
    # Recognize fences inside Markdown list and quote containers as well.
    lines = []
    fence = ""
    fence_quotes = 0
    for line in text.splitlines():
        prefix = re.match(r"^(?:[ \t]*(?:>[ \t]?|(?:[-+*]|\d+[.)])[ \t]+))*", line)[0]
        quotes = prefix.count(">")
        content = line[len(prefix):]
        mark = re.match(r"^\s*(`{3,}|~{3,})(.*)$", content)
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
    return "\n".join(lines)


def markdown_link_targets(text, validator):
    visible = validator.strip_markdown_code(strip_container_fences(text))
    visible = re.sub(r"(`+)(?:(?!\1).)*\1", "", visible)
    visible = re.sub(r"(?<!\\)((?:\\\\)*)\\\[", r"\1", visible)
    destinations = validator.markdown_inline_destinations(visible)
    destinations.extend(validator.markdown_reference_destinations(visible))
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


FEATURE_MAP_PATH = "docs/FEATURES.md"
FEATURE_HEADERS = {
    "name": ("기능", {"feature", "features"}),
    "entrypoints": ("진입", {"entrypoint", "entrypoints", "entry", "access"}),
    "owners": ("모듈", {"owner", "owners", "module", "modules", "code"}),
    "verify_commands": ("검증", {"verify", "verification", "command", "commands", "test", "tests"}),
    "invariants": ("불변식", {"invariant", "invariants", "recovery", "failure"}),
}
FEATURE_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
FEATURE_TABLE_TOKEN = re.compile(rf"{FEATURE_CODE_SPAN.pattern}|(?<!\\)\|")
FEATURE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")


def feature_cells(line):
    line = line.strip()
    cells = []
    start = 0
    for token in FEATURE_TABLE_TOKEN.finditer(line):
        if token.group() == "|":
            cells.append(line[start:token.start()].strip().replace(r"\|", "|"))
            start = token.end()
    if not cells:
        return []
    cells.append(line[start:].strip().replace(r"\|", "|"))
    if line.startswith("|"):
        cells.pop(0)
    if start == len(line):
        cells.pop()
    return cells


def feature_columns(cells):
    columns = {}
    for index, header in enumerate(cells):
        words = set(re.findall(r"[a-z]+", header.casefold()))
        for field, (korean, english) in FEATURE_HEADERS.items():
            if korean in header or english & words:
                columns.setdefault(field, index)
    return columns


def feature_rows(text):
    lines = strip_container_fences(text).splitlines()
    index = 0
    while index + 1 < len(lines):
        headers = feature_cells(lines[index])
        separator = feature_cells(lines[index + 1])
        columns = feature_columns(headers)
        if ("name" not in columns or len(headers) != len(separator)
                or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator)):
            index += 1
            continue
        index += 2
        while index < len(lines) and (cells := feature_cells(lines[index])):
            row = {field: cells[column] for field, column in columns.items() if column < len(cells)}
            if row.get("name"):
                yield row
            index += 1


def read_features(root):
    source = root / FEATURE_MAP_PATH
    text = read_repo_document(root, source)
    if text is None:
        return None
    validator = load_sibling("validate_repo_docs_intelligence")
    records = []
    identifiers = set()
    for number, row in enumerate(feature_rows(text), start=1):
        name = row["name"]
        slug = ""
        for span in FEATURE_CODE_SPAN.finditer(name):
            token = span[2].strip()
            if FEATURE_ID.fullmatch(token):
                slug = token
                name = (name[:span.start()] + name[span.end():]).strip(" \t()") or token
                break
        slug = slug or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or f"feature-{number:02d}"
        feature_id = slug
        suffix = 2
        while feature_id.casefold() in identifiers:
            feature_id = f"{slug}-{suffix}"
            suffix += 1
        identifiers.add(feature_id.casefold())
        owners = set()
        for target in markdown_link_targets(row.get("owners", ""), validator):
            target = target.replace("\\", "/")
            if not target.startswith("/") and (owner := local_link(root, source, target)) is not None:
                owners.add(owner.relative_to(root).as_posix())
        commands = FEATURE_CODE_SPAN.findall(row.get("verify_commands", ""))
        records.append({
            "id": feature_id,
            "name": name,
            "entrypoints": row.get("entrypoints", ""),
            "owners": sorted(owners),
            "verify_commands": [value.strip() for _, value in commands if value.strip()],
            "invariants": row.get("invariants", ""),
        })
    return records


def path_prefix_matches(path, prefix):
    prefix = prefix.rstrip("/")
    return bool(prefix) and (path == prefix or path.startswith(prefix + "/"))


def feature_matches_paths(feature, paths):
    return any(
        path_prefix_matches(path, owner) or path_prefix_matches(owner, path)
        or path_prefix_matches(path, posixpath.dirname(owner))
        for owner in feature["owners"] for path in paths
    )


def impacted_features(records, paths):
    return [
        {key: value for key, value in feature.items() if key != "entrypoints"}
        for feature in records or () if feature_matches_paths(feature, paths)
    ]


def features(root, args):
    records = read_features(root)
    paths = normalized_changes(root, args.path or [])
    selected = [
        feature for feature in records or ()
        if (args.id is None or args.id.casefold() == feature["id"].casefold())
        and (not paths or feature_matches_paths(feature, paths))
    ]
    return "ok", {"present": records is not None, "features": selected}, {}, []


def verification_command_paths(command, validator):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.escape = ""  # Keep Windows separators while still recognizing quoted paths.
    lexer.commenters = ""
    try:
        arguments = list(lexer)
    except ValueError:
        return []
    extensions = (*validator.CODE_CONTRACT_EXTENSIONS, ".sh", ".ps1", ".bat", ".cmd")
    paths = set()
    for index, argument in enumerate(arguments):
        if index and arguments[index - 1] in {"-c", "-m", "-Command"}:
            continue
        if argument.startswith("-") and "=" in argument:
            argument = argument.split("=", 1)[1]
        path = argument.replace("\\", "/")
        if (not path.startswith(("/", "-")) and ":" not in path
                and path.lower().endswith(extensions)):
            paths.add(posixpath.normpath(path))
    return sorted(paths)


def verification_path_exists(root, path):
    resolved = in_repo(root, root / path)
    if resolved is None:
        return False
    if not any(character in path for character in "*?["):
        return resolved.is_file()
    try:
        return any(
            (match := in_repo(root, candidate)) is not None and match.is_file()
            for candidate in root.glob(resolved.relative_to(root).as_posix())
        )
    except ValueError:
        return False


def dead_verification_commands(root, records, validator):
    dead = []
    for feature in records:
        for command in feature["verify_commands"]:
            paths = verification_command_paths(command, validator)
            missing = [path for path in paths if not verification_path_exists(root, path)]
            if missing:
                dead.append({"feature_id": feature["id"], "command": command, "missing_paths": missing})
    return dead


def module_has_source(root, directory, validator, include_tests):
    ignored = validator.IGNORED_SCAN_DIRS | UNMAPPED_EXCLUDED
    if not include_tests:
        ignored = ignored | TEST_DIRECTORIES
    for folder, subdirectories, files in os.walk(directory):
        subdirectories[:] = [
            name for name in subdirectories
            if name not in ignored and not name.startswith(".")
            and not (Path(folder) / name / "pyvenv.cfg").is_file()
        ]
        for file in files:
            path = Path(folder) / file
            if (
                path.suffix.lower() in validator.CODE_SOURCE_EXTENSIONS
                and not file.startswith(".")
                and (include_tests or not validator.is_test_path(path.relative_to(root).as_posix()))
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
        missing_from = [
            path for path, content in surfaces.items()
            if not any(validator.entrypoint_is_documented(content, entry["name"], spelling) for spelling in targets)
        ]
        if missing_from:
            undocumented.append({**entry, "missing_from": missing_from})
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
        {path: strip_container_fences(docs.get(path, "")) for path in (current_path, entrypoint_map)},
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
    records = read_features(root)
    if records is not None:
        data["dead_verification_commands"] = dead_verification_commands(root, records, validator)
    next_actions = []
    if any(data.values()):
        next_actions = [
            action("repo_docs.py orient", "Open current docs and trace the reported drift.", "[R]"),
            action("repo_docs.py impact", "Check documentation surfaces after edits.", "[R]"),
        ]
        return "drift_detected", data, {}, next_actions
    return "ok", data, {}, next_actions


HARNESS_SECTIONS = ("fast_checks", "full_checks", "benchmarks", "feature_checks")
HARNESS_CHECK_FIELDS = {
    "name", "cmd", "timeout_seconds", "required", "cwd",
    "expect_json_field", "min_value", "max_value",
}
VERIFICATION_SCHEMA = "repo-docs-verification/v1"


def finite_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def harness_checks(path, gear):
    raw = path.read_text(encoding="utf-8-sig")
    try:
        data = load_sibling("repo_docs_yaml").parse_simple_yaml(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid harness YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Harness root must be a mapping.")
    unknown = data.keys() - {"metadata", *HARNESS_SECTIONS}
    if unknown:
        raise ValueError(f"Unknown harness sections: {', '.join(sorted(unknown))}.")
    for section, value in data.items():
        if value is None:
            raise ValueError(f"Harness section {section} must not be null.")

    checks = []
    for section in HARNESS_SECTIONS:
        entries = data.get(section, [])
        if not isinstance(entries, list):
            raise ValueError(f"{section} must be a list of mappings.")
        for index, entry in enumerate(entries, 1):
            where = f"{section}[{index}]"
            fields = HARNESS_CHECK_FIELDS | {"feature", "paths"} if section == "feature_checks" else HARNESS_CHECK_FIELDS
            if not isinstance(entry, dict) or entry.keys() - fields:
                raise ValueError(f"{where} must use supported check fields.")
            check = {"timeout_seconds": 60, "required": True, "cwd": ".", **entry}
            text_fields = ("name", "cmd", "cwd", "feature") if "feature" in check else ("name", "cmd", "cwd")
            for key in text_fields:
                if not isinstance(check.get(key), str) or not check[key].strip():
                    raise ValueError(f"{where}.{key} must be a non-empty string.")
            if "paths" in check:
                paths = check["paths"]
                if not isinstance(paths, list) or not paths or any(
                    not isinstance(value, str) or not value.strip() for value in paths
                ):
                    raise ValueError(f"{where}.paths must be a non-empty list of non-empty strings.")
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
            if section == "feature_checks":
                selected = gear == "feature"
            else:
                selected = gear == "full" or (gear == "fast" and section == "fast_checks")
            if selected:
                checks.append((section, check))
    return checks


def local_output_text(output):
    if not isinstance(output, bytes):
        return output or ""
    encodings = ["utf-8-sig", os.environ.get("PYTHONIOENCODING", "").partition(":")[0]]
    if os.name == "nt":
        get_encoding = getattr(locale, "getencoding", None)
        encodings.append(get_encoding() if get_encoding else locale.getpreferredencoding(False))
    for encoding in filter(None, encodings):
        with suppress(LookupError, UnicodeDecodeError):
            return output.decode(encoding)
    return output.decode("utf-8", errors="replace")


def redaction_safe_cut(text, cut, *, keep_head):
    marker = text.find(REDACTED, max(0, cut - len(REDACTED) + 1), cut + len(REDACTED))
    if 0 <= marker < cut < marker + len(REDACTED):
        return marker if keep_head else marker + len(REDACTED)
    return cut


def cap_output(text, max_chars=1000):
    """Keep both head and tail within max_chars so first failures and final summaries survive."""
    text = text or ""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    header_match = TRUNCATION_HEADER_RE.match(text)
    if header_match and TRUNCATION_MARK in text[header_match.end():]:
        header = header_match[0]
        head, _, tail = text[header_match.end():].partition(TRUNCATION_MARK)
    else:
        header = f"[truncated {len(text)} chars, middle removed]\n"
        head = tail = text

    budget = max_chars - len(header) - len(TRUNCATION_MARK)
    if budget < 2:
        start = redaction_safe_cut(tail, max(0, len(tail) - max_chars), keep_head=False)
        return tail[start:]
    head_len = min(len(head), budget // 2)
    tail_len = min(len(tail), budget - head_len)
    head_end = redaction_safe_cut(head, min(len(head), budget - tail_len), keep_head=True)
    tail_start = redaction_safe_cut(tail, len(tail) - tail_len, keep_head=False)
    return f"{header}{head[:head_end]}{TRUNCATION_MARK}{tail[tail_start:]}"


def output_tail(output, max_chars=1000):
    text = scrub_secrets(local_output_text(output))
    while True:
        clipped = cap_output(text, max_chars)
        if clipped == text:
            return clipped
        # A cut into a word can expose a new credential prefix at the start of the tail.
        text = scrub_secrets(clipped)
        if text == clipped:
            return clipped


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


def stop_harness_process(proc):
    if os.name == "nt":
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, check=False, timeout=5,
            )
        with suppress(ProcessLookupError):
            proc.kill()
        return proc.communicate(timeout=5)

    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    time.sleep(0.5)
    # The shell can exit before a child in the same group has stopped.
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    return proc.communicate()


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
        command = check["cmd"]
        if "{python}" in command:
            quoted_python = (
                subprocess.list2cmdline([sys.executable])
                if os.name == "nt"
                else shlex.quote(sys.executable)
            )
            command = command.replace("{python}", quoted_python)
        proc = subprocess.Popen(
            command, shell=True, cwd=cwd, start_new_session=os.name != "nt",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
    except (OSError, OverflowError, ValueError) as exc:
        result.update(code="harness.execution_failed", message=f"Could not run check: {exc}")
        return result

    try:
        stdout, stderr = proc.communicate(timeout=check["timeout_seconds"])
    except subprocess.TimeoutExpired as initial_timeout:
        try:
            stdout, stderr = stop_harness_process(proc)
        except subprocess.TimeoutExpired as cleanup_timeout:
            stdout = cleanup_timeout.stdout or initial_timeout.stdout
            stderr = cleanup_timeout.stderr or initial_timeout.stderr
        result.update(
            status="timed_out", executed=True, code="harness.timeout",
            message=f"Check timed out after {check['timeout_seconds']} seconds.",
            stdout_tail=output_tail(stdout), stderr_tail=output_tail(stderr),
        )
        return result
    except (OSError, OverflowError, ValueError) as exc:
        with suppress(OSError, subprocess.TimeoutExpired):
            stop_harness_process(proc)
        result.update(executed=True, code="harness.execution_failed", message=f"Could not run check: {exc}")
        return result

    result.update(
        executed=True, returncode=proc.returncode,
        stdout_tail=output_tail(stdout), stderr_tail=output_tail(stderr),
    )
    if proc.returncode != 0:
        result.update(code="harness.nonzero_exit", message=f"Check exited with {proc.returncode}.")
    elif check.get("expect_json_field"):
        result["metric"], error = benchmark_metric(local_output_text(stdout), check)
        if error:
            result.update(code="harness.metric_failed", message=error)
    if "code" not in result:
        result["status"] = "passed"
    return result


def configured_harness(root, override, gear):
    path = root / (override or DEFAULT_HARNESS)
    resolved = in_repo(root, path)
    if resolved is None:
        raise ValueError("Harness policy must resolve inside the repository.")
    if override is None and not resolved.exists() and not path.is_symlink():
        return None
    return harness_checks(resolved, gear)


def harness_blockers(results, source="harness"):
    return [
        {
            "source": source, "code": check["code"], "message": check["message"],
            "name": check["name"], "section": check["section"],
        }
        for check in results
        if check["required"] and check["status"] != "passed"
    ]


def run_harness(root, args, gear):
    report = {"path": str(root / (args.harness or DEFAULT_HARNESS)), "status": "skipped", "checks": []}
    if args.skip_harness:
        return report, []
    try:
        checks = configured_harness(root, args.harness, gear)
    except (OSError, ValueError) as exc:
        report["status"] = "failed"
        return report, [{"source": "harness", "code": "harness.config_invalid", "message": str(exc)}]
    if checks is None:
        report["status"] = "missing"
        return report, []
    report["checks"] = [run_harness_check(root, section, check) for section, check in checks]
    blockers = harness_blockers(report["checks"])
    report["status"] = "failed" if blockers else "passed"
    return report, blockers


def verification_digest(payload):
    fields = {key: value for key, value in payload.items() if key != "evidence_digest"}
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def read_lessons(root):
    """Read and validate optional intelligence/policies/lessons.yaml."""
    path = in_repo(root, root / DEFAULT_LESSONS)
    if path is None or not path.is_file():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = load_sibling("repo_docs_yaml").parse_simple_yaml(raw)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("Lessons root must be a mapping.")
        unknown = data.keys() - {"metadata", "lessons"}
        if unknown:
            raise ValueError(f"Unknown lessons sections: {', '.join(sorted(unknown))}.")
        entries = data.get("lessons", [])
        if entries is None:
            raise ValueError("lessons section must not be null.")
        if not isinstance(entries, list):
            raise ValueError("lessons must be a list of mappings.")
        allowed = {"id", "scope", "paths", "rule", "verified_by", "source_note", "status"}
        parsed = []
        seen_ids = set()
        for index, entry in enumerate(entries, 1):
            where = f"lessons[{index}]"
            if not isinstance(entry, dict) or entry.keys() - allowed:
                raise ValueError(f"{where} must use supported lesson fields.")
            lesson_id = entry.get("id")
            rule = entry.get("rule")
            if not isinstance(lesson_id, str) or not lesson_id.strip():
                raise ValueError(f"{where}.id must be a non-empty string.")
            if lesson_id.strip().casefold() in seen_ids:
                raise ValueError(f"{where}.id duplicates '{lesson_id.strip()}'.")
            seen_ids.add(lesson_id.strip().casefold())
            if not isinstance(rule, str) or not rule.strip():
                raise ValueError(f"{where}.rule must be a non-empty string.")
            raw_paths = entry.get("paths")
            if not isinstance(raw_paths, list) or not raw_paths or any(
                not isinstance(value, str) or not value.strip() for value in raw_paths
            ):
                raise ValueError(f"{where}.paths must be a non-empty list of non-empty strings.")
            norm_paths = []
            for value in raw_paths:
                cleaned = value.strip().replace("\\", "/")
                norm = posixpath.normpath(cleaned)
                if cleaned.startswith("/") or norm == ".." or norm.startswith("../"):
                    raise ValueError(f"{where}.paths must stay inside the repository: '{value}'.")
                norm_paths.append(norm)
            scope = entry.get("scope", "domain")
            if scope not in ("invariant", "domain"):
                raise ValueError(f"{where}.scope must be 'invariant' or 'domain'.")
            status = entry.get("status", "active")
            if status not in ("active", "retired"):
                raise ValueError(f"{where}.status must be 'active' or 'retired'.")
            item = {
                "id": lesson_id.strip(),
                "scope": scope,
                "paths": norm_paths,
                "rule": rule.strip(),
                "status": status,
            }
            for optional in ("verified_by", "source_note"):
                if optional in entry and entry[optional] is not None:
                    if not isinstance(entry[optional], str) or not entry[optional].strip():
                        raise ValueError(f"{where}.{optional} must be a non-empty string.")
                    item[optional] = entry[optional].strip()
            parsed.append(item)
        return parsed, None
    except (OSError, ValueError) as exc:
        return None, f"Invalid lessons YAML: {exc}"


def matched_lessons_for_paths(root, target_paths, diagnostics):
    """Return active lessons whose paths match target_paths, or None if lessons.yaml is absent/invalid."""
    entries, warning = read_lessons(root)
    if warning:
        diagnostics["lessons_warning"] = warning
        return None
    if entries is None:
        return None
    normalized = [
        posixpath.normpath(path.strip().replace("\\", "/"))
        for path in target_paths if isinstance(path, str) and path.strip()
    ]
    if not normalized:
        return []
    matched = []
    for entry in entries:
        if entry["status"] != "active":
            continue
        if any(
            prefix == "." or path_prefix_matches(target, prefix) or path_prefix_matches(prefix, target)
            for prefix in entry["paths"] for target in normalized
        ):
            record = {key: value for key, value in entry.items() if key != "status"}
            matched.append(scrub_secrets(record))
    return matched


def read_verification_record(root):
    """Return the complete, unmodified local verification record or None."""
    try:
        validator = load_sibling("validate_repo_docs_intelligence")
        path = state_path(root, validator.VERIFICATION_PATH)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != VERIFICATION_SCHEMA:
            return None
        if payload["status"] not in ("ok", "gate_blocked") or payload["mode"] not in ("impacted", "feature", "all"):
            return None
        if not isinstance(payload["changed_files"], list) or not all(
            isinstance(item, str) for item in payload["changed_files"]
        ):
            return None
        if datetime.fromisoformat(payload["recorded_at"]).tzinfo is None:
            return None
        checks = payload["checks"]
        if not isinstance(checks, list) or not checks or any(
            not isinstance(check, dict) or check.get("status") not in ("passed", "failed", "timed_out")
            for check in checks
        ):
            return None
        if payload["evidence_digest"] != verification_digest(payload):
            return None
    except (CliError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return payload


def verification_evidence(root):
    """Summarize a complete, unmodified local verification record."""
    payload = read_verification_record(root)
    if payload is None:
        return None
    checks = payload["checks"]
    passed = sum(check["status"] == "passed" for check in checks)
    return {
        "status": payload["status"],
        "recorded_at": payload["recorded_at"],
        "evidence_digest": payload["evidence_digest"],
        "passed_count": passed,
        "failed_count": len(checks) - passed,
    }


def other_gate_artifact_paths(root, output):
    validator = load_sibling("validate_repo_docs_intelligence")
    names = (*validator.GATE_ARTIFACT_PATHS, validator.DEFAULT_FINALIZE_RECEIPT)
    return {in_repo(root, root / name) for name in names if name != output}


def verification_destination(root, args):
    validator = load_sibling("validate_repo_docs_intelligence")
    destination = state_path(root, validator.VERIFICATION_PATH)
    protected = other_gate_artifact_paths(root, validator.VERIFICATION_PATH)
    protected.add(in_repo(root, root / (args.harness or DEFAULT_HARNESS)))
    if args.changed_files:
        protected.add(in_repo(root, root / args.changed_files))
    if destination in protected:
        raise CliError("verify.path_conflict", "Verification evidence must use a distinct path.", "usage_error")
    return destination


def feature_check_labels(check):
    return {check[key].strip().casefold() for key in ("feature", "name") if key in check}


def check_affected_paths(check, changed):
    prefixes = [posixpath.normpath(prefix.strip().replace("\\", "/")) for prefix in check.get("paths", ())]
    return any(prefix == "." or path_prefix_matches(path, prefix) for prefix in prefixes for path in changed)


def verify(root, args):
    selector = args.feature.strip().casefold() if args.feature is not None else None
    if selector == "":
        raise CliError("verify.invalid_feature", "Feature name must be non-empty.", "usage_error")
    mode = "all" if args.all else "feature" if selector else VERIFY_DEFAULT_MODE
    files = changed_files(root, args.changed_files) if args.changed_files or mode == "impacted" else []
    data = {
        "mode": mode, "changed_files": files, "verified": False,
        "verification_status": "not_run", "selected_checks": [], "checks": [],
        "regressed_checks": [], "blockers": [],
    }
    diagnostics = {}
    try:
        configured = configured_harness(root, args.harness, "feature") or []
    except (OSError, ValueError) as exc:
        data["verification_status"] = "failed"
        data["blockers"].append({"source": "verify", "code": "harness.config_invalid", "message": str(exc)})
        return "gate_blocked", data, diagnostics, []

    if mode == "feature":
        selected = [(section, check) for section, check in configured if any(
            selector in label for label in feature_check_labels(check)
        )]
        if not selected:
            matches = [
                {"id": feature["id"], "name": feature["name"], "verify_commands": feature["verify_commands"]}
                for feature in read_features(root) or []
                if any(selector in feature[key].casefold() for key in ("id", "name"))
            ]
            if matches:
                diagnostics["feature_verification_commands"] = matches
    elif mode == "impacted":
        features = impacted_features(read_features(root) or [], files)
        labels = {feature[key].casefold() for feature in features for key in ("id", "name")}
        selected = [
            (section, check) for section, check in configured
            if feature_check_labels(check) & labels or check_affected_paths(check, files)
        ]
    else:
        selected = configured
    data["selected_checks"] = [{"section": section, **check} for section, check in selected]
    if not selected:
        data["verification_status"] = "not_configured" if not configured else "not_run"
        actions = [] if selector else [action("repo_docs.py gate --gear fast", "Run the general fast checks.", "[L]")]
        return "ok", data, diagnostics, actions
    if args.dry_run:
        data["verification_status"] = "not_run"
        return "ok", data, diagnostics, []

    destination = verification_destination(root, args)
    prior_record = read_verification_record(root)
    prior_status = (
        {
            check["name"]: check["status"]
            for check in prior_record["checks"]
            if isinstance(check.get("name"), str)
        }
        if prior_record is not None else {}
    )
    data["checks"] = [run_harness_check(root, section, check) for section, check in selected]
    data["regressed_checks"] = [
        {
            "name": check["name"],
            "previous_status": "passed",
            "current_status": check["status"],
            "code": check.get("code"),
        }
        for check in data["checks"]
        if prior_status.get(check["name"]) == "passed" and check["status"] != "passed"
    ]
    data["blockers"] = harness_blockers(data["checks"], source="verify")
    status = "gate_blocked" if data["blockers"] else "ok"
    data["verified"] = not data["blockers"]
    data["verification_status"] = "failed" if data["blockers"] else "passed"
    evidence = scrub_secrets({
        "schema_version": VERIFICATION_SCHEMA,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "changed_files": files,
        "status": status,
        "checks": data["checks"],
    })
    evidence["evidence_digest"] = verification_digest(evidence)
    if verification_destination(root, args) != destination:
        raise CliError("verify.path_conflict", "Verification evidence path was redirected during the checks.")
    atomic_write(destination, json.dumps(evidence, indent=2) + "\n")
    actions = []
    if status == "gate_blocked":
        mode_flag = "--feature <name>" if mode == "feature" else f"--{mode}"
        retry = f"repo_docs.py verify {mode_flag}"
        if args.harness:
            retry += " --harness <policy>"
        if args.changed_files:
            retry += " --changed-files <list>"
        actions.append(action(retry, "Resolve blockers and reuse the original option values.", "[L]"))
    return status, data, diagnostics, actions


def verification_temp_directory(root):
    # tempfile's default selection can fall back to the current directory.
    candidates = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
    if os.name == "nt":
        candidates.extend((
            Path.home() / "AppData/Local/Temp",
            Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp",
        ))
    else:
        candidates.extend(("/tmp", "/var/tmp", "/usr/tmp"))
    for candidate in filter(None, candidates):
        with suppress(OSError, RuntimeError, ValueError):
            directory = Path(candidate).resolve()
            if not directory.is_relative_to(root):
                return tempfile.TemporaryDirectory(dir=directory)
    raise OSError("No usable system temporary directory outside the repository.")


def validate_gate(root, args, receipt, changed_list, blockers, ephemeral_content=None):
    argv = ["--format", "json"]
    if receipt:
        argv.extend(("--receipt", str(receipt)))
    if args.verify_finalized:
        argv.append("--verify-finalized")
    elif args.finalize and not blockers:
        argv.append("--finalize")

    with ExitStack() as resources:
        ephemeral_path = None
        if ephemeral_content is not None:
            try:
                directory = resources.enter_context(verification_temp_directory(root))
                temporary_list = Path(directory) / Path(CHANGED_LIST).name
                temporary_list.write_text(ephemeral_content, encoding="utf-8", newline="\n")
                changed_list = ephemeral_path = temporary_list
            except OSError as exc:
                blockers.append({
                    "source": "git", "code": "gate.changed_list_write_failed", "message": exc.strerror or str(exc),
                })
        if changed_list is not None:
            argv.extend(("--changed-files", str(changed_list)))
        return run_script(root, "validate_repo_docs_intelligence.py", argv, ephemeral_path)


def gate(root, args):
    validator_module = load_sibling("validate_repo_docs_intelligence")
    final_gate = args.finalize or args.verify_finalized
    receipt = state_path(root, args.receipt or validator_module.DEFAULT_FINALIZE_RECEIPT) if final_gate else args.receipt
    changed_list = (root / args.changed_files).resolve() if args.changed_files else None
    policy_path = root / (args.harness or DEFAULT_HARNESS)
    generated_list = final_gate and changed_list is None
    default_list = None

    if final_gate:
        if generated_list and args.finalize:
            changed_list = default_list = state_path(root, validator_module.DEFAULT_CHANGED_LIST)
        exclusions = validator_module.gate_artifact_exclusions(root)
        artifacts = {changed_list, *(root / name for name in exclusions)}
        if receipt in artifacts:
            raise CliError("gate.path_conflict", "Receipt and other gate artifacts must use distinct paths.", "usage_error")
        if generated_list and args.finalize and changed_list in other_gate_artifact_paths(
            root, validator_module.DEFAULT_CHANGED_LIST,
        ):
            raise CliError("gate.path_conflict", "Changed list and other gate artifacts must use distinct paths.", "usage_error")
        if args.finalize and not args.skip_harness:
            policy = in_repo(root, policy_path)
            if policy is not None and (receipt == policy or (generated_list and changed_list == policy)):
                raise CliError("gate.path_conflict", "Harness policy and gate outputs must use distinct paths.", "usage_error")

    gear = args.gear
    if final_gate:
        gear = "full"
    elif gear == "auto":
        recommended = impact_data(root, changed_files(root, args.changed_files))["recommended_gear"]
        gear = {"fast_path": "fast", "full_gate": "full"}[recommended]

    if args.verify_finalized:
        harness = {"path": str(policy_path), "status": "skipped", "checks": []}
        blockers = []
    else:
        harness, blockers = run_harness(root, args, gear)
    if any(check["executed"] for check in harness["checks"]):
        try:
            summary_path = validator_module.HARNESS_SUMMARY_PATH
            summary = state_path(root, summary_path)
            if summary in {changed_list, receipt, in_repo(root, policy_path)} | other_gate_artifact_paths(
                root, summary_path,
            ):
                raise CliError("gate.path_conflict", "Harness summary must use a distinct path.")
            atomic_write(summary, json.dumps(scrub_secrets({"gear": gear, **harness}), ensure_ascii=True, indent=2) + "\n")
        except (CliError, OSError, RuntimeError) as exc:
            blockers.append({"source": "harness", "code": "harness.summary_write_failed", "message": str(exc)})
        else:
            harness["summary_path"] = str(summary)

    ephemeral_content = None
    if generated_list:
        observed, git_status = validator_module.collect_git_changed_files(root)
        if observed is None:
            blockers.append({
                "source": "git", "code": "gate.changes_unavailable",
                "message": f"Could not collect current changes ({git_status}). Supply --changed-files.",
            })
            changed_list = None
        else:
            exclusions = validator_module.gate_artifact_exclusions(root)
            exclusions.add(receipt.relative_to(root).as_posix())
            paths = normalized_changes(root, observed - exclusions)
            content = "".join(path + "\n" for path in paths)
            if args.verify_finalized:
                ephemeral_content = content
            else:
                try:
                    changed_list = state_path(root, validator_module.DEFAULT_CHANGED_LIST)
                    if changed_list != default_list:
                        raise CliError("gate.path_conflict", "Changed list path was redirected during the gate.")
                    if not changed_list.is_file() or changed_list.read_text(encoding="utf-8") != content:
                        if state_path(root, validator_module.DEFAULT_CHANGED_LIST) != changed_list:
                            raise CliError("gate.path_conflict", "Changed list path was redirected during the gate.")
                        atomic_write(changed_list, content)
                except (CliError, OSError, RuntimeError, UnicodeError) as exc:
                    blockers.append({"source": "git", "code": "gate.changed_list_write_failed", "message": str(exc)})
                    changed_list = None

    validator_code, validator, diagnostics = validate_gate(root, args, receipt, changed_list, blockers, ephemeral_content)
    if validator_code:
        errors = validator.get("errors") or [{
            "code": "gate.validator_failed",
            "message": f"Repo Docs validator exited with {validator_code}.",
        }]
        blockers.extend({**issue, "source": "validator"} for issue in errors)

    data = {"gear": gear, "harness": harness, "validator": validator, "blockers": blockers}
    evidence = verification_evidence(root)
    if evidence is not None:
        data["verification_evidence"] = evidence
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
            action(
                f"repo_docs.py gate --gear {gear}{mode}",
                "Resolve the listed blockers and rerun the gate.",
                command_safety(args),
            )
        ]
    return "ok", data, diagnostics, []


LOOP_SCHEMA_VERSION = "repo-docs-loop/v1"
LOOP_AUDIT_MAX = 30
LOOP_TIMESTAMP = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)\b",
    re.IGNORECASE,
)
LOOP_MESSAGE_PATH = re.compile(
    r"""(?P<quote>[`"'])(?:(?:[a-z]:)?[\\/]|[\w.-]+[\\/])(?:(?!(?P=quote)).)+(?P=quote)"""
    r"""|(?<![\w:])(?:(?:[a-z]:)?[\\/]+|[\w.-]+[\\/])[^\s`"'<>|()\[\]{},;]+""",
    re.IGNORECASE,
)


def loop_blocker_message(blocker):
    return next(iter(scrub_secrets(blocker.get("message", "")).splitlines()), "")


def loop_blocker_fingerprint(blockers):
    def identity(blocker):
        message = LOOP_TIMESTAMP.sub("<time>", LOOP_MESSAGE_PATH.sub("<path>", loop_blocker_message(blocker)))
        return (
            blocker.get("source", ""), blocker.get("code", ""), blocker.get("name", ""),
            " ".join(message.split()),
        )

    fields = json.dumps(sorted(identity(blocker) for blocker in blockers), separators=(",", ":"))
    return "sha256:" + hashlib.sha256(fields.encode("utf-8")).hexdigest()


def loop_state_path(root):
    relative = load_sibling("validate_repo_docs_intelligence").LOOP_STATE_PATH
    path = state_path(root, relative)
    if path != root / relative:
        raise CliError("loop.state_redirected", "The loop state path must not be redirected.", "usage_error")
    return path


@contextmanager
def loop_writer(root):
    relative = load_sibling("validate_repo_docs_intelligence").LOOP_LOCK_PATH
    path = state_path(root, relative)
    if path != root / relative:
        raise CliError("loop.lock_redirected", "The loop lock path must not be redirected.", "usage_error")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                raise CliError("loop.busy", "Another loop command holds the workspace lock.") from None
        else:
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CliError("loop.busy", "Another loop command holds the workspace lock.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        # Leave the lock file in place so concurrent commands open the same inode.
        os.close(descriptor)


def loop_elapsed(state):
    started = datetime.fromisoformat(state["started_at"].replace("Z", "+00:00"))
    if started.tzinfo is None:
        raise ValueError("the start time must include a time zone")
    return max(0.0, (datetime.now(timezone.utc) - started).total_seconds())


def read_loop_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        state = None
    try:
        if not isinstance(state, dict) or state.get("schema_version") != LOOP_SCHEMA_VERSION:
            raise ValueError("unsupported schema")
        if state.get("loop_state") not in ("running", "stuck", "ready_to_finalize"):
            raise ValueError("invalid state")
        for field in ("max_rounds", "max_repeated_blockers", "time_budget_seconds", "round", "consecutive_repeats"):
            if type(state.get(field)) is not int or state[field] < 0:
                raise ValueError(f"invalid {field}")
        if min(state["max_rounds"], state["max_repeated_blockers"], state["time_budget_seconds"]) < 1:
            raise ValueError("invalid budget")
        if not isinstance(state.get("history"), list) or len(state["history"]) != state["round"]:
            raise ValueError("invalid history")
        if "blocker_fingerprint" not in state or (
            state["blocker_fingerprint"] is not None and not isinstance(state["blocker_fingerprint"], str)
        ):
            raise ValueError("invalid blocker fingerprint")
        synthetic_turns = state.get("synthetic_turns_since_human", 0)
        if type(synthetic_turns) is not int or synthetic_turns < 0:
            raise ValueError("invalid synthetic_turns_since_human")
        state["synthetic_turns_since_human"] = synthetic_turns
        audit_log = state.get("audit_log", [])
        if not isinstance(audit_log, list) or any(not isinstance(entry, dict) for entry in audit_log):
            raise ValueError("invalid audit_log")
        state["audit_log"] = audit_log[-LOOP_AUDIT_MAX:]
        loop_elapsed(state)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
        raise CliError("loop.state_invalid", f"Invalid loop state ({exc}). Run loop reset or loop start.") from None
    return state


def write_loop_state(root, path, state):
    if loop_state_path(root) != path:
        raise CliError("loop.state_redirected", "The loop state path changed during the command.")
    content = json.dumps(scrub_secrets(state), ensure_ascii=True, indent=2)
    atomic_write(path, content + "\n")


def append_loop_audit(state, event, origin, decision, reason, **extra):
    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "origin": origin,
        "decision": decision,
        "reason": reason,
        "round": state["round"],
        **extra,
    }
    log = state.setdefault("audit_log", [])
    log.append(entry)
    del log[:-LOOP_AUDIT_MAX]


def build_continuation(allowed, reason, *, origin="synthetic", content=""):
    return {
        "hook": "turn.end",
        "action": "session.continue" if allowed else "stop",
        "allowed": bool(allowed),
        "origin": origin,
        "reason": reason,
        "content": output_tail(content, 600) if allowed and content else "",
    }


def continuation_prompt(state, retry_context):
    blockers = [
        f"{row['code']}: {row['message']}" if row.get("message") else row["code"]
        for row in retry_context.get("blockers", [])[:3]
    ]
    invariants = [
        f"{row['name']}: {row['invariants']}"
        for row in retry_context.get("feature_invariants", [])[:2]
        if row.get("invariants")
    ]
    parts = [f"Continue goal '{state['goal']}' (round {state['round']}/{state['max_rounds']})."]
    if blockers:
        parts.append("Fix blockers: " + "; ".join(blockers) + ".")
    if invariants:
        parts.append("Preserve invariants: " + "; ".join(invariants) + ".")
    parts.append("Run repo_docs.py loop step after fixing.")
    return " ".join(parts)


def extract_verified_lessons(state):
    """Extract evidence-backed lessons from resolved blockers and successful human steers."""
    history = state.get("history", [])
    audit_log = state.get("audit_log", [])
    steers_by_round = {}
    for entry in audit_log:
        if entry.get("event") == "steer" and entry.get("origin") == "human" and entry.get("note"):
            steers_by_round[entry.get("round")] = entry["note"]

    lessons = []
    seen_fps = set()
    used_steer_keys = set()

    active_fp = state.get("blocker_fingerprint")
    for index, entry in enumerate(history):
        fp = entry.get("blocker_fingerprint")
        if not fp or fp in seen_fps or fp == active_fp:
            continue
        resolved_round = None
        for later in history[index + 1:]:
            if later.get("blocker_fingerprint") != fp:
                resolved_round = later.get("round")
                break
        if resolved_round is None:
            continue
        seen_fps.add(fp)
        steer_note = None
        for step_round in range(entry.get("round", 0), resolved_round):
            if step_round in steers_by_round:
                steer_note = steers_by_round[step_round]
                used_steer_keys.add((resolved_round, steer_note))
                break
        feature_ids = [item for item in entry.get("feature_ids", []) if isinstance(item, str)]
        blockers = [item for item in entry.get("blockers", []) if isinstance(item, dict)]
        scope = "domain" if feature_ids else "invariant"
        suggested_target = (
            "intelligence/policies/lessons.yaml" if scope == "domain"
            else "intelligence/policies/harness.yaml"
        )
        if blockers:
            first = blockers[0]
            code = first.get("code") or first.get("source") or "blocker"
            msg = first.get("message") or ""
            summary = f"{code}: {msg}" if msg else str(code)
        else:
            summary = f"Resolved blocker {fp}"
        lessons.append(scrub_secrets({
            "scope": scope,
            "blocker_fingerprint": fp,
            "resolved_at_round": resolved_round,
            "summary": output_tail(summary, 200),
            "steer_note": steer_note,
            "feature_ids": feature_ids,
            "suggested_target": suggested_target,
        }))

    for steer_round, note in sorted(steers_by_round.items(), key=lambda pair: pair[0] if isinstance(pair[0], int) else -1):
        if not isinstance(steer_round, int):
            continue
        resolved_round = None
        for later in history:
            if later.get("round", 0) > steer_round and later.get("status") == "ok":
                resolved_round = later["round"]
                break
        if resolved_round is None or (resolved_round, note) in used_steer_keys:
            continue
        prior_features = []
        for earlier in reversed(history):
            if earlier.get("round", 0) <= steer_round and earlier.get("feature_ids"):
                prior_features = [item for item in earlier["feature_ids"] if isinstance(item, str)]
                break
        scope = "domain" if prior_features else "invariant"
        suggested_target = (
            "intelligence/policies/lessons.yaml" if scope == "domain"
            else "intelligence/policies/harness.yaml"
        )
        lessons.append(scrub_secrets({
            "scope": scope,
            "blocker_fingerprint": None,
            "resolved_at_round": resolved_round,
            "summary": output_tail(f"Human guidance resolved session: {note}", 200),
            "steer_note": note,
            "feature_ids": prior_features,
            "suggested_target": suggested_target,
        }))

    return lessons


def loop_result(state, elapsed=None):
    if state is None:
        return {"present": False, "loop_state": "inactive"}
    elapsed = loop_elapsed(state) if elapsed is None else elapsed
    return {
        **state, "present": True, "elapsed_seconds": elapsed,
        "remaining_rounds": max(0, state["max_rounds"] - state["round"]),
        "remaining_seconds": max(0.0, state["time_budget_seconds"] - elapsed),
        "verified_lessons": extract_verified_lessons(state),
    }


def loop_actions(state):
    review = action("repo_docs.py review-packet", "Build an isolated review packet.", "[R]")
    if state == "stuck":
        return [
            review,
            action('repo_docs.py loop steer --note "<guidance>"', "Record human guidance and reset repeated-blocker state.", "[L]"),
            action("repo_docs.py loop start --goal <goal>", "Inspect the blockers manually before restarting.", "[L]"),
        ]
    if state == "ready_to_finalize":
        return [review, action("repo_docs.py gate --finalize", "Finalize after review and the last intended edit.", "[L]")]
    return [action("repo_docs.py loop step", "Resolve the blockers and run the next round.", "[L]")]


def loop_retry_context(root, args, blockers, checks, files, diagnostics):
    failed_checks = [
        {
            "name": check["name"], "code": check.get("code"),
            "stdout_tail": output_tail(check.get("stdout_tail", ""), 300),
            "stderr_tail": output_tail(check.get("stderr_tail", ""), 300),
        }
        for check in checks if check["status"] != "passed"
    ]
    try:
        if files is None:
            files = changed_files(root, args.changed_files)
        impacted = impact_data(root, files).get("impacted_features", [])
    except (CliError, OSError, RuntimeError, ValueError) as exc:
        diagnostics["feature_context_unavailable"] = str(exc)
        impacted = []
    return {
        "failed_checks": failed_checks,
        "blockers": [
            {
                "source": blocker["source"], "code": blocker["code"],
                "name": blocker.get("name"),
                "message": output_tail(loop_blocker_message(blocker), 300),
            }
            for blocker in blockers
        ],
        "feature_invariants": [
            {"id": feature["id"], "name": feature["name"], "invariants": feature["invariants"]}
            for feature in impacted
        ],
    }


def loop_step(root, args, path, state):
    elapsed = loop_elapsed(state)
    if getattr(args, "user_input_waiting", False):
        continuation = build_continuation(False, "vetoed_user_input_waiting")
        state["continuation"] = continuation
        append_loop_audit(state, "step", "human", "vetoed", "vetoed_user_input_waiting")
        write_loop_state(root, path, state)
        actions = [action('repo_docs.py loop steer --note "<guidance>"', "Apply the queued user guidance before resuming.", "[L]")]
        return "ok", loop_result(state, elapsed), {"vetoed_by": "user_input_waiting"}, actions

    if (state["loop_state"] == "stuck" or state["round"] >= state["max_rounds"]
            or elapsed > state["time_budget_seconds"]):
        reason = (
            "time_budget_exhausted" if elapsed > state["time_budget_seconds"]
            else "round_budget_exhausted" if state["round"] >= state["max_rounds"]
            else "already_stuck"
        )
        state["loop_state"] = "stuck"
        state["continuation"] = build_continuation(False, reason)
        append_loop_audit(state, "step", "synthetic", "stopped", reason)
        write_loop_state(root, path, state)
        return "stuck_loop", loop_result(state, elapsed), {}, loop_actions("stuck")

    blockers = []
    checks = []
    diagnostics = {}
    files = None
    if args.verify_impacted:
        verify_args = argparse.Namespace(
            feature=None, all=False, changed_files=args.changed_files, harness=args.harness, dry_run=False,
        )
        _, verification, verify_diagnostics, _ = verify(root, verify_args)
        blockers.extend(verification["blockers"])
        checks.extend(verification["checks"])
        files = verification.get("changed_files")
        if verify_diagnostics:
            diagnostics["verify"] = verify_diagnostics
    gate_args = argparse.Namespace(
        command="gate", gear=args.gear, harness=args.harness, skip_harness=args.skip_harness,
        changed_files=args.changed_files, finalize=False, verify_finalized=False, receipt=None,
    )
    _, gated, gate_diagnostics, _ = gate(root, gate_args)
    blockers.extend(gated["blockers"])
    checks.extend(gated["harness"]["checks"])
    if gate_diagnostics:
        diagnostics["gate"] = gate_diagnostics

    state["round"] += 1
    state["synthetic_turns_since_human"] = state.get("synthetic_turns_since_human", 0) + 1
    fingerprint = loop_blocker_fingerprint(blockers) if blockers else None
    repeats = 0
    if fingerprint:
        repeats = state["consecutive_repeats"] + 1 if state["blocker_fingerprint"] == fingerprint else 1
    elapsed = loop_elapsed(state)
    if (elapsed > state["time_budget_seconds"] or repeats >= state["max_repeated_blockers"]
            or (blockers and state["round"] >= state["max_rounds"])):
        status, phase = "stuck_loop", "stuck"
        reason = (
            "time_budget_exhausted" if elapsed > state["time_budget_seconds"]
            else "repeated_blocker" if repeats >= state["max_repeated_blockers"]
            else "round_budget_exhausted"
        )
    elif blockers:
        status, phase, reason = "gate_blocked", "running", "retry_blockers"
    else:
        status, phase, reason = "ok", "ready_to_finalize", "ready_to_finalize"
    if status == "ok":
        state.pop("retry_context", None)
        continuation = build_continuation(False, reason)
        audit_decision = "completed"
    else:
        retry_context = loop_retry_context(root, args, blockers, checks, files, diagnostics)
        state["retry_context"] = retry_context
        if status == "gate_blocked":
            continuation = build_continuation(True, reason, content=continuation_prompt(state, retry_context))
            audit_decision = "accepted"
        else:
            continuation = build_continuation(False, reason)
            audit_decision = "stopped"
    state.update(
        loop_state=phase, blocker_fingerprint=fingerprint,
        consecutive_repeats=repeats, continuation=continuation,
    )
    history_entry = {
        "round": state["round"], "status": status, "blocker_fingerprint": fingerprint,
        "consecutive_repeats": repeats, "origin": "synthetic",
        "continuation_allowed": continuation["allowed"], "reason": reason,
    }
    if status != "ok":
        history_entry["blockers"] = [
            {
                "source": item["source"],
                "code": item["code"],
                "name": item.get("name"),
                "message": output_tail(item.get("message", ""), 160),
            }
            for item in retry_context.get("blockers", [])[:3]
        ]
        history_entry["feature_ids"] = [
            item["id"] for item in retry_context.get("feature_invariants", [])[:5]
        ]
    state["history"].append(history_entry)
    append_loop_audit(state, "step", "synthetic", audit_decision, reason, blocker_fingerprint=fingerprint)
    write_loop_state(root, path, state)
    return status, loop_result(state, elapsed), diagnostics, loop_actions(phase)


def loop_steer(root, args, path, state):
    note = scrub_secrets(args.note.strip())
    if not note:
        raise CliError("loop.note_required", "The steering note must not be empty.", "usage_error")
    state["max_rounds"] += args.add_rounds
    state["time_budget_seconds"] += args.add_seconds
    state["consecutive_repeats"] = 0
    state["blocker_fingerprint"] = None
    state["synthetic_turns_since_human"] = 0
    now = datetime.now(timezone.utc).isoformat()
    state["last_steer"] = {
        "at": now, "origin": "human", "note": note,
        "added_rounds": args.add_rounds, "added_seconds": args.add_seconds,
    }
    elapsed = loop_elapsed(state)
    can_resume = state["round"] < state["max_rounds"] and elapsed <= state["time_budget_seconds"]
    if can_resume:
        status, phase, reason, decision = "ok", "running", "human_steered", "steered_resumed"
        actions = loop_actions("running")
    else:
        status, phase, reason, decision = "stuck_loop", "stuck", "budget_still_exhausted", "steered_budget_exhausted"
        actions = [
            action(
                'repo_docs.py loop steer --note "<guidance>" --add-rounds 2 --add-seconds 600',
                "Extend remaining round or time budgets before resuming.", "[L]",
            ),
            *loop_actions("stuck"),
        ]
    state["loop_state"] = phase
    state["continuation"] = build_continuation(False, reason, origin="human")
    append_loop_audit(
        state, "steer", "human", decision, reason,
        note=output_tail(note, 200), added_rounds=args.add_rounds, added_seconds=args.add_seconds,
    )
    write_loop_state(root, path, state)
    return status, loop_result(state, elapsed), {}, actions


def mutate_loop(root, args, path):
    if args.action == "reset":
        retry_windows_permission(path.unlink, missing_ok=True)
        return "ok", loop_result(None), {}, []
    if args.action == "start":
        goal = scrub_secrets(args.goal.strip())
        if not goal:
            raise CliError("loop.goal_required", "The loop goal must not be empty.", "usage_error")
        state = {
            "schema_version": LOOP_SCHEMA_VERSION, "loop_state": "running",
            "goal": goal, "started_at": datetime.now(timezone.utc).isoformat(),
            "max_rounds": args.max_rounds, "max_repeated_blockers": args.max_repeated_blockers,
            "time_budget_seconds": args.time_budget_seconds,
            "round": 0, "history": [], "blocker_fingerprint": None, "consecutive_repeats": 0,
            "synthetic_turns_since_human": 0, "audit_log": [],
        }
        append_loop_audit(state, "start", "human", "started", "initialized")
        write_loop_state(root, path, state)
        return "ok", loop_result(state), {}, loop_actions("running")
    state = read_loop_state(path)
    if state is None:
        raise CliError("loop.not_started", "Start a loop with loop start --goal before stepping.", "usage_error")
    if args.action == "steer":
        return loop_steer(root, args, path, state)
    return loop_step(root, args, path, state)


def loop(root, args):
    path = loop_state_path(root)
    if args.action == "status":
        return "ok", loop_result(read_loop_state(path)), {}, []
    with loop_writer(root):
        return mutate_loop(root, args, loop_state_path(root))


def review_git(root, collect_changes):
    prefix = [
        "git", "--no-optional-locks", "--no-pager", "-C", str(root),
        "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "core.quotePath=false",
    ]
    # Inherited Git settings can redirect the worktree or open a trace file.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")

    def run(*arguments):
        return subprocess.run([*prefix, *arguments], capture_output=True, env=env, timeout=15)

    def git_text(output):
        return output.decode("utf-8", errors="replace")

    files, stat, excerpt, diagnostics = [], "", "", {}
    coverage = {"unstaged": [], "staged": [], "untracked": []}
    try:
        probe = run("rev-parse", "--is-inside-work-tree")
        if probe.returncode or probe.stdout.strip() != b"true":
            return files, stat, excerpt, coverage, {"git_status": "not_git"}

        # A worktree comparison can invoke clean/process filters even with
        # external diff and text conversion disabled.
        config = run("config", "--includes", "-z", "--name-only", "--get-regexp", r"^filter\.")
        if config.returncode not in (0, 1):
            return files, stat, excerpt, coverage, {
                "git_status": "git_config_failed", "git_stderr": output_tail(config.stderr),
            }
        drivers = {key.rpartition(".")[0] for key in git_text(config.stdout).split("\0") if key}
        for driver in sorted(drivers):
            prefix.extend(("-c", f"{driver}.process=", "-c", f"{driver}.clean=", "-c", f"{driver}.required=false"))

        diff = (
            "diff", "--relative", "--no-color", "--no-ext-diff", "--no-textconv",
            "--ignore-submodules=dirty", "--submodule=short",
        )
        pathspec = ("--", ".")
        stat_result = run(*diff, "--stat", *pathspec)
        patch_result = run(*diff, "--patch", *pathspec)
        unstaged_res = run(*diff, "--name-only", "-z", *pathspec)
        staged_res = run(*diff, "--name-only", "-z", "--cached", *pathspec)
        untracked_res = run("ls-files", "--others", "--exclude-standard", "-z", *pathspec)
        results = [stat_result, patch_result, unstaged_res, staged_res, untracked_res]
        for key, res in (("unstaged", unstaged_res), ("staged", staged_res), ("untracked", untracked_res)):
            if res.returncode == 0:
                coverage[key] = [
                    path.decode("utf-8", errors="surrogateescape")
                    for path in res.stdout.split(b"\0") if path
                ]
        if collect_changes:
            files = [*coverage["unstaged"], *coverage["staged"], *coverage["untracked"]]
        if stat_result.returncode == 0:
            stat = git_text(stat_result.stdout)
        if patch_result.returncode == 0:
            excerpt = git_text(patch_result.stdout)
        failed = next((result for result in results if result.returncode != 0), None)
        if failed is not None:
            diagnostics.update(git_status="git_diff_failed", git_stderr=output_tail(failed.stderr))
    except OSError:
        diagnostics["git_status"] = "git_unavailable"
    except subprocess.TimeoutExpired:
        diagnostics["git_status"] = "git_timeout"
    return files, stat, excerpt, coverage, diagnostics


def harness_summary(root):
    try:
        validator = load_sibling("validate_repo_docs_intelligence")
        path = state_path(root, validator.HARNESS_SUMMARY_PATH)
        if not path.is_file():
            return None
        summary = json.loads(path.read_text(encoding="utf-8"))
    except (CliError, OSError, RuntimeError, ValueError):
        return None
    if (not isinstance(summary, dict) or summary.get("status") not in ("passed", "failed")
            or summary.get("gear") not in ("fast", "full") or not isinstance(summary.get("checks"), list)):
        return None
    checks = summary["checks"]
    if any(not isinstance(check, dict) or check.get("status") not in ("passed", "failed", "timed_out")
           for check in checks):
        return None
    passed = sum(check["status"] == "passed" for check in checks)
    return {"gear": summary["gear"], "status": summary["status"], "passed_count": passed,
            "failed_count": len(checks) - passed}


def build_completeness_gaps(root, paths, impact):
    """Deterministically detect missing doc surfaces, unverified features, and untouched test signals."""
    changed_set = set(paths)
    missing_doc_surfaces = []
    for surface in impact.get("required_doc_surfaces", []):
        if surface.endswith("/"):
            if not any(path.startswith(surface) for path in paths):
                missing_doc_surfaces.append(surface)
        elif surface not in changed_set:
            missing_doc_surfaces.append(surface)

    record = read_verification_record(root)
    try:
        configured = configured_harness(root, None, "feature") or []
    except (OSError, ValueError):
        configured = []
    configured_by_name = {check["name"]: check for _, check in configured}
    record_changed = set(record.get("changed_files", [])) if record is not None else set()

    unverified_features = []
    untouched_test_signals = []
    validator = load_sibling("validate_repo_docs_intelligence")
    non_test_paths = [
        path for path in paths
        if not (validator.is_test_path(path) or (Path(path).parts and Path(path).parts[0] in TEST_DIRECTORIES))
    ]

    for feature in impact.get("impacted_features", []):
        if record is None:
            unverified_features.append({
                "id": feature["id"], "name": feature["name"], "reason": "no_verification_record",
            })
        else:
            feature_labels = {feature["id"].casefold(), feature["name"].casefold()}
            covered_by_all = record["mode"] == "all" and record["status"] == "ok"
            covered_by_check = False
            for check in record["checks"]:
                if check.get("status") != "passed":
                    continue
                cfg = configured_by_name.get(check.get("name"), {})
                check_labels = feature_check_labels(cfg)
                if isinstance(check.get("name"), str) and check["name"].strip():
                    check_labels.add(check["name"].strip().casefold())
                if (check_labels & feature_labels) or (
                    cfg and check_affected_paths(cfg, feature.get("owners", []))
                ):
                    covered_by_check = True
                    break
            if not (covered_by_all or covered_by_check):
                unverified_features.append({
                    "id": feature["id"], "name": feature["name"], "reason": "check_not_passed",
                })
            elif record["mode"] == "impacted" or bool(record_changed):
                feature_changed = [path for path in paths if feature_matches_paths(feature, [path])]
                if feature_changed and not set(feature_changed).issubset(record_changed):
                    unverified_features.append({
                        "id": feature["id"], "name": feature["name"], "reason": "stale_for_changed_files",
                    })

        if feature_matches_paths(feature, non_test_paths):
            expected_tests = sorted({
                path
                for command in feature.get("verify_commands", [])
                for path in verification_command_paths(command, validator)
                if validator.is_test_path(path) or (Path(path).parts and Path(path).parts[0] in TEST_DIRECTORIES)
            })
            if expected_tests and not any(path in changed_set for path in expected_tests):
                untouched_test_signals.append({
                    "id": feature["id"],
                    "name": feature["name"],
                    "expected_test_paths": expected_tests,
                })

    return {
        "missing_doc_surfaces": missing_doc_surfaces,
        "unverified_features": unverified_features,
        "untouched_test_signals": untouched_test_signals,
    }


def review_packet(root, args):
    explicit = args.changed_files is not None
    if explicit:
        path = root / args.changed_files
        if not path.is_file():
            raise CliError("invalid_changed_list", "Changed-file list must be a regular file.", "usage_error")
        paths = changed_files(root, path)
    git_paths, git_stat, git_diff, coverage_raw, diagnostics = review_git(root, not explicit)
    if not explicit:
        paths = [path for path in normalized_changes(root, git_paths) if not path.startswith("state/")]
    unstaged_files = [path for path in normalized_changes(root, coverage_raw["unstaged"]) if not path.startswith("state/")]
    staged_files = [path for path in normalized_changes(root, coverage_raw["staged"]) if not path.startswith("state/")]
    untracked_files = [path for path in normalized_changes(root, coverage_raw["untracked"]) if not path.startswith("state/")]
    omitted_from_diff = sorted(set(paths) - set(unstaged_files))
    if omitted_from_diff and not diagnostics.get("git_status"):
        diagnostics["diff_coverage_warning"] = (
            f"{len(omitted_from_diff)} changed file(s) are omitted from the unstaged_tracked diff_excerpt "
            f"(staged: {len(staged_files)}, untracked: {len(untracked_files)})."
        )
    impact = impact_data(root, paths)
    features = impact.get("impacted_features", [])
    excerpt = scrub_secrets(git_diff)
    end = args.max_diff_chars
    # Keep whole redaction markers so the envelope's scrub does not expand a
    # partial marker back past the configured limit.
    split_marker = excerpt.find(REDACTED, max(0, end - len(REDACTED) + 1), end + len(REDACTED))
    if 0 <= split_marker < end:
        end = split_marker
    packet = scrub_secrets({
        "changed_files": paths,
        "diff_stat": git_stat,
        "diff_excerpt": excerpt[:end],
        "feature_invariants": [
            {key: feature[key] for key in ("id", "name", "invariants")} for feature in features
        ],
    })
    digest = hashlib.sha256(json.dumps(packet, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    data = {
        **packet,
        "impact": {key: impact[key] for key in ("recommended_gear", "required_doc_surfaces")} | {
            "impacted_features": features,
        },
        "verification_evidence": verification_evidence(root),
        "harness_summary": harness_summary(root),
        "completeness_gaps": build_completeness_gaps(root, paths, impact),
        "diff_scope": "unstaged_tracked",
        "diff_coverage": {
            "unstaged_files": unstaged_files,
            "staged_files": staged_files,
            "untracked_files": untracked_files,
            "omitted_from_diff": omitted_from_diff,
        },
        "diff_truncated": len(excerpt) > end,
        "packet_digest": f"sha256:{digest}",
    }
    matched_lessons = matched_lessons_for_paths(root, paths, diagnostics)
    if matched_lessons is not None:
        data["matched_lessons"] = matched_lessons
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
    parser, sub, loop_parsers = build_parser(common)
    # Parse the common prefix only. The selected command owns its untouched tail.
    common.add_argument("command_args", nargs=argparse.REMAINDER)
    settings = argparse.Namespace(repo_root=".", format="json", compact=False, help_json=False)
    command = "repo_docs"
    safety = "[R]"
    root = Path.cwd()
    try:
        settings, unknown = common.parse_known_args(argv, namespace=settings)
        root = Path(settings.repo_root).resolve()
        remaining = settings.command_args
        if not remaining and not unknown and settings.help_json:
            emit_json(help_payload(None, parser), settings.compact)
            return EXIT_CODES["ok"]
        if unknown or not remaining or remaining[0] not in sub:
            parser.parse_args(argv)  # Render root --help or its normal argument error.
        command, *tail = remaining
        safety = COMMANDS[command][0]
        if command == "loop":
            prefix, _ = common.parse_known_args(tail, namespace=argparse.Namespace(**vars(settings)))
            if prefix.command_args and prefix.command_args[0] in loop_parsers:
                loop_action, *action_args = prefix.command_args
                safety = LOOP_ACTIONS[loop_action][0]
                options, _ = common_parser(inherit=True).parse_known_args(action_args, namespace=prefix)
                if options.help_json:
                    emit_json(help_payload(command, loop_parsers[loop_action], loop_action), options.compact)
                    return EXIT_CODES["ok"]
        try:
            sub[command].parse_args(tail, namespace=settings)
        except CliError:
            if not settings.help_json:
                raise
        if settings.help_json:
            emit_json(help_payload(command, sub[command], loop_parsers=loop_parsers), settings.compact)
            return EXIT_CODES["ok"]
        args = settings
        args.command = command
        root = Path(args.repo_root).resolve()
        safety = command_safety(args)
        if not root.is_dir():
            raise CliError("repo_root_missing", "Repository root must be an existing directory.", "usage_error")
        handler = {
            "orient": orient, "impact": impact, "verify": verify, "gate": gate,
            "features": features, "drift": drift, "loop": loop, "review-packet": review_packet,
        }.get(command, dispatch)
        status, data, diagnostics, actions = handler(root, args)
        payload = envelope(command, safety, root, status, data, diagnostics, actions)
        if command == "orient":
            trim_orient(payload, args.max_chars, settings.format == "json" and settings.compact)
    except CliError as exc:
        payload = envelope(command, safety, root, exc.status, error={"code": exc.code, "message": str(exc)})
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        payload = envelope(command, safety, root, "error", error={"code": "command_failed", "message": str(exc)})
    except Exception as exc:
        payload = envelope(
            command, safety, root, "error",
            error={"code": "unexpected_error", "message": f"{type(exc).__name__}: {exc}"},
        )
    if settings.format == "text":
        emit_text(payload)
    else:
        emit_json(payload, settings.compact)
    return payload["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
