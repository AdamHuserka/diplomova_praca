#!/usr/bin/env python3
"""
json_to_neo4j.py -- load a repository-extraction JSON into Neo4j (neosemantics / n10s)
using the KDM Code-package ontology plus the architecture overlay.

Pipeline
    1. read + sanity-check the extractor JSON            (ids, parents, references, summary counts)
    2. convert it to RDF, minting only terms that exist in the two ontology files
    3. check the RDF against the ontology                (domain / range / allValuesFrom / cardinality / functional)
    4. push it through n10s.rdf.import.inline            (skip with --dry-run; --export-rdf writes the RDF to disk)
    5. read the graph back and compare it with what was sent

Why RDF in the middle: n10s turns RDF into a property graph deterministically (rdf:type -> label,
object property -> relationship, datatype property -> property). Going through RDF means the ontology
is enforced *before* the database sees anything, and the graph shape is exactly what n10s documents.

What is written (extractor concept -> ontology term)
    build module / external library -> code:CodeAssembly      package -> code:Package
    source file                      -> code:CompilationUnit
    class / interface / enum         -> code:ClassUnit / code:InterfaceUnit / code:EnumeratedType (+ code:Value)
    generic type                     -> code:TemplateUnit wrapping the definition, code:TemplateParameter,
                                        code:ParameterTo; every use with type arguments -> instantiation node
                                        + code:InstanceOf (+ code:ParameterTo from each argument)
    field / method / constructor     -> code:MemberUnit / code:MethodUnit (code:MethodKind_constructor)
    method signature                 -> code:Signature + code:ParameterUnit (kinds: byValue, return, throws, variadic)
    primitive, String, array         -> code:IntegerType ... / code:StringType / code:ArrayType (+ItemUnit, IndexUnit)
    comment                          -> code:CommentUnit            constant initializer -> code:Value + code:HasValue
    extends / implements / imports   -> code:Extends / code:Implements / code:Imports
    overrides of an abstract method  -> code:ImplementationOf
    detected pattern / tag / interaction -> arch:implementsStyle / arch:hasRole / arch:Connector
Not representable in the supplied ontology (counted in the report, never silently lost): call edges, usage
edges, annotations, and the visibility of interfaces/enums.

Requirements
    pip install rdflib>=6 neo4j>=5          (neo4j only needed when loading)
    Neo4j 5.x with the neosemantics (n10s) plugin installed
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS, XSD

log = logging.getLogger("json_to_neo4j")

# --------------------------------------------------------------------------------------------------
# Namespaces. The first five are fixed by the ontology files. SRC is NOT part of the ontology: it carries
# provenance (file, line, commit) so that an answer taken from the graph can be traced to the source.
# --------------------------------------------------------------------------------------------------
CORE = Namespace("http://example.org/kdm/core#")
KDM = Namespace("http://example.org/kdm/kdm#")
ACTION = Namespace("http://example.org/kdm/action#")
CODE = Namespace("http://example.org/kdm/code#")
ARCH = Namespace("http://example.org/kdm/arch#")
KDMX = Namespace("http://example.org/kdm/meta#")
SRC = Namespace("http://example.org/kdm/source#")

# prefixes registered in n10s, so labels / relationship types / properties read code__ClassUnit,
# code__codeElement, core__name ... instead of auto-generated ns0__, ns1__ names.
NS_PREFIXES = {"core": CORE, "kdm": KDM, "action": ACTION, "code": CODE, "arch": ARCH, "kdmx": KDMX,
               "src": SRC, "rdfs": RDFS}

GRAPH_CONFIG = {
    "handleVocabUris": "SHORTEN",    # rdf:type object code:ClassUnit -> label code__ClassUnit
    "handleMultival": "OVERWRITE",   # every datatype property in the ontology is functional
    "handleRDFTypes": "LABELS",      # types become labels, no extra type nodes
    "keepLangTag": False,
    "keepCustomDataTypes": False,
    "applyNeo4jNaming": False,
}

# --------------------------------------------------------------------------------------------------
# Mapping tables (extend these to support more extractor vocabulary)
# --------------------------------------------------------------------------------------------------
BUILD_ORDER = ["library", "module", "package", "file", "class", "interface", "enum",
               "field", "variable", "method", "constructor", "function"]   # types before the members that use them
TYPE_KINDS = {"class", "interface", "enum"}
PRIMITIVES = {"boolean": "BooleanType", "byte": "IntegerType", "short": "IntegerType", "int": "IntegerType",
              "long": "IntegerType", "char": "CharType", "float": "FloatType", "double": "FloatType",
              "void": "VoidType"}
BUILTIN_CLASSES = {"java.lang.String": "StringType"}      # external classes the language itself provides
FLAG_PROPS = {"static": "isStatic", "final": "isFinal", "abstract": "isAbstract"}
KNOWN_MODIFIERS = {"public", "protected", "private", "static", "final", "abstract", "virtual"}
RELATION_CLASSES = {"extends": "Extends", "implements": "Implements", "imports": "Imports",
                    "overrides": "ImplementationOf"}
STORAGE_KINDS = {"global", "local", "external", "register"}
KNOWN_TOP_LEVEL = {"schema_version", "extractor", "repository", "libraries", "symbols", "external_symbols",
                   "relations", "calls", "analysis", "summary"}


def local(iri) -> str:
    s = str(iri)
    return s.rsplit("#", 1)[1] if "#" in s else s.rstrip("/").rsplit("/", 1)[-1]


def norm(text) -> str:
    """Label matching rule of the overlay: ignore case, spaces, hyphens (underscores too)."""
    return re.sub(r"[\s_\-]+", "", str(text)).lower()


def digest(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:12]


def short_name(iri) -> str | None:
    """IRI -> the name n10s gives it under handleVocabUris=SHORTEN (code__ClassUnit)."""
    s = str(iri)
    for prefix, ns in NS_PREFIXES.items():
        if s.startswith(str(ns)):
            return f"{prefix}__{s[len(str(ns)):]}"
    return None


# ==================================================================================================
# Report
# ==================================================================================================
class Report:
    """Collects everything that was wrong, skipped or rejected so nothing disappears silently."""

    def __init__(self):
        self.issues: list[dict] = []
        self.unmapped: Counter = Counter()        # present in the JSON, but the ontology has no place for it
        self.rejected: list[dict] = []            # inferences (styles / roles / connectors) that were not written
        self.accepted: dict[str, list] = defaultdict(list)

    def _add(self, level, code, msg):
        self.issues.append({"level": level, "code": code, "message": msg})
        log.log({"error": logging.ERROR, "warning": logging.WARNING}.get(level, logging.INFO), "[%s] %s", code, msg)

    def error(self, code, msg):
        self._add("error", code, msg)

    def warn(self, code, msg):
        self._add("warning", code, msg)

    def reject(self, kind, item, reason, confidence=None):
        self.rejected.append({"kind": kind, "item": item, "confidence": confidence, "reason": reason})

    def count(self, level):
        return sum(1 for i in self.issues if i["level"] == level)

    def as_dict(self):
        return {"issues": self.issues, "unmapped": dict(self.unmapped), "rejected": self.rejected,
                "accepted": {k: v for k, v in self.accepted.items()}}


# ==================================================================================================
# Ontology (read from the TTL files, nothing hard-coded)
# ==================================================================================================
class PropInfo:
    __slots__ = ("kind", "domain", "range", "functional")

    def __init__(self, kind, domain, range_, functional):
        self.kind, self.domain, self.range, self.functional = kind, domain, range_, functional


class Ontology:
    def __init__(self, paths):
        self.g = g = Graph()
        for p in paths:
            g.parse(str(p), format="turtle")
        self.classes = {s for s in g.subjects(RDF.type, OWL.Class) if isinstance(s, URIRef)}
        self._parents = defaultdict(set)
        for c, _, p in g.triples((None, RDFS.subClassOf, None)):
            if isinstance(c, URIRef) and isinstance(p, URIRef):
                self._parents[c].add(p)
        self._ancestors: dict = {}

        functional = set(g.subjects(RDF.type, OWL.FunctionalProperty))
        self.props: dict[URIRef, PropInfo] = {}
        for kind, owl_type in (("object", OWL.ObjectProperty), ("datatype", OWL.DatatypeProperty)):
            for p in g.subjects(RDF.type, owl_type):
                dom, rng = set(), set()
                for d in g.objects(p, RDFS.domain):
                    dom |= self._expand(d)
                for r in g.objects(p, RDFS.range):
                    rng |= self._expand(r)
                self.props[p] = PropInfo(kind, dom, rng, p in functional)

        # class-level restrictions: (property, "all", class) and (property, "card", n)
        self.restrictions = defaultdict(list)
        for c in self.classes:
            for b in g.objects(c, RDFS.subClassOf):
                if isinstance(b, BNode) and (b, RDF.type, OWL.Restriction) in g:
                    prop = g.value(b, OWL.onProperty)
                    avf, card = g.value(b, OWL.allValuesFrom), g.value(b, OWL.cardinality)
                    if prop is not None and avf is not None:
                        self.restrictions[c].append((prop, "all", avf))
                    if prop is not None and card is not None:
                        self.restrictions[c].append((prop, "card", int(str(card))))

        # sibling-disjointness axioms: groups of classes of which a node may belong to at most one
        self.disjoint: list[set] = []
        for a, _, b in g.triples((None, OWL.disjointWith, None)):
            if isinstance(a, URIRef) and isinstance(b, URIRef):
                self.disjoint.append({a, b})
        for grp in g.subjects(RDF.type, OWL.AllDisjointClasses):
            members = g.value(grp, OWL.members)
            if members is not None:
                self.disjoint.append({m for m in Collection(g, members) if isinstance(m, URIRef)})

        # named individuals (enumeration values, architectural styles and roles)
        self.individuals: dict[URIRef, dict] = {}
        for s in g.subjects(RDF.type, OWL.NamedIndividual):
            types = {t for t in g.objects(s, RDF.type) if t != OWL.NamedIndividual and isinstance(t, URIRef)}
            labels = [str(x) for x in g.objects(s, RDFS.label)]
            comment = g.value(s, RDFS.comment)
            style = g.value(s, ARCH["inStyle"])
            keys = {norm(x) for x in labels} | {norm(local(s).split("_", 1)[-1])}
            self.individuals[s] = {"types": types, "label": labels[0] if labels else local(s), "keys": keys,
                                   "comment": str(comment) if comment is not None else None, "in_style": style}

    def _expand(self, node):
        if isinstance(node, URIRef):
            return {node}
        union = self.g.value(node, OWL.unionOf)
        return {x for x in Collection(self.g, union) if isinstance(x, URIRef)} if union is not None else set()

    def ancestors(self, cls) -> set:
        """cls plus all of its named superclasses."""
        if cls not in self._ancestors:
            seen, todo = set(), [cls]
            while todo:
                c = todo.pop()
                if c not in seen:
                    seen.add(c)
                    todo.extend(self._parents.get(c, ()))
            self._ancestors[cls] = seen
        return self._ancestors[cls]

    def allows(self, prop, cls) -> bool:
        """Is `cls` (or a superclass) inside the declared domain of `prop`?"""
        info = self.props.get(prop)
        return bool(info and info.domain and info.domain & self.ancestors(cls))

    def find_individual(self, text, of_class):
        key = norm(text)
        for iri, ind in self.individuals.items():
            if key in ind["keys"] and any(of_class in self.ancestors(t) for t in ind["types"]):
                return iri
        return None

    def label(self, iri) -> str:
        ind = self.individuals.get(iri)
        return ind["label"] if ind else local(iri)


# ==================================================================================================
# JSON -> RDF
# ==================================================================================================
class Converter:
    def __init__(self, data, onto: Ontology, report: Report, *, base_iri, min_confidence=0.6,
                 provenance=True, allow_foreign_roles=False, materialize_types=False):
        self.data, self.onto, self.report = data, onto, report
        self.min_conf, self.provenance = min_confidence, provenance
        self.allow_foreign_roles, self.materialize = allow_foreign_roles, materialize_types
        self.g = Graph()

        repo = data["repository"]
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo["name"]).strip("-").lower()
        self.base = base_iri.rstrip("/") + "/" + slug + "/"
        self.repo_iri = URIRef(self.base + "_repository")
        self.model_iri = URIRef(self.base + "_codemodel")
        self.lang_iri = URIRef(self.base + "_language")
        self._lang_made = False

        self.symbols: dict[str, dict] = {}
        self.def_iri: dict[str, URIRef] = {}      # symbol id -> the element itself
        self.outer_iri: dict[str, URIRef] = {}    # symbol id -> what its parent's codeElement points to
        self.kdm_cls: dict[URIRef, URIRef] = {}   # node -> ontology class (for domain checks while building)
        self.tvars: dict[str, URIRef] = {}
        self.tvar_names: dict[str, str] = {}
        self.derived: dict = {}                   # interned primitives / arrays / instantiations
        self.extra_children = defaultdict(list)
        self.primary_language = self._primary_language(repo)

    # ------------------------------------------------------------------ small helpers
    @staticmethod
    def _primary_language(repo):
        langs = [x for x in repo.get("languages", []) if x.get("type") == "programming"]
        if langs:
            return max(langs, key=lambda x: x.get("lines", 0))["name"]
        return repo.get("primary_language")

    def iri(self, ext_id: str) -> URIRef:
        kind, sep, rest = str(ext_id).partition(":")
        if not sep:
            kind, rest = "x", str(ext_id)
        return URIRef(self.base + quote(f"{kind}/{rest}", safe="/.-_~(),"))

    def add(self, s, p, o):
        if o is None:
            return
        self.g.add((s, p, o if isinstance(o, (URIRef, Literal)) else Literal(o)))

    def new(self, iri, cls, name=None):
        self.g.add((iri, RDF.type, cls))
        self.kdm_cls[iri] = cls
        if name is not None:
            self.add(iri, CORE["name"], str(name))
        return iri

    def prov(self, iri, s):
        if not self.provenance:
            return
        loc = s.get("location") or {}
        self.add(iri, SRC["qualifiedName"], s.get("qualified_name"))
        self.add(iri, SRC["file"], loc.get("path") or s.get("path"))
        for key, prop in (("start_line", "startLine"), ("end_line", "endLine")):
            if loc.get(key) is not None:
                self.add(iri, SRC[prop], int(loc[key]))

    def relationship(self, cls, frm, to):
        """KDM relationships are reified: a node of class `cls` with core:from / core:to."""
        r = URIRef(self.base + f"_rel/{local(cls)}/{digest(frm, to)}")
        self.new(r, cls)
        self.add(r, CORE["from"], frm)
        self.add(r, CORE["to"], to)
        self.add(frm, CODE["codeRelation"], r)
        return r

    def export_kind(self, visibility):
        v = visibility if visibility in ("public", "private", "protected") else "unknown"   # package-private -> unknown
        return CODE["ExportKind_" + v]

    def flags(self, iri, cls, mods):
        """isStatic / isFinal / isAbstract wherever the ontology's domain allows them."""
        for mod, prop in FLAG_PROPS.items():
            if self.onto.allows(CODE[prop], cls):
                self.add(iri, CODE[prop], mod in mods)
            elif mod in mods and not (mod == "abstract" and cls == CODE["InterfaceUnit"]):   # implied for interfaces
                self.report.unmapped[f"modifier '{mod}' on {local(cls)}"] += 1
        if "virtual" in mods and self.onto.allows(CODE["isVirtual"], cls):
            self.add(iri, CODE["isVirtual"], True)
        for m in set(mods) - KNOWN_MODIFIERS:
            self.report.unmapped[f"modifier '{m}'"] += 1

    def comments(self, iri, s):
        for k, c in enumerate(s.get("comments") or []):
            if not c.get("text"):
                continue
            ci = URIRef(f"{iri}/comment/{k}")
            self.new(ci, CODE["CommentUnit"])
            self.add(ci, CODE["text"], c["text"])
            if self.provenance:
                self.add(ci, SRC["commentKind"], c.get("kind"))
                if c.get("line"):
                    self.add(ci, SRC["startLine"], int(c["line"]))
            self.add(iri, CODE["comment"], ci)

    def register(self, sid, iri, outer=None):
        self.def_iri[sid] = iri
        self.outer_iri[sid] = outer or iri

    # ------------------------------------------------------------------ top level
    def convert(self) -> Graph:
        self.index_symbols()
        self.repository_and_model()
        self.build_nodes()
        self.contain()
        self.relations()
        self.report.unmapped["call edges (no Action-package vocabulary supplied)"] += len(self.data.get("calls") or [])
        self.architecture()
        self.reference_data()
        if self.materialize:
            for s, _, t in list(self.g.triples((None, RDF.type, None))):
                for a in self.onto.ancestors(t) - {t}:
                    self.g.add((s, RDF.type, a))
        self.check_summary()
        unused = set(self.data) - KNOWN_TOP_LEVEL
        if unused:
            log.info("Ignored top-level sections: %s", ", ".join(sorted(unused)))
        return self.g

    def index_symbols(self):
        entries = [dict(x, kind="library", external=True) for x in self.data.get("libraries", [])]
        entries += [dict(x, external=x.get("external", False)) for x in self.data.get("symbols", [])]
        entries += [dict(x, external=True) for x in self.data.get("external_symbols", [])]
        for s in entries:
            sid = s.get("id")
            if not sid or not s.get("kind") or not s.get("name"):
                self.report.error("bad-symbol", f"symbol without id/kind/name skipped: {str(s)[:100]}")
            elif sid in self.symbols:
                self.report.error("duplicate-id", f"duplicate symbol id {sid} ignored")
            else:
                self.symbols[sid] = s
                for tp in s.get("type_parameters") or []:
                    self.tvar_names[tp["id"]] = tp["name"]

    def repository_and_model(self):
        repo, ext = self.data["repository"], self.data.get("extractor") or {}
        self.new(self.repo_iri, ARCH["Repository"])
        self.add(self.repo_iri, RDFS.label, repo["name"])
        self.add(self.repo_iri, ARCH["url"], repo.get("url"))
        self.add(self.repo_iri, ARCH["primaryLanguage"], self.primary_language)
        self.add(self.repo_iri, ARCH["hasCodeModel"], self.model_iri)
        if self.provenance:
            vcs = repo.get("vcs") or {}
            self.add(self.repo_iri, SRC["commit"], vcs.get("commit"))
            self.add(self.repo_iri, SRC["branch"], vcs.get("branch"))
            if ext.get("name"):
                self.add(self.repo_iri, SRC["extractedBy"], f"{ext['name']} {ext.get('version', '')}".strip())
            if ext.get("extracted_at"):
                self.add(self.repo_iri, SRC["extractedAt"], Literal(ext["extracted_at"], datatype=XSD.dateTime))
        self.new(self.model_iri, CODE["CodeModel"], repo["name"])

    # ------------------------------------------------------------------ nodes
    def build_nodes(self):
        handlers = {"library": self._assembly, "module": self._assembly, "package": self._package,
                    "file": self._file, "class": self._type, "interface": self._type, "enum": self._type,
                    "field": self._data_member, "variable": self._data_member,
                    "method": self._callable, "constructor": self._callable, "function": self._callable}
        rank = {k: i for i, k in enumerate(BUILD_ORDER)}
        for sid, s in sorted(self.symbols.items(), key=lambda kv: rank.get(kv[1]["kind"], 99)):
            handler = handlers.get(s["kind"])
            if handler is None:
                self.report.unmapped[f"symbol kind '{s['kind']}'"] += 1
            else:
                for _ in s.get("annotations") or []:
                    self.report.unmapped["annotations (no ontology property)"] += 1
                handler(sid, s)

    def _assembly(self, sid, s):
        i = self.new(self.iri(sid), CODE["CodeAssembly"], s["name"])
        self.prov(i, s)
        self.register(sid, i)

    def _package(self, sid, s):
        i = self.new(self.iri(sid), CODE["Package"], s["name"])
        self.prov(i, s)
        self.register(sid, i)

    def _file(self, sid, s):
        i = self.new(self.iri(sid), CODE["CompilationUnit"], s["name"])
        self.prov(i, s)
        self.register(sid, i)

    def _type(self, sid, s):
        qn = s.get("qualified_name")
        if s.get("external") and qn in BUILTIN_CLASSES:
            b = self.builtin(BUILTIN_CLASSES[qn], s["name"])
            self.register(sid, b)
            return
        cls = {"class": CODE["ClassUnit"], "interface": CODE["InterfaceUnit"], "enum": CODE["EnumeratedType"]}[s["kind"]]
        i = self.new(self.iri(sid), cls, s["name"])
        self.prov(i, s)
        mods = set(s.get("modifiers") or [])
        if cls == CODE["ClassUnit"]:
            if s.get("visibility"):
                self.add(i, CODE["exportKind"], self.export_kind(s["visibility"]))
        elif s.get("visibility"):
            self.report.unmapped[f"visibility on {local(cls)}"] += 1
        self.flags(i, cls, mods)
        self.comments(i, s)
        for c in s.get("constants") or []:                                 # enum literals
            v = URIRef(f"{i}/value/{quote(c['name'], safe='')}")
            self.new(v, CODE["Value"], c["name"])
            self.add(v, CODE["type"], i)
            self.add(i, CODE["value"], v)

        outer = i
        if s.get("type_parameters"):                                       # generic -> template wrapper
            outer = URIRef(f"{i}/template")
            self.new(outer, CODE["TemplateUnit"], s["name"])
            self.prov(outer, s)
            self.add(outer, CODE["codeElement"], i)
            for tp in s["type_parameters"]:
                t = self.new(self.iri(tp["id"]), CODE["TemplateParameter"], tp["name"])
                self.tvars[tp["id"]] = t
                self.add(outer, CODE["codeElement"], t)
                self.relationship(CODE["ParameterTo"], t, outer)
        self.register(sid, i, outer)

    def _data_member(self, sid, s):
        is_field = s["kind"] == "field"
        cls = CODE["MemberUnit"] if is_field else CODE["StorableUnit"]
        i = self.new(self.iri(sid), cls, s["name"])
        self.prov(i, s)
        if is_field:
            if s.get("visibility"):
                self.add(i, CODE["export"], self.export_kind(s["visibility"]))
        else:
            st = s.get("storage")
            self.add(i, CODE["storableKind"], CODE["StorableKind_" + (st if st in STORAGE_KINDS else "unknown")])
        self.flags(i, cls, set(s.get("modifiers") or []))
        dt = self.resolve_type(s.get("type"), sid)
        self.add(i, CODE["type"], dt)
        if s.get("constant_value") is not None:
            v = self.new(URIRef(f"{i}/value"), CODE["Value"], s["constant_value"])
            self.add(v, CODE["type"], dt)
            self.relationship(CODE["HasValue"], i, v)
            self.extra_children[sid].append(v)       # a DataElement may only own datatypes, so the owner's parent holds it
        self.comments(i, s)
        self.register(sid, i)

    def _callable(self, sid, s):
        is_ctor, is_func = s["kind"] == "constructor", s["kind"] == "function"
        cls = CODE["CallableUnit"] if is_func else CODE["MethodUnit"]
        i = self.new(self.iri(sid), cls, s["name"])
        self.prov(i, s)
        mods = set(s.get("modifiers") or [])
        if is_func:
            ck = "external" if s.get("external") else "regular"
            self.add(i, CODE["callableKind"], CODE["CallableKind_" + ck])
        else:
            self.add(i, CODE["methodKind"], CODE["MethodKind_" + ("constructor" if is_ctor else "method")])
            if s.get("visibility"):
                self.add(i, CODE["export"], self.export_kind(s["visibility"]))
        self.flags(i, cls, mods)

        params = s.get("parameters") or []
        sig = URIRef(f"{i}/signature")
        self.new(sig, CODE["Signature"], f"{s['name']}({', '.join(self.display(p.get('type')) for p in params)})")
        if not is_ctor:
            self._parameter(sig, "return", "return", "return", s.get("returns"), sid)
        for pos, p in enumerate(params):
            kind = "variadic" if p.get("variadic") else "byValue"
            pi = self._parameter(sig, f"p{pos}", p.get("name") or f"arg{pos}", kind, p.get("type"), sid, pos)
            self.add(pi, CODE["isFinal"], "final" in (p.get("modifiers") or []))
        for k, t in enumerate(s.get("throws") or []):
            self._parameter(sig, f"throws{k}", self.display(t), "throws", t, sid)
        self.add(i, CODE["codeElement"], sig)
        self.add(i, CODE["type"], sig)
        self.comments(i, s)
        self.register(sid, i)

    def _parameter(self, sig, key, name, kind, tref, owner, pos=None):
        p = self.new(URIRef(f"{sig}/{key}"), CODE["ParameterUnit"], name)
        self.add(p, CODE["parameterKind"], CODE["ParameterKind_" + kind])
        if pos is not None:
            self.add(p, CODE["pos"], pos)
        self.add(p, CODE["type"], self.resolve_type(tref, owner))
        self.add(sig, CODE["parameterUnit"], p)
        return p

    # ------------------------------------------------------------------ types
    def display(self, t) -> str:
        if not t:
            return "?"
        k = t.get("kind")
        if k == "primitive":
            return t.get("name", "?")
        if k == "array":
            return self.display(t.get("element")) + "[]"
        if k == "type_variable":
            return t.get("name") or self.tvar_names.get(t.get("ref"), "?")
        if k == "ref":
            sym = self.symbols.get(t.get("ref"))
            base = sym["name"] if sym else t.get("name", "?")
            args = t.get("args") or []
            return base + (f"<{', '.join(self.display(a) for a in args)}>" if args else "")
        return "?"

    def ensure_language(self):
        if not self._lang_made:
            self._lang_made = True
            self.new(self.lang_iri, CODE["LanguageUnit"], f"{self.primary_language or 'language'} built-in and derived types")
            self.add(self.model_iri, CODE["codeElement"], self.lang_iri)

    def builtin(self, cls_local, name):
        key = ("builtin", cls_local, name)
        if key not in self.derived:
            self.ensure_language()
            i = self.new(URIRef(f"{self.lang_iri}/builtin/{quote(name, safe='')}"), CODE[cls_local], name)
            self.add(self.lang_iri, CODE["codeElement"], i)
            self.derived[key] = i
        return self.derived[key]

    def resolve_type(self, t, owner):
        """Type reference -> IRI of a code:Datatype node (creating array / instantiation nodes on demand)."""
        if not t:
            return None
        k = t.get("kind")
        if k == "primitive":
            name = t.get("name", "")
            if name not in PRIMITIVES:
                self.report.warn("unknown-primitive", f"{owner}: primitive '{name}' mapped to generic code:Datatype")
            return self.builtin(PRIMITIVES.get(name, "Datatype"), name)
        if k == "array":
            elem = self.resolve_type(t.get("element"), owner)
            return self.array_of(elem, t) if elem else None
        if k == "type_variable":
            iri = self.tvars.get(t.get("ref"))
            if iri is None:
                self.report.warn("unresolved-type", f"{owner}: unknown type variable {t.get('ref')}")
            return iri
        if k == "ref":
            ref = t.get("ref")
            sym = self.symbols.get(ref)
            if sym is None or ref not in self.def_iri or sym["kind"] not in TYPE_KINDS:
                self.report.warn("unresolved-type", f"{owner}: type reference {ref} is not a known type")
                return None
            args = t.get("args") or []
            return self.instantiate(ref, t, owner) if args else self.def_iri[ref]
        self.report.warn("unresolved-type", f"{owner}: unrecognised type shape {str(t)[:60]}")
        return None

    def array_of(self, elem, t):
        key = ("array", elem)
        if key not in self.derived:
            self.ensure_language()
            a = self.new(URIRef(f"{self.lang_iri}/array/{digest(elem)}"), CODE["ArrayType"], self.display(t))
            item = self.new(URIRef(f"{a}/item"), CODE["ItemUnit"], "element")
            self.add(item, CODE["type"], elem)
            self.add(a, CODE["itemUnit"], item)
            idx = self.new(URIRef(f"{a}/index"), CODE["IndexUnit"], "index")
            self.add(idx, CODE["type"], self.builtin("IntegerType", "int"))
            self.add(a, CODE["indexUnit"], idx)
            self.add(self.lang_iri, CODE["codeElement"], a)
            self.derived[key] = a
        return self.derived[key]

    def instantiate(self, ref, t, owner):
        sym = self.symbols[ref]
        if not sym.get("type_parameters"):
            self.report.warn("type-args", f"{owner}: type arguments on non-generic {sym['name']} dropped")
            return self.def_iri[ref]
        args = [self.resolve_type(a, owner) for a in t["args"]]
        if None in args:
            self.report.warn("type-args", f"{owner}: unresolved type argument in {self.display(t)}; raw type used")
            return self.def_iri[ref]
        key = ("instance", ref, tuple(args))
        if key not in self.derived:
            self.ensure_language()
            cls = CODE["InterfaceUnit"] if sym["kind"] == "interface" else CODE["ClassUnit"]
            n = self.new(URIRef(f"{self.lang_iri}/instance/{digest(ref, *args)}"), cls, self.display(t))
            self.relationship(CODE["InstanceOf"], n, self.outer_iri[ref])
            for a in args:
                self.relationship(CODE["ParameterTo"], a, n)
            self.add(self.lang_iri, CODE["codeElement"], n)
            self.derived[key] = n
        return self.derived[key]

    # ------------------------------------------------------------------ containment and relations
    def contain(self):
        for sid, s in self.symbols.items():
            outer = self.outer_iri.get(sid)
            if outer is None or outer in self.derived.values() and s.get("external") and s.get("qualified_name") in BUILTIN_CLASSES:
                continue                                                    # skipped, or a built-in held by the language unit
            pid = s.get("parent")
            container = self.model_iri if pid is None else self.def_iri.get(pid)
            if container is None:
                self.report.error("dangling-parent", f"{sid}: parent {pid} does not exist; element left unattached")
                continue
            if not self.onto.allows(CODE["codeElement"], self.kdm_cls[container]):
                self.report.unmapped[f"{s['kind']} inside {local(self.kdm_cls[container])} (cannot own code elements)"] += 1
                continue
            self.add(container, CODE["codeElement"], outer)
            for extra in self.extra_children.get(sid, ()):
                self.add(container, CODE["codeElement"], extra)

    def is_abstract_decl(self, sid) -> bool:
        s = self.symbols.get(sid) or {}
        parent = self.symbols.get(s.get("parent")) or {}
        mods = set(s.get("modifiers") or [])
        return "abstract" in mods or (parent.get("kind") == "interface" and not mods & {"default", "static"})

    def relations(self):
        for r in self.data.get("relations", []):
            t, rid = r.get("type"), r.get("id", "?")
            if t not in RELATION_CLASSES:
                self.report.unmapped[f"relation '{t}' (no matching relationship class)"] += 1
                continue
            src, dst = self.def_iri.get(r.get("source")), self.def_iri.get(r.get("target"))
            if src is None or dst is None:
                self.report.error("dangling-relation", f"{rid}: {r.get('source')} -> {r.get('target')} has an unknown end")
                continue
            if r.get("type_args"):
                dst = self.resolve_type({"kind": "ref", "ref": r["target"], "args": r["type_args"]}, rid) or dst
            if t == "overrides" and not self.is_abstract_decl(r["target"]):
                self.report.unmapped["override of a concrete method (ImplementationOf needs a declaration)"] += 1
                continue
            self.relationship(CODE[RELATION_CLASSES[t]], src, dst)

    # ------------------------------------------------------------------ architecture overlay
    def architecture(self):
        a = self.data.get("analysis") or {}
        styles = {}
        for p in a.get("detected_patterns", []):
            name, conf = p.get("name", ""), float(p.get("confidence", 1.0))
            style = self.onto.find_individual(name, ARCH["ArchitecturalStyle"])
            for e in p.get("evidence", []):
                if e not in self.symbols:
                    self.report.warn("evidence", f"pattern '{name}': evidence {e} is not a known symbol")
            if style is None:
                self.report.reject("style", name, "no architectural style with that name in the vocabulary", conf)
            elif conf < self.min_conf:
                self.report.reject("style", name, f"confidence below threshold {self.min_conf}", conf)
            else:
                styles[style] = p.get("summary")
                self.add(self.repo_iri, ARCH["implementsStyle"], style)
                self.report.accepted["style"].append(self.onto.label(style))
        parts = [(self.onto.label(s), txt) for s, txt in styles.items() if txt]
        if parts:
            self.add(self.repo_iri, ARCH["styleRationale"], parts[0][1] if len(parts) == 1
                     else "; ".join(f"{lbl}: {txt}" for lbl, txt in parts))

        for t in a.get("element_tags", []):
            tag, conf, eid = t.get("tag", ""), float(t.get("confidence", 1.0)), t.get("element")
            item = f"{tag} -> {eid}"
            elem, role = self.def_iri.get(eid), self.onto.find_individual(tag, ARCH["ArchitecturalRole"])
            if elem is None:
                self.report.reject("role", item, "element is not a known code element", conf)
            elif role is None:
                self.report.reject("role", item, f"no architectural role named '{tag}' in the vocabulary", conf)
            elif conf < self.min_conf:
                self.report.reject("role", item, f"confidence below threshold {self.min_conf}", conf)
            else:
                role_style = self.onto.individuals[role]["in_style"]
                if role_style not in styles and not self.allow_foreign_roles:
                    self.report.reject("role", item, f"role belongs to style '{self.onto.label(role_style)}', "
                                       "which the repository was not accepted as implementing", conf)
                    continue
                self.add(elem, ARCH["hasRole"], role)
                self.report.accepted["role"].append(f"{self.symbols[eid]['name']} : {self.onto.label(role)}")

        for it in a.get("interactions", []):
            conf, iid = float(it.get("confidence", 1.0)), it.get("id", "?")
            src, dst = self.def_iri.get(it.get("source")), self.def_iri.get(it.get("target"))
            if src is None or dst is None:
                bad = it["source"] if src is None else it["target"]
                self.report.reject("connector", iid, f"endpoint {bad} is not a code element", conf)
            elif conf < self.min_conf:
                self.report.reject("connector", iid, f"confidence below threshold {self.min_conf}", conf)
            else:
                c = self.new(URIRef(self.base + "_connector/" + quote(iid, safe="")), ARCH["Connector"])
                self.add(c, RDFS.label, f"{self.symbols[it['source']]['name']} -> {self.symbols[it['target']]['name']}")
                self.add(c, ARCH["connectorKind"], it.get("category"))
                self.add(c, ARCH["protocol"], it.get("mechanism"))
                self.add(c, ARCH["connectorSource"], src)
                self.add(c, ARCH["connectorTarget"], dst)
                self.add(self.repo_iri, ARCH["hasConnector"], c)
                self.report.accepted["connector"].append(iid)

    def reference_data(self):
        """Emit the ontology's named individuals (enumeration values, styles, roles) as nodes, so relationships
        such as code:export -> ExportKind_public land on a labelled node instead of a bare URI."""
        for iri, ind in self.onto.individuals.items():
            for t in ind["types"]:
                self.g.add((iri, RDF.type, t))
            self.add(iri, RDFS.label, Literal(ind["label"]))
            if ind["comment"]:
                self.add(iri, RDFS.comment, Literal(ind["comment"]))
            if ind["in_style"] is not None:
                self.add(iri, ARCH["inStyle"], ind["in_style"])

    def check_summary(self):
        """The extractor states how many things it found; make sure the loader saw the same number."""
        want = self.data.get("summary") or {}
        have = {"symbols": len(self.data.get("symbols", [])), "external_symbols": len(self.data.get("external_symbols", [])),
                "relations": len(self.data.get("relations", [])), "calls": len(self.data.get("calls", []))}
        for k, v in want.items():
            if k in have and have[k] != v:
                self.report.warn("summary-mismatch", f"extractor reported {v} {k} but the file contains {have[k]}")


