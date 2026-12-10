#!/usr/bin/env python3
"""
kdm_graph_mcp.py -- MCP server that lets an AI assistant query the code/architecture knowledge graph
that json_to_neo4j.py loaded into Neo4j (n10s, handleVocabUris = SHORTEN).

Every tool is READ-ONLY: queries run in Neo4j read transactions with a timeout, all user input is passed as
query parameters (never concatenated into Cypher), and result sizes are capped.

Tools
    graph_schema_help                how the graph is shaped (read this before writing Cypher)
    repository_overview              repository, accepted architectural styles, node counts
    find_elements                    search classes, interfaces, enums, methods, fields, packages ...
    class_details                    one type: members, signatures, visibility, relations, roles, comments, source lines
    type_hierarchy                   transitive ancestors / descendants through extends + implements
    list_relations                   reified relationships (extends, implements, imports, implementation_of ...)
    architecture_summary             accepted styles, who plays which role, connectors
    validate_architecture_claims     tests every role claim against the connectors / code facts
    search_comments                  find comments (TODOs, Javadoc) by text
    run_read_query                   escape hatch: arbitrary read-only Cypher

Run
    export NEO4J_PASSWORD=...            (NEO4J_URI, NEO4J_USER, NEO4J_DATABASE optional)
    python kdm_graph_mcp.py --self-test  (calls every tool against your database and reports)
    python kdm_graph_mcp.py              (stdio MCP server; this is what the editor starts)

Never print to stdout in this file: with the stdio transport stdout carries the protocol. Logs go to stderr.
"""
import json
import logging
import os
import sys
from collections import defaultdict, deque
from typing import Any, Dict, List, Literal, Optional

try:                                                   # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:                                    # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
try:                                                   # errors raised as ToolError reach the model verbatim
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    try:
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError:
        ToolError = RuntimeError
try:
    from mcp.types import ToolAnnotations
except ImportError:                                    # very old 1.x: no annotations
    ToolAnnotations = None

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("kdm_graph_mcp")

# ---------------------------------------------------------------------------------------------------------
# configuration (environment variables, so the editor's MCP config can supply them)
# ---------------------------------------------------------------------------------------------------------
MAX_ROWS = int(os.getenv("KDM_MAX_ROWS", "200"))          # rows returned by any one query
TIMEOUT_S = float(os.getenv("KDM_QUERY_TIMEOUT", "20"))   # server-side query timeout
MAX_CHARS = int(os.getenv("KDM_MAX_CHARS", "60000"))      # size cap of one tool answer

# ---------------------------------------------------------------------------------------------------------
# vocabulary of the graph (names produced by n10s SHORTEN for the ontology namespaces)
# ---------------------------------------------------------------------------------------------------------
KIND_LABELS = {
    "class": "code__ClassUnit", "interface": "code__InterfaceUnit", "enum": "code__EnumeratedType",
    "method": "code__MethodUnit", "field": "code__MemberUnit", "package": "code__Package",
    "file": "code__CompilationUnit", "module": "code__CodeAssembly",
}
LABEL_KINDS = {v: k for k, v in KIND_LABELS.items()}
KIND_LIST = list(KIND_LABELS.values())
TYPE_LABELS = [KIND_LABELS[k] for k in ("class", "interface", "enum")]
RELATIONS = {
    "extends": "code__Extends", "implements": "code__Implements", "implementation_of": "code__ImplementationOf",
    "imports": "code__Imports", "instance_of": "code__InstanceOf", "parameter_to": "code__ParameterTo",
    "has_value": "code__HasValue",
}
REL_NAMES = {v: k for k, v in RELATIONS.items()}
ElementKind = Literal["any", "class", "interface", "enum", "method", "field", "package", "file", "module"]
RelationName = Literal["extends", "implements", "implementation_of", "imports", "instance_of", "parameter_to",
                       "has_value"]
Direction = Literal["ancestors", "descendants", "both"]

