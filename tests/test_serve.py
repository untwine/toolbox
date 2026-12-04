import json
import threading
import urllib.request
from unittest import mock

from tests.fake_gh import FakeGh
from tests.fake_world import FakeWorld
from tests.helpers import TempTest, needs_filter_repo, sh_git
from untwine_cli import UntwineError, gitutil, release, serve, state, sync

TAG = "v26.11"


@needs_filter_repo
class ServeTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, {"upstream-edit"})
        self.gh = FakeGh({"untwine/pxr-foo": self.world.origin})
        self.calls = []
        self.enterContext(mock.patch("untwine_cli.github._gh", self.counted_gh))
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        self.wt = state.worktree_path(self.world.m, TAG, "pxr-foo")

    def counted_gh(self, args, input=None):
        self.calls.append(args[:2])
        return self.gh(args, input)

    def ci_queries(self):
        return sum(1 for c in self.calls if c == ["run", "list"])

    def fixup(self):
        target = gitutil.git(self.wt, "log", "--format=%H", "--grep=^Add minimal", f"{state.sync_open_usd(TAG)}..HEAD")
        (self.wt / "README.md").write_text("edited\n")
        sh_git(self.wt, "commit", "-q", "-a", f"--fixup={target}")

    def test_ci_cache_asks_again_only_while_running(self):
        now = [0.0]
        ci = serve.CiCache(self.world.m, TAG, ttl=60, clock=lambda: now[0])
        self.assertIsNone(ci.state("pxr-foo"))
        self.assertEqual(self.ci_queries(), 0)
        release.push_ci(self.world.m, TAG, "pxr-foo", confirm=lambda lines: True)
        self.gh.check_state = "pending"
        self.assertEqual(ci.state("pxr-foo"), "pending")
        queried = self.ci_queries()
        now[0] = 30
        self.assertEqual(ci.state("pxr-foo"), "pending")
        self.assertEqual(self.ci_queries(), queried)
        self.gh.check_state = "pass"
        now[0] = 61
        self.assertEqual(ci.state("pxr-foo"), "pass")
        queried = self.ci_queries()
        now[0] = 1000
        self.assertEqual(ci.state("pxr-foo"), "pass")
        self.assertEqual(self.ci_queries(), queried)
        self.fixup()
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        self.assertIsNone(ci.state("pxr-foo"))
        release.push_ci(self.world.m, TAG, "pxr-foo", confirm=lambda lines: True)
        self.assertEqual(ci.state("pxr-foo"), "pass")
        self.assertGreater(self.ci_queries(), queried)

    def test_version_moves_only_with_changed_sections(self):
        live = serve.Live(self.world.m, TAG, use_github=False)
        live.refresh()
        first = live.version
        self.assertEqual(set(live.changed(0)["sections"]), {"overview", "pxr-foo"})
        live.refresh()
        self.assertEqual(live.version, first)
        self.assertEqual(live.changed(first)["sections"], {})
        self.fixup()
        live.refresh()
        self.assertGreater(live.version, first)
        self.assertIn("replayed", live.changed(first)["sections"]["pxr-foo"])

    def test_failed_refresh_keeps_the_previous_state(self):
        live = serve.Live(self.world.m, TAG, use_github=False)
        live.refresh()
        before = live.changed(0)
        with mock.patch("untwine_cli.report.collect", side_effect=UntwineError("boom")):
            live.refresh()
        after = live.changed(0)
        self.assertIn("boom", after["error"])
        self.assertEqual(after["sections"], before["sections"])
        live.refresh()
        self.assertIsNone(live.changed(0)["error"])

    def test_http(self):
        live = serve.Live(self.world.m, TAG, use_github=False)
        live.refresh()
        server = serve.make_server(live, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = urllib.request.urlopen(f"{base}/").read().decode()
        self.assertIn('data-section="pxr-foo"', page)
        self.assertIn(f"let version = {live.version};", page)
        data = json.loads(urllib.request.urlopen(f"{base}/sections?since={live.version}").read())
        self.assertEqual((data["version"], data["sections"]), (live.version, {}))
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base}/nope")
