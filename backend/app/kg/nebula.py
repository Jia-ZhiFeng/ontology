import json
import time
from nebula3.Config import Config
from nebula3.gclient.net import ConnectionPool
from .base import GraphService, edge_parts, stale_edge_pairs, tbox_graph_spec

def q(value):
    return json.dumps("" if value is None else str(value),ensure_ascii=False)



class NebulaGraphService(GraphService):
    def __init__(self,host,port,user,password,space):
        from ..core.config import NEBULA_REQUEST_TIMEOUT_MS
        self.user=user; self.password=password; self.space=space
        self.pool=ConnectionPool()
        config=Config()
        config.timeout=NEBULA_REQUEST_TIMEOUT_MS
        if not self.pool.init([(host,port)],config):
            self.pool.close()
            raise RuntimeError("NebulaGraph connection pool initialization failed")


    def close(self): self.pool.close()


    def _run(self,statement,use_space=True):
        with self.pool.session_context(self.user,self.password) as session:
            if use_space:
                used=session.execute(f"USE `{self.space}`")
                if not used.is_succeeded(): raise RuntimeError(used.error_msg())
            result=session.execute(statement)
            if not result.is_succeeded(): raise RuntimeError(result.error_msg())
            return result


    def ping(self):
        return self._run("SHOW HOSTS",use_space=False).is_succeeded()


    def ensure_schema(self):
        self._run(f"CREATE SPACE IF NOT EXISTS `{self.space}`(vid_type=FIXED_STRING(128),partition_num=5,replica_factor=1)",False)
        # Meta changes are asynchronous; wait until the new space is visible to graphd.
        for attempt in range(20):
            try:
                self._run("YIELD 1")
                break
            except RuntimeError:
                if attempt==19: raise
                time.sleep(1)
        statements=[
            "CREATE TAG IF NOT EXISTS entity(kind string, props string)",
            "CREATE TAG IF NOT EXISTS ontology(kind string, name string, props string)",
            "CREATE EDGE IF NOT EXISTS related(kind string, props string)",
            "CREATE TAG INDEX IF NOT EXISTS entity_kind_idx ON entity(kind(64))",
        ]
        for statement in statements: self._run(statement)


    def _vertex_ids(self,tag):
        result=self._run(f"MATCH (v:`{tag}`) RETURN id(v) AS id")
        return [str(result.row_values(index)[0].cast()) for index in range(result.row_size())]


    def _edge_rows(self):
        result=self._run("MATCH (s)-[e]->(d) RETURN id(s) AS source,id(d) AS target,rank(e) AS rank,properties(e).kind AS kind")
        rows=[]
        for index in range(result.row_size()):
            values=result.row_values(index)
            rows.append((str(values[0].cast()),str(values[1].cast()),int(values[2].cast()),str(values[3].cast())))
        return rows


    def _delete_vertex_ids(self,ids):
        ids=sorted({str(vid) for vid in ids})
        for start in range(0,len(ids),100):
            values=",".join(q(vid) for vid in ids[start:start+100])
            if values: self._run(f"DELETE VERTEX {values} WITH EDGE")
        return len(ids)


    def _delete_edge_pairs(self,pairs):
        keys=sorted({(str(src),str(dst),int(rank)) for src,dst,rank in pairs})
        for src,dst,rank in keys:
            self._run(f"DELETE EDGE related {q(src)}->{q(dst)}@{rank}")
        return len(keys)


    def related(self,node_id,hops=1):
        hops=max(1,min(int(hops),3))
        resolved=self.resolve_node_id(node_id)
        result=self._run(f"GO {hops} STEPS FROM {q(resolved)} OVER related BIDIRECT YIELD src(edge) AS src,dst(edge) AS dst,rank(edge) AS rank,properties(edge).kind AS kind")
        rows=[]
        # rows() exposes raw Thrift Value objects. row_values() returns
        # ValueWrapper instances, whose cast() method is the public API.
        for index in range(result.row_size()):
            values=result.row_values(index)
            rows.append({"src":values[0].cast(),"dst":values[1].cast(),"rank":int(values[2].cast()),"kind":values[3].cast()})
        return rows


    def stats(self):
        vertices=self._run("MATCH (v) RETURN count(v) AS count").row_values(0)[0].as_int()
        edges=self._run("MATCH ()-[e]->() RETURN count(e) AS count").row_values(0)[0].as_int()
        return {"vertices":vertices,"edges":edges}


    @staticmethod
    def _nodes_from_result(result):
        nodes=[]
        for index in range(result.row_size()):
            values=result.row_values(index)
            nodes.append({"id":values[0].cast(),"tags":values[1].cast(),"properties":values[2].cast()})
        return nodes


    @staticmethod
    def _edges_from_result(result):
        edges=[]
        for index in range(result.row_size()):
            values=result.row_values(index)
            edges.append({
                "source":values[0].cast(),"target":values[1].cast(),
                "type":values[2].cast(),"rank":int(values[3].cast()),
                "properties":values[4].cast(),
            })
        return edges


    def _count_tag_nodes(self,tag,where=""):
        statement=f"MATCH (v:`{tag}`)"
        if where: statement+=f" WHERE {where}"
        result=self._run(statement+" RETURN count(v) AS count")
        return result.row_values(0)[0].as_int()


    def _fetch_tag_nodes(self,tag,where="",limit=300,offset=0):
        statement=f"MATCH (v:`{tag}`)"
        if where: statement+=f" WHERE {where}"
        statement+=(
            " RETURN id(v) AS id,labels(v) AS labels,properties(v) AS props"
            f" ORDER BY id SKIP {int(offset)} LIMIT {int(limit)}"
        )
        return self._nodes_from_result(self._run(statement))


    @staticmethod
    def _search_where(tag,term):
        variants=[]
        for value in (term,term.lower(),term.upper()):
            if value not in variants: variants.append(value)
        fields=[f"v.{tag}.kind",f"v.{tag}.props"]
        if tag=="ontology": fields.append("v.ontology.name")
        return " OR ".join(
            f"{field} CONTAINS {q(value)}"
            for value in variants
            for field in ["id(v)",*fields]
        )


    def _nodes_by_ids(self,ids):
        ids=sorted({str(value) for value in ids}); nodes=[]
        for start in range(0,len(ids),100):
            values=",".join(q(value) for value in ids[start:start+100])
            if not values: continue
            result=self._run(
                "MATCH (v) "
                f"WHERE id(v) IN [{values}] "
                "RETURN id(v) AS id,labels(v) AS labels,properties(v) AS props ORDER BY id"
            )
            nodes.extend(self._nodes_from_result(result))
        return nodes


    @staticmethod
    def _mode_edge_condition(mode):
        if mode in {"entity","ontology"}: return f"properties(e).kind!={q('INSTANCE_OF')}"
        if mode=="mapping": return f"properties(e).kind=={q('INSTANCE_OF')}"
        return ""


    def _edges_touching(self,ids,limit,mode):
        values=",".join(q(value) for value in sorted({str(value) for value in ids}))
        if not values: return []
        where=f"(id(s) IN [{values}] OR id(d) IN [{values}])"
        edge_condition=self._mode_edge_condition(mode)
        if edge_condition: where+=f" AND {edge_condition}"
        result=self._run(
            "MATCH (s)-[e:related]->(d) "
            f"WHERE {where} "
            "RETURN id(s) AS source,id(d) AS target,type(e) AS type,rank(e) AS edge_rank,properties(e) AS props "
            f"ORDER BY source,target,edge_rank LIMIT {int(limit)}"
        )
        return self._edges_from_result(result)


    def _edges_between(self,ids,limit,mode):
        values=",".join(q(value) for value in sorted({str(value) for value in ids}))
        if not values: return [],0
        where=f"id(s) IN [{values}] AND id(d) IN [{values}]"
        edge_condition=self._mode_edge_condition(mode)
        if edge_condition: where+=f" AND {edge_condition}"
        count=self._run(f"MATCH (s)-[e:related]->(d) WHERE {where} RETURN count(e) AS count").row_values(0)[0].as_int()
        result=self._run(
            f"MATCH (s)-[e:related]->(d) WHERE {where} "
            "RETURN id(s) AS source,id(d) AS target,type(e) AS type,rank(e) AS edge_rank,properties(e) AS props "
            f"ORDER BY source,target,edge_rank LIMIT {int(limit)}"
        )
        return self._edges_from_result(result),count


    def _count_mode_edges(self,mode):
        if mode=="entity": statement="MATCH (s:entity)-[e:related]->(d:entity)"
        elif mode=="ontology": statement="MATCH (s:ontology)-[e:related]->(d:ontology)"
        elif mode=="mapping": statement="MATCH (s:entity)-[e:related]->(d:ontology)"
        else: statement="MATCH (s)-[e:related]->(d)"
        edge_condition=self._mode_edge_condition(mode)
        if edge_condition: statement+=f" WHERE {edge_condition}"
        return self._run(statement+" RETURN count(e) AS count").row_values(0)[0].as_int()


    def _upsert_vertex(self, tag, vid, kind, props, name=None):
        if tag == "ontology":
            self._run(f"INSERT VERTEX ontology(kind,name,props) VALUES {q(vid)}:({q(kind)},{q(name)},{q(props)})")
        else:
            self._run(f"INSERT VERTEX entity(kind,props) VALUES {q(vid)}:({q(kind)},{q(props)})")

    def _upsert_edge(self, source, target, rank, kind, props):
        suffix = f"@{rank}" if rank else ""
        self._run(f"INSERT EDGE related(kind,props) VALUES {q(source)}->{q(target)}{suffix}:({q(kind)},{q(props)})")

    @staticmethod
    def _exact_where(term):
        return " OR ".join(f"id(v)=={q(value)}" for value in dict.fromkeys((term,term.lower(),term.upper())))
