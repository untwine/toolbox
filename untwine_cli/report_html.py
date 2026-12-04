"""Static HTML view of a release, for reading status in a browser."""

from __future__ import annotations

import re
from html import escape
from pathlib import Path

from . import github, gitutil, report, state, upstream
from .manifest import Manifest

CSS = """
:root { --bg: #fff; --fg: #1f2328; --muted: #656d76; --line: #d0d7de; --panel: #f6f8fa;
  --add: #dafbe1; --del: #ffebe9; --patch-add: #aceebb; --patch-del: #ffcecb; --hunk: #ddf4ff; }
@media (prefers-color-scheme: dark) { :root { --bg: #0d1117; --fg: #e6edf3; --muted: #8d96a0;
  --line: #30363d; --panel: #161b22; --add: #12261e; --del: #25171c; --patch-add: #1f4a2c;
  --patch-del: #5c2128; --hunk: #121d2f; } }
body { margin: 0 auto; max-width: 1200px; padding: 16px; background: var(--bg); color: var(--fg);
  font: 14px/1.5 -apple-system, system-ui, sans-serif; }
h1 { font-size: 20px; } h2 { font-size: 18px; margin-top: 40px; border-bottom: 1px solid var(--line); }
h3 { font-size: 15px; margin: 20px 0 6px; }
table { border-collapse: collapse; width: 100%; } th, td { padding: 4px 8px; text-align: left;
  border-bottom: 1px solid var(--line); vertical-align: top; } th { color: var(--muted); font-weight: 600; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
code, pre { font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
pre { margin: 0; padding: 8px; background: var(--panel); overflow-x: auto; }
pre span { display: block; white-space: pre; }
.badge { display: inline-block; padding: 0 8px; border-radius: 10px; font-size: 12px; font-weight: 600;
  background: var(--panel); border: 1px solid var(--line); }
.verified, .pass { color: #1a7f37; } .pushed { color: #0969da; } .promoted { color: #8250df; }
.needs-attention, .fail, .manual { color: #cf222e; } .replayed, .replaying, .filtered, .pending, .auto { color: #9a6700; }
.muted { color: var(--muted); } ul { padding-left: 20px; } li { margin: 2px 0; }
details { margin: 6px 0; } summary { cursor: pointer; color: var(--muted); }
.add { background: var(--add); } .del { background: var(--del); } .hunk { background: var(--hunk); }
.patch-add { background: var(--patch-add); } .patch-del { background: var(--patch-del); }
.commit { font-weight: 700; background: var(--panel); border-top: 1px solid var(--line); }
section { transition: background 1s; } section.changed { background: var(--hunk); }
"""
CI_TEXT = {"pass": "passed", "fail": "failed", "pending": "running", "none": "no run", None: "not pushed"}


