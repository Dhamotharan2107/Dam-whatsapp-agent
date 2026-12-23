"""Tests for the multi-tenant group assistant, tool safety and MCP gateway."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402
import group_agent  # noqa: E402
import security  # noqa: E402
import tool_layer  # noqa: E402


class FakeResponse:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.ok = 200 <= status_code < 400
        self.text = json.dumps(self._payload)
        self.headers = headers or {}

    def json(self):
        return self._payload

    def close(self):
        pass


def nvidia_message(content=None, tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return FakeResponse(200, {"choices": [{"message": msg}]})


def tool_call(call_id, name, args):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class _FakeMcpServer:
    """Minimal Streamable HTTP MCP upstream for SDK client tests."""

    def __init__(self, name, tools, calls):
        self.name = name
        self.tools = tools
        self.calls = calls
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, payload=None, extra=None):
                body = json.dumps(payload).encode() if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                self._send(405, {"error": "no sse"})

            def do_DELETE(self):  # noqa: N802
                self._send(200, {"ok": True})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    msg = json.loads(raw.decode() or "{}")
                except Exception:
                    return self._send(400, {"error": "bad json"})
                method = msg.get("method")
                req_id = msg.get("id")
                if req_id is None and str(method).startswith("notifications/"):
                    return self._send(202, None)
                if method == "initialize":
                    result = {
                        "protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": outer.name, "version": "1.0"},
                    }
                    return self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result}, {"Mcp-Session-Id": "fake"})
                if method == "tools/list":
                    return self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": outer.tools}})
                if method == "tools/call":
                    params = msg.get("params") or {}
                    outer.calls.append({"server": outer.name, "tool": params.get("name"), "args": params.get("arguments")})
                    text = f"{outer.name}:{params.get('name')}:" + json.dumps(params.get("arguments") or {}, sort_keys=True)
                    return self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {
                        "content": [{"type": "text", "text": text}], "isError": False,
                    }})
                return self._send(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _GatewayServer:
    """HTTP bridge that exposes core.route on a real localhost port."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _go(self):
                parsed = urlparse(self.path)
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                status, headers, payload = core.route(
                    self.command, parsed.path, parse_qs(parsed.query), body,
                    dict(self.headers.items()),
                )
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def do_GET(self):  # noqa: N802
                self._go()

            def do_POST(self):  # noqa: N802
                self._go()

            def do_DELETE(self):  # noqa: N802
                self._go()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TenantBase(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {
            "APP_SECRET_KEY": "unit-test-secret-key",
            "PUBLIC_BASE_URL": "",
            "ALLOW_PRIVATE_FETCH_FOR_TESTS": "",
            "NVIDIA_API_KEY": "",
        }, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.users = {
            "uidA": {"uid": "uidA", "username": "alice", "name": "Alice", "email": "a@example.com",
                     "phone": "+911", "sessionToken": "tokA", "config": {}, "mcpServers": []},
            "uidB": {"uid": "uidB", "username": "bob", "name": "Bob", "email": "b@example.com",
                     "phone": "+912", "sessionToken": "tokB", "config": {}, "mcpServers": []},
        }
        self._patches = [
            mock.patch.object(core, "_load_users", side_effect=lambda: self.users),
            mock.patch.object(core, "_save_users", lambda users: None),
            mock.patch.object(core, "_db_load_state", lambda key: None),
            mock.patch.object(core, "_db_save_state", lambda key, value: True),
            mock.patch.object(core, "_save_config", lambda *a, **k: None),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        group_agent.reset_tenant_memory()
        self.headers_a = {"X-User-Id": "uidA", "X-Session-Token": "tokA"}
        self.headers_b = {"X-User-Id": "uidB", "X-Session-Token": "tokB"}

    def call(self, method, path, payload=None, query=None, headers=None, raw=None):
        body = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else b"")
        status, extra, out = core.route(method, path, query or {}, body, headers or {})
        try:
            data = json.loads(out.decode()) if out else None
        except Exception:
            data = out.decode()
        return status, extra, data

    def configure_ready_tenant(self, uid="uidA", username="alice"):
        tenant = group_agent.get_tenant(uid)
        tenant["whatsapp"].update({
            "wagateUrl": "https://wagate.test/v1",
            "deviceId": "dev1",
            "wagateToken": security.encrypt_secret("wg-secret"),
            "botNumber": "919000000001",
            "connected": True,
        })
        tenant["model"].update({
            "apiKey": security.encrypt_secret("nvapi-test-key"),
            "prompt": "Answer using company tools.",
            "confirm": "ask",
            "perPerson": 20,
            "perGroup": 60,
        })
        tenant["groups"] = [{"id": "g1@g.us", "name": "Management", "enabled": True, "sources": ["*"]},
                            {"id": "g2@g.us", "name": "Disabled", "enabled": False, "sources": ["*"]}]
        group_agent.save_tenant(uid, tenant)
        return tenant


class TenantIsolationTests(TenantBase):
    def test_state_contract_and_tenant_isolation(self):
        status, _, state_a = self.call("POST", "/api/tenant/model", {
            "model": tool_layer and group_agent.DEFAULT_MODEL,
            "apiKey": "nvapi-secret-a",
            "prompt": "Alice instructions",
            "perPerson": 3, "perGroup": 7, "confirm": "ask",
        }, headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertTrue(state_a["model"]["hasKey"])

        status, _, state_a = self.call("GET", "/api/tenant/state", headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertEqual(state_a["account"]["uid"], "uidA")
        self.assertEqual(state_a["workspace"], "alice")
        self.assertIn("/hook/uidA", state_a["whatsapp"]["webhookUrl"])
        self.assertIn("/uidA/mcp", state_a["mcpLink"]["url"])
        self.assertTrue(state_a["model"]["hasKey"])
        self.assertEqual(state_a["model"]["prompt"], "Alice instructions")
        self.assertEqual(state_a["model"]["perPerson"], 3)
        self.assertIn("allowStdio", state_a)
        self.assertNotIn("nvapi-secret-a", json.dumps(state_a))

        # Encrypted at rest, never plaintext.
        stored = group_agent.get_tenant("uidA")
        self.assertTrue(stored["model"]["apiKey"].startswith("enc:"))
        self.assertNotIn("nvapi-secret-a", stored["model"]["apiKey"])
        self.assertEqual(security.decrypt_secret(stored["model"]["apiKey"]), "nvapi-secret-a")

        status, _, state_b = self.call("GET", "/api/tenant/state", headers=self.headers_b)
        self.assertEqual(status, 200)
        self.assertFalse(state_b["model"]["hasKey"])
        self.assertEqual(state_b["model"]["prompt"], "")
        self.assertEqual(state_b["tools"], [])
        self.assertEqual(state_b["groups"], [])

        # Mismatched credentials fail.
        status, _, data = self.call("GET", "/api/tenant/state", headers={
            "X-User-Id": "uidA", "X-Session-Token": "tokB",
        })
        self.assertEqual(status, 401)
        self.assertFalse(data["ok"])
        # No credentials fail.
        status, _, _ = self.call("GET", "/api/tenant/state")
        self.assertEqual(status, 401)

    def test_get_tenant_reloads_shared_database_over_stale_memory(self):
        stored = group_agent.default_tenant("uidA")
        stored["model"]["prompt"] = "Saved persona from another instance"
        group_agent._TENANT_MEMORY["uidA"] = group_agent.default_tenant("uidA")
        with mock.patch.object(core, "_db_load_state", return_value=stored):
            tenant = group_agent.get_tenant("uidA")
        self.assertEqual(tenant["model"]["prompt"], "Saved persona from another instance")

    def test_saving_new_agent_prompt_clears_old_chat_history(self):
        self.configure_ready_tenant()
        tenant = group_agent.get_tenant("uidA")
        tenant["chatHistory"] = [
            {"role": "user", "text": "who are you"},
            {"role": "assistant", "text": "Hi, I'm your WhatsApp assistant here."},
        ]
        group_agent.save_tenant("uidA", tenant)
        status, _, _ = self.call("POST", "/api/tenant/model", {
            "model": group_agent.DEFAULT_MODEL,
            "prompt": "You are Dhamotharan N (Dhamo). Reply in 1-3 short first-person lines.",
            "confirm": "ask", "perPerson": 20, "perGroup": 60,
        }, headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertEqual(group_agent.get_tenant("uidA")["chatHistory"], [])

    def test_state_drops_poisoned_generic_assistant_history_when_persona_set(self):
        self.configure_ready_tenant()
        tenant = group_agent.get_tenant("uidA")
        tenant["model"]["prompt"] = "You are Dhamotharan N (Dhamo)."
        tenant["chatHistory"] = [
            {"role": "user", "text": "hi"},
            {"role": "assistant", "text": "Hi, I'm your WhatsApp assistant here, and I'm ready to help with whatever you need."},
            {"role": "user", "text": "notice period?"},
            {"role": "assistant", "text": "30 days, not negotiable."},
        ]
        group_agent.save_tenant("uidA", tenant)
        status, _, state = self.call("GET", "/api/tenant/state", headers=self.headers_a)
        self.assertEqual(status, 200)
        texts = [item["text"] for item in state["chatHistory"]]
        self.assertNotIn("Hi, I'm your WhatsApp assistant here, and I'm ready to help with whatever you need.", texts)
        self.assertIn("30 days, not negotiable.", texts)

    def test_whatsapp_token_encrypted_and_checked(self):
        with mock.patch.object(core, "_wagate_test", return_value={
            "ok": True, "deviceId": "dev9", "devices": [{"id": "dev9", "phone": "919000000001"}],
        }) as test_mock:
            status, _, data = self.call("POST", "/api/tenant/whatsapp", {
                "wagateUrl": "https://wagate.test/v1",
                "deviceId": "dev9",
                "wagateToken": "wg-super-secret",
            }, headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        test_mock.assert_called_once()
        stored = group_agent.get_tenant("uidA")
        self.assertTrue(stored["whatsapp"]["wagateToken"].startswith("enc:"))
        self.assertNotIn("wg-super-secret", stored["whatsapp"]["wagateToken"])
        self.assertEqual(stored["whatsapp"]["botNumber"], "919000000001")
        status, _, state = self.call("GET", "/api/tenant/state", headers=self.headers_a)
        self.assertTrue(state["whatsapp"]["hasToken"])
        self.assertTrue(state["whatsapp"]["connected"])
        self.assertNotIn("wg-super-secret", json.dumps(state))


class ToolConversionTests(unittest.TestCase):
    def test_rest_endpoint_becomes_tool_schema(self):
        tools = tool_layer.build_rest_tools("https://api.example.com", [
            {"name": "get_collection", "method": "GET", "path": "/collection/{office}?date={date}",
             "description": "Donations collected", "params": {"date": "string, YYYY-MM-DD", "office": "string"}},
            {"name": "set_rate", "method": "POST", "path": "/rates", "description": "Update rate",
             "params": {"rate": "number"}},
        ])
        self.assertEqual([t["name"] for t in tools], ["get_collection", "set_rate"])
        self.assertTrue(tools[0]["readOnly"])
        self.assertFalse(tools[1]["readOnly"])
        schema = tools[0]["inputSchema"]
        self.assertEqual(schema["type"], "object")
        self.assertIn("date", schema["properties"])
        self.assertIn("required", schema)
        openai_tool = tool_layer.to_openai_tool(tools[0])
        self.assertEqual(openai_tool["type"], "function")
        self.assertEqual(openai_tool["function"]["name"], "get_collection")

    def test_rest_call_encodes_path_and_shapes_query_or_json(self):
        tool = tool_layer.build_rest_tools("https://api.example.com/base", [
            {"name": "get_item", "method": "GET", "path": "/items/{name}", "params": {"name": "string", "q": "string"}},
            {"name": "create_item", "method": "POST", "path": "/items/{kind}", "params": {"kind": "string", "title": "string"}},
        ])
        with mock.patch.object(tool_layer.security, "safe_request", return_value=(200, {}, b'{"ok": true}')) as req:
            result = tool_layer.call_rest_tool(tool[0], {"name": "a b/c", "q": "hello"})
            self.assertTrue(result["ok"])
            args, kwargs = req.call_args
            self.assertEqual(args[0], "GET")
            self.assertEqual(args[1], "https://api.example.com/base/items/a%20b%2Fc")
            self.assertEqual(kwargs["params"], {"q": "hello"})
            self.assertIsNone(kwargs["json_body"])
            tool_layer.call_rest_tool(tool[1], {"kind": "gold", "title": "Hi"}, headers={"Authorization": "Bearer x"})
            args2, kwargs2 = req.call_args
            self.assertEqual(args2[0], "POST")
            self.assertEqual(args2[1], "https://api.example.com/base/items/gold")
            self.assertEqual(kwargs2["json_body"], {"title": "Hi"})
            self.assertIsNone(kwargs2["params"])
            self.assertEqual(kwargs2["headers"]["Authorization"], "Bearer x")
        with mock.patch.object(tool_layer.security, "safe_request", return_value=(500, {}, b"boom")):
            self.assertFalse(tool_layer.call_rest_tool(tool[0], {"name": "x"})["ok"])


class AgentLoopTests(TenantBase):
    def _add_rest_tool(self, endpoints, read_only=True):
        with mock.patch.object(security, "validate_url", return_value="https://api.example.com/v1"):
            status, _, data = self.call("POST", "/api/tenant/tools", {
                "type": "rest", "transport": "rest", "name": "Billing API",
                "url": "https://api.example.com/v1", "auth": "none",
                "authValue": "", "readOnly": read_only, "endpoints": endpoints,
            }, headers=self.headers_a)
        self.assertEqual(status, 200, data)
        return data["tool"]

    def test_agent_loop_uses_tool_and_steps(self):
        self.configure_ready_tenant()
        self._add_rest_tool([{"name": "collected", "method": "GET", "path": "/collection?date={date}",
                              "description": "Donations collected", "params": {"date": "string"}}])
        responses = [
            nvidia_message(tool_calls=[tool_call("c1", "collected", {"date": "2026-12-21"})]),
            nvidia_message(content="We collected 500 rupees."),
        ]
        with mock.patch.object(core.requests, "post", side_effect=responses) as post, \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"amount": 500}')) as safe:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "How much collected yesterday?"}, headers=self.headers_a)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["answer"], "We collected 500 rupees.")
        self.assertEqual(len(data["steps"]), 1)
        self.assertEqual(data["steps"][0]["tool"], "collected")
        self.assertEqual(data["steps"][0]["args"], {"date": "2026-12-21"})
        self.assertTrue(data["steps"][0]["ok"])
        safe.assert_called_once()
        # NVIDIA payload uses the required endpoint settings and OpenAI tools.
        first_payload = post.call_args_list[0].kwargs["json"]
        self.assertEqual(post.call_args_list[0].args[0], core.NVIDIA_URL)
        self.assertFalse(first_payload["stream"])
        self.assertEqual(first_payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(first_payload["model"], group_agent.DEFAULT_MODEL)
        self.assertEqual(first_payload["tools"][0]["function"]["name"], "collected")
        # Second call includes tool output as data.
        second_messages = post.call_args_list[1].kwargs["json"]["messages"]
        tool_msgs = [m for m in second_messages if m.get("role") == "tool"]
        self.assertEqual(tool_msgs[0]["content"], '{"amount": 500}')
        # /ask never sends WhatsApp.
        self.assertEqual([c for c in post.call_args_list if "wagate" in str(c.args[0])], [])
        tenant = group_agent.get_tenant("uidA")
        self.assertEqual(tenant["stats"]["questions"], 1)
        self.assertEqual(tenant["stats"]["toolCalls"], 1)

    def test_ask_uses_persona_and_strips_generic_assistant_intro(self):
        tenant = self.configure_ready_tenant()
        tenant["model"]["prompt"] = (
            "You are Dhamotharan N (Dhamo), a Software Engineer from Chennai. "
            "Reply in 1-3 short first-person lines and never call yourself an assistant."
        )
        tenant["chatHistory"] = [
            {"role": "user", "text": "who are you"},
            {"role": "assistant", "text": "Hi, I'm your WhatsApp assistant here, and I'm ready to help with whatever you need."},
        ]
        group_agent.save_tenant("uidA", tenant)
        reply = ("Hi, I'm Dhamotharan N (Dhamo), a Software Engineer from Chennai. "
                 "I'm your WhatsApp assistant here, and I'm ready to help with whatever you need.")
        with mock.patch.object(core.requests, "post", return_value=nvidia_message(content=reply)) as post:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "enaku oru website pannanum"},
                                        headers=self.headers_a)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["answer"], "Hi, I'm Dhamotharan N (Dhamo), a Software Engineer from Chennai.")
        payload_msgs = post.call_args.kwargs["json"]["messages"]
        self.assertEqual(payload_msgs[0]["role"], "system")
        self.assertIn("You are Dhamotharan N (Dhamo)", payload_msgs[0]["content"])
        # Poisoned old assistant history must not be replayed to the model.
        assistant_msgs = [m["content"] for m in payload_msgs if m["role"] == "assistant"]
        self.assertEqual(assistant_msgs, [])
        self.assertEqual(payload_msgs[-1]["role"], "user")
        self.assertEqual(payload_msgs[-1]["content"], "enaku oru website pannanum")

    def test_ask_retries_when_model_only_returns_banned_generic_line(self):
        tenant = self.configure_ready_tenant()
        tenant["model"]["prompt"] = "You are Dhamotharan N (Dhamo), a Software Engineer from Chennai."
        group_agent.save_tenant("uidA", tenant)
        responses = [
            nvidia_message(content="Hi, I'm your WhatsApp assistant here, and I'm ready to help with whatever you need."),
            nvidia_message(content="Hi, I'm Dhamotharan. What would you like to build?"),
        ]
        with mock.patch.object(core.requests, "post", side_effect=responses) as post:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "who are you"},
                                        headers=self.headers_a)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["answer"], "Hi, I'm Dhamotharan. What would you like to build?")
        self.assertEqual(post.call_count, 2)

    def test_loop_limits_rounds_and_truncates_tool_output(self):
        self.configure_ready_tenant()
        self._add_rest_tool([{"name": "big", "method": "GET", "path": "/big", "description": "Big output", "params": {}}])
        # Model always asks for a tool -> exceeds 6 rounds.
        always = [nvidia_message(tool_calls=[tool_call(f"c{i}", "big", {})]) for i in range(8)]
        with mock.patch.object(core.requests, "post", side_effect=always) as post, \
                mock.patch.object(security, "safe_request", return_value=(200, {}, ("x" * 20000).encode())):
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "loop"}, headers=self.headers_a)
        self.assertEqual(status, 400)
        self.assertIn("too many tool rounds", data["error"].lower())
        self.assertEqual(post.call_count, 6)
        # Tool result fed to the model is truncated to 8KB.
        second_messages = post.call_args_list[1].kwargs["json"]["messages"]
        tool_msg = [m for m in second_messages if m.get("role") == "tool"][0]
        self.assertLessEqual(len(tool_msg["content"]), tool_layer.MAX_TOOL_RESULT_CHARS)

    def test_write_tool_requires_confirmation_yes(self):
        self.configure_ready_tenant()
        self._add_rest_tool([{"name": "set_rate", "method": "POST", "path": "/rates",
                              "description": "Update collection rate", "params": {"rate": "number"}}], read_only=False)
        write_call = nvidia_message(tool_calls=[tool_call("w1", "set_rate", {"rate": 42})])
        with mock.patch.object(core.requests, "post", return_value=write_call), \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"ok": true}')) as safe:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "Set the rate to 42"}, headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertIn("yes", data["answer"].lower())
        self.assertIn("set_rate", data["answer"])
        self.assertIn("42", data["answer"])
        safe.assert_not_called()
        self.assertEqual(data["steps"], [])
        pending = group_agent.get_tenant("uidA")["confirmations"].get("ask:uidA")
        self.assertEqual(pending["rawName"], "set_rate")

        # A non-yes reply must not execute the write.
        with mock.patch.object(core.requests, "post", return_value=nvidia_message(content="OK, cancelled.")), \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"ok": true}')) as safe:
            self.call("POST", "/api/tenant/ask", {"text": "no"}, headers=self.headers_a)
        safe.assert_not_called()

        # Re-ask, then confirm with yes.
        with mock.patch.object(core.requests, "post", return_value=write_call), \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"ok": true}')):
            self.call("POST", "/api/tenant/ask", {"text": "Set the rate to 42"}, headers=self.headers_a)
        with mock.patch.object(core.requests, "post", return_value=nvidia_message(content="Rate updated to 42.")) as post, \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"ok": true}')) as safe:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "yes"}, headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertEqual(data["answer"], "Rate updated to 42.")
        safe.assert_called_once()
        self.assertTrue(data["steps"][0]["ok"])
        self.assertEqual(data["steps"][0]["tool"], "set_rate")

    def test_write_tool_off_setting_never_runs(self):
        self.configure_ready_tenant()
        self._add_rest_tool([{"name": "set_rate", "method": "POST", "path": "/rates",
                              "description": "Update rate", "params": {"rate": "number"}}], read_only=False)
        self.call("POST", "/api/tenant/model", {"confirm": "off"}, headers=self.headers_a)
        write_call = nvidia_message(tool_calls=[tool_call("w1", "set_rate", {"rate": 42})])
        with mock.patch.object(core.requests, "post", side_effect=[write_call, nvidia_message(content="Writes are off.")]) as post, \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b"{}")) as safe:
            status, _, data = self.call("POST", "/api/tenant/ask", {"text": "Set rate"}, headers=self.headers_a)
        self.assertEqual(status, 200)
        safe.assert_not_called()
        self.assertEqual(data["answer"], "Writes are off.")


