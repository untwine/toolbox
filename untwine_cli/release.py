"""Remote steps of a release, one repository at a time: push-ci and promote."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from . import UntwineError, github, gitutil, manifest, report, state, tags, verify
from .manifest import Manifest

Confirm = Callable[[list[str]], bool]


def _assert_no_ai_attribution(m: Manifest, tag: str, repo: manifest.Repo) -> None:
    clone = m.repo_path(repo.name)
    findings = [f for f in verify.check_history(clone, repo, state.sync_open_usd(tag), state.sync_branch(tag))
                if f.check == "ai-attribution"]
    if findings:
        raise UntwineError(f"{repo.name}: AI attribution in commits: " + "; ".join(f.message for f in findings))


CI_WORKFLOWS = ("linux.yml", "macos.yml", "windows.yml")


def ci_workflows(m: Manifest, tag: str, name: str) -> list[str]:
    paths = gitutil.paths(m.repo_path(name), state.sync_tip(m.repo_path(name), tag))
    return [w for w in CI_WORKFLOWS if f".github/workflows/{w}" in paths]


def ci_state(m: Manifest, tag: str, name: str) -> str | None:
    """CI of the pushed sync tip: None until push-ci, 'pass' when the repository has no CI workflow."""
    clone = m.repo_path(name)
    tip = state.sync_tip(clone, tag)
    if not tip or gitutil.rev(clone, state.ref(tag, "pushed-main")) != tip:
        return None
    states = {github.run_state(github.slug(m, name), w, tip) for w in ci_workflows(m, tag, name)}
    for result in ("fail", "pending", "none"):
        if result in states:
            return result
    return "pass"


def _unpromoted_deps(m: Manifest, tag: str, repo: manifest.Repo) -> list[str]:
    names = [manifest.package(dep) for dep in (*repo.deps, *repo.test_deps)]
    return [n for n in names if _in_release(m, tag, n) and not gitutil.ref_exists(m.repo_path(n), state.ref(tag, "promoted"))]


def push_ci(m: Manifest, tag: str, name: str, *, confirm: Confirm) -> list[str]:
    """Push one repository's sync branch and run its CI there; returns the workflows started."""
    [repo] = manifest.selected(m, [name])
    clone = m.repo_path(repo.name)
    status = state.local_status(m, tag, repo.name)
    if status.state != "verified":
        raise UntwineError(f"{repo.name}: only a verified repository can be pushed (status is {status.state})")
    _assert_no_ai_attribution(m, tag, repo)
    waiting = _unpromoted_deps(m, tag, repo)
    if waiting:
        raise UntwineError(f"{repo.name}: promote and publish {', '.join(waiting)} first")
    branch, new, old, recorded = _push(m, tag, repo.name)
    workflows = ci_workflows(m, tag, repo.name)
    lines = [f"{github.slug(m, repo.name)}: {branch} {(old or 'new')[:12]} -> {new[:12]}, then run "
             + (", ".join(workflows) or "no CI workflow")]
    deps = [p for p in map(manifest.package, (*repo.deps, *repo.test_deps)) if _in_release(m, tag, p)]
    if deps and workflows:
        lines.append(f"CI builds against the Conan packages of {', '.join(deps)}: "
                     f"are they published at {manifest.version_forms(tag)[1]}?")
    if not confirm(lines):
        return []
    proc = gitutil.run(clone, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{old or ''}",
                       "origin", f"{new}:refs/heads/{branch}", check=False)
    if proc.returncode != 0:
        raise UntwineError(f"{repo.name}: the remote sync branch changed since the last push-ci; "
                           "fetch and review it before pushing again: " + proc.stderr.decode(errors="replace").strip())
    gitutil.run(clone, "update-ref", recorded, new)
    for workflow in workflows:
        github.dispatch(github.slug(m, repo.name), workflow, branch)
    return workflows


