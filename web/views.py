"""Django views that connect the existing router/UI to Django's URL system.

Business logic remains in ``core.py`` and ``group_agent.py``. Page routes render
Django templates that extend ``templates/base.html``; API routes are translated
to the ``(status, headers, body)`` interface ``core.route`` already exposes.
"""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from urllib.parse import parse_qs

from django.http import FileResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt

_HTML_CACHE_CONTROL = "no-store"
_API_ERROR = {"ok": False, "error": "not found"}

# Console pages that ship their own template under templates/pages/.
_CONSOLE_PAGES = (
    "overview", "whatsapp", "groups", "private", "model", "business",
    "knowledge", "test", "tools", "gmail", "access", "client", "activity",
    "send", "profile", "consent",
)

# Legacy clean paths kept as redirects/aliases for the new console pages.
_LEGACY_ALIASES = {
    "/app": "pages/overview.html",
    "/app.html": "pages/overview.html",
    "/builder": "pages/overview.html",
    "/workflow-builder": "pages/overview.html",
    "/workflow-builder.html": "pages/overview.html",
    "/dashboard": "pages/overview.html",
    "/dashboard.html": "pages/overview.html",
    "/chat": "pages/test.html",
    "/chat-ui": "pages/test.html",
    "/chat-ui.html": "pages/test.html",
    "/multi-mcp": "pages/tools.html",
    "/mcp": "pages/tools.html",
    "/mcp.html": "pages/tools.html",
}


def ensure_django() -> None:
    """Configure Django when a legacy module/tests calls the shared router."""
    import os

    import django
    from django.apps import apps

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dam_project.settings")
    if not apps.ready:
        django.setup()


def _public_dir() -> Path:
    from django.conf import settings

    return Path(settings.PUBLIC_DIR).resolve()


def page_template_for_path(path: str) -> str | None:
    """Return the Django template for a page path, or None for an API/asset path."""
    clean = (path or "/").split("?", 1)[0].rstrip("/") or "/"
    lower = clean.lower()

    if lower in ("/", "/index.html", "/landing.html"):
        return "pages/landing.html"
    if lower in ("/login", "/login.html"):
        return "pages/login.html"
    if lower in ("/signup", "/signup.html", "/register", "/register.html"):
        return "pages/signup.html"
    if lower in _LEGACY_ALIASES:
        return _LEGACY_ALIASES[lower]
    if lower in ("/console", "/console.html"):
        return "pages/overview.html"
    if lower.startswith("/console/"):
        slug = lower[len("/console/"):].split("/", 1)[0]
        if slug.endswith(".html"):
            slug = slug[:-5]
        if slug in _CONSOLE_PAGES:
            return f"pages/{slug}.html"
        return "pages/overview.html"

    name = lower.lstrip("/")
    if name.endswith(".html"):
        name = name[:-5]
    if name in _CONSOLE_PAGES:
        return f"pages/{name}.html"
    if name == "landing":
        return "pages/landing.html"
    return None


def render_page_html(template: str) -> str:
    """Render a page template to HTML for non-Django callers of core.route."""
    ensure_django()
    from django.template.loader import render_to_string

    return render_to_string(template)


def _looks_like_app_path(value: str) -> bool:
    path = value.split("?", 1)[0]
    return (
        path.startswith(("/api/", "/hook/", "/oauth/", "/.well-known/"))
        or "/webhook" in path
        or path.endswith("/mcp")
        or path in ("/", "/app", "/console", "/login", "/register")
        or page_template_for_path(path) is not None
    )


def _original_path(request) -> str:
    """Prefer the pre-rewrite path when Vercel forwards a request to /api/index."""
    original = request.GET.get("__orig_path")
    if original:
        return original.split("?", 1)[0]
    for key in ("HTTP_X_VERCEL_ORIGINAL_PATH", "HTTP_X_VERCEL_REWRITE_PATH", "HTTP_X_ORIGINAL_PATH"):
        value = request.META.get(key)
        if value and _looks_like_app_path(value):
            return value.split("?", 1)[0]
    uri = request.META.get("REQUEST_URI") or ""
    if uri and _looks_like_app_path(uri):
        return uri.split("?", 1)[0]
    return request.path or "/"