SCHEMA_HELP = """\
GRAPH SHAPE (Neo4j + neosemantics, vocabulary URIs shortened to prefix__name)

Node labels (every node also has :Resource and a unique `uri`):
  code__Package, code__CompilationUnit (a source file), code__CodeAssembly (build module or library),
  code__ClassUnit, code__InterfaceUnit, code__EnumeratedType, code__TemplateUnit (wrapper of a generic type),
  code__TemplateParameter, code__MethodUnit (methods AND constructors), code__MemberUnit (fields),
  code__Signature, code__ParameterUnit (parameters, return value, throws), code__Value, code__CommentUnit,
  code__LanguageUnit (holder of built-in/derived types), primitive types such as code__IntegerType,
  code__StringType, code__ArrayType, arch__Repository, arch__Connector, arch__ArchitecturalStyle,
  arch__ArchitecturalRole.
Properties: core__name, src__qualifiedName, src__file, src__startLine, src__endLine, code__isStatic,
  code__isFinal, code__isAbstract, code__text (comments), rdfs__label (labels of styles, roles, enum values),
  arch__url, arch__primaryLanguage, arch__styleRationale, arch__connectorKind, arch__protocol.
Containment: (parent)-[:code__codeElement]->(child). A generic type sits inside a code__TemplateUnit.
Types: (member)-[:code__type]->(datatype); a method's type is its code__Signature, whose
  -[:code__parameterUnit]-> code__ParameterUnit nodes carry code__pos and -[:code__parameterKind]-> a node
  labelled byValue / return / throws / variadic. Visibility: -[:code__export]-> or -[:code__exportKind]->
  a node with rdfs__label public/private/protected/unknown.
RELATIONSHIPS ARE REIFIED NODES, not edges. For `A extends B`:
  (r:code__Extends)-[:core__from]->(A) and (r)-[:core__to]->(B), and (A)-[:code__codeRelation]->(r).
  Relationship classes: code__Extends, code__Implements, code__ImplementationOf (method overrides a
  declaration), code__Imports (file -> type), code__InstanceOf (use of a generic with type arguments ->
  its code__TemplateUnit), code__ParameterTo, code__HasValue.
  Generic use such as Blackboard<Track> is its own node (named "Blackboard<Track>") that is InstanceOf the template.
Architecture (inferred by the extractor, filtered by the loader): (repo:arch__Repository)-[:arch__implementsStyle]
  ->(style), (element)-[:arch__hasRole]->(role)-[:arch__inStyle]->(style),
  (repo)-[:arch__hasConnector]->(c:arch__Connector) with -[:arch__connectorSource]-> and -[:arch__connectorTarget]->.
  Role/style individuals have uris like http://example.org/kdm/arch#role_Blackboard.
Not in the graph: method call edges, usage edges, annotations (the ontology has no place for them).
Architecture roles and styles are CLAIMS inferred by a heuristic extractor, not facts: use
validate_architecture_claims before relying on them.
"""


