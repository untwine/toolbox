"""Local page that keeps the release status up to date while a release runs."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import UntwineError, gitutil, manifest, release, report, report_html, state
from .manifest import Manifest

CI_TTL = 60.0
POLL_MS = 3000
SETTLED = ("pass", "fail")

SCRIPT = """
let version = %(version)d;
const live = document.getElementById("live"), problem = document.getElementById("live-error");
function swap(id, html) {
  const old = document.querySelector(`section[data-section="${CSS.escape(id)}"]`);
  const template = document.createElement("template");
  template.innerHTML = html;
  const fresh = template.content.firstElementChild;
  if (!old || !fresh) return;
  const key = (s, i) => `${i}:${s.textContent}`;
  const open = new Set([...old.querySelectorAll("details > summary")].map((s, i) => s.parentElement.open && key(s, i)));
  fresh.querySelectorAll("details > summary").forEach((s, i) => { if (open.has(key(s, i))) s.parentElement.open = true; });
  old.replaceWith(fresh);
  fresh.classList.add("changed");
  setTimeout(() => fresh.classList.remove("changed"), 2000);
}
async function poll() {
  try {
    const data = await (await fetch(`sections?since=${version}`, {cache: "no-store"})).json();
    for (const [id, html] of Object.entries(data.sections)) swap(id, html);
    version = data.version;
    live.textContent = `updated ${data.updated}`;
    problem.textContent = data.error || "";
  } catch (e) {
    live.textContent = "server stopped";
  }
  setTimeout(poll, %(poll)d);
}
setTimeout(poll, %(poll)d);
"""


class CiCache:
    """CI state of each pushed sync tip; a passed or failed tip is never asked again, others after `ttl` seconds."""

    def __init__(self, m: Manifest, tag: str, *, ttl: float = CI_TTL, clock: Callable[[], float] = time.monotonic):
        self.m, self.tag, self.ttl, self.clock = m, tag, ttl, clock
        self.entries: dict[str, tuple[str, str | None, float]] = {}

    def state(self, name: str) -> str | None:
        clone = self.m.repo_path(name)
        tip = state.sync_tip(clone, self.tag)
        if not tip or gitutil.rev(clone, state.ref(self.tag, "pushed-main")) != tip:
            return None
        cached = self.entries.get(name)
        if cached and cached[0] == tip and (cached[1] in SETTLED or self.clock() - cached[2] < self.ttl):
            return cached[1]
        result = release.ci_state(self.m, self.tag, name)
        self.entries[name] = (tip, result, self.clock())
        return result


class Live:
    """The latest rendered sections, each stamped with the version that last changed it."""

    def __init__(self, m: Manifest, tag: str, *, use_github: bool):
        self.m, self.tag = m, tag
        self.ci = CiCache(m, tag) if use_github else None
        self.version = 0
        self.sections: dict[str, tuple[int, str]] = {}
        self.updated = "never"
        self.error: str | None = None
        self.lock = threading.Lock()

    def _collect(self) -> dict[str, str]:
        m = manifest.load(self.m.path)
        reports = []
        for repo in manifest.selected(m, []):
            if not m.repo_path(repo.name).is_dir():
                continue
            r = report.collect(m, self.tag, repo.name)
            if self.ci and r.status.state in ("verified", "promoted"):
                r.checks = self.ci.state(repo.name)
            reports.append(r)
        return report_html.sections(m, self.tag, reports)

    def refresh(self) -> None:
        try:
            fresh = self._collect()
        except Exception as exc:  # a failed round must not stop the refresh thread
            with self.lock:
                self.error = f"refresh failed, showing the previous state: {exc}"
            return
        with self.lock:
            for key, html in fresh.items():
                if self.sections.get(key, (0, None))[1] != html:
                    self.version += 1
                    self.sections[key] = (self.version, html)
            self.updated, self.error = time.strftime("%H:%M:%S"), None

    def changed(self, since: int) -> dict:
        with self.lock:
            return {"version": self.version, "updated": self.updated, "error": self.error,
                    "sections": {k: html for k, (v, html) in self.sections.items() if v > since}}

    def page(self) -> str:
        with self.lock:
            name = report_html.title(self.m, self.tag)
            body = [f"<h1>{escape(name)}</h1>", f'<p id="live" class="muted">updated {escape(self.updated)}</p>',
                    f'<p id="live-error" class="needs-attention">{escape(self.error or "")}</p>',
                    *(html for _, html in self.sections.values()),
                    f"<script>{SCRIPT % {'version': self.version, 'poll': POLL_MS}}</script>"]
        return report_html.page(name, "\n".join(body))


def make_server(live: Live, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/":
                self._send("text/html; charset=utf-8", live.page())
            elif url.path == "/sections":
                since = int(parse_qs(url.query).get("since", ["0"])[0])
                self._send("application/json", json.dumps(live.changed(since)))
            else:
                self.send_error(404)

        def _send(self, content_type: str, text: str) -> None:
            data = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:
            pass

    try:
        return ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise UntwineError(f"cannot listen on 127.0.0.1:{port}: {exc}") from exc


def serve(m: Manifest, tag: str, *, port: int, interval: float, use_github: bool,
          opened: Callable[[str], None]) -> None:
    """Refresh every `interval` seconds and serve the page until interrupted."""
    live = Live(m, tag, use_github=use_github)
    live.refresh()
    server = make_server(live, port)
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            live.refresh()

    threading.Thread(target=loop, daemon=True).start()
    opened(f"http://127.0.0.1:{server.server_address[1]}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
