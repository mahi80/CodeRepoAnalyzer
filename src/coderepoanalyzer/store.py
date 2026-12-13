"""SQLite persistence: the graph, per-file hashes (for freshness), git signals and the parse cache."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile

from . import __version__
from .extract import EXTRACT_VERSION
from .graph import Edge, Graph, Node

GRAPH_VERSION = 4      # bump when resolvers change what they emit, to force a rebuild

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS nodes(id INTEGER PRIMARY KEY, kind TEXT, name TEXT, qualname TEXT, file TEXT,
    line INT, end_line INT, lang TEXT, sig TEXT, doc TEXT, tags TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS edges(src INT, dst INT, kind TEXT, conf REAL, line INT, detail TEXT, count INT);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, sha TEXT, lang TEXT);
CREATE TABLE IF NOT EXISTS churn(file TEXT PRIMARY KEY, commits INT, lines INT);
CREATE TABLE IF NOT EXISTS cochange(a TEXT, b TEXT, n INT);
CREATE TABLE IF NOT EXISTS cache(sha TEXT, lang TEXT, ver INT, ir TEXT, PRIMARY KEY(sha, lang, ver));
CREATE INDEX IF NOT EXISTS edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS nodes_qual ON nodes(qualname);
"""


def default_db_path(repo: str) -> str:
    """<repo>/.cra/graph.db, or a temp location if the repo is read-only."""
    d = os.path.join(repo, ".cra")
    try:
        os.makedirs(d, exist_ok=True)
        gi = os.path.join(d, ".gitignore")
        if not os.path.exists(gi):
            with open(gi, "w") as fh:
                fh.write("*\n")              # never show up in `git status`
        return os.path.join(d, "graph.db")
    except OSError:
        h = hashlib.sha1(os.path.abspath(repo).encode()).hexdigest()[:12]
        d = os.path.join(tempfile.gettempdir(), "cra-" + h)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "graph.db")


class Store:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # ------------------------------------------------------------------ meta
    def get_meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, json.dumps(value)))

    def file_shas(self) -> dict:
        return dict(self.db.execute("SELECT path, sha FROM files"))

    def is_current(self, srcs) -> bool:
        if (self.get_meta("graph_version") != GRAPH_VERSION or self.get_meta("extract_version") != EXTRACT_VERSION
                or self.get_meta("tool_version") != __version__):
            return False
        return self.file_shas() == {s.path: s.sha for s in srcs}

    # ------------------------------------------------------------------ graph
    def save_graph(self, g: Graph, srcs, signals=None):
        db = self.db
        with db:
            for t in ("nodes", "edges", "files", "churn", "cochange"):
                db.execute("DELETE FROM %s" % t)
            db.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [(n.id, n.kind, n.name, n.qualname, n.file, n.line, n.end_line, n.lang, n.sig, n.doc,
                  json.dumps(sorted(n.tags)), json.dumps(n.meta)) for n in g.nodes])
            db.executemany(
                "INSERT INTO edges VALUES(?,?,?,?,?,?,?)",
                [(e.src, e.dst, e.kind, e.conf, e.line, e.detail, e.count) for e in g.edges()])
            db.executemany("INSERT INTO files VALUES(?,?,?)", [(s.path, s.sha, s.lang) for s in srcs])
            if signals:
                db.executemany("INSERT INTO churn VALUES(?,?,?)",
                               [(f, c, l) for f, (c, l) in signals.get("churn", {}).items()])
                db.executemany("INSERT INTO cochange VALUES(?,?,?)",
                               [(a, b, n) for (a, b), n in signals.get("cochange", {}).items()])
            self.set_meta("graph_version", GRAPH_VERSION)
            self.set_meta("extract_version", EXTRACT_VERSION)
            self.set_meta("tool_version", __version__)
            self.set_meta("graph_meta", g.meta)
            self.set_meta("signals_meta", {k: v for k, v in (signals or {}).items()
                                           if k not in ("churn", "cochange") and not k.startswith("_")})

    def load_graph(self):
        db = self.db
        rows = db.execute("SELECT id, kind, name, qualname, file, line, end_line, lang, sig, doc, tags, meta "
                          "FROM nodes ORDER BY id").fetchall()
        if not rows:
            return None
        g = Graph()
        for r in rows:
            n = Node(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], json.loads(r[10]), json.loads(r[11]))
            g.nodes.append(n)
            g.by_qual[n.qualname] = n.id
            g.out.append([])
            g.inc.append([])
            if n.kind == "file":
                g.files[n.file] = n.id
        for r in db.execute("SELECT src, dst, kind, conf, line, detail, count FROM edges"):
            e = Edge(*r)
            g.out[e.src].append(e)
            g.inc[e.dst].append(e)
            g._eidx[(e.src, e.dst, e.kind)] = e
        g.meta = self.get_meta("graph_meta", {}) or {}
        return g

    def load_signals(self) -> dict:
        sig = dict(self.get_meta("signals_meta", {}) or {})
        sig["churn"] = {f: (c, l) for f, c, l in self.db.execute("SELECT file, commits, lines FROM churn")}
        sig["cochange"] = {(a, b): n for a, b, n in self.db.execute("SELECT a, b, n FROM cochange")}
        return sig

    # ------------------------------------------------------------------ parse cache
    def cache_get(self, keys) -> dict:
        """keys: iterable of (sha, lang) -> {(sha, lang): ir_json}"""
        out = {}
        by_lang = {}
        for sha, lang in keys:
            by_lang.setdefault(lang, []).append(sha)
        for lang, shas in by_lang.items():
            for i in range(0, len(shas), 400):
                chunk = shas[i:i + 400]
                q = "SELECT sha, ir FROM cache WHERE ver=? AND lang=? AND sha IN (%s)" % ",".join("?" * len(chunk))
                for sha, ir in self.db.execute(q, [EXTRACT_VERSION, lang] + chunk):
                    out[(sha, lang)] = ir
        return out

    def cache_put(self, items):
        """items: iterable of (sha, lang, ir_json)"""
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO cache(sha, lang, ver, ir) VALUES(?,?,?,?)",
                                [(sha, lang, EXTRACT_VERSION, ir) for sha, lang, ir in items])
            self.db.execute("DELETE FROM cache WHERE ver<>?", (EXTRACT_VERSION,))