# ---------------------------------------------------------------------------------------------------------
# Cypher (all read-only; $-parameters only)
# ---------------------------------------------------------------------------------------------------------
Q_REPO = """
MATCH (r:arch__Repository)
OPTIONAL MATCH (r)-[:arch__implementsStyle]->(s)
RETURN r.rdfs__label AS name, r.arch__url AS url, r.arch__primaryLanguage AS primary_language,
       r.arch__styleRationale AS style_rationale, r.src__commit AS commit, r.src__branch AS branch,
       r.src__extractedBy AS extracted_by, toString(r.src__extractedAt) AS extracted_at,
       collect(s.rdfs__label) AS accepted_styles
"""
Q_COUNTS = """
MATCH (n) UNWIND labels(n) AS label
WITH label, count(*) AS nodes
WHERE label STARTS WITH 'code__' OR label STARTS WITH 'arch__'
RETURN label, nodes ORDER BY nodes DESC
"""
Q_FIND = """
MATCH (n:Resource)
WHERE any(l IN labels(n) WHERE l IN $labels)
  AND ($include_derived OR n.src__qualifiedName IS NOT NULL)
  AND ($q = '' OR toLower(n.core__name) CONTAINS toLower($q))
RETURN [l IN labels(n) WHERE l IN $kinds][0] AS label, n.core__name AS name,
       n.src__qualifiedName AS qualified_name, n.src__file AS file, n.src__startLine AS start_line
ORDER BY coalesce(qualified_name, name) LIMIT $limit
"""
Q_CLASS_HEADER = """
MATCH (c:Resource)
WHERE any(l IN labels(c) WHERE l IN $labels) AND c.src__qualifiedName IS NOT NULL
  AND (c.core__name = $name OR c.src__qualifiedName = $name)
OPTIONAL MATCH (c)-[:code__exportKind]->(ek)
RETURN c.uri AS uri, [l IN labels(c) WHERE l IN $kinds][0] AS label, c.core__name AS name,
       c.src__qualifiedName AS qualified_name, ek.rdfs__label AS visibility, c.code__isAbstract AS is_abstract,
       c.code__isFinal AS is_final, c.code__isStatic AS is_static, c.src__file AS file,
       c.src__startLine AS start_line, c.src__endLine AS end_line
ORDER BY qualified_name LIMIT 10
"""
Q_CLASS_MEMBERS = """
MATCH (c:Resource {uri: $uri})-[:code__codeElement]->(m)
WHERE any(l IN labels(m) WHERE l IN $kinds)
OPTIONAL MATCH (m)-[:code__export]->(ex)
OPTIONAL MATCH (m)-[:code__exportKind]->(ek)
OPTIONAL MATCH (m)-[:code__methodKind]->(mk)
OPTIONAL MATCH (m)-[:code__type]->(t)
RETURN m.uri AS uri, [l IN labels(m) WHERE l IN $kinds][0] AS label, m.core__name AS name,
       coalesce(ex.rdfs__label, ek.rdfs__label) AS visibility, mk.rdfs__label AS method_kind, t.core__name AS type,
       m.code__isStatic AS is_static, m.code__isFinal AS is_final, m.code__isAbstract AS is_abstract,
       m.src__startLine AS start_line, m.src__endLine AS end_line
ORDER BY start_line
"""
Q_CLASS_PARAMS = """
MATCH (c:Resource {uri: $uri})-[:code__codeElement]->(m:code__MethodUnit)-[:code__type]->(:code__Signature)
      -[:code__parameterUnit]->(p)
OPTIONAL MATCH (p)-[:code__parameterKind]->(pk)
OPTIONAL MATCH (p)-[:code__type]->(pt)
RETURN m.uri AS method_uri, p.core__name AS name, pk.rdfs__label AS kind, pt.core__name AS type, p.code__pos AS pos
"""
Q_CLASS_CONSTANTS = "MATCH (:Resource {uri: $uri})-[:code__value]->(v) RETURN v.core__name AS name ORDER BY name"
Q_CLASS_ROLES = "MATCH (:Resource {uri: $uri})-[:arch__hasRole]->(r) RETURN r.rdfs__label AS role"
Q_CLASS_OUT = """
MATCH (c:Resource {uri: $uri})-[:code__codeRelation]->(r)-[:core__to]->(t)
RETURN [l IN labels(r) WHERE l IN $rels][0] AS relation, t.core__name AS target,
       t.src__qualifiedName AS target_qualified_name ORDER BY relation, target
"""
Q_CLASS_IN = """
MATCH (r)-[:core__to]->(c:Resource {uri: $uri}), (r)-[:core__from]->(s)
RETURN [l IN labels(r) WHERE l IN $rels][0] AS relation, s.core__name AS source,
       s.src__qualifiedName AS source_qualified_name ORDER BY relation, source
"""
Q_CLASS_COMMENTS = """
MATCH (:Resource {uri: $uri})-[:code__comment]->(cm)
RETURN cm.code__text AS text, cm.src__commentKind AS kind, cm.src__startLine AS line ORDER BY line
"""
Q_HIER = """
MATCH (r)-[:core__from]->(s), (r)-[:core__to]->(t)
WHERE r:code__Extends OR r:code__Implements
OPTIONAL MATCH (t)-[:code__codeRelation]->(:code__InstanceOf)-[:core__to]->(:code__TemplateUnit)
               -[:code__codeElement]->(d)
WHERE d:code__ClassUnit OR d:code__InterfaceUnit
RETURN CASE WHEN r:code__Extends THEN 'extends' ELSE 'implements' END AS kind,
       s.uri AS s_uri, s.core__name AS s_name, s.src__qualifiedName AS s_qn,
       t.uri AS t_uri, t.core__name AS t_name, t.src__qualifiedName AS t_qn,
       d.uri AS d_uri, d.core__name AS d_name, d.src__qualifiedName AS d_qn
"""
Q_ARCH_STYLES = """
MATCH (:arch__Repository)-[:arch__implementsStyle]->(style)
OPTIONAL MATCH (role)-[:arch__inStyle]->(style)
OPTIONAL MATCH (e)-[:arch__hasRole]->(role)
RETURN style.rdfs__label AS style, role.uri AS role_uri, role.rdfs__label AS role,
       collect(DISTINCT e.core__name) AS elements
ORDER BY style, role
"""
Q_CONNECTORS = """
MATCH (:arch__Repository)-[:arch__hasConnector]->(c)
OPTIONAL MATCH (c)-[:arch__connectorSource]->(s)
OPTIONAL MATCH (c)-[:arch__connectorTarget]->(t)
RETURN c.uri AS uri, c.rdfs__label AS label, c.arch__connectorKind AS kind, c.arch__protocol AS protocol,
       s.uri AS source_uri, s.core__name AS source, t.uri AS target_uri, t.core__name AS target
ORDER BY label
"""
Q_ROLE_CLAIMS = """
MATCH (e)-[:arch__hasRole]->(role)
RETURN e.uri AS element_uri, e.core__name AS element, e.src__qualifiedName AS qualified_name,
       role.uri AS role_uri, role.rdfs__label AS role
ORDER BY role, element
"""
Q_COMMENTS = """
MATCH (o)-[:code__comment]->(c:code__CommentUnit)
WHERE toLower(c.code__text) CONTAINS toLower($q)
RETURN [l IN labels(o) WHERE l IN $kinds][0] AS label, o.core__name AS owner, o.src__qualifiedName AS owner_qualified_name,
       c.code__text AS text, c.src__commentKind AS comment_kind, o.src__file AS file, c.src__startLine AS line
ORDER BY file, line LIMIT $limit
"""


