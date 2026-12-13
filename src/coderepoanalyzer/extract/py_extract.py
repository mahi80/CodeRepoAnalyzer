"""Python source -> file IR, using only the standard-library ``ast`` module.

The IR is a plain JSON-able dict describing what the file *declares* (symbols) and what each
symbol *refers to* (refs), with no cross-file knowledge. Resolution happens later.

Expression encoding used in refs and type inference (nested lists):
    ["n", name]            a name
    ["a", expr, attr]      attribute access
    ["c", expr, nargs]     a call
    ["sub", expr]          subscript
    ["lit", kind] / ["?"]  literal / unknown
"""
from __future__ import annotations

import ast
import builtins
import re
import warnings

from ..typeparse import py_type

HTTP_VERBS = {"get", "post", "put", "delete", "patch", "head", "options"}
ROUTE_FUNCS = {"path", "re_path", "url", "add_api_route", "add_url_rule"}
_BUILTINS = frozenset(dir(builtins))


def _unparse(node) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - defensive
        return ""


def _first_line(doc):
    if not doc:
        return None
    for ln in doc.splitlines():
        ln = ln.strip()
        if ln:
            return ln[:200]
    return None


def _strval(n, wild=False):
    """Best-effort static value of a string expression. With ``wild``, dynamic parts become '*'."""
    if isinstance(n, ast.Constant):
        return n.value if isinstance(n.value, str) else None
    if isinstance(n, ast.JoinedStr):
        out = []
        for v in n.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                out.append(v.value)
            elif wild:
                out.append("*")
            else:
                return None
        return "".join(out)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        left, right = _strval(n.left, wild), _strval(n.right, wild)
        if left is None and right is None:
            return None
        if not wild and (left is None or right is None):
            return None
        return (left if left is not None else "*") + (right if right is not None else "*")
    if wild and isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod):
        base = _strval(n.left, wild)
        return re.sub(r"%[sdrif]", "*", base) if base is not None else None
    if wild and isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format":
        base = _strval(n.func.value, wild)
        return re.sub(r"\{[^{}]*\}", "*", base) if base is not None else None
    return None


def _lit(v):
    """Simple literal value of a keyword argument (used for decorator / constructor options)."""
    if isinstance(v, ast.Constant):
        return v.value if isinstance(v.value, (str, int, bool)) else None
    if isinstance(v, (ast.List, ast.Tuple, ast.Set)):
        vals = [_strval(e, True) for e in v.elts]
        return [x for x in vals if isinstance(x, str)]
    if isinstance(v, (ast.Name, ast.Attribute)):
        return _unparse(v)[:80]
    if isinstance(v, ast.JoinedStr):
        return _strval(v, True)
    return None


class _Scope:
    __slots__ = ("sym", "kind", "bound", "selfname", "self_is_cls", "cls")

    def __init__(self, sym, kind):
        self.sym = sym
        self.kind = kind          # module | class | function | expr
        self.bound = set()        # names bound locally (function scopes)
        self.selfname = None
        self.self_is_cls = False
        self.cls = None           # class symbol, for methods


