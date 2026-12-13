"""Cross-file resolution for Python: file IRs -> graph nodes and confidence-tagged edges.

What gets resolved statically (confidence 1.0, or 0.9 when a local's type is inferred from an
assignment):
  * names through local scope, module scope and imports (absolute, relative, re-exports, ``*``)
  * ``self.x`` / ``cls.x`` / ``super().x`` through the class hierarchy
  * ``obj.method()`` when ``obj`` has a declared or inferable type: parameter/variable annotations,
    ``x = Foo()``, return annotations, ``self.attr`` assigned in ``__init__``, loop variables over
    annotated containers

What is guessed (and labelled): a method call on an object of unknown type is linked by name when
the method name is unique in the repo (0.5) or has a handful of candidates (0.25 each).
"""
from __future__ import annotations

import posixpath
from collections import defaultdict

from .catalog import PY_IO, STDLIB, py_external
from .graph import AMBIGUOUS, BY_NAME, INFERRED_TYPE

_KNOWN_TOPS = frozenset(k.split(".")[0] for k in PY_IO)

HTTP_VERBS = {"get", "post", "put", "delete", "patch", "head", "options"}

# method names that mostly belong to builtin containers / strings / files / DB sessions:
# never guess a target for these when the receiver type is unknown
GENERIC_METHODS = frozenset("""
get set add append extend update pop remove items keys values join split strip lstrip rstrip format
replace lower upper title encode decode read write close startswith endswith copy sort index count
insert clear find setdefault isoformat strftime strptime exists open seek tell flush commit rollback
execute query filter filter_by all first one scalar scalars fetchall fetchone group_by order_by
limit offset json dict model_dump model_validate isdigit isalpha popitem discard union
""".split())

MODEL_PYDANTIC = {"BaseModel", "BaseSettings", "RootModel", "GenericModel"}
MODEL_ORM = {"SQLModel", "DeclarativeBase", "DeclarativeBaseNoMeta", "MappedAsDataclass", "Document",
             "EmbeddedDocument", "DynamicDocument"}
MODEL_ORM_TOPS = {"django", "peewee", "tortoise", "flask_sqlalchemy", "mongoengine", "pynamodb", "sqlalchemy"}
MODEL_SCHEMA = {"Schema", "SQLAlchemyAutoSchema", "ModelSerializer", "Serializer", "HyperlinkedModelSerializer"}
MODEL_TYPED = {"TypedDict", "NamedTuple"}
MODEL_ENUM = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "TextChoices", "IntegerChoices", "Choices"}
ORM_FIELD_PREFIXES = ("django.db.models", "sqlalchemy", "peewee", "mongoengine", "tortoise.fields",
                      "wagtail.fields", "modelcluster.fields")
DATACLASS_DECOS = {"dataclass", "define", "attrs", "frozen", "mutable", "attributes", "s"}


class V:
    """Result of evaluating an expression statically.

    kind: cls | func | var | mod | modprefix | ext | inst | extinst | super
    ref : node id (cls/func/var/inst/super), file path (mod), dotted name (ext/extinst/modprefix)
    node: the graph node this expression *is* (a definition or member), if any
    """
    __slots__ = ("kind", "ref", "conf", "node")

    def __init__(self, kind, ref, conf=1.0, node=None):
        self.kind = kind
        self.ref = ref
        self.conf = conf
        self.node = node


class _Ctx:
    __slots__ = ("path", "funcs", "class_scope")

    def __init__(self, path, funcs, class_scope):
        self.path = path
        self.funcs = funcs              # enclosing function node ids, innermost first
        self.class_scope = class_scope  # class node id when the code runs in a class body

    def outer(self, f):
        """Context as seen from function ``f`` (drop scopes nested inside it)."""
        i = self.funcs.index(f) if f in self.funcs else 0
        return _Ctx(self.path, self.funcs[i:], None)


def module_parts(path: str) -> list:
    p = path[:-3] if path.endswith(".py") else path
    parts = [x for x in p.split("/") if x]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return parts


def _common(a: str, b: str) -> int:
    pa, pb, n = a.split("/"), b.split("/"), 0
    for x, y in zip(pa, pb):
        if x != y:
            break
        n += 1
    return n