class SecurityTests(TenantBase):
    def test_ssrf_blocks_non_https_and_private_targets(self):
        with self.assertRaises(security.UnsafeURLError):
            security.validate_url("http://example.com/a")
        with self.assertRaises(security.UnsafeURLError):
            security.validate_url("https://127.0.0.1/a")
        with self.assertRaises(security.UnsafeURLError):
            security.validate_url("https://169.254.169.254/latest")
        with self.assertRaises(security.UnsafeURLError):
            security.validate_url("https://[::1]/a")

        def private_dns(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

        with mock.patch.object(security.socket, "getaddrinfo", side_effect=private_dns):
            with self.assertRaises(security.UnsafeURLError):
                security.validate_url("https://internal.example/a")
        public_dns = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(security.socket, "getaddrinfo", side_effect=public_dns):
            self.assertEqual(security.validate_url("https://example.com/a"), "https://example.com/a")

    def test_safe_request_rejects_redirect_to_private_host(self):
        redirect = FakeResponse(302, {}, headers={"Location": "https://127.0.0.1/secret"})
        public_dns = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(security.socket, "getaddrinfo", side_effect=public_dns), \
                mock.patch.object(security.requests, "request", return_value=redirect) as request:
            with self.assertRaises(security.UnsafeURLError):
                security.safe_request("GET", "https://example.com/start")
        self.assertEqual(request.call_count, 1)

    def test_tool_add_rejects_private_rest_url(self):
        private_dns = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 443))]
        with mock.patch.object(security.socket, "getaddrinfo", side_effect=private_dns):
            status, _, data = self.call("POST", "/api/tenant/tools", {
                "type": "rest", "transport": "rest", "name": "Internal",
                "url": "https://internal.example/api", "auth": "none", "readOnly": True,
                "endpoints": [{"name": "x", "method": "GET", "path": "/x"}],
            }, headers=self.headers_a)
        self.assertEqual(status, 400)
        self.assertIn("private", data["error"].lower())

    def test_oauth_rejects_unsafe_redirect_uris(self):
        for uri in ("http://evil.example/cb", "javascript:alert(1)", "ftp://x/cb"):
            status, _, data = self.call("POST", "/oauth/register", {
                "client_name": "Bad", "redirect_uris": [uri],
            })
            self.assertEqual(status, 400, uri)
            self.assertEqual(data["error"], "invalid_redirect_uri")
        status, _, data = self.call("POST", "/oauth/register", {
            "client_name": "Local dev", "redirect_uris": ["http://localhost:3000/cb", "https://app.example/cb"],
        })
        self.assertEqual(status, 201)


