"""Health / service info. Vercel routes /api and /api/index here."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import make_handler, _agent_list_payload  # noqa: E402

handler = make_handler()

# Ensure a data folder exists for persisting UI config across restarts
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")


def _load_config_file():
    """Read stored UI config from disk, if present."""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_config_file(payload):
    """Write UI config to disk."""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Failed to write config file:", e)


def _api_config_post(body):
    """Handle POST /api/config – store overrides so core picks them up on next request."""
    # Update the in‑memory override dict that core.py reads
    if hasattr(core, "CONFIG_OVERRIDE") and isinstance(core.CONFIG_OVERRIDE, dict):
        core.CONFIG_OVERRIDE.update(body)
    # Persist to disk so it survives a restart
    _save_config_file(body)
    return {"ok": True}


def _api_templates_get():
    """GET /api/templates – return available templates using stored Wagate config."""
    # Read stored config
    stored = _load_config_file()
    wagate_url = stored.get("wagateUrl") or os.environ.get("WA_API_URL") or "https://wagate.opendrap.website/v1"
    wagate_token = stored.get("wagateToken") or os.environ.get("WA_API_TOKEN") or ""

    # Attempt a minimal call to Wagate's /v1/templates endpoint (best‑effort).
    # If the call fails we return a small dummy list so the UI never breaks.
    try:
        import requests
        headers = {
            "Authorization": f"Bearer {wagate_token}",
            "Content-Type": "application/json",
        }
        r = requests.get(f"{wagate_url}/templates", headers=headers, timeout=5)
        if r.ok:
            return r.json()  # expect list of template objects
    except Exception as e:
        print("Templates fetch error:", e)

    # Fallback dummy templates
    return [
        {"id": "temp1", "name": "Appointment Reminder", "language": "en", "components": [{"type": "header", "parameters": [{"type": "text", "text": "Your appointment is tomorrow at {1}."}]}, {"type": "button", "sub_type": "quick_reply", "parameters": [{"type": "quick_reply", "index": 0, "title": "Confirm"}, {"type": "quick_reply", "index": 1, "title": "Cancel"}]}]},
        {"id": "temp2", "name": "Payment Receipt", "language": "en", "components": [{"type": "body", "parameters": [{"type": "text", "text": "Your payment of {1} has been received."}]}, {"type": "button", "sub_type": "quick_reply", "parameters": [{"type": "quick_reply", "index": 0, "title": "Ok"}]}]},
    ]


def application(environ, start_response):
    """WSGI entrypoint required by Vercel Python runtime."""
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET")

    # ---- POST /api/config ----
    if path == "/api/config" and method == "POST":
        try:
            content_length = int(environ.get("CONTENT_LENGTH", 0))
            raw = environ["wsgi.input"].read(content_length) if content_length else b""
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as e:
            body = {}
        result = _api_config_post(body)
        body_bytes = json.dumps(result).encode()
        status = "200 OK"
        response_headers = [
            ("Content-type", "application/json"),
            ("Content-Length", str(len(body_bytes))),
        ]
        start_response(status, response_headers)
        return [body_bytes]

    # ---- GET /api/templates ----
    if path == "/api/templates" and method == "GET":
        result = _api_templates_get()
        body_bytes = json.dumps(result).encode()
        status = "200 OK"
        response_headers = [
            ("Content-type", "application/json"),
            ("Content-Length", str(len(body_bytes))),
        ]
        start_response(status, response_headers)
        return [body_bytes]

    # ---- GET /api/agent ----
    if path == "/api/agent" and method == "GET":
        result = _agent_list_payload()
        body_bytes = json.dumps(result).encode()
        status = "200 OK"
        response_headers = [
            ("Content-type", "application/json"),
            ("Content-Length", str(len(body_bytes))),
        ]
        start_response(status, response_headers)
        return [body_bytes]

    # ---- default health ----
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
