"""The OpenUSD mirror, subtree filtering, and pxr_library() dependency derivation."""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import UntwineError, gitutil
from .manifest import Manifest, Repo

IGNORED_VARIABLES = frozenset({"WINLIBS", "CMAKE_DL_LIBS", "ARCH_PLATFORM_LIBS", "work_impl_target"})
_KEYWORD = re.compile(r"^[A-Z][A-Z0-9_]*$")
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class UpstreamError(UntwineError):
    pass


@dataclass(frozen=True)
class TestPlugin:
    name: str
    libraries: tuple[str, ...]
    cppfiles: tuple[str, ...]
    install_prefix: str = ""


@dataclass(frozen=True)
class PxrLibrary:
    name: str
    libraries: tuple[str, ...]
    has_python: bool
    sections: dict[str, tuple[str, ...]] = field(default_factory=dict)
    test_plugins: tuple[TestPlugin, ...] = ()
    unused_tests: tuple[str, ...] = ()
    plugin: bool = False


@dataclass(frozen=True)
class Dependencies:
    pxr: tuple[str, ...]
    tbb: bool


def _strip_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _variables(text: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for match in re.finditer(r"\bset\(\s*([A-Za-z_][A-Za-z0-9_]*)([^)]*)\)", text):
        result.setdefault(match.group(1), match.group(2).split())
    return result


def _sections(tokens: list[str], where: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = None
    for token in tokens:
        if _KEYWORD.match(token):
            current = sections.setdefault(token, [])
        elif current is None:
            raise UpstreamError(f"{where}: unexpected {token!r} before the first keyword")
        else:
            current.append(token)
    return sections


def parse_test_plugins(text: str) -> tuple[TestPlugin, ...]:
    plugins = []
    for match in re.finditer(r"\b(pxr_build_test_(?:shared_lib|plugin))\(([^)]*)\)", _strip_comments(text)):
        name, *rest = match.group(2).split()
        sections = _sections(rest, f"{match.group(1)}({name})")
        plugins.append(TestPlugin(name, tuple(sections.get("LIBRARIES", ())), tuple(sections.get("CPPFILES", ())),
                                  " ".join(sections.get("INSTALL_PREFIX", ()))))
    return tuple(plugins)


def parse_unused_tests(text: str) -> tuple[str, ...]:
    """Test programs that pxr_build_test() builds but no pxr_register_test() runs."""
    text = _strip_comments(text)
    built = [m.group(1) for m in re.finditer(r"\bpxr_build_test\(\s*(\w+)", text)]
    run = {m.group(1) for reg in re.finditer(r"\bpxr_register_test\(([^)]*)\)", text)
           for m in re.finditer(r"/tests/(\w+)", reg.group(1))}
    return tuple(name for name in built if name not in run)


def parse_pxr_library(cmake: str) -> PxrLibrary:
    text = _strip_comments(cmake)
    match = re.search(r"\b(pxr_library|pxr_plugin)\(([^)]*)\)", text)
    if not match:
        raise UpstreamError("no pxr_library() or pxr_plugin() declaration found")
    tokens = match.group(2).split()
    name = tokens[0]
    sections = _sections(tokens[1:], f"pxr_library({name})")
    variables = _variables(text)

    def expand(entries: list[str]) -> list[str]:
        out = []
        for entry in entries:
            var = _VARIABLE.fullmatch(entry)
            if var and var.group(1) not in IGNORED_VARIABLES and var.group(1) in variables:
                out.extend(variables[var.group(1)])
            else:
                out.append(entry)
        return out

    expanded = {key: tuple(expand(values)) for key, values in sections.items()}
    has_python = any(expanded.get(key) for key in ("PYMODULE_CPPFILES", "PYMODULE_FILES", "PYTHON_CPPFILES"))
    return PxrLibrary(name, expanded.get("LIBRARIES", ()), has_python, expanded, parse_test_plugins(cmake),
                      parse_unused_tests(cmake), plugin=match.group(1) == "pxr_plugin")


def derive_deps(library: PxrLibrary, known: set[str]) -> Dependencies:
    pxr: list[str] = []
    tbb = False
    for entry in library.libraries:
        var = _VARIABLE.fullmatch(entry)
        if entry == "TBB::tbb":
            tbb = True
        elif var and var.group(1) in IGNORED_VARIABLES:
            continue
        elif entry in known:
            if entry not in pxr:
                pxr.append(entry)
        else:
            raise UpstreamError(f"pxr_library({library.name}): unrecognised LIBRARIES entry {entry!r}")
    return Dependencies(tuple(pxr), tbb)


def expected_deps(repo: Repo, derived: Dependencies) -> set[str]:
    deps = set(derived.pxr) | set(repo.extra_deps)
    if repo.has_python:
        deps.add("boost")
    return deps


def mirror_path(m: Manifest) -> Path:
    return m.state_dir / "cache" / "OpenUSD.git"


def ensure_mirror(m: Manifest) -> Path:
    path = mirror_path(m)
    if path.exists():
        gitutil.run(path, "fetch", "--quiet", "--prune", "--tags", "origin")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        gitutil.run(path.parent, "clone", "--quiet", "--mirror", m.upstream_url, str(path))
    return path


def filter_subtree(mirror: Path, tag: str, subtree: str, scratch_root: Path) -> Path:
    """Filter `subtree` at `tag` in a throwaway clone; the result is its `filtered` branch."""
    if not gitutil.rev(mirror, tag):
        raise UpstreamError(f"tag {tag} not found in the OpenUSD mirror")
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="filter-", dir=scratch_root))
    gitutil.run(scratch_root, "clone", "--quiet", "--no-checkout", str(mirror), str(scratch))
    gitutil.run(scratch, "branch", "--quiet", "filtered", f"{tag}^{{commit}}")
    # Without --no-ff, filter-repo can drop files a pruned merge brought in (usdGeom at v26.11.1).
    gitutil.run(scratch, "filter-repo", "--refs", "filtered", "--path", subtree,
                "--path-rename", f"{subtree}/:", "--no-ff", "--force")
    check_filtered(mirror, tag, subtree, scratch)
    return scratch


def check_filtered(mirror: Path, tag: str, subtree: str, scratch: Path) -> None:
    if gitutil.git(scratch, "rev-parse", "filtered^{tree}") != gitutil.git(mirror, "rev-parse", f"{tag}:{subtree}"):
        raise UpstreamError(f"the filtered history differs from {subtree} at {tag}; "
                            f"inspect {scratch} before retrying")


def import_filtered(repo: Path, scratch: Path, ref: str) -> str:
    gitutil.run(repo, "fetch", "--quiet", "--no-tags", str(scratch), f"+refs/heads/filtered:{ref}")
    shutil.rmtree(scratch)
    return gitutil.rev(repo, ref)
