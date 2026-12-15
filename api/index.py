"""Health / service info. Vercel routes /api and /api/index here."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import make_handler  # noqa: E402

handler = make_handler()


def application(environ, start_response):
    """WSGI entrypoint required by Vercel Python runtime."""
    body = json.dumps({
        "ok": True,
        "service": "dam-whatsapp-agent",
        "active": handler.active_agent()["id"] if hasattr(handler, 'active_agent') else "unknown",
        "agents": [a["id"] for a in handler.all_agents()] if hasattr(handler, 'all_agents') else [],
        "groq": bool(os.environ.get("GROQ_API_KEY", "")),
        "wagate": bool(os.environ.get("WA_API_TOKEN", "")),
    }).encode()
    status = "200 OK"
    response_headers = [
        ("Content-type", "application/json"),
        ("Content-Length", str(len(body))),
    ]
    start_response(status, response_headers)
    return [body]
