"""Small text parsers for declared types.

Extractors hand over the *source text* of an annotation (Python) or a declared type (Java);
these helpers turn it into a JSON-able dict the resolvers understand:

    {"text": "Optional[List[Owner]]", "main": None, "elem": "Owner", "names": ["Owner"]}
    {"text": "Map<String, List<Pet>>", "main": "Map", "names": ["Map", "String", "List", "Pet"], "args": [...]}

``main``  is the principal type a value of this annotation is an instance of (None if unknown).
``elem``  (Python) is the element type of a container annotation, used to type loop variables.
``names`` are all type names mentioned, used for "type" edges.
"""
from __future__ import annotations

import re

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")

# wrappers whose first argument is the "real" type
PY_UNWRAP = {
    "Optional", "Annotated", "ClassVar", "Final", "Mapped", "Awaitable", "Type", "type",
    "Required", "NotRequired", "ReadOnly", "InitVar", "InstrumentedAttribute", "WriteOnlyMapped",
    "DynamicMapped",
}
PY_CONTAINERS = {
    "list", "List", "set", "Set", "frozenset", "FrozenSet", "tuple", "Tuple", "Sequence",
    "MutableSequence", "Iterable", "Iterator", "Collection", "AsyncIterator", "AsyncIterable",
    "Generator", "AsyncGenerator", "deque", "Deque", "QuerySet",
}
PY_DICTLIKE = {"dict", "Dict", "Mapping", "MutableMapping", "DefaultDict", "defaultdict", "OrderedDict"}
PY_PRIMS = {
    "None", "True", "False", "int", "str", "float", "bool", "bytes", "object", "Any", "complex",
    "Self", "Never", "NoReturn", "Ellipsis",
}
PY_NOISE = PY_UNWRAP | PY_CONTAINERS | PY_DICTLIKE | PY_PRIMS | {
    "Union", "Callable", "Literal", "Generic", "Protocol", "TypeVar", "typing", "Counter",
}

JAVA_PRIMS = {"int", "long", "double", "float", "boolean", "char", "byte", "short", "void", "var"}


def split_top(s: str, sep: str = ",", opens: str = "[(<{", closes: str = "])>}") -> list:
    """Split ``s`` on ``sep`` at nesting depth 0, ignoring separators inside brackets or quotes."""
    out, cur, depth, quote = [], [], 0, None
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            cur.append(ch)
            continue
        if ch in opens:
            depth += 1
        elif ch in closes:
            depth = max(0, depth - 1)
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1].strip()
    return s


def _py_main(s: str, depth: int = 0):
    """Return (main, elem) for a Python annotation text."""
    s = _unquote(s)
    if depth > 6 or not s:
        return None, None
    parts = split_top(s, "|")
    if len(parts) > 1:
        parts = [p for p in parts if _unquote(p) != "None"]
        return _py_main(parts[0], depth + 1) if len(parts) == 1 else (None, None)
    m = re.match(r"^([A-Za-z_][\w.]*)\s*\[(.*)\]$", s, re.S)
    if m:
        head, inner = m.group(1), m.group(2)
        last = head.rsplit(".", 1)[-1]
        args = split_top(inner, ",")
        if last in PY_UNWRAP:
            return _py_main(args[0], depth + 1) if args else (None, None)
        if last == "Union":
            args = [a for a in args if _unquote(a) != "None"]
            return _py_main(args[0], depth + 1) if len(args) == 1 else (None, None)
        if last in PY_CONTAINERS:
            return None, (_py_main(args[0], depth + 1)[0] if args else None)
        if last in PY_DICTLIKE:
            return None, None
        return head, None
    if re.match(r"^[A-Za-z_][\w.]*$", s):
        return (None if s.rsplit(".", 1)[-1] in PY_PRIMS else s), None
    return None, None


def py_type(text: str) -> dict:
    raw = " ".join((text or "").split())
    main, elem = _py_main(raw)
    cleaned = re.sub(r"Literal\[[^\]]*\]", "", raw).replace('"', " ").replace("'", " ")
    names = []
    for n in _IDENT.findall(cleaned):
        if n.rsplit(".", 1)[-1] in PY_NOISE or n in names:
            continue
        names.append(n)
    out = {"text": raw[:100], "main": main, "names": names[:12]}
    if elem:
        out["elem"] = elem
    return out


def _java(s: str, depth: int = 0) -> dict:
    s = s.strip()
    array = False
    while s.endswith("[]") or s.endswith("..."):
        array = True
        s = (s[:-2] if s.endswith("[]") else s[:-3]).strip()
    if s.startswith("?"):
        s = s[1:].strip()
        for kw in ("extends ", "super "):
            if s.startswith(kw):
                s = s[len(kw):].strip()
    i = s.find("<")
    args = []
    if i >= 0 and s.endswith(">"):
        head, inner = s[:i].strip(), s[i + 1:-1]
        if depth < 6:
            args = [_java(a, depth + 1) for a in split_top(inner, ",", opens="<", closes=">")]
    else:
        head = s
    head = head.split("&")[0].strip()
    main = None if (not head or head in JAVA_PRIMS) else head
    names = ([main] if main else []) + [n for a in args for n in a["names"]]
    out = {"text": s[:120], "main": main, "names": names[:12], "args": args}
    if array:
        out["array"] = True
    return out


def java_type(text: str) -> dict:
    raw = " ".join((text or "").split())
    stripped = re.sub(r"@[\w.]+(\([^)]*\))?\s*", "", raw)
    out = _java(stripped)
    out["text"] = raw[:120]
    return out


def java_short(text: str) -> str:
    """'Map<String, List<Pet>>' -> 'Map' ; used to build readable, unique method signatures."""
    s = re.sub(r"@[\w.]+(\([^)]*\))?\s*", "", text or "")
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"<[^<>]*>", "", s)
    return "".join(s.split())
