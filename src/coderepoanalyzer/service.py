"""Queries shared by the command line and the MCP tool server.

Everything here returns plain data or raises QueryError; nothing prints or exits, so the same code
answers a person at a terminal and an agent calling a tool.
"""
from __future__ import annotations

import re

from . import gitsig
from .build import build_graph
from .impact import DEFAULT_DEPTH, MIN_CONF, analyze, expand_seeds, find_symbols, pick_targets, seeds_from_hunks
from .sources import is_git_repo, revision_sources


# A revision goes onto a git command line, so it must look like one: never an option, never spaces.
_REV = re.compile(r"^[A-Za-z0-9_@][A-Za-z0-9_@./~^{}+-]*$")


class QueryError(Exception):
    """The request cannot be answered as asked: unknown or ambiguous symbol, bad revision, no git."""

    def __init__(self, message, details=()):
        super().__init__(message)
        self.message = message
        self.details = list(details)        # extra lines, e.g. the candidates to choose from

    def text(self) -> str:
        return "\n".join([self.message] + self.details)


def resolve(g, query) -> list:
    """Node ids for what was typed. Unknown names come back with suggestions, ambiguous ones with candidates."""
    found = find_symbols(g, query)
    if not found:
        near = find_symbols(g, query.rsplit(".", 1)[-1], fuzzy=True)[:8]
        hint = ("; did you mean: " + ", ".join(g.nodes[i].qualname for i in near)) if near else ""
        raise QueryError("no symbol or file matches %r%s" % (query, hint))
    targets, ambiguous = pick_targets(g, found)
    if ambiguous:
        raise QueryError("%r is ambiguous, be more specific:" % query,
                         ["  %-11s %s  (%s)" % (g.nodes[i].kind, g.nodes[i].qualname, g.nodes[i].loc())
                          for i in ambiguous[:20]])
    return targets


def find_rows(g, pattern, limit=40, kind=None):
    """(rows, total) for a name search; ``kind`` narrows to one symbol kind (class, method, ...)."""
    found = find_symbols(g, pattern, fuzzy=True)
    if kind:
        found = [i for i in found if g.nodes[i].kind == kind]
    rows = [{"kind": g.nodes[i].kind, "qualname": g.nodes[i].qualname, "loc": g.nodes[i].loc()} for i in found[:limit]]
    return rows, len(found)


def symbol_impact(repo, queries, remove=False, depth=DEFAULT_DEPTH, min_conf=MIN_CONF) -> dict:
    """Blast radius of changing (or removing) the named symbols or files."""
    g, seeds = repo.g, []
    for q in queries:
        seeds += expand_seeds(g, resolve(g, q))
    return analyze(g, seeds, repo.signals, remove=remove, max_depth=depth, min_conf=min_conf)


def diff_impact(repo, spec="HEAD", remove=False, depth=DEFAULT_DEPTH, min_conf=MIN_CONF, jobs=None, graphs=None) -> dict:
    """Blast radius of a git diff: uncommitted work against BASE (default HEAD), or BASE..TARGET.

    The graph is built as the code was at BASE, so edited and deleted code is still there to start
    from. When no .py/.java file differs the result is {"no_changes": True, "diff": {...}}.
    ``graphs`` is an optional dict used to reuse the BASE graph between calls (keyed by commit).
    """
    if not is_git_repo(repo.root):
        raise QueryError("a diff needs a git repository, and %s is not inside one" % repo.root)
    base, _, target = (spec or "HEAD").partition("..")
    base, target = base or "HEAD", target or None
    for rev in (base, target):
        if rev is not None and not _REV.match(rev):
            raise QueryError("not a git revision: %r (use a commit, branch or tag such as HEAD~1 or origin/main)" % rev)
    sha = gitsig.resolve_rev(repo.root, base)
    if sha is None:
        raise QueryError("unknown revision %r" % base)
    if target is not None and gitsig.resolve_rev(repo.root, target) is None:
        raise QueryError("unknown revision %r" % target)
    key = (repo.root, sha)
    g = graphs.get(key) if graphs is not None else None
    if g is None:
        srcs, fill = revision_sources(repo.root, base)
        g = build_graph(srcs, cache=repo.store, jobs=jobs, fill=fill)
        if graphs is not None:
            while len(graphs) >= 2:                      # a couple of base commits is all an edit loop needs
                graphs.pop(next(iter(graphs)))
            graphs[key] = g
    info = {"base": base, "target": target or "working tree"}
    hunks = gitsig.diff_hunks(repo.root, base, target)
    seeds, new_files, seed_conf = [], [], {}
    for path, h in sorted(hunks.items()):
        if h["status"] == "A" or path not in g.files:
            new_files.append(path)
        elif h["status"] == "D":
            seeds += expand_seeds(g, [g.files[path]])
        else:
            seeds += seeds_from_hunks(g, path, h["old"], seed_conf)
    if not seeds and not new_files:
        return {"no_changes": True, "diff": info}
    res = analyze(g, seeds, repo.signals, remove=remove, max_depth=depth, min_conf=min_conf, seed_conf=seed_conf)
    res.update({"new_files": new_files, "diff": info})
    return res


def no_changes_text(res) -> str:
    target = res["diff"]["target"]
    return "no changes to .py/.java files between %s and %s" % (
        res["diff"]["base"], "the working tree" if target == "working tree" else target)
