"""Text and markdown rendering of the data produced by overview / impact / backtest."""
from __future__ import annotations

ENTRY_LABEL = {
    "http": "HTTP routes", "cli": "CLI commands", "main": "main()", "script": "Scripts (__main__)",
    "task": "Background tasks", "scheduled": "Scheduled jobs", "listener": "Event / message listeners",
    "lambda": "Lambda handlers",
}


ELLIPSIS = ".."        # ASCII on purpose: output must survive any terminal encoding


def _clip(s, n):
    """Shorten to n characters. Paths keep both ends (src/../owner/Owner.java:42), text keeps its start."""
    s = "" if s is None else str(s)
    if len(s) <= n:
        return s
    if "/" in s and " " not in s:
        parts = s.split("/")
        for keep in (3, 2, 1):
            if len(parts) > keep + 1:
                cand = parts[0] + "/" + ELLIPSIS + "/" + "/".join(parts[-keep:])
                if len(cand) <= n:
                    return cand
        tail = parts[-1]
        if len(tail) + len(ELLIPSIS) + 1 <= n:
            return ELLIPSIS + "/" + tail
        return ELLIPSIS + tail[-max(1, n - len(ELLIPSIS)):]
    return s[:max(1, n - len(ELLIPSIS))] + ELLIPSIS


