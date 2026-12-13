"""Command line: cra index | map | explain | impact | find | backtest | chat | mcp | hermes

The index is built on first use and refreshed automatically whenever a file changes, so the usual
flow is simply:  cd <repo> && cra map
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import __version__, render, service
from . import backtest as bt
from .build import open_repo
from .impact import DEFAULT_DEPTH, MIN_CONF
from .overview import build_map, explain
from .service import QueryError
from .sources import is_git_repo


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


def _fail(err: QueryError):
    _note("cra: " + err.message)
    for line in err.details:
        _note(line)
    raise SystemExit(2)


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
    try:
        targets = service.resolve(repo.g, args.symbol)
    except QueryError as e:
        _fail(e)
    data = [explain(repo, t, limit=args.limit) for t in targets]
    if args.format == "json":
        print(json.dumps(data if len(data) > 1 else data[0], indent=2, default=str))
    else:
        sys.stdout.write("\n".join(render.render_explain(d, md=(args.format == "md")) for d in data))
    return 0


def cmd_find(args):
    repo = _open(args)
    rows, total = service.find_rows(repo.g, args.pattern, limit=args.limit)
    if args.format == "json":
        print(json.dumps(rows, indent=2))
    else:
        t = render.table(["KIND", "SYMBOL", "WHERE"], [[r["kind"], r["qualname"], r["loc"]] for r in rows],
                         md=(args.format == "md"), caps={1: 90, 2: 70}, indent="")
        print(t or "no match")
        if total > args.limit:
            print("... %d more (raise --limit)" % (total - args.limit))
    return 0


def cmd_impact(args):
    repo = _open(args)
    try:
        if args.diff is not None:
            res = service.diff_impact(repo, args.diff, remove=args.remove, depth=args.depth,
                                      min_conf=args.min_confidence, jobs=args.jobs)
            if res.get("no_changes"):
                print(service.no_changes_text(res))
                return 0
        else:
            if not args.targets:
                _die("give a symbol or file to analyse, or use --diff")
            res = service.symbol_impact(repo, args.targets, remove=args.remove, depth=args.depth,
                                        min_conf=args.min_confidence)
    except QueryError as e:
        _fail(e)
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


def cmd_mcp(args):
    from . import mcp_server
    if sys.stdin.isatty():
        _note("cra mcp speaks the MCP protocol on stdin/stdout and is meant to be started by an agent.\n"
              "To connect it to Hermes Agent run: cra hermes install      (Ctrl-D or Ctrl-C to leave)")
    return mcp_server.main(root=args.repo, jobs=args.jobs)


def cmd_chat(args):
    from . import chat
    if args.max_steps is None:
        args.max_steps = 30 if args.write else 12
    try:
        if args.logout:
            print("the saved key was removed" if chat.logout() else "there was no saved key")
            return 0
        if args.login:
            path = chat.login(provider=args.provider, model=args.model, base_url=args.base_url, log=_note)
            print("saved to %s\nnext: cra chat --check" % path)
            return 0
        return chat.run(args.repo, provider_name=args.provider, model=args.model, base_url=args.base_url,
                        question=args.question, max_steps=args.max_steps, jobs=args.jobs, write=args.write,
                        check_only=args.check)
    except chat.ChatError as e:
        _die(str(e))


def cmd_hermes(args):
    from . import hermes
    if args.action == "status":
        print(hermes.render_status(hermes.status(home=args.home, name=args.name)))
        return 0
    if args.action == "uninstall":
        r = hermes.uninstall(home=args.home, name=args.name, dry_run=args.dry_run)
        print(hermes.render_uninstall(r))
        return 0 if r["home_exists"] and not str(r["config"]).startswith("manual") else 1
    try:
        r = hermes.install(home=args.home, name=args.name, repo=args.repo, force=args.force, dry_run=args.dry_run)
    except ValueError as e:
        _die(str(e))
    print(hermes.render_install(r))
    return 0 if r["home_exists"] and r["config"] in ("added", "updated", "unchanged") else 1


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

    s = sub.add_parser("mcp", help="run as an MCP tool server on stdin/stdout, for Hermes Agent and other coding agents")
    s.add_argument("-C", "--repo", help="repository analysed by default (default: the directory the server is started in)")
    s.add_argument("-j", "--jobs", type=int, help="parser processes (default: CPU count)")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("chat", help="ask about the repo in plain language; --write lets it edit with your approval (needs a model API key)")
    s.add_argument("-C", "--repo", default=".", help="repository root (default: current directory)")
    s.add_argument("-q", "--question", help="ask one question, print the answer and exit")
    s.add_argument("--provider", choices=["anthropic", "openai", "bedrock"], help="default: picked from the keys in your environment")
    s.add_argument("--model", help="model name or id (needed for openai and bedrock)")
    s.add_argument("--base-url", help="endpoint for an OpenAI-compatible server, e.g. http://localhost:11434/v1")
    s.add_argument("--login", action="store_true",
                   help="ask for an API key once (hidden) and remember it on this computer; use with --provider/--model")
    s.add_argument("--logout", action="store_true", help="forget the key saved by --login")
    s.add_argument("--check", action="store_true", help="test the key, the model and tool calling with one tiny request, then exit")
    s.add_argument("--write", action="store_true",
                   help="let the model propose edits and test runs; each is shown and needs your yes")
    s.add_argument("--max-steps", type=int, default=None, help="tool rounds allowed per question (default 12, 30 with --write)")
    s.add_argument("-j", "--jobs", type=int, help="parser processes (default: CPU count)")
    s.set_defaults(fn=cmd_chat)

    s = sub.add_parser("hermes", help="connect to Hermes Agent: register the tool server and install the skill")
    s.add_argument("action", choices=["install", "status", "uninstall"])
    s.add_argument("--home", help="Hermes data folder (default: $HERMES_HOME, else ~/.hermes)")
    s.add_argument("--name", default="cra", help="name of the server entry in Hermes (default: cra)")
    s.add_argument("--repo", help="pin the server to one repository instead of the folder Hermes is started in")
    s.add_argument("--force", action="store_true", help="replace an existing entry of the same name")
    s.add_argument("--dry-run", action="store_true", help="show what would change and write nothing")
    s.set_defaults(fn=cmd_hermes)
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
