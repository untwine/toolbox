"""Throwaway OpenUSD upstream, pxr-foo repository, and origin for tests."""

from __future__ import annotations

import textwrap
from pathlib import Path

from tests.helpers import commit, init, sh_git
from untwine_cli import manifest, transform, upstream, verify

LICENSE = textwrap.dedent("""\
    //
    // Copyright 2026 Pixar
    //
    // Licensed under the terms set forth in the LICENSE.txt file.
    //
    """)
BAR_H = LICENSE + textwrap.dedent("""\
    #ifndef PXR_BASE_FOO_BAR_H
    #define PXR_BASE_FOO_BAR_H

    #include "pxr/pxr.h"
    #include "pxr/base/arch/api.h"

    PXR_NAMESPACE_OPEN_SCOPE

    int FooBar();

    PXR_NAMESPACE_CLOSE_SCOPE

    #endif
    """)
BAR_CPP = LICENSE + textwrap.dedent("""\

    #include "pxr/pxr.h"
    #include "pxr/base/foo/bar.h"

    PXR_NAMESPACE_OPEN_SCOPE

    int FooBar() { return 1; }

    PXR_NAMESPACE_CLOSE_SCOPE
    """)
OLD_H = LICENSE + '#include "pxr/pxr.h"\n'
MODULE_CPP = LICENSE + '\n#include "pxr/pxr.h"\n\nPXR_NAMESPACE_USING_DIRECTIVE\n'
TEST_PY = "#!/pxrpythonsubst\n#\n# Copyright 2026 Pixar\n\nfrom pxr import Foo\n"
CMAKE = textwrap.dedent("""\
    set(PXR_PREFIX pxr/base)
    set(PXR_PACKAGE foo)

    pxr_library(foo
        LIBRARIES
            arch
            TBB::tbb

        PUBLIC_CLASSES
            bar

        PUBLIC_HEADERS
            old.h

        PYMODULE_CPPFILES
            module.cpp
    )
    """)
ARCH_CMAKE = "pxr_library(arch\n    LIBRARIES\n        ${CMAKE_DL_LIBS}\n)\n"
QUX_CMAKE = textwrap.dedent("""\
    pxr_library(qux
        LIBRARIES
            arch
            foo
            TBB::tbb

        PUBLIC_CLASSES
            qux

        PYMODULE_CPPFILES
            module.cpp
            wrapQux.cpp

        PYMODULE_FILES
            __init__.py
            quxUtils.py
    )

    pxr_build_test_plugin(TestQuxPlugin
        INSTALL_PREFIX QuxPlugins
        LIBRARIES
            arch
            qux
        CPPFILES
            testenv/TestQuxPlugin.cpp
    )

    pxr_build_test_plugin(TestQuxMulti
        LIBRARIES
            qux
        CPPFILES
            testenv/TestQuxMulti_first.cpp
            testenv/TestQuxMulti_second.cpp
    )

    pxr_build_test(testQuxCpp
        LIBRARIES
            qux
        CPPFILES
            testenv/testQuxCpp.cpp
    )

    pxr_build_test(testQuxUnused
        LIBRARIES
            qux
        CPPFILES
            testenv/testQuxUnused.cpp
    )

    pxr_register_test(testQuxCpp
        COMMAND "${CMAKE_INSTALL_PREFIX}/tests/testQuxCpp"
    )
    """)
FOO_VIEW_CMAKE = textwrap.dedent("""\
    pxr_library(fooView
        LIBRARIES
            arch
            foo
            TBB::tbb

        PUBLIC_CLASSES
            view

        PYMODULE_CPPFILES
            module.cpp
            wrapView.cpp

        PYMODULE_FILES
            __init__.py
    )
    """)
QUX_PLUG_INFO = textwrap.dedent("""\
    {
        "Plugins": [
            {
                "Info": {},
                "LibraryPath": "@TEST_PLUG_INFO_LIBRARY_PATH@",
                "Name": "TestQuxPlugin",
                "ResourcePath": "@TEST_PLUG_INFO_RESOURCE_PATH@",
                "Root": "@TEST_PLUG_INFO_ROOT@"
            }
        ]
    }
    """)
QUX_H = LICENSE + textwrap.dedent("""\
    #ifndef PXR_BASE_QUX_QUX_H
    #define PXR_BASE_QUX_QUX_H

    #include "pxr/pxr.h"
    #include "pxr/base/foo/bar.h"

    PXR_NAMESPACE_OPEN_SCOPE

    int Qux();

    PXR_NAMESPACE_CLOSE_SCOPE

    #endif
    """)