def q_relations(label: str) -> str:
    """Relationship listing for one reified relationship class. `label` must come from RELATIONS (whitelist)."""
    assert label in RELATIONS.values()
    return f"""
MATCH (r:`{label}`)-[:core__from]->(s), (r)-[:core__to]->(t)
WHERE ($src = '' OR toLower(s.core__name) CONTAINS toLower($src))
  AND ($tgt = '' OR toLower(t.core__name) CONTAINS toLower($tgt))
OPTIONAL MATCH (so)-[:code__codeElement]->(s) WHERE NOT so:code__TemplateUnit
RETURN s.core__name AS source, s.src__qualifiedName AS source_qualified_name, so.core__name AS source_owner,
       t.core__name AS target, t.src__qualifiedName AS target_qualified_name,
       s.src__file AS file, s.src__startLine AS line
ORDER BY source, target LIMIT $limit
"""


# ---------------------------------------------------------------------------------------------------------
# Neo4j access
# ---------------------------------------------------------------------------------------------------------
class Rows(list):
    """Result rows; `.truncated` is True when more rows existed than the cap allowed."""
    truncated = False


class Graph:
    def __init__(self):
        self._driver = None

    def _get_driver(self):
        if self._driver is None:
            password = os.getenv("NEO4J_PASSWORD")
            if not password:
                raise ToolError("NEO4J_PASSWORD is not set in the MCP server's environment. Tell the user to add it "
                                "to the `env` block of this server in the editor's MCP configuration.")
            try:
                from neo4j import GraphDatabase
            except ImportError:
                raise ToolError("The 'neo4j' Python driver is not installed in the interpreter that runs this "
                                "server. Tell the user to run: pip install neo4j (in that interpreter).")
            self._driver = GraphDatabase.driver(os.getenv("NEO4J_URI", "neo4j://localhost:7687"),
                                                auth=(os.getenv("NEO4J_USER", "neo4j"), password))
        return self._driver

    def query(self, cypher: str, params: Optional[dict] = None, max_rows: Optional[int] = None) -> Rows:
        driver = self._get_driver()                       # raises a readable ToolError first when misconfigured
        from neo4j import unit_of_work
        from neo4j.exceptions import DriverError, Neo4jError
        cap = max(1, min(max_rows or MAX_ROWS, MAX_ROWS))
        params = params or {}

        @unit_of_work(timeout=TIMEOUT_S)
        def work(tx):
            out = Rows()
            for record in tx.run(cypher, params):
                if len(out) >= cap:
                    out.truncated = True
                    break
                out.append(record.data())
            return out

        try:
            with driver.session(database=os.getenv("NEO4J_DATABASE") or None) as session:
                return session.execute_read(work)          # read access mode: Neo4j rejects writes
        except Neo4jError as e:
            raise ToolError(f"Neo4j rejected the query ({e.code}): {e.message}") from e
        except DriverError as e:
            raise ToolError(f"Could not talk to Neo4j at {os.getenv('NEO4J_URI', 'neo4j://localhost:7687')}: {e}") from e

    def close(self):
        if self._driver is not None:
            self._driver.close()
            self._driver = None


GRAPH = Graph()


def _out(obj: Any) -> str:
    text = json.dumps(obj, indent=2, default=str, ensure_ascii=False)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n... [answer cut at {MAX_CHARS} characters; narrow the request]"
    return text


def _limit(n: int, default: int = 25) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, MAX_ROWS))


def _kind(label: Optional[str]) -> Optional[str]:
    return LABEL_KINDS.get(label, label.split("__", 1)[-1] if label else None)


def _without(d: dict, *keys: str) -> dict:
    return {k: v for k, v in d.items() if k not in keys}


def _clean(d: dict) -> dict:
    """Drop null values so answers stay short."""
    return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------------------------------------------------
