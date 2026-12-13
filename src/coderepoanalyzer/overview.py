"""Read-only views over the graph: the repo map and the per-symbol explanation.

Both return plain dicts so every command can print text, markdown or JSON from the same data.
"""
from __future__ import annotations

from .catalog import IO_LABEL
from .graph import CALLABLE_KINDS, TYPE_KINDS, conf_label
from .impact import radius, tested_set

DEP_KINDS = ("calls", "uses", "type", "inherits", "implements")


def _loc(n):
    return "%s:%d" % (n.file, n.line) if n.file else ""


def _users(g, nid, kinds=DEP_KINDS, include_tests=False):
    inner = {nid} | set(g.descendants(nid))
    out = set()
    for x in inner:
        for e in g.inc[x]:
            if e.kind in kinds and e.src not in inner and (include_tests or not g.nodes[e.src].in_test):
                out.add(e.src)
    return out


def io_of(g, nid) -> list:
    """Direct I/O of a symbol: [(category, external, detail)], including what its owner type inherits."""
    out = []
    for e in g.out[nid]:
        d = g.nodes[e.dst]
        if d.kind == "external" and d.meta.get("io") and e.kind in ("calls", "uses", "inherits", "implements"):
            out.append((d.meta["io"], d.name, e.detail))
    n = g.nodes[nid]
    if n.kind in CALLABLE_KINDS:
        p = g.parent(nid)
        if p is not None and g.nodes[p].kind in TYPE_KINDS:
            for e in g.out[p]:
                d = g.nodes[e.dst]
                if d.kind == "external" and d.meta.get("io") and e.kind in ("inherits", "implements"):
                    out.append((d.meta["io"], d.name, g.nodes[p].name))
    return out


def reaches(g, nid, depth=6) -> dict:
    """I/O categories reachable from a symbol by following calls: {category: (external, [path names])}."""
    found = {}
    prev = {nid: None}
    frontier = [nid]
    for _ in range(depth + 1):
        nxt = []
        for u in frontier:
            for cat, ext, _detail in io_of(g, u):
                if cat not in found:
                    path, x = [], u
                    while x is not None:
                        path.append(g.display(x))
                        x = prev[x]
                    found[cat] = (ext, list(reversed(path)))
            for e in g.out[u]:
                if e.kind in ("calls", "uses") and e.conf >= 0.5 and e.dst not in prev:
                    d = g.nodes[e.dst]
                    if d.kind in ("external", "file"):
                        continue
                    prev[e.dst] = u
                    nxt.append(e.dst)
            for e in g.inc[u]:                      # an interface method reaches its implementations
                if e.kind == "overrides" and e.src not in prev:
                    prev[e.src] = u
                    nxt.append(e.src)
        frontier = nxt
        if not frontier:
            break
    return found


def _group_dirs(paths, max_groups=14):
    """Pick the deepest directory level that still gives a readable number of groups."""
    def key_at(d):
        def key(p):
            dirs = p.split("/")[:-1]
            return "/".join(dirs[:d]) if dirs else "."
        return key

    depth = max(max((p.count("/") for p in paths), default=0), 1)
    while depth > 1 and len({key_at(depth)(p) for p in paths}) > max_groups:
        depth -= 1
    return key_at(depth)


