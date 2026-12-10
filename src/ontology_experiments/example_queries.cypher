// Example queries for the graph produced by json_to_neo4j.py (n10s, handleVocabUris = SHORTEN).
//
// Naming rules in the graph
//   * label                code__ClassUnit, code__MethodUnit, arch__Repository ...   (every node also has :Resource)
//   * relationship type    code__codeElement, arch__hasRole, core__from, core__to ...
//   * property             core__name, src__file, code__isStatic, rdfs__label ...
//   * KDM relationships are reified nodes:  (rel)-[:core__from]->(source),  (rel)-[:core__to]->(target)


// 1. What was loaded, by type -------------------------------------------------------------------
MATCH (n:Resource) UNWIND labels(n) AS label
WITH label, count(*) AS nodes WHERE label <> 'Resource'
RETURN label, nodes ORDER BY nodes DESC;


// 2. Who implements / extends what --------------------------------------------------------------
MATCH (r:code__Implements)-[:core__from]->(src), (r)-[:core__to]->(dst)
RETURN 'implements' AS relation, src.core__name AS source, dst.core__name AS target
UNION
MATCH (r:code__Extends)-[:core__from]->(src), (r)-[:core__to]->(dst)
RETURN 'extends' AS relation, src.core__name AS source, dst.core__name AS target;


// 3. Inferred is-a: class -> parent class -> interface the parent implements ----------------------
MATCH (a:code__ClassUnit)<-[:core__from]-(:code__Extends)-[:core__to]->(parent),
      (parent)<-[:core__from]-(:code__Implements)-[:core__to]->(iface)
RETURN a.core__name AS class, parent.core__name AS via, iface.core__name AS is_also_a;


// 4. Implementers of a generic interface, seen through the template instantiation ------------------
MATCH (r:code__Implements)-[:core__from]->(impl), (r)-[:core__to]->(inst),
      (inst)-[:code__codeRelation]->(:code__InstanceOf)-[:core__to]->(:code__TemplateUnit)
            -[:code__codeElement]->(decl:code__InterfaceUnit)
RETURN impl.core__name AS implementer, decl.core__name AS generic_interface, inst.core__name AS as_instantiated;


// 5. Accepted architectural claims: style, and which elements play which role ---------------------
MATCH (:arch__Repository)-[:arch__implementsStyle]->(style)
OPTIONAL MATCH (e)-[:arch__hasRole]->(role)-[:arch__inStyle]->(style)
RETURN style.rdfs__label AS style, role.rdfs__label AS role, collect(e.core__name) AS elements
ORDER BY role;


// 6. Test a claim against the code facts ----------------------------------------------------------
// A component that claims the Knowledge-source role should have a connector to an element holding the
// Blackboard role. Anything returned is a claim the extracted structure does not back up.
MATCH (ks)-[:arch__hasRole]->(:Resource {uri: 'http://example.org/kdm/arch#role_KnowledgeSource'})
WHERE NOT EXISTS {
  MATCH (c:arch__Connector)-[:arch__connectorSource]->(ks),
        (c)-[:arch__connectorTarget]->(b)-[:arch__hasRole]
            ->(:Resource {uri: 'http://example.org/kdm/arch#role_Blackboard'})
}
RETURN ks.core__name AS knowledge_source_without_supporting_connector;


// 7. Where is it in the source? (provenance) ---------------------------------------------------------
MATCH (c:code__ClassUnit {core__name: 'TrackBoard'})
RETURN c.src__file AS file, c.src__startLine AS from_line, c.src__endLine AS to_line;


// 8. Public API of a class, with signatures ------------------------------------------------------------
MATCH (c:code__ClassUnit {core__name: 'TrackBoard'})-[:code__codeElement]->(m:code__MethodUnit)
WHERE (m)-[:code__export]->(:Resource {uri: 'http://example.org/kdm/code#ExportKind_public'})
OPTIONAL MATCH (m)-[:code__type]->(sig:code__Signature)
RETURN m.core__name AS method, sig.core__name AS signature ORDER BY method;
