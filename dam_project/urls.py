"""Root URL configuration for the DAM WhatsApp Agent project."""

from django.urls import path, re_path

from web import views

_PAGE_NAMES = (
    "index|landing|login|signup|register|overview|whatsapp|groups|private|"
    "model|business|knowledge|test|tools|gmail|access|client|activity|send|"
    "profile|consent|app|builder|chat|dashboard|multi-mcp|workflow-builder|"
    "chat-ui|mcp"
)

urlpatterns = [
    # ------------------------------------------------------------------
    # Pages: landing, auth and console screens rendered from templates/pages
    # ------------------------------------------------------------------
    path("", views.page_request, name="landing"),
    re_path(r"^console(?:/[a-z-]+)?(?:\.html)?/?$", views.page_request, name="console"),
    re_path(rf"^(?:{_PAGE_NAMES})(?:\.html)?/?$", views.page_request, name="page"),

    # ------------------------------------------------------------------
    # Existing API, webhook, MCP and OAuth routes -> shared Python router
    # ------------------------------------------------------------------
    re_path(r"^api(?:/.*)?$", views.api_bridge, name="api"),
    re_path(r"^hook(?:/.*)?$", views.api_bridge, name="hook"),
    re_path(r"^oauth(?:/.*)?$", views.api_bridge, name="oauth"),
    re_path(r"^\.well-known(?:/.*)?$", views.api_bridge, name="well_known"),
    re_path(r"^uid[a-z0-9]+/webhook/?$", views.api_bridge, name="legacy_webhook"),
    re_path(r"^[^/]+/mcp/?$", views.api_bridge, name="mcp_gateway"),

    # ------------------------------------------------------------------
    # Everything else: CSS, JS and other assets from public/
    # ------------------------------------------------------------------
    re_path(r"^(?P<path>.*)$", views.public_file, name="public_file"),
]