def _json_response(payload, status: int = 200, headers: dict | None = None) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = HttpResponse(body, status=status, content_type="application/json; charset=utf-8")
    for key, value in (headers or {}).items():
        if key.lower() != "content-type":
            response[key] = value
    return response


def _bridge_response(status: int, headers: dict, payload: bytes) -> HttpResponse:
    content_type = next(
        (value for key, value in headers.items() if key.lower() == "content-type"),
        "application/octet-stream",
    )
    response = HttpResponse(payload, status=status, content_type=content_type)
    for key, value in headers.items():
        if key.lower() in ("content-type", "content-length"):
            continue
        response[key] = value
    if status != 204:
        response["Content-Length"] = str(len(payload))
    return response


def _cors_headers() -> dict:
    try:
        import core

        return dict(core.CORS_HEADERS)
    except Exception:  # pragma: no cover - defensive
        return {}


def _not_found() -> HttpResponse:
    return _json_response(_API_ERROR, status=404)


def page_request(request) -> HttpResponse:
    """Render the page template mapped to the incoming request path."""
    template = page_template_for_path(request.path) or "pages/landing.html"
    return page(request, template)


def page(request, template: str = "pages/landing.html") -> HttpResponse:
    """Render a page template that extends templates/base.html."""
    if request.method == "OPTIONS":
        return _bridge_response(204, _cors_headers(), b"")
    if request.method not in ("GET", "HEAD"):
        return _json_response({"error": "method_not_allowed"}, status=405)

    from django.template import TemplateDoesNotExist
    from django.template.loader import render_to_string

    try:
        markup = render_to_string(template, request=request)
    except TemplateDoesNotExist:
        return _not_found()

    response = HttpResponse(markup, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = _HTML_CACHE_CONTROL
    return response


@csrf_exempt
def api_bridge(request, *args, **kwargs) -> HttpResponse:
    """Forward API/webhook/MCP/OAuth requests to core.route(); render pages via Django templates."""
    import core

    method = request.method.upper()
    path = _original_path(request)
    template = page_template_for_path(path)
    if template:
        return page(request, template)

    query = parse_qs(request.META.get("QUERY_STRING", ""))
    try:
        body = request.body
    except Exception:
        body = b""

    headers = {key: value for key, value in request.headers.items()}
    if request.META.get("CONTENT_TYPE"):
        headers["Content-Type"] = request.META["CONTENT_TYPE"]

    try:
        status, extra_headers, payload = core.route(method, path, query, body, headers)
    except Exception as exc:  # pragma: no cover - defensive boundary
        import traceback

        traceback.print_exc()
        status = 500
        extra_headers = {**_cors_headers(), "Content-Type": "application/json; charset=utf-8"}
        payload = json.dumps(
            {"ok": False, "error": f"server error: {str(exc)[:200]}"}
        ).encode("utf-8")
    return _bridge_response(status, extra_headers, payload)


def public_file(request, path: str = "") -> HttpResponse:
    """Serve non-template assets (CSS/JS/images) from public/ at the site root."""
    if request.method not in ("GET", "HEAD"):
        return _not_found()
    if not path:
        return _not_found()

    public_dir = _public_dir()
    candidate = (public_dir / path).resolve()
    try:
        candidate.relative_to(public_dir)
    except ValueError:
        return _not_found()
    if not candidate.is_file():
        return _not_found()

    content_type, _encoding = mimetypes.guess_type(str(candidate))
    response = FileResponse(
        candidate.open("rb"),
        content_type=content_type or "application/octet-stream",
    )
    response["Cache-Control"] = _HTML_CACHE_CONTROL
    return response
