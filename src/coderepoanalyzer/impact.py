"""Blast radius: what else is affected if these symbols change, or are removed.

Method
------
Start from the changed symbols (seeds) and walk the graph *backwards* to everything that depends
on them:

    calls / uses / type     the caller, reader or type-user of a hit is the next hit
    overrides (forward)     a changed implementation is reached by callers of the interface method
    inherits / implements   subclasses of a changed class      (from seeds only)
    overridden-by           overriders of a changed method      (from seeds only)
    imports                 files importing a changed symbol    (from seeds only)
    model-field             a changed field of a data model reaches the model's users, at 0.6

Every hit keeps its distance (hops) and the confidence of the best path that reaches it (product
of edge confidences). A risk score ranks hits into tiers:

    score = path_confidence / distance   x1.5 if no test reaches it statically
                                         x1.25 if its file is a git hotspot
                                         x1.25 if many symbols depend on it (hub)
    must-test >= 0.60 > review >= 0.25 > likely-safe

Removal mode adds: what breaks immediately, what becomes dead code, which tests to delete/update.
"""
from __future__ import annotations

from . import gitsig
from .graph import TYPE_KINDS, conf_label

DEFAULT_DEPTH = 6
MIN_CONF = 0.2
TIER_MUST, TIER_REVIEW = 0.6, 0.25
MODEL_FIELD_CONF = 0.6
REV = ("calls", "uses", "type")


class Hit:
    __slots__ = ("node", "dist", "conf", "parent", "edge", "score", "tier", "tested")

    def __init__(self, node, dist, conf, parent, edge):
        self.node = node
        self.dist = dist
        self.conf = conf
        self.parent = parent
        self.edge = edge
        self.score = 0.0
        self.tier = ""
        self.tested = False


# ---------------------------------------------------------------------- seeds
def expand_seeds(g, targets, expand_members=True) -> list:
    """A file target means everything in the file; a class target means the class and its members."""
    out = []
    for t in targets:
        n = g.nodes[t]
        out.append(t)
        if n.kind == "file" or (expand_members and n.kind in TYPE_KINDS):
            out.extend(g.descendants(t))
    return list(dict.fromkeys(out))


ADDED_INSIDE_CONF = 0.5


def seeds_from_hunks(g, path, ranges, conf=None) -> list:
    """Innermost symbols whose lines overlap the changed ranges [(start, count)] of one file.

    Lines that belong to no symbol (module-level code, imports) seed the file node itself.
    A range with count 0 is an insertion after line ``start``: the enclosing symbol is seeded, and
    if ``conf`` (a dict) is given it is marked with reduced confidence when that symbol is a
    container (a new method in a class rarely affects the existing users of the class).
    """
    fnid = g.files.get(path)
    if fnid is None:
        return []
    nodes = [g.nodes[i] for i in g.descendants(fnid)]
    nodes.sort(key=lambda n: (n.end_line - n.line, n.line))          # innermost (shortest) first
    seeds, strength = [], {}
    for start, count in ranges:
        if count == 0:
            inner = [n for n in nodes if n.line <= start and n.end_line >= start + 1]
            sid = inner[0].id if inner else fnid
            seeds.append(sid)
            container = g.nodes[sid].kind == "file" or g.nodes[sid].kind in TYPE_KINDS
            strength[sid] = max(strength.get(sid, 0.0), ADDED_INSIDE_CONF if container else 1.0)
            continue
        lines = set(range(start, start + count))
        covered = set()
        for n in nodes:
            own = {ln for ln in lines if n.line <= ln <= n.end_line} - covered
            if own:
                seeds.append(n.id)
                strength[n.id] = 1.0
                covered |= {ln for ln in lines if n.line <= ln <= n.end_line}
        if lines - covered:
            seeds.append(fnid)
            strength[fnid] = 1.0
    if conf is not None:
        for sid, c in strength.items():
            conf[sid] = max(conf.get(sid, 0.0), c)
    return list(dict.fromkeys(seeds))