class _Ex:
    def __init__(self, path, nlines):
        self.path = path
        self.symbols = []
        self.imports = []
        self.has_main = False
        self._by_local = {}
        self._fields = {}
        self._vars = {}
        self._seen = {}
        self.module = self._blank("module", "", "", None, 1, nlines)
        self._seen[id(self.module)] = set()
        self._S = {
            ast.FunctionDef: self.s_func, ast.AsyncFunctionDef: self.s_func, ast.ClassDef: self.s_class,
            ast.Import: self.s_import, ast.ImportFrom: self.s_from,
            ast.Assign: self.s_assign, ast.AnnAssign: self.s_annassign,
            ast.For: self.s_for, ast.AsyncFor: self.s_for, ast.With: self.s_with, ast.AsyncWith: self.s_with,
            ast.Try: self.s_try, ast.If: self.s_if, ast.Global: self.s_skip, ast.Nonlocal: self.s_skip,
        }
        if hasattr(ast, "TryStar"):
            self._S[ast.TryStar] = self.s_try
        self._E = {
            ast.Call: self.e_call, ast.Attribute: self.e_attr, ast.Name: self.e_name,
            ast.Lambda: self.e_lambda, ast.ListComp: self.e_comp, ast.SetComp: self.e_comp,
            ast.GeneratorExp: self.e_comp, ast.DictComp: self.e_comp, ast.NamedExpr: self.e_walrus,
            ast.Constant: self.e_skip, ast.JoinedStr: self.e_fstr,
        }

    # ------------------------------------------------------------------ symbols
    @staticmethod
    def _blank(kind, name, local, parent, line, end_line):
        return {
            "kind": kind, "name": name, "local": local, "parent": parent,
            "line": line, "end_line": end_line, "params": [], "returns": None, "bases": [],
            "decorators": [], "modifiers": [], "doc": None, "type": None, "init": None,
            "locals": {}, "bound": [], "refs": [], "self": None,
        }

    def _new(self, kind, name, parent, line, end_line):
        if parent is None or parent["kind"] == "module":
            local, par = name, None
        else:
            local, par = parent["local"] + "." + name, parent["local"]
        if local in self._by_local:
            i = 2
            while "%s#%d" % (local, i) in self._by_local:
                i += 1
            local = "%s#%d" % (local, i)
        sym = self._blank(kind, name, local, par, line, end_line)
        self._by_local[local] = sym
        self._seen[id(sym)] = set()
        self.symbols.append(sym)
        return sym

    def _ref(self, sym, ref):
        key = (ref["k"], repr(ref.get("e")), ref.get("p"), ref.get("m") if ref["k"] == "http" else None,
               tuple(ref.get("names", ())))
        seen = self._seen[id(sym)]
        if key in seen:
            return
        seen.add(key)
        sym["refs"].append(ref)

    def _type_ref(self, sym, node):
        names = py_type(_unparse(node))["names"]
        if names:
            self._ref(sym, {"k": "type", "names": names, "line": getattr(node, "lineno", sym["line"])})

    # ------------------------------------------------------------------ driver
    def run(self, tree):
        self.module["doc"] = _first_line(ast.get_docstring(tree))
        self.block(tree.body, _Scope(self.module, "module"))

    def ir(self):
        return {"path": self.path, "lang": "python", "imports": self.imports,
                "symbols": [self.module] + self.symbols, "has_main": self.has_main}

    def block(self, stmts, sc):
        for s in stmts:
            self.stmt(s, sc)

    def stmt(self, n, sc):
        h = self._S.get(type(n))
        if h is not None:
            h(n, sc)
        else:
            self.generic(n, sc)

    def expr(self, n, sc):
        h = self._E.get(type(n))
        if h is not None:
            h(n, sc)
        else:
            self.generic(n, sc)

    def generic(self, n, sc):
        for c in ast.iter_child_nodes(n):
            if isinstance(c, ast.stmt):
                self.stmt(c, sc)
            elif isinstance(c, ast.expr):
                self.expr(c, sc)
            elif isinstance(c, (ast.expr_context, ast.operator, ast.boolop, ast.unaryop, ast.cmpop)):
                continue
            else:
                self.generic(c, sc)

    # ------------------------------------------------------------------ expressions
    def expr_of(self, n, depth=0):
        if n is None or depth > 14:
            return ["?"]
        if isinstance(n, ast.Name):
            return ["n", n.id]
        if isinstance(n, ast.Attribute):
            return ["a", self.expr_of(n.value, depth + 1), n.attr]
        if isinstance(n, ast.Call):
            return ["c", self.expr_of(n.func, depth + 1), len(n.args) + len(n.keywords)]
        if isinstance(n, (ast.Await, ast.NamedExpr, ast.Starred)):
            return self.expr_of(n.value, depth + 1)
        if isinstance(n, ast.Subscript):
            return ["sub", self.expr_of(n.value, depth + 1)]
        if isinstance(n, ast.IfExp):
            return self.expr_of(n.body, depth + 1)
        if isinstance(n, ast.BoolOp) and n.values:
            return self.expr_of(n.values[-1], depth + 1)
        if isinstance(n, (ast.Constant, ast.JoinedStr)):
            return ["lit", "str" if isinstance(getattr(n, "value", ""), str) or isinstance(n, ast.JoinedStr) else "const"]
        return ["?"]

    def _chain_root(self, v, sc):
        while isinstance(v, ast.Attribute):
            v = v.value
        if not isinstance(v, ast.Name):
            self.expr(v, sc)

    def e_skip(self, n, sc):
        return

    def e_call(self, n, sc):
        self._ref(sc.sym, {"k": "call", "e": self.expr_of(n), "line": n.lineno})
        if sc.kind != "expr":           # decorators like @router.get("/x") are routes, not HTTP calls
            self._special_call(n, sc)
        f = n.func
        if isinstance(f, ast.Attribute):
            self._chain_root(f.value, sc)
        elif not isinstance(f, ast.Name):
            self.expr(f, sc)
        for a in n.args:
            self.expr(a, sc)
        for k in n.keywords:
            self.expr(k.value, sc)

    def e_attr(self, n, sc):
        self._ref(sc.sym, {"k": "ref", "e": self.expr_of(n), "line": n.lineno})
        self._chain_root(n.value, sc)

    def e_name(self, n, sc):
        if isinstance(n.ctx, ast.Load) and n.id not in _BUILTINS:
            self._ref(sc.sym, {"k": "ref", "e": ["n", n.id], "line": n.lineno})

    def e_lambda(self, n, sc):
        a = n.args
        for arg in list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs) + [x for x in (a.vararg, a.kwarg) if x]:
            sc.bound.add(arg.arg)
        for d in list(a.defaults) + [k for k in a.kw_defaults if k is not None]:
            self.expr(d, sc)
        self.expr(n.body, sc)

    def e_comp(self, n, sc):
        for g in n.generators:
            info = {"elem_of": self.expr_of(g.iter)} if isinstance(g.target, ast.Name) else None
            self._bind(g.target, sc, info)
            self.expr(g.iter, sc)
            for cond in g.ifs:
                self.expr(cond, sc)
        if isinstance(n, ast.DictComp):
            self.expr(n.key, sc)
            self.expr(n.value, sc)
        else:
            self.expr(n.elt, sc)

    def e_walrus(self, n, sc):
        if isinstance(n.target, ast.Name):
            self._bind(n.target, sc, self._typing(None, self.expr_of(n.value)))
        self.expr(n.value, sc)

    def e_fstr(self, n, sc):
        for v in n.values:
            if isinstance(v, ast.FormattedValue):
                self.expr(v.value, sc)

    def _special_call(self, n, sc):
        f = n.func
        name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
        low = name.lower()
        if isinstance(f, ast.Attribute) and low in HTTP_VERBS:
            # client.get("/owners/1") in a test, or requests.get("https://...") in app code
            url = _strval(n.args[0], True) if n.args else None
            if url is None:
                for k in n.keywords:
                    if k.arg == "url":
                        url = _strval(k.value, True)
            if url and url.startswith(("/", "*", "http")):
                self._ref(sc.sym, {"k": "http", "m": low.upper(), "p": url[:200], "line": n.lineno})
        elif name in ROUTE_FUNCS and n.args:
            # urlpatterns = [path("owners/", views.owner_list)] / router.add_api_route("/x", handler)
            p = _strval(n.args[0], True)
            if p is None:
                return
            kw = {k.arg: k.value for k in n.keywords if k.arg}
            if name == "add_url_rule":
                view = kw.get("view_func") or (n.args[2] if len(n.args) > 2 else None)
            else:
                view = n.args[1] if len(n.args) > 1 else (kw.get("endpoint") or kw.get("view"))
            if view is None:
                return
            if isinstance(view, ast.Call):
                if isinstance(view.func, ast.Attribute) and view.func.attr == "as_view":
                    view = view.func.value
                else:
                    return
            methods = _lit(kw["methods"]) if "methods" in kw else None
            self._ref(sc.sym, {"k": "route", "p": p, "e": self.expr_of(view),
                               "m": methods if isinstance(methods, list) and methods else None,
                               "line": n.lineno})

    # ------------------------------------------------------------------ binding / typing
    @staticmethod
    def _typing(tyir, init):
        if tyir and (tyir.get("main") or tyir.get("elem")):
            return {"type": tyir}
        if init and init[0] in ("c", "n", "a"):
            return {"expr": init}
        return None

    def _bind(self, target, sc, info=None):
        if isinstance(target, ast.Name):
            sc.bound.add(target.id)
            if info and sc.kind == "function" and target.id not in sc.sym["locals"]:
                sc.sym["locals"][target.id] = info
        elif isinstance(target, (ast.Tuple, ast.List)):
            for el in target.elts:
                self._bind(el, sc)
        elif isinstance(target, ast.Starred):
            self._bind(target.value, sc)
        else:
            self.expr(target, sc)

    # ------------------------------------------------------------------ statements
    def s_skip(self, n, sc):
        return

    def s_import(self, n, sc):
        for a in n.names:
            self.imports.append({"k": "import", "module": a.name, "alias": a.asname, "line": n.lineno})

    def s_from(self, n, sc):
        for a in n.names:
            self.imports.append({"k": "from", "module": n.module or "", "level": n.level or 0,
                                 "name": a.name, "alias": a.asname, "line": n.lineno})

    def s_if(self, n, sc):
        if sc.kind == "module" and isinstance(n.test, ast.Compare):
            t = _unparse(n.test)
            if "__name__" in t and "__main__" in t:
                self.has_main = True
        self.expr(n.test, sc)
        self.block(n.body, sc)
        self.block(n.orelse, sc)

    def s_for(self, n, sc):
        info = {"elem_of": self.expr_of(n.iter)} if isinstance(n.target, ast.Name) else None
        self._bind(n.target, sc, info)
        self.expr(n.iter, sc)
        self.block(n.body, sc)
        self.block(n.orelse, sc)

    def s_with(self, n, sc):
        for item in n.items:
            self.expr(item.context_expr, sc)
            if item.optional_vars is not None:
                self._bind(item.optional_vars, sc, self._typing(None, self.expr_of(item.context_expr)))
        self.block(n.body, sc)

    def s_try(self, n, sc):
        self.block(n.body, sc)
        for h in n.handlers:
            if h.type is not None:
                self._type_ref(sc.sym, h.type)
            if h.name:
                sc.bound.add(h.name)
                if sc.kind == "function" and h.type is not None and h.name not in sc.sym["locals"]:
                    first = h.type.elts[0] if isinstance(h.type, ast.Tuple) and h.type.elts else h.type
                    ty = py_type(_unparse(first))
                    if ty.get("main"):
                        sc.sym["locals"][h.name] = {"type": ty}
            self.block(h.body, sc)
        self.block(n.orelse, sc)
        self.block(n.finalbody, sc)

    def s_assign(self, n, sc):
        self._assign(n.targets, n.value, None, n, sc)

    def s_annassign(self, n, sc):
        self._assign([n.target], n.value, n.annotation, n, sc)

    def _assign(self, targets, value, ann, n, sc):
        tyir = py_type(_unparse(ann)) if ann is not None else None
        init = self.expr_of(value) if value is not None else None
        for tg in targets:
            self._assign_target(tg, value, tyir, init, n, sc)
        # A module variable or class field owns its annotation and initializer:
        #   SessionDep = Annotated[Session, Depends(get_db)]   ->  SessionDep uses get_db
        owner = None
        if len(targets) == 1 and isinstance(targets[0], ast.Name):
            if sc.kind == "module":
                owner = self._vars.get(targets[0].id)
            elif sc.kind == "class":
                owner = self._fields.get((sc.sym["local"], targets[0].id))
        if ann is not None:
            self._type_ref(owner or sc.sym, ann)
        if value is not None:
            self.expr(value, _Scope(owner, "init") if owner is not None else sc)

    def _assign_target(self, tg, value, tyir, init, n, sc):
        if isinstance(tg, ast.Name):
            if sc.kind == "function":
                self._bind(tg, sc, self._typing(tyir, init))
            elif sc.kind == "class":
                self._field(sc.sym, tg.id, tyir, init, n.lineno, getattr(n, "end_lineno", None) or n.lineno)
            elif sc.kind == "module":
                self._variable(tg.id, tyir, init, value, n)
            else:
                sc.bound.add(tg.id)
        elif isinstance(tg, (ast.Tuple, ast.List)):
            for el in tg.elts:
                self._assign_target(el, None, None, None, n, sc)
        elif isinstance(tg, ast.Starred):
            self._assign_target(tg.value, None, None, None, n, sc)
        elif isinstance(tg, ast.Attribute):
            if (sc.kind == "function" and sc.selfname and not sc.self_is_cls and sc.cls is not None
                    and isinstance(tg.value, ast.Name) and tg.value.id == sc.selfname):
                ftype, finit = tyir, init
                if ftype is None and isinstance(value, ast.Name):
                    p = sc.sym["locals"].get(value.id)      # self.repo = repo  (repo: OwnerRepo)
                    if p and "type" in p:
                        ftype, finit = p["type"], None
                self._field(sc.cls, tg.attr, ftype, finit, n.lineno, n.lineno, instance=True)
            else:
                self.expr(tg, sc)
        else:
            self.expr(tg, sc)

    def _field(self, cls, name, tyir, init, line, end_line, instance=False):
        key = (cls["local"], name)
        f = self._fields.get(key)
        if f is None:
            f = self._new("field", name, cls, line, end_line)
            self._fields[key] = f
            if instance:
                f["modifiers"].append("instance")
        if f["type"] is None and tyir is not None:
            f["type"] = tyir
        if f["init"] is None and init is not None and init[0] in ("c", "n", "a"):
            f["init"] = init

    def _variable(self, name, tyir, init, value, n):
        if name == "__all__":
            return
        v = self._vars.get(name)
        if v is None:
            v = self._new("variable", name, None, n.lineno, getattr(n, "end_lineno", None) or n.lineno)
            self._vars[name] = v
            if isinstance(value, ast.Call):
                kw = {}
                for k in value.keywords:
                    if k.arg:
                        s = _strval(k.value, True)
                        if s is not None:
                            kw[k.arg] = s[:120]
                if kw:
                    v["init_kw"] = kw
        if v["type"] is None and tyir is not None:
            v["type"] = tyir
        if v["init"] is None and init is not None and init[0] in ("c", "n", "a"):
            v["init"] = init
        # type aliases: UserId = int | None ; CurrentUser = Annotated[User, Depends(get_current_user)]
        is_alias = (isinstance(value, ast.Subscript)
                    or (isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr))
                    or (tyir is not None and tyir["text"].endswith("TypeAlias")))
        if is_alias and "alias" not in v:
            v["alias"] = py_type(_unparse(value))

    def _decorator(self, d, sym):
        dsc = _Scope(sym, "expr")
        info = {"name": "", "arg0": None, "kw": {}}
        if isinstance(d, ast.Call):
            info["name"] = _unparse(d.func)[:120]
            if d.args:
                info["arg0"] = _strval(d.args[0], True)
            for k in d.keywords:
                if k.arg:
                    v = _lit(k.value)
                    if v is not None:
                        info["kw"][k.arg] = v
            self.e_call(d, dsc)
        else:
            info["name"] = _unparse(d)[:120]
            self._ref(sym, {"k": "call", "e": ["c", self.expr_of(d), 1], "line": d.lineno})
        sym["decorators"].append(info)

    def s_func(self, n, sc):
        kind = "method" if sc.kind == "class" else "function"
        line = min([d.lineno for d in n.decorator_list] + [n.lineno])
        sym = self._new(kind, n.name, sc.sym, line, getattr(n, "end_lineno", None) or n.lineno)
        if isinstance(n, ast.AsyncFunctionDef):
            sym["modifiers"].append("async")
        fsc = _Scope(sym, "function")
        fsc.cls = sc.sym if sc.kind == "class" else None
        for d in n.decorator_list:
            self._decorator(d, sym)
        a = n.args
        positional = list(a.posonlyargs) + list(a.args)
        every = positional + ([a.vararg] if a.vararg else []) + list(a.kwonlyargs) + ([a.kwarg] if a.kwarg else [])
        for arg in every:
            ty = py_type(_unparse(arg.annotation)) if arg.annotation is not None else None
            sym["params"].append({"name": arg.arg, "type": ty})
            fsc.bound.add(arg.arg)
            if ty is not None:
                self._type_ref(sym, arg.annotation)
                if ty.get("main") or ty.get("elem"):
                    sym["locals"][arg.arg] = {"type": ty}
        for d in list(a.defaults) + [k for k in a.kw_defaults if k is not None]:
            self.expr(d, fsc)
        if n.returns is not None:
            sym["returns"] = py_type(_unparse(n.returns))
            self._type_ref(sym, n.returns)
        sym["doc"] = _first_line(ast.get_docstring(n))
        deco = {d["name"].rsplit(".", 1)[-1] for d in sym["decorators"]}
        if kind == "method" and "staticmethod" not in deco and positional:
            fsc.selfname = positional[0].arg
            fsc.self_is_cls = "classmethod" in deco
            sym["self"] = fsc.selfname
            sym["self_is_cls"] = fsc.self_is_cls
        self.block(n.body, fsc)
        self._finish_func(sym, fsc)

    def _finish_func(self, sym, fsc):
        """Drop references to plain local variables; keep attribute chains whose root has a known type."""
        sym["bound"] = sorted(fsc.bound)
        typed = sym["locals"]
        keep = []
        for r in sym["refs"]:
            if r["k"] == "ref":
                e = r["e"]
                root = e
                while root[0] in ("a", "sub"):
                    root = root[1]
                if root[0] == "n" and root[1] in fsc.bound:
                    if e[0] != "a":
                        continue
                    if root[1] != fsc.selfname and root[1] not in typed:
                        continue
            keep.append(r)
        sym["refs"] = keep

    def s_class(self, n, sc):
        line = min([d.lineno for d in n.decorator_list] + [n.lineno])
        sym = self._new("class", n.name, sc.sym, line, getattr(n, "end_lineno", None) or n.lineno)
        for d in n.decorator_list:
            self._decorator(d, sym)
        for b in n.bases:
            core = b.value if isinstance(b, ast.Subscript) else b
            sym["bases"].append({"e": self.expr_of(core), "raw": _unparse(b)[:120]})
            if isinstance(b, ast.Subscript):
                self._type_ref(sym, b.slice)
        esc = _Scope(sym, "expr")
        for k in n.keywords:                 # class User(Base, table=True)
            self.expr(k.value, esc)
            if k.arg:
                v = _lit(k.value)
                if v is not None:
                    sym.setdefault("kw", {})[k.arg] = v
        sym["doc"] = _first_line(ast.get_docstring(n))
        self.block(n.body, _Scope(sym, "class"))