class WebhookTests(TenantBase):
    def _nvidia_and_wagate(self):
        sent = []

        def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
            if url == core.NVIDIA_URL:
                return self._responses.pop(0)
            if "wagate.test" in str(url):
                sent.append({"url": url, "json": json, "headers": headers})
                return FakeResponse(200, {"id": f"wamid.out.{len(sent)}"})
            raise AssertionError(f"unexpected post {url}")

        return sent, fake_post

    def _payload(self, **overrides):
        payload = {
            "event": "message.received",
            "from": "g1@g.us",
            "sender": "919999999999",
            "sender_name": "Ravi",
            "message": "@919000000001 how much collected yesterday?",
            "message_id": f"msg.{time.time_ns()}",
            "mentions": ["919000000001"],
        }
        payload.update(overrides)
        return payload

    def test_group_trigger_rules_and_context(self):
        self.configure_ready_tenant()
        sent, fake_post = self._nvidia_and_wagate()
        self._responses = [nvidia_message(content="Answer one.")]
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            # Private chat is never answered.
            status, _, data = self.call("POST", "/hook/uidA", {"from": "919888888888", "message": "hi", "message_id": "p1"})
            self.assertTrue(data["ignored"])
            self.assertEqual(data["reason"], "private_or_non_group")
            # Disabled group ignored.
            status, _, data = self.call("POST", "/hook/uidA", {"from": "g2@g.us", "sender": "91", "message": "hi", "message_id": "d1"})
            self.assertEqual(data["reason"], "group_not_enabled")
            # Enabled group but no mention / quote -> ignored, context stored.
            status, _, data = self.call("POST", "/hook/uidA", self._payload(
                message="just chatting", mentions=[], message_id="m0"))
            self.assertEqual(data["reason"], "not_triggered")
            # Own message ignored.
            status, _, data = self.call("POST", "/hook/uidA", self._payload(
                sender="919000000001", message_id="own1"))
            self.assertEqual(data["reason"], "own_message")
            # Mention triggers an answer.
            status, _, data = self.call("POST", "/hook/uidA", self._payload(message_id="m1"))
            self.assertTrue(data["ok"], data)
            self.assertEqual(data["answer"], "Answer one.")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["json"]["to"], "g1@g.us")
            self.assertEqual(sent[0]["json"]["text"], "Answer one.")
            # Dedupe same message id.
            self._responses = [nvidia_message(content="Should not happen.")]
            status, _, data = self.call("POST", "/hook/uidA", self._payload(message_id="m1"))
            self.assertTrue(data.get("duplicate"))
            # Quoted reply to a bot-sent message triggers without mention.
            out_id = "wamid.out.1"
            self._responses = [nvidia_message(content="Answer two.")]
            status, _, data = self.call("POST", "/hook/uidA", self._payload(
                message="and today?", mentions=[], quoted={"id": out_id}, message_id="m2"))
            self.assertEqual(data["answer"], "Answer two.")
            self.assertEqual(len(sent), 2)
        tenant = group_agent.get_tenant("uidA")
        texts = [m["text"] for m in tenant["groupMessages"]]
        self.assertIn("just chatting", texts)
        self.assertIn("how much collected yesterday?" if False else "@919000000001 how much collected yesterday?", texts)
        # Context fed to the model includes recent group messages (max 15).
        self.assertGreaterEqual(len(tenant["groupMessages"]), 4)
        activity = tenant["activity"][0]
        self.assertEqual(activity["who"], "Ravi")
        self.assertEqual(activity["group"], "Management")
        self.assertEqual(tenant["stats"]["questions"], 2)

    def test_group_duplicate_without_message_id_is_ignored(self):
        self.configure_ready_tenant()
        sent, fake_post = self._nvidia_and_wagate()
        self._responses = [nvidia_message(content="Answer one.")]
        payload = {
            "event": "message.received",
            "from": "g1@g.us",
            "sender": "919999999999",
            "sender_name": "Ravi",
            "message": "@919000000001 hello",
        }
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            first = self.call("POST", "/hook/uidA", payload)[2]
            second = self.call("POST", "/hook/uidA", dict(payload))[2]
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(second.get("duplicate"), second)
        self.assertEqual(len(sent), 1)

    def test_signature_verified_per_tenant(self):
        tenant = self.configure_ready_tenant()
        secret = "whsec_tenant_a"
        tenant["whatsapp"]["webhookSecret"] = security.encrypt_secret(secret)
        group_agent.save_tenant("uidA", tenant)
        body = json.dumps({"from": "9198", "message": "hi"}).encode()
        status, _, _ = self.call("POST", "/hook/uidA", raw=body, headers={"X-Signature": "bad"})
        self.assertEqual(status, 401)
        ts = int(time.time())
        digest = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        status, _, _ = self.call("POST", "/hook/uidA", raw=body,
                                 headers={"WAGate-Signature": f"t={ts},v1={digest}"})
        self.assertEqual(status, 200)

    def test_whatsapp_webhook_secret_saved_encrypted_and_verifies_x_signature(self):
        self.configure_ready_tenant()
        with mock.patch.object(core, "_wagate_test", return_value={
            "ok": True, "deviceId": "dev1", "devices": [{"id": "dev1", "phone": "919000000001"}],
        }):
            status, _, data = self.call("POST", "/api/tenant/whatsapp", {
                "wagateUrl": "https://wagate.test/v1",
                "deviceId": "dev1",
                "webhookSecret": "whsec_tenant_a",
            }, headers=self.headers_a)
        self.assertEqual(status, 200, data)
        tenant = group_agent.get_tenant("uidA")
        stored = tenant["whatsapp"]["webhookSecret"]
        self.assertTrue(stored.startswith("enc:"))
        self.assertNotIn("whsec_tenant_a", stored)
        self.assertEqual(security.decrypt_secret(stored), "whsec_tenant_a")

        status, _, state = self.call("GET", "/api/tenant/state", headers=self.headers_a)
        self.assertEqual(status, 200)
        self.assertTrue(state["whatsapp"]["hasWebhookSecret"])
        self.assertNotIn("whsec_tenant_a", json.dumps(state))

        body = json.dumps({"from": "919888888888", "message": "hello", "message_id": "sig1"}).encode()
        digest = hmac.new(b"whsec_tenant_a", body, hashlib.sha256).hexdigest()
        status, _, _ = self.call("POST", "/hook/uidA", raw=body, headers={"X-Signature": "bad"})
        self.assertEqual(status, 401)
        status, _, _ = self.call("POST", "/hook/uidA", raw=body,
                                 headers={"X-Signature": digest})
        self.assertNotEqual(status, 401)

    def test_rate_limit_replies_once_with_notice(self):
        tenant = self.configure_ready_tenant()
        tenant["model"]["perPerson"] = 1
        tenant["model"]["perGroup"] = 10
        group_agent.save_tenant("uidA", tenant)
        sent, fake_post = self._nvidia_and_wagate()
        self._responses = [nvidia_message(content="First answer.")]
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            first = self.call("POST", "/hook/uidA", self._payload(message_id="r1"))[2]
            self.assertEqual(first["answer"], "First answer.")
            second = self.call("POST", "/hook/uidA", self._payload(message_id="r2", message="another question @919000000001"))[2]
            self.assertEqual(second["reason"], "rate_limited")
            self.assertTrue(second["noticeSent"])
            third = self.call("POST", "/hook/uidA", self._payload(message_id="r3", message="third question @919000000001"))[2]
            self.assertEqual(third["reason"], "rate_limited")
            self.assertFalse(third["noticeSent"])
        self.assertEqual(len(sent), 2)
        self.assertIn("limit", sent[1]["json"]["text"].lower())

    def test_group_answer_uses_fake_mcp_and_rest_tools(self):
        self.configure_ready_tenant()
        calls = []
        upstream = _FakeMcpServer("DocsMCP", [{
            "name": "scrape", "description": "Scrape a page",
            "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            "annotations": {"readOnlyHint": True},
        }], calls)
        self.addCleanup(upstream.close)
        with mock.patch.dict(os.environ, {"ALLOW_PRIVATE_FETCH_FOR_TESTS": "1"}):
            status, _, mcp_tool = self.call("POST", "/api/tenant/tools", {
                "type": "mcp", "transport": "http", "name": "DocsMCP", "url": upstream.url,
                "auth": "none", "authValue": "", "readOnly": True,
            }, headers=self.headers_a)
            self.assertEqual(status, 200, mcp_tool)
            status, _, rest_tool = self.call("POST", "/api/tenant/tools", {
                "type": "rest", "transport": "rest", "name": "Billing API", "url": "https://api.example.com",
                "auth": "bearer", "authValue": "rest-token", "readOnly": True,
                "endpoints": [{"name": "collected", "method": "GET", "path": "/collection?date={date}",
                               "description": "Collected amount", "params": {"date": "string"}}],
            }, headers=self.headers_a)
        self.assertEqual(status, 200, rest_tool)
        stored_tool = group_agent.get_tenant("uidA")["tools"][1]
        self.assertTrue(stored_tool["authValue"].startswith("enc:"))
        self.assertNotIn("rest-token", json.dumps(self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]))

        def fake_nvidia(url, json=None, headers=None, timeout=None, **kwargs):
            if url == core.NVIDIA_URL:
                return self._responses.pop(0)
            if "wagate.test" in str(url):
                sent.append((url, json, headers))
                return FakeResponse(200, {"id": f"wamid.out.{len(sent)}"})
            raise AssertionError(url)

        self._responses = [
            nvidia_message(tool_calls=[
                tool_call("c1", "scrape", {"url": "https://docs.example/page"}),
                tool_call("c2", "collected", {"date": "2026-12-21"}),
            ]),
            nvidia_message(content="Docs say MCP data and we collected 500."),
        ]
        sent = []
        with mock.patch.object(core.requests, "post", side_effect=fake_nvidia), \
                mock.patch.object(security, "safe_request", return_value=(200, {}, b'{"amount": 500}')) as safe, \
                mock.patch.dict(os.environ, {"ALLOW_PRIVATE_FETCH_FOR_TESTS": "1"}):
            status, _, data = self.call("POST", "/hook/uidA", self._payload(message_id="tools1"))
        self.assertEqual(status, 200, data)
        self.assertTrue(data["delivered"])
        self.assertEqual(data["answer"], "Docs say MCP data and we collected 500.")
        self.assertEqual({s["tool"] for s in data["steps"]}, {"scrape", "collected"})
        self.assertTrue(all(s["ok"] for s in data["steps"]))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tool"], "scrape")
        self.assertEqual(calls[0]["args"], {"url": "https://docs.example/page"})
        self.assertEqual(safe.call_args.kwargs["headers"]["Authorization"], "Bearer rest-token")
        self.assertEqual(sent[0][1]["to"], "g1@g.us")


