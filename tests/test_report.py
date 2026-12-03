import io
from contextlib import redirect_stdout
from dataclasses import replace
from unittest import mock

from tests.fake_world import FakeWorld
from tests.helpers import TempTest, needs_filter_repo, sh_git
from untwine_cli import cli, report, report_html, sync

TAG = "v26.11"


@needs_filter_repo
class ReportTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, {"include-conflict", "new-file"})
        sync.sync(self.world.m, TAG, ["pxr-foo"])
        self.report = report.collect(self.world.m, TAG, "pxr-foo")

    def test_counts_and_table(self):
        self.assertEqual(self.report.counts["auto"], 1)
        self.assertEqual(self.report.counts["clean"], 2)
        text = report.table(self.world.m, TAG, [self.report])
        self.assertIn("v26.08 → v26.11", text)
        self.assertIn("pxr-foo", text)
        self.assertIn("verified", text)
        self.assertIn("3 (2/1/0/0)", text)
        waiting = report.RepoReport("pxr-foo", 1, self.report.status, [], [], 0, checks="fail", waiting=["pxr-arch"])
        self.assertIn("waits pxr-arch", report.table(self.world.m, TAG, [waiting]))

    def test_detail(self):
        text = report.detail(self.report, self.world.m, TAG)
        self.assertIn("Release 26.11", text)
        self.assertIn("auto", text)
        self.assertIn("src/pxr/foo/bar.cpp", text)
        self.assertIn("transform(old upstream)", text)
        self.assertIn("baz.h", text)

    def test_detail_with_diffs(self):
        self.assertNotIn("Range diff", report.detail(self.report, self.world.m, TAG))
        text = report.detail(self.report, self.world.m, TAG, diffs=True)
        self.assertIn("Range diff of Untwine commits:", text)
        self.assertIn("Version changes:", text)
        self.assertIn("0.26.11", text)

    def test_cli_status(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--manifest", str(self.world.manifest_path), "status", "--no-github"]), 0)
            self.assertEqual(cli.main(["--manifest", str(self.world.manifest_path), "status", "pxr-foo", "--no-github", "--diff"]), 0)
        self.assertIn("3 (2/1/0/0)", out.getvalue())
        self.assertIn("Untwine commits:", out.getvalue())
        self.assertIn("Range diff of Untwine commits:", out.getvalue())

    def test_html_page(self):
        page = report_html.render(self.world.m, TAG, [self.report])
        for text in ("v26.08 → v26.11", 'href="#pxr-foo"', "For review", "Untwine commits",
                     "Range diff of Untwine commits", "Version changes", "0.26.11"):
            self.assertIn(text, page)
        self.assertIn('class="badge verified"', page)

    def test_html_escapes_repository_content(self):
        status = replace(self.report.status, review=["<script>alert(1)</script>"])
        page = report_html.render(self.world.m, TAG, [replace(self.report, status=status)], diffs=False)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_diff_line_classes(self):
        self.assertEqual(report_html.diff_class("+version = 1"), "add")
        self.assertEqual(report_html.diff_class("-version = 0"), "del")
        self.assertEqual(report_html.diff_class("@@ -1 +1 @@"), "hunk")
        self.assertEqual(report_html.diff_class("+++ b/x"), "muted")
        rd = report_html.range_diff_class
        self.assertEqual(rd("2:  72be75e ! 2:  8ff9df6 Add minimal release configuration."), "commit")
        self.assertEqual(rd("    @@ CMakeLists.txt"), "hunk")
        self.assertEqual(rd("    + ## prefetch.h => src/pxr/arch/prefetch.h ##"), "hunk")
        self.assertEqual(rd("    ++    VERSION 0.26.11"), "patch-add")
        self.assertEqual(rd("    -+    VERSION 0.26.8"), "patch-del")
        self.assertEqual(rd("     +#include <pxr/arch/pxr.h>"), "add")
        self.assertEqual(rd("     -#include \"pxr/pxr.h\""), "del")
        self.assertEqual(rd("      unchanged"), "")

    def test_cli_status_html(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("webbrowser.open") as opened:
            self.assertEqual(cli.main(["--manifest", str(self.world.manifest_path), "status", "--html", "--no-github"]), 0)
        page = self.world.m.state_dir / "reports" / f"{TAG}.html"
        self.assertEqual(out.getvalue().strip(), str(page))
        self.assertIn("pxr-foo", page.read_text())
        opened.assert_called_once_with(page.as_uri())

    def test_github_web(self):
        for url in ("git@github.com:PixarAnimationStudios/OpenUSD.git", "https://github.com/PixarAnimationStudios/OpenUSD",
                    "https://github.com/PixarAnimationStudios/OpenUSD.git"):
            self.assertEqual(report_html.github_web(url), "https://github.com/PixarAnimationStudios/OpenUSD")
        self.assertIsNone(report_html.github_web("/tmp/OpenUSD"))

    def test_upstream_commits_link_to_openusd(self):
        with mock.patch("untwine_cli.report_html.github_web", return_value="https://github.com/o/OpenUSD"):
            links = report_html.upstream_links(self.world.m, TAG, "pxr-foo")
            page = report_html.render(self.world.m, TAG, [self.report], diffs=False)
        self.assertEqual(len(links), len(self.report.upstream_commits))
        short = self.report.upstream_commits[0].split(" ", 1)[0]
        upstream_sha = sh_git(self.world.upstream, "rev-parse", "v26.11")
        self.assertEqual(links[short], f"https://github.com/o/OpenUSD/commit/{upstream_sha}")
        self.assertIn(f'href="https://github.com/o/OpenUSD/commit/{upstream_sha}"', page)
        self.assertIn('href="https://github.com/untwine/pxr-foo/commit/', page)
