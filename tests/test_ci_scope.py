import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.ci_scope import comparison_base, docs_only


class ScopeTests(unittest.TestCase):
    def test_event_ranges_and_full_builds(self):
        push = {"ref": "refs/heads/main", "before": "previous", "head_commit": {"message": "docs"}}
        self.assertEqual(comparison_base("push", push), "previous")
        pr = {"pull_request": {"base": {"sha": "target"}}}
        self.assertEqual(comparison_base("pull_request", pr), "target")
        self.assertIsNone(comparison_base("workflow_dispatch", {}))
        self.assertIsNone(comparison_base("push", {**push, "ref": "refs/tags/v2.1"}))
        push["head_commit"]["message"] = "release [PUBLISH-ALPHA2]"
        self.assertIsNone(comparison_base("push", push))

    def test_complete_diff_including_deleted_and_renamed_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                     "-c", "commit.gpgsign=false", *args], cwd=root, text=True,
                ).strip()

            def commit():
                git("add", "-A")
                git("commit", "-qm", "fixture")
                return git("rev-parse", "HEAD")

            git("init", "-q")
            code = root / "bridge.py"
            code.write_text("original")
            base = commit()
            self.assertFalse(docs_only(base, root))
            self.assertFalse(docs_only("0" * 40, root))
            (root / "docs/assets").mkdir(parents=True)
            for name in ("README.md", "docs/README_EN.md", "docs/assets/wechat-group.png"):
                (root / name).write_text("fixture")
            docs = commit()
            self.assertTrue(docs_only(base, root))
            code.rename(root / "docs/old.md")
            commit()
            (root / "README.md").write_text("another edit")
            commit()
            self.assertFalse(docs_only(docs, root))
            self.assertFalse(docs_only(base, root))
