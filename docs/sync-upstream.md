# Sync to a newer OpenUSD release

1. `./untwine sync v26.11`. Preflight refuses dirty clones or clones whose
   `main`/`open-usd` differ from `origin`. Every repository is synced in
   `.untwine/work/v26.11/<repo>`; your clones are not touched.
   The new `open-usd` must descend from the old one, with one exception:
   up to v26.08 OpenUSD released through a `Merge release` commit on a
   `release` branch, which later releases no longer descend from. Such a tip
   is accepted when its `dev` parent is in the new history with the same tree;
   `open-usd` then moves to the filtered release without fast-forwarding.
2. `./untwine status` and `./untwine status <repo>` for each repository that
   is not `verified`. `./untwine serve` keeps the same report open in a
   browser and updates it as sync, finalize, CI and promote move on:
   * **Stopped conflict.** Fix the listed files in the worktree using
     [`source-transformations.md`](source-transformations.md): rebuild the
     file from the new upstream content plus the standard transformations,
     then reapply the intentional fix. `git add` them, then
     `./untwine resolve <repo>`.
     Upstream edits to a file our commit deletes (Restructure dropping a
     tool we do not ship) never stop the replay: the file stays deleted and
     the edit is listed for review.
   * **Dependency change.** Update `untwine.toml` and the repository's CMake,
     installed config, Conan, `pxr.h.in`, and pyproject together (see
     [`namespaces.md`](namespaces.md)), as `git commit --fixup=<owning commit>`
     in the worktree, then rerun `./untwine sync v26.11 <repo>`.
   * **Verify failure.** Fix it in the worktree with
     `git commit --fixup=<owning commit>` and rerun sync.
   Edit the sync branch with fixup commits; finalize folds them. A genuine
   source fix worth contributing upstream goes in a new focused commit
   after the replayed ones (see [`history.md`](history.md)); finalize lists
   it for review and refuses any other change to the commit structure.
3. Review the "For review" items: register new upstream files in CMake
   (fixup of `Add minimal release configuration.`), confirm empty commits.
   New upstream files are placed where Restructure moves their siblings;
   when a later Untwine commit moves that whole directory (sdf's test data
   into `test/data/`), the file follows in a fixup of that commit.
4. Review each repository with `./untwine status <repo> --diff`: the commit
   mapping, the range diff of Untwine commits, and the version changes.
5. Release one repository at a time, in level order, never in bulk: CI
   builds against the Conan packages of the `pxr-*` dependencies, so each
   must be published at the new version before its dependents run CI.
   * `./untwine push-ci <repo>` pushes the sync branch and runs the CI
     workflows on it: CI tests the exact commits that `main` will become.
     It refuses until the dependencies are promoted, and asks whether they
     are published. `open-usd` is not pushed: it is the filtered upstream
     history, which promote pushes as is.
   * `./untwine promote <repo>` moves `main` and `open-usd` once that CI
     passed.
   * Publish the repository yourself (`conan.yml`, then `pypi.yml` once you
     are sure: PyPI never lets a version be replaced) before pushing its
     dependents. Wait for `conan.yml`'s upload job to finish, not just its
     builds: a dependent dispatched earlier builds against the previous
     recipe, and its binaries get package IDs that consumers never ask for.
6. When the last repository is promoted, commit `releases/v26.11.md` and the
   updated `untwine.toml`.