# pure logic (separate from Cypher so it can be tested without a database)
# ---------------------------------------------------------------------------------------------------------
def build_signature(name: str, rows: List[dict]) -> str:
    """'ReturnType name(Type p, ...) throws X' from the parameter rows of one method."""
    ret = next((r["type"] for r in rows if r.get("kind") == "return"), None)
    params = sorted((r for r in rows if r.get("kind") in ("byValue", "variadic", "byReference", "byName")),
                    key=lambda r: (r.get("pos") is None, r.get("pos") or 0))
    plist = ", ".join(f"{p.get('type') or '?'}{'...' if p.get('kind') == 'variadic' else ''} {p.get('name')}"
                      for p in params)
    throws = [r["type"] or r["name"] for r in rows if r.get("kind") == "throws"]
    return (f"{ret} " if ret else "") + f"{name}({plist})" + (f" throws {', '.join(throws)}" if throws else "")


def type_hierarchy_from_edges(edges: List[dict], name: str, direction: str = "both") -> dict:
    """Transitive closure over extends/implements. Generic targets are resolved to the declared type."""
    nodes: Dict[str, tuple] = {}
    up, down = defaultdict(list), defaultdict(list)
    for e in edges:
        generic = bool(e.get("d_uri"))
        t_uri, t_name, t_qn = ((e["d_uri"], e["d_name"], e.get("d_qn")) if generic
                               else (e["t_uri"], e["t_name"], e.get("t_qn")))
        inst = e["t_name"] if generic else None
        nodes[e["s_uri"]] = (e["s_name"], e.get("s_qn"))
        nodes[t_uri] = (t_name, t_qn)
        up[e["s_uri"]].append((t_uri, e["kind"], inst))
        down[t_uri].append((e["s_uri"], e["kind"], inst))
    starts = [u for u, (n, qn) in nodes.items() if name in (n, qn)]
    if not starts:
        return {"matches": [], "note": f"'{name}' takes part in no extends/implements relation. Check the spelling "
                                       "with find_elements, or it has no supertypes/subtypes in the analysed code."}

    def walk(adjacent, arrow):
        found = []
        for start in starts:
            seen, queue = {start}, deque([(start, nodes[start][0], 0)])
            while queue:
                uri, path, depth = queue.popleft()
                for nxt, kind, inst in adjacent[uri]:
                    if nxt in seen:
                        continue
                    seen.add(nxt)
                    n, qn = nodes[nxt]
                    label = n + (f" (as {inst})" if inst else "")
                    new_path = f"{path} {arrow(kind)} {label}"
                    found.append(_clean({"name": n, "qualified_name": qn, "relation": kind, "depth": depth + 1,
                                         "as_instantiated": inst, "path": new_path}))
                    queue.append((nxt, new_path, depth + 1))
        return sorted(found, key=lambda x: (x["depth"], x["name"]))

    result: Dict[str, Any] = {"matches": [{"name": nodes[u][0], "qualified_name": nodes[u][1]} for u in starts]}
    if direction in ("ancestors", "both"):
        result["ancestors"] = walk(up, lambda k: f"-{k}->")
    if direction in ("descendants", "both"):
        result["descendants"] = walk(down, lambda k: f"<-{k}-")
    return result


def _role_key(uri: Optional[str]) -> str:
    return (uri or "").rsplit("#", 1)[-1]


# Evidence rules used by validate_architecture_claims. They are HEURISTICS defined here (the ontology states
# the roles, not how to verify them): each says which connector must exist for an element holding `role`.
VALIDATION_RULES = [
    {"role": "role_KnowledgeSource", "needs": "outgoing", "others": ["role_Blackboard"],
     "text": "a knowledge source should have a connector to an element that holds the Blackboard role"},
    {"role": "role_Controller", "needs": "outgoing", "others": ["role_KnowledgeSource"],
     "text": "a controller should have a connector to an element that holds the Knowledge source role"},
    {"role": "role_Blackboard", "needs": "incoming", "others": ["role_KnowledgeSource"],
     "text": "a blackboard should be the target of a connector from a Knowledge source"},
    {"role": "role_Client", "needs": "outgoing", "others": ["role_Server", "role_ServiceInterface"],
     "text": "a client should have a connector to a Server or Service interface"},
    {"role": "role_Server", "needs": "incoming", "others": ["role_Client"],
     "text": "a server should be the target of a connector from a Client"},
]


