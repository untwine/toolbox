import textwrap

from tests.helpers import TempTest, commit, init, needs_filter_repo, sh_git
from untwine_cli import gitutil, upstream
from untwine_cli.manifest import Repo

TF = textwrap.dedent("""\
    pxr_library(tf
        LIBRARIES
            arch
            ${WINLIBS}
            TBB::tbb

        PUBLIC_CLASSES
            token

        PYMODULE_CPPFILES
            module.cpp
    )
    """)
TS = textwrap.dedent("""\
    set(libs
        vt
        gf
        tf
    )

    pxr_library(ts
        LIBRARIES
            ${libs}
    )
    """)
WORK = textwrap.dedent("""\
    if (use_tbb)
        set(work_impl_libraries TBB::tbb)
    else()
        set(work_impl_target "${PXR_WORK_IMPL}::${PXR_WORK_IMPL}")
    endif()

    pxr_library(work
        LIBRARIES
            tf
            trace
            # libWork still depends on tbb for concurrent containers even
            # when using a custom implementation.
            TBB::tbb
            ${work_impl_target}

        PYMODULE_FILES
            __init__.py
    )
    """)
ARCH = textwrap.dedent("""\
    pxr_library(arch
        LIBRARIES
            ${CMAKE_DL_LIBS}
            ${ARCH_PLATFORM_LIBS}

        PUBLIC_CLASSES
            align
    )
    """)
KNOWN = {"arch", "tf", "gf", "vt", "trace", "work", "js", "boost"}


class ParseTest(TempTest):
    def test_real_declarations(self):
        cases = {
            "tf": (TF, ("arch",), True, True),
            "ts": (TS, ("vt", "gf", "tf"), False, False),
            "work": (WORK, ("tf", "trace"), True, True),
            "arch": (ARCH, (), False, False),
        }
        for name, (text, deps, tbb, python) in cases.items():
            with self.subTest(name):
                library = upstream.parse_pxr_library(text)
                self.assertEqual(library.name, name)
                self.assertEqual(library.has_python, python)
                derived = upstream.derive_deps(library, KNOWN)
                self.assertEqual(derived, upstream.Dependencies(deps, tbb))

    def test_unknown_entry_is_an_error(self):
        library = upstream.parse_pxr_library(TF.replace("arch", "mystery"))
        with self.assertRaisesRegex(upstream.UpstreamError, "mystery"):
            upstream.derive_deps(library, KNOWN)

    def test_plugin(self):
        text = ("pxr_plugin(usdShaders\n    LIBRARIES\n        ar\n        usdShade\n"
                "    PRIVATE_CLASSES\n        discoveryPlugin\n    RESOURCE_FILES\n        plugInfo.json\n)\n")
        library = upstream.parse_pxr_library(text)
        self.assertEqual((library.name, library.plugin, library.has_python), ("usdShaders", True, False))
        self.assertEqual(library.libraries, ("ar", "usdShade"))
        self.assertFalse(upstream.parse_pxr_library(TF).plugin)

    def test_missing_declaration(self):
        with self.assertRaises(upstream.UpstreamError):
            upstream.parse_pxr_library("project(x)\n")

    def test_expected_deps(self):
        repo = Repo("pxr-js", upstream="pxr/base/js", deps=("arch", "tf"), extra_deps={"arch": "why"})
        self.assertEqual(upstream.expected_deps(repo, upstream.Dependencies(("tf",), False)), {"arch", "tf"})
        repo = Repo("pxr-tf", upstream="pxr/base/tf", python="optional", deps=("arch", "boost"))
        self.assertEqual(upstream.expected_deps(repo, upstream.Dependencies(("arch",), True)), {"arch", "boost"})


    def test_sections(self):
        library = upstream.parse_pxr_library(TF)
        self.assertEqual(library.sections["PUBLIC_CLASSES"], ("token",))
        self.assertEqual(library.sections["PYMODULE_CPPFILES"], ("module.cpp",))
        self.assertEqual(upstream.parse_pxr_library(TS).sections["LIBRARIES"], ("vt", "gf", "tf"))

    def test_test_plugins(self):
        text = TF + ("pxr_build_test_shared_lib(TestTfPlugin\n    INSTALL_PREFIX TfPlugins\n"
                     "    LIBRARIES\n        tf\n        arch\n    CPPFILES\n        testenv/TestTfPlugin.cpp\n)\n")
        self.assertEqual(upstream.parse_pxr_library(text).test_plugins,
                         (upstream.TestPlugin("TestTfPlugin", ("tf", "arch"), ("testenv/TestTfPlugin.cpp",), "TfPlugins"),))
        self.assertEqual(upstream.parse_pxr_library(TF).test_plugins, ())

    def test_test_plugins_renamed_macro(self):
        text = TF + ("pxr_build_test_plugin(TestTfPlugin\n    LIBRARIES\n        tf\n"
                     "    CPPFILES\n        testenv/TestTfPlugin_a.cpp\n        testenv/TestTfPlugin_b.cpp\n)\n")
        self.assertEqual(upstream.parse_pxr_library(text).test_plugins,
                         (upstream.TestPlugin("TestTfPlugin", ("tf",),
                                              ("testenv/TestTfPlugin_a.cpp", "testenv/TestTfPlugin_b.cpp")),))

    def test_unused_tests(self):
        text = TF + ("pxr_build_test(testTfA\n    CPPFILES\n        testenv/testTfA.cpp\n)\n"
                     "pxr_build_test(testTfB\n    CPPFILES\n        testenv/testTfB.cpp\n)\n"
                     "# pxr_register_test(testTfB COMMAND \"${CMAKE_INSTALL_PREFIX}/tests/testTfB\")\n"
                     "pxr_register_test(testTfA_args\n    COMMAND \"${CMAKE_INSTALL_PREFIX}/tests/testTfA --flag\"\n)\n")
        self.assertEqual(upstream.parse_pxr_library(text).unused_tests, ("testTfB",))


