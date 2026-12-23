"""Release tags, decided before publishing, and the GitHub Releases that announce them once published."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import UntwineError, github, gitutil, manifest
from .manifest import Manifest

Confirm = Callable[[list[str]], bool]

INDEXES = {"TestPyPI": "https://test.pypi.org", "PyPI": "https://pypi.org"}
CONAN_REMOTE = ("untwine", "https://conan.cloudsmith.io/untwine/conan/")
# The section of the release notes announce owns; everything outside it is kept as written.
SECTION_START = "<!-- untwine:publications -->"
SECTION_END = "<!-- /untwine:publications -->"


def distributions(clone: Path, sha: str) -> dict[str, str]:
    """{distribution name: version} of the pyproject files of commit sha, which must share a version."""
    found = {}
    for path in ("pyproject.toml", "pyproject-dev.toml"):
        text = gitutil.blob(clone, sha, path)
        if text is not None:
            project = tomllib.loads(text.decode())["project"]
            found[project["name"]] = project["version"]
    if not found:
        raise UntwineError(f"{sha[:12]} has neither pyproject.toml nor pyproject-dev.toml")
    if len(set(found.values())) > 1:
        raise UntwineError(f"the pyproject files of {sha[:12]} disagree on the version: {found}")
    return found


def tag_name(clone: Path, sha: str) -> str:
    """v<version>, after the pyproject files of commit sha."""
    return f"v{next(iter(distributions(clone, sha).values()))}"


def remote_tag(clone: Path, tag: str) -> tuple[str, str] | None:
    """(tag object, commit) of the tag on origin, or None if origin has no such tag."""
    out = gitutil.git(clone, "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    refs = dict(reversed(line.split("\t")) for line in out.splitlines())
    obj = refs.get(f"refs/tags/{tag}")
    return None if obj is None else (obj, refs.get(f"refs/tags/{tag}^{{}}", obj))


def on_index(index: str, name: str, version: str) -> bool:
    """Whether a Python package index has this version of the distribution."""
    url = f"{INDEXES[index]}/pypi/{name}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=60):
            return True
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise UntwineError(f"cannot ask {index} about {name} {version}: HTTP {error.code}") from None


def lock(m: Manifest, name: str, tag: str, versions: dict[str, str]) -> str | None:
    """Why the tag can no longer move, or None while it still can."""
    for index in INDEXES:
        for dist, version in versions.items():
            if on_index(index, dist, version):
                return f"{dist} {version} is on {index}"
    if github.release(github.slug(m, name), tag):
        return f"the {tag} GitHub Release is announced"
    return None


def tag_problem(m: Manifest, name: str, sha: str) -> str | None:
    """Why sha cannot get its release tag, or None if it already has it or can get it."""
    clone = m.repo_path(name)
    tag = tag_name(clone, sha)
    current = remote_tag(clone, tag)
    if current is None or current[1] == sha:
        return None
    reason = lock(m, name, tag, distributions(clone, sha))
    if reason:
        return f"{tag} names {current[1][:12]} and {reason}: bump the version"
    return None


def tag_refspecs(m: Manifest, name: str, sha: str) -> list[str]:
    """Create the annotated release tag of sha locally; return the push arguments that publish it."""
    clone = m.repo_path(name)
    tag = tag_name(clone, sha)
    current = remote_tag(clone, tag)
    gitutil.run(clone, "tag", "--force", "--annotate", "--message", f"{name} {tag[1:]}", tag, sha)
    # Lease on the tag object origin has now, so a concurrent move is not overwritten.
    return [f"--force-with-lease=refs/tags/{tag}:{current[0] if current else ''}", f"refs/tags/{tag}:refs/tags/{tag}"]


def tag_main(m: Manifest, name: str, *, confirm: Confirm) -> str | None:
    """Tag the tip of origin/main with its release tag, moving the tag while nothing locks it."""
    [repo] = manifest.selected(m, [name])
    clone = m.repo_path(repo.name)
    gitutil.run(clone, "fetch", "--quiet", "origin")
    sha = gitutil.rev(clone, "refs/remotes/origin/main")
    if gitutil.rev(clone, "main") != sha:
        raise UntwineError(f"{repo.name}: local main differs from origin/main; push or reset it first")
    tag = tag_name(clone, sha)
    current = remote_tag(clone, tag)
    if current and current[1] == sha:
        return None
    problem = tag_problem(m, repo.name, sha)
    if problem:
        raise UntwineError(f"{repo.name}: {problem}")
    moved = f" (moved from {current[1][:12]})" if current else ""
    if not confirm([f"{github.slug(m, repo.name)}: {tag} -> {sha[:12]}{moved}"]):
        return None
    gitutil.run(clone, "push", "--quiet", "origin", *tag_refspecs(m, repo.name, sha))
    return tag


def conan_reference(clone: Path, sha: str) -> str:
    """The Conan reference, with its recipe revision, that commit sha exports."""
    with tempfile.TemporaryDirectory(prefix="untwine-conan-") as tmp:
        source = Path(tmp) / "source"
        gitutil.run(clone, "worktree", "add", "--quiet", "--detach", str(source), sha)
        try:
            out = _conan(Path(tmp) / "home", "export", str(source), "--format=json")
        finally:
            gitutil.run(clone, "worktree", "remove", "--force", str(source))
    return json.loads(out)["reference"]


def on_conan_remote(reference: str) -> bool:
    """Whether Cloudsmith has this recipe revision; it allows anonymous reads."""
    with tempfile.TemporaryDirectory(prefix="untwine-conan-") as tmp:
        home = Path(tmp)
        _conan(home, "remote", "add", *CONAN_REMOTE)
        found = json.loads(_conan(home, "list", reference, "-r", CONAN_REMOTE[0], "--format=json"))
    name, revision = reference.split("#")
    return revision in found.get(CONAN_REMOTE[0], {}).get(name, {}).get("revisions", {})


def _conan(home: Path, *args: str) -> str:
    # A private Conan home, so the maintainer's cache and remotes are left alone.
    proc = subprocess.run(["conan", *args], capture_output=True, text=True, env={**os.environ, "CONAN_HOME": str(home)})
    if proc.returncode != 0:
        raise UntwineError(f"conan {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc.stdout


def published(clone: Path, sha: str) -> tuple[list[str], list[str]]:
    """(lines for the publications found, descriptions of those missing) of the commit sha."""
    found, missing = [], []
    for dist, version in sorted(distributions(clone, sha).items()):
        if on_index("PyPI", dist, version):
            found.append(f"- PyPI: [{dist} {version}](https://pypi.org/project/{dist}/{version}/)")
        else:
            missing.append(f"{dist} {version} on PyPI")
    if gitutil.blob(clone, sha, "conanfile.py") is not None:
        reference = conan_reference(clone, sha)
        if on_conan_remote(reference):
            found.append(f"- Conan: `{reference}`")
        else:
            missing.append(f"{reference} on Cloudsmith")
    return found, missing


def notes(clone: Path, sha: str) -> str:
    """The notes of a new Release: the OpenUSD release it is built from and the changes on top."""
    readme = (gitutil.blob(clone, sha, "README.md") or b"").decode()
    openusd = re.search(r"OpenUSD/releases/tag/(v[\d.]+)\)", readme)
    if not openusd:
        raise UntwineError(f"the README.md of {sha[:12]} does not link the OpenUSD release it is built from")
    url = f"https://github.com/PixarAnimationStudios/OpenUSD/releases/tag/{openusd[1]}"
    changes = gitutil.git(clone, "log", "--reverse", "--format=- %s", f"refs/remotes/origin/open-usd..{sha}")
    return f"Built from OpenUSD [{openusd[1]}]({url}).\n\nChanges on top of OpenUSD:\n\n{changes}\n"


def with_section(body: str, lines: list[str]) -> str:
    """Replace the section announce owns, or append it, keeping everything else as written."""
    section = "\n".join([SECTION_START, "### Published", "", *lines, SECTION_END])
    before, start, rest = body.partition(SECTION_START)
    _, end, after = rest.partition(SECTION_END)
    if start and end:
        return f"{before}{section}{after}"
    return f"{body.rstrip()}\n\n{section}\n"


def announce(m: Manifest, name: str, *, confirm: Confirm) -> bool:
    """Create, or update, the GitHub Release of the tag at the tip of origin/main."""
    [repo] = manifest.selected(m, [name])
    clone, slug = m.repo_path(repo.name), github.slug(m, repo.name)
    gitutil.run(clone, "fetch", "--quiet", "origin")
    sha = gitutil.rev(clone, "refs/remotes/origin/main")
    tag = tag_name(clone, sha)
    current = remote_tag(clone, tag)
    if current is None or current[1] != sha:
        raise UntwineError(f"{repo.name}: {tag} does not name origin/main ({sha[:12]}); run 'untwine tag {repo.name}'")
    found, missing = published(clone, sha)
    if not found:
        raise UntwineError(f"{repo.name}: nothing of {tag} is published yet")
    existing = github.release(slug, tag)
    lines = [f"{slug}: {'update' if existing else 'announce'} {tag} ({sha[:12]}) with:", *found]
    lines += [f"missing: {item}" for item in missing]
    if not confirm(lines):
        return False
    if existing:
        github.update_release(slug, existing["id"], with_section(existing.get("body") or "", found))
    else:
        github.create_release(slug, tag, with_section(notes(clone, sha), found))
    return True