def validate_claims(role_rows: List[dict], connectors: List[dict], style_roles: List[dict]) -> dict:
    holders = defaultdict(set)                                    # role key -> element uris
    for r in role_rows:
        holders[_role_key(r["role_uri"])].add(r["element_uri"])
    rules = {r["role"]: r for r in VALIDATION_RULES}
    findings = []
    for r in role_rows:
        key, rule = _role_key(r["role_uri"]), rules.get(_role_key(r["role_uri"]))
        base = {"element": r["element"], "qualified_name": r.get("qualified_name"), "role": r["role"]}
        if rule is None:
            findings.append({**base, "status": "unchecked", "reason": "no evidence rule is defined for this role"})
            continue
        want = set().union(*(holders[o] for o in rule["others"]))
        near, far = ("source_uri", "target_uri") if rule["needs"] == "outgoing" else ("target_uri", "source_uri")
        hits = [c for c in connectors if c.get(near) == r["element_uri"] and c.get(far) in want]
        if hits:
            findings.append({**base, "status": "supported", "rule": rule["text"],
                             "evidence": [_clean({"connector": c["label"], "kind": c.get("kind"),
                                                  "protocol": c.get("protocol")}) for c in hits]})
        else:
            findings.append({**base, "status": "unsupported", "rule": rule["text"],
                             "reason": "no such connector exists in the extracted data"})
    missing = [{"style": s["style"], "role": s["role"]} for s in style_roles if s.get("role") and not s["elements"]]
    count = lambda st: sum(1 for f in findings if f["status"] == st)
    return {"summary": {"supported": count("supported"), "unsupported": count("unsupported"),
                        "unchecked": count("unchecked"), "roles_without_any_element": len(missing)},
            "findings": findings, "style_roles_nobody_plays": missing,
            "caveat": "A connector is itself an extractor inference. 'unsupported' means the extracted data does not "
                      "back the claim, not that the claim is false (e.g. an interface may legitimately not touch the "
                      "blackboard itself)."}


# ---------------------------------------------------------------------------------------------------------
# MCP server and tools
# ---------------------------------------------------------------------------------------------------------
mcp = _Server("kdm-graph", instructions=(
    "Query the knowledge graph of an analysed code repository (program elements and inferred architecture). "
    "Start with repository_overview, use find_elements to resolve names, class_details/type_hierarchy for "
    "structure, and validate_architecture_claims before trusting any architectural role or style."))
_RO = {"annotations": ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                      openWorldHint=False)} if ToolAnnotations else {}


@mcp.tool(**_RO)
def graph_schema_help() -> str:
    """Explain how the code knowledge graph is modelled (labels, properties, reified relationships, architecture
    claims). Read this before writing Cypher for run_read_query."""
    return SCHEMA_HELP


@mcp.tool(**_RO)
def repository_overview() -> str:
    """Summarise the analysed repository: name, URL, language, commit, the architectural styles the loader
    accepted, and how many nodes of each type are in the graph."""
    repo = GRAPH.query(Q_REPO)
    counts = GRAPH.query(Q_COUNTS)
    return _out({"repository": [_clean(r) for r in repo],
                 "node_counts": {_kind(r["label"]) if r["label"] in LABEL_KINDS else r["label"]: r["nodes"]
                                 for r in counts}})


@mcp.tool(**_RO)
def find_elements(name_contains: str = "", kind: ElementKind = "any", include_derived: bool = False,
                  limit: int = 25) -> str:
    """Search code elements by (part of) their name, case-insensitive. Use it to resolve a name before calling
    class_details or type_hierarchy.

    name_contains: substring of the simple name; empty lists everything of that kind.
    kind: any | class | interface | enum | method | field | package | file | module.
    include_derived: also return synthetic nodes (array types, generic instantiations like 'List<Track>',
        primitive/built-in types) that have no source location.
    Returns name, qualified_name, kind, file and start line."""
    labels = KIND_LIST if kind == "any" else [KIND_LABELS[kind]]
    rows = GRAPH.query(Q_FIND, {"labels": labels, "kinds": KIND_LIST, "q": name_contains.strip(),
                                "include_derived": include_derived, "limit": _limit(limit)})
    return _out({"count": len(rows), "truncated": rows.truncated,
                 "elements": [_clean({**_without(r, "label"), "kind": _kind(r["label"])}) for r in rows]})


