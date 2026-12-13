"""Java source -> file IR, using tree-sitter (imported lazily so Python-only use needs no extra deps).

Expression encoding (nested lists), shared in spirit with the Python extractor:
    ["n", name]  ["a", expr, field]  ["c", fn_expr, nargs]  ["new", type_text, nargs]
    ["this"]  ["super"]  ["cast", type_text, expr]  ["idx", expr]  ["lit", kind]  ["?"]
"""
from __future__ import annotations

from ..typeparse import java_short, java_type

_PARSER = None

TYPE_DECLS = {
    "class_declaration": "class", "interface_declaration": "interface", "enum_declaration": "enum",
    "record_declaration": "record", "annotation_type_declaration": "annotation",
}
TYPE_NODES = {
    "type_identifier", "scoped_type_identifier", "generic_type", "array_type", "integral_type",
    "floating_point_type", "boolean_type", "void_type", "annotated_type",
}
COMMENTS = {"line_comment", "block_comment"}
# call names that carry a URL as first argument (MockMvc, RestAssured, TestRestTemplate, WebTestClient)
HTTP_CALLS = {
    "get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE", "patch": "PATCH",
    "getForObject": "GET", "getForEntity": "GET", "postForObject": "POST", "postForEntity": "POST",
    "uri": "ANY",
}


def _parser():
    global _PARSER
    if _PARSER is None:
        import tree_sitter_java as tsj
        from tree_sitter import Language, Parser

        try:
            lang = Language(tsj.language())
        except TypeError:  # tree-sitter < 0.22
            lang = Language(tsj.language(), "java")
        try:
            _PARSER = Parser(lang)
        except TypeError:  # tree-sitter < 0.23
            p = Parser()
            p.set_language(lang)
            _PARSER = p
    return _PARSER


def available() -> bool:
    try:
        _parser()
        return True
    except Exception:
        return False


def _t(n) -> str:
    return n.text.decode("utf8", "replace")


def _line(n) -> int:
    return n.start_point[0] + 1


class _Scope:
    __slots__ = ("sym", "bound")

    def __init__(self, sym):
        self.sym = sym
        self.bound = set()