def _push(m: Manifest, tag: str, name: str) -> tuple[str, str, str | None, str]:
    """(branch, local sha, sha last pushed by push-ci, ref recording it) for the sync branch.

    The filtered open-usd history needs no review; promote pushes it straight to open-usd.
    """
    clone, branch, recorded = m.repo_path(name), state.sync_branch(tag), state.ref(tag, "pushed-main")
    return branch, gitutil.rev(clone, branch), gitutil.rev(clone, recorded), recorded


def _in_release(m: Manifest, tag: str, name: str) -> bool:
    clone = m.repo_path(name)
    return clone.is_dir() and gitutil.ref_exists(clone, state.ref(tag, "old-main"))


def promote_problem(m: Manifest, tag: str, repo: manifest.Repo) -> str | None:
    clone = m.repo_path(repo.name)
    status = state.local_status(m, tag, repo.name)
    if status.state == "promoted":
        return "already promoted"
    if status.state != "verified":
        return f"status is {status.state}"
    waiting = _unpromoted_deps(m, tag, repo)
    if waiting:
        return f"dependency {waiting[0]} is not promoted yet"
    checks = ci_state(m, tag, repo.name)
    if checks is None:
        return "the sync branch is not pushed at its current tip; run push-ci"
    if checks != "pass":
        return f"CI is {checks}"
    gitutil.run(clone, "fetch", "--quiet", "origin")
    for name, branch in (("old-main", "main"), ("old-open-usd", "open-usd")):
        recorded = gitutil.rev(clone, state.ref(tag, name))
        if gitutil.rev(clone, f"refs/remotes/origin/{branch}") != recorded:
            return f"origin/{branch} moved since this release started"
        if gitutil.rev(clone, f"refs/heads/{branch}") != recorded:
            return f"local {branch} has commits that are not in the recorded tip; push or drop them first"
    return tags.tag_problem(m, repo.name, gitutil.rev(clone, state.sync_branch(tag)))


def _promote_one(m: Manifest, tag: str, repo: manifest.Repo) -> None:
    clone = m.repo_path(repo.name)
    tip, usd = gitutil.rev(clone, state.sync_branch(tag)), gitutil.rev(clone, state.sync_open_usd(tag))
    old_main, old_usd = gitutil.rev(clone, state.ref(tag, "old-main")), gitutil.rev(clone, state.ref(tag, "old-open-usd"))
    snapshot = m.state_dir / "releases" / tag
    snapshot.mkdir(parents=True, exist_ok=True)
    (snapshot / f"{repo.name}.md").write_text(report.detail(report.collect(m, tag, repo.name), m, tag) + "\n")
    # The release tag goes out with main, so every promoted tip is tagged before anything is published.
    lease, tag_ref = tags.tag_refspecs(m, repo.name, tip)
    gitutil.run(clone, "push", "--quiet", "--atomic",
                f"--force-with-lease=refs/heads/main:{old_main}", f"--force-with-lease=refs/heads/open-usd:{old_usd}", lease,
                "origin", f"{tip}:refs/heads/main", f"{usd}:refs/heads/open-usd", tag_ref)
    gitutil.run(clone, "update-ref", state.ref(tag, "promoted-open-usd"), usd)
    gitutil.run(clone, "update-ref", state.ref(tag, "promoted"), tip)


