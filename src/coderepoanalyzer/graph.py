"""The code graph: one schema for every language.

Node kinds : file, class, interface, enum, record, annotation, function, method, constructor,
             field, variable, external
Edge kinds : contains    container -> member
             imports     file -> file / symbol / external
             calls       callable (or file-level code) -> callable / class / external
             uses        symbol -> field / variable / function-as-value
             type        symbol -> class it mentions as a type
             inherits    class -> superclass ; implements  class -> interface
             overrides   method -> the method it overrides

Every edge carries a confidence: 1.0 = resolved statically through imports and declared types,
~0.9 = resolved through an inferred local type, 0.5 = matched by a repo-unique method name,
0.25 = one of a few same-named candidates.
"""
from __future__ import annotations

# confidence levels used by the resolvers
RESOLVED = 1.0
INFERRED_TYPE = 0.9
BY_NAME = 0.5
AMBIGUOUS = 0.25

SYMBOL_KINDS = ("class", "interface", "enum", "record", "annotation", "function", "method",
                "constructor", "field", "variable")
TYPE_KINDS = ("class", "interface", "enum", "record", "annotation")
CALLABLE_KINDS = ("function", "method", "constructor")


def conf_label(conf: float) -> str:
    if conf >= 0.85:
        return "resolved"
    if conf >= 0.45:
        return "inferred"
    return "ambiguous"


class Node:
    __slots__ = ("id", "kind", "name", "qualname", "file", "line", "end_line", "lang", "sig", "doc",
                 "tags", "meta")

    def __init__(self, id, kind, name, qualname, file="", line=0, end_line=0, lang="", sig="", doc=None,
                 tags=None, meta=None):
        self.id = id
        self.kind = kind
        self.name = name
        self.qualname = qualname
        self.file = file
        self.line = line
        self.end_line = end_line
        self.lang = lang
        self.sig = sig
        self.doc = doc
        self.tags = set(tags or ())
        self.meta = dict(meta or {})

    @property
    def is_test(self) -> bool:
        return "test" in self.tags

    @property
    def in_test(self) -> bool:
        return bool(self.meta.get("in_test"))

    @property
    def entry(self):
        for t in self.tags:
            if t.startswith("entry:"):
                return t[6:]
        return None

    @property
    def model(self):
        for t in self.tags:
            if t.startswith("model:"):
                return t[6:]
        return None

    def loc(self) -> str:
        return "%s:%d" % (self.file, self.line) if self.file else ""

    def __repr__(self):  # pragma: no cover
        return "<Node %d %s %s>" % (self.id, self.kind, self.qualname)


class Edge:
    __slots__ = ("src", "dst", "kind", "conf", "line", "detail", "count")

    def __init__(self, src, dst, kind, conf=1.0, line=0, detail="", count=1):
        self.src = src
        self.dst = dst
        self.kind = kind
        self.conf = conf
        self.line = line
        self.detail = detail
        self.count = count

    def __repr__(self):  # pragma: no cover
        return "<Edge %d -%s-> %d %.2f>" % (self.src, self.kind, self.dst, self.conf)


class Graph:
    def __init__(self):
        self.nodes = []
        self.by_qual = {}
        self.out = []
        self.inc = []
        self.files = {}            # path -> file node id
        self.meta = {}
        self.pending_http = []     # (owner node id, METHOD, path, line): test HTTP calls to link to routes
        self._eidx = {}

    # ------------------------------------------------------------------ building
    def add_node(self, kind, name, qualname, file="", line=0, end_line=0, lang="", sig="", doc=None) -> int:
        if qualname in self.by_qual:
            base, i = qualname, 2
            qualname = "%s@%s" % (base, file) if file else base
            while qualname in self.by_qual:
                qualname = "%s@%s#%d" % (base, file, i)
                i += 1
        nid = len(self.nodes)
        self.nodes.append(Node(nid, kind, name, qualname, file, line, end_line, lang, sig, doc))
        self.by_qual[qualname] = nid
        self.out.append([])
        self.inc.append([])
        if kind == "file":
            self.files[file] = nid
        return nid

    def add_edge(self, src, dst, kind, conf=1.0, line=0, detail=""):
        if src is None or dst is None or src == dst:
            return None
        key = (src, dst, kind)
        e = self._eidx.get(key)
        if e is None:
            e = Edge(src, dst, kind, conf, line, detail)
            self._eidx[key] = e
            self.out[src].append(e)
            self.inc[dst].append(e)
        else:
            e.count += 1
            if conf > e.conf:
                e.conf, e.detail = conf, (detail or e.detail)
        return e

    def ext(self, name: str, lang: str = "") -> int:
        """Get-or-create the node for an external package (anything not defined in the repo)."""
        q = "ext:" + name
        nid = self.by_qual.get(q)
        if nid is None:
            nid = self.add_node("external", name, q, lang=lang)
        return nid

    # ------------------------------------------------------------------ reading
    def edges(self):
        for lst in self.out:
            for e in lst:
                yield e

    def children(self, nid):
        return [e.dst for e in self.out[nid] if e.kind == "contains"]

    def parent(self, nid):
        for e in self.inc[nid]:
            if e.kind == "contains":
                return e.src
        return None

    def descendants(self, nid):
        out, stack = [], [nid]
        while stack:
            for c in self.children(stack.pop()):
                out.append(c)
                stack.append(c)
        return out

    def symbols(self):
        return [n for n in self.nodes if n.kind not in ("file", "external")]

    def display(self, nid) -> str:
        """Short human name: Class.method for members, the plain name otherwise."""
        n = self.nodes[nid]
        if n.kind == "file":
            return n.file
        if n.kind == "external":
            return n.qualname
        p = self.parent(nid)
        name = n.name if n.kind != "constructor" else "<init>"
        if p is None or self.nodes[p].kind == "file":
            return name
        if n.kind in ("method", "constructor") and "(" in n.qualname:
            # overloaded (Java): keep the parameter types so the rows can be told apart
            same = sum(1 for c in self.children(p) if self.nodes[c].name == n.name and self.nodes[c].kind == n.kind)
            i = n.qualname.find("(")
            j = n.qualname.find(")", i)
            if same > 1 and j > i >= 0:
                name += n.qualname[i:j + 1]
        return "%s.%s" % (self.display(p), name)

    def stats(self) -> dict:
        kinds, ekinds, conf = {}, {}, {"resolved": 0, "inferred": 0, "ambiguous": 0}
        langs = {}
        for n in self.nodes:
            kinds[n.kind] = kinds.get(n.kind, 0) + 1
            if n.kind == "file":
                langs[n.lang] = langs.get(n.lang, 0) + 1
        for e in self.edges():
            ekinds[e.kind] = ekinds.get(e.kind, 0) + 1
            if e.kind in ("calls", "uses", "type"):
                conf[conf_label(e.conf)] += 1
        return {"nodes": kinds, "edges": ekinds, "confidence": conf, "files_by_lang": langs}