class _Ex:
    def __init__(self, path):
        self.path = path
        self.package = ""
        self.imports = []
        self.symbols = []
        self._locals = set()
        self._seen = {}
        self._h = {
            "method_invocation": self.h_call,
            "object_creation_expression": self.h_new,
            "explicit_constructor_invocation": self.h_ctor_call,
            "field_access": self.h_field,
            "identifier": self.h_ident,
            "local_variable_declaration": self.h_local,
            "field_declaration": self.h_local,          # inside anonymous / local classes
            "enhanced_for_statement": self.h_efor,
            "catch_clause": self.h_catch,
            "resource": self.h_resource,
            "lambda_expression": self.h_lambda,
            "instanceof_expression": self.h_instanceof,
            "cast_expression": self.h_cast,
            "method_reference": self.h_mref,
            "class_literal": self.h_classlit,
            "method_declaration": self.h_inner_method,   # inside anonymous / local classes
            "constructor_declaration": self.h_inner_method,
            "marker_annotation": self.h_skip, "annotation": self.h_skip,
            "string_literal": self.h_skip, "line_comment": self.h_skip, "block_comment": self.h_skip,
            "this": self.h_skip, "super": self.h_skip,
            "element_value_pair": self.h_pair,
        }
        for t in TYPE_NODES:
            self._h[t] = self.h_type

    # ------------------------------------------------------------------ symbols
    def _new(self, kind, name, local, parent, node):
        if local in self._locals:
            i = 2
            while "%s#%d" % (local, i) in self._locals:
                i += 1
            local = "%s#%d" % (local, i)
        self._locals.add(local)
        sym = {
            "kind": kind, "name": name, "local": local, "parent": parent,
            "line": _line(node), "end_line": node.end_point[0] + 1,
            "params": [], "returns": None, "bases": [], "implements": [], "decorators": [],
            "modifiers": [], "typeparams": [], "doc": None, "type": None, "init": None,
            "locals": {}, "bound": [], "refs": [],
        }
        self._seen[id(sym)] = set()
        self.symbols.append(sym)
        return sym

    def _ref(self, sym, ref):
        key = (ref["k"], repr(ref.get("e")), ref.get("p"), ref.get("name"), tuple(ref.get("names", ())))
        seen = self._seen[id(sym)]
        if key in seen:
            return
        seen.add(key)
        sym["refs"].append(ref)

    def _type_ref(self, sym, node):
        names = java_type(_t(node))["names"]
        if names:
            self._ref(sym, {"k": "type", "names": names, "line": _line(node)})

    # ------------------------------------------------------------------ file level
    def run(self, root):
        for c in root.named_children:
            t = c.type
            if t == "package_declaration":
                for k in c.named_children:
                    if k.type in ("scoped_identifier", "identifier"):
                        self.package = _t(k)
            elif t == "import_declaration":
                name = next((_t(k) for k in c.named_children if k.type in ("scoped_identifier", "identifier")), "")
                if name:
                    self.imports.append({
                        "name": name,
                        "static": any(k.type == "static" for k in c.children),
                        "wildcard": any(k.type == "asterisk" for k in c.children),
                        "line": _line(c),
                    })
            elif t in TYPE_DECLS:
                self._type_decl(c, None)

    def ir(self):
        return {"path": self.path, "lang": "java", "package": self.package,
                "imports": self.imports, "symbols": self.symbols}

    # ------------------------------------------------------------------ declarations
    def _annos_of(self, n, sym=None):
        mods, annos = [], []
        m = next((c for c in n.children if c.type == "modifiers"), None)
        if m is not None:
            for c in m.children:
                if c.type in ("marker_annotation", "annotation"):
                    annos.append(self._anno(c, sym))
                elif c.type not in COMMENTS:
                    mods.append(_t(c))
        return mods, annos

    def _anno(self, c, sym):
        nm = c.child_by_field_name("name")
        full = _t(nm) if nm is not None else ""
        info = {"name": full.rsplit(".", 1)[-1], "arg0": None, "kw": {}}
        args = c.child_by_field_name("arguments")
        if args is not None:
            for a in args.named_children:
                if a.type == "element_value_pair":
                    k, v = a.child_by_field_name("key"), a.child_by_field_name("value")
                    if k is not None and v is not None:
                        info["kw"][_t(k)] = self._aval(v)
                elif a.type not in COMMENTS:
                    info["arg0"] = self._aval(a)
            if sym is not None:      # class literals / constants used inside the annotation
                self._walk_children(args, _Scope(sym))
        if sym is not None and full:
            self._ref(sym, {"k": "type", "names": [full], "line": _line(c)})
        return info

    def _aval(self, v):
        if v.type == "string_literal":
            return self._strlit(v)
        if v.type == "element_value_array_initializer":
            return [self._aval(x) for x in v.named_children if x.type not in COMMENTS]
        return _t(v)[:80]

    @staticmethod
    def _strlit(n):
        parts = [_t(c) for c in n.named_children if c.type in ("string_fragment", "escape_sequence",
                                                                 "multiline_string_fragment")]
        if parts:
            return "".join(parts)
        return _t(n).strip('"')

    def _javadoc(self, n):
        p = n.prev_sibling
        if p is None or p.type != "block_comment":
            return None
        text = _t(p)
        if not text.startswith("/**"):
            return None
        for ln in text[3:-2].splitlines():
            ln = ln.strip().lstrip("*").strip()
            if ln and not ln.startswith("@"):
                return ln[:200]
        return None

    @staticmethod
    def _typeparams(n):
        tp = n.child_by_field_name("type_parameters")
        out = []
        if tp is not None:
            for c in tp.named_children:
                if c.type == "type_parameter" and c.named_child_count:
                    first = next((k for k in c.named_children if k.type in ("type_identifier", "identifier")), None)
                    if first is not None:
                        out.append(_t(first))
        return out

    def _type_decl(self, n, parent):
        nm = n.child_by_field_name("name")
        if nm is None:
            return
        name = _t(nm)
        local = "%s.%s" % (parent["local"], name) if parent else name
        sym = self._new(TYPE_DECLS[n.type], name, local, parent["local"] if parent else None, n)
        sym["modifiers"], sym["decorators"] = self._annos_of(n, sym)
        sym["typeparams"] = self._typeparams(n)
        sym["doc"] = self._javadoc(n)
        sup = n.child_by_field_name("superclass")
        if sup is not None:
            for c in sup.named_children:
                if c.type in TYPE_NODES:
                    sym["bases"].append(java_type(_t(c)))
                    self._type_ref(sym, c)
        for c in n.children:
            target = None
            if c.type == "super_interfaces":
                target = "implements"
            elif c.type == "extends_interfaces":
                target = "bases"
            if target:
                for tl in c.named_children:
                    kids = tl.named_children if tl.type == "type_list" else [tl]
                    for k in kids:
                        if k.type in TYPE_NODES:
                            sym[target].append(java_type(_t(k)))
                            self._type_ref(sym, k)
        if n.type == "record_declaration":
            for p in self._params(n.child_by_field_name("parameters")):
                f = self._new("field", p["name"], "%s.%s" % (local, p["name"]), local, n)
                f["type"] = p["type"]
                f["modifiers"] = ["record_component", "final"]
                sym["params"].append(p)
        body = n.child_by_field_name("body")
        if body is not None:
            self._type_body(body, sym)

    def _type_body(self, body, sym):
        csc = _Scope(sym)
        for c in body.named_children:
            t = c.type
            if t in ("field_declaration", "constant_declaration"):
                self._field_decl(c, sym)
            elif t in ("method_declaration", "annotation_type_element_declaration"):
                self._method(c, sym, "method")
            elif t in ("constructor_declaration", "compact_constructor_declaration"):
                self._method(c, sym, "constructor")
            elif t in TYPE_DECLS:
                self._type_decl(c, sym)
            elif t == "enum_constant":
                self._enum_const(c, sym)
            elif t == "enum_body_declarations":
                self._type_body(c, sym)
            elif t in ("static_initializer", "block"):
                self._walk(c, csc)

    def _field_decl(self, n, cls):
        ty = n.child_by_field_name("type")
        doc = self._javadoc(n)
        mods = annos = None
        for d in n.children_by_field_name("declarator"):
            nm = d.child_by_field_name("name")
            if nm is None:
                continue
            name = _t(nm)
            f = self._new("field", name, "%s.%s" % (cls["local"], name), cls["local"], n)
            if mods is None:
                mods, annos = self._annos_of(n, f)
            text = (_t(ty) if ty is not None else "") + ("[]" if d.child_by_field_name("dimensions") is not None else "")
            f["modifiers"], f["decorators"], f["doc"] = list(mods), annos, doc
            f["type"] = java_type(text) if text else None
            if ty is not None:
                self._type_ref(f, ty)
            val = d.child_by_field_name("value")
            if val is not None:
                e = self._expr_of(val)
                if e[0] != "?":
                    f["init"] = e
                self._walk(val, _Scope(f))

    def _enum_const(self, c, cls):
        nm = c.child_by_field_name("name")
        if nm is None:
            return
        name = _t(nm)
        f = self._new("field", name, "%s.%s" % (cls["local"], name), cls["local"], c)
        f["type"] = java_type(cls["name"])
        f["modifiers"] = ["enum_constant", "static", "final"]
        sc = _Scope(f)
        for k in c.named_children:
            if k.type in ("argument_list", "class_body"):
                self._walk_children(k, sc)

    def _params(self, pn):
        out = []
        if pn is None:
            return out
        for p in pn.named_children:
            if p.type == "formal_parameter":
                ty, nm = p.child_by_field_name("type"), p.child_by_field_name("name")
                text = _t(ty) if ty is not None else ""
                if p.child_by_field_name("dimensions") is not None:
                    text += "[]"
                varargs = False
            elif p.type == "spread_parameter":
                ty = next((c for c in p.named_children if c.type in TYPE_NODES), None)
                vd = next((c for c in p.named_children if c.type == "variable_declarator"), None)
                nm = vd.child_by_field_name("name") if vd is not None else None
                text = (_t(ty) if ty is not None else "") + "..."
                varargs = True
            else:
                continue
            if nm is None:
                continue
            _, annos = self._annos_of(p)
            tyir = java_type(text)
            if varargs:
                tyir["varargs"] = True
            entry = {"name": _t(nm), "type": tyir}
            if annos:
                entry["annos"] = [{"name": a["name"], "arg0": a["arg0"]} for a in annos]
            out.append(entry)
        return out

    def _method(self, n, cls, kind):
        nm = n.child_by_field_name("name")
        if nm is None:
            return
        name = _t(nm)
        params = self._params(n.child_by_field_name("parameters"))
        sig = ",".join(java_short(p["type"]["text"]) for p in params)
        if kind == "constructor":
            local = "%s.<init>(%s)" % (cls["local"], sig)
            name = "<init>"
        else:
            local = "%s.%s(%s)" % (cls["local"], name, sig)
        sym = self._new(kind, name, local, cls["local"], n)
        sym["modifiers"], sym["decorators"] = self._annos_of(n, sym)
        sym["typeparams"] = self._typeparams(n)
        sym["params"] = params
        sym["doc"] = self._javadoc(n)
        rt = n.child_by_field_name("type")
        if rt is not None:
            sym["returns"] = java_type(_t(rt))
            self._type_ref(sym, rt)
        sc = _Scope(sym)
        self._bind_params(n, sc, params)
        for c in n.children:
            if c.type == "throws":
                for k in c.named_children:
                    if k.type in TYPE_NODES:
                        self._type_ref(sym, k)
        body = n.child_by_field_name("body")
        if body is not None:
            self._walk(body, sc)
        self._finish(sym, sc)

    def _bind_params(self, n, sc, params):
        for p in params:
            sc.bound.add(p["name"])
            if p["type"]["main"] and p["name"] not in sc.sym["locals"]:
                sc.sym["locals"][p["name"]] = {"type": p["type"]}
        pn = n.child_by_field_name("parameters")
        if pn is not None:
            for p in pn.named_children:
                for k in p.named_children:
                    if k.type in TYPE_NODES:
                        self._type_ref(sc.sym, k)

    def _finish(self, sym, sc):
        """Drop references to plain locals; keep field chains rooted at typed locals/params."""
        sym["bound"] = sorted(sc.bound)
        keep = []
        for r in sym["refs"]:
            if r["k"] == "ref":
                e = r["e"]
                root = e
                while root[0] in ("a", "idx"):
                    root = root[1]
                if root[0] == "n" and root[1] in sc.bound:
                    if e[0] != "a" or root[1] not in sym["locals"]:
                        continue
            keep.append(r)
        sym["refs"] = keep

    # ------------------------------------------------------------------ bodies
    def _walk(self, n, sc):
        h = self._h.get(n.type)
        if h is not None:
            h(n, sc)
        else:
            for c in n.named_children:
                self._walk(c, sc)

    def _walk_children(self, n, sc):
        for c in n.named_children:
            self._walk(c, sc)

    def _walk_root(self, obj, sc):
        """For a receiver chain a.b.c, only descend into a non-trivial root (a call, a cast, ...)."""
        while obj is not None and obj.type == "field_access":
            obj = obj.child_by_field_name("object")
        if obj is not None and obj.type not in ("identifier", "this", "super"):
            self._walk(obj, sc)

    @staticmethod
    def _nargs(args):
        return len([a for a in args.named_children if a.type not in COMMENTS]) if args is not None else 0

    def _expr_of(self, n, depth=0):
        if n is None or depth > 14:
            return ["?"]
        t = n.type
        if t == "identifier":
            return ["n", _t(n)]
        if t == "field_access":
            f = n.child_by_field_name("field")
            return ["a", self._expr_of(n.child_by_field_name("object"), depth + 1), _t(f) if f is not None else ""]
        if t == "method_invocation":
            o, nm = n.child_by_field_name("object"), n.child_by_field_name("name")
            name = _t(nm) if nm is not None else ""
            fn = ["a", self._expr_of(o, depth + 1), name] if o is not None else ["n", name]
            return ["c", fn, self._nargs(n.child_by_field_name("arguments"))]
        if t == "object_creation_expression":
            ty = n.child_by_field_name("type")
            return ["new", _t(ty) if ty is not None else "", self._nargs(n.child_by_field_name("arguments"))]
        if t == "this":
            return ["this"]
        if t == "super":
            return ["super"]
        if t == "string_literal":
            return ["lit", "String"]
        if t == "parenthesized_expression":
            inner = next((c for c in n.named_children if c.type not in COMMENTS), None)
            return self._expr_of(inner, depth + 1)
        if t == "cast_expression":
            ty = n.child_by_field_name("type")
            return ["cast", _t(ty) if ty is not None else "", self._expr_of(n.child_by_field_name("value"), depth + 1)]
        if t == "ternary_expression":
            return self._expr_of(n.child_by_field_name("consequence"), depth + 1)
        if t == "array_access":
            return ["idx", self._expr_of(n.child_by_field_name("array"), depth + 1)]
        if t == "assignment_expression":
            return self._expr_of(n.child_by_field_name("left"), depth + 1)
        if t == "scoped_identifier":
            parts = _t(n).split(".")
            e = ["n", parts[0]]
            for p in parts[1:]:
                e = ["a", e, p]
            return e
        return ["?"]

    def h_skip(self, n, sc):
        return

    def h_pair(self, n, sc):
        v = n.child_by_field_name("value")      # @Anno(key = value): the key is not a reference
        if v is not None:
            self._walk(v, sc)

    def h_type(self, n, sc):
        self._type_ref(sc.sym, n)

    def h_call(self, n, sc):
        obj, nm, args = n.child_by_field_name("object"), n.child_by_field_name("name"), n.child_by_field_name("arguments")
        if nm is None:
            return self._walk_children(n, sc)
        name = _t(nm)
        self._ref(sc.sym, {"k": "call", "e": self._expr_of(n), "line": _line(n)})
        verb = HTTP_CALLS.get(name)
        if verb and args is not None:
            first = next((a for a in args.named_children if a.type not in COMMENTS), None)
            if first is not None and first.type == "string_literal":
                p = self._strlit(first)
                if p.startswith(("/", "http")):
                    self._ref(sc.sym, {"k": "http", "m": verb, "p": p[:200], "line": _line(n)})
        if obj is not None:
            self._walk_root(obj, sc)
        ta = n.child_by_field_name("type_arguments")
        if ta is not None:
            self._walk_children(ta, sc)
        if args is not None:
            self._walk_children(args, sc)

    def h_new(self, n, sc):
        ty, args = n.child_by_field_name("type"), n.child_by_field_name("arguments")
        self._ref(sc.sym, {"k": "call", "e": ["new", _t(ty) if ty is not None else "", self._nargs(args)], "line": _line(n)})
        if ty is not None:
            self._type_ref(sc.sym, ty)
        if args is not None:
            self._walk_children(args, sc)
        for c in n.named_children:
            if c.type == "class_body":      # anonymous class: its code belongs to the enclosing symbol
                self._walk_children(c, sc)

    def h_ctor_call(self, n, sc):
        ctor, args = n.child_by_field_name("constructor"), n.child_by_field_name("arguments")
        which = "<super>" if ctor is not None and ctor.type == "super" else "<this>"
        self._ref(sc.sym, {"k": "call", "e": ["c", ["n", which], self._nargs(args)], "line": _line(n)})
        if args is not None:
            self._walk_children(args, sc)

    def h_field(self, n, sc):
        self._ref(sc.sym, {"k": "ref", "e": self._expr_of(n), "line": _line(n)})
        self._walk_root(n.child_by_field_name("object"), sc)

    def h_ident(self, n, sc):
        self._ref(sc.sym, {"k": "ref", "e": ["n", _t(n)], "line": _line(n)})

    def _declare(self, sc, name, type_text, value, dims=False):
        sc.bound.add(name)
        if name in sc.sym["locals"]:
            return
        if type_text == "var":
            if value is not None:
                e = self._expr_of(value)
                if e[0] != "?":
                    sc.sym["locals"][name] = {"expr": e}
        elif type_text:
            t = java_type(type_text + ("[]" if dims else ""))
            if t["main"]:
                sc.sym["locals"][name] = {"type": t}

    def h_local(self, n, sc):
        ty = n.child_by_field_name("type")
        text = _t(ty) if ty is not None else ""
        for d in n.children_by_field_name("declarator"):
            nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
            if nm is None:
                continue
            self._declare(sc, _t(nm), text, val, d.child_by_field_name("dimensions") is not None)
            if val is not None:
                self._walk(val, sc)
        if ty is not None and text != "var":
            self._type_ref(sc.sym, ty)

    def h_efor(self, n, sc):
        ty, nm, val = n.child_by_field_name("type"), n.child_by_field_name("name"), n.child_by_field_name("value")
        text = _t(ty) if ty is not None else ""
        if nm is not None:
            name = _t(nm)
            if text == "var":
                sc.bound.add(name)
                if val is not None and name not in sc.sym["locals"]:
                    sc.sym["locals"][name] = {"elem_of": self._expr_of(val)}
            else:
                self._declare(sc, name, text, None)
        if ty is not None and text != "var":
            self._type_ref(sc.sym, ty)
        if val is not None:
            self._walk(val, sc)
        body = n.child_by_field_name("body")
        if body is not None:
            self._walk(body, sc)

    def h_catch(self, n, sc):
        for c in n.named_children:
            if c.type == "catch_formal_parameter":
                nm = c.child_by_field_name("name")
                types = []
                for k in c.named_children:
                    if k.type == "catch_type":
                        types = [x for x in k.named_children if x.type in TYPE_NODES]
                for tn in types:
                    self._type_ref(sc.sym, tn)
                if nm is not None:
                    self._declare(sc, _t(nm), _t(types[0]) if types else "", None)
            elif c.type not in COMMENTS:
                self._walk(c, sc)

    def h_resource(self, n, sc):
        ty, nm, val = n.child_by_field_name("type"), n.child_by_field_name("name"), n.child_by_field_name("value")
        if nm is not None and ty is not None:
            self._declare(sc, _t(nm), _t(ty), val)
            if _t(ty) != "var":
                self._type_ref(sc.sym, ty)
            if val is not None:
                self._walk(val, sc)
        else:
            self._walk_children(n, sc)

    def h_lambda(self, n, sc):
        params = n.child_by_field_name("parameters")
        if params is not None:
            if params.type == "identifier":
                sc.bound.add(_t(params))
            elif params.type == "inferred_parameters":
                for c in params.named_children:
                    if c.type == "identifier":
                        sc.bound.add(_t(c))
            else:
                for p in self._params(params):
                    self._declare(sc, p["name"], p["type"]["text"], None)
        body = n.child_by_field_name("body")
        if body is not None:
            self._walk(body, sc)

    def h_instanceof(self, n, sc):
        left, right, nm = n.child_by_field_name("left"), n.child_by_field_name("right"), n.child_by_field_name("name")
        if left is not None:
            self._walk(left, sc)
        if right is not None and right.type in TYPE_NODES:
            self._type_ref(sc.sym, right)
            if nm is not None:
                self._declare(sc, _t(nm), _t(right), None)
        for c in n.named_children:                      # newer grammars: `x instanceof Foo f` as a pattern
            if c.type == "type_pattern":
                tn = next((k for k in c.named_children if k.type in TYPE_NODES), None)
                idn = next((k for k in c.named_children if k.type == "identifier"), None)
                if tn is not None:
                    self._type_ref(sc.sym, tn)
                    if idn is not None:
                        self._declare(sc, _t(idn), _t(tn), None)

    def h_cast(self, n, sc):
        for c in n.children_by_field_name("type"):
            if c.type in TYPE_NODES:
                self._type_ref(sc.sym, c)
        val = n.child_by_field_name("value")
        if val is not None:
            self._walk(val, sc)

    def h_mref(self, n, sc):
        kids = [c for c in n.named_children if c.type not in COMMENTS]
        if not kids:
            return
        first = kids[0]
        name = _t(kids[-1]) if len(kids) > 1 and kids[-1].type == "identifier" else "new"
        if first.type in TYPE_NODES:
            e = ["n", java_type(_t(first))["main"] or ""]
        else:
            e = self._expr_of(first)
        self._ref(sc.sym, {"k": "mref", "e": e, "name": name, "line": _line(n)})
        self._walk_root(first, sc)

    def h_classlit(self, n, sc):
        for c in n.named_children:
            if c.type in TYPE_NODES:
                self._type_ref(sc.sym, c)

    def h_inner_method(self, n, sc):
        self._bind_params(n, sc, self._params(n.child_by_field_name("parameters")))
        body = n.child_by_field_name("body")
        if body is not None:
            self._walk(body, sc)


def extract(path: str, text: str) -> dict:
    tree = _parser().parse(text.encode("utf8"))
    ex = _Ex(path)
    ex.run(tree.root_node)
    return ex.ir()
