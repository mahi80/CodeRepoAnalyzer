"""Language-independent post-processing of the graph: which code is test code, which test hits
which HTTP route, and what kind of I/O each external dependency is."""
from __future__ import annotations

from .catalog import io_category

WILD = "*"        # a path segment that is a parameter or otherwise dynamic
_TEST_DIRS = {"tests", "test", "testing", "__tests__"}


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    if any(p.lower() in _TEST_DIRS for p in parts[:-1]):
        return True
    base = parts[-1]
    low = base.lower()
    if low.endswith(".py"):
        return low.startswith("test_") or low.endswith("_test.py") or low in ("conftest.py", "tests.py")
    if low.endswith(".java"):
        return base[:-5].endswith(("Test", "Tests", "TestCase", "IT"))
    return False


def tag_tests(g):
    """Mark test functions (tag 'test') and everything living in test files (meta in_test)."""
    test_files = set()
    for n in g.nodes:
        if n.kind != "external" and n.file and is_test_path(n.file):
            test_files.add(n.file)
        if "test" in n.tags and n.file:              # e.g. JUnit @Test found outside a test folder
            test_files.add(n.file)
    for n in g.nodes:
        if n.kind == "external" or n.file not in test_files:
            continue
        n.meta["in_test"] = True
        if n.lang == "python" and n.kind in ("function", "method") and n.name.startswith("test"):
            p = g.parent(n.id)
            pk = g.nodes[p].kind if p is not None else "file"
            if pk in ("file", "class"):
                n.tags.add("test")


def link_fixtures(g):
    """pytest injects fixtures by parameter name: link each test (or fixture) to the fixtures it asks for."""
    fixtures = {}
    for n in g.nodes:
        if "fixture" in n.tags:
            fixtures.setdefault(n.name, []).append(n)
    if not fixtures:
        return
    for n in g.nodes:
        if n.lang != "python" or n.kind not in ("function", "method") or not n.in_test:
            continue
        if not (n.is_test or "fixture" in n.tags):
            continue
        here = n.file.rsplit("/", 1)[0] if "/" in n.file else ""
        for p in n.meta.get("params") or ():
            cands = [c for c in fixtures.get(p[0], ()) if c.id != n.id]
            if not cands:
                continue

            def closeness(c):
                cdir = c.file.rsplit("/", 1)[0] if "/" in c.file else ""
                if c.file == n.file:
                    return (3, 0)
                if here == cdir or here.startswith(cdir + "/") or cdir == "":
                    return (2, len(cdir))               # conftest.py in this or a parent directory
                return (1, 0)

            best = max(cands, key=closeness)
            g.add_edge(n.id, best.id, "uses", 0.9, n.line, "fixture")


def _segs(path: str) -> list:
    p = path or ""
    if "://" in p:                                   # http://host/owners/1 -> /owners/1
        p = p.split("://", 1)[1]
        p = p[p.find("/"):] if "/" in p else "/"
    for sep in ("?", "#"):
        if sep in p:
            p = p.split(sep, 1)[0]
    out = []
    for s in p.split("/"):
        if not s:
            continue
        if any(c in s for c in "{}<>*(") or s.startswith(":"):
            out.append(WILD)
        else:
            out.append(s)
    return out


def _match(route: list, test: list):
    """Score how well a test URL fits a route (None = no fit). The route may be mounted under an
    unknown prefix, so it only has to match the *end* of the URL. Literal segments must agree;
    a route parameter binds any segment; an unknown (interpolated) test segment fits anything."""
    if len(route) > len(test):
        return None
    if not route:
        return 0 if not test else None
    score = literal = 0
    for r, t in zip(reversed(route), reversed(test)):
        if r == WILD:
            score += 1
        elif t == WILD:
            continue
        elif r == t:
            score += 2
            literal += 1
        else:
            return None
    if literal == 0 and len(route) != len(test):
        return None
    return score * 10 - (len(test) - len(route))


def link_http_tests(g):
    """client.get("/owners/1") in a test -> edge to the handler of GET /owners/{id}."""
    routes = []
    for n in g.nodes:
        r = n.meta.get("route")
        if r and "entry:http" in n.tags:
            routes.append((_segs(r["path"]), r["method"], n.id))
    for owner, method, path, line in g.pending_http:
        if not g.nodes[owner].meta.get("in_test") or not routes:
            continue
        tsegs = _segs(path)
        if path.startswith("*") and tsegs and tsegs[0] == WILD:
            tsegs = tsegs[1:]                      # f"{settings.API_PREFIX}/users": drop the unknown prefix
        if tsegs and all(s == WILD for s in tsegs):
            continue                               # nothing literal to go on
        best, best_score = [], None
        for rsegs, rmethod, nid in routes:
            if method != "ANY" and rmethod not in ("ANY", method):
                continue
            score = _match(rsegs, tsegs)
            if score is None:
                continue
            if best_score is None or score > best_score:
                best, best_score = [nid], score
            elif score == best_score:
                best.append(nid)
        for nid in best[:3]:
            g.add_edge(owner, nid, "calls", 0.7 if len(best) == 1 else 0.4, line, ("http %s %s" % (method, path))[:80])
    g.pending_http = []


def classify_externals(g):
    for n in g.nodes:
        if n.kind == "external":
            cat = io_category(n.name, n.lang)
            if cat:
                n.meta["io"] = cat


def finalize(g):
    tag_tests(g)
    link_fixtures(g)
    link_http_tests(g)
    classify_externals(g)
