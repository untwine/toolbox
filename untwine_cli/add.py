"""`untwine add` and `untwine publish-repo`: create a standalone repository for an OpenUSD library."""

from __future__ import annotations

import re
import shutil
import textwrap
from collections.abc import Callable
from pathlib import Path

from . import UntwineError, github, gitutil, manifest, transform, upstream, verify, versions
from .manifest import Manifest, Repo

TODO = "TODO(untwine): review"
NO_BRIDGE = ("boost", "pegtl")
NOTICE_PARAGRAPH = ("This repository is a modified, standalone redistribution of the '{lib}'\n"
                    "library from Pixar's OpenUSD, restructured for independent building and\n"
                    "packaging. See the git history for details of the changes made.\n")
PXR_H_LICENSE = ("// Copyright 2016 Pixar\n//\n"
                 "// Licensed under the terms set forth in the LICENSE.txt file available at\n"
                 "// https://openusd.org/license.\n//\n")
_IDENTIFIER = re.compile(r"[a-z][A-Za-z0-9]*")
PROTECTED = ("PixarAnimationStudios/OpenUSD", "graphics.pixar.com/usd", "openusd.org", "OpenUSD", "open-usd")


class AddError(UntwineError):
    pass


def locate(mirror: Path, tag: str, lib: str) -> str:
    categories = gitutil.git(mirror, "ls-tree", "-d", "--name-only", f"{tag}:pxr").split()
    hits = [f"pxr/{c}/{where}" for c in categories for where in (lib, f"plugin/{lib}")
            if gitutil.blob(mirror, tag, f"pxr/{c}/{where}/CMakeLists.txt") is not None]
    if len(hits) != 1:
        raise AddError(f"cannot locate '{lib}' in OpenUSD {tag}: found {hits or 'nothing'}; pass --upstream")
    return hits[0]


def upstream_library(mirror: Path, tag: str, path: str) -> upstream.PxrLibrary:
    data = gitutil.blob(mirror, tag, f"{path}/CMakeLists.txt")
    if data is None:
        raise AddError(f"{path}/CMakeLists.txt not found in OpenUSD {tag}")
    return upstream.parse_pxr_library(data.decode())


def missing_order(m: Manifest, mirror: Path, tag: str, missing: list[str]) -> list[str]:
    """Libraries without a repository, dependencies first."""
    known = {r.lib for r in m.libraries()}
    order: list[str] = []
    seen: set[str] = set()

    def visit(lib: str) -> None:
        if lib in seen or lib in known:
            return
        seen.add(lib)
        for entry in upstream_library(mirror, tag, locate(mirror, tag, lib)).libraries:
            if _IDENTIFIER.fullmatch(entry):
                visit(entry)
        order.append(lib)

    for lib in missing:
        visit(lib)
    return order


def derive(m: Manifest, mirror: Path, tag: str, lib: str, library: upstream.PxrLibrary) -> upstream.Dependencies:
    known = {r.lib for r in m.libraries()}
    unknown = [e for e in library.libraries if _IDENTIFIER.fullmatch(e) and e not in known]
    if unknown:
        raise AddError(f"'{lib}' depends on libraries without a repository yet; add them first, in this order: "
                       + ", ".join(missing_order(m, mirror, tag, unknown)))
    return upstream.derive_deps(library, known)


def is_schema(m: Manifest, repo: Repo) -> bool:
    return gitutil.blob(m.repo_path(repo.name), "main", f"src/pxr/{repo.lib}/generatedSchema.usda") is not None


def nearest_sibling(m: Manifest, deps: set[str], python: str, *, schema: bool = False) -> Repo:
    candidates = [r for r in m.libraries() if r.kind == "library" and r.deps and m.repo_path(r.name).is_dir()
                  and r.has_python == (python != "none")]
    if not candidates:
        raise AddError(f"no existing library repository with dependencies and the same Python shape ({python}) "
                       "to copy the release configuration from; create this repository by hand")
    return min(candidates, key=lambda r: (r.python != python, is_schema(m, r) != schema, len(set(r.deps) ^ deps),
                                          len(r.test_deps), r.name))


