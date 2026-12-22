"""Tests for rag_store.py (vector + BM25 retrieval, tenant-scoped).

No network is required; vectors are injected directly.
"""

import sys
import unittest

sys.path.insert(0, "/home/contact_inotechsoftware/am-data/workspaces/dam-whatsapp-agent")

import rag_store  # noqa: E402


def make_store(tenant_id):
    return rag_store.Store(tenant_id)


class StoreTests(unittest.TestCase):
    def test_add_and_search_by_vector(self):
        store = make_store("t1")
        store.add("a", "apple banana fruit", [1.0, 0.0, 0.0])
        store.add("b", "car bike vehicle", [0.0, 1.0, 0.0])
        store.add("c", "apple pie recipe", [0.9, 0.1, 0.0])
        results = store.search("apple", top_k=2, query_vector=[1.0, 0.0, 0.0])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], "a")
        self.assertAlmostEqual(results[0]["score"], 1.0)
        self.assertIn("metadata", results[0])

    def test_bm25_fallback_when_no_vectors(self):
        store = make_store("t1")
        store.add("a", "apple banana fruit")
        store.add("b", "car bike vehicle")
        store.add("c", "apple pie recipe banana")
        results = store.search("apple banana", top_k=3)
        self.assertEqual(len(results), 3)
        # "a" and "c" both contain apple+banana, should outrank "b".
        ids = [r["id"] for r in results]
        self.assertIn("a", ids)
        self.assertIn("c", ids)
        self.assertIn("b", ids)
        # b should be last (no matching terms).
        self.assertEqual(ids[-1], "b")

    def test_tenant_isolation(self):
        a = make_store("tenantA")
        b = make_store("tenantB")
        a.add("x", "secret plan alpha", [1.0, 0.0])
        b.add("y", "secret plan beta", [1.0, 0.0])
        ra = a.search("secret plan", top_k=5, query_vector=[1.0, 0.0])
        rb = b.search("secret plan", top_k=5, query_vector=[1.0, 0.0])
        self.assertEqual([r["id"] for r in ra], ["x"])
        self.assertEqual([r["id"] for r in rb], ["y"])

    def test_remove(self):
        store = make_store("t1")
        store.add("a", "one", [1.0])
        store.add("b", "two", [1.0])
        self.assertTrue(store.remove("a"))
        self.assertFalse(store.remove("a"))
        self.assertEqual(len(store.items), 1)
        self.assertEqual(store.items[0]["id"], "b")

    def test_empty_store(self):
        store = make_store("t1")
        self.assertEqual(store.search("anything", top_k=5), [])

    def test_top_k_limits(self):
        store = make_store("t1")
        for i in range(5):
            store.add(f"k{i}", f"item {i}", [float(i), 0.0])
        results = store.search("item", top_k=2, query_vector=[1.0, 0.0])
        self.assertEqual(len(results), 2)

    def test_metadata_preserved(self):
        store = make_store("t1")
        store.add("doc1", "company policy on refunds", [0.5, 0.5], metadata={"title": "Refunds", "source": "policy.txt"})
        results = store.search("refunds", top_k=1, query_vector=[0.5, 0.5])
        self.assertEqual(results[0]["metadata"]["title"], "Refunds")

    def test_query_vector_none_uses_bm25(self):
        store = make_store("t1")
        store.add("a", "python programming", [1.0, 0.0])
        store.add("b", "javascript programming", [1.0, 0.0])
        # query_vector None but vectors present -> BM25 fallback (query matches python).
        results = store.search("python", top_k=2, query_vector=None)
        ids = [r["id"] for r in results]
        self.assertEqual(ids[0], "a")


class BM25Tests(unittest.TestCase):
    def test_repeated_terms_score_higher(self):
        store = make_store("t1")
        store.add("a", "apple apple apple banana")
        store.add("b", "apple banana")
        results = store.search("apple", top_k=2, query_vector=None)
        self.assertEqual([r["id"] for r in results], ["a", "b"])

    def test_no_match_scores_zero(self):
        store = make_store("t1")
        store.add("a", "completely unrelated text")
        results = store.search("zzznomatch", top_k=1, query_vector=None)
        self.assertEqual(results[0]["score"], 0.0)


if __name__ == "__main__":
    unittest.main()