def github_web(url: str) -> str | None:
    """https://github.com/<owner>/<repo> for a GitHub clone URL, else None."""
    found = re.match(r"^(?:git@github\.com:|https://github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return f"https://github.com/{found.group(1)}" if found else None


def upstream_links(m: Manifest, tag: str, name: str) -> dict[str, str]:
    """Short filtered sha -> OpenUSD commit URL, matched on author time, email and subject."""
    base, path, mirror = github_web(m.upstream_url), m.repos[name].upstream, upstream.mirror_path(m)
    if not base or not path or not mirror.is_dir():
        return {}

    def index(repo: Path, *args: str) -> dict[tuple[str, ...], list[str]]:
        proc = gitutil.run(repo, "log", "--format=%h%x00%H%x00%at%x00%ae%x00%s", *args, check=False)
        found: dict[tuple[str, ...], list[str]] = {}
        for line in proc.stdout.decode(errors="replace").splitlines():
            short, full, *key = line.split("\0")
            found.setdefault(tuple(key), []).append(full if repo == mirror else short)
        return found

    ours = index(m.repo_path(name), f"{state.ref(tag, 'old-open-usd')}..{state.ref(tag, 'upstream')}")
    theirs = index(mirror, f"{m.openusd}..{tag}", "--", path)
    return {shorts[0]: f"{base}/commit/{theirs[key][0]}" for key, shorts in ours.items()
            if len(shorts) == 1 and len(theirs.get(key, [])) == 1}


def _sha(sha: str | None, url: str | None) -> str:
    text = escape((sha or "-")[:12])
    return f'<a href="{escape(url)}"><code>{text}</code></a>' if sha and url else f"<code>{text}</code>"


def _badge(text: str, cls: str | None = None) -> str:
    return f'<span class="badge {escape(cls or text)}">{escape(text)}</span>'


def _items(items: list[str], links: dict[str, str] | None = None) -> str:
    out = []
    for item in items:
        short, _, rest = item.partition(" ")
        if links and short in links:
            out.append(f"<li>{_sha(short, links[short])} {escape(rest)}</li>")
        elif len(item) > 240:
            out.append(f"<li><details><summary>{escape(item[:200])}…</summary><code>{escape(item)}</code></details></li>")
        else:
            out.append(f"<li>{escape(item)}</li>")
    return "<ul>" + "".join(out) + "</ul>"


def diff_class(line: str) -> str:
    """CSS class of one line of a plain diff."""
    if line.startswith(("diff --git", "index ", "+++", "---")):
        return "muted"
    if line.startswith("@@"):
        return "hunk"
    return {"+": "add", "-": "del"}.get(line[:1], "")


def range_diff_class(line: str) -> str:
    """CSS class of one line of `git range-diff`: the outer marker is how our patch changed, the inner one its content."""
    if line[:1].isdigit():
        return "commit"
    body = line[4:]
    if body.lstrip(" +-").startswith(("@@", "## ")):
        return "hunk"
    outer, inner = body[:1], body[1:2]
    if outer and outer in "+-":
        return {"+": "patch-add", "-": "patch-del"}[outer]
    return {"+": "add", "-": "del"}.get(inner, "")


def _pre(text: str, classify) -> str:
    lines = "".join(f'<span class="{classify(line)}">{escape(line) or " "}</span>' for line in text.split("\n"))
    return f"<pre>{lines}</pre>"


def _overview(m: Manifest, tag: str, reports: list[report.RepoReport]) -> str:
    rows = []
    for r in reports:
        c = r.counts
        flag = "conflict" if r.status.pending else (f"{len(r.status.attention)} issue(s)" if r.status.attention else "")
        rows.append(
            f'<tr><td class="num">{r.level}</td><td><a href="#{escape(r.name)}">{escape(r.name)}</a></td>'
            f"<td>{_badge(r.display_state)}</td><td class=\"num\">+{len(r.upstream_commits)}</td>"
            f"<td>{len(r.rows)} <span class=\"muted\">({c['clean']} clean, {c['auto']} auto, {c['manual']} manual, "
            f"{c['empty']} empty)</span></td><td class=\"num\">{'–' if r.changed_files is None else r.changed_files}</td>"
            f"<td class=\"needs-attention\">{escape(flag)}</td><td class=\"{escape(r.checks or '')}\">"
            f"{escape(CI_TEXT.get(r.checks, r.checks or ''))}</td></tr>")
    return ("<table><tr><th>lvl</th><th>repo</th><th>status</th><th>upstream</th><th>ours</th><th>files</th>"
            "<th>flag</th><th>CI</th></tr>" + "".join(rows) + "</table>")


def _repo(m: Manifest, tag: str, r: report.RepoReport, diffs: bool) -> str:
    status = r.status
    out = [f'<h2 id="{escape(r.name)}">{escape(r.name)} {_badge(r.display_state)} '
           f'<span class="muted">level {r.level}</span></h2>']
    if status.pending:
        out.append(f"<h3>Stopped conflict in <code>{escape(status.pending['source'][:12])}</code></h3>")
        out.append(_items([f"needs resolution: {p}" for p in status.pending["manual"]]
                          + [f"auto-resolved: {p}" for p in status.pending["auto"]]))
    if status.attention:
        out += ["<h3 class=\"needs-attention\">Needs attention</h3>", _items(status.attention)]
    if status.review:
        out += ["<h3>For review</h3>", _items(status.review)]
    clone, web = m.repo_path(r.name), f"https://github.com/{github.slug(m, r.name)}"
    pushed = bool(status.tip) and gitutil.rev(clone, state.ref(tag, "pushed-main")) == status.tip
    out.append("<h3>Untwine commits</h3><table><tr><th>old</th><th>new</th><th>resolution</th><th>subject</th></tr>")
    for row in r.rows:
        files = f'<details><summary>{len(row.files)} file(s)</summary><code>{"<br>".join(escape(f) for f in row.files)}</code></details>' if row.files else ""
        new_url = f"{web}/commit/{row.new}" if pushed and row.new else None
        out.append(f"<tr><td>{_sha(row.source, row.source and f'{web}/commit/{row.source}')}</td><td>{_sha(row.new, new_url)}</td>"
                   f"<td>{_badge(row.resolution)}</td><td>{escape(row.subject)}{files}</td></tr>")
    out.append("</table>")
    out.append(f"<details><summary>Upstream commits ({len(r.upstream_commits)})</summary>"
               + _items(r.upstream_commits, upstream_links(m, tag, r.name)) + "</details>")
    if r.changed_files is not None:
        out.append(f'<p class="muted">Files changed relative to the old main: {r.changed_files}</p>')
    if diffs and status.tip:
        out.append("<details><summary>Range diff of Untwine commits</summary>"
                   + _pre(report.range_diff(clone, tag), range_diff_class) + "</details>")
        out.append("<details><summary>Version changes</summary>"
                   + _pre(report.version_diff(clone, tag), diff_class) + "</details>")
    return "\n".join(out)


def title(m: Manifest, tag: str) -> str:
    return f"Untwine {m.openusd} → {tag}"


def sections(m: Manifest, tag: str, reports: list[report.RepoReport], *, diffs: bool = True) -> dict[str, str]:
    """The overview and each repository as `<section>` elements, keyed by 'overview' or the repository name."""
    reports = sorted(reports, key=lambda r: (r.level, r.name))
    parts = {"overview": _overview(m, tag, reports)} | {r.name: _repo(m, tag, r, diffs) for r in reports}
    return {key: f'<section data-section="{escape(key)}">{html}</section>' for key, html in parts.items()}


def page(page_title: str, body: str) -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(page_title)}</title>'
            f"<style>{CSS}</style></head><body>{body}</body></html>\n")


def render(m: Manifest, tag: str, reports: list[report.RepoReport], *, diffs: bool = True) -> str:
    body = [f"<h1>{escape(title(m, tag))}</h1>", *sections(m, tag, reports, diffs=diffs).values()]
    return page(title(m, tag), "\n".join(body))


def write(m: Manifest, tag: str, reports: list[report.RepoReport], *, name: str | None = None) -> Path:
    target = m.state_dir / "reports" / (f"{tag}-{name}.html" if name else f"{tag}.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(m, tag, reports))
    return target