def rename(text: str, old: str, new: str) -> str:
    keep = {f"\x00{i}\x00": token for i, token in enumerate(PROTECTED)}
    for placeholder, token in keep.items():
        text = text.replace(token, placeholder)
    package = "\x00package\x00"
    text = re.sub(rf"(?<![a-z0-9-]){re.escape(manifest.package(old))}(?![a-z0-9])", package, text)
    cap_old, cap_new = old[:1].upper() + old[1:], new[:1].upper() + new[1:]
    text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![a-z0-9])", new, text)
    text = re.sub(rf"(?<![A-Z]){re.escape(cap_old)}(?![a-z])", cap_new, text)
    text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old.upper())}(?![A-Z])", new.upper(), text)
    for placeholder, token in keep.items():
        text = text.replace(placeholder, token)
    return text.replace(package, manifest.package(new))


def _comment(path: str, text: str) -> str:
    if path.endswith(".md"):
        return f"<!-- {text} -->"
    return f"// {text}" if path.endswith((".cpp", ".h", ".hpp")) else f"# {text}"


def _odd_identifiers(original: str, renamed: str, lib: str) -> list[str]:
    """Renamed lines that still name the library outside the known package and macro patterns."""
    cap, up = lib[:1].upper() + lib[1:], lib.upper()
    safe = re.compile(rf"{re.escape(manifest.package(lib))}\b|pxr[/_.:]+{lib}\b|Pxr{cap}|pxr\.{cap}|PXR_{up}_H|"
                      rf"{up}_(?:API|EXPORTS|INTERNAL_NS|NAMESPACE_\w+|(?:MAJOR_|MINOR_|PATCH_)?VERSION)\b|"
                      rf"\(\s*{lib}\b|TARGETS\s+{lib}\b")
    forms = re.compile(rf"(?<![A-Za-z0-9]){lib}(?![a-z0-9])|(?<![A-Z]){cap}(?![a-z])|(?<![A-Za-z0-9]){up}(?![A-Z])")
    return [line.strip() for before, line in zip(original.splitlines(), renamed.splitlines())
            if before != line and forms.search(safe.sub("", line))]


def _dep_of(line: str, names: set[str]) -> str | None:
    found = {d for d in names if re.search(rf"{re.escape(manifest.package(d))}(?:-dev)?(?![a-z0-9-])|pxr::{d}\b|"
                                           rf"<pxr/{d}/pxr\.h>|\b{d.upper()}_INTERNAL_NS\b", line)}
    return found.pop() if len(found) == 1 else None


def _swap(line: str, old: str, new: str) -> str:
    line = re.sub(rf"{re.escape(manifest.package(old))}\b", manifest.package(new), line)
    line = re.sub(rf"pxr::{old}\b", f"pxr::{new}", line)
    line = line.replace(f"<pxr/{old}/", f"<pxr/{new}/").replace(f"/{old}/resources/", f"/{new}/resources/")
    return re.sub(rf"\b{old.upper()}_INTERNAL_NS\b", f"{new.upper()}_INTERNAL_NS", line)


def rewrite_deps(text: str, old_deps: list[str], new_deps: list[str], python_of: dict[str, bool],
                 plug_info: set[str] = frozenset()) -> str:
    """Rewrite each run of consecutive per-dependency lines for the new dependency list."""
    names = set(old_deps)
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        dep = _dep_of(lines[i], names)
        forward = "python_version" in lines[i]
        resource = "/resources/plugInfo" in lines[i]
        if dep is None or (dep == "boost" and not forward):
            out.append(lines[i])
            i += 1
            continue
        block = []
        while i < len(lines):
            d = _dep_of(lines[i], names)
            if (d is None or ("python_version" in lines[i]) != forward or (d == "boost" and not forward)
                    or ("/resources/plugInfo" in lines[i]) != resource):
                break
            block.append((d, lines[i]))
            i += 1
        template_dep, template = block[0]
        if resource:
            targets = [d for d in new_deps if d in plug_info]
        elif forward:
            targets = [d for d in new_deps if python_of[d]]
        else:
            targets = [d for d in new_deps if d != "boost"]
        out += [_swap(template, template_dep, d) for d in targets]
    return "".join(out)


