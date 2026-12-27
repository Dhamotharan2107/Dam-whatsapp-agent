"""Django integration tests: page routes, static assets and API bridging."""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dam_project.settings")

import django  # noqa: E402

django.setup()

from django.test import Client  # noqa: E402


class DjangoPageTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()

    def test_landing_console_and_auth_pages(self):
        cases = {
            "/": "Your business,",
            "/login": "Welcome back",
            "/signup": "Create your workspace",
            "/register": "Create your workspace",
            "/console": "Workspace overview",
            "/console/knowledge": "Knowledge base",
            "/console/whatsapp": "WhatsApp connection",
            "/console/settings": "Workspace overview",
            "/overview.html": "Workspace overview",
            "/profile": "Your profile",
            "/app": "Workspace overview",
            "/builder": "Workspace overview",
            "/chat": "Test assistant",
            "/dashboard": "Workspace overview",
            "/multi-mcp": "MCP",
        }
        for path, marker in cases.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("text/html", response["Content-Type"])
                self.assertEqual(response["Cache-Control"], "no-store")
                body = response.content.decode("utf-8")
                self.assertIn(marker.lower(), body.lower())

    def test_public_assets_are_served_from_the_root(self):
        css = self.client.get("/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css["Content-Type"])
        css.close()
        js = self.client.get("/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("javascript", js["Content-Type"])
        js.close()
        page = self.client.get("/console.html")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Workspace overview", page.content)

    def test_unknown_path_and_traversal_return_json_404(self):
        for path in ("/does-not-exist", "/../README.md", "/%2e%2e/README.md"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response["Content-Type"], "application/json; charset=utf-8", path)
            self.assertEqual(response.json(), {"ok": False, "error": "not found"})

    def test_pages_reject_post_but_allow_options(self):
        self.assertEqual(self.client.post("/console").status_code, 405)
        response = self.client.options("/console")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")


class DjangoApiTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()

    def test_health_and_agents_endpoints(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["service"], "dam-whatsapp-agent")

        agents = self.client.get("/api/agent")
        self.assertEqual(agents.status_code, 200)
        self.assertEqual([a["id"] for a in agents.json()["agents"]], ["recruiter", "freelance"])

    def test_cors_options_and_csrf_exempt_api_post(self):
        response = self.client.options("/api/agent")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertIn("X-Session-Token", response["Access-Control-Allow-Headers"])

        # No CSRF token: API auth is handled by the shared router, not Django forms.
        response = self.client.post(
            "/api/contact", data="{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_protected_tenant_api_returns_shared_router_401(self):
        response = self.client.get("/api/tenant/state")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"ok": False, "error": "invalid session"})

    def test_rewritten_original_path_is_used(self):
        response = self.client.get("/api/index?__orig_path=/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["service"], "dam-whatsapp-agent")

    def test_mcp_unknown_user_is_not_a_server_error(self):
        response = self.client.post(
            "/does-not-exist-user/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "not_found"})


class VercelDjangoEntryTests(unittest.TestCase):
    def _load(self, relative_path):
        path = ROOT / relative_path
        spec = importlib.util.spec_from_file_location(f"test_entry_{path.stem}_{abs(hash(str(path)))}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_entrypoints_export_django_wsgi_app(self):
        from dam_project.wsgi import application

        for entry in ("api/index.py", "api/agent.py", "api/auth/login.py"):
            with self.subTest(entry=entry):
                module = self._load(entry)
                self.assertIs(module.app, application)


if __name__ == "__main__":
    unittest.main()