# --- parsing code written for a newer Python than the one running this tool -----------------------
MAX_REPAIRS = 20
_EXCEPT_BARE = re.compile(r"^(\s*except\*?\s+)(?!\()([^:#\n]*?,[^:#\n]*?)(\s*:\s*(?:#.*)?)$", re.M)
_TPARAM_DEF = re.compile(r"^(\s*(?:async\s+)?def\s+\w+)\s*\[[^\]\n]*\](\s*\()", re.M)
_TPARAM_CLASS = re.compile(r"^(\s*class\s+\w+)\s*\[[^\]\n]*\]", re.M)
_TYPE_ALIAS = re.compile(r"^(\s*)type\s+(\w+)(?:\s*\[[^\]\n]*\])?\s*=", re.M)


def _modernize(text: str) -> str:
    """Rewrite syntax newer than some interpreters accept into an equivalent older spelling."""
    def fix_except(m):                      # PEP 758 (3.14): except A, B:  ->  except (A, B):
        if " as " in m.group(2):
            return m.group(0)
        return "%s(%s)%s" % (m.group(1), m.group(2).strip(), m.group(3))

    text = _EXCEPT_BARE.sub(fix_except, text)
    text = _TPARAM_DEF.sub(r"\1\2", text)      # PEP 695 (3.12): def f[T](x)  ->  def f(x)
    text = _TPARAM_CLASS.sub(r"\1", text)       #                 class C[T]:  ->  class C:
    return _TYPE_ALIAS.sub(r"\1\2 =", text)    #                 type X = Y   ->  X = Y


