"""Neo4j storage adapter; public graph semantics live in GraphService."""

import json

from neo4j import GraphDatabase, Query

from .base import GraphService


def configured_neo4j():
    from ..core import config
    return Neo4jGraphService(
        config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD,
        config.NEO4J_DATABASE, config.NEO4J_NAMESPACE,
    )


class Neo4jGraphService(GraphService):
    def __init__(self, uri, user, password, database="neo4j", namespace="credit_ontology"):
        self.database = database
        self.namespace = namespace
        self.driver = GraphDatabase.driver(
            uri, auth=(user, password), connection_timeout=5,
            connection_acquisition_timeout=10, max_connection_pool_size=8,
        )

    def close(self):
        self.driver.close()

    def _query(self, statement, **parameters):
        with self.driver.session(database=self.database) as session:
            return session.run(
                Query(statement, timeout=30), namespace=self.namespace, **parameters,
            ).data()

    def ping(self):
        return self._query("RETURN 1 AS ready")[0]["ready"] == 1

    def ensure_schema(self):
        self._query("""CREATE CONSTRAINT ontology_vertex_identity IF NOT EXISTS
            FOR (v:GraphNode) REQUIRE (v.namespace, v.vid) IS UNIQUE""")
        self._query("""CREATE INDEX ontology_vertex_kind IF NOT EXISTS
            FOR (v:GraphNode) ON (v.namespace, v.kind)""")
        self._query("""CREATE INDEX ontology_business_identity IF NOT EXISTS
            FOR (v:GraphNode) ON (v.namespace, v.business_id)""")

    @staticmethod
    def _label(tag):
        if tag not in {"entity", "ontology"}:
            raise ValueError("Unknown ontology node type")
        return tag

    def _upsert_vertex(self, tag, vid, kind, props, name=None):
        label = self._label(tag)
        data = json.loads(props)
        business_id = ((data.get("_ontology") or {}).get("business_id") if tag == "entity" else None)
        self._query(
            f"MERGE (v:GraphNode {{namespace:$namespace, vid:$vid}}) SET v:{label}, "
            "v.kind=$kind, v.props=$props, v.name=$name, v.business_id=$business_id",
            vid=str(vid), kind=kind, props=props, name=name,
            business_id=str(business_id) if business_id is not None else None,
        )

    def _upsert_edge(self, source, target, rank, kind, props):
        rows = self._query(
            "MATCH (s:GraphNode {namespace:$namespace, vid:$source}), "
            "(d:GraphNode {namespace:$namespace, vid:$target}) "
            "MERGE (s)-[e:related {rank:$rank}]->(d) SET e.kind=$kind, e.props=$props "
            "RETURN count(e) AS written",
            source=str(source), target=str(target), rank=int(rank), kind=kind, props=props,
        )
        if rows[0]["written"] != 1:
            raise RuntimeError("Graph relationship endpoints are missing")

    def _vertex_ids(self, tag):
        label = self._label(tag)
        return [row["id"] for row in self._query(
            f"MATCH (v:GraphNode:{label} {{namespace:$namespace}}) RETURN v.vid AS id ORDER BY id",
        )]

    def _edge_rows(self):
        rows = self._query(
            "MATCH (s:GraphNode {namespace:$namespace})-[e:related]->"
            "(d:GraphNode {namespace:$namespace}) "
            "RETURN s.vid AS source, d.vid AS target, e.rank AS rank, e.kind AS kind",
        )
        return [(row["source"], row["target"], row["rank"], row["kind"]) for row in rows]

    def _delete_vertex_ids(self, ids):
        ids = sorted({str(value) for value in ids})
        self._query(
            "MATCH (v:GraphNode {namespace:$namespace}) WHERE v.vid IN $ids DETACH DELETE v",
            ids=ids,
        )
        return len(ids)

    def _delete_edge_pairs(self, pairs):
        keys = [dict(source=str(src), target=str(dst), rank=int(rank)) for src, dst, rank in sorted(set(pairs))]
        self._query(
            "UNWIND $keys AS key MATCH (s:GraphNode {namespace:$namespace, vid:key.source})"
            "-[e:related {rank:key.rank}]->(d:GraphNode {namespace:$namespace, vid:key.target}) DELETE e",
            keys=keys,
        )
        return len(keys)

    def stats(self):
        vertices = self._query("MATCH (v:GraphNode {namespace:$namespace}) RETURN count(v) AS total")[0]["total"]
        return {"vertices": vertices, "edges": self._count_mode_edges("all")}

    @staticmethod
    def _node(row):
        properties = dict(row["properties"])
        properties.pop("vid", None)
        properties.pop("namespace", None)
        properties.pop("business_id", None)
        return {
            "id": row["id"], "tags": [tag for tag in row["tags"] if tag in {"entity", "ontology"}],
            "properties": properties,
        }

    @staticmethod
    def _exact_where(term):
        return "v.vid IN $terms", {"terms": list(dict.fromkeys((term, term.lower(), term.upper())))}

    @staticmethod
    def _search_where(tag, term):
        return (
            "any(term IN $terms WHERE v.vid CONTAINS term OR v.kind CONTAINS term "
            "OR v.props CONTAINS term OR coalesce(v.name, '') CONTAINS term "
            "OR coalesce(v.business_id, '') CONTAINS term)",
            {"terms": list(dict.fromkeys((term, term.lower(), term.upper())))},
        )

    def _entity_business_id_matches(self, term, limit=1000):
        # Search the decoded identity, not its JSON representation: quotes and
        # backslashes otherwise make valid business IDs impossible to resolve.
        values = self._fetch_tag_nodes("entity", ("v.business_id=$business_id", {"business_id": str(term)}), limit, 0)
        return values or super()._entity_business_id_matches(term, limit)

    def _count_tag_nodes(self, tag, where=""):
        label = self._label(tag)
        condition, parameters = where or ("true", {})
        return self._query(
            f"MATCH (v:GraphNode:{label} {{namespace:$namespace}}) WHERE {condition} RETURN count(v) AS total",
            **parameters,
        )[0]["total"]

    def _fetch_tag_nodes(self, tag, where="", limit=300, offset=0):
        label = self._label(tag)
        condition, parameters = where or ("true", {})
        rows = self._query(
            f"MATCH (v:GraphNode:{label} {{namespace:$namespace}}) WHERE {condition} "
            "RETURN v.vid AS id, labels(v) AS tags, properties(v) AS properties "
            "ORDER BY id SKIP $offset LIMIT $limit",
            **parameters, offset=int(offset), limit=int(limit),
        )
        return [self._node(row) for row in rows]

    def _nodes_by_ids(self, ids):
        rows = self._query(
            "MATCH (v:GraphNode {namespace:$namespace}) WHERE v.vid IN $ids "
            "RETURN v.vid AS id, labels(v) AS tags, properties(v) AS properties ORDER BY id",
            ids=sorted({str(value) for value in ids}),
        )
        return [self._node(row) for row in rows]

    @staticmethod
    def _edge_condition(mode):
        if mode == "mapping":
            return "s:entity AND d:ontology AND e.kind = 'INSTANCE_OF'"
        if mode in {"entity", "ontology"}:
            return f"s:{mode} AND d:{mode} AND e.kind <> 'INSTANCE_OF'"
        return "true"

    def _edges(self, condition, limit, **parameters):
        rows = self._query(
            "MATCH (s:GraphNode {namespace:$namespace})-[e:related]->"
            f"(d:GraphNode {{namespace:$namespace}}) WHERE {condition} "
            "RETURN s.vid AS source, d.vid AS target, e.rank AS rank, "
            "e.kind AS kind, e.props AS props ORDER BY source, target, rank LIMIT $limit",
            limit=int(limit), **parameters,
        )
        return [
            {"source": row["source"], "target": row["target"], "rank": row["rank"],
             "type": "related", "properties": {"kind": row["kind"], "props": row["props"]}}
            for row in rows
        ]

    def _count_edges(self, condition, **parameters):
        return self._query(
            "MATCH (s:GraphNode {namespace:$namespace})-[e:related]->"
            f"(d:GraphNode {{namespace:$namespace}}) WHERE {condition} RETURN count(e) AS total",
            **parameters,
        )[0]["total"]

    def _edges_touching(self, ids, limit, mode):
        return self._edges(
            f"(s.vid IN $ids OR d.vid IN $ids) AND ({self._edge_condition(mode)})",
            limit, ids=sorted({str(value) for value in ids}),
        )

    def _edges_between(self, ids, limit, mode):
        condition = f"s.vid IN $ids AND d.vid IN $ids AND ({self._edge_condition(mode)})"
        parameters = {"ids": sorted({str(value) for value in ids})}
        return self._edges(condition, limit, **parameters), self._count_edges(condition, **parameters)

    def _count_mode_edges(self, mode):
        return self._count_edges(self._edge_condition(mode))

    def related(self, node_id, hops=1):
        frontier = {self.resolve_node_id(node_id)}
        edges = []
        for _ in range(max(1, min(int(hops), 3))):
            # GO n STEPS returns the edges reached at the final step, including
            # reverse traversal. Keep stored relationship direction in the result.
            edges = self._edges_touching(frontier, 10001, "all")
            if len(edges) > 10000:
                raise RuntimeError("Graph traversal exceeds the safe relationship limit")
            following = set()
            for edge in edges:
                if edge["source"] in frontier:
                    following.add(edge["target"])
                if edge["target"] in frontier:
                    following.add(edge["source"])
            frontier = following
        return [
            {"src": edge["source"], "dst": edge["target"], "rank": edge["rank"], "kind": edge["properties"]["kind"]}
            for edge in edges
        ]
