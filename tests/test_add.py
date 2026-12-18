import io
import json
from contextlib import redirect_stdout
from unittest import mock

from tests.fake_world import FakeWorld
from tests.helpers import TempTest, commit, init, needs_filter_repo
from untwine_cli import add, cli, gitutil, manifest, upstream, verify


@needs_filter_repo
class AddTest(TempTest):
    def setUp(self):
        super().setUp()
        self.world = FakeWorld(self.tmp, extra_libs=True)

    def test_add_creates_a_conforming_repository(self):
        path, sibling = add.add(self.world.m, "qux")
        self.assertEqual(sibling.name, "pxr-foo")
        m = manifest.load(self.world.manifest_path)
        repo = m.repos["pxr-qux"]
        self.assertEqual((repo.upstream, repo.python, repo.deps), ("pxr/base/qux", "optional", ("arch", "foo", "boost")))
        self.assertEqual({f.check for f in verify.run_checks(path, m, repo)}, {"todo"})
        subjects = gitutil.git(path, "log", "--format=%s", "open-usd..main").splitlines()
        self.assertEqual(subjects, ["Add minimal release configuration.",
                                    "Restructure the 'qux' library as a standalone package."])
        self.assertIn("pxrpythonsubst", gitutil.git(path, "log", "-1", "--format=%B", "main~1"))
        self.assertIn("<pxr/foo/pxr.h>", (path / "src/pxr/qux/pxr.h.in").read_text())
        self.assertIn("#include <pxr/foo/bar.h>", (path / "src/pxr/qux/qux.h").read_text())
        self.assertTrue((path / "src/python/wrapQux.cpp").is_file())
        self.assertTrue((path / "src/python/quxUtils.py").is_file())
        self.assertTrue((path / "test/testQuxPlugin/data.txt").is_file())
        self.assertFalse((path / "testenv").exists())
        self.assertEqual((path / "AGENTS.md").read_text(), verify.AGENTS_MD)
        self.assertFalse((path / "test/testQux.py").read_text().startswith("#!"))
        conan = (path / "conanfile.py").read_text()
        self.assertIn('class PxrQuxConan', conan)
        self.assertIn('self.requires("pxr-foo/26.8", transitive_headers=True)', conan)
        self.assertIn('self.options["pxr-foo"].python_version', conan)
        self.assertNotIn('self.options["pxr-arch"]', conan)
        self.assertIn("PUBLIC_CLASSES: qux", (path / "src/CMakeLists.txt").read_text())

    def test_add_moves_test_plugins_into_their_own_targets(self):
        path, _ = add.add(self.world.m, "qux")
        plugin = path / "test/plugins/TestQuxPlugin"
        self.assertEqual(sorted(p.name for p in plugin.iterdir()), ["CMakeLists.txt", "plugInfo.json", "plugin.cpp"])
        self.assertFalse((path / "test/TestQuxPlugin.cpp").exists())
        self.assertEqual((path / "test/plugins/CMakeLists.txt").read_text(),
                         "add_subdirectory(TestQuxMulti)\nadd_subdirectory(TestQuxPlugin)\n")
        multi = path / "test/plugins/TestQuxMulti"
        self.assertEqual(sorted(p.name for p in multi.iterdir()), ["CMakeLists.txt", "first.cpp", "second.cpp"])
        self.assertIn("add_library(TestQuxMulti SHARED first.cpp second.cpp)", (multi / "CMakeLists.txt").read_text())
        self.assertIn("target_link_libraries(TestQuxPlugin PUBLIC qux pxr::arch)", (plugin / "CMakeLists.txt").read_text())
        info = json.loads((plugin / "plugInfo.json").read_text())["Plugins"][0]
        self.assertEqual(info, {"Info": {}, "LibraryPath": "$<TARGET_FILE:TestQuxPlugin>", "Name": "TestQuxPlugin"})
        self.assertIn("test/plugins/TestQuxPlugin/plugin.cpp",
                      gitutil.git(path, "show", "--name-only", "--format=", "main"))
        message = gitutil.git(path, "log", "-1", "--format=%B", "main")
        self.assertIn("- Reorganized test plugins into separate CMake targets for improved clarity;", message)
        self.assertIn("- Skip building testQuxUnused, which upstream builds but never runs.", message)
        library = add.upstream_library(upstream.mirror_path(self.world.m), "v26.08", "pxr/base/qux")
        self.assertIn("#   built but never run upstream, leave out: testQuxUnused",
                      add._todo_block(self.world.m.repos["pxr-foo"], library, []))

    def test_add_names_camel_case_libraries_in_kebab_case(self):
        path, _ = add.add(self.world.m, "fooView")
        self.assertEqual(path.name, "pxr-foo-view")
        m = manifest.load(self.world.manifest_path)
        repo = m.repos["pxr-foo-view"]
        self.assertEqual((repo.lib, repo.upstream, repo.deps), ("fooView", "pxr/usd/fooView", ("arch", "foo", "boost")))
        self.assertEqual({f.check for f in verify.run_checks(path, m, repo)}, {"todo"})
        self.assertTrue((path / "src/pxr/fooView/view.h").is_file())
        self.assertTrue((path / "cmake/pxr-foo-view-config.cmake.in").is_file())
        conan = (path / "conanfile.py").read_text()
        self.assertIn('class PxrFooViewConan', conan)
        self.assertIn('name = "pxr-foo-view"', conan)
        self.assertIn('self.requires("pxr-foo/26.8", transitive_headers=True)', conan)
        self.assertIn('"share/cmake/pxr-foo-view"', conan)
        self.assertIn('name = "pxr-foo-view"', (path / "pyproject.toml").read_text())
        self.assertIn("project(pxr-foo-view", (path / "CMakeLists.txt").read_text())

    def test_manifest_entry_spells_out_acronym_libraries(self):
        add._append_manifest(self.world.m, "pxr-foo-ui", "fooUI", "pxr/usd/fooUI", "none", ["foo"])
        add._append_manifest(self.world.m, "pxr-foo-geom", "fooGeom", "pxr/usd/fooGeom", "none", ["foo"])
        text = self.world.manifest_path.read_text()
        self.assertIn('[repos.pxr-foo-ui]\nlib = "fooUI"\n', text)
        self.assertIn('[repos.pxr-foo-geom]\nupstream', text)
        self.assertEqual(manifest.load(self.world.manifest_path).repos["pxr-foo-ui"].lib, "fooUI")

    def test_add_starts_at_the_release_version_after_a_republish(self):
        pyproject = self.world.clone / "pyproject.toml"
        commit(self.world.clone, {"pyproject.toml": pyproject.read_text().replace('version = "26.8"', 'version = "26.8.1"')},
               "Republish.")
        path, _ = add.add(self.world.m, "qux")
        text = (path / "pyproject.toml").read_text()
        self.assertIn('version = "26.8"\n', text)
        self.assertNotIn("26.8.1", text)

    def test_schema_libraries_copy_a_schema_sibling(self):
        commit(init(self.world.workspace / "pxr-baz"), {"README.md": "baz\n"}, "Init.")
        self.world.manifest_path.write_text(self.world.manifest_path.read_text()
                                            + '\n[repos.pxr-baz]\nupstream = "pxr/base/baz"\npython = "optional"\n'
                                              'deps = ["arch", "foo", "boost"]\n')
        commit(self.world.clone, {"src/pxr/foo/generatedSchema.usda": "#usda 1.0\n"}, "Schema.")
        m = manifest.load(self.world.manifest_path)
        deps = {"arch", "foo", "boost"}
        self.assertEqual(add.nearest_sibling(m, deps, "optional").name, "pxr-baz")
        self.assertEqual(add.nearest_sibling(m, deps, "optional", schema=True).name, "pxr-foo")

    def test_missing_dependency_lists_order(self):
        with self.assertRaisesRegex(add.AddError, "in this order: nope"):
            add.add(self.world.m, "zed")
        self.assertFalse((self.world.workspace / "pxr-zed").exists())

    def test_refuses_existing(self):
        with self.assertRaisesRegex(add.AddError, "already in untwine.toml"):
            add.add(self.world.m, "foo")
        (self.world.workspace / "pxr-qux").mkdir()
        with self.assertRaisesRegex(add.AddError, "already exists"):
            add.add(self.world.m, "qux")

    def test_failure_cleans_up(self):
        before = self.world.manifest_path.read_text()
        with mock.patch("untwine_cli.add._configure", side_effect=add.AddError("boom")):
            with self.assertRaisesRegex(add.AddError, "boom"):
                add.add(self.world.m, "qux")
        self.assertFalse((self.world.workspace / "pxr-qux").exists())
        self.assertEqual(self.world.manifest_path.read_text(), before)

    def test_cli_add(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--manifest", str(self.world.manifest_path), "add", "qux"])
        self.assertEqual(code, 0)
        self.assertIn("pxr-qux", out.getvalue())
        self.assertIn("TODO(untwine)", out.getvalue())