def pxr_h_in(lib: str, deps: list[str]) -> str:
    up = lib.upper()
    bridged = [d for d in deps if d not in NO_BRIDGE]
    python = "boost" in deps
    includes = "".join(f"#include <pxr/{d}/pxr.h>\n" for d in bridged)
    if python:
        includes += "\n#ifdef PXR_PYTHON_SUPPORT_ENABLED\n#include <pxr/boost/python/common.hpp>\n#endif\n"
    imports = "".join(f"    using namespace {d.upper()}_INTERNAL_NS;\n" for d in bridged)
    if python:
        imports += "#ifdef PXR_PYTHON_SUPPORT_ENABLED\n    using namespace BOOST_INTERNAL_NS;\n#endif\n"
    indent = " " * (len(f"#define {up}_VERSION (") - 2)
    parts = [PXR_H_LICENSE, f"\n#ifndef PXR_{up}_H\n#define PXR_{up}_H\n\n"]
    if includes:
        parts.append(includes + "\n")
    parts.append(
        f"#define {up}_MAJOR_VERSION @PROJECT_VERSION_MAJOR@\n"
        f"#define {up}_MINOR_VERSION @PROJECT_VERSION_MINOR@\n"
        f"#define {up}_PATCH_VERSION @PROJECT_VERSION_PATCH@\n\n"
        f"#define {up}_VERSION ({up}_MAJOR_VERSION * 10000 \\\n"
        f"{indent}+ {up}_MINOR_VERSION * 100   \\\n"
        f"{indent}+ {up}_PATCH_VERSION)\n\n"
        "#define PXR_NS pxr\n"
        f"#define {up}_INTERNAL_NS pxrInternal_v@PROJECT_VERSION_MAJOR@_@PROJECT_VERSION_MINOR@_@PROJECT_VERSION_PATCH@__pxrReserved__\n"
        "#define PXR_NS_GLOBAL ::PXR_NS\n\n"
        f"namespace {up}_INTERNAL_NS {{ }}\n\n"
        f"namespace PXR_NS {{\n    using namespace {up}_INTERNAL_NS;\n}}\n\n")
    if imports:
        parts.append(f"// Import direct dependencies into {lib}'s internal namespace.\n"
                     "// This keeps resolution correct if package versions ever drift.\n"
                     f"namespace {up}_INTERNAL_NS {{\n{imports}}}\n\n")
    parts.append(f"#define {up}_NAMESPACE_OPEN_SCOPE   namespace {up}_INTERNAL_NS {{\n"
                 f"#define {up}_NAMESPACE_CLOSE_SCOPE  }}\n"
                 f"#define {up}_NAMESPACE_USING_DIRECTIVE using namespace PXR_NS;\n\n"
                 f"#endif // PXR_{up}_H\n")
    return "".join(parts)


def restructure_message(lib: str, deps: list[str], *, dropped_subst: bool) -> str:
    bullets = [f"Isolate the '{lib}' module from the OpenUSD repository;"]
    if [d for d in deps if d not in ("pegtl",)]:
        bullets.append("Add a 'pxr.h.in' customized for the library, with renamed\n  namespace/version macros and "
                       "internal-namespace imports for its\n  dependencies;")
    else:
        bullets.append(f"Integrate a customized 'pxr.h.in' into the '{lib}' library, with renamed\n  namespace "
                       "and version macros bound to the library;")
    bullets.append("Update include directives to use the new header prefix path;")
    if dropped_subst:
        bullets.append("Drop the '#!/pxrpythonsubst' shebang from Python test scripts, since\n  the standalone "
                       "build no longer substitutes it for the interpreter path;")
    bullets.append("Add identification and licensing information mandated by OpenUSD.")
    return f"Restructure the '{lib}' library as a standalone package.\n\n" + "\n".join(f"- {b}" for b in bullets) + "\n"


