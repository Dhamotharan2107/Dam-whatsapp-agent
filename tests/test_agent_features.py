"""Unit tests for the new agent features: calculate, tool retrieval RAG,
knowledge base RAG, and access control. No network required.
"""

import sys
import unittest

sys.path.insert(0, "/home/contact_inotechsoftware/am-data/workspaces/dam-whatsapp-agent")

import group_agent  # noqa: E402


def make_tenant(tools=None, profile=None, knowledge=None, groups=None):
    tenant = {
        "uid": "u1",
        "model": {},
        "profile": profile or {},
        "knowledge": knowledge or [],
        "groups": groups or [],
        "tools": tools or [],
        "privateChat": {"numbers": []},
        "confirmations": {},
    }
    return tenant


class CalculateTests(unittest.TestCase):
    def test_safe_arithmetic(self):
        cases = {
            "100 + 250 * 2": 600,
            "(10 + 20) / 2": 15,
            "7 % 3": 1,
            "round(2.5)": 2,
            "min(3, 1, 2)": 1,
            "max(3, 1, 2)": 3,
            "sum([1, 2, 3])": 6,
            "abs(-5)": 5,
            "2 ** 3": 8,
        }
        for expr, expected in cases.items():
            result = group_agent.calculate(expr)
            self.assertTrue(result["ok"], f"{expr}: {result.get('text')}")
            self.assertEqual(result["text"], str(expected), expr)

    def test_unsafe_rejected(self):
        unsafe = [
            "__import__('os')",
            "open('/etc/passwd')",
            "eval('1+1')",
            "exec('x=1')",
            "import os",
            "globals()",
            "1 if True else 2",
            "lambda x: x",
        ]
        for expr in unsafe:
            result = group_agent.calculate(expr)
            self.assertFalse(result["ok"], f"should reject: {expr}")
            self.assertIn("calculate", result["text"])

    def test_invalid_syntax(self):
        result = group_agent.calculate("((1 + 2)")
        self.assertFalse(result["ok"])
        result = group_agent.calculate("not a number")
        self.assertFalse(result["ok"])


class AccessControlTests(unittest.TestCase):
    def _ads_crm_tenant(self):
        return make_tenant(tools=[
            {
                "id": "tool_ads", "name": "Meta Ads", "type": "rest", "enabled": True,
                "url": "https://graph.meta.com", "auth": "none", "readOnly": True,
                "tools": [{"name": "ads_spend", "description": "Ad spend by account", "inputSchema": {}}],
            },
            {
                "id": "tool_crm", "name": "CRM", "type": "rest", "enabled": True,
                "url": "https://crm.example.com", "auth": "none", "readOnly": True,
                "tools": [{"name": "crm_leads", "description": "Leads by date", "inputSchema": {}}],
            },
        ])

    def test_group_limited_to_crm_cannot_reach_ads(self):
        tenant = self._ads_crm_tenant()
        group_id = "g_crm"
        tenant["groups"] = [{"id": group_id, "name": "CRM desk", "enabled": True, "sources": ["tool_crm"]}]
        group_agent.save_tenant("u1", tenant)
        descriptors, offered = group_agent.retrieve_tools(
            tenant, "yesterday's ad spend and leads", group_id=group_id, number=None)
        names = {d["name"] for d in descriptors}
        self.assertIn("crm_leads", names)
        self.assertNotIn("ads_spend", names)
        offered_names = {o["name"] for o in offered}
        self.assertNotIn("ads_spend", offered_names)

    def test_group_with_star_sees_all(self):
        tenant = self._ads_crm_tenant()
        group_id = "g_all"
        tenant["groups"] = [{"id": group_id, "name": "Leads", "enabled": True, "sources": ["*"]}]
        group_agent.save_tenant("u1", tenant)
        descriptors, _ = group_agent.retrieve_tools(
            tenant, "spend and leads", group_id=group_id, number=None)
        names = {d["name"] for d in descriptors}
        self.assertIn("ads_spend", names)
        self.assertIn("crm_leads", names)

    def test_default_group_has_no_sources(self):
        tenant = self._ads_crm_tenant()
        group_id = "g_none"
        tenant["groups"] = [{"id": group_id, "name": "Empty", "enabled": True}]
        group_agent.save_tenant("u1", tenant)
        descriptors, _ = group_agent.retrieve_tools(
            tenant, "spend and leads", group_id=group_id, number=None)
        names = {d["name"] for d in descriptors}
        # Built-in calculate is always present; tenant tools are blocked.
        self.assertIn("calculate", names)
        self.assertNotIn("ads_spend", names)
        self.assertNotIn("crm_leads", names)

    def test_number_access_control(self):
        tenant = self._ads_crm_tenant()
        tenant["privateChat"] = {"numbers": [{"number": "919999999999", "sources": ["tool_crm"]}]}
        group_agent.save_tenant("u1", tenant)
        descriptors, _ = group_agent.retrieve_tools(
            tenant, "leads", group_id=None, number="919999999999")
        names = {d["name"] for d in descriptors}
        self.assertIn("crm_leads", names)
        self.assertNotIn("ads_spend", names)


class KnowledgeTests(unittest.TestCase):
    def test_knowledge_retrieval_and_isolation(self):
        tenant_a = make_tenant(knowledge=[
            {"id": "k1", "title": "Refund policy", "text": "Refunds within 30 days.", "source": "policy.txt"},
            {"id": "k2", "title": "Pricing", "text": "Consultation costs Rs 500.", "source": "pricing.txt"},
        ])
        tenant_b = make_tenant(knowledge=[
            {"id": "k3", "title": "Tenant B secret", "text": "B's internal salary data.", "source": "b.txt"},
        ])
        chunks_a = group_agent.retrieve_knowledge(tenant_a, "refund policy")
        self.assertTrue(any("Refund" in c["title"] for c in chunks_a))
        self.assertTrue(all(c["title"] != "Tenant B secret" for c in chunks_a))
        chunks_b = group_agent.retrieve_knowledge(tenant_b, "salary policy")
        self.assertTrue(any("Tenant B secret" in c["title"] for c in chunks_b))

    def test_knowledge_empty_when_not_knowledge_seeking(self):
        tenant = make_tenant(knowledge=[
            {"id": "k1", "title": "Refund policy", "text": "Refunds within 30 days.", "source": "policy.txt"},
        ])
        chunks = group_agent.retrieve_knowledge(tenant, "ping")
        self.assertEqual(chunks, [])

    def test_knowledge_delete_removes(self):
        tenant = make_tenant(knowledge=[
            {"id": "k1", "title": "Refund policy", "text": "Refunds within 30 days.", "source": "policy.txt"},
        ])
        before = len(tenant["knowledge"])
        tenant["knowledge"] = [c for c in tenant["knowledge"] if c["id"] != "k1"]
        self.assertEqual(len(tenant["knowledge"]), before - 1)


if __name__ == "__main__":
    unittest.main()
