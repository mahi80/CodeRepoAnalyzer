"""Where source files come from: the working tree, or any git revision (without checking it out)."""
from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import sys

from .extract import lang_of

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "venv", ".venv", "env", "__pycache__", ".tox", ".nox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist", "target", ".gradle", ".idea",
    ".vscode", "site-packages", ".cra", ".eggs", "bower_components", ".m2", "out",
}
MAX_BYTES = 1_500_000


class Src:
    __slots__ = ("path", "sha", "lang", "text")

    def __init__(self, path, sha, lang, text=None):
        self.path = path      # posix path relative to the repo root
        self.sha = sha        # git blob sha of the content (cache key)
        self.lang = lang
        self.text = text      # None until loaded


def neutral_dir():
    """An empty folder of our own, or None if one cannot be had.

    Helper processes (the parser pool) start a fresh Python in the current directory, and a fresh
    Python looks there for modules first. Run from inside an analysed repository, that would let a
    file named like a standard module be imported by mistake. Starting them from an empty folder
    that only this user can write to closes that door.
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    path = os.path.join(base, "coderepoanalyzer", "empty")
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        if os.listdir(path):
            return None
        if hasattr(os, "getuid") and os.stat(path).st_uid != os.getuid():
            return None
    except OSError:
        return None
    return path


@contextlib.contextmanager
def neutral_cwd():
    """Run a block with the working directory moved to neutral_dir(), then move back."""
    target = neutral_dir()
    try:
        before = os.getcwd()
    except OSError:
        before = None
    if target is None or before is None:
        yield
        return
    os.chdir(target)
    try:
        yield
    finally:
        try:
            os.chdir(before)
        except OSError:
            pass


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def git(root, *args, input=None, text=True):
    """Run git in ``root``; returns stdout or None if git fails / is missing."""
    try:
        p = subprocess.run(["git", "-C", root] + list(args), input=input, capture_output=True,
                           text=text, errors="replace" if text else None)
    except (OSError, ValueError):
        return None
    return p.stdout if p.returncode == 0 else None


def is_git_repo(root) -> bool:
    out = git(root, "rev-parse", "--is-inside-work-tree")
    return bool(out and out.strip() == "true")


def _skip(path: str) -> bool:
    return any(part in SKIP_DIRS for part in path.split("/")[:-1])


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.decode("utf8", "replace")


def worktree_sources(root) -> list:
    """Supported source files currently on disk (tracked + untracked-but-not-ignored when in git)."""
    paths = None
    out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if out is not None:
        paths = sorted({p for p in out.split("\0") if p})
    if paths is None:
        paths = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            rel = os.path.relpath(dirpath, root)
            for f in filenames:
                paths.append(f if rel == "." else os.path.join(rel, f).replace(os.sep, "/"))
        paths.sort()
    srcs = []
    for p in paths:
        lang = lang_of(p)
        if not lang or _skip(p):
            continue
        full = os.path.join(root, p)
        try:
            if os.path.getsize(full) > MAX_BYTES:
                continue
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        srcs.append(Src(p, blob_sha(data), lang, _decode(data)))
    return srcs


def revision_sources(root, rev):
    """(sources, fill) for a git revision. Contents are fetched lazily by ``fill(list_of_src)``."""
    out = git(root, "ls-tree", "-r", "-z", rev)
    if out is None:
        raise RuntimeError("cannot read revision %r in %s" % (rev, root))
    srcs = []
    for rec in out.split("\0"):
        if not rec or "\t" not in rec:
            continue
        meta, path = rec.split("\t", 1)
        bits = meta.split()
        if len(bits) < 3 or bits[1] != "blob":
            continue
        lang = lang_of(path)
        if lang and not _skip(path):
            srcs.append(Src(path, bits[2], lang))

    def fill(todo):
        need = [s for s in todo if s.text is None]
        if not need:
            return
        blobs = cat_blobs(root, [s.sha for s in need])
        for s in need:
            s.text = _decode(blobs.get(s.sha, b""))

    return srcs, fill


def cat_blobs(root, shas) -> dict:
    """Fetch many blobs with a single `git cat-file --batch`."""
    shas = list(dict.fromkeys(shas))
    if not shas:
        return {}
    out = git(root, "cat-file", "--batch", input=("\n".join(shas) + "\n").encode(), text=False)
    res = {}
    if out is None:
        return res
    pos = 0
    for _ in shas:
        nl = out.find(b"\n", pos)
        if nl < 0:
            break
        header = out[pos:nl].split()
        pos = nl + 1
        if len(header) < 3:            # "<sha> missing"
            continue
        size = int(header[2])
        res[header[0].decode()] = out[pos:pos + size]
        pos += size + 1
    return res