class GatewayTests(TenantBase):
    def setUp(self):
        super().setUp()
        self.gateway = _GatewayServer()
        self.addCleanup(self.gateway.close)
        os.environ["PUBLIC_BASE_URL"] = self.gateway.base
        self.addCleanup(os.environ.pop, "PUBLIC_BASE_URL", None)

    def _oauth_client(self):
        status, _, client = self.call("POST", "/oauth/register", {
            "client_name": "ChatGPT",
            "redirect_uris": ["https://client.example/callback"],
            "token_endpoint_auth_method": "none",
        })
        self.assertEqual(status, 201)
        return client

    def _authorize_and_token(self, client, username="alice", verifier="v" * 50):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {
            "client_id": [client["client_id"]],
            "redirect_uri": ["https://client.example/callback"],
            "response_type": ["code"],
            "state": ["state-1"],
            "code_challenge": [challenge],
            "code_challenge_method": ["S256"],
            "resource": [f"{self.gateway.base}/{username}/mcp"],
        }
        status, _, page = self.call("GET", "/oauth/authorize", query=query)
        self.assertEqual(status, 200)
        self.assertIn("wants to use your GroupAgent tools", page)
        request_id = list(group_agent._OAUTH_PENDING.keys())[-1]
        headers = self.headers_a if username == "alice" else self.headers_b
        status, _, approved = self.call("POST", "/oauth/approve", {"request_id": request_id}, headers=headers)
        self.assertEqual(status, 200, approved)
        code = parse_qs(urlparse(approved["redirect_to"]).query)["code"][0]
        form = urlencode({
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": "https://client.example/callback",
            "client_id": client["client_id"], "code_verifier": verifier,
        }).encode()
        status, _, tokens = self.call("POST", "/oauth/token", raw=form,
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200, tokens)
        return tokens

    def _raw_gateway(self, username, token, payload):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.call("POST", f"/{username}/mcp", payload, headers=headers)

    def _sdk_session(self, token):
        from mcp import ClientSession
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        async def run():
            http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
            async with http_client:
                async with streamable_http_client(f"{self.gateway.base}/alice/mcp", http_client=http_client) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        names = [t.name for t in tools.tools]
                        mail_result = await session.call_tool("mail__send", {"to": "team", "subject": "Hi"})
                        wa_result = await session.call_tool("whatsapp_send_message", {"group_id": "g1@g.us", "text": "Hello group"})
                        bad_result = await session.call_tool("whatsapp_send_message", {"group_id": "evil@g.us", "text": "Nope"})
                        return names, mail_result, wa_result, bad_result
        return asyncio.run(run())

    def test_oauth_metadata_dcr_pkce_refresh_revoke_and_isolation(self):
        tenant = self.configure_ready_tenant()
        self.call("POST", "/api/tenant/link/whatsapp", {
            "enabled": True, "direct": False, "groups": ["g1@g.us"],
        }, headers=self.headers_a)
        client = self._oauth_client()

        # Unauthenticated gateway request points to protected-resource metadata.
        status, headers, data = self._raw_gateway("alice", None, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(status, 401)
        self.assertIn("resource_metadata=", headers["WWW-Authenticate"])
        self.assertIn("/.well-known/oauth-protected-resource/alice/mcp", headers["WWW-Authenticate"])
        status, _, meta = self.call("GET", "/.well-known/oauth-protected-resource/alice/mcp")
        self.assertEqual(status, 200)
        self.assertEqual(meta["resource"], f"{self.gateway.base}/alice/mcp")
        status, _, as_meta = self.call("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        self.assertEqual(as_meta["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(as_meta["registration_endpoint"], f"{self.gateway.base}/oauth/register")
        self.assertEqual(as_meta["token_endpoint"], f"{self.gateway.base}/oauth/token")

        # PKCE plain is rejected.
        status, _, _ = self.call("GET", "/oauth/authorize", query={
            "client_id": [client["client_id"]], "redirect_uri": ["https://client.example/callback"],
            "response_type": ["code"], "code_challenge": ["abc"], "code_challenge_method": ["plain"],
            "username": ["alice"],
        })
        self.assertEqual(status, 400)

        # Consent page must not be approvable by another user.
        challenge = base64.urlsafe_b64encode(hashlib.sha256(("v" * 50).encode()).digest()).decode().rstrip("=")
        status, _, page = self.call("GET", "/oauth/authorize", query={
            "client_id": [client["client_id"]], "redirect_uri": ["https://client.example/callback"],
            "response_type": ["code"], "state": ["s"], "code_challenge": [challenge],
            "code_challenge_method": ["S256"], "resource": [f"{self.gateway.base}/alice/mcp"],
        })
        self.assertEqual(status, 200)
        self.assertIn("ChatGPT wants to use your GroupAgent tools", page)
        request_id = list(group_agent._OAUTH_PENDING.keys())[-1]
        status, _, denied = self.call("POST", "/oauth/approve", {"request_id": request_id}, headers=self.headers_b)
        self.assertEqual(status, 403)
        self.assertIn("owner", denied["error"].lower())

        # Wrong verifier fails at the token endpoint.
        status, _, approved = self.call("POST", "/oauth/approve", {"request_id": request_id}, headers=self.headers_a)
        code = parse_qs(urlparse(approved["redirect_to"]).query)["code"][0]
        form = urlencode({
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": "https://client.example/callback",
            "client_id": client["client_id"], "code_verifier": "wrong-verifier",
        }).encode()
        status, _, err = self.call("POST", "/oauth/token", raw=form,
                                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "invalid_grant")

        # Fresh flow succeeds; tokens are hashed at rest.
        tokens = self._authorize_and_token(client)
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]
        self.assertNotIn(access, json.dumps(group_agent.get_tenant("uidA")))
        self.assertNotIn(refresh, json.dumps(group_agent.get_tenant("uidA")))
        stored = group_agent.get_tenant("uidA")["oauth"]["tokens"][-1]
        self.assertEqual(stored["accessHash"], hashlib.sha256(access.encode()).hexdigest())
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertEqual(state["mcpLink"]["clients"][0]["name"], "ChatGPT")

        # User A's token cannot access user B's workspace.
        status, headers, _ = self._raw_gateway("bob", access, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(status, 401)

        # Refresh rotates tokens and works.
        form = urlencode({
            "grant_type": "refresh_token", "refresh_token": refresh, "client_id": client["client_id"],
        }).encode()
        status, _, rotated = self.call("POST", "/oauth/token", raw=form,
                                       headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200, rotated)
        self.assertNotEqual(rotated["access_token"], access)

        # Revoke from UI: token fails immediately and refresh fails too.
        status, _, _ = self.call("POST", "/api/tenant/link/revoke", {"id": client["client_id"]}, headers=self.headers_a)
        self.assertEqual(status, 200)
        status, _, _ = self._raw_gateway("alice", rotated["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(status, 401)
        form2 = urlencode({
            "grant_type": "refresh_token", "refresh_token": rotated["refresh_token"], "client_id": client["client_id"],
        }).encode()
        status, _, _ = self.call("POST", "/oauth/token", raw=form2,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertEqual(state["mcpLink"]["clients"], [])

    def test_real_sdk_client_lists_two_sources_and_calls_whatsapp(self):
        self.configure_ready_tenant()
        os.environ["ALLOW_PRIVATE_FETCH_FOR_TESTS"] = "1"
        calls = []
        mail = _FakeMcpServer("MailMCP", [{
            "name": "send", "description": "Send an email",
            "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}, "subject": {"type": "string"}},
                            "required": ["to", "subject"]},
            "annotations": {"readOnlyHint": True},
        }], calls)
        docs = _FakeMcpServer("DocsMCP", [{
            "name": "scrape", "description": "Scrape a page",
            "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            "annotations": {"readOnlyHint": True},
        }], calls)
        admin = _FakeMcpServer("AdminMCP", [{
            "name": "delete_everything", "description": "Dangerous write",
            "inputSchema": {"type": "object", "properties": {}},
        }], calls)
        for server in (mail, docs, admin):
            self.addCleanup(server.close)
        for name, server, read_only in (("Mail", mail, True), ("Docs", docs, True), ("Admin", admin, False)):
            status, _, created = self.call("POST", "/api/tenant/tools", {
                "type": "mcp", "transport": "http", "name": name, "url": server.url,
                "auth": "none", "authValue": "", "readOnly": read_only,
            }, headers=self.headers_a)
            self.assertEqual(status, 200, created)
        # included in link by default; restrict WhatsApp to one allowed group.
        status, _, _ = self.call("POST", "/api/tenant/link/whatsapp", {
            "enabled": True, "direct": False, "groups": ["g1@g.us"],
        }, headers=self.headers_a)
        self.assertEqual(status, 200)
        # Link test sees both read-only sources + built-ins but not the write tool.
        status, _, tested = self.call("POST", "/api/tenant/link/test", {}, headers=self.headers_a)
        self.assertEqual(status, 200, tested)
        self.assertIn("mail__send", tested["tools"])
        self.assertIn("docs__scrape", tested["tools"])
        self.assertNotIn("admin__delete_everything", tested["tools"])
        self.assertIn("whatsapp_send_message", tested["tools"])

        client = self._oauth_client()
        tokens = self._authorize_and_token(client)

        wa_posts = []

        def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
            if "wagate.test" in str(url):
                wa_posts.append({"url": url, "json": json, "headers": headers})
                return FakeResponse(200, {"id": f"wa-{len(wa_posts)}"})
            raise AssertionError(f"unexpected HTTP call {url}")

        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            names, mail_result, wa_result, bad_result = self._sdk_session(tokens["access_token"])

        self.assertIn("mail__send", names)
        self.assertIn("docs__scrape", names)
        self.assertIn("whatsapp_list_groups", names)
        self.assertIn("whatsapp_send_message", names)
        self.assertNotIn("admin__delete_everything", names)
        # Called upstream MCP through SDK session.
        self.assertTrue(any(c["server"] == "MailMCP" and c["tool"] == "send" for c in calls))
        self.assertFalse(mail_result.is_error)
        self.assertIn("MailMCP:send", mail_result.content[0].text)
        # WhatsApp built-in sent to the allowed group only.
        self.assertFalse(wa_result.is_error)
        self.assertIn("Management", wa_result.content[0].text)
        self.assertIn("g1@g.us", wa_result.content[0].text)
        self.assertEqual(wa_posts[0]["json"]["to"], "g1@g.us")
        self.assertEqual(wa_posts[0]["json"]["text"], "Hello group")
        # Disallowed group fails and does not send.
        self.assertTrue(bad_result.is_error)
        self.assertEqual(len(wa_posts), 1)
        # Audit log records who / client / where / when.
        audit = group_agent.get_tenant("uidA")["audit"]
        self.assertTrue(any(a["tool"] == "whatsapp_send_message" and a["where"] == "Management" and a["clientName"] == "ChatGPT" for a in audit))
        self.assertTrue(all(a.get("when") and a.get("who") for a in audit))

        # Write tools stay off until the owner allows them.
        self.call("POST", "/api/tenant/link/whatsapp", {
            "enabled": True, "direct": False, "groups": ["g1@g.us"], "allowWrites": True,
        }, headers=self.headers_a)
        status, _, tested = self.call("POST", "/api/tenant/link/test", {}, headers=self.headers_a)
        self.assertIn("admin__delete_everything", tested["tools"])

    def test_direct_messages_gated_and_text_capped(self):
        self.configure_ready_tenant()
        os.environ["ALLOW_PRIVATE_FETCH_FOR_TESTS"] = "1"
        client = self._oauth_client()
        tokens = self._authorize_and_token(client)
        wa_posts = []

        def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
            wa_posts.append(json)
            return FakeResponse(200, {"id": "wa-1"})

        payload = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "whatsapp_send_message",
            "arguments": {"group_id": "919888777666", "text": "x" * 1200},
        }}
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            # Link WhatsApp enabled, direct defaults false.
            self.call("POST", "/api/tenant/link/whatsapp", {
                "enabled": True, "direct": False, "groups": ["g1@g.us"],
            }, headers=self.headers_a)
            status, _, result = self._raw_gateway("alice", tokens["access_token"], payload)
            self.assertTrue(result["result"]["isError"])
            self.assertEqual(wa_posts, [])
            self.call("POST", "/api/tenant/link/whatsapp", {
                "enabled": True, "direct": True, "groups": ["g1@g.us"],
            }, headers=self.headers_a)
            status, _, result = self._raw_gateway("alice", tokens["access_token"], payload)
            self.assertFalse(result["result"]["isError"])
            self.assertEqual(len(wa_posts), 1)
            self.assertEqual(len(wa_posts[0]["text"]), 1000)
            # Hourly send rate limit rejects further sends with a clear result.
            wa_link = group_agent.get_tenant("uidA")["mcpLink"]["wa"]
            wa_link["perHour"] = 1
            group_agent.save_tenant("uidA", group_agent.get_tenant("uidA"))
            status, _, result = self._raw_gateway("alice", tokens["access_token"], payload)
            self.assertTrue(result["result"]["isError"])
            self.assertIn("limit", result["result"]["content"][0]["text"].lower())


class PrivateChatAllowListTests(TenantBase):
    def setUp(self):
        super().setUp()
        fd, self.events_file = tempfile.mkstemp(prefix="wagate-events-", suffix=".json")
        os.close(fd)
        os.unlink(self.events_file)
        self._events_file_patch = mock.patch.object(core, "_WAGATE_EVENTS_FILE", self.events_file)
        self._events_file_patch.start()
        self.addCleanup(self._events_file_patch.stop)
        for scope in ("uidA", "uidB"):
            core._WAGATE_EVENTS_MEMORY.pop(scope, None)
        self.addCleanup(lambda: core._WAGATE_EVENTS_MEMORY.pop("uidA", None))
        self.addCleanup(lambda: core._WAGATE_EVENTS_MEMORY.pop("uidB", None))
        self.addCleanup(lambda: os.path.exists(self.events_file) and os.unlink(self.events_file))

    def _add_number(self, number, name="", headers=None):
        return self.call("POST", "/api/tenant/allowed", {
            "action": "add", "number": number, "name": name,
        }, headers=headers or self.headers_a)

    def _settings(self, enabled=True, limit_groups=False, headers=None):
        return self.call("POST", "/api/tenant/allowed/settings", {
            "enabled": enabled, "limitGroups": limit_groups,
        }, headers=headers or self.headers_a)

    def _post_spy(self, responses):
        sent = []

        def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
            if url == core.NVIDIA_URL:
                if not responses:
                    raise AssertionError("unexpected NVIDIA call")
                return responses.pop(0)
            if "wagate.test" in str(url):
                sent.append({"url": url, "json": json, "headers": headers})
                return FakeResponse(200, {"id": f"wamid.out.{len(sent)}"})
            raise AssertionError(f"unexpected post {url}")

        return sent, fake_post

    def test_allowed_number_is_answered_in_private_chat(self):
        self.configure_ready_tenant()
        status, _, added = self._add_number("+91 98765 43210", "Ravi")
        self.assertEqual(status, 200, added)
        status, _, data = self._settings(enabled=True, limit_groups=False)
        self.assertEqual(status, 200, data)
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertEqual(state["privateChat"], {
            "enabled": True, "limitGroups": False,
            "numbers": [{"number": "919876543210", "name": "Ravi", "sources": []}],
        })
        sent, fake_post = self._post_spy([nvidia_message(content="Private answer.")])
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, data = self.call("POST", "/hook/uidA", {
                "from": "919876543210", "message": "hello privately", "message_id": "pm1",
            })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["answer"], "Private answer.")
        self.assertTrue(data.get("private"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["json"]["to"], "919876543210")
        self.assertEqual(sent[0]["json"]["text"], "Private answer.")
        self.assertEqual(group_agent.get_tenant("uidA")["stats"]["questions"], 1)

    def test_unknown_number_gets_no_reply_and_is_logged_without_text(self):
        self.configure_ready_tenant()
        self._add_number("919876543210", "Ravi")
        self._settings(enabled=True, limit_groups=False)
        with mock.patch.object(core.requests, "post") as post:
            status, _, data = self.call("POST", "/hook/uidA", {
                "from": "919888888888", "message": "confidential secret text", "message_id": "pm2",
            })
        self.assertEqual(status, 200)
        self.assertTrue(data["ignored"])
        self.assertEqual(data["reason"], "not_allowed")
        post.assert_not_called()
        events = core._list_wagate_events("uidA")
        self.assertTrue(events)
        event = events[0]
        self.assertEqual(event["status"], "ignored: not allowed")
        self.assertEqual(event["sender"], "919888888888")
        self.assertEqual(event["number"], "919888888888")
        self.assertNotIn("confidential secret text", json.dumps(events))

    def test_unresolved_lid_is_never_allowed_or_guessed(self):
        self.configure_ready_tenant()
        self._add_number("919876543210", "Ravi")
        self._settings(enabled=True, limit_groups=False)
        # Even if the LID digits happened to be in the list, they are not a phone.
        self._add_number("12345678901234", "Not a phone")
        not_found = FakeResponse(404, {"error": "not found"})
        with mock.patch.object(core.requests, "post") as post, \
                mock.patch.object(core.requests, "get", return_value=not_found):
            status, _, data = self.call("POST", "/hook/uidA", {
                "from": "12345678901234@lid", "message": "secret lid text", "message_id": "lid1",
            })
        self.assertEqual(status, 200)
        self.assertTrue(data["ignored"])
        post.assert_not_called()
        events = core._list_wagate_events("uidA")
        self.assertEqual(events[0]["status"], "ignored: not allowed")
        self.assertIn("lid", events[0]["reason"].lower())
        self.assertIn("12345678901234", events[0]["sender"])
        self.assertNotIn("secret lid text", json.dumps(events))

    def test_lid_with_real_phone_field_is_allowed(self):
        self.configure_ready_tenant()
        self._add_number("919876543210", "Ravi")
        self._settings(enabled=True, limit_groups=False)
        sent, fake_post = self._post_spy([nvidia_message(content="Resolved answer.")])
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, data = self.call("POST", "/hook/uidA", {
                "from": "12345678901234@lid",
                "sender_pn": "919876543210",
                "message": "hello from lid",
                "message_id": "lid2",
            })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["answer"], "Resolved answer.")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["json"]["to"], "919876543210")

    def test_limit_groups_requires_sender_on_allow_list(self):
        tenant = self.configure_ready_tenant()
        tenant["privateChat"] = {"enabled": False, "limitGroups": True, "numbers": []}
        group_agent.save_tenant("uidA", tenant)
        self._add_number("919876543210", "Ravi")
        response = nvidia_message(content="Allowed in group.")
        sent, fake_post = self._post_spy([response])
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, allowed = self.call("POST", "/hook/uidA", {
                "event": "message.received", "from": "g1@g.us", "sender": "919876543210",
                "sender_name": "Ravi", "message": "@919000000001 status?",
                "message_id": "lg1", "mentions": ["919000000001"],
            })
            self.assertEqual(status, 200, allowed)
            self.assertEqual(allowed["answer"], "Allowed in group.")
            self.assertEqual(len(sent), 1)
            with mock.patch.object(core.requests, "post") as post:
                status, _, denied = self.call("POST", "/hook/uidA", {
                    "event": "message.received", "from": "g1@g.us", "sender": "919777777777",
                    "sender_name": "Other", "message": "@919000000001 secret group text",
                    "message_id": "lg2", "mentions": ["919000000001"],
                })
        self.assertEqual(status, 200)
        self.assertTrue(denied["ignored"])
        self.assertEqual(denied["reason"], "not_allowed")
        post.assert_not_called()
        events = core._list_wagate_events("uidA")
        self.assertEqual(events[0]["status"], "ignored: not allowed")
        self.assertEqual(events[0]["sender"], "919777777777")
        self.assertNotIn("secret group text", json.dumps(events))

    def test_empty_allow_list_allows_everyone(self):
        self.configure_ready_tenant()
        self._settings(enabled=True, limit_groups=True)
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertEqual(state["privateChat"]["numbers"], [])
        sent, fake_post = self._post_spy([
            nvidia_message(content="Private open answer."),
            nvidia_message(content="Group open answer."),
        ])
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, data = self.call("POST", "/hook/uidA", {
                "from": "919888888888", "message": "hello privately", "message_id": "open1",
            })
            self.assertEqual(status, 200, data)
            self.assertEqual(data["answer"], "Private open answer.")
            self.assertTrue(data.get("private"))
            self.assertEqual(sent[0]["json"]["to"], "919888888888")
            status, _, group_data = self.call("POST", "/hook/uidA", {
                "event": "message.received", "from": "g1@g.us", "sender": "919777777777",
                "sender_name": "Ravi", "message": "@919000000001 status?",
                "message_id": "open2", "mentions": ["919000000001"],
            })
            self.assertEqual(status, 200, group_data)
            self.assertEqual(group_data["answer"], "Group open answer.")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1]["json"]["to"], "g1@g.us")

    def test_allow_list_is_isolated_per_tenant(self):
        self.configure_ready_tenant("uidA", "alice")
        self.configure_ready_tenant("uidB", "bob")
        self._add_number("919876543210", "Ravi", headers=self.headers_a)
        self._add_number("919111111111", "Bob contact", headers=self.headers_b)
        self._settings(enabled=True, limit_groups=False, headers=self.headers_a)
        self._settings(enabled=True, limit_groups=False, headers=self.headers_b)
        # Bob has a different allowed number, so Alice's list must not authorize Bob.
        with mock.patch.object(core.requests, "post") as post:
            status, _, denied = self.call("POST", "/hook/uidB", {
                "from": "919876543210", "message": "hello", "message_id": "iso1",
            })
        self.assertEqual(status, 200)
        self.assertTrue(denied["ignored"])
        post.assert_not_called()
        b_events = core._list_wagate_events("uidB")
        self.assertEqual(b_events[0]["status"], "ignored: not allowed")
        self.assertEqual(core._list_wagate_events("uidA"), [])
        state_b = self.call("GET", "/api/tenant/state", headers=self.headers_b)[2]
        self.assertEqual([n["number"] for n in state_b["privateChat"]["numbers"]], ["919111111111"])

        sent, fake_post = self._post_spy([nvidia_message(content="Alice answer.")])
        with mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, allowed = self.call("POST", "/hook/uidA", {
                "from": "919876543210", "message": "hello", "message_id": "iso2",
            })
        self.assertEqual(status, 200, allowed)
        self.assertEqual(allowed["answer"], "Alice answer.")
        self.assertEqual(len(sent), 1)

    def test_number_normalisation_and_rejection(self):
        status, _, data = self._add_number("+91 (98765) 43210", "Ravi")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["privateChat"]["numbers"], [{"number": "919876543210", "name": "Ravi", "sources": []}])
        # Re-adding normalises and updates the name without creating duplicates.
        status, _, data = self._add_number("91-98765-43210", "Ravi Kumar")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["privateChat"]["numbers"], [{"number": "919876543210", "name": "Ravi Kumar", "sources": []}])
        for bad in ("1234567", "1234567890123456", "not-a-number", ""):
            status, _, err = self._add_number(bad, "Bad")
            self.assertEqual(status, 400, bad)
            self.assertIn("8 to 15", err["error"])
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertIn("brand", state)
        self.assertEqual(state["account"]["uid"], "uidA")
        self.assertIn("allowStdio", state)
        status, _, removed = self.call("POST", "/api/tenant/allowed", {
            "action": "remove", "number": "+91 98765 43210",
        }, headers=self.headers_a)
        self.assertEqual(status, 200, removed)
        self.assertEqual(removed["privateChat"]["numbers"], [])
        status, _, updated = self._settings(enabled=True, limit_groups=True)
        self.assertEqual(status, 200)
        self.assertTrue(updated["privateChat"]["enabled"])
        self.assertTrue(updated["privateChat"]["limitGroups"])

    def test_stdio_transport_refused_when_allow_stdio_false(self):
        with mock.patch.dict(os.environ, {"ALLOW_STDIO": "0"}):
            state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
            self.assertFalse(state["allowStdio"])
            status, _, data = self.call("POST", "/api/tenant/tools", {
                "type": "mcp", "transport": "stdio", "name": "Local",
                "command": "echo hello", "auth": "none", "authValue": "",
            }, headers=self.headers_a)
        self.assertEqual(status, 400)
        self.assertIn("stdio", data["error"].lower())
        self.assertIn("disabled", data["error"].lower())

    def test_tool_state_metadata_and_oauth_rejection(self):
        with mock.patch.object(security, "validate_url", return_value="https://api.example.com/v1"):
            status, _, created = self.call("POST", "/api/tenant/tools", {
                "type": "rest", "transport": "rest", "name": "Billing API",
                "url": "https://api.example.com/v1", "auth": "bearer",
                "authValue": "rest-token", "readOnly": True,
                "endpoints": [{"name": "collected", "method": "GET", "path": "/collected"}],
            }, headers=self.headers_a)
        self.assertEqual(status, 200, created)
        state = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        tool = state["tools"][0]
        self.assertEqual(tool["transport"], "rest")
        self.assertEqual(tool["auth"], "bearer")
        self.assertEqual(tool["command"], "")
        self.assertNotIn("rest-token", json.dumps(state))
        with mock.patch.object(security, "validate_url", side_effect=lambda u: u), \
                mock.patch.object(security, "safe_request", return_value=(404, {}, b"")):
            status, _, rejected = self.call("POST", "/api/tenant/tools", {
                "type": "mcp", "transport": "http", "name": "OAuth MCP",
                "url": "https://mcp.example.com/mcp", "auth": "oauth", "authValue": "",
            }, headers=self.headers_a)
        self.assertEqual(status, 400)
        self.assertIn("oauth", rejected["error"].lower())
        status, _, rest_oauth = self.call("POST", "/api/tenant/tools", {
            "type": "rest", "transport": "rest", "name": "REST OAuth",
            "url": "https://api.example.com/v1", "auth": "oauth", "authValue": "",
        }, headers=self.headers_a)
        self.assertEqual(status, 400)
        self.assertIn("paste", rest_oauth["error"].lower())