# ==================================================================================================
# Ontology conformance of the generated RDF
# ==================================================================================================
def check_conformance(onto: Ontology, g: Graph, report: Report) -> int:
    """Reject anything the ontology would not allow. Returns the number of violations."""
    types = defaultdict(set)
    for s, _, o in g.triples((None, RDF.type, None)):
        types[s].add(o)

    def isa(node, cls):
        return any(cls in onto.ancestors(t) for t in types.get(node, ()))

    seen, counts = set(), Counter()

    def violation(code, s, p, msg):
        if (code, s, p) not in seen:
            seen.add((code, s, p))
            report.error(code, f"{local(s)}: {msg}")

    free = {RDF.type, RDFS.label, RDFS.comment}
    for s, p, o in g:
        if p == RDF.type:
            if o not in onto.classes:
                violation("unknown-class", s, p, f"typed with {local(o)}, which the ontology does not declare")
            continue
        if p in free or str(p).startswith(str(SRC)):
            continue
        info = onto.props.get(p)
        if info is None:
            violation("undeclared-property", s, p, f"property {local(p)} is not declared in the ontology")
            continue
        counts[(s, p)] += 1
        if info.domain and not any(isa(s, d) for d in info.domain):
            violation("domain", s, p, f"{local(p)} used on a node whose type is outside its domain "
                      f"({', '.join(sorted(local(t) for t in types.get(s, ())))})")
        if info.kind == "object":
            if not isinstance(o, URIRef) or (info.range and not any(isa(o, r) for r in info.range)):
                violation("range", s, p, f"{local(p)} -> {local(o)} is outside the declared range")
        elif not isinstance(o, Literal) or (info.range and (o.datatype or XSD.string) not in info.range):
            violation("datatype", s, p, f"{local(p)} has a value of the wrong datatype")
    for (s, p), n in counts.items():
        if n > 1 and onto.props[p].functional:
            violation("functional", s, p, f"{local(p)} is functional but has {n} values")

    for s, ts in types.items():                      # a node may not fall into two sibling-disjoint classes
        reach = set().union(*(onto.ancestors(t) for t in ts))
        for grp in onto.disjoint:
            hit = grp & reach
            if len(hit) > 1:
                violation("disjoint", s, RDF.type, "belongs to disjoint classes " + ", ".join(sorted(local(h) for h in hit)))

    for s, ts in types.items():
        for t in ts:
            for c in onto.ancestors(t):
                for prop, kind, val in onto.restrictions.get(c, ()):
                    objs = list(g.objects(s, prop))
                    if kind == "all":
                        for o in objs:
                            if not isa(o, val):
                                violation("restriction", s, prop, f"{local(prop)} on {local(c)} must point to "
                                          f"{local(val)}, found {local(o)}")
                    elif len(objs) != val:
                        violation("cardinality", s, prop, f"{local(c)} needs exactly {val} {local(prop)}, found {len(objs)}")
    return sum(1 for i in report.issues if i["level"] == "error" and i["code"] in
               {"unknown-class", "undeclared-property", "domain", "range", "datatype", "functional", "restriction",
                "cardinality", "disjoint"})


