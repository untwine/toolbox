"""Read-only conformance checks for a pxr-* repository."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from . import UntwineError, gitutil, manifest, transform
from .manifest import Manifest, Repo, transitive_deps

RESTRUCTURE = "Restructure the '{lib}' library as a standalone package."
CONFIG = "Add minimal release configuration."
SOURCE_SUFFIXES = (".cpp", ".cc", ".h", ".hpp", ".mm", ".py", ".template", ".in")
NOTICE_PARAGRAPH = "modified, standalone redistribution"
AI_ATTRIBUTION = re.compile(r"co-authored-by|claude|generated with", re.I)
QUOTED = re.compile(r'^[ \t]*(?:///[ \t]*)?#[ \t]*include[ \t]+"pxr/')
OLD_PATH = re.compile(r'^[ \t]*#[ \t]*include[ \t]+[<"]pxr/(base|external|usd|imaging)/[^/>"]+/')
MONOLITHIC_NS = re.compile(r"\bPXR_NAMESPACE_(OPEN|CLOSE)_SCOPE\b")
REQUIRES = re.compile(r'self\.requires\("(pxr-[a-z0-9-]+)/')
TEST_REQUIRES = re.compile(r'self\.test_requires\("(pxr-[a-z0-9-]+)/')
EXACT_PIN = re.compile(r'"pxr-[a-z0-9-]+==[0-9.]+"')
PLUG_INFO_PLACEHOLDER = re.compile(r"@(?:TEST_)?PLUG_INFO_[A-Z_]+@")
# A resource plugin loads no library, so its placeholders are never read.
FP_CONTRACT = re.compile(r"if \(NOT MSVC\)\n(?:\s*#[^\n]*\n)*\s*add_compile_options\(-ffp-contract=off\)")
# The second marker catches the rest of add's multi-line block once its first line is gone.
MARKERS = ("TODO(untwine)", "declared upstream as:")
GUARDED_LINK_PATH = re.compile(r"if\(NOT SKBUILD\)\n\s*set_target_properties\(\w+ PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE\)")
RESOURCE_PLUGIN = re.compile(r'"Type":\s*"resource"')
INSTALLED_PLUGINS = re.compile(r"['\"/][A-Z][a-z]+Plugins\b")
AGENTS_MD = """\
# AGENTS.md

This repository is one of the Untwine `pxr-*` packages: an OpenUSD library
extracted as a standalone package and maintained with the Untwine toolbox.

