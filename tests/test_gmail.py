"""Tests for the Gmail OAuth tools and storage."""

import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["APP_SECRET_KEY"] = "unit-test-secret-key"
os.environ["GOOGLE_CLIENT_ID"] = "test-client"
os.environ["GOOGLE_CLIENT_SECRET"] = "test-secret"
os.environ["ALLOW_PRIVATE_FETCH_FOR_TESTS"] = "1"

import security  # noqa: E402
import gmail  # noqa: E402
import gmail_store  # noqa: E402

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


GMAIL_BASE = "http://127.0.0.1:9998/gmail/v1"


def _payload():
    return {
        "id": "m1", "threadId": "t1", "labelIds": ["INBOX"], "snippet": "hello",
        "internalDate": "1700000000000",
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": "sender@example.com"},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": "Test"},
                {"name": "Message-ID", "value": "<abc@example.com>"},
                {"name": "References", "value": "<root@example.com>"},
            ],
            "parts": [{"mimeType": "text/plain", "body": {"data": "SGVsbG8sIHRoaXMgaGlkZGVu"}}],
        },
    }


class MockGmailServer:
    def __init__(self):
        self.last_path = None
        self.last_body = None
        self.last_auth = None
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 9998), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _path(self):
                return self.path.split("/gmail/v1")[-1]

            def do_GET(self):
                path = self._path()
                outer.last_path = path
                outer.last_auth = self.headers.get("Authorization")
                if path.startswith("/token"):
                    return self._send(200, {"access_token": "refreshed_access", "expires_in": 3600,
                                            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly https://www.googleapis.com/auth/gmail.send openid email profile",
                                            "token_type": "Bearer"})
                if path.startswith("/users/me/messages/"):
                    return self._send(200, _payload())
                if path.startswith("/users/me/threads"):
                    return self._send(200, {"id": "t1", "messageCount": 1, "snippet": "hello", "messages": [_payload()]})
                if path.startswith("/users/me/labels"):
                    return self._send(200, {"labels": [{"id": "INBOX", "name": "INBOX", "type": "system"}]})
                if path.startswith("/users/me/messages"):
                    return self._send(200, {"messages": [{"id": "m1"}, {"id": "m2"}]})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.last_body = body
                outer.last_path = self._path()
                outer.last_auth = self.headers.get("Authorization")
                path = outer.last_path
                if path.startswith("/token"):
                    return self._send(200, {"access_token": "refreshed_access", "expires_in": 3600,
                                            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly https://www.googleapis.com/auth/gmail.send openid email profile",
                                            "token_type": "Bearer"})
                if path.startswith("/users/me/messages/send"):
                    return self._send(200, {"id": "sent1", "threadId": "t1", "labelIds": ["SENT"]})
                if path.startswith("/revoke"):
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "not found"})

        return H

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class GmailToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = MockGmailServer()
        gmail.GMAIL_API_BASE = GMAIL_BASE
        gmail.GOOGLE_TOKEN_URL = "http://127.0.0.1:9998/token"
        gmail.GOOGLE_REVOKE_URL = "http://127.0.0.1:9998/revoke"

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        self.uid = "uid-gmail"
        gmail_store.delete_account(self.uid, "me@example.com")
        gmail_store.save_account(self.uid, {
            "accountKey": "me@example.com",
            "email": "me@example.com",
            "accessToken": security.encrypt_secret("access123"),
            "refreshToken": security.encrypt_secret("refresh123"),
            "expiresAt": time.time() + 3600,
            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly https://www.googleapis.com/auth/gmail.send openid email profile",
            "connectedAt": time.time(),
            "isDefault": True,
        })
        self.tenant = {"uid": self.uid, "gmail": {"enabled": True, "agents": ["recruiter", "freelance"]}}

    def test_search_and_get_email(self):
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {"query": "hello", "max_results": 2})
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["messages"][0]["subject"], "Test")
        self.assertEqual(data["messages"][0]["from"], "sender@example.com")
        result = gmail.execute_gmail_tool(self.tenant, "get_email", {"message_id": "m1"})
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["message"]["subject"], "Test")
        self.assertEqual(data["message"]["body"]["text"], "Hello, this hidden")

    def test_labels_and_thread(self):
        result = gmail.execute_gmail_tool(self.tenant, "list_labels", {})
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["labels"][0]["name"], "INBOX")
        result = gmail.execute_gmail_tool(self.tenant, "get_email_thread", {"thread_id": "t1"})
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["id"], "t1")
        self.assertEqual(len(data["messages"]), 1)

    def test_send_and_reply(self):
        result = gmail.execute_gmail_tool(self.tenant, "send_email", {
            "to": "a@b.com", "subject": "Hi", "body": "Hello",
        })
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["id"], "sent1")
        result = gmail.execute_gmail_tool(self.tenant, "reply_email", {
            "message_id": "m1", "body": "Reply body",
        })
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["subject"], "Re: Test")
        self.assertEqual(data["to"], "sender@example.com")

    def test_refresh_when_expired(self):
        gmail_store.save_account(self.uid, {
            "accountKey": "me@example.com",
            "email": "me@example.com",
            "accessToken": security.encrypt_secret("old_access"),
            "refreshToken": security.encrypt_secret("refresh123"),
            "expiresAt": time.time() - 10,
            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly https://www.googleapis.com/auth/gmail.send openid email profile",
            "connectedAt": time.time(),
            "isDefault": True,
        })
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {"query": "hello"})
        self.assertTrue(result["ok"])
        self.assertIn("Bearer refreshed_access", self.server.last_auth)

    def test_multi_account_selection(self):
        gmail_store.save_account(self.uid, {
            "accountKey": "second@example.com",
            "email": "second@example.com",
            "accessToken": security.encrypt_secret("second_access"),
            "refreshToken": security.encrypt_secret("second_refresh"),
            "expiresAt": time.time() + 3600,
            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly openid email profile",
            "connectedAt": time.time(),
            "isDefault": False,
        })
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {"account": "second@example.com"})
        self.assertTrue(result["ok"])
        data = json.loads(result["text"])
        self.assertEqual(data["account"], "second@example.com")
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {})
        data = json.loads(result["text"])
        self.assertEqual(data["account"], "me@example.com")

    def test_no_account_returns_clear_error(self):
        gmail_store.delete_account(self.uid, "me@example.com")
        gmail_store.delete_account(self.uid, "second@example.com")
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {})
        self.assertFalse(result["ok"])
        self.assertIn("No Gmail account is connected", result["text"])

    def test_scope_denied(self):
        gmail_store.save_account(self.uid, {
            "accountKey": "me@example.com",
            "email": "me@example.com",
            "accessToken": security.encrypt_secret("access123"),
            "refreshToken": security.encrypt_secret("refresh123"),
            "expiresAt": time.time() + 3600,
            "scope": "https://www.googleapis.com/auth/gmail.messages.readonly openid email profile",
            "connectedAt": time.time(),
            "isDefault": True,
        })
        result = gmail.execute_gmail_tool(self.tenant, "send_email", {
            "to": "a@b.com", "subject": "Hi", "body": "Hello",
        })
        self.assertFalse(result["ok"])
        self.assertIn("missing the required scope", result["text"])

    def test_secrets_not_leaked(self):
        result = gmail.execute_gmail_tool(self.tenant, "search_emails", {})
        self.assertTrue(result["ok"])
        for secret in ("access123", "refresh123", "test-secret"):
            self.assertNotIn(secret, result["text"])

    def test_definitions_available_when_accounts_exist(self):
        defs = gmail.gmail_definitions_for_tenant(self.tenant, allow_writes=True)
        names = [d["name"] for d in defs]
        self.assertEqual(names, list(gmail._TOOLS))
        defs = gmail.gmail_definitions_for_tenant({"uid": self.uid, "gmail": {"enabled": True}}, allow_writes=False)
        names = [d["name"] for d in defs]
        self.assertNotIn("send_email", names)
        self.assertNotIn("reply_email", names)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.uid = "store-uid"
        for a in gmail_store.list_accounts(self.uid):
            gmail_store.delete_account(self.uid, a["accountKey"])

    def test_save_list_get_default_and_delete(self):
        saved = gmail_store.save_account(self.uid, {
            "accountKey": "a@example.com",
            "email": "a@example.com",
            "accessToken": "enc",
            "refreshToken": "ref",
            "expiresAt": 100,
            "scope": "m",
            "connectedAt": 10,
            "isDefault": True,
        })
        self.assertTrue(saved)
        accounts = gmail_store.list_accounts(self.uid)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["email"], "a@example.com")
        self.assertNotIn("accessToken", accounts[0])
        rec = gmail_store.get_account(self.uid, "a@example.com", include_tokens=True)
        self.assertEqual(rec["accessToken"], "enc")
        rec = gmail_store.get_account(self.uid, "a@example.com", include_tokens=False)
        self.assertNotIn("accessToken", rec)
        self.assertTrue(gmail_store.set_default(self.uid, "a@example.com"))
        self.assertTrue(gmail_store.delete_account(self.uid, "a@example.com"))
        self.assertEqual(gmail_store.list_accounts(self.uid), [])

    def test_state_single_use(self):
        self.assertTrue(gmail_store.create_state("s1", self.uid, "", "https://example.com/cb", "verifier", "/console/gmail"))
        rec = gmail_store.pop_state("s1")
        self.assertEqual(rec["tenantUid"], self.uid)
        self.assertIsNone(gmail_store.pop_state("s1"))


if __name__ == "__main__":
    unittest.main()