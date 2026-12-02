"""Real-engine regression checks, isolated by a disposable graph namespace.

Set NEO4J_TEST_URI and NEO4J_TEST_PASSWORD to opt in. No business namespace
or PostgreSQL rows are changed by these tests.
"""

import json
import os
import unittest
import uuid

from app.kg.neo4j import Neo4jGraphService
from app.ontology.baseline import build_personal_credit_baseline


@unittest.skipUnless(os.getenv("NEO4J_TEST_URI"), "requires an explicitly configured Neo4j test server")
class Neo4jIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.namespace = "native_test_" + uuid.uuid4().hex
        self.graph = self.open_graph(self.namespace)
        self.graph.ensure_schema()

    def open_graph(self, namespace):
        return Neo4jGraphService(
            os.environ["NEO4J_TEST_URI"], os.getenv("NEO4J_TEST_USER", "neo4j"),
            os.environ["NEO4J_TEST_PASSWORD"], namespace=namespace,
        )

    def tearDown(self):
        try:
            self.graph._delete_vertex_ids(self.graph._vertex_ids("entity") + self.graph._vertex_ids("ontology"))
        finally:
            self.graph.close()

    def test_publication_mapping_search_and_reopen(self):
        proposal = build_personal_credit_baseline()
        self.graph.write_tbox(proposal, "integration-test")
        person = {prop.source_column: None for prop in proposal.properties if prop.source_table == "natural_person"}
        person["id_number"] = 'TEST-"个人-001'
        result = self.graph.sync_postgres_profile({"samples": {"natural_person": [person]}}, proposal)
        self.assertEqual(result["entity_count"], 1)
        self.assertTrue(self.graph.mapping_report(proposal)["valid"])
        before = self.graph.stats()
        # Republishing an unchanged TBox must retain its ABox INSTANCE_OF edges.
        publication = self.graph.write_tbox(proposal, "second-audit")
        self.assertEqual(publication["preserved_instance_of_edges"], 1)
        self.assertEqual(self.graph.stats(), before)
        search = self.graph.query_graph(person["id_number"], hops=2, mode="mapping", limit=50)
        self.assertTrue(search["query"]["exact_match"])
        self.assertTrue(all(edge["properties"]["kind"] == "INSTANCE_OF" for edge in search["edges"]))
        for mode in ("all", "entity", "ontology", "mapping"):
            page = self.graph.query_graph("", mode=mode, limit=5)
            ids = {node["id"] for node in page["nodes"]}
            self.assertTrue(all(edge["source"] in ids and edge["target"] in ids for edge in page["edges"]))
        reopened = self.open_graph(self.namespace)
        try:
            self.assertEqual(reopened.stats(), before)
        finally:
            reopened.close()

    def test_ranked_edges_cleanup_and_namespace_isolation(self):
        other = self.open_graph(self.namespace + "_other")
        try:
            for graph in (self.graph, other):
                graph._upsert_vertex("entity", "a", "person", "{}")
                graph._upsert_vertex("entity", "b", "application", "{}")
                graph._upsert_edge("a", "b", 11, "SUBMITS", "{}")
            self.graph._upsert_edge("a", "b", 12, "GUARANTEES", "{}")
            self.assertEqual(self.graph.stats()["edges"], 2)
            self.graph._delete_edge_pairs([("a", "b", 11)])
            self.assertEqual(self.graph._edge_rows(), [("a", "b", 12, "GUARANTEES")])
            self.graph._delete_vertex_ids(["b"])
            self.assertEqual(self.graph.stats(), {"vertices": 1, "edges": 0})
            self.assertEqual(other.stats(), {"vertices": 2, "edges": 1})
        finally:
            other._delete_vertex_ids(["a", "b"])
            other.close()

    def test_quoted_search_and_ambiguous_business_identity(self):
        business_id = 'same"\\编号'
        for identifier in ("abox:NaturalPerson:one", "abox:LoanApplication:one"):
            self.graph._upsert_vertex("entity", identifier, "sample", json.dumps({
                "_ontology": {"business_id": business_id}, "note": "中文 ' quotation",
            }, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, "多个本体类型"):
            self.graph.resolve_node_id(business_id)
        search = self.graph.query_graph(business_id, mode="entity")
        self.assertEqual(search["query"]["matched_total"], 2)
        self.assertTrue(search["query"]["exact_match"])
        self.assertEqual(self.graph.query_graph("中文 '", mode="entity")["query"]["matched_total"], 2)
        self.assertEqual(self.graph.query_graph("' MATCH (n) DETACH DELETE n //")["nodes"], [])
        self.assertEqual(self.graph.stats()["vertices"], 2)

    def test_hops_and_truncation_preserve_stored_direction(self):
        for identifier in ("a", "b", "c", "d"):
            self.graph._upsert_vertex("entity", identifier, "sample", "{}")
        for source, target in (("a", "b"), ("b", "c"), ("c", "d")):
            self.graph._upsert_edge(source, target, 1, "LINK", "{}")
        result = self.graph.query_graph("a", hops=2, mode="entity", limit=10)
        self.assertEqual({node["id"] for node in result["nodes"]}, {"a", "b", "c"})
        self.assertEqual(self.graph.related("d"), [{"src": "c", "dst": "d", "rank": 1, "kind": "LINK"}])
        limited = self.graph.query_graph("a", hops=3, mode="entity", limit=2)
        self.assertEqual(len(limited["nodes"]), 2)
        self.assertTrue(limited["page"]["result_truncated"])


if __name__ == "__main__":
    unittest.main()
