"""Post-replay steps: place new upstream files, check dependencies, bump versions, verify."""

from __future__ import annotations

from pathlib import Path

from . import gitutil, replay, state, transform, upstream, verify, versions
from .manifest import Manifest, Repo


def place_new_files(m: Manifest, repo: Repo, tag: str, worktree: Path,
                    pathmap: transform.PathMap) -> tuple[list[str], list[str]]:
    clone = m.repo_path(repo.name)
    new = gitutil.paths(clone, state.ref(tag, "upstream")) - gitutil.paths(clone, state.ref(tag, "old-open-usd"))
    present = gitutil.paths(worktree, "HEAD")
    items, placed = [], []
    for upstream_path in sorted(new):
        target, how = pathmap.standalone(upstream_path)
        if upstream_path in present and target != upstream_path:
            if target in present:
                raise replay.ReplayError(f"new upstream file {upstream_path} maps to {target}, which already exists")
            data = gitutil.blob(worktree, "HEAD", upstream_path)
            gitutil.run(worktree, "rm", "-q", "--", upstream_path)
            destination = worktree / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(transform.transform_bytes(data, repo.lib, special=repo.kind == "special"))
            gitutil.run(worktree, "add", "--", target)
        items.append(f"new upstream file {upstream_path} placed at {target} ({how}); register it in CMake if needed")
        placed.append(target)
    return items, placed


def _moved_directory(worktree: Path, commit: str, directory: str) -> str | None:
    """Where `commit` moves every file below `directory`, each keeping its relative path, or None."""
    prefix = directory + "/"
    before = [p for p in gitutil.paths(worktree, f"{commit}^") if p.startswith(prefix)]
    if not before or any(p.startswith(prefix) for p in gitutil.paths(worktree, commit)):
        return None
    fields = gitutil.git(worktree, "diff", "-M", "-l0", "--name-status", "-z", f"{commit}^", commit).split("\0")
    renames, i = {}, 0
    while i < len(fields) and fields[i]:
        if fields[i].startswith(("R", "C")):
            renames[fields[i + 1]] = fields[i + 2]
            i += 3
        else:
            i += 2
    destinations = set()
    for path in before:
        rel, moved = path[len(prefix):], renames.get(path)
        if moved is None or not moved.endswith("/" + rel):
            return None
        destinations.add(moved[:-len(rel) - 1])
    return destinations.pop() if len(destinations) == 1 else None


def follow_directory_moves(worktree: Path, base: str, placed: list[str]) -> list[str]:
    """Move placed files along with directories that later Untwine commits move whole, as fixups of those commits."""
    commits = gitutil.git(worktree, "rev-list", "--reverse", "--grep=^fixup! ", "--invert-grep", f"{base}..HEAD").split()
    present = gitutil.paths(worktree, "HEAD")
    current, items = {path: path for path in placed if path in present}, []
    for commit in commits[1:]:  # after Restructure
        moves = {}
        for directory in sorted({str(Path(p).parent) for p in current.values()}):
            destination = _moved_directory(worktree, commit, directory)
            if destination:
                moves.update({p: destination + p[len(directory):]
                              for p in current.values() if str(Path(p).parent) == directory})
        if not moves:
            continue
        for source, target in moves.items():
            (worktree / target).parent.mkdir(parents=True, exist_ok=True)
            gitutil.run(worktree, "mv", "--", source, target)
        gitutil.run(worktree, "commit", "--quiet", f"--fixup={commit}")
        subject = gitutil.git(worktree, "log", "-1", "--format=%s", commit)
        items += [f"new upstream file {s} moved to {t} with '{subject}', which moves its directory" for s, t in moves.items()]
        current = {k: moves.get(v, v) for k, v in current.items()}
    return items


def dependency_items(m: Manifest, repo: Repo, tag: str) -> tuple[list[str], list[str]]:
    clone = m.repo_path(repo.name)
    known = {r.lib for r in m.libraries()}

    def derive(revision: str):
        data = gitutil.blob(clone, revision, "CMakeLists.txt")
        return None if data is None else upstream.derive_deps(upstream.parse_pxr_library(data.decode()), known)

    old, new = derive(state.ref(tag, "old-open-usd")), derive(state.ref(tag, "upstream"))
    if new is None:
        return ["upstream CMakeLists.txt not found; cannot check dependencies"], []
    review = []
    if old and (set(old.pxr), old.tbb) != (set(new.pxr), new.tbb):
        review.append(f"upstream dependencies changed: {sorted(old.pxr)} -> {sorted(new.pxr)}, TBB {old.tbb} -> {new.tbb}")
    expected = upstream.expected_deps(repo, new)
    attention = []
    if expected != set(repo.deps):
        attention.append(f"upstream {tag} implies deps {sorted(expected)} but untwine.toml declares "
                         f"{sorted(repo.deps)}; update the manifest and the repository's CMake, Conan, "
                         "pxr.h.in, and pyproject declarations")
    return attention, review


