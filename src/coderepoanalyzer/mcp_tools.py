"""The analyzer as agent tools: names, input schemas and the functions behind them.

The tools only read source code. They answer from the same index the command line uses, kept in
<repo>/.cra/ and refreshed whenever a file changes, so an agent that has just edited a file gets
answers about the edited code.
"""
from __future__ import annotations

import hashlib
import os
import sys
import traceback

from . import render, service
from .build import Repo, open_repo
from .impact import DEFAULT_DEPTH
from .overview import build_map, explain
from .service import QueryError
from .sources import git, worktree_sources
from .store import Store, default_db_path

MAX_CHARS = 24000          # one tool result; enough for a full map, small enough for any context window
MAX_REPOS = 2              # graphs kept in memory between calls
KINDS = ["class", "interface", "enum", "record", "annotation", "function", "method", "constructor", "field", "variable"]

_REPO_ARG = {
    "type": "string",
    "description": "Absolute path of the repository to analyse. Leave out to use the directory the server was started in.",
}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

SPECS = [
    {
        "name": "repo_map",
        "title": "Repository map",
        "description": (
            "Overview of a Python/Java repository from its code graph: entry points (HTTP routes, CLIs, jobs), "
            "external systems it talks to (databases, queues, HTTP), data models, directory structure, the most "
            "depended-on symbols and git hotspots. Call this first in an unfamiliar repository."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": _REPO_ARG,
                "limit": {"type": "integer", "description": "Rows per section (default 15).", "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "find_symbol",
        "title": "Find a symbol",
        "description": (
            "Search classes, functions, methods and fields by name (case-insensitive substring). Returns kind, "
            "qualified name and file:line. Use it to get the exact name for explain_symbol or blast_radius."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Name or part of a name, e.g. 'place_order' or 'OrderService'."},
                "kind": {"type": "string", "enum": KINDS, "description": "Only this kind of symbol."},
                "repo": _REPO_ARG,
                "limit": {"type": "integer", "description": "Maximum rows (default 30).", "minimum": 1, "maximum": 200},
            },
            "required": ["query"],
        },
    },
    {
        "name": "explain_symbol",
        "title": "Explain a symbol",
        "description": (
            "Everything the code graph knows about one symbol or file: signature (inputs and outputs), what it "
            "calls, who calls it, the data models and external systems it touches, and the tests that exercise it."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string",
                           "description": "A bare name, Class.method, a dotted qualified name, or a file path relative to the repository."},
                "repo": _REPO_ARG,
                "limit": {"type": "integer", "description": "Maximum rows per section (default 40).", "minimum": 1, "maximum": 200},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "blast_radius",
        "title": "Blast radius of a planned change",
        "description": (
            "What is affected if the given symbols or files are changed, or deleted with remove=true: dependents "
            "ranked must-test / review / likely-safe with the path that links each one, hidden coupling from git "
            "history, and the tests to run. Call this before editing code."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                            "description": "Symbols or files you plan to change: bare name, Class.method, qualified name or file path."},
                "remove": {"type": "boolean", "description": "Treat the symbols as deleted: what breaks, what becomes dead code, which tests to delete or update (default false)."},
                "depth": {"type": "integer", "description": "Maximum hops to follow (default %d)." % DEFAULT_DEPTH, "minimum": 1, "maximum": 12},
                "include_safe": {"type": "boolean", "description": "Also list the likely-safe tier (default false)."},
                "repo": _REPO_ARG,
                "limit": {"type": "integer", "description": "Maximum rows per tier (default 40).", "minimum": 1, "maximum": 200},
            },
            "required": ["symbols"],
        },
    },
    {
        "name": "diff_impact",
        "title": "Blast radius of the current changes",
        "description": (
            "Blast radius of the actual changes: uncommitted edits and new files compared with `base` (default "
            "HEAD), or between two revisions when `target` is given. Lists the affected code and the tests to "
            "run. Call this after editing, before running tests or committing."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "base": {"type": "string", "description": "Revision to compare against: commit, branch or tag (default HEAD)."},
                "target": {"type": "string", "description": "Second revision. Leave out to use the working tree, uncommitted changes included."},
                "depth": {"type": "integer", "description": "Maximum hops to follow (default %d)." % DEFAULT_DEPTH, "minimum": 1, "maximum": 12},
                "include_safe": {"type": "boolean", "description": "Also list the likely-safe tier (default false)."},
                "repo": _REPO_ARG,
                "limit": {"type": "integer", "description": "Maximum rows per tier (default 40).", "minimum": 1, "maximum": 200},
            },
        },
    },
]
for _s in SPECS:
    _s["annotations"] = dict(_READ_ONLY)