def extra_libraries() -> dict[str, str]:
    qux = "pxr/base/qux/"
    view = "pxr/usd/fooView/"
    return {
        qux + "CMakeLists.txt": QUX_CMAKE, qux + "qux.h": QUX_H,
        qux + "qux.cpp": LICENSE + '\n#include "pxr/pxr.h"\n#include "pxr/base/qux/qux.h"\n',
        qux + "module.cpp": MODULE_CPP, qux + "wrapQux.cpp": LICENSE + '\n#include "pxr/base/qux/qux.h"\n',
        qux + "__init__.py": "from pxr import Tf\n",
        qux + "quxUtils.py": "def Helper():\n    pass\n",
        qux + "testenv/testQuxPlugin/data.txt": "data\n",
        qux + "testenv/testQux.py": TEST_PY,
        qux + "testenv/TestQuxPlugin.cpp": LICENSE + '\n#include "pxr/base/qux/qux.h"\n',
        qux + "testenv/TestQuxPlugin_plugInfo.json": QUX_PLUG_INFO,
        qux + "testenv/TestQuxMulti_first.cpp": LICENSE + '\n#include "pxr/base/qux/qux.h"\n',
        qux + "testenv/TestQuxMulti_second.cpp": LICENSE + '\n#include "pxr/base/qux/qux.h"\n',
        view + "CMakeLists.txt": FOO_VIEW_CMAKE,
        view + "view.h": LICENSE + '#include "pxr/pxr.h"\n#include "pxr/base/foo/bar.h"\n',
        view + "view.cpp": LICENSE + '\n#include "pxr/pxr.h"\n#include "pxr/usd/fooView/view.h"\n',
        view + "module.cpp": MODULE_CPP, view + "wrapView.cpp": LICENSE + '\n#include "pxr/usd/fooView/view.h"\n',
        view + "__init__.py": "from pxr import Tf\n",
        "pxr/base/zed/CMakeLists.txt": "pxr_library(zed\n    LIBRARIES\n        arch\n        nope\n)\n",
        "pxr/base/nope/CMakeLists.txt": "pxr_library(nope\n    LIBRARIES\n        arch\n)\n",
        "pxr/base/dup/CMakeLists.txt": "pxr_library(dup\n    LIBRARIES\n        arch\n)\n",
        "pxr/base/plugin/plug1n/CMakeLists.txt": "pxr_plugin(plug1n\n    LIBRARIES\n        arch\n)\n",
        "pxr/usd/dup/CMakeLists.txt": "pxr_library(dup\n    LIBRARIES\n        arch\n)\n",
    }


MANIFEST = textwrap.dedent("""\
    workspace = ".."
    upstream_url = "{url}"
    github_org = "untwine"
    release_reviewer = "reviewer"

    [release]
    openusd = "v26.08"
    tbb = "2023.1.0"

    [repos.pxr-arch]
    upstream = "pxr/base/arch"

    [repos.pxr-tf]
    upstream = "pxr/base/tf"
    deps = ["arch"]

    [repos.pxr-boost]
    kind = "special"
    upstream = "pxr/external/boost"
    python = "required"

    [repos.pxr-foo]
    upstream = "pxr/base/foo"
    python = "optional"
    deps = ["arch", "boost"]
    """)
RESTRUCTURE_MESSAGE = textwrap.dedent("""\
    Restructure the 'foo' library as a standalone package.

    - Isolate the 'foo' module from the OpenUSD repository;
    - Update include directives to use the new header prefix path;
    - Add identification and licensing information mandated by OpenUSD.
    """)
NOTICE = ("Copyright Pixar.\n\nThis repository is a modified, standalone redistribution of the 'foo'\n"
          "library from Pixar's OpenUSD, restructured for independent building and\n"
          "packaging. See the git history for details of the changes made.\n")
TYPE_HEADERS_H = LICENSE + "".join(f'#include "pxr/base/foo/type{i}.h"\n' for i in range(20))
PXR_H_IN = "#ifndef PXR_FOO_PXR_H\n#define PXR_FOO_PXR_H\n#include <pxr/arch/pxr.h>\n#endif\n"