def _fixup(worktree: Path, base: str, subject: str) -> None:
    target = verify.find_commit(worktree, base, "HEAD", subject)
    gitutil.run(worktree, "commit", "--quiet", f"--fixup={target}")


def _squash_and_annotate(worktree: Path, clone: Path, tag: str, base: str) -> tuple[list[str], list[str]]:
    """Fold fixups, then re-attach notes by position from the anchored commits; returns (problems, new commits)."""
    anchor = state.anchor(clone, tag)
    anchored = gitutil.git(clone, "rev-list", "--reverse", f"{base}..{anchor}").split()
    notes = [state.read_note(clone, tag, c) for c in anchored]
    while notes and notes[-1] is None:  # new commits a previous finalize kept may be folded or dropped
        notes.pop()
    anchored = anchored[:len(notes)]
    subjects = gitutil.git(worktree, "log", "--reverse", "--format=%s", f"{base}..HEAD").splitlines()
    if any(s.startswith(("fixup! ", "amend! ", "squash! ")) for s in subjects):
        # Placed files already follow our directory moves; git's guesses would conflict.
        proc = gitutil.run(worktree, "-c", "merge.directoryRenames=false", "rebase", "--quiet", "--interactive",
                           "--autosquash", base, check=False)
        if proc.returncode != 0:
            gitutil.run(worktree, "rebase", "--abort", check=False)
            return ["autosquash failed and was aborted: a fixup conflicts with a later commit; "
                    "rework the fixups in the worktree so they fold cleanly, then sync again: "
                    + (proc.stderr or proc.stdout).decode(errors="replace").strip().splitlines()[-1]], []
    commits = gitutil.git(worktree, "rev-list", "--reverse", f"{base}..HEAD").split()
    subject = lambda repo, c: gitutil.git(repo, "log", "-1", "--format=%s", c)
    # New focused commits may only follow the replayed ones, so notes still match by position.
    if len(commits) < len(notes) or any(subject(worktree, c) != subject(clone, a) for c, a in zip(commits, anchored)):
        return [f"expected the {len(notes)} replayed commits first on the sync branch after folding fixups, "
                "with new commits only after them; edit existing commits with `git commit --fixup=<target>`"], []
    for commit, note in zip(commits, notes):
        if note:
            state.write_note(clone, tag, commit, note)
    return [], commits[len(notes):]


def _resolution_items(clone: Path, tag: str) -> list[str]:
    items = []
    sources = state.source_commits(clone, tag)
    for source, (_, note) in sorted(state.replayed_map(clone, tag, sources).items(), key=lambda kv: sources.index(kv[0])):
        subject = gitutil.git(clone, "log", "-1", "--format=%s", source)
        files = ", ".join(note.files)
        if note.kept:
            items.append(f"upstream changed {', '.join(note.kept)}, which '{subject}' deletes; kept deleted")
        if note.resolution == "auto" and note.files:
            items.append(f"auto-resolved {files} in '{subject}': each file was exactly transform(old upstream) "
                         "and is now transform(new upstream)")
        elif note.resolution == "manual":
            items.append(f"manually resolved {files} in '{subject}'")
        elif note.resolution == "empty":
            items.append(f"'{subject}' became empty and was skipped: confirm upstream contains the change")
    return items


def finalize(m: Manifest, repo: Repo, tag: str) -> None:
    clone, worktree = m.repo_path(repo.name), state.worktree_path(m, tag, repo.name)
    base = state.sync_open_usd(tag)
    attention: list[str] = []
    review: list[str] = []
    placed_items, placed = place_new_files(m, repo, tag, worktree, replay.path_map(m, repo, tag))
    review += placed_items
    if not gitutil.ok(worktree, "diff", "--cached", "--quiet"):
        _fixup(worktree, base, verify.RESTRUCTURE.format(lib=repo.lib))
    review += follow_directory_moves(worktree, base, placed)
    if repo.kind == "library":
        extra_attention, extra_review = dependency_items(m, repo, tag)
        attention += extra_attention
        review += extra_review
    changed = versions.bump(worktree, m.openusd, tag)
    if changed:
        gitutil.run(worktree, "add", "--", *changed)
        _fixup(worktree, base, verify.CONFIG)
    if m.openusd != tag:
        attention += [f"old version string left: {line}" for line in versions.leftovers(worktree, m.openusd)]
    structure, added = _squash_and_annotate(worktree, clone, tag, base)
    if structure:
        state.write_json(clone, tag, "review", {"attention": attention + structure, "review": review})
        return
    review += [f"new commit '{gitutil.git(worktree, 'log', '-1', '--format=%s', c)}': review it" for c in added]
    review += _resolution_items(clone, tag)
    attention += [f"verify: {f.check}: {f.message}" for f in verify.run_checks(worktree, m, repo, base=base)]
    state.write_json(clone, tag, "review", {"attention": attention, "review": review})
    gitutil.run(clone, "update-ref", state.ref(tag, "finalized"), gitutil.rev(worktree, "HEAD"))
