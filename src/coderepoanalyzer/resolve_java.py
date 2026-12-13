"""Cross-file resolution for Java: file IRs -> graph nodes and confidence-tagged edges.

Java declares its types, so most calls resolve statically (confidence 1.0):
  * type names through nesting, single imports, same package, on-demand imports
  * ``obj.method()`` through the declared type of locals, parameters and fields, following
    superclasses and interfaces; chained calls through declared return types
  * interface dispatch is modelled with ``overrides`` edges (implementation -> interface method)

Heuristics, labelled with lower confidence:
  * ``var`` locals and Optional/collection element types (0.9)
  * Lombok / record accessors mapped to the backing field (0.9)
  * lambda parameters and other untyped receivers: linked by repo-unique method name (0.5)
"""
from __future__ import annotations

import posixpath
from collections import defaultdict

from .catalog import java_external
from .graph import AMBIGUOUS, BY_NAME, INFERRED_TYPE, TYPE_KINDS
from .typeparse import java_type

JAVA_LANG = frozenset("""
Object String Integer Long Double Float Boolean Character Byte Short Number Math System Thread Runnable
Exception RuntimeException Error Throwable Class Enum Record Iterable Comparable CharSequence
StringBuilder StringBuffer Void Override Deprecated SuppressWarnings FunctionalInterface SafeVarargs
IllegalArgumentException IllegalStateException NullPointerException UnsupportedOperationException
IndexOutOfBoundsException ClassCastException ArithmeticException NumberFormatException
InterruptedException CloneNotSupportedException AutoCloseable Cloneable Process ProcessBuilder
ThreadLocal Appendable Readable StackTraceElement SecurityException ClassNotFoundException
""".split())

# never guess a target for these when the receiver type is unknown
GENERIC_METHODS = frozenset("""
get set add put remove size isEmpty contains containsKey equals hashCode toString stream map filter
collect forEach of valueOf build builder append length close format println print name ordinal values
getClass compareTo iterator next hasNext keySet entrySet getKey getValue orElse orElseThrow isPresent
ifPresent addAll clear indexOf substring trim split join toList sorted findFirst anyMatch allMatch
noneMatch count min max sum apply accept test run call start stop getMessage
""".split())

PASS_THROUGH = frozenset("""stream parallelStream filter sorted distinct limit skip peek iterator
findFirst findAny subList reversed toList unmodifiableList""".split())
ELEMENT = frozenset("""get orElse orElseThrow orElseGet getFirst getLast next first last getBody block
join poll peek pop element getOrDefault""".split())

HTTP_MAPPINGS = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "DeleteMapping": "DELETE",
                 "PatchMapping": "PATCH", "RequestMapping": "ANY"}
JAXRS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
TEST_ANNOS = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate", "Property"}
LISTENERS = {"KafkaListener", "RabbitListener", "JmsListener", "SqsListener", "EventListener",
             "StreamListener", "ServiceActivator", "MessageMapping", "SubscribeMapping",
             "TransactionalEventListener", "ServiceBusListener", "PubSubListener"}
ENTITY_ANNOS = {"Entity", "MappedSuperclass", "Embeddable", "Document", "Table", "Node", "RedisHash",
                "DynamoDBTable", "DynamoDbBean", "Container"}
DTO_ANNOS = {"Data", "Value", "Builder", "JsonInclude", "JsonIgnoreProperties", "XmlRootElement"}
DTO_SUFFIXES = ("Dto", "DTO", "Request", "Response", "Payload", "Event", "Command", "Form", "Vo", "VO")
ROLE_ANNOS = {"RestController": "controller", "Controller": "controller", "Service": "service",
              "Repository": "repository", "Component": "component", "Configuration": "config",
              "ControllerAdvice": "advice", "RestControllerAdvice": "advice",
              "SpringBootApplication": "app", "FeignClient": "client"}


class JV:
    """Static type of an expression. kind 'obj' = a value of type T, 'typ' = the type T itself."""
    __slots__ = ("kind", "T", "args", "conf")

    def __init__(self, kind, T, args=None, conf=1.0):
        self.kind = kind
        self.T = T                  # ("repo", node id) | ("ext", fqn)
        self.args = args or []      # resolved generic arguments: [(T, args) | None]
        self.conf = conf


