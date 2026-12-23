# Shared CI workflows and release tags

## Problem

Every pxr-* repository carries its own copy of the test, wheel and Conan
workflows, the wheel smoke test and the release-tag action. Changing any of
them means folding the change into all 33 configuration commits and pushing
every repository again, which restarts every CI. The copies also drift:
pxr-kind's `pypi.yml` lost its top-level `permissions: contents: read`, so
its build jobs ran with a write token, and `verify` did not notice.

Release tags, created by the workflows after each publication, have their
own problems. Up to three publications of a version (the PyPI wheel, the
`-dev` wheel and Conan) edit one GitHub Release, so they must be serialized.
The Release is announced with whatever the first publication wrote. And the
tag only records, after the fact, which commit a workflow happened to build.

## Design

### Shared workflows

The workflow bodies move to a separate public repository,
[untwine/gh-actions](https://github.com/untwine/gh-actions), as reusable
workflows (`on: workflow_call`). Each repository keeps thin callers with its
triggers, permissions and a few inputs, calling `untwine/gh-actions/...@v1`.
The toolbox keeps the caller templates, which `add` writes and `verify`
checks.

| gh-actions file | Called by | Inputs |
|---|---|---|
| `.github/workflows/test-{linux,macos,windows}.yml` | `{linux,macos,windows}.yml` | `python` |
| `.github/workflows/publish-pypi.yml` | `pypi.yml` | `dev`, `vendor` |
| `.github/workflows/publish-conan.yml` | `conan.yml` | `python` |
| `pypi/upload` | the upload job of `pypi.yml` | `repository`: `testpypi` or `pypi` |
| `check-tag` | `publish-pypi.yml`, `publish-conan.yml` | none |
| `conan/python`, `pypi/cibw-build` | `publish-conan.yml`, `publish-pypi.yml` | `python` (Conan only) |
| `conan/setup` | the shared test workflows, `conan/package`, `conan/upload` | `packages` |
| `conan/package` | the build job of `publish-conan.yml` | `package`, `python`, `id` |
| `conan/upload` | the upload job of `publish-conan.yml` | `package`, `username`, `api-key` |
| `scripts/check_wheel.py` | `publish-pypi.yml` | |

GitHub only finds reusable workflows in `.github/workflows/`; the actions and
the smoke test live at the root.

The test callers ignore pushes that only change `.github/` (`paths-ignore`),
so editing the callers, or removing the copies they replace, does not restart
every CI; nothing the tests build or run lives there. A push that also
changes anything else still runs, and `workflow_dispatch` runs them by hand.

A separate repository rather than a toolbox folder keeps the canary off
toolbox pushes, which are mostly unrelated CLI work, keeps what every release
trusts small enough to audit, and lets its tags and `main` be locked without
affecting the toolbox.

`python` is `none`, `optional` or `required`, as in `untwine.toml`.
`workflow_call` has no choice type, so a guard step fails the run on any other
value, before anything is built. The Python versions are not an input: no
repository needs its own list, so they are written once in
`scripts/python_versions.py`, wheels for 3.9 to 3.14, as published
today (cibuildwheel selects `cp<v>-*` and `cp<v>t-*`, so free-threaded 3.14t
stays), and Conan packages for 3.10 to 3.14. The explicit selector replaces
`CIBW_SKIP`, so pxr-arch and pxr-boost no longer build CPython 3.15
pre-release wheels. `vendor` keeps cibuildwheel's default repair for those
two, which have no pxr-* dependency. Every other repository uses the
defaults. pxr-tbb (oneTBB setup action) and pxr-pegtl (sdist-only release)
keep their own workflows.

Each repository's `pypi.yml` keeps its upload job: PyPI's trusted publishing
cannot run from a reusable workflow (warehouse#11096). The job holds only what
the OIDC token is checked against, the `release` environment and
`id-token: write`, and one `pypi/upload` step: a composite action runs in the
caller's job, so the token still names the caller's `pypi.yml`, and the
download, the index URL and the PEP 740 attestations live in gh-actions.
Conan uploads use a secret, so they run in the shared `publish-conan.yml`,
with the caller's `release` environment and only the `CLOUDSMITH_API_KEY`
organization secret, passed explicitly rather than with `secrets: inherit`. A
repository's `conan.yml` is a single call. No workflow needs write access to
the repository.

### The gh-actions version

Callers use the `v1` tag, moved only once the canary passes. Changing the
CI of every repository is then a tag move, with no repository commit and no
CI restart. Rulesets restrict `v*` tags and pushes to `main` to the
repository's administrator.

Inside a reusable workflow the `github` context describes the caller, so
each job that uses an action or script of gh-actions checks out the folders
it needs from `job.workflow_repository` at `job.workflow_sha`, the commit its
own workflow runs from, into `.untwine-ci` inside the project (cibuildwheel
copies only the project into its Linux container; the Conan recipes export
explicit paths, so the folder never reaches a recipe revision). The checkout
is skipped if GitHub gives no commit, so the next step fails rather than run
another version. Re-running failed jobs reuses the first attempt's commit.

### Release tags

A release tag is `v<version>`, after the version of the commit's pyproject
files (`v26.11.2`; pxr-tbb `v2023.1.0.1`). It is an annotated tag, decided
before anything is published, and created by the toolbox, not by the
workflows:

* `promote` tags the promoted tip of each repository and pushes the tag
  atomically with `main`.
* `untwine tag <repo>` tags the tip of `main` after a re-release bump folded
  into the configuration commit, and pushes it after confirmation.

A tag may move to a rewritten commit, with `--force-with-lease` on the tag,
until either of these locks it:

| Event | Why it locks the tag |
|---|---|
| The version is on TestPyPI or PyPI | neither index ever accepts the same version again |
| The GitHub Release is announced | the notes, and the watchers' notification, describe that commit |

`untwine tag` checks both and refuses to move a locked tag: bump the version
instead. A Conan publication does not lock the tag: Cloudsmith keeps every
recipe revision of a version, so a fix republishes the same Conan version
with a new revision.

### Publishing requires the tag

`check-tag`, with no inputs, runs in the first job of `publish-pypi.yml`
(on TestPyPI and PyPI alike; skipped only when the canary builds another
repository) and `publish-conan.yml`. It
reads the version from the pyproject files of `GITHUB_SHA` with `git show`,
fails if they disagree, and fails before anything is built unless `v<version>`
names `GITHUB_SHA`, following annotated tags to their commit. Every
publication therefore comes from a tagged commit. It is a short Python
script (`scripts/check_tag.py`, tested in gh-actions' `tests/`) that only
reads.

### Announcing a release

`untwine announce <repo>` creates the GitHub Release of the tag at the tip of
`main`, when the maintainer decides every publication is done. It:

* lists what the tagged commit declares: each distribution of its pyproject
  files, and Conan if it has a `conanfile.py`;
* asks the registries what is published: PyPI's JSON API for each
  distribution at the version, and, for Conan, the recipe revision of the
  tagged commit (`conan export` in a worktree of the tag) on Cloudsmith,
  which allows anonymous reads;
* shows what it found and what is missing, and asks for confirmation;
* creates the Release with `make_latest: legacy`, so a backported fix does
  not become "Latest", and the notes: the OpenUSD release the commit's README
  links, the commits between `open-usd` and the tag, and a "Published" list
  linking each PyPI version and giving the full Conan reference with its
  revision.

The "Published" list sits between two HTML comments, invisible once rendered.
Announcing again (after a missing publication arrives) rewrites only that
section and keeps anything written by hand around it; it sends no new
notification.

Only one command ever writes a Release, run by the maintainer, so no
concurrency control is needed. Watchers are notified once, with the full
notes. The Conan version follows the OpenUSD release (`26.11`) across patch
re-releases, so the recipe revision, not the version, ties a Conan package to
its tag.

### Testing gh-actions changes

gh-actions' `canary.yml` runs on every push there: the test workflows
against pxr-arch (no Python) and pxr-tf (Python bindings) on Linux, macOS
and Windows, which covers every path they take (`required` builds the tests
as `optional` does), the wheel workflow against pxr-arch (both wheels) and
pxr-tf, and `conan/package` on pxr-arch. It uploads nothing. The
upload is exercised by a TestPyPI release of pxr-arch, which also shows that
trusted publishing works through `pypi/upload`.

### `verify` and `add`

`verify` checks that each repository's callers match the template for its
manifest entry and reference the `ci_ref` recorded in `untwine.toml`, instead
of comparing copied files. `add` writes the callers.

## Trade-offs

* A gh-actions change reaches every repository untested until the next push
  or release; the canary and the tag move are what guard it.
* A release re-run after `v1` moves builds with the newer gh-actions.
* Adding an input with a default changes only gh-actions. Removing one
  breaks every caller still passing it once `v1` moves: update the toolbox's
  caller templates and each repository's callers first. Renaming one means
  accepting both names for a while, or moving to `v2`.
* Reading a repository's CI means following the link to gh-actions.
* Announcing is a manual step: packages can be public before their Release.
  The tag exists from the start, so traceability does not wait for it.
* The Release no longer links the run or the gh-actions commit of each
  publication. PyPI's attestations link each file to the workflow that built
  it, and the Conan revision identifies the recipe exactly.
* Published versions from before this design have no tag; tagging starts
  with the next re-release.