# ---------------------------------------------------------------------- argument handling
def _int(args, key, default, lo, hi):
    v = args.get(key)
    if v is None:
        return default
    if isinstance(v, str) and v.strip().lstrip("+-").isdigit():
        v = int(v.strip())
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int):
        raise QueryError("`%s` must be a whole number" % key)
    return max(lo, min(hi, v))


def _bool(args, key, default=False):
    v = args.get(key)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "yes", "no", "1", "0"):
        return v.strip().lower() in ("true", "yes", "1")
    if isinstance(v, int):
        return bool(v)
    raise QueryError("`%s` must be true or false" % key)


def _str(args, key, required=False):
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise QueryError("`%s` is required" % key)
        return None
    if not isinstance(v, str):
        raise QueryError("`%s` must be a string" % key)
    return v.strip()


def _impact_text(res, args):
    text = render.render_impact(res, md=True, show_all=_bool(args, "include_safe"), limit=_int(args, "limit", 40, 1, 200))
    return text.replace("list them with --all", "list them with include_safe: true")


def _clip(text):
    if len(text) <= MAX_CHARS:
        return text
    cut = text.rfind("\n", 0, MAX_CHARS)
    return (text[:cut if cut > 0 else MAX_CHARS]
            + "\n\n[output cut at %d characters: lower `limit`, or ask about a narrower symbol]\n" % MAX_CHARS)


