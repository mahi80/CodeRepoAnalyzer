"""Pipeline: sources -> per-file IR (cached, parallel) -> resolvers -> tagged graph."""
from __future__ import annotations

import json
import os
import sys
import time

from . import gitsig
from .extract import extract_json, java_available
from .graph import Graph
from .resolve_java import JavaResolver
from .resolve_py import PyResolver
from .sources import is_git_repo, neutral_cwd, worktree_sources
from .store import Store, default_db_path
from .tags import finalize

PARALLEL_MIN_FILES = 80


def extract_all(srcs, cache=None, jobs=None, fill=None) -> list:
    """IR for every source. Uses the parse cache; parses the rest (in a process pool when worthwhile)."""
    keys = [(s.sha, s.lang) for s in srcs]
    cached = cache.cache_get(set(keys)) if cache is not None else {}
    missing, seen = [], set()
    for s in srcs:
        k = (s.sha, s.lang)
        if k not in cached and k not in seen:
            seen.add(k)
            missing.append(s)
    if fill is not None and missing:
        fill(missing)
    todo = [(s.path, s.lang, s.text or "") for s in missing]
    jobs = jobs or os.cpu_count() or 1
    results = None
    if len(todo) >= PARALLEL_MIN_FILES and jobs > 1:
        try:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor
            # Workers are started as fresh processes ("spawn"), never forked: this code also runs inside
            # the MCP server, where a thread is waiting on stdin, and a forked copy of that state freezes.
            # They also must not start inside the analysed repository (see sources.neutral_dir).
            with neutral_cwd():
                with ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context("spawn")) as ex:
                    results = list(ex.map(extract_json, todo, chunksize=16))
        except Exception:
            results = None                        # e.g. sandbox without fork/semaphores: fall back to serial
    if results is None:
        if sys.getrecursionlimit() < 6000:
            sys.setrecursionlimit(6000)
        results = [extract_json(t) for t in todo]
    fresh = {}
    for s, js in zip(missing, results):
        fresh[(s.sha, s.lang)] = js
    if cache is not None and fresh:
        cache.cache_put([(sha, lang, js) for (sha, lang), js in fresh.items() if '"nocache"' not in js])
    irs = []
    for s in srcs:
        k = (s.sha, s.lang)
        ir = json.loads(cached[k] if k in cached else fresh[k])
        ir["path"] = s.path                       # the same blob can live at several paths
        irs.append(ir)
    return irs


def build_graph(srcs, cache=None, jobs=None, fill=None) -> Graph:
    t0 = time.time()
    irs = extract_all(srcs, cache, jobs, fill)
    g = Graph()
    py = [ir for ir in irs if ir["lang"] == "python"]
    jv = [ir for ir in irs if ir["lang"] == "java"]
    if py:
        PyResolver(g, py).run()
    if jv:
        JavaResolver(g, jv).run()
    finalize(g)
    failed = [(ir["path"], ir["failed"]) for ir in irs if ir.get("failed")]
    g.meta = {
        "files": len(irs),
        "repaired": [ir["path"] for ir in irs if ir.get("repaired")][:50],
        "failed": failed[:50],
        "failed_count": len(failed),
        "java_parser": java_available() if jv else True,
        "build_seconds": round(time.time() - t0, 2),
    }
    return g


class Repo:
    """An indexed repository: graph + git signals, kept fresh automatically."""

    def __init__(self, root, graph, signals, store, rebuilt):
        self.root = root
        self.g = graph
        self.signals = signals
        self.store = store
        self.rebuilt = rebuilt


def open_repo(root, db=None, jobs=None, force=False, history=500, srcs=None) -> Repo:
    """Load the index for ``root``; (re)build it if it is missing or any file changed.

    ``srcs`` lets a caller that has already listed the working tree pass the listing in.
    """
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise SystemExit("not a directory: %s" % root)
    store = Store(db or default_db_path(root))
    if srcs is None:
        srcs = worktree_sources(root)
    if not force and store.is_current(srcs):
        g = store.load_graph()
        if g is not None:
            return Repo(root, g, store.load_signals(), store, False)
    g = build_graph(srcs, cache=store, jobs=jobs)
    signals = {"churn": {}, "cochange": {}, "commits": 0, "git": False}
    if is_git_repo(root):
        signals = gitsig.signals(gitsig.history(root, max_commits=history))
        signals["git"] = True
    g.meta["root"] = root
    store.save_graph(g, srcs, signals)
    return Repo(root, g, signals, store, True)