# ---------------------------------------------------------------------- traversal
def _dependents(g, u, is_seed):
    for e in g.inc[u]:
        k = e.kind
        if k in REV:
            yield e.src, k, e.conf
        elif is_seed and k in ("inherits", "implements"):
            yield e.src, k, e.conf
        elif is_seed and k == "overrides":
            yield e.src, "overridden-by", e.conf
        elif is_seed and k == "imports":
            yield e.src, "imports", e.conf
    for e in g.out[u]:
        if e.kind == "overrides":            # callers of the interface/base method reach this implementation
            yield e.dst, "dispatch", e.conf
    if is_seed and g.nodes[u].kind == "field":
        # a changed field of a data model changes the model's shape: validation, binding and
        # serialization frameworks touch it reflectively, so everything using the model may care
        p = g.parent(u)
        if p is not None and g.nodes[p].model:
            yield p, "model-field", MODEL_FIELD_CONF


def radius(g, seeds, max_depth=DEFAULT_DEPTH, min_conf=MIN_CONF, seed_conf=None) -> dict:
    """node id -> Hit for everything that (transitively) depends on the seeds.

    ``seed_conf`` optionally gives a starting confidence per seed (default 1.0)."""
    seedset = set(seeds)
    seedlike = set(seedset)           # nodes expanded with seed rights (subclasses, importers, ...)
    best = {}
    frontier = {s: (seed_conf or {}).get(s, 1.0) for s in seedset}
    for d in range(1, max_depth + 1):
        nxt = {}
        for u, cu in frontier.items():
            for v, kind, c in _dependents(g, u, u in seedlike):
                if v in seedset:
                    continue
                nc = cu * c
                if nc < min_conf:
                    continue
                if kind == "model-field":
                    seedlike.add(v)
                old = best.get(v)
                if old is None:
                    best[v] = Hit(v, d, nc, u, kind)
                    nxt[v] = nc
                elif old.dist == d and nc > old.conf:
                    old.conf, old.parent, old.edge = nc, u, kind
                    nxt[v] = nc
        frontier = nxt
        if not frontier:
            break
    return best


def tested_set(g) -> set:
    """Nodes statically reachable from a test (through calls/uses, and interface -> implementations)."""
    cached = getattr(g, "_tested", None)
    if cached is not None:
        return cached
    seen = {n.id for n in g.nodes if n.is_test}
    stack = list(seen)
    while stack:
        u = stack.pop()
        for e in g.out[u]:
            if e.kind in ("calls", "uses") and e.conf >= 0.4 and e.dst not in seen:
                seen.add(e.dst)
                stack.append(e.dst)
        for e in g.inc[u]:
            if e.kind == "overrides" and e.src not in seen:
                seen.add(e.src)
                stack.append(e.src)
    g._tested = seen
    return seen


def _percentile(values, q, floor):
    vals = sorted(v for v in values if v > 0)
    if not vals:
        return float("inf")
    return max(floor, vals[min(len(vals) - 1, int(len(vals) * q))])


def _thresholds(g, signals):
    cached = getattr(g, "_thr", None)
    if cached is None:
        fan = {}
        for n in g.nodes:
            if n.kind in ("file", "external"):
                continue
            c = len({e.src for e in g.inc[n.id] if e.kind in ("calls", "uses")})
            if c:
                fan[n.id] = c
        cached = g._thr = (fan, _percentile(fan.values(), 0.9, 5))
    churn = (signals or {}).get("churn", {})
    hot = _percentile([c for c, _l in churn.values()], 0.75, 3)
    return cached[0], cached[1], churn, hot


def path_to(g, hits, nid) -> list:
    """[hit, ..., seed] following the best path."""
    out, seen = [nid], {nid}
    while nid in hits:
        nid = hits[nid].parent
        if nid in seen:
            break
        seen.add(nid)
        out.append(nid)
    return out


