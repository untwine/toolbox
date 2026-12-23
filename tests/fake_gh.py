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
        self.settings: dict[str, dict] = {}
        self.environments: dict[str, dict] = {}
        self.releases: dict[tuple[str, str], dict] = {}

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
        if args[:2] == ["repo", "edit"]:
            self.settings.setdefault(args[2], {})["description"] = value("--description")
            return _done(args)
        if args[0] == "api" and args[1].startswith("users/"):
            return _done(args, "4242\n")
        if args[0] == "api" and args[1].endswith("/environments/release"):
            slug = "/".join(args[1].split("/")[1:3])
            existing = self.environments.get(slug)
            if existing is None:
                return subprocess.CompletedProcess(["gh", *args], 1, "", "gh: Not Found (HTTP 404)")
            if existing == "error":
                return subprocess.CompletedProcess(["gh", *args], 1, "", "gh: Bad credentials (HTTP 401)")
            return _done(args, json.dumps(existing))
        if args[0] == "api" and "/releases/tags/" in args[1]:
            slug, tag = "/".join(args[1].split("/")[1:3]), args[1].rsplit("/", 1)[1]
            if (slug, tag) not in self.releases:
                return subprocess.CompletedProcess(["gh", *args], 1, "", "gh: Not Found (HTTP 404)")
            return _done(args, json.dumps(self.releases[slug, tag]))
        if args[:3] == ["api", "-X", "POST"] and args[3].endswith("/releases"):
            slug, body = "/".join(args[3].split("/")[1:3]), json.loads(input)
            self.releases[slug, body["tag_name"]] = {"id": len(self.releases) + 1, **body}
            return _done(args, "{}")
        if args[:3] == ["api", "-X", "PATCH"] and "/releases/" in args[3]:
            release_id = int(args[3].rsplit("/", 1)[1])
            next(r for r in self.releases.values() if r["id"] == release_id)["body"] = json.loads(input)["body"]
            return _done(args, "{}")
        if args[:3] == ["api", "-X", "PUT"]:
            _, owner, name, kind, *rest = args[3].split("/")
            body = json.loads(input or "{}")
            setting = body["names"] if kind == "topics" else {"environment": rest[0], **body}
            self.settings.setdefault(f"{owner}/{name}", {})[kind] = setting
            return _done(args)
        raise AssertionError(f"unexpected gh call: {args}")
