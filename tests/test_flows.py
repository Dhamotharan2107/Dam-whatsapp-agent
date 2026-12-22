"""Smoke tests for the multi-agent router (no server required)."""

import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402


def reply(text="", button=None, user="tester"):
    return core.build_reply(user, text, button)


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.ok = 200 <= status_code < 400
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class AgentStateTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_default_agent_is_recruiter(self):
        self.assertEqual(core.active_agent()["id"], "recruiter")

    def test_switching_agent(self):
        self.assertTrue(core.set_active_agent("freelance"))
        self.assertEqual(core.active_agent()["id"], "freelance")
        self.assertFalse(core.set_active_agent("does-not-exist"))
        self.assertFalse(core.set_active_agent("clinic"))

    def test_all_agents_have_unique_ids(self):
        ids = [a["id"] for a in core.all_agents()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids, ["recruiter", "freelance"])
        self.assertNotIn("clinic", ids)


class ConversationTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_greeting_is_text_only(self):
        result = reply("hi")
        self.assertEqual(result["agent"]["id"], "recruiter")
        self.assertEqual(result["engine"], "flow")
        self.assertEqual([r["type"] for r in result["replies"]], ["text"])

    def test_clinic_agent_is_not_selectable(self):
        result = reply("use clinic")
        self.assertFalse(result["switched"])
        self.assertEqual(result["agent"]["id"], "recruiter")
        self.assertFalse(core.set_active_agent("clinic"))
        self.assertEqual(core.active_agent()["id"], "recruiter")

    def test_natural_language_switch_last_agent_wins(self):
        core.set_active_agent("recruiter")
        result = reply("stop recruiter and use freelance")
        self.assertTrue(result["switched"])
        self.assertEqual(result["agent"]["id"], "freelance")
        self.assertEqual(core.active_agent()["id"], "freelance")

    def test_switch_to_same_agent_acknowledges(self):
        result = reply("use recruiter")
        self.assertFalse(result["switched"])
        self.assertIn("already", result["replies"][0]["body"].lower())

    def test_recruiter_ctc_answer(self):
        core.set_active_agent("recruiter")
        result = reply("what is your expected CTC?")
        self.assertIn(result["engine"], {"kb", "ai", "handoff"})
        if result["engine"] == "kb":
            self.assertIn("7 to 8 LPA", result["replies"][0]["body"])

    def test_freelance_services_button_uses_kb_fallback(self):
        core.set_active_agent("freelance")
        with mock.patch.object(core, "_groq_answer", return_value=None):
            result = reply(button="F_SERVICES")
        self.assertEqual(result["agent"]["id"], "freelance")
        self.assertEqual(result["engine"], "kb")
        self.assertIn("website", result["replies"][0]["body"].lower())

    def test_quick_reply_label_uses_ai_not_canned_reply(self):
        core.set_active_agent("freelance")
        with mock.patch.object(
            core, "_groq_answer", return_value="Sure — here's how I can help."
        ) as groq:
            result = reply("Services")
        self.assertEqual(result["engine"], "ai")
        self.assertEqual(result["replies"][0]["body"], "Sure — here's how I can help.")
        self.assertEqual([r["type"] for r in result["replies"]], ["text"])
        groq.assert_called_once()
        self.assertEqual(groq.call_args.args[1], "Services")

    def test_greeting_after_history_uses_ai(self):
        core.set_active_agent("recruiter")
        with mock.patch.object(
            core, "_groq_answer", return_value="Hello again! What would you like to discuss?"
        ):
            first = reply("tell me about your experience")
            second = reply("hi")
        self.assertEqual(first["engine"], "ai")
        self.assertEqual(second["engine"], "ai")
        self.assertEqual(second["replies"][0]["body"], "Hello again! What would you like to discuss?")

    def test_opt_out(self):
        result = reply("stop")
        self.assertIn("unsubscribed", result["replies"][0]["body"].lower())

    def test_other_domain_offers_switch_in_text(self):
        core.set_active_agent("recruiter")
        result = reply("I need a website, WhatsApp chatbot and automation for my business")
        self.assertEqual([r["type"] for r in result["replies"]], ["text"])
        body = result["replies"][0]["body"].lower()
        self.assertIn("switch", body)
        self.assertIn("use freelance", body)

    def test_ai_reply_is_text_only(self):
        core.set_active_agent("recruiter")
        with mock.patch.object(core, "_groq_answer", return_value="Sure — tell me more."):
            result = reply("what can you do?")
        self.assertEqual(result["engine"], "ai")
        self.assertEqual([r["type"] for r in result["replies"]], ["text"])

    def test_switch_button_payload(self):
        core.set_active_agent("recruiter")
        result = reply(button="SWITCH_TO_freelance")
        self.assertEqual(result["agent"]["id"], "freelance")
        self.assertTrue(result["switched"])

    def test_custom_agent_round_trip(self):
        created = core.register_custom_agents([{
            "id": "support",
            "name": "Support Agent",
            "icon": "🎧",
            "description": "Orders, refunds and delivery help.",
            "keywords": ["refund", "order", "delivery"],
            "quickReplies": [{"title": "Track order"}, {"title": "Refund"}],
        }])
        self.assertIn("support", created)
        self.assertTrue(core.set_active_agent("support"))
        result = reply("where is my order")
        self.assertEqual(result["agent"]["id"], "support")
        self.assertEqual(result["agent"]["icon"], "🎧")


class HttpTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def call(self, method, path, payload=None, query=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers_out, raw = core.route(method, path, query or {}, body, headers)
        return status, headers_out, json.loads(raw.decode()) if raw else None

    def test_agent_endpoint(self):
        status, _, data = self.call("GET", "/api/agent")
        self.assertEqual(status, 200)
        self.assertEqual(data["active"], "recruiter")
        self.assertEqual([a["id"] for a in data["agents"]], ["recruiter", "freelance"])

    def test_agent_post_switch(self):
        status, _, data = self.call("POST", "/api/agent", {"active": "freelance"})
        self.assertEqual(status, 200)
        self.assertEqual(data["active"], "freelance")

    def test_agent_post_unknown(self):
        status, _, data = self.call("POST", "/api/agent", {"active": "nope"})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

    def test_chat_endpoint(self):
        status, _, data = self.call("POST", "/api/chat", {"from": "web-test", "text": "hello"})
        self.assertEqual(status, 200)
        self.assertEqual(data["agent"]["id"], "recruiter")
        self.assertTrue(data["replies"])

    def test_health_endpoint(self):
        status, _, data = self.call("GET", "/api")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("recruiter", data["agents"])
        self.assertIn("freelance", data["agents"])
        self.assertNotIn("clinic", data["agents"])

    def test_webhook_parse(self):
        payload = {
            "entry": [{"changes": [{"value": {"messages": [{
                "from": "919999999999",
                "id": "wamid.1",
                "type": "text",
                "text": {"body": "hi"},
            }]}}]}]
        }
        sender, msg_id, text, button = core.parse_incoming(payload)
        self.assertEqual(sender, "919999999999")
        self.assertEqual(text, "hi")
        self.assertIsNone(button)

    def test_parse_incoming_ignores_group_messages(self):
        group = "120363000000000000@g.us"
        cases = [
            {"event": "message.received", "from": group, "message": "hello", "message_id": "msg.group.flat"},
            {
                "event": "message.received",
                "data": {
                    "message": {"id": "m1", "type": "text", "text": "hello"},
                    "contact": {"id": "15551234567"},
                    "group_id": group,
                },
            },
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "from": group,
                                            "id": "wamid.group",
                                            "type": "text",
                                            "text": {"body": "hello"},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            },
            {
                "event": "message.received",
                "from": "15551234567",
                "is_group": True,
                "group_id": group,
                "message": "hello",
                "message_id": "msg.group.flag",
            },
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                sender, msg_id, text, button = core.parse_incoming(payload)
                self.assertIsNone(sender)
                self.assertIsNone(msg_id)
                self.assertEqual(text, "")
                self.assertIsNone(button)

    def _cleanup_events(self, scope):
        core._WAGATE_EVENTS_MEMORY.pop(scope, None)
        path = core._WAGATE_EVENTS_FILE
        try:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict) and scope in data:
                    data.pop(scope, None)
                    with open(path, "w", encoding="utf-8") as handle:
                        json.dump(data, handle, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _fake_user(self, uid, token="tok-test", wagate_token="wg-secret"):
        return {
            uid: {
                "uid": uid,
                "email": f"{uid}@example.com",
                "sessionToken": token,
                "config": {
                    "wagateUrl": "https://wagate.test/v1",
                    "wagateToken": wagate_token,
                    "groqKey": "",
                    "groqModel": "meta-llama/llama-3.1-8b-instant",
                },
                "mcpServers": [],
            }
        }

    def test_webhook_event_log_visible_for_authenticated_user(self):
        uid = "uidtestevt901"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "event": "message.received",
            "from": "919888777666",
            "message": "hi",
            "message_id": "msg.test.evt.1",
        }
        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", lambda *a, **k: {
                    "ok": True, "sent": 1, "total": 1,
                    "messageIds": ["msg.out.1"], "errors": [], "error": "",
                    "deviceId": k.get("device_id") or "dev-1",
                }):
            status, _, data = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        users = self._fake_user(uid)
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None):
            status, _, data = self.call(
                "GET", "/api/wagate",
                headers={"X-User-Id": uid, "X-Session-Token": "tok-test"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["events"])
        event = data["events"][0]
        self.assertEqual(event["status"], "replied")
        self.assertEqual(event["sender"], "919888777666")
        self.assertEqual(event["text"], "hi")
        self.assertTrue(event["replyPreview"])

    def test_webhook_duplicate_message_is_not_processed_twice(self):
        uid = "uidtestevt905"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "event": "message.received",
            "from": "919777666555",
            "message": "hi",
            "message_id": "msg.dup.test.1",
        }
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {
                "ok": True, "sent": 1, "total": 1,
                "messageIds": ["msg.out.dup.1"], "errors": [], "error": "",
                "deviceId": "dev-1",
            }

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            first = self.call("POST", f"/{uid}/webhook", payload)
            second = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(first[0], 200)
        self.assertTrue(first[2]["ok"])
        self.assertEqual(second[0], 200)
        self.assertTrue(second[2].get("duplicate"))
        self.assertEqual(len(delivered), 1)

    def test_webhook_retry_with_new_event_id_uses_nested_message_id(self):
        uid = "uidtestevt907"
        self.addCleanup(self._cleanup_events, uid)
        base = {
            "type": "message.received",
            "data": {
                "channel": "whatsapp",
                "message": {"id": 48213, "wamid": "wamid.retry.same", "type": "text", "text": "hello retry"},
                "contact": {"id": "15551234567"},
            },
        }
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {
                "ok": True, "sent": 1, "total": 1,
                "messageIds": ["msg.out.retry.1"], "errors": [], "error": "",
                "deviceId": "dev-1",
            }

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            first = self.call("POST", f"/{uid}/webhook", {**base, "id": "evt_retry_a"})
            second = self.call("POST", f"/{uid}/webhook", {**base, "id": "evt_retry_b"})
        self.assertTrue(first[2]["ok"])
        self.assertTrue(second[2].get("duplicate"))
        self.assertEqual(len(delivered), 1)

    def test_webhook_content_fallback_dedupes_without_message_id(self):
        uid = "uidtestevt906"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "event": "message.received",
            "from": "919777666444",
            "message": "duplicate content fallback test",
        }
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {
                "ok": True, "sent": 1, "total": 1,
                "messageIds": ["msg.out.dup.2"], "errors": [], "error": "",
                "deviceId": "dev-1",
            }

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            first = self.call("POST", f"/{uid}/webhook", payload)
            second = self.call("POST", f"/{uid}/webhook", payload)
        self.assertTrue(first[2]["ok"])
        self.assertTrue(second[2].get("duplicate"))
        self.assertEqual(len(delivered), 1)

    def test_webhook_duplicate_content_with_new_ids_is_ignored(self):
        uid = "uidtestevt908"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "event": "message.received",
            "from": "919777666333",
            "message": "duplicate content with new ids",
            "message_id": "msg.content.new.1",
        }
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {
                "ok": True, "sent": 1, "total": 1,
                "messageIds": ["msg.out.dup.3"], "errors": [], "error": "",
                "deviceId": "dev-1",
            }

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            first = self.call("POST", f"/{uid}/webhook", payload)
            second = self.call(
                "POST", f"/{uid}/webhook",
                {**payload, "message_id": "msg.content.new.2"},
            )
        self.assertTrue(first[2]["ok"])
        self.assertTrue(second[2].get("duplicate"))
        self.assertEqual(len(delivered), 1)

    def test_webhook_paused_does_not_generate_or_send(self):
        uid = "uidtestpause801"
        users = self._fake_user(uid)
        self.addCleanup(self._cleanup_events, uid)
        self.addCleanup(core.CONFIG_OVERRIDE.pop, "whatsappEnabled", None)
        users[uid]["config"]["whatsappEnabled"] = False
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {"ok": True, "sent": 1, "total": 1, "messageIds": ["msg.out.pause"], "errors": [], "error": "", "deviceId": "dev-1"}

        payload = {"event": "message.received", "from": "919666555444", "message": "hello", "message_id": "msg.pause.1"}
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            status, _, data = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ignored"))
        self.assertTrue(data.get("disabled"))
        self.assertEqual(delivered, [])
        event = core._list_wagate_events(uid)[0]
        self.assertEqual(event["status"], "paused")
        self.assertIn("switched off", event["reason"].lower())

        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_users", lambda users: None), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None):
            status, _, data = self.call(
                "POST", "/api/auth/wagate",
                {"uid": uid, "token": "tok-test", "whatsappEnabled": True},
                headers={"X-User-Id": uid, "X-Session-Token": "tok-test"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["session"]["config"]["whatsappEnabled"])
        self.assertTrue(users[uid]["config"]["whatsappEnabled"])

        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            status, _, data = self.call("POST", f"/{uid}/webhook", {**payload, "message_id": "msg.pause.2"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "919666555444")

    def test_group_message_is_not_replied_or_delivered(self):
        uid = "uidtestgroup901"
        users = self._fake_user(uid)
        self.addCleanup(self._cleanup_events, uid)
        delivered = []

        def fake_deliver(*args, **kwargs):
            delivered.append(args)
            return {"ok": True, "sent": 1, "total": 1, "messageIds": ["msg.out.group"], "errors": [], "error": "", "deviceId": "dev-1"}

        payload = {
            "event": "message.received",
            "from": "120363000000000000@g.us",
            "message": "hello group",
            "message_id": "msg.group.route.1",
        }
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(core, "build_reply", side_effect=AssertionError("group reply generated")), \
                mock.patch.object(core, "deliver", fake_deliver):
            status, _, data = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["ignored"])
        self.assertEqual(data["reason"], "group_message")
        self.assertEqual(delivered, [])
        event = core._list_wagate_events(uid)[0]
        self.assertEqual(event["status"], "ignored")
        self.assertEqual(event["reason"], "Group messages are not answered")

    def test_wagate_endpoint_requires_auth(self):
        status, _, data = self.call("GET", "/api/wagate")
        self.assertEqual(status, 401)
        self.assertFalse(data["ok"])

    def test_wagate_token_check_and_test_send(self):
        uid = "uidtestwg801"
        users = self._fake_user(uid)
        auth_headers = {"X-User-Id": uid, "X-Session-Token": "tok-test"}
        devices_response = FakeResponse(200, {
            "devices": [{"id": "dev-1", "name": "Main", "status": "connected"}],
        })
        send_response = FakeResponse(200, {"id": "wa-msg-1"})
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(core.requests, "get", return_value=devices_response) as get_mock, \
                mock.patch.object(core.requests, "post", return_value=send_response) as post_mock:
            status, _, data = self.call(
                "POST", "/api/wagate",
                {"action": "test", "to": "+91 98765 43210", "deviceId": "dev-override"},
                headers=auth_headers,
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["tokenValid"])
        self.assertTrue(data["sent"])
        self.assertEqual(data["to"], "919876543210")
        self.assertEqual(data["messageId"], "wa-msg-1")
        self.assertEqual(data["deviceId"], "dev-override")
        get_mock.assert_called_once()
        self.assertEqual(get_mock.call_args.args[0], "https://wagate.test/v1/devices")
        self.assertEqual(
            get_mock.call_args.kwargs["headers"]["Authorization"],
            "Bearer wg-secret",
        )
        post_mock.assert_called_once()
        self.assertEqual(
            post_mock.call_args.args[0],
            "https://wagate.test/v1/devices/dev-override/messages",
        )
        self.assertEqual(post_mock.call_args.kwargs["json"]["to"], "919876543210")

    def test_wagate_signature_formats(self):
        secret = "whsec_test_secret"
        raw = b'{"id":"evt_test","type":"webhook.test"}'
        timestamp = int(time.time())
        digest = hmac.new(
            secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256
        ).hexdigest()
        self.assertTrue(core.verify_webhook_signature(
            raw, f"t={timestamp},v1={digest}", secret=secret,
        ))
        self.assertFalse(core.verify_webhook_signature(
            raw, f"t={timestamp},v1={'0' * 64}", secret=secret,
        ))
        self.assertFalse(core.verify_webhook_signature(
            raw, f"t={timestamp - 1000},v1={digest}", secret=secret,
        ))
        legacy = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        self.assertTrue(core.verify_webhook_signature(raw, legacy, secret=secret))
        self.assertTrue(core.verify_webhook_signature(raw, f"sha256={legacy}", secret=secret))
        self.assertEqual(core._clean_webhook_secret("a" * 32), "")
        self.assertEqual(core._clean_webhook_secret(secret), secret)

    def test_wagate_envelope_parse(self):
        payload = {
            "id": "evt_9f2c",
            "type": "message.received",
            "api_version": "2026-10-12",
            "created": 1760270400,
            "connection_id": 12,
            "data": {
                "channel": "whatsapp",
                "message": {"id": 48213, "wamid": "wamid.HBg", "type": "text", "text": "hi there"},
                "contact": {"id": "15551234567", "name": "Dana"},
            },
        }
        sender, msg_id, text, button = core.parse_incoming(payload)
        self.assertEqual(sender, "15551234567")
        self.assertEqual(msg_id, "evt_9f2c")
        self.assertEqual(text, "hi there")
        self.assertIsNone(button)
        self.assertEqual(core._incoming_device_id({"device_id": "dev_14211"}), "dev_14211")
        self.assertEqual(
            core._incoming_device_id({"data": {"device_id": "dev_nested"}}),
            "dev_nested",
        )
        self.assertIsNone(core._incoming_device_id({"device": {}}))

    def test_signed_wagate_envelope_webhook_logged(self):
        uid = "uidtestevt902"
        self.addCleanup(self._cleanup_events, uid)
        secret = "whsec_testsecret"
        users = self._fake_user(uid)
        users[uid]["config"]["webhookSecret"] = secret
        payload = {
            "id": "evt_signed_1",
            "type": "message.received",
            "data": {
                "channel": "whatsapp",
                "message": {"id": 1, "wamid": "wamid.1", "type": "text", "text": "hello"},
                "contact": {"id": "15550001111"},
            },
        }
        raw = json.dumps(payload).encode()
        timestamp = int(time.time())
        digest = hmac.new(
            secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256
        ).hexdigest()
        old_secret = core.WA_WEBHOOK_SECRET
        self.addCleanup(setattr, core, "WA_WEBHOOK_SECRET", old_secret)
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", lambda *a, **k: {
                    "ok": True, "sent": 1, "total": 1,
                    "messageIds": ["msg.out.2"], "errors": [], "error": "",
                    "deviceId": k.get("device_id") or "dev-1",
                }):
            status, _, response = core.route(
                "POST", f"/{uid}/webhook", {}, raw,
                {"WAGate-Signature": f"t={timestamp},v1={digest}"},
            )
        self.assertEqual(status, 200)
        data = json.loads(response.decode())
        self.assertTrue(data["ok"])
        event = core._list_wagate_events(uid)[0]
        self.assertEqual(event["status"], "replied")
        self.assertEqual(event["sender"], "15550001111")
        self.assertEqual(event["text"], "hello")

    def test_webhook_send_failure_logged_with_incoming_device(self):
        uid = "uidtestevt903"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "device_id": "dev_14211",
            "device_name": "portfolio-contact-form",
            "direction": "in",
            "event": "message.received",
            "from": "249988789616731",
            "message": "Hi",
            "timestamp": "2026-12-15T15:55:39Z",
            "type": "text",
            "message_id": "msg.fail.1",
        }
        captured = {}

        def fake_deliver(to, replies, device_id=None, allow_lid_fallback=False):
            captured.update(
                to=to, replies=replies, device_id=device_id,
                allow_lid_fallback=allow_lid_fallback,
            )
            error = "WaGate send failed (HTTP 401): token expired"
            return {
                "ok": False, "sent": 0, "total": len(replies),
                "errors": [error], "error": error, "messageIds": [],
                "deviceId": device_id or "",
            }

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "deliver", fake_deliver):
            status, _, data = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertFalse(data["delivered"])
        self.assertEqual(data["deviceId"], "dev_14211")
        self.assertEqual(data["sent"], 0)
        self.assertIn("HTTP 401", data["error"])
        self.assertEqual(captured["device_id"], "dev_14211")
        self.assertTrue(captured["allow_lid_fallback"])
        self.assertEqual(captured["to"], "249988789616731")

        event = core._list_wagate_events(uid)[0]
        self.assertEqual(event["status"], "send_failed")
        self.assertEqual(event["deviceId"], "dev_14211")
        self.assertEqual(event["sentCount"], 0)
        self.assertEqual(event["replyCount"], len(captured["replies"]))
        self.assertIn("HTTP 401", event["error"])
        self.assertIn("send failed", event["reason"].lower())

    def test_webhook_replies_via_lid_jid_for_lid_sender(self):
        uid = "uidtestevt904"
        self.addCleanup(self._cleanup_events, uid)
        payload = {
            "device_id": "dev_14211",
            "event": "message.received",
            "from": "249988789616731",
            "message": "Hi",
            "message_id": "msg.lid.1",
            "type": "text",
        }
        calls = []

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append(json["to"])
            if str(json["to"]).endswith("@lid"):
                return FakeResponse(202, {"id": "lid-out-1", "status": "queued"})
            return FakeResponse(400, {
                "error": "invalid_number: invalid_number_for_country_91",
            })

        with mock.patch.object(core, "activate_user_config", lambda *a, **k: None), \
                mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", side_effect=fake_post):
            status, _, data = self.call("POST", f"/{uid}/webhook", payload)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["delivered"])
        self.assertEqual(data["deviceId"], "dev_14211")
        self.assertTrue(calls)
        self.assertTrue(all(str(target).endswith("@lid") for target in calls[1::2]))
        event = core._list_wagate_events(uid)[0]
        self.assertEqual(event["status"], "replied")
        self.assertEqual(event["deviceId"], "dev_14211")
        self.assertTrue(event["sentMessageIds"])

    def test_wagate_post_accepts_202_and_reports_details(self):
        response = FakeResponse(202, {"id": "msg-123", "status": "queued"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", return_value=response) as post:
            result = core._wagate_post(
                {"to": "919876543210", "text": "hi"}, device_id="dev_14211"
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertEqual(result["httpStatus"], 202)
        self.assertEqual(result["messageId"], "msg-123")
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["deviceId"], "dev_14211")
        self.assertEqual(
            post.call_args.args[0],
            "https://wagate.test/v1/devices/dev_14211/messages",
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer wg-token",
        )

    def test_wagate_post_surfaces_http_error_details(self):
        response = FakeResponse(400, {"error": "device is offline"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", return_value=response):
            result = core._wagate_post({"to": "919876543210", "text": "hi"},
                                       device_id="dev_14211")
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["httpStatus"], 400)
        self.assertEqual(result["deviceId"], "dev_14211")
        self.assertIn("HTTP 400", result["error"])
        self.assertIn("device is offline", result["error"])

    def test_wagate_post_retries_lid_jid_for_invalid_number(self):
        invalid = FakeResponse(400, {
            "error": "invalid_number: invalid_number_for_country_91",
        })
        accepted = FakeResponse(202, {"id": "lid-msg-1", "status": "queued"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(
                    core.requests, "post", side_effect=[invalid, accepted]
                ) as post:
            result = core._wagate_post(
                {"to": "249988789616731", "text": "hi"},
                device_id="dev_14211",
                allow_lid_fallback=True,
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertTrue(result["lidFallback"])
        self.assertEqual(result["routedAs"], "249988789616731@lid")
        self.assertEqual(result["messageId"], "lid-msg-1")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["to"],
                         "249988789616731")
        self.assertEqual(post.call_args_list[1].kwargs["json"]["to"],
                         "249988789616731@lid")
        self.assertEqual(
            post.call_args_list[1].args[0],
            "https://wagate.test/v1/devices/dev_14211/messages",
        )

    def test_wagate_post_does_not_use_send_group_for_lid(self):
        invalid = FakeResponse(400, {
            "error": "invalid_number: invalid_number_for_country_91",
        })
        bad_chars = FakeResponse(400, {
            "error": "invalid_number: invalid_characters",
        })
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(
                    core.requests, "post",
                    side_effect=[invalid, bad_chars],
                ) as post:
            result = core._wagate_post(
                {"to": "249988789616731", "text": "Hi there"},
                device_id="dev_14211",
                allow_lid_fallback=True,
            )
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(post.call_count, 2)
        self.assertTrue(all("/send-group" not in call.args[0] for call in post.call_args_list))
        self.assertIn("invalid_characters", result["error"])

    def test_wagate_post_allows_group_recipient(self):
        sent = FakeResponse(200, {"id": "wamid.group.1"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", return_value=sent) as post:
            result = core._wagate_post(
                {"to": "120363000000000000@g.us", "text": "hi"},
                device_id="dev_14211",
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertEqual(result["messageId"], "wamid.group.1")
        post.assert_called_once()
        self.assertEqual(
            post.call_args.args[0],
            "https://wagate.test/v1/devices/dev_14211/messages",
        )
        self.assertEqual(post.call_args.kwargs["json"]["to"], "120363000000000000@g.us")

    def test_wagate_post_does_not_lid_retry_without_flag(self):
        invalid = FakeResponse(400, {"error": "invalid_number: bad number"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", return_value=invalid) as post:
            result = core._wagate_post(
                {"to": "249988789616731", "text": "hi"},
                device_id="dev_14211",
            )
        self.assertFalse(result["ok"])
        self.assertEqual(post.call_count, 1)

    def test_wagate_post_does_not_lid_retry_other_errors(self):
        failed = FakeResponse(401, {"error": "invalid_token"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core.requests, "post", return_value=failed) as post:
            result = core._wagate_post(
                {"to": "249988789616731", "text": "hi"},
                device_id="dev_14211",
                allow_lid_fallback=True,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(post.call_count, 1)

    def test_wagate_post_missing_config_returns_error(self):
        with mock.patch.object(core, "WA_API_TOKEN", ""):
            result = core._wagate_post({"to": "919876543210", "text": "hi"})
        self.assertFalse(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["stage"], "config")
        self.assertIn("token", result["error"].lower())

    def test_send_template_route_returns_delivery_details(self):
        response = FakeResponse(202, {"id": "tpl-msg-1", "status": "queued"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core, "WA_DEVICE_ID", "dev_A"), \
                mock.patch.object(core.requests, "post", return_value=response):
            status, _, data = self.call("POST", "/api/send-template", {
                "to": "+91 98765 43210",
                "templateId": "appointment_reminder",
                "language": "en",
            })
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["sent"])
        self.assertEqual(data["messageId"], "tpl-msg-1")
        self.assertEqual(data["deviceId"], "dev_A")

    def test_send_template_route_reports_failure(self):
        response = FakeResponse(403, {"error": "template not approved"})
        with mock.patch.object(core, "WA_API_TOKEN", "wg-token"), \
                mock.patch.object(core, "WA_API_URL", "https://wagate.test/v1"), \
                mock.patch.object(core, "WA_DEVICE_ID", "dev_A"), \
                mock.patch.object(core.requests, "post", return_value=response):
            status, _, data = self.call("POST", "/api/send-template", {
                "to": "+91 98765 43210",
                "templateId": "appointment_reminder",
            })
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertFalse(data["sent"])
        self.assertEqual(data["httpStatus"], 403)
        self.assertIn("template not approved", data["error"])

    def test_wagate_invalid_token_reports_error(self):
        uid = "uidtestwg802"
        users = self._fake_user(uid)
        auth_headers = {"X-User-Id": uid, "X-Session-Token": "tok-test"}
        with mock.patch.object(core, "_load_users", return_value=users), \
                mock.patch.object(core, "_save_config", lambda *a, **k: None), \
                mock.patch.object(
                    core.requests, "get",
                    return_value=FakeResponse(401, {"error": "invalid token"}),
                ):
            status, _, data = self.call(
                "POST", "/api/wagate", {"action": "test"}, headers=auth_headers,
            )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertFalse(data["tokenValid"])
        self.assertIn("401", data["error"])
        self.assertIn("invalid token", data["error"])


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_unknown_question_hands_off(self):
        result = reply("who won the match yesterday")
        self.assertEqual(result["engine"], "handoff")
        self.assertIn(core.EMAIL, result["replies"][0]["body"])

    def test_recruiter_compensation_retrieval(self):
        core.set_active_agent("recruiter")
        with mock.patch.object(core, "_groq_answer", return_value=None):
            body = reply("what is the expected ctc and notice period")["replies"][0]["body"]
        self.assertIn("Notice period", body)
        self.assertIn("30 days", body)

    def test_freelance_service_retrieval(self):
        core.set_active_agent("freelance")
        with mock.patch.object(core, "_groq_answer", return_value=None):
            body = reply("do you build whatsapp chatbots")["replies"][0]["body"]
        self.assertIn("Freelance services", body)

    def test_kb_answer_is_conversational(self):
        core.set_active_agent("recruiter")
        body = core._kb_answer(core.get_agent("recruiter"), "what is your expected CTC")
        self.assertIsNotNone(body)
        self.assertIn("7 to 8 LPA", body)
        self.assertNotIn("Here's what I can share", body)

    def test_groq_answer_uses_conversation_style_and_history(self):
        history = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Hello! How can I help?"},
        ]
        response = mock.Mock()
        response.json.return_value = {"choices": [{"message": {"content": "Happy to help."}}]}
        with mock.patch.object(core.requests, "post", return_value=response) as post, \
                mock.patch.object(core, "GROQ_API_KEY", "test-key"), \
                mock.patch.object(core, "GROQ_MODEL", "test-model"):
            answer = core._groq_answer(core.get_agent("recruiter"), "what can you do?", history)
        self.assertEqual(answer, "Happy to help.")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["temperature"], 0.45)
        self.assertEqual(payload["max_tokens"], 450)
        system = payload["messages"][0]["content"]
        self.assertIn("Conversation style", system)
        self.assertIn("CONTEXT:", system)
        self.assertTrue(
            any(message.get("role") == "user" and message.get("content") == "hi"
                for message in payload["messages"])
        )

    def test_outgoing_echo_is_ignored(self):
        payload = {
            "event": "message.received",
            "from": "919999999999",
            "fromMe": True,
            "message": "Hi",
            "message_id": "echo.1",
        }
        sender, msg_id, text, button = core.parse_incoming(payload)
        self.assertIsNone(sender)
        self.assertEqual(text, "")



class NvidiaProviderTests(unittest.TestCase):
    def _call(self, key, env):
        response = mock.Mock()
        response.json.return_value = {"choices": [{"message": {"content": " Hi! "}}]}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(core, "GROQ_API_KEY", key), \
                mock.patch.object(core, "GROQ_MODEL", "meta-llama/llama-3.1-8b-instant"), \
                mock.patch.object(core.requests, "post", return_value=response) as post:
            self.assertEqual(core._groq_answer(core.get_agent("recruiter"), "skills?", []), "Hi!")
        return post.call_args

    def test_nvapi_key_uses_nvidia(self):
        call = self._call("nvapi-test", {})
        self.assertEqual(call.args[0], core.NVIDIA_URL)
        self.assertEqual(call.kwargs["json"]["model"], core.NVIDIA_DEFAULT_MODEL)
        self.assertFalse(call.kwargs["json"]["stream"])
        self.assertEqual(call.kwargs["json"]["chat_template_kwargs"], {"enable_thinking": False})

    def test_env_key_wins_over_saved_groq_key(self):
        call = self._call("gsk_test", {"NVIDIA_API_KEY": "nvapi-env"})
        self.assertEqual(call.args[0], core.NVIDIA_URL)
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer nvapi-env")

    def test_groq_key_still_uses_groq(self):
        call = self._call("gsk_test", {})
        self.assertEqual(call.args[0], core.GROQ_URL)
        self.assertNotIn("chat_template_kwargs", call.kwargs["json"])


if __name__ == "__main__":
    unittest.main()

