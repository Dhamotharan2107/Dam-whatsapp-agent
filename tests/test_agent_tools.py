import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_tools  # noqa: E402
import core  # noqa: E402


def response(data):
    r = mock.Mock()
    r.json.return_value = data
    return r


def call(tool, **args):
    return {"function": {"name": tool, "arguments": json.dumps(args)}}


class ToolTests(unittest.TestCase):
    def test_only_allowed_approved_static_templates(self):
        listed = {"data": [
            {"name": "portfolio", "status": "APPROVED", "language": "en"},
            {"name": "payment_receipt", "status": "APPROVED"},
            {"name": "quote", "body": "Hi {{1}}"},
        ]}
        with mock.patch.dict(os.environ, {"AUTO_TEMPLATES": "portfolio: wants samples; quote: pricing"}), \
                mock.patch.object(agent_tools.requests, "get", return_value=response(listed)):
            found = agent_tools.fetch_templates("https://w/v1", "t1")
        self.assertEqual([t["name"] for t in found], ["portfolio"])

    def test_routes_one_customer_without_changing_the_live_agent(self):
        template = {"name": "portfolio", "language": "en", "when": "samples"}
        reply = {"choices": [{"message": {"tool_calls": [
            call("select_agent", agent_id="freelance"),
            call("send_template", name="portfolio"),
        ]}}]}
        live = core.active_agent()["id"]
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-x"}), \
                mock.patch.object(agent_tools, "fetch_templates", return_value=[template]), \
                mock.patch.object(agent_tools.requests, "post", return_value=response(reply)):
            chosen = core.route_message("9200", "I need a website")
        self.assertEqual(chosen["name"], "portfolio")
        self.assertEqual(core._session("9200")["agent"], "freelance")
        self.assertEqual(core.active_agent()["id"], live)

    def test_unknown_choices_are_ignored(self):
        reply = {"choices": [{"message": {"tool_calls": [
            call("select_agent", agent_id="hacker"), call("send_template", name="nope")]}}]}
        with mock.patch.object(agent_tools.requests, "post", return_value=response(reply)):
            self.assertEqual(agent_tools.decide("u", "k", "m", core.all_agents(), "recruiter", [], [], "x"),
                             (None, None))


if __name__ == "__main__":
    unittest.main()