def to_ntriples(g: Graph) -> list[str]:
    out = g.serialize(format="nt")
    if isinstance(out, bytes):
        out = out.decode("utf-8")
    return sorted(line for line in out.splitlines() if line.strip())


# ==================================================================================================
# Neo4j / n10s
# ==================================================================================================
class Neo4jLoader:
    def __init__(self, uri, user, password, database=None):
        try:
            from neo4j import GraphDatabase
        except ImportError:
            raise SystemExit("The 'neo4j' driver is required for loading:  pip install neo4j")
        self.driver = GraphDatabase.driver(uri, auth=(user, password))
        self.database = database

    def run(self, query, params=None):
        with self.driver.session(database=self.database) as session:
            return [r.data() for r in session.run(query, params or {})]

    def close(self):
        self.driver.close()

    def prepare(self, wipe):
        if wipe:
            log.info("Wiping database")
            # data first, then the config: n10s only lets a config be (re)created on an empty graph
            try:                                                         # Neo4j >= 5.23 scope-clause syntax
                self.run("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS")
            except Exception:                                            # older 5.x
                self.run("MATCH (n) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS")
            try:
                self.run("CALL n10s.graphconfig.drop()")
            except Exception as e:                                       # config node was already deleted above
                log.debug("graphconfig.drop: %s", e)
        self.run("CREATE CONSTRAINT n10s_unique_uri IF NOT EXISTS FOR (r:Resource) REQUIRE r.uri IS UNIQUE")
        try:
            cfg = {r["param"]: r["value"] for r in self.run("CALL n10s.graphconfig.show()")}
        except Exception:
            cfg = {}
        if not cfg:
            try:
                self.run("CALL n10s.graphconfig.init($cfg)", {"cfg": GRAPH_CONFIG})
            except Exception as e:
                raise RuntimeError(f"n10s.graphconfig.init failed ({e}). If the database already holds other data, "
                                   "re-run with --wipe.") from e
            log.info("n10s graph config initialised: %s", GRAPH_CONFIG)
        elif cfg.get("handleVocabUris") != "SHORTEN":
            raise RuntimeError(f"Existing n10s graph config has handleVocabUris={cfg.get('handleVocabUris')}; "
                               "this loader needs SHORTEN. Re-run with --wipe to recreate it.")
        try:
            known = {r.get("namespace") for r in self.run("CALL n10s.nsprefixes.list()")}
        except Exception:
            known = set()
        for prefix, ns in NS_PREFIXES.items():
            if str(ns) not in known:
                try:
                    self.run("CALL n10s.nsprefixes.add($p, $ns)", {"p": prefix, "ns": str(ns)})
                except Exception as e:
                    log.warning("could not register prefix %s: %s", prefix, e)

    def import_ontology(self, paths):
        for p in paths:
            try:
                self.run("CALL n10s.onto.import.inline($rdf, 'Turtle')", {"rdf": Path(p).read_text(encoding="utf-8")})
                log.info("Ontology imported into the graph (Class/SCO nodes): %s", Path(p).name)
            except Exception as e:
                log.warning("n10s.onto.import failed for %s (instance data is unaffected): %s", Path(p).name, e)

    def import_rdf(self, lines, chunk=20000):
        parsed = loaded = 0
        for i in range(0, len(lines), chunk):
            payload = "\n".join(lines[i:i + chunk]) + "\n"
            rows = self.run("CALL n10s.rdf.import.inline($rdf, 'N-Triples')", {"rdf": payload})
            row = rows[0] if rows else {}
            if row.get("terminationStatus") != "OK":
                raise RuntimeError(f"n10s import failed: {row.get('extraInfo') or row}")
            parsed += int(row.get("triplesParsed") or 0)
            loaded += int(row.get("triplesLoaded") or 0)
            log.info("  chunk %d: %d triples loaded", i // chunk + 1, int(row.get("triplesLoaded") or 0))
        return parsed, loaded

    def verify(self, g: Graph, onto: Ontology, report: Report):
        """Round-trip check: labels and relationships in Neo4j must equal what was sent."""
        exp_nodes, exp_rels, rel_labels = Counter(), Counter(), set()
        for s, p, o in g:
            if p == RDF.type:
                name = short_name(o)
                exp_nodes[name] += 1
                if CORE["KDMRelationship"] in onto.ancestors(o):
                    rel_labels.add(name)
            elif isinstance(o, URIRef):
                exp_rels[short_name(p)] += 1
        have_nodes = {r["l"]: r["c"] for r in self.run(
            "MATCH (n:Resource) UNWIND labels(n) AS l WITH l, count(*) AS c RETURN l, c")}
        have_rels = {r["t"]: r["c"] for r in self.run(
            "MATCH (:Resource)-[r]->(:Resource) RETURN type(r) AS t, count(r) AS c")}
        problems = [f"label {k}: sent {v}, found {have_nodes.get(k, 0)}" for k, v in exp_nodes.items()
                    if have_nodes.get(k, 0) != v]
        problems += [f"relationship {k}: sent {v}, found {have_rels.get(k, 0)}" for k, v in exp_rels.items()
                     if have_rels.get(k, 0) != v]
        bad = self.run("MATCH (r) WHERE any(l IN labels(r) WHERE l IN $labels) AND "
                       "(NOT (r)-[:core__from]->() OR NOT (r)-[:core__to]->()) RETURN count(r) AS bad",
                       {"labels": sorted(rel_labels)})
        if bad and bad[0]["bad"]:
            problems.append(f"{bad[0]['bad']} relationship node(s) lack core__from / core__to")
        if problems:
            report.error("verify", "Neo4j content differs from what was sent (check n10s prefixes / graph config):")
            for p in problems[:20]:
                log.error("    %s", p)
        else:
            log.info("Round-trip verified: %d label counts and %d relationship counts match.", len(exp_nodes), len(exp_rels))
        try:
            log.info("n10s prefixes: %s", {r["prefix"]: r["namespace"] for r in self.run("CALL n10s.nsprefixes.list()")})
        except Exception:
            pass


# ==================================================================================================
# CLI
# ==================================================================================================
def default_ontology_paths():
    here = Path(__file__).resolve().parent
    names = ("kdm-code-package.ttl", "kdm-arch-overlay.ttl")
    return [str(here / n if (here / n).exists() else Path(n)) for n in names]


def print_summary(report: Report, g: Graph, violations: int):
    nodes = Counter(local(o) for _, _, o in g.triples((None, RDF.type, None)))
    out = ["", "=" * 70, f"RDF graph: {len(g)} triples, {sum(1 for _ in set(g.subjects()))} resources", "=" * 70]
    out.append("Top classes: " + ", ".join(f"{k} {v}" for k, v in nodes.most_common(12)))
    acc = report.accepted
    out.append("")
    out.append(f"Architecture inferences written: styles={acc.get('style', [])}  roles={len(acc.get('role', []))}  "
               f"connectors={len(acc.get('connector', []))}")
    for r in acc.get("role", []):
        out.append(f"    role      {r}")
    if report.rejected:
        out.append(f"Inferences NOT written ({len(report.rejected)}):")
        for r in report.rejected:
            conf = f" (confidence {r['confidence']})" if r["confidence"] is not None else ""
            out.append(f"    {r['kind']:9} {r['item']}{conf}: {r['reason']}")
    if report.unmapped:
        out.append("Present in the JSON but not representable in the ontology:")
        for k, v in report.unmapped.most_common():
            out.append(f"    {v:4d}  {k}")
    out.append(f"Ontology violations: {violations}   input errors: {report.count('error') - violations}   "
               f"warnings: {report.count('warning')}")
    print("\n".join(out))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Load a repository-extraction JSON into Neo4j via n10s.")
    ap.add_argument("json_file")
    ap.add_argument("--ontology", nargs="+", default=default_ontology_paths(), metavar="TTL",
                    help="ontology files (default: kdm-code-package.ttl kdm-arch-overlay.ttl next to this script)")
    ap.add_argument("--uri", default=os.getenv("NEO4J_URI", "neo4j://localhost:7687"))
    ap.add_argument("--user", default=os.getenv("NEO4J_USER", "neo4j"))
    ap.add_argument("--password", default=os.getenv("NEO4J_PASSWORD"), help="or set NEO4J_PASSWORD")
    ap.add_argument("--database", default=os.getenv("NEO4J_DATABASE"))
    ap.add_argument("--wipe", action="store_true", help="delete everything in the database and re-create the n10s config first")
    ap.add_argument("--dry-run", action="store_true", help="convert and validate only; do not touch Neo4j")
    ap.add_argument("--export-rdf", metavar="FILE", help="also write the RDF (.nt or .ttl)")
    ap.add_argument("--report", metavar="FILE", help="write the full report (issues, rejected inferences) as JSON")
    ap.add_argument("--min-confidence", type=float, default=0.6, help="threshold for extractor inferences (default 0.6)")
    ap.add_argument("--allow-foreign-roles", action="store_true",
                    help="keep roles whose style was not accepted for the repository")
    ap.add_argument("--materialize-types", action="store_true",
                    help="also assert every superclass as rdf:type (plain-Cypher label queries then see inherited types)")
    ap.add_argument("--no-provenance", action="store_true", help="omit src:* provenance (file, lines, commit)")
    ap.add_argument("--skip-ontology-import", action="store_true", help="do not call n10s.onto.import")
    ap.add_argument("--base-iri", default="http://example.org/kdm/instance")
    ap.add_argument("--chunk", type=int, default=20000, help="triples per n10s import call")
    ap.add_argument("--ignore-violations", action="store_true", help="load even if the ontology check fails")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)-7s %(message)s")

    with open(args.json_file, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data.get("repository"), dict) or not data["repository"].get("name"):
        log.error("JSON needs a 'repository' object with a 'name'")
        return 1

    onto = Ontology(args.ontology)
    report = Report()
    g = Converter(data, onto, report, base_iri=args.base_iri, min_confidence=args.min_confidence,
                  provenance=not args.no_provenance, allow_foreign_roles=args.allow_foreign_roles,
                  materialize_types=args.materialize_types).convert()
    violations = check_conformance(onto, g, report)
    print_summary(report, g, violations)

    if args.export_rdf:
        if args.export_rdf.endswith((".ttl", ".turtle")):
            g.serialize(destination=args.export_rdf, format="turtle")
        else:
            Path(args.export_rdf).write_text("\n".join(to_ntriples(g)) + "\n", encoding="utf-8")
        log.info("RDF written to %s", args.export_rdf)

    status = 0
    if violations and not args.ignore_violations:
        log.error("%d ontology violation(s): nothing was loaded (use --ignore-violations to override)", violations)
        status = 1
    elif not args.dry_run:
        if not args.password:
            log.error("No Neo4j password: use --password or NEO4J_PASSWORD (or --dry-run)")
            return 2
        loader = Neo4jLoader(args.uri, args.user, args.password, args.database)
        try:
            loader.prepare(args.wipe)
            if not args.skip_ontology_import:
                loader.import_ontology(args.ontology)
            lines = to_ntriples(g)
            parsed, loaded = loader.import_rdf(lines, args.chunk)
            log.info("Imported %d triples (%d parsed by n10s)", loaded, parsed)
            loader.verify(g, onto, report)
        except Exception as e:
            log.error("Neo4j load failed: %s", e)
            status = 2
        finally:
            loader.close()

    if args.report:
        Path(args.report).write_text(json.dumps(report.as_dict(), indent=2), encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main())