def table(headers, rows, md=False, caps=None, indent="  "):
    rows = [["" if c is None else str(c) for c in r] for r in rows]
    if not rows:
        return ""
    if md:
        out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
        out += ["| " + " | ".join(c.replace("|", "\\|") for c in r) + " |" for r in rows]
        return "\n".join(out)
    caps = caps or {}
    rows = [[_clip(c, caps.get(i, 64)) for i, c in enumerate(r)] for r in rows]
    w = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            w[i] = max(w[i], len(c))
    out = [indent + "  ".join(h.ljust(w[i]) for i, h in enumerate(headers)).rstrip(),
           indent + "  ".join("-" * w[i] for i in range(len(headers)))]
    out += [indent + "  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    return "\n".join(out)


class Doc:
    def __init__(self, md=False):
        self.md = md
        self.lines = []

    def title(self, text):
        self.lines.append(("# " + text) if self.md else text)

    def h(self, text):
        self.lines.append("")
        self.lines.append(("## " + text) if self.md else text.upper())

    def sub(self, text):
        self.lines.append(("**%s**" % text) if self.md else "  " + text)
        if self.md:
            self.lines.append("")

    def p(self, text):
        self.lines.append(text if self.md else "  " + text)

    def table(self, headers, rows, caps=None, limit=None, indent="  "):
        total = len(rows)
        if limit is not None and total > limit:
            rows = rows[:limit]
        t = table(headers, rows, self.md, caps, indent)
        if t:
            if self.md:
                self.lines.append("")
            self.lines.append(t)
            if limit is not None and total > limit:
                self.p("... %d more (raise --limit)" % (total - limit))
            if self.md:
                self.lines.append("")

    def text(self):
        return "\n".join(self.lines).rstrip() + "\n"


def _pct(a, b):
    return "%d%%" % round(100.0 * a / b) if b else "n/a"


# ---------------------------------------------------------------------- map
def render_map(d, md=False):
    doc = Doc(md)
    limit = d["limit"]
    doc.title("REPO MAP  %s" % d["root"])
    langs = ", ".join("%s %d" % (k, v) for k, v in sorted(d["languages"].items()))
    doc.p("%d files (%s) | %d symbols" % (d["files"], langs, d["symbols"]))
    c = d["confidence"]
    tot = sum(c.values())
    if tot:
        doc.p("links between symbols: %s resolved, %s inferred, %s ambiguous (of %d)"
              % (_pct(c["resolved"], tot), _pct(c["inferred"], tot), _pct(c["ambiguous"], tot), tot))
    if d["failed_count"]:
        doc.p("WARNING: %d file(s) could not be parsed, e.g. %s (%s)"
              % (d["failed_count"], d["failed"][0][0], d["failed"][0][1]))
    if d.get("repaired"):
        doc.p("note: %d file(s) use syntax newer than this Python (%s); the unsupported statements were skipped"
              % (len(d["repaired"]), ", ".join(d["repaired"][:3])))
    if not d["java_parser"]:
        doc.p("WARNING: Java files were skipped: install tree-sitter and tree-sitter-java to analyse them")

    doc.h("Inputs: entry points")
    if not d["entries"]:
        doc.p("none detected (no route decorators/annotations, main functions or task handlers found)")
    order = ["http", "cli", "main", "script", "task", "scheduled", "listener", "lambda"]
    for kind in order + sorted(k for k in d["entries"] if k not in order):
        rows = d["entries"].get(kind)
        if not rows:
            continue
        doc.sub("%s (%d)" % (ENTRY_LABEL.get(kind, kind), len(rows)))
        if kind == "http":
            doc.table(["METHOD", "PATH", "HANDLER", "WHERE"],
                      [[r["method"], r["path"], r["name"], r["loc"]] for r in rows],
                      caps={1: 44, 2: 44, 3: 70}, limit=limit, indent="    ")
        else:
            doc.table(["ENTRY", "WHERE"], [[r["name"], r["loc"]] for r in rows], caps={0: 60, 1: 70},
                      limit=limit, indent="    ")

    doc.h("Outputs: external systems the code talks to")
    if not d["outputs"]:
        doc.p("no known I/O library detected (see 'other dependencies' below)")
    else:
        rows = []
        for cat in sorted(d["outputs"], key=lambda k: -sum(r["symbols"] for r in d["outputs"][k])):
            for r in d["outputs"][cat]:
                rows.append([d["io_labels"].get(cat, cat), r["name"], r["symbols"], r["files"], ", ".join(r["examples"][:2])])
        doc.table(["KIND", "LIBRARY", "USED BY", "FILES", "E.G."], rows, caps={1: 46, 4: 70}, limit=limit * 2)

    doc.h("Data models (%d)" % len(d["models"]))
    doc.table(["MODEL", "KIND", "FIELDS", "USED BY", "WHERE"],
              [[m["name"], m["kind"], _clip(", ".join(m["fields"]), 44) or "-", m["used_by"], m["loc"]] for m in d["models"]],
              caps={0: 36, 2: 46, 4: 70}, limit=limit)

    doc.h("Structure")
    doc.table(["DIRECTORY", "FILES", "SYMBOLS", "ENTRY POINTS", "TESTS"],
              [[a["dir"], a["files"], a["symbols"], a["entries"] or "", a["tests"] or ""] for a in d["areas"]],
              caps={0: 70}, limit=limit * 2)

    doc.h("Hubs: most depended-on symbols (change these carefully)")
    doc.table(["SYMBOL", "KIND", "DEPENDENTS", "WHERE"],
              [[h["name"], h["kind"], h["dependents"], h["loc"]] for h in d["hubs"]], caps={0: 50, 3: 70})

    if d["git"]["enabled"]:
        doc.h("Hotspots: most-changed files (last %d commits)" % d["git"]["commits"])
        doc.table(["FILE", "COMMITS", "LINES CHANGED", "SYMBOLS"],
                  [[h["file"], h["commits"], h["lines_changed"], h["symbols"]] for h in d["hotspots"]], caps={0: 80})
    else:
        doc.h("Hotspots")
        doc.p("no git history available here: churn and co-change signals are off")

    t = d["tests"]
    doc.h("Tests")
    doc.p("%d test functions in %d files; %s of %d functions/methods are reachable from a test (static estimate)"
          % (t["functions"], t["files"], _pct(t["reached"], t["callables"]), t["callables"]))
    if d["other_dependencies"]:
        doc.h("Other dependencies")
        doc.p(", ".join("%s (%d)" % (r["name"], r["symbols"] or r["files"]) for r in d["other_dependencies"][:limit * 2]))
    return doc.text()


# ---------------------------------------------------------------------- explain
def render_explain(d, md=False):
    doc = Doc(md)
    doc.title("%s  [%s]  %s" % (d["name"], d["kind"], d["loc"]))
    if d.get("signature"):
        doc.p(d["signature"])
    if d.get("doc"):
        doc.p('"%s"' % d["doc"])
    if d.get("route"):
        doc.p("route: %s %s" % (d["route"]["method"], d["route"]["path"]))
    tags = [t for t in d.get("tags", [])]
    if tags:
        doc.p("tags: " + ", ".join(tags))
    k = d["kind"]
    if k in ("function", "method", "constructor"):
        doc.h("Input")
        if d["params"]:
            cols = max(2, max(len(p) for p in d["params"]))
            doc.table(["PARAM", "TYPE", "BOUND FROM"][:cols],
                      [[p[i] if i < len(p) else "" for i in range(cols)] for p in d["params"]])
        else:
            doc.p("no parameters")
        doc.h("Output")
        doc.p("returns: %s" % (d.get("returns") or "(not declared)"))
        if d["reaches"]:
            for cat, r in sorted(d["reaches"].items()):
                doc.p("%s via %s  [%s]" % (cat, " -> ".join(r["path"][-4:]), r["external"]))
        else:
            doc.p("no external I/O reachable through resolved calls")
        doc.h("Calls (%d%s)" % (len(d["callees"]), "+" if d["callees_more"] else ""))
        doc.table(["CALLEE", "KIND", "CONFIDENCE", "WHERE"],
                  [[r["name"], r["kind"], r["confidence"], r["loc"]] for r in d["callees"]], caps={0: 50, 3: 70})
        if d["reads"]:
            doc.h("Reads / writes")
            doc.table(["SYMBOL", "KIND", "WHERE"], [[r["name"], r["kind"], r["loc"]] for r in d["reads"]], caps={0: 50, 2: 70})
        if d["types"]:
            doc.h("Types and models mentioned")
            doc.p(", ".join(r["name"] for r in d["types"]))
        if d["external"]:
            doc.h("External calls")
            doc.table(["LIBRARY", "WHAT", "I/O"], [[e[0], e[1], e[2]] for e in d["external"]], caps={0: 46, 1: 50})
        doc.h("Called by (%d%s)" % (len(d["callers"]), "+" if d["callers_more"] else ""))
        doc.table(["CALLER", "KIND", "CONFIDENCE", "WHERE"],
                  [[r["name"] + (" (test)" if r["test"] else ""), r["kind"], r["confidence"], r["loc"]] for r in d["callers"]],
                  caps={0: 56, 3: 70})
        if d["overrides"] or d["overridden_by"]:
            doc.h("Overrides")
            if d["overrides"]:
                doc.p("overrides: " + ", ".join(d["overrides"]))
            if d["overridden_by"]:
                doc.p("overridden by: " + ", ".join(d["overridden_by"]))
        if d["entry_points"]:
            doc.h("Entry points that reach it")
            doc.table(["ENTRY", "ROUTE", "HOPS"],
                      [[r["name"], ("%s %s" % (r["route"]["method"], r["route"]["path"])) if r.get("route") else r["entry"], r["dist"]]
                       for r in d["entry_points"]], caps={0: 50, 1: 50})
        doc.h("Tests that reach it (%d)" % len(d["tests"]))
        if d["tests"]:
            doc.table(["TEST", "HOPS", "WHERE"], [[r["name"], r["dist"], r["loc"]] for r in d["tests"]], caps={0: 60, 2: 70})
        else:
            doc.p("none found statically: write a characterization test before changing it")
    elif k in ("class", "interface", "enum", "record", "annotation"):
        if d["bases"]:
            doc.p("extends/implements: " + ", ".join("%s%s" % (b["name"], (" (%s)" % b["detail"]) if b["detail"] else "") for b in d["bases"]))
        if d.get("annotations"):
            doc.p("annotations: " + ", ".join(d["annotations"]))
        if d["io"]:
            doc.p("I/O: " + ", ".join("%s (%s)" % (c, e) for c, e in d["io"]))
        if d["fields"]:
            doc.h("Fields (%d)" % len(d["fields"]))
            doc.table(["FIELD", "TYPE"], [[f[0], f[1]] for f in d["fields"]], caps={1: 70})
        if d["methods"]:
            doc.h("Methods (%d)" % len(d["methods"]))
            doc.table(["SIGNATURE", "NOTES", "WHERE"],
                      [[m["signature"], ("%s %s" % (m["route"]["method"], m["route"]["path"])) if m.get("route")
                        else ", ".join(t for t in m["tags"]), m["loc"]] for m in d["methods"]], caps={0: 78, 1: 36, 2: 60})
        if d["subclasses"]:
            doc.h("Subclasses / implementations")
            doc.table(["TYPE", "WHERE"], [[r["name"], r["loc"]] for r in d["subclasses"]], caps={0: 50, 1: 70})
        doc.h("Used by (%d%s)" % (len(d["used_by"]), "+" if d["used_by_more"] else ""))
        doc.table(["SYMBOL", "KIND", "WHERE"], [[r["name"], r["kind"], r["loc"]] for r in d["used_by"]], caps={0: 56, 2: 70})
    elif k == "file":
        if d.get("module"):
            doc.p("module/package: %s" % d["module"])
        if d.get("failed"):
            doc.p("WARNING: not parsed (%s)" % d["failed"])
        doc.h("Declares (%d)" % len(d["symbols"]))
        doc.table(["SYMBOL", "KIND", "SIGNATURE", "WHERE"],
                  [[s["name"], s["kind"], s["signature"], s["loc"]] for s in d["symbols"]], caps={0: 36, 2: 70, 3: 50})
        doc.h("Imports")
        doc.p(", ".join(d["imports"]) or "nothing")
        doc.h("Imported by")
        doc.p(", ".join(d["imported_by"]) or "nothing in this repo")
    else:
        if d.get("type"):
            doc.p("type: %s" % d["type"])
        doc.h("Used by (%d)" % len(d["used_by"]))
        doc.table(["SYMBOL", "KIND", "WHERE"], [[r["name"], r["kind"], r["loc"]] for r in d["used_by"]], caps={0: 56, 2: 70})
    return doc.text()


# ---------------------------------------------------------------------- impact
def _via(r):
    path = r["via"]
    if len(path) > 4:
        path = path[:2] + ["..."] + path[-1:]
    return " -> ".join(path)


def _hit_rows(rows):
    return [["%.2f" % r["score"], r["name"], r["kind"], r["dist"], r["confidence"],
             ",".join(f for f in r["flags"]) or "-", _via(r), "%s:%d" % (r["file"], r["line"])] for r in rows]


def render_impact(res, md=False, show_all=False, limit=40):
    doc = Doc(md)
    s = res["summary"]
    seeds = res["seeds"]
    verb = "REMOVE" if res["mode"] == "remove" else "CHANGE"
    names = ", ".join(x["name"] for x in seeds[:4]) + (" (+%d more)" % (len(seeds) - 4) if len(seeds) > 4 else "")
    doc.title("BLAST RADIUS (%s)  %s" % (verb, names))
    doc.p("seeds: %d symbol(s) in %d file(s); %d of them reached by a test"
          % (len(seeds), len(res["seed_files"]), s["seeds_tested"]))
    added = [x["name"] for x in seeds if x.get("added_inside")]
    if added:
        doc.p("code was only added inside %s: its existing users start at reduced confidence" % ", ".join(added[:4]))
    if res.get("new_files"):
        doc.p("new files in this diff (nothing depends on them yet): " + ", ".join(res["new_files"][:8]))
    doc.h("Summary")
    doc.p("must-test %d | review %d | likely-safe %d  ->  %d symbols in %d files (max %d hops)"
          % (s["must_test"], s["review"], s["likely_safe"], s["symbols"], s["files"], s["max_depth"]))
    doc.p("entry points affected: %d | tests to run: %d | untested hits to cover first: %d"
          % (s["entry_points"], s["tests"], s["untested"]))
    if not res["hits"] and not res["tests"]:
        doc.p("nothing in the repo depends on this (through any link the graph knows about)")

    rm = res.get("removal")
    if rm:
        doc.h("Removal: breaks immediately (%d)" % len(rm["breaks"]))
        doc.table(["DEPENDENT", "KIND", "WHERE"],
                  [[r["name"], r["kind"], "%s:%d" % (r["file"], r["line"])] for r in rm["breaks"]],
                  caps={0: 56, 2: 70}, limit=limit)
        doc.h("Removal: becomes dead code, safe to delete with it (%d)" % len(rm["orphans"]))
        doc.table(["SYMBOL", "KIND", "WHERE"],
                  [[r["name"], r["kind"], "%s:%d" % (r["file"], r["line"])] for r in rm["orphans"]],
                  caps={0: 56, 2: 70}, limit=limit)
        doc.h("Removal: tests")
        doc.p("delete (only exercise removed code): " + (", ".join(r["name"] for r in rm["tests_delete"][:limit]) or "none"))
        doc.p("update (also exercise code that stays): " + (", ".join(r["name"] for r in rm["tests_update"][:limit]) or "none"))

    if res["entry_points"]:
        doc.h("Entry points affected (%d)" % len(res["entry_points"]))
        doc.table(["ENTRY", "HANDLER", "HOPS", "CONFIDENCE", "WHERE"],
                  [[("%s %s" % (r["route"]["method"], r["route"]["path"])) if r.get("route") else r["entry"],
                    r["name"], r["dist"], r["confidence"], "%s:%d" % (r["file"], r["line"])] for r in res["entry_points"]],
                  caps={0: 44, 1: 44, 4: 70}, limit=limit)
    heads = ["SCORE", "SYMBOL", "KIND", "HOPS", "CONFIDENCE", "FLAGS", "VIA", "WHERE"]
    caps = {1: 44, 6: 50, 7: 60}
    for tier, label in (("must-test", "Must test"), ("review", "Review")):
        rows = [r for r in res["hits"] if r["tier"] == tier]
        if rows:
            doc.h("%s (%d)" % (label, len(rows)))
            doc.table(heads, _hit_rows(rows), caps=caps, limit=limit)
    safe = [r for r in res["hits"] if r["tier"] == "likely-safe"]
    if safe:
        doc.h("Likely safe (%d)" % len(safe))
        if show_all:
            doc.table(heads, _hit_rows(safe), caps=caps, limit=limit)
        else:
            doc.p("far away or weakly linked; list them with --all")
    doc.h("Tests to run (%d)" % len(res["tests"]))
    if res["tests"]:
        doc.table(["TEST", "HOPS", "CONFIDENCE", "WHERE"],
                  [[r["name"], r["dist"], r["confidence"], "%s:%d" % (r["file"], r["line"])] for r in res["tests"]],
                  caps={0: 60, 3: 70}, limit=limit)
    else:
        doc.p("no test reaches the changed code statically")
    if res["untested"]:
        doc.h("Untested and affected: write characterization tests first (%d)" % len(res["untested"]))
        doc.table(["SYMBOL", "KIND", "HOPS", "WHERE"],
                  [[r["name"], r["kind"], r["dist"], "%s:%d" % (r["file"], r["line"])] for r in res["untested"]],
                  caps={0: 56, 3: 70}, limit=limit)
    if res["files"]:
        doc.h("Files touched (%d)" % len(res["files"]))
        doc.table(["FILE", "HITS"], [[f, n] for f, n in res["files"]], caps={0: 90}, limit=limit)
    if res["hidden_coupling"]:
        doc.h("Hidden coupling: changed together in git, no code path found")
        doc.table(["FILE", "TIMES TOGETHER", "SHARE OF CHANGES", "WITH"],
                  [[c["file"], c["together"], "%d%%" % round(c["confidence"] * 100), c["with"]] for c in res["hidden_coupling"]],
                  caps={0: 70, 3: 60})
    return doc.text()


# ---------------------------------------------------------------------- backtest
def _p(x):
    return "n/a" if x is None else "%d%%" % round(100 * x)


def render_backtest(res, md=False):
    doc = Doc(md)
    doc.title("BACKTEST  %d usable commits (of %d scanned), radius depth %d"
              % (res["commits_used"], res["commits_scanned"], res["depth"]))
    if not res["commits_used"]:
        doc.p("no usable commits: need history with commits that modify 2+ source files "
              "(a shallow clone has too little; try `git fetch --deepen=300`)")
        return doc.text()
    doc.p("question: had you run `cra impact` on the main file a commit changed, how many of the")
    doc.p("other files it touched would have been on the list? (graph rebuilt at each parent commit)")
    doc.h("Recall: share of the other changed files that were predicted")
    doc.table(["METHOD", "RECALL"], [
        ["blast radius (code graph)", _p(res["recall_graph"])],
        ["blast radius + git co-change", _p(res["recall_graph_plus_git"])],
        ["baseline: same directory as the root", _p(res["recall_same_dir"])],
        ["baseline: random files", _p(res["random_rate"])],
        ["upper bound: best root picked with hindsight", _p(res["recall_best_root"])],
    ])
    doc.p("%d other-changed files over %d commits | lift over random: %sx"
          % (res["other_files"], res["commits_used"], res["lift"] if res["lift"] is not None else "n/a"))
    doc.p("commits where the graph caught all / some / none of the other files: %d / %d / %d"
          % (res["commits_all_caught"], res["commits_some_caught"], res["commits_none_caught"]))
    doc.p("median files flagged by a radius: %s of ~%s" % (res["median_files_flagged"], res["mean_repo_files"]))
    doc.h("Tests: were the test files a commit had to change on the tests-to-run list?")
    if res.get("test_commits"):
        doc.p("%s of %d changed test files were listed, over %d commits that changed code and tests together"
              % (_p(res["test_recall"]), res["test_files_changed"], res["test_commits"]))
        doc.p("the list held %s of all test files on average (the smaller, the more selective)" % _p(res["test_flag_rate"]))
    else:
        doc.p("no usable commit changed production code and an existing test file together")
    doc.h("Per commit")
    doc.table(["COMMIT", "FILES", "ROOT", "GRAPH", "+GIT", "SAME DIR", "BEST", "FLAGGED", "SUBJECT"],
              [[r["sha"], r["files"], r["root"].rsplit("/", 1)[-1], "%d/%d" % (r["graph"], r["others"]),
                "%d/%d" % (r["git"], r["others"]), "%d/%d" % (r["same_dir"], r["others"]),
                "%d/%d" % (r["best"], r["others"]), r["flagged"], r["subject"]]
               for r in res["commits"]], caps={2: 34, 8: 50})
    return doc.text()