@mcp.tool(**_RO)
def class_details(name: str) -> str:
    """Everything known about one class, interface or enum: visibility and modifiers, source file and lines,
    members (fields, methods, constructors with full signatures), enum constants, relations it has (extends,
    implements, ...) and relations pointing at it, architectural roles claimed for it, and its comments.

    name: simple name ('TrackBoard') or qualified name ('io.harborwatch.board.TrackBoard'). If several types
    share the simple name, all are returned."""
    heads = GRAPH.query(Q_CLASS_HEADER, {"labels": TYPE_LABELS, "kinds": KIND_LIST, "name": name.strip()})
    if not heads:
        return _out({"found": False, "note": f"No class/interface/enum named '{name}'. Use find_elements."})
    results = []
    for h in heads:
        uri = h["uri"]
        members = GRAPH.query(Q_CLASS_MEMBERS, {"uri": uri, "kinds": KIND_LIST})
        params = defaultdict(list)
        for p in GRAPH.query(Q_CLASS_PARAMS, {"uri": uri}):
            params[p["method_uri"]].append(p)
        items = []
        for m in members:
            kind = m["method_kind"] if m["label"] == KIND_LABELS["method"] and m.get("method_kind") else _kind(m["label"])
            item = {"kind": kind, "name": m["name"], "visibility": m.get("visibility"),
                    "static": m.get("is_static") or None, "final": m.get("is_final") or None,
                    "abstract": m.get("is_abstract") or None, "lines": f"{m['start_line']}-{m['end_line']}"
                    if m.get("start_line") else None}
            if m["label"] == KIND_LABELS["method"]:
                item["signature"] = build_signature(m["name"], params.get(m["uri"], []))
            elif m.get("type"):
                item["type"] = m["type"]
            items.append(_clean(item))
        rels = {"rels": list(RELATIONS.values())}
        entry = {"kind": _kind(h["label"]), "name": h["name"], "qualified_name": h["qualified_name"],
                 "visibility": h.get("visibility"), "abstract": h.get("is_abstract") or None,
                 "final": h.get("is_final") or None, "static": h.get("is_static") or None,
                 "file": h.get("file"), "lines": f"{h['start_line']}-{h['end_line']}" if h.get("start_line") else None,
                 "architectural_roles_claimed": [r["role"] for r in GRAPH.query(Q_CLASS_ROLES, {"uri": uri})],
                 "members": items,
                 "outgoing_relations": [_clean({**r, "relation": REL_NAMES.get(r["relation"], r["relation"])})
                                        for r in GRAPH.query(Q_CLASS_OUT, {"uri": uri, **rels})],
                 "incoming_relations": [_clean({**r, "relation": REL_NAMES.get(r["relation"], r["relation"])})
                                        for r in GRAPH.query(Q_CLASS_IN, {"uri": uri, **rels})],
                 "comments": [_clean(c) for c in GRAPH.query(Q_CLASS_COMMENTS, {"uri": uri})]}
        if h["label"] == KIND_LABELS["enum"]:
            entry["constants"] = [c["name"] for c in GRAPH.query(Q_CLASS_CONSTANTS, {"uri": uri})]
        results.append(_clean(entry))
    return _out({"found": True, "matches": results})


@mcp.tool(**_RO)
def type_hierarchy(name: str, direction: Direction = "both") -> str:
    """Transitive supertypes and/or subtypes of a class or interface through extends and implements, e.g.
    that AisDecoder is a KnowledgeSource because it extends AbstractKnowledgeSource which implements it. Each
    result has the relation chain as a readable path.

    name: simple or qualified type name. direction: ancestors | descendants | both."""
    edges = GRAPH.query(Q_HIER, max_rows=MAX_ROWS * 10)
    return _out(type_hierarchy_from_edges(list(edges), name.strip(), direction))


@mcp.tool(**_RO)
def list_relations(relation: RelationName, source_contains: str = "", target_contains: str = "", limit: int = 50) -> str:
    """List structural relationships of one kind between code elements.

    relation: extends | implements | implementation_of (a method overriding/implementing a declaration) |
        imports (file -> type) | instance_of (generic use -> template) | parameter_to | has_value.
    source_contains / target_contains: optional case-insensitive name filters on either end.
    Returns each pair with qualified names, owner of the source (e.g. the class of a method) and source line."""
    rows = GRAPH.query(q_relations(RELATIONS[relation]), {"src": source_contains.strip(),
                                                          "tgt": target_contains.strip(), "limit": _limit(limit, 50)})
    return _out({"relation": relation, "count": len(rows), "truncated": rows.truncated,
                 "pairs": [_clean(r) for r in rows]})


@mcp.tool(**_RO)
def architecture_summary() -> str:
    """The architecture CLAIMS stored in the graph: accepted architectural styles with the elements that play each
    of the style's roles (and roles nobody plays), plus the connectors between elements with kind and protocol.
    These come from a heuristic extractor, so check them with validate_architecture_claims."""
    styles = GRAPH.query(Q_ARCH_STYLES)
    grouped: Dict[str, dict] = {}
    for r in styles:
        g = grouped.setdefault(r["style"], {"style": r["style"], "roles": []})
        if r.get("role"):
            g["roles"].append({"role": r["role"], "played_by": r["elements"]})
    return _out({"styles": list(grouped.values()), "connectors": [_clean({k: v for k, v in c.items()
                                                                          if not k.endswith("_uri") and k != "uri"})
                                                                  for c in GRAPH.query(Q_CONNECTORS)]})


