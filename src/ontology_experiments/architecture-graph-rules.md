# Code knowledge graph (MCP server `kdm-graph`)

A Neo4j knowledge graph describes the structure and the inferred architecture of an analysed repository.
It is reachable through the `kdm-graph` MCP tools. Prefer these tools to guessing.

## When to use it
- Questions about the structure of the analysed code: which classes, interfaces and methods exist, who extends or
  implements what, what a type contains, where something is defined, what is imported.
- Questions about the architecture: which architectural style the repository follows and which component plays
  which role.

## How to use it
1. Start with `repository_overview`. Note the commit it reports and whether the workspace matches that commit.
2. Resolve names with `find_elements` before calling `class_details` or `type_hierarchy`.
3. Use `class_details` for one type, `type_hierarchy` for inheritance chains, `list_relations` for sets of relations.
4. Use `run_read_query` only when no other tool fits, and call `graph_schema_help` first. Relationships such as
   "extends" are nodes in this graph, not edges.

## Treat architecture as claims, not facts
Architectural styles, roles and connectors were inferred by a heuristic extractor and filtered by a loader.
Before stating an architectural conclusion, call `validate_architecture_claims`. Report which claims are
supported (and by which connector) and which are unsupported. "Unsupported" means the extracted data does not
back the claim, not that the claim is wrong; say so.

## Limits of the graph
- It has no method-call edges, no usage edges and no annotations. For "who calls X" or "what does this method do",
  read the source files, using the file and line numbers the tools return.
- Do not infer facts the graph does not contain. If a tool returns nothing, say that nothing was found.

## Answer style
Give qualified names with file and line numbers so every statement can be traced to the source. All tools are
read-only; never try to modify the graph. If a tool returns an error, read its message and fix the call.
