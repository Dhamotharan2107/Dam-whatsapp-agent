"""Vercel WSGI entry point.

All /api/* requests and per-user /uidXXXX/webhook URLs are forwarded to the
single router in core.py, so local dev_server.py and Vercel behave identically.
"""

import json
import os
import re
import sys
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import route  # noqa: E402

STATUS_TEXT = {
    200: "200 OK",
    204: "204 No Content",
    400: "400 Bad Request",
    401: "401 Unauthorized",
    403: "403 Forbidden",
    404: "404 Not Found",
    405: "405 Method Not Allowed",
    409: "409 Conflict",
    500: "500 Internal Server Error",
}


def _original_path(environ):
    """Prefer the pre-rewrite path when Vercel forwards to /api/index."""
    qs = parse_qs(environ.get("QUERY_STRING", ""))
    orig = (qs.get("__orig_path") or [None])[0]
    if orig:
        return orig.split("?", 1)[0]
    for key in ("HTTP_X_VERCEL_ORIGINAL_PATH", "HTTP_X_VERCEL_REWRITE_PATH", "HTTP_X_ORIGINAL_PATH"):
        value = environ.get(key)
        if value and (value.startswith(("/api/", "/hook/", "/oauth/", "/.well-known/")) or "/webhook" in value or value.endswith("/mcp") or value.split("?", 1)[0] in ("/", "/app", "/console", "/login", "/register")):
            return value.split("?", 1)[0]
    uri = environ.get("REQUEST_URI") or ""
    if uri and (uri.startswith(("/api/", "/hook/", "/oauth/", "/.well-known/")) or "/webhook" in uri or uri.split("?", 1)[0].endswith("/mcp") or uri.split("?", 1)[0] in ("/", "/app", "/console", "/login", "/register")):
        return uri.split("?", 1)[0]
    return environ.get("PATH_INFO", "/") or "/"


def _core(environ, start_response):
    path = _original_path(environ)
    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        length = 0
    raw = environ["wsgi.input"].read(length) if length else b""
    query = parse_qs(environ.get("QUERY_STRING", ""))
    headers = {
        key[5:].replace("_", "-"): value
        for key, value in environ.items()
        if key.startswith("HTTP_")
    }
    if environ.get("CONTENT_TYPE"):
        headers["Content-Type"] = environ["CONTENT_TYPE"]

    status, extra_headers, payload = route(method, path, query, raw, headers)
    response_headers = list(extra_headers.items())
    if not any(k.lower() == "content-length" for k, _ in response_headers):
        response_headers.append(("Content-Length", str(len(payload))))
    start_response(STATUS_TEXT.get(status, f"{status} Status"), response_headers)
    return [payload]


def application(environ, start_response):
    path = _original_path(environ)
    if path in ("/", "/app") or path == "/api" or path == "/api/index":
        return _core(environ, start_response)
    if (
        path.startswith(("/api/", "/hook/", "/oauth/", "/.well-known/"))
        or re.match(r"^/uid[a-z0-9]+/webhook/?$", path, re.IGNORECASE)
        or re.match(r"^/[^/]+/mcp/?$", path)
        or path in ("/app", "/console", "/login", "/register")
    ):
        return _core(environ, start_response)

    # Anything else is handled by Vercel's static file layer; return a clean 404
    # if it ever reaches the function.
    body = json.dumps({"ok": False, "error": "not found"}).encode()
    start_response("404 Not Found", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]
