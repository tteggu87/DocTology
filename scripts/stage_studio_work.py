#!/usr/bin/env python3
"""Copy pinned, local Git Markdown into an empty, private Studio evaluation wiki."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.studio_scale_corpus import stage_corpus  # noqa: E402

REFERENCE = "4597f50"
EXCLUDED = {
    "examples", "fixtures", "sample", "samples", "_meta", "template", "templates",
    "benchmark", "benchmarks", "testdata", "tests", "test", "mock", "mocks", "demo",
    "vendor", "node_modules",
}


@contextmanager
def _local_git():
    # Also covers the Git commands run by stage_corpus, including partial clones.
    options = {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    previous = {key: os.environ.get(key) for key in options}
    if any(key in os.environ for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY")):
        raise ValueError("Unset Git repository overrides before staging")
    try:
        os.environ.update(options)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--literal-pathspecs", *args], cwd=root, stderr=subprocess.DEVNULL,
    )


def _relative(value: str) -> Path:
    if (not isinstance(value, str) or any(c in value for c in "\0\\:")
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError("Expected a relative repository path")
    return Path(value)


def _sources(manifest: Path):
    sources = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(sources, list) or not sources:
        raise ValueError("Expected a nonempty JSON list")
    aliases = set()
    for source in sources:
        keys = {"alias", "root", "revision", "folders"}
        if not isinstance(source, dict) or set(source) != keys:
            raise ValueError("Each entry needs alias, root, revision and folders")
        alias, root, revision, folders = (source[k] for k in ("alias", "root", "revision", "folders"))
        if (not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", alias)
                or alias.casefold() in aliases):
            raise ValueError("Expected a distinct ASCII alias with letters, digits, - or _")
        aliases.add(alias.casefold())
        if not isinstance(root, str) or Path(root) != Path(root).resolve(strict=True):
            raise ValueError("Expected an absolute, non-symlink repository root")
        root = Path(root)
        if Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))) != root:
            raise ValueError("Expected a Git checkout root")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
            raise ValueError("Expected a full Git commit hash")
        if _git(root, "cat-file", "-t", revision) != b"commit\n":
            raise ValueError("Expected a commit")
        if not isinstance(folders, list) or not folders:
            raise ValueError("Expected a nonempty folder list")
        for folder in folders:
            _relative(folder)
            if _git(root, "cat-file", "-t", f"{revision}:{folder}") != b"tree\n":
                raise ValueError("Expected a tracked directory")
        yield alias, root, revision, folders


def _documents(root: Path, revision: str, folders: list[str], skipped: Counter):
    tree = _git(root, "ls-tree", "-rlz", revision, "--", *folders)
    with subprocess.Popen(
        ["git", "cat-file", "--batch"], cwd=root, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        # Request one blob at a time. ls-tree reports sizes before any payload is read.
        for record in tree.split(b"\0"):
            if not record:
                continue
            meta, raw = record.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            if mode not in (b"100644", b"100755") or kind != b"blob" or not raw.endswith(b".md"):
                continue
            path = _relative(unicodedata.normalize("NFC", raw.decode()))
            if (any(p.startswith(".") or p.lower() in EXCLUDED for p in path.parts)
                    or path.name.upper() in {"AGENTS.MD", "CLAUDE.MD", "SKILL.MD"}
                    or "template" in path.name.lower()):
                skipped["template_or_samples"] += 1
                continue
            if not 180 <= int(size) <= 2_000_000:
                skipped["size"] += 1
                continue
            proc.stdin.write(oid + b"\n")
            proc.stdin.flush()
            if proc.stdout.readline().split() != [oid, b"blob", size]:
                raise ValueError("Unexpected Git object or size")
            data = proc.stdout.read(int(size))
            if len(data) != int(size) or proc.stdout.read(1) != b"\n":
                raise ValueError("Truncated Git blob")
            try:
                text = data.decode()
            except UnicodeDecodeError:
                skipped["encoding"] += 1
                continue
            if b"\0" in data or text.startswith("version https://git-lfs.github.com/spec/"):
                skipped["non-text"] += 1
                continue
            yield path, data, hashlib.sha256(" ".join(text.split()).encode()).digest()
        proc.stdin.close()
        if proc.wait():
            raise ValueError("Git blob reader failed")


def stage_work(manifest: Path, target: Path) -> dict:
    """Return only aggregate counts and a digest of the ordered paths and contents."""
    with _local_git():
        sources = list(_sources(manifest))
        target = target.absolute()
        if target != target.resolve() or any((p / ".git").exists() for p in (target, *target.parents)):
            raise ValueError("Select a non-symlink target outside Git checkouts")
        if any(target.is_relative_to(root) for root in [ROOT, *(s[1] for s in sources)]):
            raise ValueError("Select a target outside all source repositories")
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        base = stage_corpus(target, 0, revision=REFERENCE)
        wiki = target / "wiki"
        seen = {hashlib.sha256(p.read_bytes()).digest() for p in wiki.rglob("*.md")}
        digest = hashlib.sha256(bytes.fromhex(base["sha256"]))
        skipped = Counter()
        count = total_bytes = 0
        for alias, root, revision, folders in sources:
            for path, data, fingerprint in _documents(root, revision, folders, skipped):
                content_hash = hashlib.sha256(data).digest()
                if fingerprint in seen or content_hash in seen:
                    skipped["duplicate"] += 1
                    continue
                seen.add(fingerprint)
                relative = Path("sources/collection") / alias / path
                dest = wiki / relative
                if dest.resolve() != dest or not dest.is_relative_to(wiki):
                    raise ValueError("Unsafe document path")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as out:
                    out.write(data)
                digest.update(relative.as_posix().encode() + b"\0" + content_hash)
                count += 1
                total_bytes += len(data)
        return {
            "repositories": len(sources), "referenceDocs": base["real_docs"],
            "additionalDocs": count, "additionalBytes": total_bytes,
            "total": base["real_docs"] + count, "skipped": dict(skipped),
            "sha256": digest.hexdigest(),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True,
                        help="JSON list of alias, absolute root, full commit revision and folders")
    parser.add_argument("--target", type=Path, required=True, help="New or empty directory outside Git")
    args = parser.parse_args()
    try:
        result = stage_work(args.manifest, args.target)
    except subprocess.CalledProcessError:
        parser.error("Git could not read a local repository, commit or folder")
    except OSError:
        parser.error("Could not read inputs or create the destination files")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