# ---------------------------------------------------------------------- the tools
class Toolbox:
    """Runs tool calls against repositories, keeping the last graphs in memory between calls."""

    def __init__(self, root=None, jobs=None):
        self.root = os.path.abspath(root or os.getcwd())
        self.jobs = jobs
        self._graphs = {}          # root -> (fingerprint of the working tree, graph, git signals)
        self._base_graphs = {}     # (root, commit) -> graph, for diff_impact
        self._tops = {}            # root -> enclosing git work tree, or None

    def specs(self) -> list:
        return SPECS

    def names(self) -> list:
        return [s["name"] for s in SPECS]

    def call(self, name, args):
        """(text, is_error). Never raises: a failed call is an answer the agent can act on."""
        fn = getattr(self, "_tool_" + name, None) if name in self.names() else None
        if fn is None:
            raise KeyError(name)
        repo = None
        try:
            repo = self._open(args)
            return _clip(self._notes(repo) + fn(repo, args)), False
        except QueryError as e:
            return e.text(), True
        except SystemExit as e:                      # the builder's way of saying "cannot open this"
            return str(e), True
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            return "internal error in %s: %s: %s" % (name, type(e).__name__, e), True
        finally:
            if repo is not None:
                repo.store.close()                   # no file handle is kept open between calls

    # ------------------------------------------------------------------ plumbing
    def _open(self, args) -> Repo:
        root = _str(args, "repo")
        root = os.path.abspath(os.path.expanduser(root)) if root else self.root
        if not os.path.isdir(root):
            raise QueryError("not a directory: %s (pass the absolute path of the repository as `repo`)" % root)
        srcs = worktree_sources(root)
        if not srcs:
            raise QueryError("no .py or .java files found under %s (pass the repository path as `repo`)" % root)
        fp = hashlib.sha1("\n".join("%s %s" % (s.path, s.sha) for s in srcs).encode("utf8", "replace")).hexdigest()
        hit = self._graphs.get(root)
        if hit is not None and hit[0] == fp:
            return Repo(root, hit[1], hit[2], Store(default_db_path(root)), False)
        repo = open_repo(root, jobs=self.jobs, srcs=srcs)
        self._graphs.pop(root, None)
        while len(self._graphs) >= MAX_REPOS:
            self._graphs.pop(next(iter(self._graphs)))
        self._graphs[root] = (fp, repo.g, repo.signals)
        return repo

    def _top(self, root):
        if root not in self._tops:
            out = git(root, "rev-parse", "--show-toplevel")
            self._tops[root] = out.strip() if out and out.strip() else None
        return self._tops[root]

    def _notes(self, repo) -> str:
        notes = ["repo: %s" % repo.root]
        top = self._top(repo.root)
        if top and os.path.realpath(top) != os.path.realpath(repo.root):
            notes.append("note: this directory is part of the git repository at %s; code outside it is not in the "
                         "graph. Pass repo=%s to cover the whole repository." % (top, top))
        if not repo.g.meta.get("java_parser", True):
            notes.append("note: Java files were skipped because the parser is not installed "
                         "(pip install tree-sitter tree-sitter-java).")
        failed = repo.g.meta.get("failed_count", 0)
        if failed:
            notes.append("note: %d file(s) could not be parsed and are missing from the graph (see repo_map)." % failed)
        return "\n".join(notes) + "\n\n"

    # ------------------------------------------------------------------ tools
    def _tool_repo_map(self, repo, args):
        return render.render_map(build_map(repo, limit=_int(args, "limit", 15, 1, 100)), md=True)

    def _tool_find_symbol(self, repo, args):
        query = _str(args, "query", required=True)
        kind = _str(args, "kind")
        if kind and kind not in KINDS:
            raise QueryError("`kind` must be one of: " + ", ".join(KINDS))
        limit = _int(args, "limit", 30, 1, 200)
        rows, total = service.find_rows(repo.g, query, limit=limit, kind=kind)
        if not rows:
            return "no symbol matches %r\n" % query
        out = render.table(["KIND", "SYMBOL", "WHERE"], [[r["kind"], r["qualname"], r["loc"]] for r in rows],
                           md=True, caps={1: 110, 2: 90}, indent="")
        if total > limit:
            out += "\n\n... %d more (raise `limit` or narrow the query)" % (total - limit)
        return out + "\n"

    def _tool_explain_symbol(self, repo, args):
        symbol = _str(args, "symbol", required=True)
        limit = _int(args, "limit", 40, 1, 200)
        targets = service.resolve(repo.g, symbol)
        return "\n".join(render.render_explain(explain(repo, t, limit=limit), md=True) for t in targets)

    def _tool_blast_radius(self, repo, args):
        symbols = args.get("symbols")
        if symbols is None:
            symbols = args.get("symbol")                 # a forgivable slip
        if isinstance(symbols, str):
            symbols = [symbols]
        if not isinstance(symbols, list) or not symbols or not all(isinstance(s, str) and s.strip() for s in symbols):
            raise QueryError("`symbols` must be a list of one or more names, e.g. [\"OrderService.place_order\"]")
        res = service.symbol_impact(repo, [s.strip() for s in symbols[:50]], remove=_bool(args, "remove"),
                                    depth=_int(args, "depth", DEFAULT_DEPTH, 1, 12))
        return _impact_text(res, args)

    def _tool_diff_impact(self, repo, args):
        base = _str(args, "base") or "HEAD"
        target = _str(args, "target")
        res = service.diff_impact(repo, base + (".." + target if target else ""),
                                  depth=_int(args, "depth", DEFAULT_DEPTH, 1, 12), jobs=self.jobs,
                                  graphs=self._base_graphs)
        if res.get("no_changes"):
            return service.no_changes_text(res) + "\n"
        return _impact_text(res, args)
