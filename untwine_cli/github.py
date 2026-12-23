"""Thin wrapper around the gh command line."""

from __future__ import annotations

import json
import subprocess

from . import UntwineError
from .manifest import Manifest


class GitHubError(UntwineError):
    pass


def _gh(args: list[str], input: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *args], input=input, capture_output=True, text=True)


def _call(args: list[str], input: str | None = None) -> str:
    proc = _gh(args, input)
    if proc.returncode != 0:
        raise GitHubError(f"gh {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def available() -> bool:
    try:
        return _gh(["auth", "status"]).returncode == 0
    except FileNotFoundError:
        return False


def slug(m: Manifest, repo_name: str) -> str:
    return f"{m.github_org}/{repo_name}"


def dispatch(repo_slug: str, workflow: str, ref: str) -> None:
    _call(["workflow", "run", workflow, "--repo", repo_slug, "--ref", ref])


def run_state(repo_slug: str, workflow: str, sha: str) -> str:
    """'pass', 'fail', 'pending' or 'none' for the latest run of `workflow` on commit `sha`."""
    out = _call(["run", "list", "--repo", repo_slug, "--workflow", workflow, "--commit", sha, "--limit", "1",
                 "--json", "status,conclusion"])
    runs = json.loads(out or "[]")
    if not runs:
        return "none"
    if runs[0]["status"] != "completed":
        return "pending"
    return "pass" if runs[0]["conclusion"] == "success" else "fail"


def create_repo(repo_slug: str, description: str) -> str:
    _call(["repo", "create", repo_slug, "--public", "--description", description])
    return _call(["repo", "view", repo_slug, "--json", "sshUrl", "--jq", ".sshUrl"]).strip()


def configure_repo(repo_slug: str, description: str, topics: list[str], reviewer: str) -> None:
    """Set the description and topics, and gate the "release" environment on `reviewer`."""
    _call(["repo", "edit", repo_slug, "--description", description])
    _call(["api", "-X", "PUT", f"repos/{repo_slug}/topics", "--input", "-"], json.dumps({"names": topics}))
    if not reviewer:
        raise GitHubError(f"{repo_slug}: no release reviewer configured; refusing to leave releases unreviewed")
    user = int(_call(["api", f"users/{reviewer}", "--jq", ".id"]).strip())
    current = _gh(["api", f"repos/{repo_slug}/environments/release"])
    if current.returncode != 0 and "HTTP 404" not in current.stderr:
        raise GitHubError(f"cannot read the release environment of {repo_slug}: {current.stderr.strip()}")
    existing = json.loads(current.stdout) if current.returncode == 0 else {}
    rules = {r["type"]: r for r in existing.get("protection_rules", [])}
    # Keep whatever else protects releases; the API replaces every rule this call omits.
    body = {"reviewers": [{"type": "User", "id": user}],
            "prevent_self_review": rules.get("required_reviewers", {}).get("prevent_self_review", False),
            "deployment_branch_policy": existing.get("deployment_branch_policy"),
            "wait_timer": rules.get("wait_timer", {}).get("wait_timer", 0),
            "can_admins_bypass": existing.get("can_admins_bypass", True)}
    _call(["api", "-X", "PUT", f"repos/{repo_slug}/environments/release", "--input", "-"], json.dumps(body))


def repo_url(repo_slug: str) -> str | None:
    proc = _gh(["repo", "view", repo_slug, "--json", "sshUrl", "--jq", ".sshUrl"])
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def release(repo_slug: str, tag: str) -> dict | None:
    """The published GitHub Release of `tag`, or None if it has none."""
    proc = _gh(["api", f"repos/{repo_slug}/releases/tags/{tag}"])
    if proc.returncode != 0:
        if "HTTP 404" in proc.stderr:
            return None
        raise GitHubError(f"cannot read the {tag} release of {repo_slug}: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def create_release(repo_slug: str, tag: str, body: str) -> None:
    # "legacy" picks Latest by version, so a fix for an older version does not take it.
    data = {"tag_name": tag, "name": tag, "body": body, "make_latest": "legacy"}
    _call(["api", "-X", "POST", f"repos/{repo_slug}/releases", "--input", "-"], json.dumps(data))


def update_release(repo_slug: str, release_id: int, body: str) -> None:
    _call(["api", "-X", "PATCH", f"repos/{repo_slug}/releases/{release_id}", "--input", "-"], json.dumps({"body": body}))