class PyResolver:
    def __init__(self, g, irs):
        self.g = g
        self.irs = irs
        self.ir_by_path = {ir["path"]: ir for ir in irs}
        self.paths = set(self.ir_by_path)
        self.canon = {}
        self.by_canon = {}
        self.strict = defaultdict(list)     # importable dotted name -> [path]
        self.loose = defaultdict(list)      # any dotted path suffix -> [path]
        self.prefixes = set()
        self.file_nid = {}
        self.nid = {}                       # (path, local) -> node id
        self.sym = {}                       # node id -> symbol IR (file node -> module pseudo-symbol)
        self.path_of = {}
        self.top = defaultdict(dict)        # path -> {name: node id}
        self.members = defaultdict(dict)    # class id -> {name: node id}
        self.nested = defaultdict(dict)     # function id -> {name: node id}
        self.cls_of = {}                    # method id -> class id
        self.sym_parent = {}                # node id -> parent node id (None at module level)
        self.imports = defaultdict(dict)
        self.star = defaultdict(list)
        self.methods_by_name = defaultdict(list)
        self.over = {}                      # method id -> overridden method id
        self._bound = {}
        self._bind_memo = {}
        self._bases = {}
        self._mro = {}
        self._vt = {}
        self._busy = set()
        self._touched = None

    # ================================================================== driver
    def run(self):
        self.declare()
        self.bind_imports()
        self.link_structure()
        self.link_refs()
        self.tag()

    # ================================================================== declarations
    def declare(self):
        g = self.g
        init_dirs = {posixpath.dirname(p) for p in self.paths if posixpath.basename(p) == "__init__.py"}
        roots = {""}
        for p in self.paths:
            d = posixpath.dirname(p)
            while d and d in init_dirs:
                d = posixpath.dirname(d)
            roots.add(d)
        for path in sorted(self.paths):
            parts = module_parts(path)
            name = ".".join(parts)
            self.canon[path] = name
            self.by_canon.setdefault(name, path)
            dirs = path.split("/")[:-1]
            for i in range(len(dirs) + 1):
                root = "/".join(dirs[:i])
                if root in roots and parts[i:]:
                    self.strict[".".join(parts[i:])].append(path)
            for i in range(len(parts)):
                self.loose[".".join(parts[i:])].append(path)
        for k in self.strict:
            bits = k.split(".")
            for i in range(1, len(bits)):
                self.prefixes.add(".".join(bits[:i]))

        for ir in self.irs:
            path, mod = ir["path"], self.canon[ir["path"]]
            fnid = g.add_node("file", posixpath.basename(path), path, file=path, line=1, lang="python")
            self.file_nid[path] = fnid
            fnode = g.nodes[fnid]
            fnode.meta["module"] = mod
            if ir.get("failed"):
                fnode.meta["failed"] = ir["failed"]
            if ir.get("repaired"):
                fnode.meta["repaired"] = ir["repaired"]
            for s in ir["symbols"]:
                if s["kind"] == "module":
                    self.sym[fnid] = s
                    self.path_of[fnid] = path
                    self.sym_parent[fnid] = None
                    fnode.doc = s["doc"]
                    fnode.end_line = s["end_line"]
                    continue
                qual = "%s.%s" % (mod, s["local"]) if mod else s["local"]
                nid = g.add_node(s["kind"], s["name"], qual, file=path, line=s["line"], end_line=s["end_line"],
                                 lang="python", sig=self._sig(s), doc=s["doc"])
                self.nid[(path, s["local"])] = nid
                self.sym[nid] = s
                self.path_of[nid] = path
                parent = self.nid.get((path, s["parent"])) if s["parent"] else None
                self.sym_parent[nid] = parent
                g.add_edge(parent if parent is not None else fnid, nid, "contains")
                if parent is None:
                    self.top[path].setdefault(s["name"], nid)
                elif g.nodes[parent].kind == "class":
                    self.members[parent].setdefault(s["name"], nid)
                    if s["kind"] == "method":
                        self.cls_of[nid] = parent
                        self.methods_by_name[s["name"]].append(nid)
                else:
                    self.nested[parent].setdefault(s["name"], nid)

    @staticmethod
    def _sig(s) -> str:
        k = s["kind"]
        if k in ("function", "method"):
            ps = ", ".join(p["name"] + (": " + p["type"]["text"] if p.get("type") else "") for p in s["params"])
            ret = " -> " + s["returns"]["text"] if s.get("returns") else ""
            return "%sdef %s(%s)%s" % ("async " if "async" in s["modifiers"] else "", s["name"], ps, ret)
        if k == "class":
            bases = ", ".join(b["raw"] for b in s["bases"])
            return "class %s(%s)" % (s["name"], bases) if bases else "class %s" % s["name"]
        if s.get("type"):
            return "%s: %s" % (s["name"], s["type"]["text"])
        return s["name"]

    # ================================================================== imports
    def bind_imports(self):
        for ir in self.irs:
            path = ir["path"]
            for imp in ir["imports"]:
                if imp["k"] == "import":
                    self.imports[path][imp["alias"] or imp["module"].split(".")[0]] = imp
                elif imp["name"] == "*":
                    self.star[path].append(imp)
                else:
                    self.imports[path][imp["alias"] or imp["name"]] = imp
        for ir in self.irs:
            path, fnid = ir["path"], self.file_nid[ir["path"]]
            for imp in ir["imports"]:
                v = self._import_target(path, imp)
                if v is None:
                    continue
                if v.kind == "mod":
                    self.g.add_edge(fnid, self.file_nid[v.ref], "imports", v.conf, imp["line"])
                elif v.kind in ("cls", "func", "var"):
                    self.g.add_edge(fnid, v.ref, "imports", v.conf, imp["line"])
                elif v.kind == "ext":
                    self._ext_edge(fnid, v.ref, "imports", imp["line"])

    def _import_target(self, path, imp):
        if imp["k"] == "import":
            mp = self.resolve_module(imp["module"], path)
            if mp:
                return V("mod", mp)
            if imp["module"] in self.prefixes:
                return None
            return V("ext", imp["module"])
        if imp["name"] == "*":
            mp = self._from_module(path, imp)
            if mp:
                return V("mod", mp)
            return None if imp["level"] else V("ext", imp["module"])
        return self.resolve_import(path, imp, 0)

    def resolve_module(self, dotted, from_path):
        c = self.strict.get(dotted)
        if c:
            return c[0] if len(c) == 1 else max(c, key=lambda p: (_common(p, from_path), -len(p)))
        return None

    def _loose_module(self, dotted):
        """Fallback when no import root explains the name: accept a unique path-suffix match."""
        top = dotted.split(".")[0]
        if top in STDLIB or top in _KNOWN_TOPS:            # never shadow stdlib / well-known packages
            return None
        c = self.loose.get(dotted)
        return c[0] if c and len(c) == 1 else None

    def _rel_base(self, path, module, level):
        parts = self.canon[path].split(".") if self.canon[path] else []
        pkg = parts if path.endswith("__init__.py") else parts[:-1]
        up = level - 1
        if up > len(pkg):
            return None
        base = pkg[:len(pkg) - up] if up else pkg
        return ".".join(base + (module.split(".") if module else []))

    def _from_module(self, path, imp):
        """File that ``from <module> import ...`` refers to, if it is in the repo."""
        if imp["level"]:
            base = self._rel_base(path, imp["module"], imp["level"])
            return self.by_canon.get(base) if base is not None else None
        return self.resolve_module(imp["module"], path) or self._loose_module(imp["module"])

    def _submodule(self, mp, name):
        if not mp.endswith("__init__.py"):
            return None
        base = self.canon[mp]
        return self.by_canon.get("%s.%s" % (base, name) if base else name)

    def resolve_import(self, path, imp, depth):
        if depth > 8:
            return None
        if imp["k"] == "import":
            target = imp["module"] if imp["alias"] else imp["module"].split(".")[0]
            mp = self.resolve_module(target, path)
            if mp:
                return V("mod", mp)
            if target in self.prefixes:
                return V("modprefix", target)
            mp = self._loose_module(target)
            if mp:
                return V("mod", mp, 0.8)
            return V("ext", target)
        name = imp["name"]
        mp = self._from_module(path, imp)
        if mp:
            v = self.binding(mp, name, depth + 1)
            if v is not None:
                return v
            sub = self._submodule(mp, name)
            return V("mod", sub) if sub else None
        if imp["level"]:
            base = self._rel_base(path, imp["module"], imp["level"])
            if base is None:
                return None
            sp = self.by_canon.get("%s.%s" % (base, name) if base else name)   # namespace package
            return V("mod", sp) if sp else None
        dotted = "%s.%s" % (imp["module"], name)
        sp = self.resolve_module(dotted, path)
        if sp:
            return V("mod", sp)
        if imp["module"] in self.prefixes:
            return None
        return V("ext", dotted)

    def binding(self, path, name, depth=0):
        """What ``name`` means at module level of ``path`` (its own definitions, then its imports)."""
        key = (path, name)
        if key in self._bind_memo:
            return self._bind_memo[key]
        self._bind_memo[key] = None          # cycle guard
        v = None
        nid = self.top[path].get(name)
        if nid is not None:
            v = self.v_node(nid)
        else:
            imp = self.imports[path].get(name)
            if imp is not None:
                v = self.resolve_import(path, imp, depth)
            else:
                for simp in self.star[path]:
                    mp = self._from_module(path, simp)
                    if mp:
                        v = self.binding(mp, name, depth + 1)
                        if v is not None:
                            break
        self._bind_memo[key] = v
        return v

    def v_node(self, nid, conf=1.0):
        k = self.g.nodes[nid].kind
        kind = "cls" if k == "class" else ("func" if k in ("function", "method") else "var")
        return V(kind, nid, conf, nid)

    # ================================================================== class structure
    def ctx_for(self, nid):
        path = self.path_of[nid]
        funcs, class_scope = [], None
        kind = self.g.nodes[nid].kind
        cur = nid
        if kind == "class":
            class_scope = nid
            cur = self.sym_parent[nid]
        elif kind == "field":
            class_scope = self.sym_parent[nid]
            cur = self.sym_parent.get(class_scope)
        while cur is not None:
            if self.g.nodes[cur].kind in ("function", "method"):
                funcs.append(cur)
            cur = self.sym_parent.get(cur)
        return _Ctx(path, funcs, class_scope)

    def class_bases(self, cid):
        """(repo class ids, external dotted names, raw V list) for the direct bases of a class."""
        if cid in self._bases:
            return self._bases[cid]
        self._bases[cid] = ([], [], [])
        s = self.sym[cid]
        ctx = self.ctx_for(cid)
        ctx = _Ctx(ctx.path, ctx.funcs, None)       # bases are evaluated outside the class body
        repo, ext, vals = [], [], []
        saved, self._touched = self._touched, None
        try:
            for b in s["bases"]:
                v = self.ev(b["e"], ctx)
                if v is None:
                    continue
                vals.append(v)
                if v.kind == "cls":
                    repo.append(v.ref)
                elif v.kind in ("ext", "extinst"):
                    ext.append(v.ref)
                elif v.kind == "var":
                    init = self.sym[v.ref].get("init")
                    tv = self.var_type(v.ref)
                    if tv is not None and tv.kind == "cls":
                        repo.append(tv.ref)
                    elif tv is not None and tv.kind in ("ext", "extinst"):
                        ext.append(tv.ref)
                    elif init and init[0] == "c":
                        ext.append(_dotted(init[1]) or "")
        finally:
            self._touched = saved
        self._bases[cid] = (repo, ext, vals)
        return self._bases[cid]

    def mro(self, cid):
        if cid in self._mro:
            return self._mro[cid]
        self._mro[cid] = [cid]              # cycle guard
        out = [cid]
        for b in self.class_bases(cid)[0]:
            for x in self.mro(b):
                if x not in out:
                    out.append(x)
        self._mro[cid] = out
        return out

    def find_member(self, cid, name, skip_self=False):
        for c in self.mro(cid)[(1 if skip_self else 0):]:
            m = self.members[c].get(name)
            if m is not None:
                return m
        return None

    def ext_bases(self, cid):
        out = []
        for c in self.mro(cid):
            out.extend(self.class_bases(c)[1])
        return out

    def link_structure(self):
        g = self.g
        classes = [nid for nid, s in self.sym.items() if s["kind"] == "class"]
        for cid in classes:
            repo, ext, _ = self.class_bases(cid)
            line = self.sym[cid]["line"]
            for b in repo:
                g.add_edge(cid, b, "inherits", 1.0, line)
            for d in ext:
                if d:
                    self._ext_edge(cid, d, "inherits", line)
        for cid in classes:
            chain = self.mro(cid)[1:]
            if not chain:
                continue
            for name, m in self.members[cid].items():
                if g.nodes[m].kind != "method" or (name.startswith("__") and name.endswith("__")):
                    continue
                for b in chain:
                    bm = self.members[b].get(name)
                    if bm is not None and g.nodes[bm].kind == "method":
                        g.add_edge(m, bm, "overrides", 1.0, self.sym[m]["line"])
                        self.over[m] = bm
                        break

    def _family_root(self, m):
        seen = set()
        while m in self.over and m not in seen:
            seen.add(m)
            m = self.over[m]
        return m

    # ================================================================== expression evaluation
    def _touch(self, v):
        if v is not None and v.node is not None and self._touched is not None:
            self._touched.append((v.node, v.conf))
        return v

    def bound_of(self, f):
        b = self._bound.get(f)
        if b is None:
            b = self._bound[f] = frozenset(self.sym[f].get("bound") or ())
        return b

    def ev(self, e, ctx, depth=0):
        if not e or depth > 16:
            return None
        k = e[0]
        if k == "n":
            return self.ev_name(e[1], ctx, depth)
        if k == "a":
            return self.ev_attr(self.ev(e[1], ctx, depth + 1), e[2], depth)
        if k == "c":
            fn = e[1]
            if fn[0] == "n" and fn[1] == "super" and ctx.funcs:
                c = next((self.cls_of[f] for f in ctx.funcs if f in self.cls_of), None)
                return V("super", c) if c is not None else None
            return self.ev_call(self.ev(fn, ctx, depth + 1), depth)
        if k == "sub":
            o = self.ev(e[1], ctx, depth + 1)
            return o if o is not None and o.kind == "cls" else None
        return None

    def ev_name(self, name, ctx, depth):
        for f in ctx.funcs:
            s = self.sym[f]
            if s.get("self") and name == s["self"]:
                c = self.cls_of.get(f)
                if c is not None:
                    return V("cls" if s.get("self_is_cls") else "inst", c)
            n = self.nested[f].get(name)
            if n is not None:
                return self._touch(self.v_node(n))
            info = s["locals"].get(name)
            if info is not None:
                return self.ev_typing(info, ctx.outer(f), depth)
            if name in self.bound_of(f):
                return None
        if ctx.class_scope is not None:
            m = self.members[ctx.class_scope].get(name)
            if m is not None:
                return self._touch(self.v_node(m))
        return self._touch(self.binding(ctx.path, name))

    def ev_typing(self, info, ctx, depth):
        """Type of a local variable or parameter, from its annotation or its initializer."""
        key = id(info)
        if key in self._busy or depth > 16:
            return None
        self._busy.add(key)
        saved, self._touched = self._touched, None      # evaluating a type is not a use
        try:
            if "type" in info:
                return self.ev_type(info["type"], ctx.path)
            if "expr" in info:
                v = self.ev(info["expr"], ctx, depth + 1)
                return V(v.kind, v.ref, v.conf * INFERRED_TYPE) if v is not None else None
            if "elem_of" in info:
                return self.ev_elem(info["elem_of"], ctx, depth + 1)
            return None
        finally:
            self._busy.discard(key)
            self._touched = saved

    def ev_type(self, tyir, path, depth=0):
        main = tyir.get("main") if tyir else None
        if not main:
            return None
        v = self.ev_dotted(main, path)
        if v is None:
            return None
        if v.kind == "cls":
            return V("inst", v.ref, v.conf)
        if v.kind in ("ext", "extinst"):
            return V("extinst", v.ref, v.conf)
        if v.kind == "var" and depth < 6:               # a type alias defined as a module variable
            alias = self.sym[v.ref].get("alias")
            if alias:
                return self.ev_type(alias, self.path_of[v.ref], depth + 1)
        return None

    def ev_dotted(self, dotted, path):
        saved, self._touched = self._touched, None
        try:
            parts = dotted.split(".")
            v = self.binding(path, parts[0])
            for p in parts[1:]:
                if v is None:
                    return None
                v = self.ev_attr(v, p, 0)
            return v
        finally:
            self._touched = saved

    def ev_elem(self, e, ctx, depth):
        """Element type of an iterable expression, from container annotations (list[Owner] -> Owner)."""
        if depth > 16 or not e:
            return None
        tyir, path = None, ctx.path
        if e[0] == "n":
            for f in ctx.funcs:
                info = self.sym[f]["locals"].get(e[1])
                if info is not None:
                    if "type" in info:
                        tyir = info["type"]
                    elif "expr" in info:
                        return self.ev_elem(info["expr"], ctx.outer(f), depth + 1)
                    break
        elif e[0] == "c":
            fv = self.ev(e[1], ctx, depth + 1)
            if fv is not None and fv.kind == "func":
                tyir, path = self.sym[fv.ref].get("returns"), self.path_of[fv.ref]
        elif e[0] == "a":
            saved, self._touched = self._touched, []
            try:
                self.ev(e, ctx, depth + 1)
                hit = self._touched[-1][0] if self._touched else None
            finally:
                self._touched = saved
            if hit is not None and self.g.nodes[hit].kind in ("field", "variable"):
                tyir, path = self.sym[hit].get("type"), self.path_of[hit]
            elif hit is not None and self.g.nodes[hit].kind == "method":     # property returning a list
                tyir, path = self.sym[hit].get("returns"), self.path_of[hit]
        if tyir and tyir.get("elem"):
            v = self.ev_type({"main": tyir["elem"]}, path)
            return V(v.kind, v.ref, v.conf * INFERRED_TYPE) if v is not None else None
        return None

    def ev_attr(self, o, attr, depth):
        if o is None:
            return None
        k = o.kind
        if k == "mod":
            v = self.binding(o.ref, attr)
            if v is not None:
                return self._touch(V(v.kind, v.ref, v.conf * o.conf, v.node))
            sub = self._submodule(o.ref, attr)
            return V("mod", sub, o.conf) if sub else None
        if k == "modprefix":
            dotted = "%s.%s" % (o.ref, attr)
            c = self.strict.get(dotted)
            if c:
                return V("mod", c[0], o.conf)
            return V("modprefix", dotted, o.conf) if dotted in self.prefixes else None
        if k in ("ext", "extinst"):
            return V("ext", "%s.%s" % (o.ref, attr), o.conf)
        if k in ("inst", "cls", "super"):
            m = self.find_member(o.ref, attr, skip_self=(k == "super"))
            if m is None:
                ext = self.ext_bases(o.ref)
                if ext and ext[0]:
                    return V("ext", "%s.%s" % (ext[0], attr), o.conf * INFERRED_TYPE)
                return None
            node = self.g.nodes[m]
            if node.kind in ("method", "function"):
                decos = {d["name"].rsplit(".", 1)[-1] for d in self.sym[m]["decorators"]}
                if decos & {"property", "cached_property", "hybrid_property"}:
                    self._touch(V("func", m, o.conf, m))
                    return self.ret_val(m, o.conf)
                return self._touch(V("func", m, o.conf, m))
            if node.kind == "class":
                return self._touch(V("cls", m, o.conf, m))
            self._touch(V("var", m, o.conf, m))
            tv = self.var_type(m, depth)
            if tv is not None:
                return V(tv.kind, tv.ref, o.conf * tv.conf)
            return V("var", m, o.conf)
        if k == "var":
            tv = self.var_type(o.ref, depth)
            return self.ev_attr(V(tv.kind, tv.ref, tv.conf * o.conf), attr, depth + 1) if tv is not None else None
        return None

    def var_type(self, nid, depth=0):
        """Static type of a module variable or class field (annotation first, then initializer)."""
        if nid in self._vt:
            return self._vt[nid]
        self._vt[nid] = None
        s = self.sym[nid]
        saved, self._touched = self._touched, None
        v = None
        try:
            if s.get("type"):
                v = self.ev_type(s["type"], self.path_of[nid])
            if v is None and s.get("init") and depth < 14:
                r = self.ev(s["init"], self.ctx_for(nid), depth + 1)
                if r is not None and r.kind in ("inst", "extinst", "cls", "func"):
                    v = V(r.kind, r.ref, r.conf * INFERRED_TYPE)
        finally:
            self._touched = saved
        self._vt[nid] = v
        return v

    def ret_val(self, fnid, conf=1.0):
        r = self.sym[fnid].get("returns")
        if not r:
            return None
        v = self.ev_type(r, self.path_of[fnid])
        return V(v.kind, v.ref, v.conf * conf) if v is not None else None

    def ev_call(self, f, depth):
        if f is None or depth > 16:
            return None
        if f.kind == "cls":
            return V("inst", f.ref, f.conf)
        if f.kind == "func":
            return self.ret_val(f.ref, f.conf)
        if f.kind in ("ext", "extinst"):
            return V("extinst", f.ref, f.conf)
        if f.kind == "var":
            tv = self.var_type(f.ref, depth)
            return self.ev_call(V(tv.kind, tv.ref, tv.conf * f.conf), depth + 1) if tv is not None else None
        if f.kind == "inst":
            m = self.find_member(f.ref, "__call__")
            return self.ret_val(m, f.conf) if m is not None else None
        return None

    # ================================================================== edges from references
    def _ext_edge(self, src, dotted, kind, line):
        name = py_external(dotted)
        if name is None:
            return
        self.g.add_edge(src, self.g.ext(name, "python"), kind, 1.0, line, dotted[:80])

    def link_refs(self):
        g = self.g
        for nid, s in list(self.sym.items()):
            if not s["refs"]:
                continue
            ctx = self.ctx_for(nid)
            for r in s["refs"]:
                k = r["k"]
                if k == "call":
                    self._link_call(nid, r, ctx)
                elif k == "ref":
                    self._link_ref(nid, r, ctx)
                elif k == "type":
                    for nm in r["names"]:
                        v = self.ev_dotted(nm, ctx.path)
                        if v is not None and v.kind == "cls":
                            g.add_edge(nid, v.ref, "type", v.conf, r["line"])
                        elif v is not None and v.kind == "var" and self.sym[v.ref].get("alias"):
                            g.add_edge(nid, v.ref, "uses", v.conf, r["line"], "type alias")
                elif k == "http":
                    g.pending_http.append((nid, r["m"], r["p"], r["line"]))
                elif k == "route":
                    self._link_route(nid, r, ctx)

    def _eval_touching(self, e, ctx):
        self._touched = []
        try:
            v = self.ev(e, ctx)
            return v, self._touched
        finally:
            self._touched = None

    def _link_call(self, nid, r, ctx):
        g, e, line = self.g, r["e"], r["line"]
        f, touched = self._eval_touching(e[1], ctx)
        final = None
        if f is not None:
            if f.kind == "func":
                final = f.ref
                g.add_edge(nid, f.ref, "calls", f.conf, line)
            elif f.kind == "cls":
                final = f.ref
                g.add_edge(nid, f.ref, "calls", f.conf, line, "new")
                init = self.find_member(f.ref, "__init__")
                if init is not None:
                    g.add_edge(nid, init, "calls", f.conf, line)
            elif f.kind in ("ext", "extinst"):
                self._ext_edge(nid, f.ref, "calls", line)
            elif f.kind == "var":
                final = f.ref
                g.add_edge(nid, f.ref, "uses", f.conf, line)
            elif f.kind == "inst":
                m = self.find_member(f.ref, "__call__")
                if m is not None:
                    g.add_edge(nid, m, "calls", f.conf, line)
        else:
            self._by_name(nid, e[1], line)
        for t, c in touched:
            if t != final:
                g.add_edge(nid, t, "uses", c, line)

    def _by_name(self, nid, fn, line):
        """Receiver type unknown: link by method name if that name is rare enough in the repo."""
        if fn[0] != "a":
            return
        name = fn[2]
        if name in GENERIC_METHODS or (name.startswith("__") and name.endswith("__")):
            return
        cands = self.methods_by_name.get(name)
        if not cands:
            return
        families = []
        for c in cands:
            root = self._family_root(c)
            if root not in families:
                families.append(root)
        if len(families) == 1:
            self.g.add_edge(nid, families[0], "calls", BY_NAME, line, "by-name")
        elif len(families) <= 4:
            for c in families:
                self.g.add_edge(nid, c, "calls", AMBIGUOUS, line, "ambiguous")

    def _link_ref(self, nid, r, ctx):
        v, touched = self._eval_touching(r["e"], ctx)
        for t, c in touched:
            self.g.add_edge(nid, t, "uses", c, r["line"])
        if v is not None and v.kind == "ext":
            self._ext_edge(nid, v.ref, "uses", r["line"])

    def _link_route(self, nid, r, ctx):
        v, _ = self._eval_touching(r["e"], ctx)
        if v is None or v.kind not in ("func", "cls"):
            return
        node = self.g.nodes[v.ref]
        node.tags.add("entry:http")
        methods = r.get("m") or ["ANY"]
        node.meta["route"] = {"method": str(methods[0]).upper(), "path": _norm_path(r["p"])}
        self.g.add_edge(nid, v.ref, "uses", v.conf, r["line"], "route")

    # ================================================================== tags
    def tag(self):
        g = self.g
        for nid, s in self.sym.items():
            node = g.nodes[nid]
            k = s["kind"]
            if k == "module":
                if self.ir_by_path[self.path_of[nid]].get("has_main"):
                    node.tags.add("entry:script")
                continue
            decos = [d["name"] for d in s["decorators"]]
            if decos:
                node.meta["decorators"] = decos
            if k in ("function", "method"):
                node.meta["params"] = [[p["name"], (p.get("type") or {}).get("text", "")] for p in s["params"]]
                if s.get("returns"):
                    node.meta["returns"] = s["returns"]["text"]
                self._tag_entry(nid, node, s)
            elif k == "class":
                self._tag_model(nid, node, s)
            elif s.get("type"):
                node.meta["type"] = s["type"]["text"]

    def _router_prefix(self, recv, path):
        v = self.binding(path, recv.split(".")[0])
        if v is not None and v.kind == "var":
            kw = self.sym[v.ref].get("init_kw") or {}
            return kw.get("prefix") or kw.get("url_prefix") or ""
        return ""

    def _tag_entry(self, nid, node, s):
        path = self.path_of[nid]
        for d in s["decorators"]:
            full = d["name"]
            recv, _, last = full.rpartition(".")
            low = last.lower()
            if recv and (low in HTTP_VERBS or low in ("route", "api_route", "websocket")) and isinstance(d.get("arg0"), str):
                if low in HTTP_VERBS:
                    method = low.upper()
                elif low == "websocket":
                    method = "WS"
                else:
                    ms = d["kw"].get("methods")
                    method = str(ms[0]).upper() if isinstance(ms, list) and ms else ("GET" if low == "route" else "ANY")
                node.tags.add("entry:http")
                node.meta["route"] = {"method": method,
                                      "path": _norm_path(self._router_prefix(recv, path) + "/" + d["arg0"])}
            elif low in ("command", "group") and (recv or full in ("command", "group")):
                node.tags.add("entry:cli")
            elif low in ("task", "shared_task"):
                node.tags.add("entry:task")
            elif low == "periodic_task":
                node.tags.add("entry:scheduled")
            elif low == "receiver":
                node.tags.add("entry:listener")
            elif low == "fixture":
                node.tags.add("fixture")
        names = [p["name"] for p in s["params"]]
        if s["name"] in ("lambda_handler", "handler") and names[:2] == ["event", "context"]:
            node.tags.add("entry:lambda")
        if s["name"] == "main" and s["parent"] is None and self.ir_by_path[path].get("has_main"):
            node.tags.add("entry:main")

    def _tag_model(self, nid, node, s):
        ext_full = [d for d in self.ext_bases(nid) if d]
        ext = {d.rsplit(".", 1)[-1] for d in ext_full}
        tops = {d.split(".", 1)[0] for d in ext_full}
        decos = {d["name"].rsplit(".", 1)[-1] for d in s["decorators"]}
        kind = None
        if "SQLModel" in ext:                # SQLModel: a table only with table=True, else a schema
            kind = "orm" if (s.get("kw") or {}).get("table") is True else "schema"
        elif ext & MODEL_PYDANTIC:
            kind = "pydantic"
        elif (ext & MODEL_ORM or "declarative_base" in ext
              or ("Model" in ext and tops & MODEL_ORM_TOPS)
              or any(d.startswith("django.db.models") for d in ext_full)):
            kind = "orm"
        elif ext & MODEL_SCHEMA:
            kind = "schema"
        elif ext & MODEL_TYPED:
            kind = "typed"
        elif ext & MODEL_ENUM:
            kind = "enum"
        elif decos & DATACLASS_DECOS:
            kind = "dataclass"
        if kind is None:                     # e.g. wagtail Page subclasses: recognised by their ORM fields
            for m in self.members[nid].values():
                if self.g.nodes[m].kind == "field":
                    tv = self.var_type(m)
                    if tv is not None and tv.kind in ("ext", "extinst") and tv.ref.startswith(ORM_FIELD_PREFIXES):
                        kind = "orm"
                        break
        fields = [[self.g.nodes[m].name, (self.sym[m].get("type") or {}).get("text", "")]
                  for m in self.members[nid].values() if self.g.nodes[m].kind == "field"]
        if kind == "orm" and not fields and not self.class_bases(nid)[0]:
            kind = None                      # the declarative Base itself, not a table
        if kind:
            node.tags.add("model:" + kind)
        if fields:
            node.meta["fields"] = fields[:60]
        node.meta["bases"] = [b["raw"] for b in s["bases"]]


def _dotted(e):
    """["a", ["n", "x"], "y"] -> "x.y" ; None if the expression is not a plain dotted name."""
    parts = []
    while e and e[0] == "a":
        parts.append(e[2])
        e = e[1]
    if not e or e[0] != "n":
        return None
    parts.append(e[1])
    return ".".join(reversed(parts))


def _norm_path(p: str) -> str:
    p = (p or "").strip()
    p = p.lstrip("^").rstrip("$")
    while "//" in p:
        p = p.replace("//", "/")
    if not p.startswith("/"):
        p = "/" + p
    return p if p == "/" else p.rstrip("/") or "/"