def _complete(m: Manifest, tag: str, repo: manifest.Repo) -> None:
    """Idempotent cleanup after the main push: local clone first, then the remote sync branches."""
    clone = m.repo_path(repo.name)
    tip, usd = gitutil.rev(clone, state.ref(tag, "promoted")), gitutil.rev(clone, state.ref(tag, "promoted-open-usd"))
    worktree = state.worktree_path(m, tag, repo.name)
    if worktree.exists():
        gitutil.run(clone, "worktree", "remove", "--force", str(worktree))
    gitutil.run(clone, "worktree", "prune")
    head = gitutil.run(clone, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.decode().strip()
    for branch, sha, old in (("main", tip, "old-main"), ("open-usd", usd, "old-open-usd")):
        current, recorded = gitutil.rev(clone, f"refs/heads/{branch}"), gitutil.rev(clone, state.ref(tag, old))
        if current == sha:
            continue
        if current != recorded:
            raise UntwineError(f"local {branch} has commits that are not in the promoted history; update it by hand")
        if head == branch:
            gitutil.run(clone, "reset", "--quiet", "--keep", sha)
        else:
            gitutil.run(clone, "update-ref", f"refs/heads/{branch}", sha, recorded)
    for branch in (state.sync_branch(tag), state.sync_open_usd(tag)):
        gitutil.run(clone, "branch", "-D", branch, check=False)
    out = gitutil.git(clone, "ls-remote", "--heads", "origin", state.sync_branch(tag), state.sync_open_usd(tag))
    remote = [line.split("\t", 1)[1] for line in out.splitlines()]
    if remote:
        gitutil.run(clone, "push", "--quiet", "origin", "--delete", *remote)
    gitutil.run(clone, "fetch", "--quiet", "--prune", "origin")
    gitutil.run(clone, "update-ref", state.ref(tag, "completed"), tip)


def _try_complete(m: Manifest, tag: str, repo: manifest.Repo, out: Callable[[str], None]) -> None:
    try:
        _complete(m, tag, repo)
    except UntwineError as exc:
        out(f"{repo.name}: promoted, but cleanup failed: {exc}; fix it and rerun promote")


def write_release(m: Manifest, tag: str) -> Path:
    snapshot = m.state_dir / "releases" / tag
    order = [n for level in manifest.levels(m) for n in level]
    sections = [(snapshot / f"{n}.md").read_text() for n in order if (snapshot / f"{n}.md").is_file()]
    target = m.path.parent / "releases" / f"{tag}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"# OpenUSD {tag}\n\nSynced from {m.openusd}.\n\n" + "\n".join(f"```text\n{s}```\n" for s in sections))
    text = m.path.read_text()
    m.path.write_text(re.sub(r'(?m)^openusd = "v\d\d\.\d\d(?:\.\d+)?"$', f'openusd = "{tag}"', text, count=1))
    return target


def promote(m: Manifest, tag: str, name: str, *, confirm: Confirm, out: Callable[[str], None] = print) -> bool:
    """Move one repository's main and open-usd to its sync branches once its CI passed."""
    [repo] = manifest.selected(m, [name])
    clone = m.repo_path(repo.name)
    if not _in_release(m, tag, repo.name):
        raise UntwineError(f"{repo.name} is not part of the {tag} release")
    if gitutil.ref_exists(clone, state.ref(tag, "promoted")) and not gitutil.ref_exists(clone, state.ref(tag, "completed")):
        _try_complete(m, tag, repo, out)
    problem = promote_problem(m, tag, repo)
    if problem:
        out(f"skip {repo.name}: {problem}")
        return False
    tip = gitutil.rev(clone, state.sync_branch(tag))
    lines = [f"{github.slug(m, repo.name)}: main -> {tip[:12]}, "
             f"open-usd -> {gitutil.rev(clone, state.sync_open_usd(tag))[:12]}, "
             f"{tags.tag_name(clone, tip)} -> {tip[:12]} (force-with-lease on the recorded tips)"]
    if not confirm(lines):
        return False
    _promote_one(m, tag, repo)
    _try_complete(m, tag, repo, out)
    members = [r.name for r in m.libraries() if _in_release(m, tag, r.name)]
    if all(gitutil.ref_exists(m.repo_path(n), state.ref(tag, "promoted")) for n in members):
        out(f"release complete: wrote {write_release(m, tag)} and recorded {tag} in untwine.toml; commit both")
        work = m.state_dir / "work" / tag
        if work.is_dir() and not any(work.iterdir()):
            work.rmdir()
    return True
