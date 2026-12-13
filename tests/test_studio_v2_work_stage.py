"""Exercise local-only Studio staging without any private manifest or models."""
from collections import Counter
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import stage_studio_work as work


class WorkStageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.tmp / "workspace"
        self.manifest = self.tmp / "sources.json"
        self.revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=work.ROOT, text=True,
        ).strip()
        self.source = dict(alias="private-alias", root=str(work.ROOT), revision=self.revision,
                           folders=["dashboard"])
        self.write_manifest(self.source)

    def write_manifest(self, *entries):
        self.manifest.write_text(json.dumps(entries), encoding="utf-8")

    def test_pinned_blobs_dedup_and_aggregate_report(self):
        self.write_manifest(self.source, dict(self.source, alias="second"))
        # Use HEAD in this test so shallow CI checkouts also exercise the real Git path.
        with patch.object(work, "REFERENCE", self.revision):
            stats = work.stage_work(self.manifest, self.target)
            self.assertEqual(stats, work.stage_work(self.manifest, self.tmp / "repeat"))
        wiki = self.target / "wiki"
        self.assertTrue((wiki / "sources/docs/README.md").is_file())
        expected = subprocess.check_output(
            ["git", "cat-file", "blob", self.revision + ":dashboard/README.md"], cwd=work.ROOT,
        )
        self.assertEqual((wiki / "sources/collection/private-alias/dashboard/README.md").read_bytes(), expected)
        self.assertFalse((wiki / "sources/collection/second").exists())
        self.assertEqual(stats["additionalDocs"], stats["skipped"]["duplicate"])
        self.assertEqual(stats["total"], len(list(wiki.rglob("*.md"))))
        self.assertFalse((self.target / "state").exists())
        for secret in ("private-alias", "dashboard", str(work.ROOT), self.revision, "README.md"):
            self.assertNotIn(secret, json.dumps(stats))

    def test_filters_sized_blobs_and_never_follows_tracked_symlinks(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.tmp)

        git("init", "-q")
        docs = self.tmp / "docs"
        docs.mkdir()
        body = b"private text " * 25
        for name, data in {
            "a.md": body, "b.md": body.replace(b" ", b"\n\n"), "tiny.md": b"x",
            "huge.md": b"x" * 2_000_001, "bad.md": b"\xff" * 200,
            "binary.md": b"\0" * 200, "template.md": body, "AGENTS.md": body,
            "lfs.md": b"version https://git-lfs.github.com/spec/" + body,
        }.items():
            (docs / name).write_bytes(data)
        (docs / "alias.md").symlink_to(docs / "a.md")
        git("add", "-f", "docs")
        tree = git("write-tree").decode().strip()
        (docs / "a.md").write_bytes(b"unstaged")
        skipped = Counter()
        documents = list(work._documents(self.tmp, tree, ["docs"], skipped))
        self.assertEqual([row[0] for row in documents], [Path("docs/a.md"), Path("docs/b.md")])
        self.assertEqual(documents[0][1], body)
        self.assertEqual(documents[0][2], documents[1][2])
        self.assertEqual(skipped, {"size": 2, "encoding": 1, "non-text": 2, "template_or_samples": 2})

    def test_aliases_folder_escapes_and_mutable_revisions_rejected_before_writing(self):
        for overrides in ({"alias": "../out"}, {"alias": "/absolute"}, {"folders": []},
                          {"folders": ["../docs"]}, {"folders": ["/tmp"]},
                          {"folders": ["docs\\..\\outside"]}, {"folders": [":(glob)*"]},
                          {"revision": "HEAD"}, {"revision": "--help"},
                          {"alias": self.source["alias"].upper()}):
            with self.subTest(overrides=overrides):
                # Give invalid entries a unique alias unless testing the alias itself.
                entry = dict(self.source, alias="extra")
                entry.update(overrides)
                self.write_manifest(self.source, entry)
                with self.assertRaises(ValueError):
                    work.stage_work(self.manifest, self.target)
                self.assertFalse(self.target.exists())

    def test_refuses_symlink_roots_targets_and_checkout_writes(self):
        link = self.tmp / "linked"
        link.symlink_to(work.ROOT, target_is_directory=True)
        self.write_manifest(dict(self.source, root=str(link)))
        with self.assertRaisesRegex(ValueError, "symlink"):
            work.stage_work(self.manifest, self.target)
        self.write_manifest(self.source)
        empty = self.tmp / "empty"
        empty.mkdir()
        dest = self.tmp / "linked-target"
        dest.symlink_to(empty, target_is_directory=True)
        for target in (dest, dest / "child", work.ROOT / "docs" / self.tmp.name):
            with self.subTest(target=target), self.assertRaises(ValueError):
                work.stage_work(self.manifest, target)
        self.assertFalse(list(empty.iterdir()))
        (empty / "sentinel").write_text("keep")
        with self.assertRaisesRegex(ValueError, "empty"):
            work.stage_work(self.manifest, empty)
        self.assertEqual((empty / "sentinel").read_text(), "keep")
