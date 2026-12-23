import io
from unittest import mock

from tests.fake_gh import FakeGh
from tests.fake_world import FakeWorld
from tests.helpers import TempTest, commit, needs_filter_repo, sh_git
from untwine_cli import gitutil, manifest, release, report, state, sync, tags

TAG = "v26.11"


@needs_filter_repo
class PromoteTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, {"upstream-edit"})
        self.gh = FakeGh({"untwine/pxr-foo": self.world.origin})
        self.enterContext(mock.patch("untwine_cli.github._gh", self.gh))
        self.indexed = set()
        self.enterContext(mock.patch.object(tags, "on_index", lambda index, d, v: (index, d, v) in self.indexed))
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        release.push_ci(self.world.m, TAG, "pxr-foo", confirm=lambda lines: True)
        self.tip = gitutil.rev(self.world.clone, state.sync_branch(TAG))
        self.usd = gitutil.rev(self.world.clone, state.sync_open_usd(TAG))

    def promote(self):
        out = io.StringIO()
        done = release.promote(self.world.m, TAG, "pxr-foo", confirm=lambda lines: True, out=lambda s: out.write(s + "\n"))
        return done, out.getvalue()

    def test_promote(self):
        done, _ = self.promote()
        self.assertTrue(done)
        origin = self.world.origin
        self.assertEqual(sh_git(origin, "rev-parse", "refs/heads/main"), self.tip)
        self.assertEqual(sh_git(origin, "rev-parse", "refs/heads/open-usd"), self.usd)
        self.assertEqual(sh_git(origin, "branch", "--list", "sync/*"), "")
        self.assertEqual(gitutil.rev(self.world.clone, "main"), self.tip)
        self.assertEqual(gitutil.rev(self.world.clone, "open-usd"), self.usd)
        self.assertEqual(state.local_status(self.world.m, TAG, "pxr-foo").state, "promoted")
        self.assertFalse(state.worktree_path(self.world.m, TAG, "pxr-foo").exists())
        self.assertTrue((self.world.manifest_path.parent / "releases" / "v26.11.md").is_file())
        self.assertEqual(manifest.load(self.world.manifest_path).openusd, "v26.11")
        obj, peeled = tags.remote_tag(self.world.clone, "v26.11")
        self.assertEqual(peeled, self.tip)
        self.assertEqual(sh_git(origin, "cat-file", "-t", obj), "tag")

    def test_moves_an_unlocked_tag_to_the_promoted_tip(self):
        old = sh_git(self.world.origin, "rev-parse", "refs/heads/main")
        sh_git(self.world.clone, "push", "-q", "origin", f"{old}:refs/tags/v26.11")
        done, _ = self.promote()
        self.assertTrue(done)
        self.assertEqual(tags.remote_tag(self.world.clone, "v26.11")[1], self.tip)

    def test_refuses_a_locked_tag_on_another_commit(self):
        old = sh_git(self.world.origin, "rev-parse", "refs/heads/main")
        sh_git(self.world.clone, "push", "-q", "origin", f"{old}:refs/tags/v26.11")
        self.indexed = {("PyPI", "pxr-foo", "26.11")}
        done, out = self.promote()
        self.assertFalse(done)
        self.assertIn(f"v26.11 names {old[:12]} and pxr-foo 26.11 is on PyPI: bump the version", out)
        self.assertEqual(sh_git(self.world.origin, "rev-parse", "refs/heads/main"), old)

    def test_status_after_promote_reads_the_promoted_refs(self):
        before = report.collect(self.world.m, TAG, "pxr-foo", use_github=True)
        self.promote()
        after = report.collect(self.world.m, TAG, "pxr-foo", use_github=True)
        self.assertEqual(after.display_state, "promoted")
        self.assertEqual(after.checks, "pass")
        self.assertEqual(after.changed_files, before.changed_files)
        self.assertEqual(after.rows, before.rows)
        self.assertTrue(report.range_diff(self.world.clone, TAG))
        self.assertIn("README.md", report.version_diff(self.world.clone, TAG))

    def test_refuses_failing_checks(self):
        self.gh.check_state = "fail"
        done, out = self.promote()
        self.assertFalse(done)
        self.assertIn("CI is fail", out)

    def test_refuses_running_checks(self):
        self.gh.check_state = "pending"
        done, out = self.promote()
        self.assertFalse(done)
        self.assertIn("CI is pending", out)

    def test_refuses_when_origin_moved(self):
        other = self.tmp / "other"
        sh_git(self.tmp, "clone", "-q", str(self.world.origin), str(other))
        commit(other, {"x": "1\n"}, "Someone else pushed.")
        sh_git(other, "push", "-q", "origin", "main")
        done, out = self.promote()
        self.assertFalse(done)
        self.assertIn("origin/main moved", out)
        self.assertNotEqual(sh_git(self.world.origin, "rev-parse", "refs/heads/main"), self.tip)

    def test_refuses_a_tip_that_was_not_pushed(self):
        wt = state.worktree_path(self.world.m, TAG, "pxr-foo")
        target = gitutil.git(wt, "log", "--format=%H", "--grep=^Add minimal", f"{state.sync_open_usd(TAG)}..HEAD")
        (wt / "README.md").write_text("edited\n")
        sh_git(wt, "commit", "-q", "-a", f"--fixup={target}")
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        done, out = self.promote()
        self.assertFalse(done)
        self.assertIn("run push-ci", out)

    def test_discard_refused_after_promote(self):
        self.promote()
        with self.assertRaisesRegex(Exception, "already promoted"):
            sync.discard(self.world.m, TAG, [], confirm=lambda lines: True)