# ---------------------------------------------------------------------- analysis
def analyze(g, seeds, signals=None, remove=False, max_depth=DEFAULT_DEPTH, min_conf=MIN_CONF,
            seed_conf=None) -> dict:
    seeds = list(dict.fromkeys(seeds))
    hits = radius(g, seeds, max_depth, min_conf, seed_conf)
    tested = tested_set(g)
    fan, hub_cut, churn, hot_cut = _thresholds(g, signals)
    rows = []
    for h in hits.values():
        n = g.nodes[h.node]
        h.tested = h.node in tested
        score = h.conf / h.dist
        flags = []
        if n.in_test:
            flags.append("test")
        else:
            if n.kind != "file" and not h.tested:
                score *= 1.5
                flags.append("untested")
            if churn.get(n.file, (0, 0))[0] >= hot_cut:
                score *= 1.25
                flags.append("hotspot")
            if fan.get(h.node, 0) >= hub_cut:
                score *= 1.25
                flags.append("hub")
        h.score = round(score, 3)
        h.tier = "must-test" if score >= TIER_MUST else ("review" if score >= TIER_REVIEW else "likely-safe")
        rows.append({
            "id": h.node, "name": g.display(h.node), "qualname": n.qualname, "kind": n.kind, "file": n.file,
            "line": n.line, "dist": h.dist, "conf": round(h.conf, 3), "confidence": conf_label(h.conf),
            "edge": h.edge, "score": h.score, "tier": h.tier, "flags": flags,
            "entry": n.entry, "route": n.meta.get("route"), "is_test": n.is_test, "in_test": n.in_test,
            "via": [g.display(x) for x in path_to(g, hits, h.node)],
        })
    rows.sort(key=lambda r: (-r["score"], r["dist"], r["file"], r["line"]))
    code = [r for r in rows if not r["in_test"]]
    tests = [r for r in rows if r["is_test"]]
    seed_files = sorted({g.nodes[s].file for s in seeds if g.nodes[s].file})
    hit_files = {}
    for r in code:
        if r["file"]:
            hit_files[r["file"]] = hit_files.get(r["file"], 0) + 1
    coupled = []
    if signals and signals.get("cochange"):
        seen = set(seed_files) | set(hit_files) | {r["file"] for r in rows}
        agg = {}
        for sf in seed_files:
            for other, n, conf in gitsig.partners(signals, sf):
                if other in seen or other not in g.files:
                    continue
                cur = agg.get(other)
                if cur is None or n > cur[0]:
                    agg[other] = (n, conf, sf)
        coupled = [{"file": f, "together": n, "confidence": c, "with": sf}
                   for f, (n, c, sf) in sorted(agg.items(), key=lambda kv: -kv[1][0])][:15]
    res = {
        "mode": "remove" if remove else "change",
        "seeds": [{"id": s, "name": g.display(s), "qualname": g.nodes[s].qualname, "kind": g.nodes[s].kind,
                   "file": g.nodes[s].file, "line": g.nodes[s].line,
                   "added_inside": (seed_conf or {}).get(s, 1.0) < 1.0} for s in seeds],
        "seed_files": seed_files,
        "summary": {
            "must_test": sum(1 for r in code if r["tier"] == "must-test"),
            "review": sum(1 for r in code if r["tier"] == "review"),
            "likely_safe": sum(1 for r in code if r["tier"] == "likely-safe"),
            "symbols": len(code), "files": len(hit_files),
            "entry_points": sum(1 for r in code if r["entry"]),
            "tests": len(tests),
            "untested": sum(1 for r in code if "untested" in r["flags"] and r["tier"] != "likely-safe"),
            "max_depth": max((r["dist"] for r in rows), default=0),
            "seeds_tested": sum(1 for s in seeds if s in tested),
        },
        "hits": code,
        "entry_points": [r for r in code if r["entry"]],
        "tests": tests,
        "untested": [r for r in code if "untested" in r["flags"] and r["tier"] != "likely-safe" and r["kind"] != "file"],
        "files": sorted(hit_files.items(), key=lambda kv: (-kv[1], kv[0])),
        "hidden_coupling": coupled,
    }
    if remove:
        res["removal"] = _removal(g, seeds, hits)
    return res


