import io
from contextlib import redirect_stdout

from tests.fake_world import FakeWorld
from tests.helpers import TempTest, commit, needs_filter_repo, write
from untwine_cli import cli, verify


@needs_filter_repo
class VerifyTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp)
        self.repo = self.world.m.repos["pxr-foo"]

    def checks(self) -> set[str]:
        return {f.check for f in verify.run_checks(self.world.clone, self.world.m, self.repo)}

    def mutate(self, rel: str, old: str, new: str) -> None:
        path = self.world.clone / rel
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def test_conforming_repo_passes(self):
        self.assertEqual(verify.run_checks(self.world.clone, self.world.m, self.repo), [])

    def test_each_check_fires(self):
        cases = [
            ("quoted-include", "src/pxr/foo/bar.h", "#include <pxr/arch/api.h>", '#include "pxr/arch/api.h"'),
            ("old-include-path", "src/pxr/foo/bar.h", "#include <pxr/arch/api.h>", "#include <pxr/base/arch/api.h>"),
            ("namespace-macro", "src/pxr/foo/bar.h", "FOO_NAMESPACE_OPEN_SCOPE", "PXR_NAMESPACE_OPEN_SCOPE"),
            ("notice", "NOTICE.txt", "modified, standalone redistribution", "copy"),
            ("cxx-standard", "src/CMakeLists.txt", "cxx_std_17", "cxx_std_14"),
            ("install-dir", "src/CMakeLists.txt", "RUNTIME DESTINATION ${CMAKE_INSTALL_LIBDIR}", "RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR}"),
            ("exact-version", "CMakeLists.txt", " EXACT REQUIRED", " REQUIRED"),
            ("conan", "conanfile.py", '"cmake_find_mode", "none"', '"cmake_find_mode", "both"'),
            ("deps", "conanfile.py", 'self.requires("pxr-arch/26.8"', 'self.requires("pxr-gf/26.8"'),
            ("transitive-headers", "conanfile.py", '"pxr-arch/26.8", transitive_headers=True', '"pxr-arch/26.8"'),
            ("python-forward", "conanfile.py", 'self.options["pxr-boost"].python_version', "pass  #"),
            ("bridge", "src/pxr/foo/pxr.h.in", "<pxr/arch/pxr.h>", "<string>"),
            ("gitignore", ".gitignore", "/build/", "build/"),
            ("agents", "AGENTS.md", "untwine/toolbox/blob/main/AGENTS.md", "untwine/toolbox"),
            ("python-pin", "pyproject.toml", '"pxr-arch==26.8.*"', '"pxr-arch==26.8"'),
            ("fp-contract", "CMakeLists.txt", "-ffp-contract=off", "-ffast-math"),
            ("fp-contract", "CMakeLists.txt", "if (NOT MSVC)", "if (APPLE)"),
            ("ci", ".github/workflows/linux.yml", "-march=x86-64", "-march=native"),
        ]
        for check, rel, old, new in cases:
            with self.subTest(check):
                original = (self.world.clone / rel).read_text()
                self.mutate(rel, old, new)
                self.assertIn(check, self.checks())
                (self.world.clone / rel).write_text(original)

    def test_release_always_builds_its_own_package(self):
        good = ("run: conan create . --build='missing:!pxr-*' --build='pxr-foo/*'\n"
                "if grep -c \"Package '.*' already in server\" upload.log\n")
        rel = ".github/workflows/conan.yml"
        commit(self.world.clone, {rel: good}, "release")
        self.assertNotIn("release", self.checks())
        for bad in (good.replace("--build='missing:!pxr-*'", "--build=missing"),
                    good.replace(" --build='pxr-foo/*'", ""),
                    good.replace("already in server", "")):
            with self.subTest(bad):
                commit(self.world.clone, {rel: bad}, "bad release")
                self.assertIn("release", self.checks())

    def test_plugin_resources_reach_conan_consumers(self):
        commit(self.world.clone, {"src/pxr/foo/plugInfo.json": "{}\n"}, "plugin")
        self.assertIn("plugin-path", self.checks())
        line = ('        self.runenv_info.append_path("PXR_PLUGINPATH_NAME", '
                'os.path.join(self.package_folder, "lib", "usd", "foo", "resources"))\n')
        conan = self.world.clone / "conanfile.py"
        commit(self.world.clone, {"conanfile.py": conan.read_text() + line}, "plugin path")
        self.assertNotIn("plugin-path", self.checks())

    def test_plugin_root_is_not_a_placeholder(self):
        commit(self.world.clone, {"src/pxr/foo/plugInfo.json": '{"Root": "@PLUG_INFO_ROOT@"}\n'}, "plugin")
        self.assertIn("plugin-path", self.checks())
        commit(self.world.clone, {"src/pxr/foo/plugInfo.json": '{"Root": ".."}\n'}, "plugin root")
        found = [f.message for f in verify.run_checks(self.world.clone, self.world.m, self.repo) if f.check == "plugin-path"]
        self.assertFalse([f for f in found if "plugInfo.json:" in f])

    def test_onetbb_is_linked_by_consumers(self):
        line = '        self.requires("onetbb/2023.1.0", transitive_headers=True)\n'
        conan = self.world.clone / "conanfile.py"
        conan.write_text(conan.read_text() + line)
        self.assertIn("transitive-libs", self.checks())
        self.assertNotIn("transitive-headers", self.checks())
        conan.write_text(conan.read_text().replace("headers=True)\n" , "headers=True, transitive_libs=True)\n"))
        self.assertNotIn("transitive-libs", self.checks())

    def test_category_named_library_paths_are_not_old(self):
        self.mutate("src/pxr/foo/bar.h", "#include <pxr/arch/api.h>", "#include <pxr/usd/stage.h>")
        self.assertNotIn("old-include-path", self.checks())

    def test_resource_plugin_placeholders_are_never_read(self):
        info = '{"LibraryPath": "@PLUG_INFO_LIBRARY_PATH@", "Type": "resource"}\n'
        commit(self.world.clone, {"test/testFoo/resources/plugInfo.json": info}, "resource plugin")
        self.assertNotIn("test-plugin", self.checks())

    def test_test_plugins(self):
        write(self.world.clone, {"test/TestFooPlugin_plugInfo.json": '{"LibraryPath": "@TEST_PLUG_INFO_LIBRARY_PATH@"}\n'})
        commit(self.world.clone, {}, "loose plugin")
        self.assertIn("test-plugin", self.checks())
        (self.world.clone / "test/TestFooPlugin_plugInfo.json").unlink()
        write(self.world.clone, {
            "test/plugins/CMakeLists.txt": "add_subdirectory(TestFooPlugin)\n",
            "test/plugins/TestFooPlugin/CMakeLists.txt": "add_library(TestFooPlugin SHARED plugin.cpp)\n",
            "test/plugins/TestFooPlugin/plugInfo.json": '{"LibraryPath": "$<TARGET_FILE:TestFooPlugin>"}\n',
            "test/plugins/TestFooOther/CMakeLists.txt": "add_library(TestFooOther SHARED plugin.cpp)\n",
        })
        commit(self.world.clone, {}, "plugins")
        found = [f.message for f in verify.run_checks(self.world.clone, self.world.m, self.repo) if f.check == "test-plugin"]
        self.assertEqual(found, ["test/plugins/CMakeLists.txt does not add_subdirectory(TestFooOther)"])
        self.mutate("test/plugins/TestFooPlugin/plugInfo.json", "$<TARGET_FILE:TestFooPlugin>", "libTestFooPlugin.so")
        self.assertIn("test-plugin", self.checks())

    def test_installed_plugin_paths_and_unused_tests(self):
        write(self.world.clone, {
            "test/testFooPlugin.py": "root = os.path.join(os.path.dirname(__file__), 'FooPlugins')\n",
            "test/testFoo.cpp": "// the FooPlugins folder is fine in a comment\n",
            "test/CMakeLists.txt": (
                "add_executable(testFooUsed testFooUsed.cpp)\n"
                "target_link_libraries(testFooUsed PUBLIC foo)\n"
                "add_test(testFooUsed testFooUsed)\n"
                "add_executable(testFooUnused testFooUnused.cpp)\n"
                "target_link_libraries(testFooUnused PUBLIC foo)\n"
                "# add_test(testFooUnused testFooUnused)\n"
                "# Build-only: compiling it is the test.\n"
                "add_executable(testFooBuildOnly testFooBuildOnly.cpp)\n"),
        })
        commit(self.world.clone, {}, "tests")
        found = [(f.check, f.message.split(" (")[0]) for f in verify.run_checks(self.world.clone, self.world.m, self.repo)
                 if f.check in ("test-plugin", "test-unused")]
        self.assertEqual(found, [
            ("test-plugin", "test/testFooPlugin.py:1: root = os.path.join(os.path.dirname(__file__), 'FooPlugins')"),
            ("test-unused", "test/CMakeLists.txt: testFooUnused is built but never run"),
        ])

    def test_missing_agents_md(self):
        (self.world.clone / "AGENTS.md").unlink()
        self.assertIn("agents", self.checks())

    def test_root_sources_ci_and_markers(self):
        write(self.world.clone, {
            "stray.cpp": "x\n",
            ".github/workflows/windows.yml": "on:\n  schedule:\n    - cron: '0 0 * * *'\njobs:\n  t:\n    steps:\n      - uses: actions/checkout@v6\n      - run: Add-MpPreference -ExclusionPath x\n",
            "src/pxr/foo/todo.h": "// TODO(untwine): review\n",
        })
        commit(self.world.clone, {}, "stray files")
        self.assertTrue({"root-source", "ci", "todo"} <= self.checks())

    def test_release_files(self):
        self.assertFalse({"shared-file", "wheel-test", "release-tag", "metadata"} & self.checks())
        pypi = ("jobs:\n  build:\n    steps:\n      - uses: pypa/cibuildwheel@v4.2.0\n        env:\n"
                "          CIBW_TEST_COMMAND: python {project}/test/testWheel.py\n"
                "      - uses: ./.github/actions/release-tag\n")
        commit(self.world.clone, {".github/workflows/pypi.yml": pypi}, "pypi workflow without its shared files")
        self.assertIn("shared-file", self.checks())
        commit(self.world.clone, {rel: verify.shared_text(rel) for rel in verify.SHARED_FILES}, "shared files")
        self.assertNotIn("shared-file", self.checks())
        self.assertNotIn("wheel-test", self.checks())
        commit(self.world.clone, {".github/workflows/pypi.yml": pypi.replace("CIBW_TEST_COMMAND", "CIBW_X")}, "untested")
        self.assertIn("wheel-test", self.checks())
        commit(self.world.clone, {".github/workflows/pypi.yml": pypi.replace("release-tag", "other")}, "untagged")
        self.assertIn("release-tag", self.checks())
        text = self.world.clone.joinpath("pyproject.toml").read_text()
        commit(self.world.clone, {"pyproject.toml": text.replace('requires-python = ">=3.9"', 'requires-python = ">=3.8"')},
               "old python floor")
        self.assertIn("metadata", self.checks())

    def test_python_rpath_guard(self):
        rel = "src/python/CMakeLists.txt"
        guarded = ("set_target_properties(pyFoo PROPERTIES INSTALL_RPATH x)\nif(NOT SKBUILD)\n"
                   "    set_target_properties(pyFoo PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE)\nendif()\n")
        commit(self.world.clone, {rel: guarded}, "guarded")
        self.assertNotIn("python-rpath", self.checks())
        commit(self.world.clone, {rel: "set_target_properties(pyFoo PROPERTIES\n    INSTALL_RPATH_USE_LINK_PATH TRUE\n)\n"}, "unguarded")
        self.assertIn("python-rpath", self.checks())

    def test_library_wheel_rpath(self):
        rel = "src/CMakeLists.txt"
        base = self.world.clone.joinpath(rel).read_text() + "add_library(foo x.cpp)\n"
        conan_only = "if(NOT WIN32 AND NOT SKBUILD)\n    set_target_properties(foo PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE)\nendif()\n"
        commit(self.world.clone, {rel: base + conan_only}, "conan-only rpath")
        self.assertIn("library-rpath", self.checks())
        wheel = ('if(SKBUILD AND APPLE)\n    set_target_properties(foo PROPERTIES INSTALL_RPATH "@loader_path")\n'
                 'elseif(SKBUILD AND NOT WIN32)\n    set_target_properties(foo PROPERTIES INSTALL_RPATH "$ORIGIN")\n'
                 'elseif(NOT WIN32)\n    set_target_properties(foo PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE)\nendif()\n')
        commit(self.world.clone, {rel: base + wheel}, "wheel rpath")
        self.assertNotIn("library-rpath", self.checks())

    def test_leftover_todo_block(self):
        commit(self.world.clone, {"src/CMakeLists.txt": "# Python, and test lists with this library's own, "
                                  "declared upstream as:\n#   PUBLIC_HEADERS: api.h\n"}, "half-cleaned block")
        self.assertIn("todo", self.checks())

    def test_history_rejects_ai_trailers(self):
        commit(self.world.clone, {"x.txt": "x\n"}, "Tweak.\n\nCo-Authored-By: Someone <a@b.c>")
        self.assertIn("ai-attribution", {f.check for f in verify.check_history(self.world.clone, self.repo, "open-usd", "HEAD")})

    def test_diff_report_lists_fix_only(self):
        rows = verify.diff_report(self.world.clone, self.repo)
        self.assertEqual([(rel, ws) for rel, _, ws in rows], [("src/pxr/foo/bar.h", False)])

    def test_cli_verify(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--manifest", str(self.world.manifest_path), "verify", "pxr-foo", "--diff"])
        self.assertEqual(code, 0)
        self.assertIn("pxr-foo: ok", out.getvalue())
        self.assertIn("src/pxr/foo/bar.h", out.getvalue())
