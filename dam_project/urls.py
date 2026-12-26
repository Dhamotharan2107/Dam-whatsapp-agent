"""Root URL configuration for the DAM WhatsApp Agent project."""

from django.urls import path, re_path

from web import views

urlpatterns = [
    # ------------------------------------------------------------------
    # Pages: every route renders its own template extending base.html
    # ------------------------------------------------------------------
    path("", views.page, {"template": "pages/landing.html"}, name="landing"),
    re_path(r"^login/?$", views.page, {"template": "pages/login.html"}, name="login"),
    re_path(r"^register/?$", views.page, {"template": "pages/register.html"}, name="register"),
    path("signup", views.page, {"template": "pages/signup.html"}, name="signup"),
    re_path(r"^signup/?$", views.page, {"template": "pages/signup.html"}, name="signup_html"),
    re_path(r"^app/?$", views.page, {"template": "pages/app.html"}, name="app"),
    re_path(r"^builder/?$", views.page, {"template": "pages/workflow-builder.html"}, name="builder"),
    re_path(r"^chat/?$", views.page, {"template": "pages/chat-ui.html"}, name="chat"),
    re_path(r"^dashboard/?$", views.page, {"template": "pages/dashboard.html"}, name="dashboard"),
    re_path(r"^multi-mcp/?$", views.page, {"template": "pages/mcp.html"}, name="multi_mcp"),
    re_path(r"^profile/?$", views.page, {"template": "pages/profile.html"}, name="profile"),
    re_path(r"^console(?:/.*)?$", views.page, {"template": "pages/console.html"}, name="console"),

    # Legacy direct .html URLs, kept compatible but rendered by Django templates.
    re_path(r"^landing\.html$", views.page, {"template": "pages/landing.html"}, name="landing_html"),
    re_path(r"^login\.html$", views.page, {"template": "pages/login.html"}, name="login_html"),
    re_path(r"^register\.html$", views.page, {"template": "pages/register.html"}, name="register_html"),
    re_path(r"^app\.html$", views.page, {"template": "pages/app.html"}, name="app_html"),
    re_path(r"^workflow-builder\.html$", views.page, {"template": "pages/workflow-builder.html"}, name="builder_html"),
    re_path(r"^chat-ui\.html$", views.page, {"template": "pages/chat-ui.html"}, name="chat_html"),
    re_path(r"^dashboard\.html$", views.page, {"template": "pages/dashboard.html"}, name="dashboard_html"),
    re_path(r"^mcp\.html$", views.page, {"template": "pages/mcp.html"}, name="multi_mcp_html"),
    re_path(r"^profile\.html$", views.page, {"template": "pages/profile.html"}, name="profile_html"),
    re_path(r"^console\.html$", views.page, {"template": "pages/console.html"}, name="console_html"),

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