class _Ctx:
    __slots__ = ("path", "tnid", "locals", "bound", "tparams")

    def __init__(self, path, tnid, locals_, bound, tparams):
        self.path = path
        self.tnid = tnid
        self.locals = locals_
        self.bound = bound
        self.tparams = tparams


def _common(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split("/"), b.split("/")):
        if x != y:
            break
        n += 1
    return n


def _dotted(e):
    parts = []
    while e and e[0] == "a":
        parts.append(e[2])
        e = e[1]
    if not e or e[0] != "n":
        return None
    parts.append(e[1])
    return ".".join(reversed(parts))


def _first(x):
    if isinstance(x, list):
        x = x[0] if x else None
    return x if isinstance(x, str) else None


def _norm_path(p: str) -> str:
    p = (p or "").strip()
    while "//" in p:
        p = p.replace("//", "/")
    if not p.startswith("/"):
        p = "/" + p
    return p if p == "/" else p.rstrip("/") or "/"


class JavaResolver:
    def __init__(self, g, irs):
        self.g = g
        self.irs = irs
        self.file_nid = {}
        self.fc = {}
        self.nid = {}
        self.sym = {}
        self.path_of = {}
        self.parent = {}
        self.fqn = {}
        self.types_by_fqn = defaultdict(list)
        self.pkg_types = defaultdict(lambda: defaultdict(list))
        self.nested = defaultdict(dict)
        self.methods = defaultdict(lambda: defaultdict(list))
        self.fields = defaultdict(dict)
        self.ctors = defaultdict(list)
        self.method_index = defaultdict(list)
        self.supers = {}            # type id -> [(T, args, "inherits"|"implements")]
        self.ftype = {}
        self.rtype = {}
        self.over = {}
        self._all_supers = {}
        self._supers_ready = False
        self._tparams = {}
        self._busy = set()
        self._touched = None

    def run(self):
        self.declare()
        self.link_supertypes()
        self.declare_types()
        self.link_overrides()
        self.link_imports()
        self.link_refs()
        self.tag()

    # ================================================================== declarations
    def declare(self):
        g = self.g
        for ir in self.irs:
            path, pkg = ir["path"], ir.get("package") or ""
            fnid = g.add_node("file", posixpath.basename(path), path, file=path, line=1, lang="java")
            self.file_nid[path] = fnid
            g.nodes[fnid].meta["package"] = pkg
            if ir.get("failed"):
                g.nodes[fnid].meta["failed"] = ir["failed"]
            fc = {"pkg": pkg, "single": {}, "ondemand": [], "static_single": {}, "static_ondemand": []}
            for imp in ir["imports"]:
                name = imp["name"]
                if imp["static"]:
                    if imp["wildcard"]:
                        fc["static_ondemand"].append(name)
                    else:
                        t, _, member = name.rpartition(".")
                        fc["static_single"][member] = t
                elif imp["wildcard"]:
                    fc["ondemand"].append(name)
                else:
                    fc["single"][name.rsplit(".", 1)[-1]] = name
            self.fc[path] = fc
            last_line = 1
            for s in ir["symbols"]:
                k = s["kind"]
                parent = self.nid.get((path, s["parent"])) if s["parent"] else None
                qual = (pkg + "." if pkg else "") + s["local"]
                nid = g.add_node(k, s["name"], qual, file=path, line=s["line"], end_line=s["end_line"],
                                 lang="java", sig=self._sig(s), doc=s["doc"])
                last_line = max(last_line, s["end_line"])
                self.nid[(path, s["local"])] = nid
                self.sym[nid] = s
                self.path_of[nid] = path
                self.parent[nid] = parent
                g.add_edge(parent if parent is not None else fnid, nid, "contains")
                if k in TYPE_KINDS:
                    self.fqn[nid] = qual
                    self.types_by_fqn[qual].append(nid)
                    if parent is None:
                        self.pkg_types[pkg][s["name"]].append(nid)
                    else:
                        self.nested[parent].setdefault(s["name"], nid)
                elif parent is not None:
                    if k == "method":
                        self.methods[parent][s["name"]].append(nid)
                        self.method_index[s["name"]].append(nid)
                    elif k == "constructor":
                        self.ctors[parent].append(nid)
                    elif k == "field":
                        self.fields[parent].setdefault(s["name"], nid)
            g.nodes[fnid].end_line = last_line

    @staticmethod
    def _sig(s) -> str:
        k = s["kind"]
        mods = " ".join(m for m in s["modifiers"] if m in ("public", "protected", "private", "static", "abstract", "final", "default"))
        if k in ("method", "constructor"):
            ps = ", ".join("%s %s" % (p["type"]["text"], p["name"]) for p in s["params"])
            ret = (s["returns"]["text"] + " ") if s.get("returns") else ""
            name = s["name"] if k == "method" else (s.get("parent") or "").rsplit(".", 1)[-1]
            return ("%s %s%s(%s)" % (mods, ret, name, ps)).strip()
        if k in TYPE_KINDS:
            out = "%s %s %s" % (mods, "@interface" if k == "annotation" else k, s["name"])
            if s["bases"]:
                out += " extends " + ", ".join(b["text"] for b in s["bases"])
            if s["implements"]:
                out += " implements " + ", ".join(b["text"] for b in s["implements"])
            return out.strip()
        if s.get("type"):
            return ("%s %s %s" % (mods, s["type"]["text"], s["name"])).strip()
        return s["name"]

    # ================================================================== type names
    def pick(self, cands, path):
        if not cands:
            return None
        return cands[0] if len(cands) == 1 else max(cands, key=lambda n: _common(self.path_of[n], path))

    def outer(self, tnid):
        p = self.parent.get(tnid)
        return p if p is not None and self.g.nodes[p].kind in TYPE_KINDS else None

    def tparams_of(self, nid):
        if nid in self._tparams:
            return self._tparams[nid]
        out, cur = set(), nid
        while cur is not None:
            out.update(self.sym[cur].get("typeparams") or ())
            cur = self.parent.get(cur)
        self._tparams[nid] = frozenset(out)
        return self._tparams[nid]

    def rt(self, name, tnid, path, tparams=()):
        """Resolve a type name as seen from type ``tnid`` in file ``path``."""
        if not name or name in tparams:
            return None
        fc = self.fc[path]
        if "." in name:
            r = self.pick(self.types_by_fqn.get(name), path)
            if r is not None:
                return ("repo", r)
            head, _, rest = name.partition(".")
            if head[:1].isupper():
                h = self.rt(head, tnid, path, tparams)
                if h is not None and h[0] == "repo":
                    cur = h[1]
                    for seg in rest.split("."):
                        cur = self.nested.get(cur, {}).get(seg)
                        if cur is None:
                            return None
                    return ("repo", cur)
                if h is not None:
                    return ("ext", h[1] + "." + rest)
            return ("ext", name)
        t = tnid
        while t is not None:
            if self.sym[t]["name"] == name:
                return ("repo", t)
            n = self.nested.get(t, {}).get(name)
            if n is not None:
                return ("repo", n)
            for st in self.all_supers(t):            # member types inherited from supertypes
                n = self.nested.get(st, {}).get(name)
                if n is not None:
                    return ("repo", n)
            t = self.outer(t)
        if name in fc["single"]:
            fqn = fc["single"][name]
            r = self.pick(self.types_by_fqn.get(fqn), path)
            return ("repo", r) if r is not None else ("ext", fqn)
        r = self.pick(self.pkg_types.get(fc["pkg"], {}).get(name), path)
        if r is not None:
            return ("repo", r)
        ext_pkgs = []
        for od in fc["ondemand"]:
            r = self.pick(self.pkg_types.get(od, {}).get(name), path) if od in self.pkg_types else None
            if r is not None:
                return ("repo", r)
            tn = self.pick(self.types_by_fqn.get(od), path)
            if tn is not None:
                if name in self.nested.get(tn, {}):
                    return ("repo", self.nested[tn][name])
            elif od not in self.pkg_types:
                ext_pkgs.append(od)
        if name in JAVA_LANG:
            return ("ext", "java.lang." + name)
        if len(ext_pkgs) == 1:
            return ("ext", ext_pkgs[0] + "." + name)
        return ("ext", "?." + name)

    def rty(self, tyir, tnid, path, tparams=()):
        if not tyir or not tyir.get("main"):
            return None
        T = self.rt(tyir["main"], tnid, path, tparams)
        if T is None:
            return None
        return (T, [self.rty(a, tnid, path, tparams) for a in tyir.get("args") or ()])

    # ================================================================== hierarchy
    def link_supertypes(self):
        types = [n for n, s in self.sym.items() if s["kind"] in TYPE_KINDS]
        for tnid in types:
            s, path = self.sym[tnid], self.path_of[tnid]
            ctx_t = self.outer(tnid)
            tp = self.tparams_of(tnid)
            sup = []
            for key, kind in (("bases", "inherits"), ("implements", "implements")):
                for b in s[key]:
                    r = self.rty(b, ctx_t if ctx_t is not None else tnid, path, tp)
                    if r is None or (r[0][0] == "repo" and r[0][1] == tnid):
                        continue
                    sup.append((r[0], r[1], kind))
            self.supers[tnid] = sup
        self._supers_ready = True
        for tnid in types:
            for T, _args, kind in self.supers[tnid]:
                self._emit(tnid, T[1] if T[0] == "repo" else ("ext", T[1]), kind, 1.0, self.sym[tnid]["line"], "")

    def all_supers(self, tnid):
        """Repo supertypes of a type, nearest first (excluding itself)."""
        if not self._supers_ready:
            return []
        r = self._all_supers.get(tnid)
        if r is not None:
            return r
        self._all_supers[tnid] = []
        out, queue = [], [tnid]
        while queue:
            cur = queue.pop(0)
            for T, _a, _k in self.supers.get(cur, ()):
                if T[0] == "repo" and T[1] != tnid and T[1] not in out:
                    out.append(T[1])
                    queue.append(T[1])
        self._all_supers[tnid] = out
        return out

    def ext_supers(self, tnid):
        """External supertypes of a type or of any of its repo supertypes: [(fqn, generic args)]."""
        out = []
        for t in [tnid] + self.all_supers(tnid):
            for T, args, _k in self.supers.get(t, ()):
                if T[0] == "ext":
                    out.append((T[1], args))
        return out

    def declare_types(self):
        for nid, s in self.sym.items():
            k = s["kind"]
            owner = nid if k in TYPE_KINDS else self.parent[nid]
            if owner is None:
                continue
            if k == "field" and s.get("type"):
                self.ftype[nid] = self.rty(s["type"], owner, self.path_of[nid], self.tparams_of(nid))
            elif k == "method" and s.get("returns"):
                self.rtype[nid] = self.rty(s["returns"], owner, self.path_of[nid], self.tparams_of(nid))

    def link_overrides(self):
        for tnid in list(self.methods):
            chain = self.all_supers(tnid)
            if not chain:
                continue
            for name, ms in self.methods[tnid].items():
                for m in ms:
                    sm = self.sym[m]
                    if "static" in sm["modifiers"] or "private" in sm["modifiers"]:
                        continue
                    n = len(sm["params"])
                    for b in chain:
                        cands = [x for x in self.methods[b].get(name, ()) if len(self.sym[x]["params"]) == n]
                        if cands:
                            self.g.add_edge(m, cands[0], "overrides", 1.0, sm["line"])
                            self.over[m] = cands[0]
                            break

    def link_imports(self):
        g = self.g
        for ir in self.irs:
            path, fnid = ir["path"], self.file_nid[ir["path"]]
            for imp in ir["imports"]:
                name = imp["name"]
                if imp["wildcard"] and not imp["static"]:
                    if name not in self.pkg_types and not self.types_by_fqn.get(name) and not name.startswith("java."):
                        g.add_edge(fnid, g.ext(name, "java"), "imports", 1.0, imp["line"], name + ".*")
                    continue
                tfq = name if (imp["wildcard"] or not imp["static"]) else name.rpartition(".")[0]
                t = self.pick(self.types_by_fqn.get(tfq), path)
                if t is not None:
                    g.add_edge(fnid, t, "imports", 1.0, imp["line"])
                else:
                    self._emit(fnid, ("ext", tfq), "imports", 1.0, imp["line"], "")

    # ================================================================== member lookup
    def find_field(self, tnid, name):
        for t in [tnid] + self.all_supers(tnid):
            f = self.fields[t].get(name) if t in self.fields else None
            if f is not None:
                return f
        return None

    def _arity_ok(self, m, nargs):
        if nargs is None:
            return True
        ps = self.sym[m]["params"]
        if ps and ps[-1]["type"].get("varargs"):
            return nargs >= len(ps) - 1
        return len(ps) == nargs

    def find_methods(self, tnid, name, nargs):
        for t in [tnid] + self.all_supers(tnid):
            ms = self.methods[t].get(name) if t in self.methods else None
            if ms:
                exact = [m for m in ms if self._arity_ok(m, nargs)]
                return (exact, True) if exact else (list(ms), False)
        return [], False

    def accessor_field(self, tnid, name, nargs):
        """Record accessors and Lombok-style getters/setters that have no explicit method."""
        if nargs == 0:
            if self.sym[tnid]["kind"] == "record":
                f = self.find_field(tnid, name)
                if f is not None:
                    return f
            for pre in ("get", "is"):
                if name.startswith(pre) and len(name) > len(pre):
                    f = self.find_field(tnid, name[len(pre)].lower() + name[len(pre) + 1:])
                    if f is not None:
                        return f
        elif nargs == 1 and name.startswith("set") and len(name) > 3:
            return self.find_field(tnid, name[3].lower() + name[4:])
        return None

    # ================================================================== expression typing
    def _touch(self, nid, conf):
        if self._touched is not None:
            self._touched.append((nid, conf))

    def ctx_for(self, nid):
        s = self.sym[nid]
        tnid = nid if s["kind"] in TYPE_KINDS else self.parent[nid]
        return _Ctx(self.path_of[nid], tnid, s.get("locals") or {}, frozenset(s.get("bound") or ()),
                    self.tparams_of(nid))

    def jt(self, e, ctx, depth=0):
        if not e or depth > 16:
            return None
        k = e[0]
        if k == "n":
            return self.jt_name(e[1], ctx, depth)
        if k == "this":
            return JV("obj", ("repo", ctx.tnid)) if ctx.tnid is not None else None
        if k == "super":
            for T, args, kind in self.supers.get(ctx.tnid, ()):
                if kind == "inherits":
                    return JV("obj", T, args)
            return None
        if k == "a":
            o = self.jt(e[1], ctx, depth + 1)
            if o is None:
                d = _dotted(e)
                if d and d.rsplit(".", 1)[-1][:1].isupper():
                    T = self.rt(d, ctx.tnid, ctx.path, ctx.tparams)
                    if T is not None and (T[0] == "repo" or d[:1].islower()):
                        return JV("typ", T)
                return None
            return self.jt_member(o, e[2])
        if k == "c":
            return self.resolve_call(e, ctx, depth)[1]
        if k in ("new", "cast"):
            r = self.rty(java_type(e[1]), ctx.tnid, ctx.path, ctx.tparams)
            return JV("obj", r[0], r[1]) if r is not None else None
        if k == "idx":
            return self.jt(e[1], ctx, depth + 1)
        if k == "lit" and e[1] == "String":
            return JV("obj", ("ext", "java.lang.String"))
        return None

    def jt_name(self, name, ctx, depth):
        info = ctx.locals.get(name)
        if info is not None:
            return self.jt_local(info, ctx, depth)
        if name in ctx.bound:
            return None
        t = ctx.tnid
        while t is not None:
            f = self.find_field(t, name)
            if f is not None:
                self._touch(f, 1.0)
                ft = self.ftype.get(f)
                return JV("obj", ft[0], ft[1]) if ft else None
            t = self.outer(t)
        tfq = self.fc[ctx.path]["static_single"].get(name)
        if tfq:
            tn = self.pick(self.types_by_fqn.get(tfq), ctx.path)
            f = self.find_field(tn, name) if tn is not None else None
            if f is not None:
                self._touch(f, 1.0)
                ft = self.ftype.get(f)
                return JV("obj", ft[0], ft[1]) if ft else None
        if name[:1].isupper():
            T = self.rt(name, ctx.tnid, ctx.path, ctx.tparams)
            if T is not None:
                return JV("typ", T)
        return None

    def jt_local(self, info, ctx, depth):
        if "type" in info:
            r = self.rty(info["type"], ctx.tnid, ctx.path, ctx.tparams)
            return JV("obj", r[0], r[1]) if r is not None else None
        key = id(info)
        if key in self._busy or depth > 16:
            return None
        self._busy.add(key)
        saved, self._touched = self._touched, None
        try:
            if "expr" in info:
                v = self.jt(info["expr"], ctx, depth + 1)
                if v is not None and v.kind == "obj":
                    return JV("obj", v.T, v.args, v.conf * INFERRED_TYPE)
            elif "elem_of" in info:
                v = self.jt(info["elem_of"], ctx, depth + 1)
                if v is not None and v.args and v.args[0] is not None:
                    a = v.args[0]
                    return JV("obj", a[0], a[1], v.conf * INFERRED_TYPE)
            return None
        finally:
            self._busy.discard(key)
            self._touched = saved

    def jt_member(self, o, name):
        T = o.T
        if T is None or T[0] != "repo":
            return None
        f = self.find_field(T[1], name)
        if f is not None:
            self._touch(f, o.conf)
            ft = self.ftype.get(f)
            return JV("obj", ft[0], ft[1], o.conf) if ft else None
        n = self.nested.get(T[1], {}).get(name)
        if n is not None:
            return JV("typ", ("repo", n), None, o.conf)
        return None

    # ================================================================== calls
    def _m_edges(self, ms, exact, conf):
        if exact and len(ms) == 1:
            return [(ms[0], "calls", conf, "")]
        return [(m, "calls", conf * INFERRED_TYPE, "overload") for m in ms]

    def _ctor_edges(self, T, nargs, conf):
        if T[0] != "repo":
            return [(("ext", T[1]), "calls", conf, "new")]
        out = [(T[1], "calls", conf, "new")]
        out += [(c, "calls", conf, "") for c in self.ctors.get(T[1], ()) if self._arity_ok(c, nargs)]
        return out

    def _ret(self, m, conf):
        rt = self.rtype.get(m)
        return JV("obj", rt[0], rt[1], conf) if rt else None

    def _by_name(self, name, nargs):
        if name in GENERIC_METHODS:
            return []
        cands = [m for m in self.method_index.get(name, ()) if self._arity_ok(m, nargs)]
        families = []
        for c in cands:
            seen = set()
            while c in self.over and c not in seen:
                seen.add(c)
                c = self.over[c]
            if c not in families:
                families.append(c)
        if len(families) == 1:
            return [(families[0], "calls", BY_NAME, "by-name")]
        if 1 < len(families) <= 4:
            return [(c, "calls", AMBIGUOUS, "ambiguous") for c in families]
        return []

    def _repo_result(self, name, ext, conf):
        """Spring Data style: methods inherited from a generic external repository interface."""
        ent = next((a[0] for _f, a in ext if a and a[0] is not None and a[0][0][0] == "repo"), None)
        if ent is None:
            return None
        c = conf * INFERRED_TYPE
        if name in ("findById", "findOne"):
            return JV("obj", ("ext", "java.util.Optional"), [ent], c)
        if name in ("save", "saveAndFlush", "getById", "getOne", "getReferenceById"):
            return JV("obj", ent[0], ent[1], c)
        if name.startswith("findAll") or name == "saveAll":
            return JV("obj", ("ext", "java.util.List"), [ent], c)
        return None

    def _ext_result(self, o, name):
        if not o.args:
            return None
        if name in PASS_THROUGH:
            return JV("obj", o.T, o.args, o.conf * INFERRED_TYPE)
        if name in ELEMENT and o.args[-1] is not None:
            a = o.args[-1]
            return JV("obj", a[0], a[1], o.conf * INFERRED_TYPE)
        return None

    def resolve_call(self, e, ctx, depth=0):
        """Return (edges, result type). edges: [(node id | ("ext", fqn), kind, conf, detail)]."""
        fn, nargs = e[1], e[2]
        if fn[0] == "n":
            name = fn[1]
            if name == "<this>":
                return self._ctor_edges(("repo", ctx.tnid), nargs, 1.0)[1:], None
            if name == "<super>":
                for T, _a, kind in self.supers.get(ctx.tnid, ()):
                    if kind == "inherits":
                        return self._ctor_edges(T, nargs, 1.0), None
                return [], None
            t = ctx.tnid
            while t is not None:
                ms, exact = self.find_methods(t, name, nargs)
                if ms:
                    return self._m_edges(ms, exact, 1.0), self._ret(ms[0], 1.0)
                t = self.outer(t)
            fc = self.fc[ctx.path]
            tf = fc["static_single"].get(name)
            ext_cands = []
            for tfq in ([tf] if tf else fc["static_ondemand"]):
                tn = self.pick(self.types_by_fqn.get(tfq), ctx.path)
                if tn is not None:
                    ms, exact = self.find_methods(tn, name, nargs)
                    if ms:
                        return self._m_edges(ms, exact, 1.0), self._ret(ms[0], 1.0)
                else:
                    ext_cands.append(tfq)
            if tf and ext_cands:
                return [(("ext", tf), "calls", 1.0, name)], None
            t = ctx.tnid
            while t is not None:
                ex = self.ext_supers(t)
                if ex:
                    return [(("ext", ex[0][0]), "calls", INFERRED_TYPE, name)], None
                t = self.outer(t)
            if len(ext_cands) == 1:
                return [(("ext", ext_cands[0]), "calls", INFERRED_TYPE, name)], None
            return [], None
        if fn[0] != "a":
            return [], None
        name = fn[2]
        o = self.jt(fn[1], ctx, depth + 1)
        if o is None or o.T is None:
            return self._by_name(name, nargs), None
        T, conf = o.T, o.conf
        if T[0] != "repo":
            return [(("ext", T[1]), "calls", conf, name)], self._ext_result(o, name)
        ms, exact = self.find_methods(T[1], name, nargs)
        if ms:
            return self._m_edges(ms, exact, conf), self._ret(ms[0], conf)
        f = self.accessor_field(T[1], name, nargs)
        if f is not None:
            ft = self.ftype.get(f)
            res = JV("obj", ft[0], ft[1], conf) if ft and not name.startswith("set") else None
            return [(f, "uses", conf * INFERRED_TYPE, "accessor")], res
        ex = self.ext_supers(T[1])
        if ex:
            return ([(T[1], "calls", conf * INFERRED_TYPE, "inherited:" + name), (("ext", ex[0][0]), "calls", conf, name)],
                    self._repo_result(name, ex, conf))
        return [(T[1], "uses", conf * 0.6, "?" + name)], None

    # ================================================================== edges from references
    def _emit(self, src, dst, kind, conf, line, detail):
        g = self.g
        if isinstance(dst, tuple):
            name = java_external(dst[1])
            if name is None:
                return
            cls = dst[1].rsplit(".", 1)[-1]
            g.add_edge(src, g.ext(name, "java"), kind, conf, line, ("%s.%s" % (cls, detail) if detail else cls)[:80])
        else:
            g.add_edge(src, dst, kind, conf, line, detail)

    def link_refs(self):
        g = self.g
        for nid, s in list(self.sym.items()):
            if not s["refs"]:
                continue
            ctx = self.ctx_for(nid)
            for r in s["refs"]:
                k, line = r["k"], r["line"]
                if k == "type":
                    for nm in r["names"]:
                        T = self.rt(nm, ctx.tnid, ctx.path, ctx.tparams)
                        if T is not None and T[0] == "repo":
                            g.add_edge(nid, T[1], "type", 1.0, line)
                    continue
                if k == "http":
                    g.pending_http.append((nid, r["m"], r["p"], line))
                    continue
                self._touched = []
                edges = []
                try:
                    if k == "call":
                        e = r["e"]
                        if e[0] == "new":
                            rr = self.rty(java_type(e[1]), ctx.tnid, ctx.path, ctx.tparams)
                            edges = self._ctor_edges(rr[0], e[2], 1.0) if rr is not None else []
                        else:
                            edges = self.resolve_call(e, ctx)[0]
                    elif k == "ref":
                        self.jt(r["e"], ctx)
                    elif k == "mref":
                        o = self.jt(r["e"], ctx)
                        if o is not None and o.T is not None:
                            if o.T[0] != "repo":
                                edges = [(("ext", o.T[1]), "uses", o.conf, r["name"])]
                            elif r["name"] == "new":
                                edges = self._ctor_edges(o.T, None, o.conf * INFERRED_TYPE)
                            else:
                                ms, _ = self.find_methods(o.T[1], r["name"], None)
                                edges = [(m, "calls", o.conf * INFERRED_TYPE, "method-ref") for m in ms]
                                if not ms:
                                    f = self.accessor_field(o.T[1], r["name"], 0)
                                    if f is not None:
                                        edges = [(f, "uses", o.conf * INFERRED_TYPE, "accessor")]
                    touched = self._touched
                finally:
                    self._touched = None
                final = {d for d, _k, _c, _d in edges if not isinstance(d, tuple)}
                for dst, kind, conf, detail in edges:
                    self._emit(nid, dst, kind, conf, line, detail)
                for t, c in touched:
                    if t not in final:
                        g.add_edge(nid, t, "uses", c, line)

    # ================================================================== tags
    def tag(self):
        g = self.g
        for nid, s in self.sym.items():
            node = g.nodes[nid]
            k = s["kind"]
            annos = {a["name"]: a for a in s["decorators"]}
            if annos:
                node.meta["annotations"] = list(annos)
            if s["modifiers"]:
                node.meta["modifiers"] = s["modifiers"]
            if k in ("method", "constructor"):
                node.meta["params"] = [
                    [p["name"], p["type"]["text"]] + (["".join("@" + a["name"] for a in p["annos"])] if p.get("annos") else [])
                    for p in s["params"]]
                if s.get("returns"):
                    node.meta["returns"] = s["returns"]["text"]
                self._tag_method(nid, node, s, annos)
            elif k in TYPE_KINDS:
                self._tag_type(nid, node, s, annos)
            elif s.get("type"):
                node.meta["type"] = s["type"]["text"]

    @staticmethod
    def _anno_path(a):
        if a is None:
            return ""
        return _first(a.get("arg0")) or _first(a["kw"].get("value")) or _first(a["kw"].get("path")) or ""

    def _tag_method(self, nid, node, s, annos):
        owner = self.parent.get(nid)
        oannos = {a["name"]: a for a in self.sym[owner]["decorators"]} if owner is not None else {}
        for an, verb in HTTP_MAPPINGS.items():
            a = annos.get(an)
            if a is None:
                continue
            if verb == "ANY":
                m = _first(a["kw"].get("method"))
                if m:
                    verb = m.rsplit(".", 1)[-1].upper()
            node.tags.add("entry:http")
            node.meta["route"] = {"method": verb,
                                  "path": _norm_path(self._anno_path(oannos.get("RequestMapping")) + "/" + self._anno_path(a))}
        jax = [v for v in JAXRS if v in annos]
        if jax:
            node.tags.add("entry:http")
            node.meta["route"] = {"method": jax[0],
                                  "path": _norm_path(self._anno_path(oannos.get("Path")) + "/" + self._anno_path(annos.get("Path")))}
        if "Scheduled" in annos or "Schedules" in annos:
            node.tags.add("entry:scheduled")
        if set(annos) & LISTENERS:
            node.tags.add("entry:listener")
        if set(annos) & TEST_ANNOS:
            node.tags.add("test")
        if (s["name"] == "main" and "static" in s["modifiers"] and len(s["params"]) == 1
                and s["params"][0]["type"]["text"].startswith("String")):
            node.tags.add("entry:main")

    def _tag_type(self, nid, node, s, annos):
        names = set(annos)
        kind = None
        if names & ENTITY_ANNOS:
            kind = "entity"
        elif s["kind"] == "record":
            kind = "record"
        elif names & DTO_ANNOS or s["name"].endswith(DTO_SUFFIXES):
            kind = "dto"
        elif s["kind"] == "enum":
            kind = "enum"
        if kind is None:
            for st in self.all_supers(nid):          # e.g. Owner extends Person extends BaseEntity
                if {a["name"] for a in self.sym[st]["decorators"]} & ENTITY_ANNOS:
                    kind = "entity"
                    break
        if kind:
            node.tags.add("model:" + kind)
        for an, role in ROLE_ANNOS.items():
            if an in names:
                node.tags.add("role:" + role)
        if s["kind"] == "interface" and any(f.rsplit(".", 1)[-1].endswith("Repository") for f, _a in self.ext_supers(nid)):
            node.tags.add("role:repository")
        fields = [[self.g.nodes[f].name, (self.sym[f].get("type") or {}).get("text", "")]
                  for f in self.fields.get(nid, {}).values() if "static" not in self.sym[f]["modifiers"]]
        if fields:
            node.meta["fields"] = fields[:60]
