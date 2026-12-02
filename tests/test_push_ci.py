from unittest import mock

from tests.fake_gh import FakeGh
from tests.fake_world import FakeWorld
from tests.helpers import TempTest, needs_filter_repo, sh_git
from untwine_cli import UntwineError, gitutil, release, state, sync

TAG = "v26.11"


@needs_filter_repo
class PushCiTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, {"upstream-edit"})
        self.gh = FakeGh({"untwine/pxr-foo": self.world.origin})
        self.enterContext(mock.patch("untwine_cli.github._gh", self.gh))

    def push(self, lines=None):
        lines = [] if lines is None else lines
        return release.push_ci(self.world.m, TAG, "pxr-foo", confirm=lambda l: lines.extend(l) or True)

    def test_push_runs_ci_on_the_sync_branch_only(self):
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        lines = []
        self.assertEqual(self.push(lines), ["linux.yml"])
        self.assertEqual(len(lines), 1, lines)
        tip = gitutil.rev(self.world.clone, state.sync_branch(TAG))
        self.assertEqual(sh_git(self.world.origin, "rev-parse", f"refs/heads/{state.sync_branch(TAG)}"), tip)
        self.assertEqual(sh_git(self.world.origin, "branch", "--list", state.sync_open_usd(TAG)), "")
        self.assertEqual([(r["workflow"], r["sha"]) for r in self.gh.runs], [("linux.yml", tip)])
        self.assertEqual(release.ci_state(self.world.m, TAG, "pxr-foo"), "pass")

    def test_refuses_unverified(self):
        world = FakeWorld(self.tmp / "other", {"fix-conflict"})
        sync.sync(world.m, TAG, ["pxr-foo"])
        with self.assertRaisesRegex(UntwineError, "only a verified"):
            release.push_ci(world.m, TAG, "pxr-foo", confirm=lambda lines: True)

    def test_nothing_happens_without_confirmation(self):
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        self.assertEqual(release.push_ci(self.world.m, TAG, "pxr-foo", confirm=lambda lines: False), [])
        self.assertEqual(sh_git(self.world.origin, "branch", "--list", "sync/*"), "")
        self.assertEqual(self.gh.runs, [])
        self.assertIsNone(release.ci_state(self.world.m, TAG, "pxr-foo"))

    def test_refuses_until_dependencies_are_promoted(self):
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        with mock.patch("untwine_cli.release._in_release", return_value=True):
            with self.assertRaisesRegex(UntwineError, "promote and publish pxr-arch, pxr-boost first"):
                self.push()
        self.assertEqual(self.gh.runs, [])

    def test_asks_whether_dependencies_are_published(self):
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        lines = []
        with mock.patch("untwine_cli.release._in_release", return_value=True), \
                mock.patch("untwine_cli.release._unpromoted_deps", return_value=[]):
            self.push(lines)
        self.assertIn("pxr-arch, pxr-boost: are they published at 26.11?", lines[-1])

    def test_only_one_repository(self):
        with self.assertRaises(UntwineError):
            release.push_ci(self.world.m, TAG, "pxr-nope", confirm=lambda lines: True)

    def test_a_repository_without_ci_workflows_needs_no_run(self):
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        with mock.patch("untwine_cli.release.ci_workflows", return_value=[]):
            self.assertEqual(self.push(), [])
            self.assertEqual(release.ci_state(self.world.m, TAG, "pxr-foo"), "pass")
        self.assertEqual(self.gh.runs, [])
