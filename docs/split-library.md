# Add a library

1. `./untwine add <lib>` (for example `pcp`). It locates the library in
   OpenUSD at the manifest's release, derives its direct dependencies from
   upstream's `pxr_library()` (and stops with the order to add any library
   that has no repository yet), and creates `../pxr-<lib>` with:
   * `open-usd`: the filtered upstream history, filtered with
     `git filter-repo --no-ff` (without it, a pruned merge can drop files)
     and checked to have upstream's tree at the release;
   * `Restructure the '<lib>' library as a standalone package.`: generated
     (layout, include and namespace substitutions, `pxr.h.in`, `NOTICE.txt`,
     `LICENSE.txt`, commit message);
   * `Add minimal release configuration.`: the nearest sibling's current
     files (a schema library's sibling is another schema library) with
     names and dependency lists rewritten, versions reset to the release
     (without a republish's trailing segment), each upstream test
     plugin moved into `test/plugins/<Name>/` with its own target, and the
     tests upstream builds but never runs listed for removal
     ([`packaging.md`](packaging.md)).
   It also adds the library to `untwine.toml`. Nothing remote is touched.
   A camelCase library keeps its name in code (`pxr::usdGeom`,
   `<pxr/usdGeom/...>`, `deps = ["usdGeom"]`) and gets a kebab-case package
   name for the repository, Conan and PyPI (`pxr-usd-geom`), since Conan
   names are lowercase. An acronym that the package name cannot spell back
   (`usdUI` in `pxr-usd-ui`) is recorded with `lib = "usdUI"`.
2. Resolve every `TODO(untwine): review` marker by amending the config
   commit: replace the copied source, header, Python, and test lists with
   the ones listed in the marker (from upstream's `pxr_library()`), and
   reconstruct `moduleDeps.cpp` per [`python-bindings.md`](python-bindings.md).
   Review the rest against [`packaging.md`](packaging.md) and
   [`namespaces.md`](namespaces.md). Dependencies match upstream's
   `LIBRARIES`: a header reached through another dependency is not a reason
   to add one. If the build cannot do without an extra dependency, record it
   in `untwine.toml` `extra_deps` with the reason.
3. Build and test it through Conan and, with Python bindings, the wheels
   ([`validation.md`](validation.md)). Put each genuine fix in its own commit.
4. `./untwine verify pxr-<lib> --diff` must be clean.
5. `./untwine publish-repo pxr-<lib>` creates the public GitHub repository
   and pushes `main` and `open-usd` after confirmation. It also sets the
   repository's description to the package's (`conanfile.py`), its topics to
   `pixar`, `open-usd` and the name without `pxr-`, and creates the `release`
   environment the release workflows publish from, with `release_reviewer`
   from `untwine.toml` as required reviewer. `./untwine configure-repo` applies
   the same settings to repositories that already exist. Commit the updated
   `untwine.toml`.