def upstream_tree(scenarios: frozenset[str] = frozenset(), *, extra_libs: bool = False) -> dict[str, str]:
    foo = "pxr/base/foo/"
    files = {
        "pxr/base/arch/CMakeLists.txt": ARCH_CMAKE, foo + "CMakeLists.txt": CMAKE,
        foo + "bar.h": BAR_H, foo + "bar.cpp": BAR_CPP, foo + "old.h": OLD_H,
        foo + "module.cpp": MODULE_CPP, foo + "testenv/testFooBar.py": TEST_PY,
        foo + "typeHeaders.h": TYPE_HEADERS_H, foo + "tool.py": "print(1)\n",
        foo + "testenv/testFooBar.testenv/a.usda": "#usda 1.0\n",
        foo + "testenv/testFooBar.testenv/baseline/a.usda": "#usda 1.0\n",
    }
    if "upstream-edit" in scenarios:
        files[foo + "bar.cpp"] = files[foo + "bar.cpp"].replace("return 1", "return 2")
    if "include-conflict" in scenarios:
        files[foo + "bar.cpp"] = files[foo + "bar.cpp"].replace(
            '#include "pxr/base/foo/bar.h"\n', '#include "pxr/base/foo/bar.h"\n#include "pxr/base/arch/defines.h"\n')
    if "fix-conflict" in scenarios:
        files[foo + "bar.h"] = files[foo + "bar.h"].replace("int FooBar();", "int FooBar(int);")
    if "fix-upstreamed" in scenarios:
        files[foo + "bar.h"] = files[foo + "bar.h"].replace("int FooBar();", "int FooBar() noexcept;")
    if "new-file" in scenarios:
        files[foo + "baz.h"] = LICENSE + '#include "pxr/pxr.h"\n'
    if "new-test" in scenarios:
        files[foo + "testenv/testFooNew.py"] = TEST_PY
    if "new-data" in scenarios:
        files[foo + "testenv/testFooBar.testenv/b.usda"] = "#usda 1.0\n"
    if "headers-edit" in scenarios:
        files[foo + "typeHeaders.h"] += '#include "pxr/base/foo/type20.h"\n'
    if "tool-edit" in scenarios:
        files[foo + "tool.py"] = "print(2)\n"
    if "dep-change" in scenarios:
        files[foo + "CMakeLists.txt"] = CMAKE.replace("        arch\n", "        arch\n        tf\n")
    if "delete" in scenarios:
        del files[foo + "old.h"]
    if extra_libs:
        files.update(extra_libraries())
    return files


def config_files(tag: str) -> dict[str, str]:
    cmake_version, short = manifest.version_forms(tag)
    return {
        "CMakeLists.txt": textwrap.dedent(f"""\
            cmake_minimum_required(VERSION 3.23...4.2)
            project(pxr-foo
                VERSION {cmake_version}
                LANGUAGES C CXX
            )

            if (NOT MSVC)
                add_compile_options(-ffp-contract=off)
            endif()

            find_package(pxr-arch {cmake_version} EXACT REQUIRED)
            add_subdirectory(src)
            """),
        "src/CMakeLists.txt": textwrap.dedent("""\
            add_library(foo pxr/foo/bar.cpp)
            target_compile_features(foo PUBLIC cxx_std_17)
            install(TARGETS foo
                RUNTIME DESTINATION ${CMAKE_INSTALL_LIBDIR}
                LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR}
                ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR}
            )
            """),
        "cmake/pxr-foo-config.cmake.in": f"find_dependency(pxr-arch {cmake_version} EXACT REQUIRED)\n",
        "conanfile.py": textwrap.dedent(f'''\
            from conan import ConanFile


            class PxrFooConan(ConanFile):
                name = "pxr-foo"
                description = "Foo library used in OpenUSD"
                version = "{short}"
                options = {{"shared": [True, False], "python_version": ["ANY", None]}}
                default_options = {{"shared": True, "python_version": None}}

                def configure(self):
                    if self.options.python_version:
                        self.options["pxr-boost"].python_version = self.options.python_version

                def requirements(self):
                    self.requires("pxr-arch/{short}", transitive_headers=True)
                    if self.options.python_version:
                        self.requires("pxr-boost/{short}")

                def package_info(self):
                    self.cpp_info.set_property("cmake_find_mode", "none")
                    self.cpp_info.builddirs = ["share/cmake/pxr-foo"]
                    self.cpp_info.set_property("system_package_version", "{cmake_version}")
            '''),
        "pyproject.toml": textwrap.dedent(f"""\
            [project]
            name = "pxr-foo"
            version = "{short}"
            requires-python = ">=3.9"
            license = "LicenseRef-TOST-1.0"
            maintainers = [{{ name = "Untwine" }}]
            dependencies = [
                "pxr-arch=={short}.*",
                "pxr-boost=={short}.*",
                "pxr-tbb==2023.1.0.*",
            ]

            [project.urls]
            Repository = "https://github.com/untwine/pxr-foo"
            Issues = "https://github.com/untwine/pxr-foo/issues"
            Changelog = "https://github.com/untwine/pxr-foo/releases"
            """),
        ".gitignore": "CMakeUserPresets.json\n/build/\n__pycache__/\n",
        "AGENTS.md": verify.AGENTS_MD,
        ".github/workflows/linux.yml": textwrap.dedent("""\
            on:
              push:
                branches: [ dev, main ]
              workflow_dispatch:
            jobs:
              test:
                runs-on: ubuntu-latest
                strategy:
                  matrix:
                    os: [ linux-intel ]
                env:
                  CONAN_REMOTE_URL: https://conan.cloudsmith.io/untwine/conan/
                steps:
                  - uses: actions/checkout@v7
                  - run: conan profile detect && echo '-march=x86-64' >> profile
            """),
        "README.md": f"Built from OpenUSD [{tag}](https://github.com/PixarAnimationStudios/OpenUSD/releases/tag/{tag}).\n",
    }