def build_map(repo, limit=15) -> dict:
    g, sig = repo.g, repo.signals or {}
    stats = g.stats()
    tested = tested_set(g)
    prod = [n for n in g.nodes if n.kind not in ("file", "external") and not n.in_test]

    entries = {}
    for n in prod:
        if n.entry:
            r = n.meta.get("route") or {}
            entries.setdefault(n.entry, []).append({
                "name": g.display(n.id), "qualname": n.qualname, "loc": _loc(n),
                "method": r.get("method", ""), "path": r.get("path", ""), "doc": n.doc or ""})
    for n in g.nodes:
        if n.kind == "file" and n.entry and not n.in_test:
            entries.setdefault(n.entry, []).append({"name": n.file, "qualname": n.file, "loc": n.file,
                                                    "method": "", "path": "", "doc": n.doc or ""})
    for rows in entries.values():
        rows.sort(key=lambda r: (r["path"], r["method"], r["name"]))

    models = []
    for n in prod:
        if n.model:
            models.append({"name": g.display(n.id), "qualname": n.qualname, "kind": n.model, "loc": _loc(n),
                           "fields": [f[0] for f in n.meta.get("fields", [])],
                           "used_by": len(_users(g, n.id))})
    models.sort(key=lambda m: (-m["used_by"], m["name"]))

    outputs, other = {}, []
    for n in g.nodes:
        if n.kind != "external":
            continue
        users = {e.src for e in g.inc[n.id] if e.kind != "imports" and not g.nodes[e.src].in_test}
        importers = {e.src for e in g.inc[n.id] if e.kind == "imports" and not g.nodes[e.src].in_test}
        if not users and not importers:
            continue
        files = sorted({g.nodes[u].file for u in (users or importers)})
        row = {"name": n.name, "lang": n.lang, "symbols": len(users), "files": len(files), "examples": files[:3]}
        cat = n.meta.get("io")
        if cat:
            outputs.setdefault(cat, []).append(row)
        else:
            other.append(row)
    for rows in outputs.values():
        rows.sort(key=lambda r: (-r["symbols"], -r["files"], r["name"]))
    other.sort(key=lambda r: (-r["symbols"], -r["files"], r["name"]))

    files = [n for n in g.nodes if n.kind == "file"]
    key = _group_dirs([n.file for n in files])
    areas = {}
    for n in files:
        a = areas.setdefault(key(n.file), {"dir": key(n.file), "files": 0, "symbols": 0, "tests": 0, "entries": 0})
        a["files"] += 1
    for n in g.nodes:
        if n.kind in ("file", "external"):
            continue
        a = areas[key(n.file)]
        a["symbols"] += 1
        a["tests"] += 1 if n.is_test else 0
        a["entries"] += 1 if n.entry and not n.in_test else 0

    hubs = []
    for n in prod:
        if n.kind == "field":
            continue
        # a hub is something *other files* lean on; same-file users (e.g. route decorators) do not count
        users = len({u for u in _users(g, n.id) if g.nodes[u].file != n.file})
        if users >= 2:
            hubs.append({"name": g.display(n.id), "qualname": n.qualname, "kind": n.kind, "dependents": users, "loc": _loc(n)})
    hubs.sort(key=lambda h: (-h["dependents"], h["name"]))

    hotspots = []
    for f, (commits, lines) in (sig.get("churn") or {}).items():
        if f in g.files:
            hotspots.append({"file": f, "commits": commits, "lines_changed": lines,
                             "symbols": len(g.descendants(g.files[f]))})
    hotspots.sort(key=lambda h: (-h["commits"], -h["lines_changed"], h["file"]))

    callables = [n for n in prod if n.kind in CALLABLE_KINDS]
    reached = sum(1 for n in callables if n.id in tested)
    tests = [n for n in g.nodes if n.is_test]
    return {
        "root": repo.root,
        "languages": stats["files_by_lang"],
        "files": len(files),
        "symbols": sum(v for k, v in stats["nodes"].items() if k not in ("file", "external")),
        "kinds": stats["nodes"], "edges": stats["edges"], "confidence": stats["confidence"],
        "failed": g.meta.get("failed", []), "failed_count": g.meta.get("failed_count", 0),
        "repaired": g.meta.get("repaired", []),
        "java_parser": g.meta.get("java_parser", True),
        "entries": entries, "models": models, "outputs": outputs, "other_dependencies": other,
        "io_labels": IO_LABEL,
        "areas": sorted(areas.values(), key=lambda a: (-a["symbols"], a["dir"])),
        "hubs": hubs[:max(limit, 1)], "hotspots": hotspots[:max(limit, 1)],
        "tests": {"functions": len(tests), "files": len({n.file for n in tests}),
                  "callables": len(callables), "reached": reached},
        "git": {"enabled": bool(sig.get("git")), "commits": sig.get("commits", 0)},
        "limit": limit,
    }


def _edge_rows(g, edges, other, limit=40):
    rows, seen = [], set()
    for e in sorted(edges, key=lambda e: (-e.conf, g.nodes[other(e)].file, g.nodes[other(e)].line)):
        o = other(e)
        if o in seen:
            continue
        seen.add(o)
        n = g.nodes[o]
        rows.append({"name": g.display(o), "kind": n.kind, "loc": _loc(n), "edge": e.kind,
                     "confidence": conf_label(e.conf), "detail": e.detail, "test": n.in_test})
    return rows[:limit], max(0, len(seen) - limit)


