"""An in-memory stand-in for the gh CLI, backed by bare origin repositories."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.helpers import sh_git


def _done(args, stdout="", code=0):
    return subprocess.CompletedProcess(["gh", *args], code, stdout, "")


class FakeGh:
    def __init__(self, origins: dict[str, Path], root: Path | None = None):
        self.origins = origins
        self.root = root
        self.runs: list[dict] = []
        self.check_state = "pass"

    def _head(self, repo: str, branch: str) -> str | None:
        out = sh_git(self.origins[repo], "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
        return out or None

    def __call__(self, args: list[str], input: str | None = None):
        value = lambda flag: args[args.index(flag) + 1]  # noqa: E731
        if args[:2] == ["auth", "status"]:
            return _done(args)
        if args[:2] == ["workflow", "run"]:
            repo = value("--repo")
            self.runs.append({"repo": repo, "workflow": args[2], "ref": value("--ref"),
                              "sha": self._head(repo, value("--ref"))})
            return _done(args)
        if args[:2] == ["run", "list"]:
            runs = [r for r in self.runs if (r["repo"], r["workflow"], r["sha"]) ==
                    (value("--repo"), value("--workflow"), value("--commit"))]
            states = {"pass": ("completed", "success"), "fail": ("completed", "failure"), "pending": ("in_progress", "")}
            status, conclusion = states[self.check_state]
            return _done(args, json.dumps([{"status": status, "conclusion": conclusion} for _ in runs[-1:]]))
        if args[:2] == ["repo", "create"]:
            slug = args[2]
            if slug in self.origins:
                return _done(args, "", 1)
            path = self.root / f"{slug.replace('/', '-')}.git"
            sh_git(path.parent, "init", "-q", "--bare", str(path))
            self.origins[slug] = path
            return _done(args, f"https://github.com/{slug}")
        if args[:2] == ["repo", "view"]:
            if args[2] not in self.origins:
                return _done(args, "", 1)
            return _done(args, str(self.origins[args[2]]) + "\n")
        raise AssertionError(f"unexpected gh call: {args}")
