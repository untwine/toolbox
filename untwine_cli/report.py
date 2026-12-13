"""Views of a release: cross-repo table and per-repo detail."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil, manifest, state
from .manifest import Manifest

CI_MARKS = {"pass": "✓", "fail": "✗", "pending": "…", "none": "–", None: "–"}


@dataclass(frozen=True)
class Row:
    source: str | None
    subject: str
    new: str | None
    resolution: str
    files: tuple[str, ...]


@dataclass
class RepoReport:
    name: str
    level: int
    status: state.LocalStatus
    upstream_commits: list[str]
    rows: list[Row]
    changed_files: int | None
    checks: str | None = None
    waiting: list[str] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts = {"clean": 0, "auto": 0, "manual": 0, "empty": 0, "pending": 0}
        for row in self.rows:
            counts[row.resolution] = counts.get(row.resolution, 0) + 1
        return counts

    @property
    def display_state(self) -> str:
        return "pushed" if self.status.state == "verified" and self.checks is not None else self.status.state


def collect(m: Manifest, tag: str, name: str, *, use_github: bool = False) -> RepoReport:
    clone = m.repo_path(name)
    status = state.local_status(m, tag, name)
    commits: list[str] = []
    rows: list[Row] = []
    changed = None
    if status.sources or gitutil.ref_exists(clone, state.ref(tag, "upstream")):
        old_usd, up = state.ref(tag, "old-open-usd"), state.ref(tag, "upstream")
        if gitutil.ref_exists(clone, up):
            commits = gitutil.git(clone, "log", "--format=%h %s", f"{old_usd}..{up}").splitlines()
        for source in status.sources:
            new, note = status.replayed.get(source, (None, None))
            rows.append(Row(source, gitutil.git(clone, "log", "-1", "--format=%s", source), new,
                            note.resolution if note else "pending", note.files if note else ()))
        base = state.open_usd_tip(clone, tag)
        if status.tip and base and status.state in ("verified", "promoted"):
            replayed = {new for new, _ in status.replayed.values()}
            for sha in gitutil.git(clone, "rev-list", "--reverse", f"{base}..{status.tip}").split():
                if sha not in replayed:
                    rows.append(Row(None, gitutil.git(clone, "log", "-1", "--format=%s", sha), sha, "new", ()))
    if status.tip:
        changed = len(gitutil.git(clone, "diff", "--name-only", state.ref(tag, "old-main"), status.tip).splitlines())
    result = RepoReport(name, manifest.level_map(m)[name], status, commits, rows, changed)
    for dep in map(manifest.package, (*m.repos[name].deps, *m.repos[name].test_deps)):
        dep_clone = m.repo_path(dep)
        if (dep_clone.is_dir() and gitutil.ref_exists(dep_clone, state.ref(tag, "old-main"))
                and not gitutil.ref_exists(dep_clone, state.ref(tag, "promoted"))):
            result.waiting.append(dep)
    if use_github and status.state in ("verified", "promoted"):
        from . import release
        result.checks = release.ci_state(m, tag, name)
    return result


def table(m: Manifest, tag: str, reports: list[RepoReport]) -> str:
    ready = sum(r.display_state in ("verified", "pushed", "promoted") for r in reports)
    lines = [f"{m.openusd + ' → ' + tag:<60}{ready} of {len(reports)} ready",
             f"{'lvl':<4} {'repo':<11} {'status':<16} {'upstream':>8}  {'ours (clean/auto/manual/empty)':<31} "
             f"{'files':>5}  {'flag':<12} CI"]
    for r in reports:
        c = r.counts
        ours = f"{len(r.rows)} ({c['clean']}/{c['auto']}/{c['manual']}/{c['empty']})"
        flag = "conflict" if r.status.pending else (f"{len(r.status.attention)} issue(s)" if r.status.attention else "")
        if not flag and r.checks in ("fail", "pending") and r.waiting:
            flag = f"waits {r.waiting[0]}"
        files = "–" if r.changed_files is None else str(r.changed_files)
        lines.append(f"{r.level:<4} {r.name:<11} {r.display_state:<16} {'+' + str(len(r.upstream_commits)):>8}  "
                     f"{ours:<31} {files:>5}  {flag:<12} {CI_MARKS[r.checks]}")
    return "\n".join(lines)


def detail(r: RepoReport, m: Manifest, tag: str, *, diffs: bool = False) -> str:
    status = r.status
    out = [f"{r.name}: {r.display_state} (level {r.level})", "", f"Upstream commits ({len(r.upstream_commits)}):"]
    out += [f"  {c}" for c in r.upstream_commits[:50]]
    if len(r.upstream_commits) > 50:
        out.append(f"  … and {len(r.upstream_commits) - 50} more")
    out += ["", "Untwine commits:"]
    for row in r.rows:
        files = f"  [{', '.join(row.files)}]" if row.files else ""
        out.append(f"  {(row.source or '-')[:12]:<12} -> {(row.new or '-')[:12]:<12} {row.resolution:<8} {row.subject}{files}")
    if status.pending:
        out += ["", f"Stopped conflict in {status.pending['source'][:12]}:"]
        out += [f"  needs resolution: {p}" for p in status.pending["manual"]]
        out += [f"  auto-resolved:    {p}" for p in status.pending["auto"]]
        out += [f"  kept deleted:     {p}" for p in status.pending.get("kept", [])]
        out.append(f"  fix the files in {state.worktree_path(m, tag, r.name)}, `git add` them, "
                   f"then run: untwine resolve {r.name}")
    if status.attention:
        out += ["", "Needs attention:", *[f"  - {a}" for a in status.attention]]
    if status.review:
        out += ["", "For review:", *[f"  - {i}" for i in status.review]]
    if r.changed_files is not None:
        out += ["", f"Files changed relative to the old main: {r.changed_files}"]
    if diffs and status.tip:
        clone = m.repo_path(r.name)
        out += ["", "Range diff of Untwine commits:", range_diff(clone, tag), "", "Version changes:", version_diff(clone, tag)]
    return "\n".join(out)


def range_diff(clone: Path, tag: str) -> str:
    return gitutil.git(clone, "range-diff", "--no-color",
                       f"{state.ref(tag, 'old-open-usd')}..{state.ref(tag, 'old-main')}",
                       f"{state.open_usd_tip(clone, tag)}..{state.sync_tip(clone, tag)}")


def version_diff(clone: Path, tag: str) -> str:
    return gitutil.git(clone, "diff", "--no-color", state.ref(tag, "old-main"), state.sync_tip(clone, tag), "--",
                       "CMakeLists.txt", "cmake", "conanfile.py", "pyproject.toml", "pyproject-dev.toml", "README.md")
