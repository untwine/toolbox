import io
import urllib.error
from unittest import mock

from tests.fake_gh import FakeGh
from tests.fake_world import FakeWorld
from tests.helpers import TempTest, commit, needs_filter_repo, sh_git
from untwine_cli import UntwineError, gitutil, tags

REFERENCE = "pxr-foo/26.8#" + "a" * 32


@needs_filter_repo
class TagsTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp)
        self.gh = FakeGh({"untwine/pxr-foo": self.world.origin})
        self.enterContext(mock.patch("untwine_cli.github._gh", self.gh))
        # Registries: what the indexes and Cloudsmith hold, and what a commit exports to Conan.
        self.indexed, self.conan = set(), set()
        self.enterContext(mock.patch.object(tags, "on_index", lambda index, d, v: (index, d, v) in self.indexed))
        self.enterContext(mock.patch.object(tags, "conan_reference", lambda clone, sha: REFERENCE))
        self.enterContext(mock.patch.object(tags, "on_conan_remote", lambda ref: ref in self.conan))
        self.clone, self.origin = self.world.clone, self.world.origin
        dev = (self.clone / "pyproject.toml").read_text().replace('name = "pxr-foo"', 'name = "pxr-foo-dev"')
        commit(self.clone, {"pyproject-dev.toml": dev}, "Add the dev wheel.")
        sh_git(self.clone, "push", "-q", "origin", "main")
        self.sha = gitutil.rev(self.clone, "main")
        self.prompts = []

    def confirm(self, lines):
        self.prompts.append(lines)
        return True

    def tag(self, confirm=None):
        return tags.tag_main(self.world.m, "pxr-foo", confirm=confirm or self.confirm)

    def announce(self):
        return tags.announce(self.world.m, "pxr-foo", confirm=self.confirm)

    def origin_tag(self):
        return tags.remote_tag(self.clone, "v26.8")

    def rewrite_main(self):
        """Amend the tip of main and force-push it, as folding a fix into the configuration does."""
        self.rewrites = getattr(self, "rewrites", 0) + 1
        sh_git(self.clone, "commit", "-q", "--amend", "--allow-empty", "-m", f"Add the dev wheel, amended {self.rewrites}.")
        sh_git(self.clone, "push", "-q", "--force", "origin", "main")
        return gitutil.rev(self.clone, "main")

    def test_tags_origin_main_with_an_annotated_tag(self):
        self.assertEqual(self.tag(), "v26.8")
        obj, peeled = self.origin_tag()
        self.assertEqual(peeled, self.sha)
        self.assertEqual(sh_git(self.origin, "cat-file", "-t", obj), "tag")
        self.assertIn("pxr-foo 26.8", sh_git(self.origin, "cat-file", "-p", obj))
        self.assertEqual(self.prompts, [[f"untwine/pxr-foo: v26.8 -> {self.sha[:12]}"]])

    def test_an_existing_tag_on_main_is_left_alone(self):
        self.tag()
        before = self.origin_tag()
        self.assertIsNone(self.tag())
        self.assertEqual(self.origin_tag(), before)

    def test_moves_a_tag_nothing_locks(self):
        self.tag()
        new = self.rewrite_main()
        self.assertEqual(self.tag(), "v26.8")
        self.assertEqual(self.origin_tag()[1], new)
        self.assertIn(f"(moved from {self.sha[:12]})", self.prompts[-1][0])

    def test_a_conan_publication_does_not_lock_the_tag(self):
        self.tag()
        self.conan.add(REFERENCE)
        new = self.rewrite_main()
        self.tag()
        self.assertEqual(self.origin_tag()[1], new)

    def test_refuses_to_move_a_tag_locked_by_an_index(self):
        for index in ("TestPyPI", "PyPI"):
            with self.subTest(index=index):
                self.tag()
                self.indexed = {(index, "pxr-foo-dev", "26.8")}
                self.rewrite_main()
                with self.assertRaisesRegex(UntwineError, f"pxr-foo-dev 26.8 is on {index}: bump the version"):
                    self.tag()
                self.indexed = set()
                self.tag()

    def test_refuses_to_move_a_tag_locked_by_its_release(self):
        self.tag()
        self.gh.releases["untwine/pxr-foo", "v26.8"] = {"id": 1, "body": ""}
        self.rewrite_main()
        with self.assertRaisesRegex(UntwineError, "the v26.8 GitHub Release is announced: bump the version"):
            self.tag()
        self.assertEqual(self.origin_tag()[1], self.sha)

    def test_refuses_a_local_main_that_differs_from_origin(self):
        commit(self.clone, {"x": "1\n"}, "Not pushed.")
        with self.assertRaisesRegex(UntwineError, "local main differs from origin/main"):
            self.tag()
        self.assertIsNone(self.origin_tag())

    def test_declining_pushes_nothing(self):
        self.assertIsNone(self.tag(confirm=lambda lines: False))
        self.assertIsNone(self.origin_tag())

    def test_pyproject_files_must_share_the_version(self):
        dev = (self.clone / "pyproject-dev.toml").read_text().replace('version = "26.8"', 'version = "26.8.1"')
        commit(self.clone, {"pyproject-dev.toml": dev}, "Bump the dev wheel only.")
        sh_git(self.clone, "push", "-q", "origin", "main")
        with self.assertRaisesRegex(UntwineError, "disagree on the version"):
            self.tag()

    def test_announce_needs_the_tag_on_main(self):
        with self.assertRaisesRegex(UntwineError, "v26.8 does not name origin/main.*untwine tag pxr-foo"):
            self.announce()
        self.tag()
        self.rewrite_main()
        with self.assertRaisesRegex(UntwineError, "does not name origin/main"):
            self.announce()

    def test_announce_needs_a_publication(self):
        self.tag()
        with self.assertRaisesRegex(UntwineError, "nothing of v26.8 is published yet"):
            self.announce()
        self.assertEqual(self.gh.releases, {})

    def test_announce_creates_the_release_with_every_publication(self):
        self.tag()
        self.indexed = {("PyPI", "pxr-foo", "26.8"), ("PyPI", "pxr-foo-dev", "26.8")}
        self.conan.add(REFERENCE)
        self.assertTrue(self.announce())
        release = self.gh.releases["untwine/pxr-foo", "v26.8"]
        self.assertEqual((release["name"], release["make_latest"]), ("v26.8", "legacy"))
        body = release["body"]
        self.assertTrue(body.startswith("Built from OpenUSD [v26.08](https://github.com/PixarAnimationStudios/"
                                        "OpenUSD/releases/tag/v26.08).\n\nChanges on top of OpenUSD:\n\n"
                                        "- Restructure the 'foo' library as a standalone package.\n"
                                        "- Add minimal release configuration.\n- bar: mark FooBar noexcept.\n- Add the dev wheel.\n"))
        self.assertIn(f"{tags.SECTION_START}\n### Published\n\n"
                      "- PyPI: [pxr-foo 26.8](https://pypi.org/project/pxr-foo/26.8/)\n"
                      "- PyPI: [pxr-foo-dev 26.8](https://pypi.org/project/pxr-foo-dev/26.8/)\n"
                      f"- Conan: `{REFERENCE}`\n{tags.SECTION_END}\n", body)
        self.assertNotIn("missing", "\n".join(self.prompts[-1]))

    def test_announce_lists_what_is_missing_and_updates_later(self):
        self.tag()
        self.indexed = {("PyPI", "pxr-foo", "26.8")}
        self.announce()
        self.assertIn("missing: pxr-foo-dev 26.8 on PyPI", self.prompts[-1])
        self.assertIn(f"missing: {REFERENCE} on Cloudsmith", self.prompts[-1])
        release = self.gh.releases["untwine/pxr-foo", "v26.8"]
        release["body"] = "Hand-written intro.\n\n" + release["body"] + "\nHand-written footer.\n"
        self.indexed.add(("PyPI", "pxr-foo-dev", "26.8"))
        self.conan.add(REFERENCE)
        self.announce()
        self.assertTrue(self.prompts[-1][0].startswith("untwine/pxr-foo: update v26.8"))
        body = release["body"]
        self.assertTrue(body.startswith("Hand-written intro.\n\nBuilt from OpenUSD"))
        self.assertTrue(body.endswith(f"`{REFERENCE}`\n{tags.SECTION_END}\n\nHand-written footer.\n"))
        self.assertEqual(body.count(tags.SECTION_START), 1)
        self.assertIn("pxr-foo-dev 26.8", body)

    def test_declining_announces_nothing(self):
        self.tag()
        self.indexed = {("PyPI", "pxr-foo", "26.8")}
        self.assertFalse(tags.announce(self.world.m, "pxr-foo", confirm=lambda lines: False))
        self.assertEqual(self.gh.releases, {})


class OnIndexTest(TempTest):
    def respond(self, status):
        def urlopen(url, timeout):
            raise urllib.error.HTTPError(url, status, "", {}, io.BytesIO(b""))
        return mock.patch("urllib.request.urlopen", urlopen)

    def test_only_404_means_missing(self):
        with self.respond(404):
            self.assertFalse(tags.on_index("PyPI", "pxr-foo", "26.8"))
        with self.respond(503), self.assertRaisesRegex(UntwineError, "cannot ask PyPI about pxr-foo 26.8: HTTP 503"):
            tags.on_index("PyPI", "pxr-foo", "26.8")

    def test_asks_the_index_named(self):
        urls = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False
        with mock.patch("urllib.request.urlopen", lambda url, timeout: urls.append(url) or Response()):
            self.assertTrue(tags.on_index("TestPyPI", "pxr-foo", "26.8"))
        self.assertEqual(urls, ["https://test.pypi.org/pypi/pxr-foo/26.8/json"])
