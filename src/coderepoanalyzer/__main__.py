"""python -m coderepoanalyzer"""
import os
import sys

# `python -m` puts the current directory first on the import path. This tool is run from inside the
# repositories it analyses, and nothing in them may be picked up as one of its own imports (a
# repository with a file called json.py would otherwise replace the real json). `os` and `sys` are
# already loaded when this line runs, so they cannot be shadowed either.
try:
    if sys.path and os.path.abspath(sys.path[0] or os.curdir) == os.path.abspath(os.curdir):
        del sys.path[0]
except OSError:                      # the current directory no longer exists
    pass

from .cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