def config_message(python: bool, *, plugins: bool = False, unused: tuple[str, ...] = ()) -> str:
    bullets = [
        "Configure CMake to build and test the library;",
        "Package the library for both PyPI (runtime and development wheels via\n  pyproject.toml) and Conan (recipe "
        "and release workflow publishing to\n  the shared 'untwine' Cloudsmith remote), so it can be consumed from "
        "Python\n  or from plain CMake/Conan projects;",
        "Add GitHub CI for major platforms, a .gitignore and an AGENTS.md;",
    ]
    if python:
        bullets.append("Restore moduleDeps.cpp to explicitly register Python module deps;")
    if plugins:
        bullets.append("Reorganized test plugins into separate CMake targets for improved clarity;")
    if unused:
        names = unused[0] if len(unused) == 1 else ", ".join(unused[:-1]) + " and " + unused[-1]
        bullets.append(textwrap.fill(f"Skip building {names}, which upstream builds but never runs;",
                                     76, subsequent_indent="  "))
    bullets[-1] = bullets[-1][:-1] + "."
    return "Add minimal release configuration.\n\n" + "\n".join(f"- {b}" for b in bullets) + "\n"


def notice(upstream_notice: str | None, lib: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in (upstream_notice or "").splitlines()))
    return (text.strip("\n") + "\n\n" if text.strip() else "") + NOTICE_PARAGRAPH.format(lib=lib)


def openusd_license(text: str) -> str:
    lines = [line.rstrip() for line in text.splitlines()]
    bars = [i for i, line in enumerate(lines) if line.startswith("====")]
    # Third bar opens the first bundled third-party section.
    if len(bars) > 2:
        lines = lines[:bars[2]]
    return "\n".join(lines).rstrip("\n") + "\n"