def explain(repo, nid, limit=40) -> dict:
    g = repo.g
    n = g.nodes[nid]
    out = {
        "name": g.display(nid), "qualname": n.qualname, "kind": n.kind, "loc": _loc(n),
        "end_line": n.end_line, "signature": n.sig, "doc": n.doc, "tags": sorted(n.tags),
        "route": n.meta.get("route"), "lang": n.lang,
    }
    inc, outg = g.inc[nid], g.out[nid]
    if n.kind in CALLABLE_KINDS:
        out["params"] = n.meta.get("params", [])
        out["returns"] = n.meta.get("returns")
        out["decorators"] = n.meta.get("decorators") or n.meta.get("annotations") or []
        out["callers"], out["callers_more"] = _edge_rows(g, [e for e in inc if e.kind in ("calls", "uses")], lambda e: e.src, limit)
        out["callees"], out["callees_more"] = _edge_rows(
            g, [e for e in outg if e.kind == "calls" and g.nodes[e.dst].kind != "external"], lambda e: e.dst, limit)
        out["reads"], _ = _edge_rows(g, [e for e in outg if e.kind == "uses" and g.nodes[e.dst].kind != "external"], lambda e: e.dst, limit)
        out["types"], _ = _edge_rows(g, [e for e in outg if e.kind == "type"], lambda e: e.dst, limit)
        out["external"] = sorted({(g.nodes[e.dst].name, e.detail, g.nodes[e.dst].meta.get("io") or "")
                                  for e in outg if g.nodes[e.dst].kind == "external"})
        out["overrides"] = [g.display(e.dst) for e in outg if e.kind == "overrides"]
        out["overridden_by"] = [g.display(e.src) for e in inc if e.kind == "overrides"]
        out["reaches"] = {cat: {"external": ext, "path": path} for cat, (ext, path) in reaches(g, nid).items()}
        hits = radius(g, [nid], 6, 0.2)
        out["tests"] = sorted(({"name": g.display(h.node), "loc": _loc(g.nodes[h.node]), "dist": h.dist}
                               for h in hits.values() if g.nodes[h.node].is_test), key=lambda r: (r["dist"], r["name"]))[:limit]
        out["entry_points"] = sorted(({"name": g.display(h.node), "entry": g.nodes[h.node].entry,
                                       "route": g.nodes[h.node].meta.get("route"), "dist": h.dist}
                                      for h in hits.values() if g.nodes[h.node].entry and not g.nodes[h.node].in_test),
                                     key=lambda r: (r["dist"], r["name"]))[:limit]
        out["tested"] = nid in tested_set(g)
    elif n.kind in TYPE_KINDS:
        out["bases"] = [{"name": g.display(e.dst), "edge": e.kind, "detail": e.detail} for e in outg if e.kind in ("inherits", "implements")]
        out["subclasses"], _ = _edge_rows(g, [e for e in inc if e.kind in ("inherits", "implements")], lambda e: e.src, limit)
        out["fields"] = n.meta.get("fields", [])
        members = [g.nodes[c] for c in g.children(nid)]
        out["methods"] = [{"name": m.name, "signature": m.sig, "loc": _loc(m), "tags": sorted(m.tags),
                           "route": m.meta.get("route")} for m in members if m.kind in CALLABLE_KINDS]
        out["nested"] = [m.name for m in members if m.kind in TYPE_KINDS]
        users = sorted(_users(g, nid), key=lambda i: (g.nodes[i].file, g.nodes[i].line))
        out["used_by"] = [{"name": g.display(i), "kind": g.nodes[i].kind, "loc": _loc(g.nodes[i])} for i in users[:limit]]
        out["used_by_more"] = max(0, len(users) - limit)
        out["annotations"] = n.meta.get("annotations") or n.meta.get("decorators") or []
        io = set()
        for c in [nid] + g.children(nid):
            for cat, ext, _d in io_of(g, c):
                io.add((cat, ext))
        out["io"] = sorted(io)
    elif n.kind == "file":
        out["module"] = n.meta.get("module") or n.meta.get("package")
        out["symbols"] = [{"name": g.display(c), "kind": g.nodes[c].kind, "signature": g.nodes[c].sig,
                           "loc": _loc(g.nodes[c]), "tags": sorted(g.nodes[c].tags)} for c in g.children(nid)]
        out["imports"] = sorted({g.display(e.dst) for e in outg if e.kind == "imports"})
        out["imported_by"] = sorted({g.nodes[e.src].file for e in inc if e.kind == "imports"}
                                    | {g.nodes[e.src].file for c in g.descendants(nid) for e in g.inc[c] if e.kind == "imports"})
        out["failed"] = n.meta.get("failed")
    else:                                   # field / variable
        out["type"] = n.meta.get("type")
        out["used_by"] = [{"name": g.display(i), "kind": g.nodes[i].kind, "loc": _loc(g.nodes[i])}
                          for i in sorted(_users(g, nid, ("uses", "calls", "type"), True),
                                          key=lambda i: (g.nodes[i].file, g.nodes[i].line))[:limit]]
    return out
