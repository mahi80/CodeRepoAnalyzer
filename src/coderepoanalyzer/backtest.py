"""Backtest the blast radius against the repo's own history.

Question asked of every past commit that changed several source files:

    "Had you run `cra impact` on the main thing this commit changed, how many of the other
     files it ended up touching would have been on the list?"

How it is measured, per commit:
  * the graph is rebuilt *as it was at the parent commit* (no hindsight);
  * the root is the non-test file with the largest change; its seeds are exactly the symbols the
    commit modified in that file;
  * recall = share of the other changed files that fall inside the root's blast radius.

Reported next to it, from the same root:
  * + git      radius plus files that historically co-change with the root (history *before* the commit)
  * same dir   the naive baseline "files in the same folder change together"
  * random     the share of the repo a radius flags; recall only means something well above this
  * best root  the same recall if the best root is picked with hindsight (an upper bound)

A second, TDD-flavoured measurement: take *all* production changes of a commit as seeds and check
whether the test files the commit also had to change were on the "tests to run" list.
"""
from __future__ import annotations

import posixpath
import statistics

from . import gitsig
from .build import build_graph
from .impact import MIN_CONF, expand_seeds, radius, seeds_from_hunks
from .sources import revision_sources
from .tags import is_test_path


def run(root, commits=20, max_files=12, depth=4, min_conf=MIN_CONF, cache=None, jobs=None,
        scan=None, progress=None) -> dict:
    hist = gitsig.history(root, max_commits=scan or max(commits * 15, 100))
    rows = []
    for c in hist:
        if len(rows) >= commits:
            break
        if not (2 <= len(c["files"]) <= max_files * 2):
            continue
        parent = gitsig.parent_of(root, c["sha"])
        if not parent:
            continue                                  # shallow clone boundary
        hunks = gitsig.diff_hunks(root, parent, c["sha"])
        changed = sorted(p for p, h in hunks.items() if h["status"] in ("M", "D"))
        if not (2 <= len(changed) <= max_files):
            continue
        srcs, fill = revision_sources(root, parent)
        g = build_graph(srcs, cache=cache, jobs=jobs, fill=fill)
        changed = [p for p in changed if p in g.files]
        if len(changed) < 2:
            continue
        sig = gitsig.signals(gitsig.history(root, rev=parent, max_commits=300))
        size = {p: a + d for p, a, d in c["files"]}
        rad, seeds_of, seed_conf = {}, {}, {}
        for p in changed:
            if hunks[p]["status"] == "D":
                seeds = expand_seeds(g, [g.files[p]])
            else:
                seeds = seeds_from_hunks(g, p, hunks[p]["old"], seed_conf) or [g.files[p]]
            seeds_of[p] = seeds
            rad[p] = {g.nodes[i].file for i in radius(g, seeds, depth, min_conf, seed_conf)} - {p, ""}
        candidates = [p for p in changed if not is_test_path(p)] or changed
        main = sorted(candidates, key=lambda p: (-size.get(p, 0), p))[0]
        others = [p for p in changed if p != main]
        partners = {o for o, _n, _c in gitsig.partners(sig, main, min_support=2, min_conf=0.2)}
        best = max(candidates, key=lambda p: (len(rad[p] & set(changed)), p == main))
        row = {
            "sha": c["sha"][:10], "subject": c["subject"][:70], "files": len(changed), "repo_files": len(g.files),
            "root": main, "others": len(others),
            "graph": sum(1 for o in others if o in rad[main]),
            "git": sum(1 for o in others if o in rad[main] or o in partners),
            "same_dir": sum(1 for o in others if posixpath.dirname(o) == posixpath.dirname(main)),
            "flagged": len(rad[main]),
            "best_root": best, "best": len(rad[best] & set(changed)),
        }
        # the TDD question: given every production change in the commit, which test files were on the list?
        prod = [p for p in changed if not is_test_path(p)]
        tests = [p for p in changed if is_test_path(p)]
        if prod and tests:
            seeds = [s for p in prod for s in seeds_of[p]]
            hit_tests = {g.nodes[i].file for i in radius(g, seeds, depth, min_conf, seed_conf) if g.nodes[i].in_test}
            row["tests_changed"] = len(tests)
            row["tests_caught"] = len(hit_tests & set(tests))
            row["tests_flagged"] = len(hit_tests)
            row["test_files"] = sum(1 for f in g.files if is_test_path(f))
        rows.append(row)
        if progress:
            progress(len(rows), commits, row)
    return summarize(rows, depth, len(hist))


def summarize(rows, depth, scanned) -> dict:
    others = sum(r["others"] for r in rows)

    def ratio(key):
        return round(sum(r[key] for r in rows) / others, 3) if others else None

    rate = [r["flagged"] / max(r["repo_files"] - 1, 1) for r in rows]
    res = {
        "commits_used": len(rows), "commits_scanned": scanned, "depth": depth, "other_files": others,
        "recall_graph": ratio("graph"),
        "recall_graph_plus_git": ratio("git"),
        "recall_same_dir": ratio("same_dir"),
        "recall_best_root": ratio("best"),
        "random_rate": round(statistics.mean(rate), 3) if rate else None,
        "median_files_flagged": statistics.median(r["flagged"] for r in rows) if rows else None,
        "mean_repo_files": round(statistics.mean(r["repo_files"] for r in rows)) if rows else None,
        "commits_all_caught": sum(1 for r in rows if r["graph"] == r["others"]),
        "commits_some_caught": sum(1 for r in rows if 0 < r["graph"] < r["others"]),
        "commits_none_caught": sum(1 for r in rows if r["graph"] == 0),
        "commits": rows,
    }
    trows = [r for r in rows if r.get("tests_changed")]
    tchanged = sum(r["tests_changed"] for r in trows)
    res["test_commits"] = len(trows)
    res["test_files_changed"] = tchanged
    res["test_recall"] = round(sum(r["tests_caught"] for r in trows) / tchanged, 3) if tchanged else None
    res["test_flag_rate"] = (round(statistics.mean(r["tests_flagged"] / max(r["test_files"], 1) for r in trows), 3)
                             if trows else None)
    if res["recall_graph"] is not None and res["random_rate"]:
        res["lift"] = round(res["recall_graph"] / res["random_rate"], 1)
    else:
        res["lift"] = None
    return res
