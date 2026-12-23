# Build and packaging conventions

This document covers the stable CMake, Conan, remote-hosting, and CI conventions shared
by the standalone `pxr-*` packages.

Declare direct dependencies only. Keep their declarations consistent across
CMake, installed config, Conan, Python metadata, and `pxr.h.in`.

## CMake

* Express the language floor on the target:

  ```cmake
  target_compile_features(<target> PUBLIC cxx_std_17)
  ```

* Do not rely on a guarded global `CMAKE_CXX_STANDARD`. Conan toolchains may
  define it before the project is evaluated.

* Use `find_package(... EXACT REQUIRED)` for direct sibling libraries in both
  the build and installed package config.

* Match upstream's floating-point code generation, so results agree with
  Pixar's builds to the last bit:
  * Build with `-ffp-contract=off` with every compiler but MSVC. Upstream's
    `cmake/defaults/clangdefaults.cmake` only does so for clang: Apple's
    clang otherwise fuses multiply-adds, and pxr-gf's bounding boxes drift
    by an ulp (testUsdGeomPointInstancer). GCC fuses them too on aarch64,
    where usdSkel's baked skinning drifts from upstream's baselines
    (testUsdSkelBakeSkinning), likely in Pixar's own Linux arm builds too.
  * The Conan workflows pin `-march=x86-64` on `linux-intel`: the runner's
    GCC defaults to AVX2 and FMA, which upstream's default build never uses.
    The PyPI wheels build in manylinux containers, which already default to
    plain x86-64.

* Install `RUNTIME`, `LIBRARY`, and `ARCHIVE` all to `${CMAKE_INSTALL_LIBDIR}`,
  on every platform including Windows. This matches upstream OpenUSD's own
  `pxr_library()` macro (`cmake/macros/Private.cmake`'s `libInstallPrefix`,
  which resolves to the literal `lib` unconditionally); OpenUSD does not
  split a Windows DLL into a separate `bin/`. Do not introduce that split
  here either: nothing in this build — resource-file installs (`plugInfo.json`
  and friends), RPATH computation, wheel packaging — expects one, and adding
  it desyncs any file that must be co-located with the library (a
  `plugInfo.json` install rule left pointing at `CMAKE_INSTALL_LIBDIR` while
  the target itself moves to `CMAKE_INSTALL_BINDIR`, for example) on Windows
  specifically, since `CMAKE_INSTALL_LIBDIR` and the actual DLL location then
  silently diverge.

* Wheel builds that collect DLLs under a package `.libs` directory set
  `CMAKE_INSTALL_LIBDIR` to that destination; there is no separate
  `CMAKE_INSTALL_BINDIR` to set.

## RPATH for any target with a cross-package dependency

