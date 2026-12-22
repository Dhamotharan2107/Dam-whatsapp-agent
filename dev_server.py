#!/usr/bin/env python3
"""
Local development server — same code path as Vercel, zero dependencies.

    python3 dev_server.py            # http://localhost:3000
    PORT=8080 python3 dev_server.py

* /api/* is handled by core.route (the same router the Vercel functions use)
* everything else is served from public/
* .env is loaded automatically if present
"""

from __future__ import annotations

import json
import os
import re
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"


def load_env() -> None:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# load_env()  # config now comes from UI register/login stored in data/ folder
sys.path.insert(0, str(ROOT))

import core  # noqa: E402


class DevHandler(SimpleHTTPRequestHandler):
    server_version = "WorkflowDev/2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC), **kwargs)

    # -- helpers ---------------------------------------------------------
    def _is_api_path(self) -> bool:
        raw = self.path.split("?", 1)[0]
        return (
            raw == "/api"
            or raw.startswith(("/api/", "/hook/", "/oauth/", "/.well-known/"))
            or raw in ("/", "/app", "/console", "/login", "/profile", "/register")
            or bool(re.match(r"^/uid[a-z0-9]+/webhook/?", raw, re.IGNORECASE))
            or bool(re.match(r"^/[^/]+/mcp/?$", raw))
        )

    def _api(self, method: str) -> None:
        parsed = urlparse(self.path)
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        status, headers, payload = core.route(
            method, parsed.path, parse_qs(parsed.query), body, dict(self.headers.items())
        )
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def end_headers(self) -> None:
        if not self._is_api_path():
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    # -- verbs -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if self._is_api_path():
            return self._api("GET")
        return super().do_GET()

    def do_POST(self) -> None:  # noqa: N802
        if self._is_api_path():
            return self._api("POST")
        self.send_error(405, "POST is only supported on /api/*")

    def do_OPTIONS(self) -> None:  # noqa: N802
        if self._is_api_path():
            return self._api("OPTIONS")
        self.send_error(404)

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[dev] %s\n" % (fmt % args))


def main() -> None:
    port = int(os.environ.get("PORT", "3000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), DevHandler)
    active = core.active_agent()
    print("=" * 62)
    print("  DAM WhatsApp Agent — local dev server")
    print(f"  Builder : http://localhost:{port}/workflow-builder.html")
    print(f"  Chat    : http://localhost:{port}/chat-ui.html")
    print(f"  Active  : {active['icon']} {active['name']}")
    print(f"  Groq    : {'configured' if core.GROQ_API_KEY else 'not configured (KB fallback)'}")
    print(f"  WAGATE  : {'configured' if core.WA_API_TOKEN else 'not configured (API only)'}")
    print(f"  Storage : {'redis' if core._redis_available() else 'in-memory'}")
    print("=" * 62)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
        server.shutdown()


if __name__ == "__main__":
    main()