class UpstreamOAuthTests(TenantBase):
    MCP_URL = "https://mcp.example.com/mcp"
    AUTH_BASE = "https://auth.example.com"

    def _fake_http(self, calls):
        resource_meta = {
            "resource": self.MCP_URL,
            "authorization_servers": [self.AUTH_BASE],
            "scopes_supported": ["mcp:tools"],
        }
        auth_meta = {
            "issuer": self.AUTH_BASE,
            "authorization_endpoint": f"{self.AUTH_BASE}/authorize",
            "token_endpoint": f"{self.AUTH_BASE}/token",
            "registration_endpoint": f"{self.AUTH_BASE}/register",
            "token_endpoint_auth_methods_supported": ["client_secret_post"],
            "scopes_supported": ["offline_access"],
        }

        def fake(method, url, **kwargs):
            calls.append({"method": method, "url": url, **kwargs})
            if url == self.MCP_URL and method == "POST":
                return 401, {
                    "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource"',
                }, b""
            if url == "https://mcp.example.com/.well-known/oauth-protected-resource":
                return 200, {}, json.dumps(resource_meta).encode()
            if url == f"{self.AUTH_BASE}/.well-known/oauth-authorization-server":
                return 200, {}, json.dumps(auth_meta).encode()
            if url == f"{self.AUTH_BASE}/register":
                return 201, {}, json.dumps({
                    "client_id": "cid", "client_secret": "csecret",
                    "token_endpoint_auth_method": "client_secret_post",
                }).encode()
            if url == f"{self.AUTH_BASE}/token":
                return 200, {}, json.dumps({
                    "access_token": "at-1", "refresh_token": "rt-1",
                    "expires_in": 3600, "token_type": "Bearer",
                }).encode()
            return 404, {}, b""

        return fake

    def test_oauth_start_callback_stores_encrypted_tokens_and_is_single_use(self):
        calls = []
        payload = {
            "type": "mcp", "transport": "http", "name": "OAuth MCP",
            "url": self.MCP_URL, "auth": "oauth", "authValue": "",
        }
        with mock.patch.object(security, "validate_url", side_effect=lambda u: u), \
                mock.patch.object(security, "safe_request", side_effect=self._fake_http(calls)):
            status, _, started = self.call("POST", "/api/tenant/tools", payload, headers=self.headers_a)
        self.assertEqual(status, 200, started)
        self.assertTrue(started["ok"])
        self.assertTrue(started["requiresAuth"])
        auth_url = started["authUrl"]
        self.assertTrue(auth_url.startswith(f"{self.AUTH_BASE}/authorize?"))
        query = parse_qs(urlparse(auth_url).query)
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["client_id"], ["cid"])
        self.assertEqual(query["redirect_uri"], [
            "https://dam-whatsapp-agent.vercel.app/api/tenant/tools/oauth/callback",
        ])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["scope"], ["mcp:tools"])
        self.assertEqual(query["resource"], [self.MCP_URL])
        self.assertEqual(len(query["code_challenge"][0]), 43)
        self.assertEqual(group_agent.get_tenant("uidA")["tools"], [])

        state = query["state"][0]
        tool_list = [{"name": "search", "description": "Search docs",
                      "inputSchema": {"type": "object", "properties": {}}}]
        with mock.patch.object(security, "validate_url", side_effect=lambda u: u), \
                mock.patch.object(security, "safe_request", side_effect=self._fake_http(calls)), \
                mock.patch.object(tool_layer, "mcp_list_tools", return_value=tool_list) as list_mock:
            status, headers, page = self.call(
                "GET", "/api/tenant/tools/oauth/callback",
                query={"code": ["auth-code"], "state": [state]},
            )
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("Connected", page)
        self.assertIn("/console#mcp", page)
        token_call = [c for c in calls if c["url"] == f"{self.AUTH_BASE}/token"][0]
        form = token_call["data"]
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code"], "auth-code")
        self.assertEqual(form["client_id"], "cid")
        self.assertEqual(form["client_secret"], "csecret")
        self.assertEqual(form["resource"], self.MCP_URL)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(form["code_verifier"].encode()).digest()
        ).decode().rstrip("=")
        self.assertEqual(challenge, query["code_challenge"][0])
        list_mock.assert_called_once()
        spec = list_mock.call_args.args[0]
        self.assertEqual(spec["auth"], "oauth")
        self.assertEqual(spec["authValue"], "at-1")

        stored = group_agent.get_tenant("uidA")["tools"][0]
        self.assertEqual(stored["name"], "OAuth MCP")
        self.assertEqual(stored["auth"], "oauth")
        self.assertEqual(stored["status"], "ok")
        self.assertEqual(stored["toolCount"], 1)
        self.assertTrue(stored["authValue"].startswith("enc:"))
        self.assertTrue(stored["oauthRefreshToken"].startswith("enc:"))
        self.assertTrue(stored["oauthClientSecret"].startswith("enc:"))
        self.assertEqual(security.decrypt_secret(stored["authValue"]), "at-1")
        self.assertEqual(security.decrypt_secret(stored["oauthRefreshToken"]), "rt-1")
        self.assertEqual(security.decrypt_secret(stored["oauthClientSecret"]), "csecret")
        self.assertGreater(stored["oauthExpiresAt"], time.time() + 3000)
        state_payload = self.call("GET", "/api/tenant/state", headers=self.headers_a)[2]
        self.assertEqual(state_payload["tools"][0]["auth"], "oauth")
        self.assertNotIn("at-1", json.dumps(state_payload))

        # Callback state cannot be replayed.
        with mock.patch.object(security, "validate_url", side_effect=lambda u: u), \
                mock.patch.object(security, "safe_request", side_effect=self._fake_http(calls)), \
                mock.patch.object(tool_layer, "mcp_list_tools", return_value=tool_list):
            status, _, replay = self.call(
                "GET", "/api/tenant/tools/oauth/callback",
                query={"code": ["again"], "state": [state]},
            )
        self.assertEqual(status, 200)
        self.assertIn("invalid or has expired", replay)
        self.assertEqual(len(group_agent.get_tenant("uidA")["tools"]), 1)

    def test_oauth_refresh_updates_tokens_and_uses_client_secret_basic(self):
        tenant = group_agent.get_tenant("uidA")
        tools = [{"name": "send", "description": "Send mail",
                  "inputSchema": {"type": "object", "properties": {}}}]
        tool = {
            "id": "tool_refresh", "type": "mcp", "transport": "http", "name": "Mail MCP",
            "url": self.MCP_URL, "auth": "oauth",
            "authValue": security.encrypt_secret("old-access"),
            "oauthRefreshToken": security.encrypt_secret("rt-old"),
            "oauthExpiresAt": time.time() + 3600,
            "oauthTokenEndpoint": f"{self.AUTH_BASE}/token",
            "oauthClientId": "cid",
            "oauthClientSecret": security.encrypt_secret("csecret"),
            "oauthClientAuthMethod": "client_secret_basic",
            "oauthResource": self.MCP_URL,
            "enabled": True, "inLink": True, "status": "ok",
            "toolCount": 1, "tools": tools, "cacheAt": 0,
        }
        tenant["tools"].append(tool)
        group_agent.save_tenant("uidA", tenant)

        # Fresh tokens are not refreshed.
        with mock.patch.object(security, "safe_request") as safe:
            spec = group_agent._tool_spec(tool, tenant)
        safe.assert_not_called()
        self.assertEqual(spec["authValue"], "old-access")

        def fake_token(method, url, **kwargs):
            self.assertEqual(method, "POST")
            self.assertEqual(url, f"{self.AUTH_BASE}/token")
            return 200, {}, json.dumps({
                "access_token": "new-access", "refresh_token": "rt-new",
                "expires_in": 7200, "token_type": "Bearer",
            }).encode()

        tool["oauthExpiresAt"] = time.time() - 60
        with mock.patch.object(security, "safe_request", side_effect=fake_token) as safe, \
                mock.patch.object(tool_layer, "mcp_list_tools", return_value=tools) as list_mock:
            status, _, tested = self.call(
                "POST", "/api/tenant/tools/test", {"id": "tool_refresh"}, headers=self.headers_a,
            )
        self.assertEqual(status, 200, tested)
        self.assertEqual(tested["toolCount"], 1)
        args, kwargs = safe.call_args
        self.assertEqual(kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(kwargs["data"]["refresh_token"], "rt-old")
        self.assertEqual(kwargs["data"]["client_id"], "cid")
        self.assertNotIn("client_secret", kwargs["data"])
        expected = base64.b64encode(b"cid:csecret").decode("ascii")
        self.assertEqual(kwargs["headers"]["Authorization"], f"Basic {expected}")
        self.assertEqual(list_mock.call_args.args[0]["authValue"], "new-access")
        stored = group_agent.get_tenant("uidA")["tools"][0]
        self.assertEqual(security.decrypt_secret(stored["authValue"]), "new-access")
        self.assertEqual(security.decrypt_secret(stored["oauthRefreshToken"]), "rt-new")
        self.assertGreater(stored["oauthExpiresAt"], time.time() + 7000)


class RegistrationAndContactTests(TenantBase):
    def setUp(self):
        super().setUp()
        core._CONTACT_MEMORY.clear()
        self._clean_env = mock.patch.dict(os.environ, {"ADMIN_EMAIL": "", "SMTP_HOST": "", "RESEND_API_KEY": ""}, clear=False)
        self._clean_env.start()
        self.addCleanup(self._clean_env.stop)

    def _register_payload(self, **overrides):
        payload = {
            "action": "register",
            "company": "Acme Traders",
            "plan": "paid",
            "name": "Asha Rao",
            "phone": "+91 98765 43210",
            "email": "asha@example.com",
            "password": "strongpass1",
            "confirmPassword": "strongpass1",
        }
        payload.update(overrides)
        return payload

    def test_register_requires_company_valid_plan_and_phone_length(self):
        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None):
            cases = [
                (self._register_payload(company=""), "company"),
                (self._register_payload(company="   "), "company"),
                (self._register_payload(plan="gold"), "plan"),
                (self._register_payload(phone="1234567"), "phone"),
                (self._register_payload(phone="1234567890123456"), "phone"),
            ]
            for payload, needle in cases:
                status, _, data = self.call("POST", "/api/auth/register", payload)
                self.assertEqual(status, 400, (payload, data))
                self.assertIn(needle, data["error"].lower())
                self.assertFalse(any(u.get("email") == "asha@example.com" for u in self.users.values()))

    def test_register_saves_company_plan_and_uses_company_as_workspace(self):
        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None):
            status, _, data = self.call("POST", "/api/auth/register", self._register_payload())
        self.assertEqual(status, 200, data)
        session = data["session"]
        self.assertEqual(session["company"], "Acme Traders")
        user = next(u for u in self.users.values() if u.get("email") == "asha@example.com")
        self.assertEqual(user["company"], "Acme Traders")
        self.assertEqual(user["plan"], "paid")
        headers = {"X-User-Id": session["uid"], "X-Session-Token": session["token"]}
        status, _, state = self.call("GET", "/api/tenant/state", headers=headers)
        self.assertEqual(status, 200, state)
        self.assertEqual(state["workspace"], "Acme Traders")
        self.assertEqual(state["plan"], "paid")

    def test_landing_and_app_pages_are_served(self):
        status, headers, landing = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("Turn WhatsApp into your team", landing)
        status, headers, app_page = self.call("GET", "/app")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("smartest", app_page.lower())
        self.assertNotEqual(landing, app_page)

    def _contact_payload(self, **overrides):
        payload = {
            "name": "Ravi Kumar",
            "company": "Ravi Stores",
            "phone": "+91 90000 00001",
            "email": "ravi@example.com",
            "topic": "paid",
            "message": "Please help us connect our WhatsApp number.",
        }
        payload.update(overrides)
        return payload

    def test_contact_validation_rejects_missing_and_overlong_fields(self):
        bad = [
            self._contact_payload(name=""),
            self._contact_payload(message="   "),
            self._contact_payload(phone="", email=""),
            self._contact_payload(email="not-an-email"),
            self._contact_payload(name="x" * 121),
            self._contact_payload(message="x" * 4001),
        ]
        for payload in bad:
            status, _, data = self.call("POST", "/api/contact", payload, headers={"X-Forwarded-For": "198.51.100.1"})
            self.assertEqual(status, 400, (payload, data))
            self.assertFalse(data["ok"])
        self.assertEqual(core._CONTACT_MEMORY, [])

    def test_contact_saves_message_admin_lists_and_notifies(self):
        with mock.patch.dict(os.environ, {"ADMIN_EMAIL": "a@example.com"}, clear=False), \
                mock.patch.object(core, "_send_admin_notification", return_value=True) as notify:
            status, _, data = self.call(
                "POST", "/api/contact", self._contact_payload(),
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            self.assertEqual(status, 200, data)
            self.assertEqual(data, {"ok": True})
            notify.assert_called_once()
            notified = notify.call_args.args[0]
            self.assertEqual(notified["message"], "Please help us connect our WhatsApp number.")

            status, _, unauth = self.call("GET", "/api/contact/messages")
            self.assertEqual(status, 401)
            self.assertFalse(unauth["ok"])
            status, _, forbidden = self.call("GET", "/api/contact/messages", headers=self.headers_b)
            self.assertEqual(status, 403)
            self.assertFalse(forbidden["ok"])
            status, _, listed = self.call("GET", "/api/contact/messages", headers=self.headers_a)
        self.assertEqual(status, 200, listed)
        self.assertEqual(len(listed["messages"]), 1)
        message = listed["messages"][0]
        self.assertEqual(message["name"], "Ravi Kumar")
        self.assertEqual(message["company"], "Ravi Stores")
        self.assertEqual(message["topic"], "paid")
        self.assertEqual(message["message"], "Please help us connect our WhatsApp number.")
        self.assertEqual(message["ip"], "203.0.113.10")

    def test_contact_rate_limit_is_five_per_hour_per_ip(self):
        ip = "203.0.113.77"
        for index in range(5):
            status, _, data = self.call(
                "POST", "/api/contact", self._contact_payload(name=f"User {index}", email=f"u{index}@example.com"),
                headers={"X-Forwarded-For": ip},
            )
            self.assertEqual(status, 200, (index, data))
        status, _, limited = self.call(
            "POST", "/api/contact", self._contact_payload(name="Sixth", email="six@example.com"),
            headers={"X-Forwarded-For": ip},
        )
        self.assertEqual(status, 429)
        self.assertFalse(limited["ok"])
        status, _, other = self.call(
            "POST", "/api/contact", self._contact_payload(name="Other IP", email="other@example.com"),
            headers={"X-Forwarded-For": "203.0.113.88"},
        )
        self.assertEqual(status, 200, other)
        self.assertEqual(len(core._CONTACT_MEMORY), 6)


class KnowledgeUploadTests(TenantBase):
    """Uploads a .txt/.md/.pdf to /api/tenant/knowledge via multipart/form-data."""

    @staticmethod
    def _multipart(filename, mime, data, field="file"):
        boundary = "----kbTestBoundary7f3a"
        head = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n").encode("utf-8")
        body = head + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return body, f"multipart/form-data; boundary={boundary}"

    def _upload(self, filename, mime, data):
        body, ctype = self._multipart(filename, mime, data)
        return self.call("POST", "/api/tenant/knowledge", raw=body,
                         headers={**self.headers_a, "Content-Type": ctype})

    def test_upload_txt_adds_chunks(self):
        group_agent.save_tenant("uidA", group_agent.get_tenant("uidA"))
        before = len(group_agent.get_tenant("uidA").get("knowledge") or [])
        status, _, data = self._upload("prices.txt", "text/plain",
                                      b"Widget costs Rs 100 each.\nBulk 10 for Rs 900.\n")
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("ok"))
        self.assertGreaterEqual(data.get("added", 0), 1)
        after = group_agent.get_tenant("uidA").get("knowledge") or []
        self.assertEqual(len(after), before + data["added"])
        texts = " ".join(str(c.get("text", "")) for c in after)
        self.assertIn("Widget costs", texts)
        sources = " ".join(str(c.get("source", "")) for c in after[len(group_agent.get_tenant("uidA").get("knowledge") or []) - data["added"]:])
        self.assertIn("prices.txt", sources)

    def test_upload_md_adds_chunks(self):
        status, _, data = self._upload("policy.md", "text/markdown",
                                      b"# Policy\nRefunds within 30 days.\n")
        self.assertEqual(status, 200, data)
        self.assertGreaterEqual(data.get("added", 0), 1)

    def test_unsupported_type_rejected(self):
        status, _, data = self._upload("evil.exe", "application/octet-stream", b"MZ\x90\x00")
        self.assertEqual(status, 400)
        self.assertFalse(data.get("ok"))
        self.assertIn("Unsupported", data.get("error", ""))

    def test_missing_file_rejected(self):
        boundary = "----kbTestBoundary7f3a"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nT\r\n--{boundary}--\r\n").encode()
        status, _, data = self.call(
            "POST", "/api/tenant/knowledge", raw=body,
            headers={**self.headers_a, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(status, 400)
        self.assertFalse(data.get("ok"))


if __name__ == "__main__":
    unittest.main()
