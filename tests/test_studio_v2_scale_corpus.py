"""Check the offline scale fixture without preparing indexes or writing to Git."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.studio_scale_corpus import ROOT, _note, stage_corpus


class ScaleCorpusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.tmp / "corpus"

    def test_pinned_docs_use_commit_blobs_without_reading_worktree(self):
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        expected = subprocess.check_output(["git", "cat-file", "blob", f"{commit}:docs/README.md"], cwd=ROOT)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("worktree read")):
            result = stage_corpus(self.target, 0, revision=commit[:12])
        self.assertEqual(result["revision"], commit)
        self.assertEqual((self.target / "wiki/sources/docs/README.md").read_bytes(), expected)
        self.assertEqual(result, stage_corpus(self.tmp / "pinned", 0, revision=commit))

    def test_zero_copies_only_tracked_markdown_with_original_paths_and_bytes(self):
        files = subprocess.check_output(
            ["git", "ls-files", "-z", "--", "docs"], cwd=ROOT
        ).split(b"\0")
        expected = {name.decode(): (ROOT / name.decode()).read_bytes()
                    for name in files if name.endswith(b".md") and not (ROOT / name.decode()).is_symlink()}
        self.target.mkdir()
        result = stage_corpus(self.target, 0)
        self.assertEqual(result["total_docs"], len(expected))
        self.assertEqual(result["distractors"], 0)
        self.assertEqual(
            {p.relative_to(self.target).as_posix(): p.read_bytes()
             for p in self.target.rglob("*") if p.is_file()},
            {f"wiki/sources/{path}": content for path, content in expected.items()},
        )

    def test_reproducible_prefix_before_real_docs(self):
        result = stage_corpus(self.target, 1000)
        self.assertEqual(result, stage_corpus(self.tmp / "copy", 1000))
        self.assertEqual(result["total_docs"], 1000)
        self.assertEqual(result["real_docs"] + result["distractors"], 1000)
        files = sorted((self.target / "wiki").rglob("*.md"))
        self.assertEqual(len(files), 1000)
        count = result["distractors"]
        self.assertTrue(all(path.parent.name == "concepts" for path in files[:count]))
        self.assertTrue(all("sources" in path.parts for path in files[count:]))
        for i, path in enumerate(files[:count]):
            self.assertEqual(path.read_bytes(), _note(i))
        self.assertEqual(len({_note(i) for i in range(10_000)}), 10_000)

    def test_nonempty_target_and_symlinks_are_never_overwritten(self):
        self.target.mkdir()
        sentinel = self.target / "keep"
        sentinel.write_bytes(b"original")
        with self.assertRaisesRegex(ValueError, "empty"):
            stage_corpus(self.target, 0)
        self.assertEqual(sentinel.read_bytes(), b"original")
        empty = self.tmp / "empty"
        empty.mkdir()
        link = self.tmp / "link"
        link.symlink_to(empty, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            stage_corpus(link, 0)
        self.assertFalse(list(empty.iterdir()))

    def test_source_symlinks_and_untracked_files_are_excluded(self):
        source = self.tmp / "source"
        docs = source / "docs"
        docs.mkdir(parents=True)
        (docs / "real.md").write_bytes(b"# Real\r\n")
        (docs / "untracked.md").touch()
        (docs / "alias.md").symlink_to(docs / "real.md")
        records = b"100644 abc 0\tdocs/real.md\000120000 def 0\tdocs/alias.md\000"
        with patch("scripts.studio_scale_corpus.subprocess.check_output", return_value=records):
            result = stage_corpus(self.target, 0, source_root=source)
            self.assertEqual(result["real_docs"], 1)
            self.assertEqual((self.target / "wiki/sources/docs/real.md").read_bytes(), b"# Real\r\n")
            (docs / "real.md").unlink()
            (docs / "real.md").symlink_to(docs / "untracked.md")
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage_corpus(self.tmp / "unsafe", 0, source_root=source)
            self.assertFalse((self.tmp / "unsafe").exists())