Before changing anything, read the toolbox's guidance:
https://github.com/untwine/toolbox/blob/main/AGENTS.md
"""
UNANCHORED = re.compile(
    r"^(build|develop-eggs|dist|downloads|eggs|\.eggs|lib|lib64|parts|sdist|var|wheels|_skbuild|wheelhouse|env|venv|ENV)/$",
    re.M)


@dataclass(frozen=True)
class Finding:
    check: str
    message: str


class _Tree:
    """Tracked files of a checkout, read from its working tree."""

    def __init__(self, path: Path):
        self.path = path
        out = gitutil.run(path, "ls-files", "-z").stdout.decode()
        self.files = sorted(f for f in out.split("\0") if f)

    def text(self, rel: str) -> str | None:
        try:
            return (self.path / rel).read_text(encoding="utf-8")
        except (FileNotFoundError, IsADirectoryError, UnicodeDecodeError):
            return None

    def lines(self, rel: str) -> list[tuple[int, str]]:
        return list(enumerate((self.text(rel) or "").splitlines(), 1))

    def grep(self, pattern: re.Pattern, prefixes: tuple[str, ...] = ()) -> list[str]:
        hits = []
        for rel in self.files:
            if rel.startswith(".github/") or (prefixes and not rel.startswith(prefixes)):
                continue
            hits += [f"{rel}:{no}: {line.strip()}" for no, line in self.lines(rel) if pattern.search(line)]
        return hits


def _source(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    found = [Finding("quoted-include", h) for h in tree.grep(QUOTED)]
    found += [Finding("old-include-path", h) for h in tree.grep(OLD_PATH)]
    found += [Finding("namespace-macro", h) for h in tree.grep(MONOLITHIC_NS, ("src/", "test/"))]
    found += [Finding("pxrpythonsubst", h) for h in tree.grep(re.compile(r"^#!/pxrpythonsubst"), ("src/", "test/"))]
    if NOTICE_PARAGRAPH not in (tree.text("NOTICE.txt") or ""):
        found.append(Finding("notice", "NOTICE.txt lacks the repository-level attribution paragraph"))
    return found


def _layout(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    return [Finding("root-source", f"{rel} is left at the repository root") for rel in tree.files
            if "/" not in rel and rel.endswith(SOURCE_SUFFIXES) and rel not in ("conanfile.py", "setup.py")]


def _cmake(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    found = []
    if not FP_CONTRACT.search(tree.text("CMakeLists.txt") or ""):
        found.append(Finding("fp-contract", "CMakeLists.txt does not build with -ffp-contract=off under "
                                            "'if (NOT MSVC)': Apple's clang and aarch64 GCC fuse multiply-adds"))
    py = tree.text("src/python/CMakeLists.txt") or ""
    if py.count("INSTALL_RPATH_USE_LINK_PATH TRUE") != len(GUARDED_LINK_PATH.findall(py)):
        found.append(Finding("python-rpath", "src/python/CMakeLists.txt uses INSTALL_RPATH_USE_LINK_PATH outside "
                                             "'if(NOT SKBUILD)': wheels would list pip's temporary build environment"))
    src = tree.text("src/CMakeLists.txt")
    if src and "INSTALL_RPATH_USE_LINK_PATH TRUE" in src and not all(
            f'INSTALL_RPATH "{origin}"' in src for origin in ("@loader_path", "$ORIGIN")):
        found.append(Finding("library-rpath", "src/CMakeLists.txt gives the library no @loader_path/$ORIGIN RPATH in "
                                              "wheels: plugins Plug loads then miss their dependencies in .libs"))
    if src is not None and "cxx_std_17" not in src:
        found.append(Finding("cxx-standard", "src/CMakeLists.txt does not set target_compile_features(... cxx_std_17)"))
    for rel in ("CMakeLists.txt", "src/CMakeLists.txt"):
        found += [Finding("cxx-standard", f"{rel}:{no}: global CMAKE_CXX_STANDARD")
                  for no, line in tree.lines(rel) if re.search(r"set\(CMAKE_CXX_STANDARD\s+\d", line)]
    for rel in tree.files:
        if rel == "CMakeLists.txt" or (rel.startswith(("src/", "cmake/")) and rel.endswith(("CMakeLists.txt", ".cmake", ".in"))):
            found += [Finding("install-dir", f"{rel}:{no}: CMAKE_INSTALL_BINDIR (install everything to CMAKE_INSTALL_LIBDIR)")
                      for no, line in tree.lines(rel) if "CMAKE_INSTALL_BINDIR" in line]
    for rel in ["CMakeLists.txt", *[r for r in tree.files if r.startswith("cmake/") and r.endswith(".in")]]:
        found += [Finding("exact-version", f"{rel}:{no}: {line.strip()}") for no, line in tree.lines(rel)
                  if re.search(r"find_(?:package|dependency)\(pxr-", line) and "EXACT" not in line]
    return found


def _conan(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    text = tree.text("conanfile.py")
    if text is None:
        return [Finding("conan", "conanfile.py is missing")]
    found = []
    if 'set_property("cmake_find_mode", "none")' not in text:
        found.append(Finding("conan", "cmake_find_mode is not 'none'"))
    if "system_package_version" not in text:
        found.append(Finding("conan", "system_package_version is not set"))
    if "builddirs" not in text:
        found.append(Finding("conan", "builddirs does not expose the installed CMake config"))
    requires, test_requires = set(REQUIRES.findall(text)), set(TEST_REQUIRES.findall(text))
    deps, test_deps = {manifest.package(d) for d in repo.deps}, {manifest.package(d) for d in repo.test_deps}
    if requires != deps:
        found.append(Finding("deps", f"conanfile.py requires {sorted(requires)} but untwine.toml declares {sorted(deps)}"))
    if test_requires != test_deps:
        found.append(Finding("deps", f"conanfile.py test-requires {sorted(test_requires)} but untwine.toml declares {sorted(test_deps)}"))
    found += [Finding("transitive-headers", f"conanfile.py:{no}: {line.strip()} (consumers need its headers and CMake config)")
              for no, line in tree.lines("conanfile.py")
              if re.search(r'self\.requires\("(?:pxr-(?!boost/)|onetbb/)', line) and "transitive_headers=True" not in line]
    found += [Finding("transitive-libs", f"conanfile.py:{no}: {line.strip()} (templates in public headers need libtbb)")
              for no, line in tree.lines("conanfile.py")
              if 'self.requires("onetbb/' in line and "transitive_libs=True" not in line]
    resources = f'"lib", "usd", "{repo.lib}", "resources"'
    if tree.text(f"src/pxr/{repo.lib}/plugInfo.json") is not None and resources not in text:
        found.append(Finding("plugin-path", f"conanfile.py does not add lib/usd/{repo.lib}/resources to PXR_PLUGINPATH_NAME "
                                            "in runenv_info"))
    found += [Finding("plugin-path", f"src/pxr/{repo.lib}/plugInfo.json:{no}: {line.strip()} (use \"..\" and \"resources\")")
              for no, line in tree.lines(f"src/pxr/{repo.lib}/plugInfo.json")
              if re.search(r"@PLUG_INFO_(?:ROOT|RESOURCE_PATH)@", line)]
    if '"python_version"' in text:
        for dep in sorted(requires):
            other = m.repos.get(dep)
            if other and other.has_python and f'options["{dep}"].python_version' not in text:
                found.append(Finding("python-forward", f"conanfile.py does not forward python_version to {dep}"))
    return found


def _bridges(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    text = tree.text(f"src/pxr/{repo.lib}/pxr.h.in")
    if text is None:
        return []
    return [Finding("bridge", f"pxr.h.in does not include <pxr/{dep}/pxr.h> for direct dependency {dep}")
            for dep in repo.deps if dep not in ("boost", "pegtl") and f"<pxr/{dep}/pxr.h>" not in text]


def _gitignore(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    text = tree.text(".gitignore") or ""
    found = [] if "CMakeUserPresets.json" in text else [Finding("gitignore", ".gitignore does not ignore CMakeUserPresets.json")]
    return found + [Finding("gitignore", f".gitignore: unanchored {match.group(0)} (prefix with /)")
                    for match in UNANCHORED.finditer(text)]


SHARED_FILES = {"test/testWheel.py": "testWheel.py", ".github/actions/release-tag/action.yml": "release-tag.yml"}
_METADATA = {
    "requires-python \">=3.9\"": r'^requires-python = ">=3\.9"$',
    "a license expression": r'^license = "[^"]+"$',
    "the Untwine maintainer": r'^maintainers = \[\{ name = "Untwine" \}\]$',
    "an Issues URL": r'^Issues = "https://github\.com/untwine/[\w-]+/issues"$',
    "a Changelog URL": r'^Changelog = "https://github\.com/untwine/[\w-]+/releases"$',
}


def shared_text(rel: str) -> str:
    return (Path(__file__).parent / "shared" / SHARED_FILES[rel]).read_text()


def _release(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    found = []
    pypi, conan = tree.text(".github/workflows/pypi.yml"), tree.text(".github/workflows/conan.yml")
    wheels = pypi is not None and "cibuildwheel" in pypi
    needed = (["test/testWheel.py"] if wheels else []) + \
        ([".github/actions/release-tag/action.yml"] if pypi is not None or conan is not None else [])
    found += [Finding("shared-file", f"{rel} is missing or differs from the toolbox's") for rel in needed
              if tree.text(rel) != shared_text(rel)]
    if wheels and "CIBW_TEST_COMMAND: python {project}/test/testWheel.py" not in pypi:
        found.append(Finding("wheel-test", "pypi.yml does not smoke-test each wheel with test/testWheel.py before upload"))
    found += [Finding("release-tag", f".github/workflows/{name}.yml does not tag the release with ./.github/actions/release-tag")
              for name, text in (("pypi", pypi), ("conan", conan))
              if text is not None and "uses: ./.github/actions/release-tag" not in text]
    for rel in ("pyproject.toml", "pyproject-dev.toml"):
        text = tree.text(rel)
        missing = [what for what, pattern in _METADATA.items() if text is not None and not re.search(pattern, text, re.M)]
        if repo.kind != "support" and text is not None and 'license = "LicenseRef-TOST-1.0"' not in text:
            missing.append("license \"LicenseRef-TOST-1.0\"")
        if missing:
            found.append(Finding("metadata", f"{rel} lacks {', '.join(dict.fromkeys(missing))}"))
    return found


def _agents(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    return [] if tree.text("AGENTS.md") == AGENTS_MD else [Finding("agents", "AGENTS.md is missing or differs from the toolbox's")]


def _windows_path(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    text = tree.text("test/CMakeLists.txt") or ""
    if "TARGET_RUNTIME_DLL_DIRS" not in text or repo.lib == "tf" or "tf" not in transitive_deps(m, repo):
        return []
    return [] if "onetbb_" in text else [Finding("windows-path", "test/CMakeLists.txt Windows PATH override lacks the onetbb directories")]


def _ci(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    found, urls, actions = [], set(), {}
    for rel in (r for r in tree.files if r.startswith(".github/workflows/")):
        for no, line in tree.lines(rel):
            if re.search(r"defender|Add-MpPreference", line, re.I):
                found.append(Finding("ci", f"{rel}:{no}: Windows Defender step"))
            if re.match(r"\s*schedule:", line):
                found.append(Finding("ci", f"{rel}:{no}: scheduled trigger"))
            url = re.search(r"CONAN_REMOTE_URL:\s*(\S+)", line)
            if url:
                urls.add(url.group(1))
            for action in re.finditer(r"uses:\s*(actions/[\w-]+)@(\S+)", line):
                actions.setdefault(action.group(1), set()).add(action.group(2))
    for rel in (r for r in tree.files if r.startswith(".github/workflows/")):
        text = tree.text(rel) or ""
        if "linux-intel" in text and "conan profile detect" in text and "-march=x86-64" not in text:
            found.append(Finding("ci", f"{rel}: linux-intel builds without -march=x86-64 (the runner's GCC defaults to FMA)"))
    release = tree.text(".github/workflows/conan.yml")
    if release is not None:
        modes = ("--build='missing:!pxr-*'", f"--build='{repo.name}/*'")
        if re.search(r"--build=missing(?!:)", release) or not all(mode in release for mode in modes):
            found.append(Finding("release", f"conan.yml must always build {repo.name} and never a missing pxr-* dependency: {' '.join(modes)}"))
        if "already in server" not in release:
            found.append(Finding("release", "conan.yml upload does not warn about packages already on the remote"))
    if len(urls) > 1:
        found.append(Finding("ci", f"workflows disagree on CONAN_REMOTE_URL: {sorted(urls)}"))
    found += [Finding("ci", f"several versions of {name}: {sorted(v)}") for name, v in sorted(actions.items()) if len(v) > 1]
    return found


def _pins(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    return [Finding("python-pin", f"{rel}:{no}: exact sibling pin (use ==YY.M.*): {line.strip()}")
            for rel in ("pyproject.toml", "pyproject-dev.toml") for no, line in tree.lines(rel) if EXACT_PIN.search(line)]


def _test_plugins(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    found = [Finding("test-plugin", f"{h} (build it from test/plugins/<Name>/, see docs/packaging.md)")
             for h in tree.grep(PLUG_INFO_PLACEHOLDER, ("test/",))
             if not RESOURCE_PLUGIN.search(tree.text(h.split(":", 1)[0]) or "")]
    listed = tree.text("test/plugins/CMakeLists.txt") or ""
    for rel in tree.files:
        parts = rel.split("/")
        if len(parts) != 4 or parts[:2] != ["test", "plugins"] or parts[3] != "CMakeLists.txt":
            continue
        name = parts[2]
        if not re.search(rf"^\s*add_subdirectory\({re.escape(name)}\)", listed, re.M):
            found.append(Finding("test-plugin", f"test/plugins/CMakeLists.txt does not add_subdirectory({name})"))
        info = tree.text(f"test/plugins/{name}/plugInfo.json") or ""
        if '"LibraryPath"' in info and f'"$<TARGET_FILE:{name}>"' not in info:
            found.append(Finding("test-plugin", f"test/plugins/{name}/plugInfo.json: LibraryPath is not \"$<TARGET_FILE:{name}>\""))
    return found


def _installed_plugin_paths(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    return [Finding("test-plugin", f"{rel}:{no}: {line.strip()} (pass the plugInfo path through the environment)")
            for rel in tree.files if rel.startswith("test/") and rel.endswith((".py", ".cpp", ".h"))
            for no, line in tree.lines(rel) if INSTALLED_PLUGINS.search(line)]


def _unused_tests(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    """Test executables that no command other than their own target setup refers to."""
    raw = tree.text("test/CMakeLists.txt") or ""
    exempt = set(re.findall(r"^[ \t]*#[ \t]*Build-only:.*\n[ \t]*add_executable\(\s*([\w-]+)", raw, re.M))
    text = "\n".join(line.split("#", 1)[0] for line in raw.splitlines())
    found = []
    for exe in (e for e in re.findall(r"\badd_executable\(\s*([\w-]+)", text) if e not in exempt):
        name = re.compile(rf"(?<![\w-]){re.escape(exe)}(?![\w-])")
        rest = re.sub(rf"\b(?:add_executable|target_\w+|set_target_properties)\(\s*{re.escape(exe)}\b[^)]*\)", "", text)
        if not name.search(rest):
            found.append(Finding("test-unused", f"test/CMakeLists.txt: {exe} is built but never run "
                                                "(drop it and say so in the config commit)"))
    return found


def _markers(tree: _Tree, m: Manifest, repo: Repo) -> list[Finding]:
    return [Finding("todo", f"{rel}:{no}: {line.strip()}") for rel in tree.files
            for no, line in tree.lines(rel) if any(marker in line for marker in MARKERS)]


def check_history(path: Path, repo: Repo, base: str, head: str) -> list[Finding]:
    out = gitutil.git(path, "log", "--format=%H%x1f%s%x1f%B%x1e", f"{base}..{head}")
    found, subjects = [], []
    for entry in (e.strip("\n") for e in out.split("\x1e") if e.strip()):
        sha, subject, body = entry.split("\x1f", 2)
        subjects.append(subject)
        if AI_ATTRIBUTION.search(body):
            found.append(Finding("ai-attribution", f"{sha[:12]} {subject}"))
    for subject in (RESTRUCTURE.format(lib=repo.lib), CONFIG):
        if subjects.count(subject) != 1:
            found.append(Finding("history", f"expected one {subject!r} commit, found {subjects.count(subject)}"))
    found += [Finding("history", f"unsquashed {s!r}") for s in subjects if s.startswith(("fixup! ", "amend! ", "squash! "))]
    return found


def run_checks(path: Path, m: Manifest, repo: Repo, base: str = "open-usd", head: str = "HEAD") -> list[Finding]:
    tree = _Tree(path)
    found: list[Finding] = []
    for check in (_source, _layout, _cmake, _conan, _bridges, _gitignore, _agents, _release, _windows_path, _ci, _pins,
                  _test_plugins,
                  _installed_plugin_paths, _unused_tests, _markers):
        found += check(tree, m, repo)
    return found + check_history(path, repo, base, head)


def find_commit(repo: Path, base: str, head: str, subject: str) -> str:
    out = gitutil.git(repo, "log", "--format=%H%x00%s", f"{base}..{head}")
    hits = [line.split("\0", 1)[0] for line in out.splitlines() if line.split("\0", 1)[1] == subject]
    if len(hits) != 1:
        raise UntwineError(f"expected exactly one commit {subject!r} in {base}..{head}, found {len(hits)}")
    return hits[0]


def _changed_lines(a: bytes, b: bytes) -> int:
    diff = difflib.ndiff(a.decode(errors="replace").splitlines(), b.decode(errors="replace").splitlines())
    return sum(1 for line in diff if line[:2] in ("+ ", "- "))


def _whitespace_only(a: bytes, b: bytes) -> bool:
    split = lambda data: [line.split() for line in data.decode(errors="replace").splitlines()]  # noqa: E731
    return split(a) == split(b)


def diff_report(path: Path, repo: Repo, base: str = "open-usd", head: str = "HEAD") -> list[tuple[str, int, bool]]:
    """Files that differ from transform(open-usd); intentional fixes are expected here."""
    restructure = find_commit(path, base, head, RESTRUCTURE.format(lib=repo.lib))
    pathmap = transform.learn(path, restructure, repo.lib, repo.path_rules)
    rows = []
    for standalone in sorted(gitutil.paths(path, head)):
        source = pathmap.upstream(standalone)
        if source is None or not standalone.startswith(("src/", "test/")):
            continue
        old, current = gitutil.blob(path, base, source), gitutil.blob(path, head, standalone)
        if old is None or current is None:
            continue
        expected = transform.transform_bytes(old, repo.lib, special=repo.kind == "special")
        if expected != current:
            rows.append((standalone, _changed_lines(expected, current), _whitespace_only(expected, current)))
    return rows
