"""Signals from git history.

churn     how often each file changed (hotspots)
co-change which files change in the same commit: coupling the code graph cannot see
            (config, templates of behaviour, copy-pasted logic, cross-service contracts)
"""
from __future__ import annotations

import re

from .extract import lang_of
from .sources import git

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def history(root, rev="HEAD", max_commits=500) -> list:
    """Recent non-merge commits with the supported files they touched (newest first)."""
    out = git(root, "-c", "core.quotepath=off", "log", rev, "--no-merges", "--no-renames", "--numstat",
              "--format=%x00%H%x09%ct%x09%s", "-n", str(max_commits))
    commits = []
    if not out:
        return commits
    for chunk in out.split("\0"):
        if not chunk.strip():
            continue
        lines = chunk.split("\n")
        head = lines[0].split("\t", 2)
        if len(head) < 2:
            continue
        files = []
        for ln in lines[1:]:
            parts = ln.split("\t")
            if len(parts) != 3 or not lang_of(parts[2]):
                continue
            a, d, path = parts
            files.append((path, int(a) if a.isdigit() else 0, int(d) if d.isdigit() else 0))
        commits.append({"sha": head[0], "ts": int(head[1]) if head[1].isdigit() else 0,
                        "subject": head[2] if len(head) > 2 else "", "files": files})
    return commits


def signals(commits, max_files=25) -> dict:
    churn, co = {}, {}
    for c in commits:
        fs = c["files"]
        for path, a, d in fs:
            n, lines = churn.get(path, (0, 0))
            churn[path] = (n + 1, lines + a + d)
        if 2 <= len(fs) <= max_files:              # huge commits (renames, formatting) say nothing
            names = sorted(p for p, _a, _d in fs)
            for i in range(len(names)):
                for j in range(i + 1, len(names)):
                    key = (names[i], names[j])
                    co[key] = co.get(key, 0) + 1
    return {"churn": churn, "cochange": {k: v for k, v in co.items() if v >= 2}, "commits": len(commits)}


def partners(sig, path, min_support=3, min_conf=0.3) -> list:
    """Files that historically change together with ``path``: [(other, support, confidence)]."""
    idx = sig.get("_idx")
    if idx is None:
        idx = {}
        for (a, b), n in sig.get("cochange", {}).items():
            idx.setdefault(a, []).append((b, n))
            idx.setdefault(b, []).append((a, n))
        sig["_idx"] = idx
    total = sig.get("churn", {}).get(path, (0, 0))[0]
    out = []
    for other, n in idx.get(path, ()):
        conf = n / total if total else 0.0
        if n >= min_support and conf >= min_conf:
            out.append((other, n, round(conf, 2)))
    out.sort(key=lambda x: (-x[1], x[0]))
    return out


def diff_hunks(root, base, target=None) -> dict:
    """Changed line ranges per supported file between ``base`` and ``target`` (None = working tree).

    {path: {"status": "A"|"D"|"M", "old": [(start, count)], "new": [(start, count)]}}
    """
    args = ["-c", "core.quotepath=off", "diff", "-U0", "--no-renames", "--no-color", base]
    if target:
        args.append(target)
    out = git(root, *(args + ["--"]))
    res = {}
    if out is None:
        return res
    cur = None
    old_path = None
    for ln in out.split("\n"):
        if ln.startswith("diff --git "):
            cur, old_path = None, None
        elif ln.startswith("--- "):
            p = ln[4:].strip().strip('"')
            old_path = None if p == "/dev/null" else (p[2:] if p[:2] in ("a/", "b/") else p)
        elif ln.startswith("+++ "):
            p = ln[4:].strip().strip('"')
            new_path = None if p == "/dev/null" else (p[2:] if p[:2] in ("a/", "b/") else p)
            path = new_path or old_path
            if path and lang_of(path):
                status = "A" if old_path is None else ("D" if new_path is None else "M")
                cur = res.setdefault(path, {"status": status, "old": [], "new": []})
            else:
                cur = None
        elif cur is not None and ln.startswith("@@"):
            m = _HUNK.match(ln)
            if m:
                cur["old"].append((int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1))
                cur["new"].append((int(m.group(3)), int(m.group(4)) if m.group(4) is not None else 1))
    if not target:                                   # untracked files are new files too
        others = git(root, "ls-files", "--others", "--exclude-standard")
        for p in (others or "").split("\n"):
            if p and lang_of(p) and p not in res:
                res[p] = {"status": "A", "old": [], "new": []}
    return res


def parent_of(root, sha):
    out = git(root, "rev-parse", "--verify", "-q", sha + "^")
    return out.strip() if out else None


def resolve_rev(root, rev):
    out = git(root, "rev-parse", "--verify", "-q", rev + "^{commit}")
    return out.strip() if out else None