@needs_filter_repo
class FilterTest(TempTest):
    def test_filter_and_import(self):
        source = init(self.tmp / "OpenUSD")
        commit(source, {"pxr/base/foo/a.h": "a\n", "pxr/base/bar/b.h": "b\n"}, "one")
        sh_git(source, "tag", "v26.08")
        mirror = self.tmp / "mirror.git"
        sh_git(self.tmp, "clone", "-q", "--mirror", str(source), str(mirror))
        target = init(self.tmp / "pxr-foo")
        scratch = upstream.filter_subtree(mirror, "v26.08", "pxr/base/foo", self.tmp / "scratch")
        sha = upstream.import_filtered(target, scratch, "refs/untwine/v26.08/upstream")
        self.assertFalse(scratch.exists())
        self.assertEqual(gitutil.paths(target, sha), {"a.h"})
        with self.assertRaises(upstream.UpstreamError):
            upstream.filter_subtree(mirror, "v99.99", "pxr/base/foo", self.tmp / "scratch")

    def _mirror_with_merge(self):
        """A branch adding sub/f merged into a line that only changed files outside the subtree."""
        source = init(self.tmp / "OpenUSD")
        commit(source, {"pxr/base/foo/a.h": "a\n", "other.txt": "0\n"}, "base")
        sh_git(source, "checkout", "-q", "-b", "feature")
        commit(source, {"pxr/base/foo/f.h": "f\n"}, "add f")
        sh_git(source, "checkout", "-q", "-")
        commit(source, {"other.txt": "1\n"}, "outside the subtree")
        sh_git(source, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
        sh_git(source, "tag", "v26.08")
        mirror = self.tmp / "mirror.git"
        sh_git(self.tmp, "clone", "-q", "--mirror", str(source), str(mirror))
        return mirror

    def test_filter_keeps_merges_that_fast_forward_would_prune(self):
        mirror = self._mirror_with_merge()
        target = init(self.tmp / "pxr-foo")
        scratch = upstream.filter_subtree(mirror, "v26.08", "pxr/base/foo", self.tmp / "scratch")
        sha = upstream.import_filtered(target, scratch, "refs/untwine/v26.08/upstream")
        self.assertEqual(gitutil.paths(target, sha), {"a.h", "f.h"})
        self.assertEqual(gitutil.git(target, "log", "-1", "--format=%s", sha), "Merge feature")
        self.assertEqual(len(gitutil.git(target, "log", "-1", "--format=%p", sha).split()), 2)

    def test_filtered_tree_must_match_upstream(self):
        mirror = self._mirror_with_merge()
        scratch = upstream.filter_subtree(mirror, "v26.08", "pxr/base/foo", self.tmp / "scratch")
        sh_git(scratch, "checkout", "-q", "filtered")
        sh_git(scratch, "rm", "-q", "f.h")
        sh_git(scratch, "commit", "-q", "-m", "lose f")
        with self.assertRaisesRegex(upstream.UpstreamError, "differs from pxr/base/foo at v26.08"):
            upstream.check_filtered(mirror, "v26.08", "pxr/base/foo", scratch)