@mcp.tool(**_RO)
def validate_architecture_claims() -> str:
    """Test every architectural role claim against the extracted connectors. For each (element, role) it reports
    supported (with the connector as evidence), unsupported (the extracted data does not back the claim), or
    unchecked (no rule for that role), and lists roles of an accepted style that no element plays. Use it before
    relying on, or reporting, any architectural conclusion."""
    return _out(validate_claims(list(GRAPH.query(Q_ROLE_CLAIMS)), list(GRAPH.query(Q_CONNECTORS)),
                                list(GRAPH.query(Q_ARCH_STYLES))))


@mcp.tool(**_RO)
def search_comments(text: str, limit: int = 25) -> str:
    """Find source comments (Javadoc, TODOs, ...) containing the given text, with the element they belong to,
    file and line. Example: text='TODO'."""
    rows = GRAPH.query(Q_COMMENTS, {"q": text.strip(), "kinds": KIND_LIST, "limit": _limit(limit)})
    return _out({"count": len(rows), "truncated": rows.truncated,
                 "comments": [_clean({**_without(r, "label"), "kind": _kind(r["label"])}) for r in rows]})


@mcp.tool(**_RO)
def run_read_query(cypher: str, parameters: Optional[Dict[str, Any]] = None) -> str:
    """Run an arbitrary READ-ONLY Cypher query (writes are rejected by Neo4j). Call graph_schema_help first:
    relationships such as extends are reified nodes. Use $name parameters via `parameters` instead of inlining
    values. Results are capped at the configured row limit; add LIMIT yourself for large scans.

    Example: MATCH (c:code__ClassUnit) WHERE c.src__file IS NOT NULL RETURN c.core__name AS name LIMIT 10"""
    text = cypher.strip().rstrip(";").strip()
    if not text:
        raise ToolError("Empty query.")
    rows = GRAPH.query(text, parameters or {})
    return _out({"row_count": len(rows), "truncated": rows.truncated, "rows": list(rows)})


# ---------------------------------------------------------------------------------------------------------
# self-test: exercises every tool against the real database
# ---------------------------------------------------------------------------------------------------------
def self_test() -> int:
    print(f"Neo4j: {os.getenv('NEO4J_URI', 'neo4j://localhost:7687')} as {os.getenv('NEO4J_USER', 'neo4j')}")
    failures = 0

    def step(label, fn, *a, **kw):
        nonlocal failures
        try:
            res = fn(*a, **kw)
            data = json.loads(res) if res.lstrip().startswith(("{", "[")) else res
            print(f"  ok    {label}")
            return data
        except Exception as e:
            failures += 1
            print(f"  FAIL  {label}: {e}")
            return None

    step("graph_schema_help", graph_schema_help)
    ov = step("repository_overview", repository_overview)
    if ov:
        print("        repository:", (ov["repository"] or [{}])[0].get("name"), "| styles:",
              (ov["repository"] or [{}])[0].get("accepted_styles"))
    found = step("find_elements(kind=class)", find_elements, "", "class", False, 5)
    target = (found or {}).get("elements", [{}])[0].get("qualified_name") if found and found.get("elements") else None
    if target:
        d = step(f"class_details({target})", class_details, target)
        if d:
            print("        members:", len(d["matches"][0].get("members", [])))
        h = step(f"type_hierarchy({target})", type_hierarchy, target)
    else:
        print("  skip  class_details / type_hierarchy: no class found (is the graph loaded?)")
    for rel in ("extends", "implements", "implementation_of", "imports"):
        step(f"list_relations({rel})", list_relations, rel, "", "", 5)
    step("architecture_summary", architecture_summary)
    v = step("validate_architecture_claims", validate_architecture_claims)
    if v:
        print("        ", v["summary"])
    step("search_comments(TODO)", search_comments, "TODO", 5)
    step("run_read_query", run_read_query, "MATCH (n:Resource) RETURN count(n) AS nodes")
    try:
        run_read_query("CREATE (n:KdmMcpSelfTestProbe) DELETE n")   # leaves no trace even if it were accepted
        failures += 1
        print("  FAIL  write query was NOT rejected -- do not use this server until that is resolved")
    except Exception as e:
        print(f"  ok    write attempt rejected ({str(e)[:70]})")
    GRAPH.close()
    print("self-test:", "all good" if not failures else f"{failures} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    mcp.run()