class FakeWorld:
    """OpenUSD with tags v26.08 and v26.11, and pxr-foo built at v26.08 with an origin."""

    def __init__(self, tmp: Path, scenarios=(), *, with_fix: bool = True, extra_libs: bool = False):
        self.tmp = tmp
        self.upstream = init(tmp / "OpenUSD")
        commit(self.upstream, upstream_tree(extra_libs=extra_libs), "Release 26.08")
        sh_git(self.upstream, "tag", "v26.08")
        commit(self.upstream, upstream_tree(frozenset(scenarios), extra_libs=extra_libs), "Release 26.11", replace=True)
        sh_git(self.upstream, "tag", "v26.11")
        self.workspace = tmp / "ws"
        toolbox = self.workspace / "toolbox"
        toolbox.mkdir(parents=True)
        self.manifest_path = toolbox / "untwine.toml"
        self.manifest_path.write_text(MANIFEST.format(url=self.upstream))
        self.m = manifest.load(self.manifest_path)
        self.origin = init(tmp / "remotes" / "pxr-foo.git", bare=True)
        self.clone = self.workspace / "pxr-foo"
        self._build(with_fix, frozenset(scenarios))

    def _build(self, with_fix: bool, scenarios: frozenset[str]) -> None:
        clone = init(self.clone)
        mirror = upstream.ensure_mirror(self.m)
        scratch = upstream.filter_subtree(mirror, "v26.08", "pxr/base/foo", self.m.state_dir / "tmp")
        upstream.import_filtered(clone, scratch, "refs/heads/open-usd")
        sh_git(clone, "checkout", "-q", "-B", "main", "open-usd")
        sh_git(clone, "rm", "-q", "tool.py")
        for path in sh_git(clone, "ls-files").splitlines():
            target, _ = transform.rule_target(transform.DEFAULT_RULES, "foo", path)
            data = (clone / path).read_bytes()
            (clone / target).parent.mkdir(parents=True, exist_ok=True)
            sh_git(clone, "mv", path, target)
            (clone / target).write_bytes(transform.transform_bytes(data, "foo"))
        commit(clone, {"NOTICE.txt": NOTICE, "src/pxr/foo/pxr.h.in": PXR_H_IN}, RESTRUCTURE_MESSAGE)
        if "new-data" in scenarios:
            (clone / "test/data").mkdir(parents=True)
            sh_git(clone, "mv", "test/testFooBar.testenv", "test/data/testFooBar")
        commit(clone, config_files("v26.08"), "Add minimal release configuration.")
        if with_fix:
            bar = clone / "src/pxr/foo/bar.h"
            bar.write_text(bar.read_text().replace("int FooBar();", "int FooBar() noexcept;"))
            commit(clone, {}, "bar: mark FooBar noexcept.")
        sh_git(clone, "remote", "add", "origin", str(self.origin))
        sh_git(clone, "push", "-q", "origin", "main", "open-usd")
        sh_git(clone, "fetch", "-q", "origin")
        sh_git(clone, "branch", "-q", "--set-upstream-to=origin/main", "main")