Any installed target — a Python extension module (`pyTf`, `pyGf`, ...) **or**
the plain C++ library it wraps (`tf`, `gf`, ...) — that links, even
transitively, against a *different* `pxr-*` Conan package needs its own
`INSTALL_RPATH` handling. Each Conan package installs into its own separate
cache folder, so nothing puts a dependency's shared library on the dynamic
loader's default search path. A target whose dependencies are all system
libraries or frameworks (no other `pxr-*` package — this is why `arch` and
`boost-python` don't need it) is exempt.

This entire section is Unix-only (`RPATH`/`RUNPATH` on Linux, `LC_RPATH` on
macOS). Windows has no equivalent per-binary embedded search path mechanism
at all — dependent-DLL resolution goes through the process's `PATH` and a
handful of OS-defined directories, full stop. None of `INSTALL_RPATH`/
`INSTALL_RPATH_USE_LINK_PATH` do anything there; guard every use `if(NOT
WIN32)`. See "Windows has no rpath equivalent at all" in
`python-bindings.md` for what Windows needs instead, and validate any Unix
rpath fix on all three platforms in CI before assuming it also covers
Windows — it structurally cannot.

Apply this to *every* affected target, including intermediate C++ libraries,
even though only the Python extension module is ever imported directly. A
plain library used only as a link-time dependency can still need its own
correct rpath: on Linux, `DT_RUNPATH` set on an object is used only to
resolve *that object's own* `DT_NEEDED` entries — it is not inherited by
objects loaded transitively through it. If `_tf.so`'s `NEEDED` list has
`libPxrTf.so` before `libtbb.so.12` (matching CMake's own link order: `tf`
linked before the TBB dependency it pulls in transitively), the loader can
recurse into resolving `libPxrTf.so`'s *own* need for `libtbb.so.12` using
`libPxrTf.so`'s *own* (possibly empty) `RUNPATH` before it ever reaches
`_tf.so`'s later, correctly-rpathed entry for the same library — and fail
right there, even though `_tf.so` itself has the correct rpath. This was
tried, reverted based on macOS-only testing (which didn't reproduce the
failure — dyld's resolution order or already-loaded-image deduplication
apparently avoids hitting it there), and had to be reapplied after real
Linux CI failed with exactly this `ImportError: libtbb.so.12: cannot open
shared object file`. Do not trust a fix in this area from macOS testing
alone; validate on Linux CI before considering it settled.

The default CMake behavior only auto-embeds full absolute-path RPATH entries
for **build-tree** binaries (`CMAKE_SKIP_BUILD_RPATH` off by default). Once a
target is *installed* — which is exactly what `cmake.install()` does during
`conan create`/`package()` — `INSTALL_RPATH` governs instead, and it is empty
by default. A packaged extension module can therefore carry correct `@rpath`
dependency entries (the linker did its job) while shipping with nowhere to
resolve them, silently relying on whatever `DYLD_LIBRARY_PATH`/
`LD_LIBRARY_PATH` a consumer happens to supply. This is easy to miss because
build-tree tests (ctest run before `cmake --install`) never exercise it.

Fix pattern for a Python extension module (nested under
`lib/python*/site-packages/pxr/<Lib>/`, needs a path back to its sibling C++
library):

```cmake
if(NOT WIN32)
    set(_rpath_prefix "$ORIGIN")
    if(APPLE)
        set(_rpath_prefix "@loader_path")
    endif()

    if(SKBUILD)
        set(_tgt_rpath "${_rpath_prefix}/../.libs")
    else()
        file(RELATIVE_PATH _tgt_libdir_rel
            "${CMAKE_INSTALL_PREFIX}/${CMAKE_INSTALL_PYTHON_LIBDIR}/pxr/<Lib>"
            "${CMAKE_INSTALL_PREFIX}/${CMAKE_INSTALL_LIBDIR}"
        )
        set(_tgt_rpath "${_rpath_prefix}/${_tgt_libdir_rel}")
    endif()

    set_target_properties(<pyLib> PROPERTIES
        INSTALL_RPATH "${_tgt_rpath}"
        INSTALL_RPATH_USE_LINK_PATH TRUE
    )
endif()
```

`INSTALL_RPATH_USE_LINK_PATH` alone correctly adds absolute paths for
*external* (imported, out-of-project) dependencies — the other Conan
packages — but does not add a path back to the *same-project* C++ library
(e.g. `tf`) installed to a different relative location (`lib/` vs. the
extension module's `lib/python*/site-packages/pxr/<Lib>/`). Compute that
explicitly via `file(RELATIVE_PATH ...)` rather than hardcoding `../..`, so
it survives layout changes.

For the plain C++ library target itself (`tf`, `gf`), keep
`INSTALL_RPATH_USE_LINK_PATH` out of wheels and give wheel builds a
loader-relative rpath instead, since every library sits in the same
`pxr/.libs` directory:

```cmake
if(SKBUILD AND APPLE)
    set_target_properties(<lib> PROPERTIES INSTALL_RPATH "@loader_path")
elseif(SKBUILD AND NOT WIN32)
    set_target_properties(<lib> PROPERTIES INSTALL_RPATH "$ORIGIN")
elseif(NOT WIN32)
    set_target_properties(<lib> PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE)
endif()
```

`INSTALL_RPATH_USE_LINK_PATH` computes its paths from the *build-time* link
line, which in a wheel build points at a `-dev` build-only package's
temporary location, so it would bake build-machine paths into a public
artifact.

The loader-relative rpath is needed because the Python module is not the
only way a library gets loaded. Imported through Python, the module's own
rpath resolves the whole chain. But Plug opens plugin libraries directly
(`from pxr import Sdr; Sdr.Registry()` opens usdShade's and usdShaders'
libraries; validation opens every validator library), from `libPxrPlug`,
which has no rpath. A library without one then fails with `Library not
loaded: @rpath/libPxrUsdGeom.dylib` unless an earlier import happened to load
its dependencies.

Fixing a Python extension module's (or a plain library's) own rpath does
**not** make an arbitrary downstream C++ consumer of the underlying library
work automatically — a project linking against `pxr::tf` gets
`libPxrArch.dylib` flattened onto *its own* link line too, and needs
`INSTALL_RPATH_USE_LINK_PATH` on *its own* target to resolve it.

Verify claims like this with `otool -L`/`otool -l` (`ldd`/`readelf -d` on
Linux) on the actual built artifact, not by reasoning about CMake in the
abstract — the per-binary, non-chaining resolution behavior here is easy to
get wrong by assumption.

## Conan

`.gitignore` needs a `CMakeUserPresets.json` entry — `conan install`/`conan
build` generate it in the source directory, and it must not be committed.

`requires()` lists direct dependencies only, each pxr-* and `onetbb` one with
`transitive_headers=True`: public headers include their dependencies' headers,
as upstream links every library `PUBLIC`. Without it, Conan hides a
dependency's dependencies from consumers, so a project requiring only `pxr-usd`
cannot find `pxr-pegtl`, which `pxr-sdf`'s CMake config needs, nor compile
against TBB headers.

`pxr-boost` is the exception: only Python modules use it, and they require it
themselves. Passing it on would put it in the package ID of libraries without
a Python option, such as js, so Python consumers would find no matching binary.

`onetbb` also takes `transitive_libs=True`: templates in public headers (such
as tf's `TfStacked`) call into `libtbb`, so consumers must link it. With both,
a library requires `onetbb` only when upstream lists `TBB::tbb`.

A recipe whose library ships a `plugInfo.json` adds its resources to the
consumer's plugin path in `package_info()`:

```python
self.runenv_info.append_path("PXR_PLUGINPATH_NAME", os.path.join(self.package_folder, "lib", "usd", "<lib>", "resources"))
```

Plug searches `usd/*/resources/` next to `libPxrPlug`, which covers every
library installed into one prefix (and the wheels' shared `pluginfo/`), but
each Conan package lives in its own folder.

When a recipe exposes a `python_version` option, `configure()` must forward it
to every direct dependency that itself exposes a `python_version` option — not
just whichever subset happened to need it in whatever sibling recipe was used
as a starting template. Check each direct dependency's own `conanfile.py`
`options` dict rather than assuming; a dependency with no Python bindings (for
example `pxr-arch`) has no `python_version` option and needs no propagation
line. Copying a template's `configure()` verbatim silently drops the forward
for any direct dependency the template repo didn't itself depend on — e.g.
adapting `pxr-trace`'s `conanfile.py` (whose own deps are `pxr-tf`/`pxr-js`/
`pxr-boost`) for a repo that depends on `pxr-trace` itself requires *adding* a
`self.options["pxr-trace"].python_version = ...` line that the template never
had.

The Conan package version may use `26.8` while CMake reports `0.26.8`.
Set `system_package_version` in `package_info()` so generated package metadata
satisfies exact CMake version checks.

Every `pxr-*` recipe should:

```python
self.cpp_info.set_property("cmake_find_mode", "none")
```

and expose the installed CMake config directory through `builddirs`, typically:

```text
share/cmake/pxr-<lib>
```

This intentionally makes CMake use the library's authored installed
`pxr-<lib>-config.cmake` instead of a Conan-synthesized package config.

Still define `cmake_target_name` correctly in `package_info()`.

Conan uses that property while synthesizing dependency relationships for
consumers even when `cmake_find_mode` prevents it from generating this
package's own find files. If the property is omitted, Conan may guess a target
name that does not match the target exported by the real CMake config.

This matters especially for libraries exporting more than one target, such as
a C++ target plus a Python binding target.

## Why use the real installed CMake config

`CMakeDeps` builds a synthetic dependency description from the information in
`package_info()`. It does not inspect the package's real `install(EXPORT ...)`
output.

The synthetic description can therefore:

* omit exported targets
* guess incorrect target names
* hide failures until a downstream package consumes the dependency transitively

The authored config already contains the targets and names produced by the
library's own build, so it remains the canonical CMake package description.

## Python sdist contents follow `.gitignore`

`scikit-build-core`'s default sdist mode reads `.gitignore` (and
`.git/info/exclude`) to decide what to include, the same as most Python build
backends. This is invisible for source that was authored in place and
committed, but it silently drops any file that happens to match a pattern
there even when the file is genuinely present on disk at build time.

This matters most for a repository (`pxr-tbb`) that vendors third-party
source into the working tree at CI time (`.github/actions/oneTBB` clones
oneTBB and copies its contents in) rather than committing it. The generic
Python `.gitignore` template's unanchored `env/` pattern, meant to ignore a
local development virtualenv, also matched oneTBB's own
`integration/{linux,mac,windows}/env/` directories anywhere in the tree,
silently excluding them from the published sdist. This built and passed
everywhere until a platform's build actually needed the missing file.

When a repository's `.gitignore` uses the generic Python template
unmodified, anchor every build and environment directory entry to the repo
root (`/env/`, `/build/`, `/dist/`, `/lib/`, ..., not `env/`) so it cannot match
a nested directory it was never meant to ignore. Leave patterns that are meant
to match anywhere unanchored (`__pycache__/`, `*.egg-info/`, `.pytest_cache/`).
Verify with the actual file selection a build backend uses, not by reasoning
about `.gitignore` patterns in the abstract:

```python
from pathlib import Path
from scikit_build_core.build._file_processor import each_unignored_file
files = list(each_unignored_file(Path("."), mode="default"))
```

## Package remote

Every workflow that resolves Untwine packages must configure the public
`untwine` Conan read remote on Cloudsmith
(`https://conan.cloudsmith.io/untwine/conan/`), hosted under Cloudsmith's
[open-source hosting policy](https://docs.cloudsmith.com/resources/open-source-hosting-policy).
Keep the URL identical across all workflows.

Authenticate only for operations that require it, especially release uploads.
Never embed credentials in the repository.

Publishing the same package version again creates another Conan recipe or
package revision on the remote. Verify the uploaded revision rather than assuming a rerun
replaced the previous artifact.

## CI

The current convention, as of the latest coordinated release:

* `linux.yml`, `macos.yml`, `windows.yml` (per-platform test workflows) and
  `pypi.yml` (wheel/sdist build and publish) trigger on `push` to
  `[ dev, main ]` plus `workflow_dispatch`. `conan.yml` (package build and
  publish) triggers on `workflow_dispatch` only. None of them carry a
  `schedule:` trigger; push and manual dispatch are the only triggers. A
  workflow file existing does not by itself publish anything — `pypi.yml`
  and `conan.yml` only act when manually dispatched.
* `conan.yml` creates with `--build='missing:!pxr-*' --build='<package>/*'`.
  Plain `--build=missing` downloads the published binary when the recipe is
  unchanged, so re-releasing uploads nothing. It also builds a missing pxr-*
  dependency in a build folder, whose path then gets baked into the release's
  Linux binaries, where consumers never have it. The upload step prints a
  warning when Conan skips packages already on the remote.
* Matrix keys for the per-platform test workflows: `linux-intel` /
  `linux-arm` on runners `ubuntu-latest` / `ubuntu-24.04-arm`; `macos-intel`
  / `macos-arm` on `macos-15-intel` / `macos-latest`. Windows is a single
  `windows-latest` job with no matrix. `pypi.yml`'s wheel matrix adds
  `windows` (`windows-latest`) to that same set, plus `archs: auto64` by
  default and `archs: auto64,universal2` on `macos-arm`.
* Every job starts with `actions/checkout@v7`. Use `actions/setup-python@v7`
  for a Python setup step and `pypa/gh-action-pypi-publish@release/v1` for
  the PyPI publish step; keep other action major versions current with
  whatever the newest already-validated workflow in the coordinated release
  uses, since these move independently of any single repository's release.
* Add `actions/setup-python` to a test-workflow job only when that job
  actually needs Python at run time — building optional Python bindings, or
  running a Python-driven test wrapper/comparison script — never by default.
  A repository with neither has no Python step in its test workflows.
* Resolve dependencies through Conan, not a custom composite action:

  ```yaml
  - name: Set up Conan
    shell: bash
    run: |
      pip install conan
      conan profile detect
  ```

  Add a remote and the matching job-level `env`:

  ```yaml
  env:
    CONAN_REMOTE_NAME: untwine
    CONAN_REMOTE_URL: https://conan.cloudsmith.io/untwine/conan/
  ```

  ```yaml
      conan remote add "$CONAN_REMOTE_NAME" "$CONAN_REMOTE_URL" --force
  ```

  only when the package has at least one direct `pxr-*` dependency that must
  be resolved from the shared Cloudsmith remote. A leaf package with none needs
  neither the remote-add step nor the env block.
* Build with `conan build .`, not a hand-rolled configure/build pair:

  ```yaml
  - name: Build
    shell: bash
    run: >
      conan build .
      -o build_tests=True
      --options=*:shared=True
      -c tools.cmake.cmaketoolchain:generator=Ninja
      --build=missing
  ```

  Linux and macOS install Ninja first (`apt install -y ninja-build` /
  `brew install ninja`) and use that generator. Windows skips the Ninja
  install and uses `-c tools.cmake.cmaketoolchain:generator="Visual Studio 18
  2026"` instead, and adds `-o precompiled_headers=True`. Pass any other
  package-specific Conan option (a Python-version option, for example) as a
  further `-o` the same way. Test with
  `ctest --preset conan-release -VV --timeout 3600` (`-j4` too, once the
  package builds more than a couple of test binaries), not a manually
  invoked `ctest` from a hand-created build directory.
* Do not add a Windows Defender exclusion step. It reads like a plausible
  fix for a Windows CI stall and has been added speculatively more than
  once, but it has never actually been confirmed to fix a real hang across
  this codebase — the real cause, every time it's been run down, was
  something else entirely (see "Diagnosing Windows test hangs" in
  `windows-debugging.md`). Remove it if you find it already present in a
  repository rather than treating it as established convention.

* Delete any leftover custom composite action (a hand-rolled dependency
  builder, for example) once Conan replaces what it did. The one exception
  is a repository that vendors third-party source into the working tree at
  CI time instead of committing it — that still needs its own action.

Verify rather than blindly copy, since this list can drift out of date
between coordinated releases:

* manual dispatch is available where expected
* action major versions match current canonical repositories
* matrix keys and `include` keys use identical casing
* current GitHub runner labels are used
* current Visual Studio generators are used
* release and test workflows select the same Python version for the same binary
* every workflow configures every external package remote it consumes

Do not treat copied workflow YAML as correct merely because it parses.

## `pytest-cmake` is for discovering a Python-bound module's own tests

`find_package(Pytest)` plus a `pytest_discover_tests(...)` call in
`test/CMakeLists.txt` exists specifically to run a library's *Python-bound
extension module's* tests (`testPyGf`, for example) through `pytest`, wired
in only inside the `if(BUILD_PYTHON_BINDINGS)` branch of the target's own
`test/CMakeLists.txt`.

It is not a general-purpose CMake test runner. A repository with no Python
bindings module has nothing for `pytest_discover_tests` to discover, and
adding `find_package(Pytest)` (and the CI's `pip install ... pytest-cmake`)
for it would be dead infrastructure. Do not add it merely because a sibling
repository has it; add it only alongside that repository's own Python-bound
module and its own `pytest_discover_tests` call.

Without `TEST_PATHS`, `pytest_discover_tests` only finds files named
`test_*.py`, so those repositories rename the upstream tests they run
(`testTsBugs.py` becomes `test_TsBugs.py`). A file that keeps its upstream
name is silently never run: no error, just a test missing from `ctest`.
`pxr-ts` lost `testTsSplineBreakdown.py` this way. Listing the files under
`TEST_PATHS` instead, as `pxr-sdf` does, keeps the upstream names.

A repository whose plain C++ tests need baseline/diff comparison (not a
Python-bound module) uses a small Python test-wrapper script invoked
directly from `add_test(...)`, independent of `pytest-cmake`. Porting that
pattern to `pytest_discover_tests` instead is unproven in this ecosystem —
treat it as a new pattern to validate, not an established convention to copy.

## Test harness

### Windows `PATH` for tests must include `onetbb`

If `test/CMakeLists.txt` has a `WIN32`-only `add_test()` override computing a
test's `PATH` from `$<TARGET_RUNTIME_DLL_DIRS:...>`, that list must also
include `onetbb`'s directories explicitly (`"${onetbb_LIB_DIRS_RELEASE}"`,
`"${onetbb_BIN_DIRS_RELEASE}"`) whenever the target links `pxr::tf` or anything
else pulling in `onetbb` transitively.

`TARGET_RUNTIME_DLL_DIRS` does not include a Conan-imported transitive
dependency's directory, so `PxrTf.dll`'s dependency on `tbb12.dll` fails to
resolve. On a headless runner that hangs for the full `ctest --timeout`
(see [`windows-debugging.md`](windows-debugging.md)), and only some tests are
affected, which makes it easy to misdiagnose (a Defender scan, stdin handling,
and parser code were all tried and ruled out once).

Keep the macro and extend the `PATH` it computes. Do not delete it in favor of
the Conan-generated preset environment: that worked in a manual reproduction
but not in the real automated `ctest --preset conan-release` run.

### Test plugins live in `test/plugins/<Name>/`

Each upstream `pxr_build_test_plugin(<Name> ...)` (named
`pxr_build_test_shared_lib` before OpenUSD v26.11) becomes its own CMake
target in `test/plugins/<Name>/`, added from `test/plugins/CMakeLists.txt`
(`add_subdirectory(<Name>)`, sorted) and pulled in by `add_subdirectory(plugins)`
in `test/CMakeLists.txt`:

* `plugin.cpp` (the upstream `testenv/<Name>.cpp` or `<Name>_plugin.cpp`);
  a plugin built from several files keeps their upstream names without the
  `<Name>_` prefix (`TestSdrRegistry_discoveryPlugin.cpp` becomes
  `discoveryPlugin.cpp`)
* `plugInfo.json` (the upstream `testenv/<Name>_plugInfo.json`), with
  `"LibraryPath": "$<TARGET_FILE:<Name>>"` and no `Root`/`ResourcePath`
* `CMakeLists.txt`:

```cmake
add_library(<Name> SHARED plugin.cpp)
target_link_libraries(<Name> PUBLIC <lib> pxr::<dep> ...)
file(
    GENERATE
    OUTPUT "$<TARGET_FILE_DIR:<Name>>/plugInfo_$<CONFIG>.json"
    INPUT plugInfo.json
)
```

Tests reach a plugin through `PXR_PLUGINPATH_NAME` (or a test-specific
variable) set to `$<TARGET_FILE_DIR:<Name>>/plugInfo_$<CONFIG>.json`, scoped to
the tests that load it. Do not reproduce upstream's installed
`<Lib>Plugins/lib/<Name>/Resources/` tree or `@TEST_PLUG_INFO_*@` placeholders.
A test that registers its plugin itself (to control when it loads, for example
after `ArSetPreferredResolver`) reads that path from a test-specific variable
instead of building a `<Lib>Plugins` path next to itself:

```python
plugins = Plug.Registry().RegisterPlugins(os.environ.get("USD_EXTERNAL_ASSETS_PLUGIN"))
```

```cpp
const std::string pluginPath = TfGetenv("USD_RESOLVER_CHANGED_PLUGIN");
PlugRegistry::GetInstance().RegisterPlugins(pluginPath);
```

A header shared by a plugin and a test moves next to the plugin as `plugin.h`,
exposed with `target_include_directories(<Name> PUBLIC
$<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}>)`.

`untwine add` generates this layout in `Add minimal release configuration.`,
and `untwine verify` reports any leftover placeholder or `<Lib>Plugins` path
(`test-plugin`).

### Each C++ test is one block

Keep a test executable and the `add_test` that runs it together, so each test
reads in one place:

```cmake
add_executable(testUsdInstancingCpp testUsdInstancingCpp.cpp)
target_link_libraries(testUsdInstancingCpp PUBLIC usd pxr::sdf pxr::tf)
add_test(NAME testUsdInstancingCpp
    COMMAND ${testWrapper}
        "$<TARGET_FILE:testUsdInstancingCpp>"
        --testenv-dir=testUsdInstancingCpp.testenv
)
```

This needs the shared setup (`_plugins`, `_pythonPath`, `testWrapper`) before
the first test. A condition upstream puts on a test's registration (such as
`if (BUILD_SHARED_LIBS)`) wraps the whole block, executable included.

Leave out any test that upstream builds with `pxr_build_test` but never runs
with `pxr_register_test`, and keep its source. `untwine add` lists these in the
`test/CMakeLists.txt` review marker and adds a `Skip building <test>, which
upstream builds but never runs` bullet to the config commit; `untwine verify`
reports an executable that is built but never run (`test-unused`).

An executable kept on purpose without a test, because building it is the
check, says so on the line just above it, which also silences `test-unused`:

```cmake
# Build-only: <why building it is enough>
add_executable(testArchPRead testArchPRead.cpp)
```

## Release safeguards

Every repository shares two files with the toolbox, which `verify` keeps
identical to `untwine_cli/shared/` and `add` writes into new repositories:

* `test/testWheel.py` smoke-tests each wheel before upload, through
  cibuildwheel's `CIBW_TEST_COMMAND`, in a fresh environment holding the
  wheel and its dependencies from PyPI. For a runtime wheel it opens each
  library in `pxr/.libs` directly (Unix), loads its Plug plugin, imports
  its module and checks every class of `generatedSchema.usda` against the
  schema registry, each in its own interpreter so no earlier import hides
  a failure. For a `-dev` wheel it builds a small CMake consumer that
  finds the package, includes its `pxr.h` and links its target. A failure
  fails the build job, so nothing is uploaded. On Linux, `$ORIGIN` only
  covers a library's direct dependencies, so release level by level: a
  level's check fails until the levels below it carry the fix on PyPI.
* Every published commit carries the annotated tag `v<PyPI version>`,
  created by `promote` or `untwine tag` before anything is published. The
  release workflows' first job fails unless that tag names the commit being
  built, on TestPyPI, PyPI and Conan alike. `untwine announce` then creates
  the tag's GitHub Release, listing what PyPI and Cloudsmith hold for it,
  with the OpenUSD tag and the commits on top of `open-usd`. No workflow
  writes to a repository.

Both `pyproject` files also declare `license = "LicenseRef-TOST-1.0"`
(pxr-tbb keeps oneTBB's `Apache-2.0`), `requires-python = ">=3.9"`, the
`Untwine` maintainer, and `Issues` and `Changelog` URLs, which `verify`
checks.

## Republishing a broken release

Decide by whether *this specific fix* must go out now because the published
version is broken for some consumer, not by whether the package was ever
published. A dormant or preventive fix still belongs in its owning commit.

When the published version is actually broken:

1. TestPyPI and PyPI never accept the same version twice, so a re-release
   of different source to either needs a new version. Bump the patch
   segment: `26.11.1` -> `26.11.2`, `26.11` -> `26.11.1`. pxr-tbb, versioned
   after oneTBB, appends a trailing segment instead: `2023.1.0` ->
   `2023.1.0.1`. A Conan-only fix of a version not yet on either index keeps
   its version: Cloudsmith adds a recipe revision. Bump `pyproject-dev.toml`
   too when the fix touches compiled code: the `-dev` wheel bundles its own
   copy of the library, so it ships the bug as well. Release both wheels to
   TestPyPI and PyPI.
2. Check every sibling for a pin on the fixed package. A wildcard on the
   changed segment (`pxr-tbb-dev==2023.1.0.*`) already accepts the bump; an
   exact pin must be updated alongside the fix.
3. Fold the fix and the version bump into their owning commit, as for any
   other change: a configuration fix and the bump both go into
   `Add minimal release configuration.`. A republish never gets a commit of
   its own; push the rewritten branch with `--force-with-lease`.
4. Tag the pushed tip with `untwine tag <repo>` before publishing: the
   release workflows refuse a commit that `v<version>` does not name. The
   tag follows a rewritten tip until the version is on TestPyPI or PyPI, or
   its GitHub Release is announced; after that, bump the version instead.
   `promote` tags each promoted tip itself.
5. Once every publication is done, announce it with `untwine announce
   <repo>`: it lists what PyPI and Cloudsmith hold for the tagged commit,
   then creates its GitHub Release. Announcing again after a late
   publication updates the list without notifying watchers again.
6. The next sync drops the patch bump: package versions return to the
   OpenUSD release (`26.8.1` -> `26.11`). Upstream hotfix tags (`v26.11.1`)
   never reach package versions, since CMake keeps reporting `0.26.11`; only
   the README cites the full tag.

Do not push, and do not dispatch a release workflow, without explicit
confirmation.
