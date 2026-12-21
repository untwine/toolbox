import dataclasses
from unittest import mock

from tests.fake_gh import FakeGh
from tests.fake_world import FakeWorld
from tests.helpers import TempTest, needs_filter_repo, sh_git
from untwine_cli import UntwineError, add, gitutil, manifest


def resolve_all_markers(path):
    """Resolve every review marker the way a maintainer would, then amend the config commit."""
    for rel in sh_git(path, "grep", "-l", "TODO(untwine)").splitlines():
        lines = (path / rel).read_text().splitlines(True)
        if rel in ("src/CMakeLists.txt", "test/CMakeLists.txt"):
            lines = [l for l in lines if not l.startswith("#")]
        else:
            lines = [l for l in lines if "TODO(untwine)" not in l]
        (path / rel).write_text("".join(lines))


@needs_filter_repo
class PublishRepoTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, extra_libs=True)
        self.gh = FakeGh({}, root=self.tmp / "remotes")
        self.enterContext(mock.patch("untwine_cli.github._gh", self.gh))
        self.path, _ = add.add(self.world.m, "qux")
        self.m = manifest.load(self.world.manifest_path)

    def resolve_markers(self):
        resolve_all_markers(self.path)
        sh_git(self.path, "commit", "-q", "-a", "--amend", "--no-edit")

    def test_configure_published_repo(self):
        self.resolve_markers()
        add.publish_repo(self.m, "pxr-qux", confirm=lambda lines: True)
        m = dataclasses.replace(self.m, release_reviewer="someone")
        shown = []
        self.assertFalse(add.configure_repo(m, "pxr-qux", confirm=lambda lines: shown.extend(lines) or False))
        self.assertIn("require someone's review in its 'release' environment, keeping its other protection", shown)
        self.assertTrue(add.configure_repo(m, "pxr-qux", confirm=lambda lines: True))
        self.assertEqual(self.gh.settings["untwine/pxr-qux"]["environments"]["reviewers"], [{"type": "User", "id": 4242}])
        policy = {"protected_branches": True, "custom_branch_policies": False}
        self.gh.environments["untwine/pxr-qux"] = {"deployment_branch_policy": policy, "can_admins_bypass": False,
                                                   "protection_rules": [
            {"type": "wait_timer", "wait_timer": 5}, {"type": "required_reviewers", "prevent_self_review": True}]}
        add.configure_repo(m, "pxr-qux", confirm=lambda lines: True)
        kept = self.gh.settings["untwine/pxr-qux"]["environments"]
        self.assertEqual((kept["deployment_branch_policy"], kept["wait_timer"], kept["prevent_self_review"],
                          kept["can_admins_bypass"]), (policy, 5, True, False))
        self.gh.environments["untwine/pxr-qux"] = "error"
        with self.assertRaisesRegex(UntwineError, "cannot read the release environment"):
            add.configure_repo(m, "pxr-qux", confirm=lambda lines: True)
        with self.assertRaisesRegex(UntwineError, "no release_reviewer"):
            add.configure_repo(dataclasses.replace(m, release_reviewer=""), "pxr-qux", confirm=lambda lines: True)
        with self.assertRaisesRegex(UntwineError, "does not exist on GitHub"):
            local_only = next(n for n in m.repos if n != "pxr-qux" and m.repo_path(n).is_dir())
            add.configure_repo(m, local_only, confirm=lambda lines: True)

    def test_publish_refuses_markers(self):
        with self.assertRaisesRegex(UntwineError, "todo"):
            add.publish_repo(self.m, "pxr-qux", confirm=lambda lines: True)
        self.assertEqual(self.gh.origins, {})

    def test_publish(self):
        self.resolve_markers()
        self.assertIsNone(add.publish_repo(self.m, "pxr-qux", confirm=lambda lines: False))
        self.assertEqual(self.gh.origins, {})
        url = add.publish_repo(self.m, "pxr-qux", confirm=lambda lines: True)
        origin = self.gh.origins["untwine/pxr-qux"]
        self.assertEqual(url, str(origin))
        self.assertEqual(sh_git(origin, "rev-parse", "refs/heads/main"), gitutil.rev(self.path, "main"))
        self.assertEqual(sh_git(origin, "rev-parse", "refs/heads/open-usd"), gitutil.rev(self.path, "open-usd"))
        self.assertEqual(gitutil.git(self.path, "rev-parse", "--abbrev-ref", "main@{upstream}"), "origin/main")
        description, _ = add.repo_settings(self.m, "pxr-qux")
        self.assertEqual(self.gh.settings["untwine/pxr-qux"], {
            "description": description, "topics": ["pixar", "open-usd", "qux"],
            "environments": {"environment": "release", "reviewers": [{"type": "User", "id": 4242}],
                             "prevent_self_review": False, "deployment_branch_policy": None, "wait_timer": 0,
                             "can_admins_bypass": True},
        })
        with self.assertRaisesRegex(UntwineError, "already published"):
            add.publish_repo(self.m, "pxr-qux", confirm=lambda lines: True)
