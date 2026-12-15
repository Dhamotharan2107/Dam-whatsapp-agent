"""Smoke tests for the multi-agent router (no server required)."""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402


def reply(text="", button=None, user="tester"):
    return core.build_reply(user, text, button)


class AgentStateTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_default_agent_is_clinic(self):
        self.assertEqual(core.active_agent()["id"], "clinic")

    def test_switching_agent(self):
        self.assertTrue(core.set_active_agent("recruiter"))
        self.assertEqual(core.active_agent()["id"], "recruiter")
        self.assertFalse(core.set_active_agent("does-not-exist"))

    def test_all_agents_have_unique_ids(self):
        ids = [a["id"] for a in core.all_agents()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("clinic", ids)


class ConversationTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_greeting_returns_agent_and_buttons(self):
        result = reply("hi")
        self.assertEqual(result["agent"]["id"], "clinic")
        self.assertEqual(result["engine"], "flow")
        self.assertTrue(any(r["type"] == "buttons" for r in result["replies"]))

    def test_clinic_booking_slot_filling(self):
        started = reply(button="C_BOOK")
        self.assertTrue(started["booking"])
        self.assertIn("full name", started["replies"][0]["body"])

        step = reply("Ravi Kumar")
        self.assertIn("date and time", step["replies"][0]["body"])

        step = reply("tomorrow 5:30 PM")
        self.assertIn("mobile number", step["replies"][0]["body"])

        done = reply("9876543210")
        body = done["replies"][0]["body"]
        self.assertIn("CL-", body)
        self.assertIn("9876543210", body)
        self.assertFalse(done["booking"])

    def test_booking_can_be_cancelled(self):
        reply(button="C_BOOK")
        cancelled = reply("cancel")
        self.assertFalse(cancelled["booking"])
        self.assertIn("cancelled", cancelled["replies"][0]["body"].lower())

    def test_natural_language_switch_last_agent_wins(self):
        core.set_active_agent("recruiter")
        result = reply("stop recruiter and use clinic")
        self.assertTrue(result["switched"])
        self.assertEqual(result["agent"]["id"], "clinic")
        self.assertEqual(core.active_agent()["id"], "clinic")

    def test_switch_to_same_agent_acknowledges(self):
        result = reply("use clinic")
        self.assertFalse(result["switched"])
        self.assertIn("already", result["replies"][0]["body"].lower())

    def test_recruiter_ctc_answer(self):
        core.set_active_agent("recruiter")
        result = reply("what is your expected CTC?")
        self.assertIn(result["engine"], {"kb", "ai", "handoff"})
        if result["engine"] == "kb":
            self.assertIn("7 to 8 LPA", result["replies"][0]["body"])

    def test_freelance_services_button(self):
        core.set_active_agent("freelance")
        result = reply(button="F_SERVICES")
        self.assertEqual(result["agent"]["id"], "freelance")
        self.assertIn("Websites", result["replies"][0]["body"])

    def test_opt_out(self):
        result = reply("stop")
        self.assertIn("unsubscribed", result["replies"][0]["body"].lower())

    def test_other_domain_offers_switch(self):
        core.set_active_agent("clinic")
        result = reply("I am hiring a python developer, here is the job description and vacancy")
        button_ids = [
            b["id"]
            for r in result["replies"] if r["type"] == "buttons"
            for b in r.get("buttons", [])
        ]
        self.assertIn("SWITCH_TO_recruiter", button_ids)

    def test_switch_button_payload(self):
        core.set_active_agent("clinic")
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

    def call(self, method, path, payload=None, query=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        status, headers, raw = core.route(method, path, query or {}, body)
        return status, headers, json.loads(raw.decode()) if raw else None

    def test_agent_endpoint(self):
        status, _, data = self.call("GET", "/api/agent")
        self.assertEqual(status, 200)
        self.assertEqual(data["active"], "clinic")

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
        self.assertEqual(data["agent"]["id"], "clinic")
        self.assertTrue(data["replies"])

    def test_health_endpoint(self):
        status, _, data = self.call("GET", "/api")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("clinic", data["agents"])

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


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        core.reset_state()
        core._SESSIONS.clear()

    def test_clinic_timing_question_hits_hours_section(self):
        agent = core.get_agent("clinic")
        body = reply("what are the clinic timings on sunday")["replies"][0]["body"]
        self.assertIn("Sunday", body)
        self.assertIn("9:00 AM", body)

    def test_clinic_appointment_question_hits_appointments_section(self):
        body = reply("can i book an appointment for my child")["replies"][0]["body"]
        self.assertIn("Appointments", body)
        self.assertIn("reference", body.lower())

    def test_clinic_fee_question_hits_fee_section(self):
        body = reply("how much is the consultation fee")["replies"][0]["body"]
        self.assertIn("Rs 500", body)

    def test_child_question_mentions_pediatrics(self):
        body = reply("do you have a pediatrician")["replies"][0]["body"]
        self.assertIn("Pediatrics", body)

    def test_unknown_clinic_question_hands_off(self):
        result = reply("who won the match yesterday")
        self.assertEqual(result["engine"], "handoff")
        self.assertIn(core.PHONE, result["replies"][0]["body"])

    def test_recruiter_compensation_retrieval(self):
        core.set_active_agent("recruiter")
        body = reply("what is the expected ctc and notice period")["replies"][0]["body"]
        self.assertIn("Notice period", body)
        self.assertIn("30 days", body)

    def test_freelance_service_retrieval(self):
        core.set_active_agent("freelance")
        body = reply("do you build whatsapp chatbots")["replies"][0]["body"]
        self.assertIn("Freelance services", body)


if __name__ == "__main__":
    unittest.main()