def _restructure(m: Manifest, target: Path, lib: str, mirror: Path, tag: str, deps: list[str],
                 python_files: tuple[str, ...] = ()) -> None:
    dropped_subst = False
    rules = (*((re.escape(f), f"src/python/{f}") for f in python_files), *transform.DEFAULT_RULES)
    for path in sorted(gitutil.paths(target, "HEAD")):
        if path == "CMakeLists.txt":
            continue
        destination, _ = transform.rule_target(rules, lib, path)
        data = gitutil.blob(target, "HEAD", path)
        dropped_subst |= data.startswith(b"#!/pxrpythonsubst")
        (target / destination).parent.mkdir(parents=True, exist_ok=True)
        if destination != path:
            gitutil.run(target, "mv", "--", path, destination)
        (target / destination).write_bytes(transform.transform_bytes(data, lib))
    for folder in sorted((p for p in target.rglob("*") if p.is_dir() and ".git" not in p.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()
    upstream_notice = gitutil.blob(mirror, tag, "NOTICE.txt")
    (target / "NOTICE.txt").write_text(notice(upstream_notice and upstream_notice.decode(), lib))
    license_text = gitutil.blob(mirror, tag, "LICENSE.txt")
    if license_text is not None:
        (target / "LICENSE.txt").write_text(openusd_license(license_text.decode()))
    (target / f"src/pxr/{lib}").mkdir(parents=True, exist_ok=True)
    (target / f"src/pxr/{lib}/pxr.h.in").write_text(pxr_h_in(lib, deps))
    gitutil.run(target, "add", "-A")
    gitutil.run(target, "commit", "--quiet", "-F", "-",
                input=restructure_message(lib, deps, dropped_subst=dropped_subst).encode())


def _config_paths(clone: Path, sibling: Repo) -> list[str]:
    config = verify.find_commit(clone, "open-usd", "main", verify.CONFIG)
    out = gitutil.git(clone, "diff", "--name-status", "--no-renames", f"{config}^", config)
    present = gitutil.paths(clone, "main")
    keep = []
    for line in out.splitlines():
        status, path = line.split("\t", 1)
        if status not in ("A", "M") or path not in present:
            continue
        if path.startswith("test/") and path not in ("test/CMakeLists.txt", "test/testWrapper.py", "test/testWheel.py"):
            continue
        if path.startswith("src/") and path not in ("src/CMakeLists.txt", "src/python/CMakeLists.txt") \
                and not path.endswith("/moduleDeps.cpp"):
            continue
        keep.append(path)
    return keep


_PLUG_INFO_LIBRARY = re.compile(r'"@(?:TEST_)?PLUG_INFO_LIBRARY_PATH@"')
_PLUG_INFO_OTHER = re.compile(r'\n[ \t]*"[A-Za-z]+"[ \t]*:[ \t]*"@(?:TEST_)?PLUG_INFO_[A-Z_]+@"[ \t]*,?')
_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def plugin_plug_info(text: str, name: str) -> str:
    """Bind a test plugin's plugInfo.json to its build target instead of configure-time placeholders."""
    text = _PLUG_INFO_LIBRARY.sub(f'"$<TARGET_FILE:{name}>"', text)
    return _TRAILING_COMMA.sub(r"\1", _PLUG_INFO_OTHER.sub("", text))


def plugin_cmake(plugin: upstream.TestPlugin, lib: str, sources: list[str]) -> str:
    libs = sorted(plugin.libraries, key=lambda entry: (entry != lib, entry))
    targets = " ".join(entry if entry == lib else f"pxr::{entry}" for entry in libs)
    return (f"add_library({plugin.name} SHARED {' '.join(sources)})\n"
            f"target_link_libraries({plugin.name} PUBLIC {targets})\n"
            f"file(\n    GENERATE\n"
            f'    OUTPUT "$<TARGET_FILE_DIR:{plugin.name}>/plugInfo_$<CONFIG>.json"\n'
            f"    INPUT plugInfo.json\n)\n")


def _test_plugins(target: Path, lib: str, plugins: tuple[upstream.TestPlugin, ...]) -> None:
    """Move each upstream test plugin into test/plugins/<Name>/ with its own CMake target."""
    if not plugins:
        return
    for plugin in plugins:
        folder = target / "test/plugins" / plugin.name
        folder.mkdir(parents=True, exist_ok=True)
        sources = []
        for cpp in plugin.cppfiles:
            source = "test/" + cpp.removeprefix("testenv/")
            name = "plugin.cpp" if len(plugin.cppfiles) == 1 else Path(source).name.removeprefix(f"{plugin.name}_")
            gitutil.run(target, "mv", "--", source, f"test/plugins/{plugin.name}/{name}")
            sources.append(name)
        cmake = plugin_cmake(plugin, lib, sources)
        plug_info = target / f"test/{plugin.name}_plugInfo.json"
        if plug_info.is_file():
            gitutil.run(target, "mv", "--", str(plug_info.relative_to(target)), f"test/plugins/{plugin.name}/plugInfo.json")
            (folder / "plugInfo.json").write_text(plugin_plug_info((folder / "plugInfo.json").read_text(), plugin.name))
        else:
            cmake = cmake.split("file(\n", 1)[0]
        headers = [h.name for cpp in plugin.cppfiles
                   if (h := target / "test" / Path(cpp.removeprefix("testenv/")).with_suffix(".h")).is_file()]
        if headers:
            cmake = f"# {TODO}: move {', '.join(headers)} here and expose it to the tests including it\n" + cmake
        (folder / "CMakeLists.txt").write_text(cmake)
    names = sorted(plugin.name for plugin in plugins)
    (target / "test/plugins/CMakeLists.txt").write_text("".join(f"add_subdirectory({n})\n" for n in names))


def _todo_block(sibling: Repo, library: upstream.PxrLibrary, deps: list[str]) -> str:
    lines = [f"# {TODO}: copied from {sibling.name}; replace the sibling's source, header,",
             "# Python, and test lists with this library's own, declared upstream as:"]
    external = [e for e in library.libraries if e not in deps]
    if external:
        lines.append(f"#   external LIBRARIES: {' '.join(external)}  (check the sibling's onetbb/TBB and other requirements)")
    for key, values in library.sections.items():
        if key != "LIBRARIES" and values:
            lines.append(f"#   {key}: {' '.join(values)}")
    if library.unused_tests:
        lines.append(f"#   built but never run upstream, leave out: {' '.join(library.unused_tests)}")
    if library.plugin:
        lines.append("#   a pxr_plugin(), loaded through plugInfo.json only: keep its headers private (no header file")
        lines.append("#   set) but still export the target and CMake package; see pxr-usd-shaders")
    return "\n".join(lines) + "\n\n"


def _configure(m: Manifest, target: Path, lib: str, sibling: Repo, deps: list[str],
               library: upstream.PxrLibrary) -> None:
    clone = m.repo_path(sibling.name)
    python_of = {r.lib: r.has_python for r in m.libraries()}
    plug_info = {r.lib for r in m.libraries() if m.repo_path(r.name).is_dir()
                 and gitutil.blob(m.repo_path(r.name), "main", f"src/pxr/{r.lib}/plugInfo.json") is not None}
    old_deps = list(sibling.deps)
    for path in _config_paths(clone, sibling):
        data = gitutil.blob(clone, "main", path)
        destination = target / rename(path, sibling.lib, lib)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            destination.write_bytes(data)
            continue
        renamed = rename(text, sibling.lib, lib)
        if path in versions.FILES or path.startswith("cmake/"):
            renamed = versions.unpatch(renamed, m.openusd)
        odd = _odd_identifiers(text, renamed, lib)
        text = rewrite_deps(renamed, old_deps, deps, python_of, plug_info)
        text = re.sub(r"(?m)^([ \t]*)(description\s*=)",
                      lambda mo: f"{mo.group(1)}{_comment(path, f'{TODO} description (copied from {sibling.name})')}\n"
                                 f"{mo.group(1)}{mo.group(2)}", text)
        if path in ("src/CMakeLists.txt", "test/CMakeLists.txt"):
            text = _todo_block(sibling, library, deps) + text
        elif path.endswith("moduleDeps.cpp"):
            text = f"// {TODO}: reconstruct per docs/python-bindings.md (copied from {sibling.name}).\n" + text
        else:
            if path == "README.md":
                odd.insert(0, "the description and links")
            if odd:
                text = _comment(path, f"{TODO} renamed sibling identifiers (copied from {sibling.name}): "
                                      + "; ".join(odd[:5])) + "\n" + text
        destination.write_text(text)
    (target / "AGENTS.md").write_text(verify.AGENTS_MD)
    for rel in verify.SHARED_FILES:
        (target / rel).parent.mkdir(parents=True, exist_ok=True)
        (target / rel).write_text(verify.shared_text(rel))
    _test_plugins(target, lib, library.test_plugins)
    gitutil.run(target, "add", "-A")
    message = config_message("boost" in deps, plugins=bool(library.test_plugins), unused=library.unused_tests)
    gitutil.run(target, "commit", "--quiet", "-F", "-", input=message.encode())


def _append_manifest(m: Manifest, name: str, lib: str, path: str, python: str, deps: list[str]) -> None:
    entry = f'\n[repos.{name}]\n' + (f'lib = "{lib}"\n' if Repo(name).lib != lib else "")
    entry += f'upstream = "{path}"\npython = "{python}"\n'
    if deps:
        entry += "deps = [" + ", ".join(f'"{d}"' for d in deps) + "]\n"
    m.path.write_text(m.path.read_text().rstrip("\n") + "\n" + entry)
    manifest.load(m.path)


def add(m: Manifest, lib: str, *, upstream_path: str | None = None, python: str | None = None) -> tuple[Path, Repo]:
    if not _IDENTIFIER.fullmatch(lib):
        raise AddError(f"'{lib}': library names start with a lowercase letter, then letters and digits")
    name = manifest.package(lib)
    if name in m.repos:
        raise AddError(f"{name} is already in untwine.toml")
    target = m.repo_path(name)
    if target.exists():
        raise AddError(f"{target} already exists")
    tag = m.openusd
    mirror = upstream.ensure_mirror(m)
    path = upstream_path or locate(mirror, tag, lib)
    library = upstream_library(mirror, tag, path)
    if python and python != "none" and not library.has_python:
        raise AddError(f"upstream declares no Python module for '{lib}'")
    shape = python or ("optional" if library.has_python else "none")
    deps = list(derive(m, mirror, tag, lib, library).pxr) + (["boost"] if shape != "none" else [])
    sibling = nearest_sibling(m, set(deps), shape, schema="INCLUDE_SCHEMA_FILES" in library.sections)
    manifest_text = m.path.read_text()
    try:
        target.mkdir(parents=True)
        gitutil.run(target, "init", "--quiet", "-b", "main")
        scratch = upstream.filter_subtree(mirror, tag, path, m.state_dir / "tmp")
        upstream.import_filtered(target, scratch, "refs/heads/open-usd")
        gitutil.run(target, "checkout", "--quiet", "-B", "main", "open-usd")
        _restructure(m, target, lib, mirror, tag, deps, library.sections.get("PYMODULE_FILES", ()))
        _configure(m, target, lib, sibling, deps, library)
        _append_manifest(m, name, lib, path, shape, deps)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        m.path.write_text(manifest_text)
        raise
    return target, sibling


def repo_settings(m: Manifest, name: str) -> tuple[str, list[str]]:
    """The GitHub description (the package's own) and topics of a repository."""
    recipe = gitutil.blob(m.repo_path(name), "main", "conanfile.py")
    found = re.search(r'^\s*description = "([^"]+)"', recipe.decode() if recipe else "", re.M)
    if not found:
        raise AddError(f"{name}: conanfile.py on main has no description to use for the repository")
    return found.group(1), ["pixar", "open-usd", name.removeprefix("pxr-")]


def _settings_lines(m: Manifest, slug: str, description: str, topics: list[str]) -> list[str]:
    if not m.release_reviewer:
        raise AddError("untwine.toml sets no release_reviewer; releases must be reviewed")
    return [f"set the description of {slug} to {description!r}", f"set its topics to {', '.join(topics)}",
            f"require {m.release_reviewer}'s review in its 'release' environment, keeping its other protection"]


def configure_repo(m: Manifest, name: str, *, confirm: Callable[[list[str]], bool]) -> bool:
    """Apply the description, topics and release environment to an already published repository."""
    if name not in m.repos or not m.repo_path(name).is_dir():
        raise AddError(f"{name} is not a repository in untwine.toml")
    slug = github.slug(m, name)
    if github.repo_url(slug) is None:
        raise AddError(f"{slug} does not exist on GitHub; publish it with publish-repo")
    description, topics = repo_settings(m, name)
    if not confirm(_settings_lines(m, slug, description, topics)):
        return False
    github.configure_repo(slug, description, topics, m.release_reviewer)
    return True


def publish_repo(m: Manifest, name: str, *, confirm: Callable[[list[str]], bool]) -> str | None:
    repo = m.repos.get(name)
    path = m.repo_path(name)
    if repo is None or not path.is_dir():
        raise AddError(f"{name} is not a repository in untwine.toml")
    if gitutil.git(path, "status", "--porcelain", "--untracked-files=no"):
        raise AddError(f"{name} has uncommitted changes; commit or revert them so what is checked is what is pushed")
    if gitutil.git(path, "symbolic-ref", "--quiet", "HEAD") != "refs/heads/main":
        raise AddError(f"{name} must have main checked out so what is checked is what is pushed")
    has_origin = gitutil.ok(path, "remote", "get-url", "origin")
    if has_origin and gitutil.git(path, "ls-remote", "--heads", "origin", "main", "open-usd"):
        raise AddError(f"{name} is already published")
    findings = verify.run_checks(path, m, repo)
    if findings:
        raise AddError(f"{name} is not ready to publish:\n  " + "\n  ".join(f"{f.check}: {f.message}" for f in findings))
    slug = github.slug(m, name)
    description, topics = repo_settings(m, name)
    main, usd = gitutil.rev(path, "main"), gitutil.rev(path, "open-usd")
    first = f"push to the existing origin of {name} (resuming)" if has_origin else \
        f"create the public GitHub repository {slug} (or reuse it if a previous attempt created it empty)"
    if not confirm([first, *_settings_lines(m, slug, description, topics),
                    f"push main {main[:12]} and open-usd {usd[:12]} to it"]):
        return None
    if not has_origin:
        url = github.repo_url(slug) or github.create_repo(slug, description)
        gitutil.run(path, "remote", "add", "origin", url)
    github.configure_repo(slug, description, topics, m.release_reviewer)
    gitutil.run(path, "push", "--quiet", "--atomic", "--force-with-lease=refs/heads/main:",
                "--force-with-lease=refs/heads/open-usd:", "origin", "main", "open-usd")
    gitutil.run(path, "fetch", "--quiet", "origin")
    gitutil.run(path, "branch", "--quiet", "--set-upstream-to=origin/main", "main")
    return gitutil.git(path, "remote", "get-url", "origin")