def _parse(text: str):
    """(tree, repairs). Falls back to rewriting known newer syntax, then to neutralising the lines the
    parser rejects (line numbers are preserved), so one exotic statement does not lose a whole file."""
    try:
        return ast.parse(text), 0
    except SyntaxError as first:
        fixed = _modernize(text)
        lines = fixed.split("\n")
        seen = set()
        for n in range(MAX_REPAIRS + 1):
            try:
                return ast.parse("\n".join(lines)), n + (1 if fixed != text else 0)
            except SyntaxError as e:
                ln = e.lineno
                if not ln or ln in seen or ln > len(lines):
                    break
                seen.add(ln)
                raw = lines[ln - 1]
                body = raw.strip()
                if body.startswith("except"):
                    repl = "except Exception:"
                elif body.startswith("elif "):
                    repl = "elif True:"
                elif body.endswith(":") and not body.startswith(("else", "finally", "try")):
                    repl = "if True:"
                elif body.endswith(":"):
                    break
                else:
                    repl = "pass"
                lines[ln - 1] = raw[:len(raw) - len(raw.lstrip())] + repl
        raise first


def extract(path: str, text: str) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree, repairs = _parse(text)
    ex = _Ex(path, text.count("\n") + 1)
    ex.run(tree)
    ir = ex.ir()
    if repairs:
        ir["repaired"] = repairs
    return ir