def _removal(g, seeds, hits) -> dict:
    """What deleting the seeds means: breakages, newly dead code, tests to delete or update."""
    removed = set(seeds)
    breaks = [h.node for h in hits.values() if h.dist == 1 and not g.nodes[h.node].in_test]
    # candidates: things the removed code reaches
    cand, stack = set(), list(removed)
    while stack:
        u = stack.pop()
        for e in g.out[u]:
            if e.kind in REV and e.conf >= 0.5 and e.dst not in removed and e.dst not in cand:
                n = g.nodes[e.dst]
                if n.kind in ("external", "file") or n.in_test or n.entry:
                    continue
                cand.add(e.dst)
                stack.append(e.dst)
    orphans = set()

    def only_used_by(c, allowed):
        inner = {c} | set(g.descendants(c))
        used = False
        for x in inner:
            for e in g.inc[x]:
                if e.kind not in ("calls", "uses", "type", "inherits", "implements", "overrides"):
                    continue
                if e.src in inner or g.nodes[e.src].in_test:
                    continue
                if e.src not in allowed:
                    return False
                used = True
            for e in g.out[x]:
                if e.kind == "overrides" and e.dst not in allowed and e.dst not in inner:
                    return False             # implements a contract that still exists
        return used

    changed = True
    while changed:
        changed = False
        for c in list(cand - orphans):
            if only_used_by(c, removed | orphans):
                orphans.add(c)
                orphans.update(g.descendants(c))
                changed = True
    top_orphans = [o for o in orphans if g.parent(o) not in orphans]
    gone = removed | orphans
    t_delete, t_update = [], []
    for h in hits.values():
        n = g.nodes[h.node]
        if not n.is_test:
            continue
        # what behaviour does the test exercise? (building model objects as input does not count)
        targets = {e.dst for e in g.out[h.node] if e.kind == "calls" and e.conf >= 0.4
                   and not g.nodes[e.dst].in_test and g.nodes[e.dst].kind in ("function", "method")
                   and g.nodes[e.dst].name != "__init__"}
        (t_delete if targets and targets <= gone else t_update).append(h.node)

    def row(i):
        n = g.nodes[i]
        return {"id": i, "name": g.display(i), "kind": n.kind, "file": n.file, "line": n.line}

    key = lambda i: (g.nodes[i].file, g.nodes[i].line)
    return {
        "breaks": [row(i) for i in sorted(breaks, key=key)],
        "orphans": [row(i) for i in sorted(top_orphans, key=key)],
        "tests_delete": [row(i) for i in sorted(t_delete, key=key)],
        "tests_update": [row(i) for i in sorted(t_update, key=key)],
    }


# ---------------------------------------------------------------------- lookup
def _strip_sig(q: str) -> str:
    i = q.find("(")
    return q[:i] if i >= 0 else q


def find_symbols(g, query: str, fuzzy=False) -> list:
    """Resolve what the user typed to node ids: a path, a qualified name, a suffix or a bare name."""
    q = query.strip()
    if not q:
        return []
    if q in g.by_qual:
        return [g.by_qual[q]]
    norm = q.replace("\\", "/")
    if norm in g.files:
        return [g.files[norm]]
    if "/" in norm or norm.endswith((".py", ".java")):
        m = [nid for p, nid in g.files.items() if p.endswith("/" + norm) or p == norm]
        if m:
            return m
    qs = _strip_sig(q)
    exact, suffix, name = [], [], []
    for n in g.nodes:
        if n.kind in ("file", "external"):
            continue
        base = _strip_sig(n.qualname)
        if base == qs:
            exact.append(n.id)
        elif base.endswith("." + qs):
            suffix.append(n.id)
        elif n.name == qs:
            name.append(n.id)
    found = exact or suffix or name
    if "(" in q and found:                       # the user gave a signature: prefer the exact overload
        precise = [i for i in found if g.nodes[i].qualname.endswith(q) or g.nodes[i].qualname == q]
        found = precise or found
    if not found and fuzzy:
        low = qs.lower()
        found = [n.id for n in g.nodes if n.kind not in ("file", "external") and low in n.qualname.lower()]
    return found


def pick_targets(g, found: list):
    """(targets, ambiguous_candidates). Overloads of one method count as a single target."""
    if len(found) <= 1:
        return found, []
    prod = [i for i in found if not g.nodes[i].in_test]
    if len(prod) == 1:
        return prod, []
    pool = prod or found
    groups = {(g.parent(i), g.nodes[i].name) for i in pool}
    if len(groups) == 1:
        return pool, []
    return [], pool
