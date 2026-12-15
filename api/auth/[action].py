"""Dynamic Vercel function for /api/auth/<action>.

Every auth action is handled by the shared core.route dispatcher, so local
dev_server.py, Vercel and the single /api/index entry point behave identically.
"""

import io
import json
import os
import sys
from urllib.parse import parse_qs

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ROOT)

from core import route  # noqa: E402

STATUS_TEXT = {
    200: "200 OK", 204: "204 No Content", 400: "400 Bad Request",
    401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found",
    405: "405 Method Not Allowed", 409: "409 Conflict",
    500: "500 Internal Server Error",
}


def _path(environ):
    for key in ("HTTP_X_VERCEL_ORIGINAL_PATH", "HTTP_X_VERCEL_REWRITE_PATH", "HTTP_X_ORIGINAL_PATH"):
        value = environ.get(key)
        if value and value.startswith("/api/"):
            return value.split("?", 1)[0]
    uri = environ.get("REQUEST_URI") or ""
    if uri.startswith("/api/"):
        return uri.split("?", 1)[0]
    return environ.get("PATH_INFO", "/api/auth") or "/api/auth"


def application(environ, start_response):
    path = _path(environ)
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
