"""Command line: cra index | map | explain | impact | find | backtest

The index is built on first use and refreshed automatically whenever a file changes, so the usual
flow is simply:  cd <repo> && cra map
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import __version__, gitsig, render
from . import backtest as bt
from .build import build_graph, open_repo
from .impact import DEFAULT_DEPTH, MIN_CONF, analyze, expand_seeds, find_symbols, pick_targets, seeds_from_hunks
from .overview import build_map, explain
from .sources import is_git_repo, revision_sources


def _note(msg):
    print(msg, file=sys.stderr)


def _die(msg, code=2):
    _note("cra: " + msg)
    raise SystemExit(code)


def _open(args):
    root = getattr(args, "path", None) or args.repo
    t0 = time.time()
    repo = open_repo(root, db=args.db, jobs=args.jobs, force=getattr(args, "force", False))
    if not repo.g.files:
        _die("no .py or .java files found under %s" % repo.root)
    if repo.rebuilt:
        _note("indexed %d files in %.1fs -> %s" % (len(repo.g.files), time.time() - t0, repo.store.path))
    if not repo.g.meta.get("java_parser", True):
        _note("warning: Java files skipped (pip install tree-sitter tree-sitter-java)")
    return repo


def _emit(args, data, text_fn, **kw):
    if args.format == "json":
        print(json.dumps(data, indent=2, default=str))
    else:
        sys.stdout.write(text_fn(data, md=(args.format == "md"), **kw))


def _resolve(repo, query):
    g = repo.g
    found = find_symbols(g, query)
    if not found:
        near = find_symbols(g, query.rsplit(".", 1)[-1], fuzzy=True)[:8]
        hint = ("; did you mean: " + ", ".join(g.nodes[i].qualname for i in near)) if near else ""
        _die("no symbol or file matches %r%s" % (query, hint))
    targets, ambiguous = pick_targets(g, found)
    if ambiguous:
        _note("cra: %r is ambiguous, be more specific:" % query)
        for i in ambiguous[:20]:
            n = g.nodes[i]
            _note("  %-11s %s  (%s)" % (n.kind, n.qualname, n.loc()))
        raise SystemExit(2)
    return targets


# ---------------------------------------------------------------------- commands
def cmd_index(args):
    args.force = True if args.force else False
    repo = _open(args)
    st = repo.g.stats()
    out = {
        "root": repo.root, "db": repo.store.path, "rebuilt": repo.rebuilt, "files": st["files_by_lang"],
        "nodes": st["nodes"], "edges": st["edges"], "confidence": st["confidence"],
        "unparsed_files": repo.g.meta.get("failed_count", 0), "git_commits_read": (repo.signals or {}).get("commits", 0),
    }
    if args.format == "json":
        print(json.dumps(out, indent=2))
        return 0
    print("index: %s" % out["db"])
    print("files: " + ", ".join("%s %d" % kv for kv in sorted(out["files"].items())))
    print("symbols: " + ", ".join("%s %d" % kv for kv in sorted(out["nodes"].items()) if kv[0] not in ("file", "external")))
    print("edges: " + ", ".join("%s %d" % kv for kv in sorted(out["edges"].items())))
    c = out["confidence"]
    print("link confidence: resolved %d, inferred %d, ambiguous %d" % (c["resolved"], c["inferred"], c["ambiguous"]))
    if out["unparsed_files"]:
        print("unparsed files: %d (see `cra map`)" % out["unparsed_files"])
    print("git commits read: %d" % out["git_commits_read"])
    return 0


def cmd_map(args):
    repo = _open(args)
    _emit(args, build_map(repo, limit=args.limit), render.render_map)
    return 0


def cmd_explain(args):
    repo = _open(args)
    targets = _resolve(repo, args.symbol)
    data = [explain(repo, t, limit=args.limit) for t in targets]
    if args.format == "json":
        print(json.dumps(data if len(data) > 1 else data[0], indent=2, default=str))
    else:
        sys.stdout.write("\n".join(render.render_explain(d, md=(args.format == "md")) for d in data))
    return 0


def cmd_find(args):
    repo = _open(args)
    g = repo.g
    found = find_symbols(g, args.pattern, fuzzy=True)
    rows = [{"kind": g.nodes[i].kind, "qualname": g.nodes[i].qualname, "loc": g.nodes[i].loc()} for i in found[:args.limit]]
    if args.format == "json":
        print(json.dumps(rows, indent=2))
    else:
        t = render.table(["KIND", "SYMBOL", "WHERE"], [[r["kind"], r["qualname"], r["loc"]] for r in rows],
                         md=(args.format == "md"), caps={1: 90, 2: 70}, indent="")
        print(t or "no match")
        if len(found) > args.limit:
            print("... %d more (raise --limit)" % (len(found) - args.limit))
    return 0


def cmd_impact(args):
    repo = _open(args)
    g, extra = repo.g, {}
    if args.diff is not None:
        if not is_git_repo(repo.root):
            _die("--diff needs a git repository")
        base, _, target = args.diff.partition("..")
        base, target = base or "HEAD", target or None
        if gitsig.resolve_rev(repo.root, base) is None:
            _die("unknown revision %r" % base)
        srcs, fill = revision_sources(repo.root, base)        # the graph as it was before the change
        g = build_graph(srcs, cache=repo.store, jobs=args.jobs, fill=fill)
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
            print("no changes to .py/.java files between %s and %s" % (base, target or "the working tree"))
            return 0
        extra = {"new_files": new_files, "diff": {"base": base, "target": target or "working tree"}}
    else:
        if not args.targets:
            _die("give a symbol or file to analyse, or use --diff")
        seeds, seed_conf = [], None
        for q in args.targets:
            seeds += expand_seeds(g, _resolve(repo, q))
    res = analyze(g, seeds, repo.signals, remove=args.remove, max_depth=args.depth, min_conf=args.min_confidence,
                  seed_conf=seed_conf)
    res.update(extra)
    _emit(args, res, render.render_impact, show_all=args.all, limit=args.limit)
    return 0


def cmd_backtest(args):
    repo = _open(args)
    if not is_git_repo(repo.root):
        _die("backtest needs git history")

    def progress(i, n, row):
        _note("[%d/%d] %s  %d files  predicted %d/%d" % (i, n, row["sha"], row["files"], row["graph"], row["others"]))

    res = bt.run(repo.root, commits=args.commits, max_files=args.max_files, depth=args.depth,
                 cache=repo.store, jobs=args.jobs, progress=None if args.format == "json" else progress)
    _emit(args, res, render.render_backtest)
    return 0


# ---------------------------------------------------------------------- parser
def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", "--repo", default=".", help="repository root (default: current directory)")
    common.add_argument("--db", help="index file (default: <repo>/.cra/graph.db)")
    common.add_argument("-f", "--format", choices=["text", "md", "json"], default="text",
                        help="md is handy for pasting into a doc or an AI assistant")
    common.add_argument("-j", "--jobs", type=int, help="parser processes (default: CPU count)")

    p = argparse.ArgumentParser(prog="cra", description="Understand a repo: map it, explain symbols, "
                                "measure the blast radius of a change. Python and Java.")
    p.add_argument("--version", action="version", version="coderepoanalyzer " + __version__)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    s = sub.add_parser("index", parents=[common], help="build or refresh the index (other commands do this automatically)")
    s.add_argument("path", nargs="?", help="repository root")
    s.add_argument("--force", action="store_true", help="rebuild even if nothing changed")
    s.set_defaults(fn=cmd_index)

    s = sub.add_parser("map", parents=[common], help="overview: inputs, outputs, data models, structure, hubs, hotspots")
    s.add_argument("path", nargs="?", help="repository root")
    s.add_argument("--limit", type=int, default=15, help="rows per section (default 15)")
    s.set_defaults(fn=cmd_map)

    s = sub.add_parser("explain", parents=[common], help="one symbol or file: input, output, callers, callees, tests")
    s.add_argument("symbol", help="name, Class.method, qualified name or file path")
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(fn=cmd_explain)

    s = sub.add_parser("find", parents=[common], help="search symbols by name")
    s.add_argument("pattern")
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(fn=cmd_find)

    s = sub.add_parser("impact", parents=[common], help="blast radius of changing or removing symbols, files or a diff")
    s.add_argument("targets", nargs="*", help="symbols or files you plan to change")
    s.add_argument("--diff", nargs="?", const="HEAD", metavar="BASE[..TARGET]",
                   help="use a git diff as the change: uncommitted work vs BASE (default HEAD), or BASE..TARGET")
    s.add_argument("--remove", action="store_true", help="treat the targets as deleted: breakages, dead code, tests")
    s.add_argument("--depth", type=int, default=DEFAULT_DEPTH, help="max hops (default %d)" % DEFAULT_DEPTH)
    s.add_argument("--min-confidence", type=float, default=MIN_CONF, help="drop paths below this (default %.2f)" % MIN_CONF)
    s.add_argument("--all", action="store_true", help="also list likely-safe hits")
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(fn=cmd_impact)

    s = sub.add_parser("backtest", parents=[common], help="replay git history to measure how well the radius predicts real co-changes")
    s.add_argument("path", nargs="?", help="repository root")
    s.add_argument("--commits", type=int, default=20, help="usable commits to evaluate (default 20)")
    s.add_argument("--max-files", type=int, default=12, help="skip commits touching more source files than this")
    s.add_argument("--depth", type=int, default=4, help="radius depth used for the test (default 4)")
    s.set_defaults(fn=cmd_backtest)
    return p


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):          # never crash on a terminal with a narrow encoding
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return 0
    try:
        return args.fn(args) or 0
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
