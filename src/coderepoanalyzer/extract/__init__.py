"""Language front-ends. Each turns one source file into a language-neutral file IR (a JSON-able dict).

Adding a language = adding an extractor here plus a resolver; the graph schema stays the same.
"""
from __future__ import annotations

import json
import sys

# bump when the IR produced by any extractor changes, so cached IRs are ignored
EXTRACT_VERSION = 5

LANG_BY_EXT = {".py": "python", ".java": "java"}


def lang_of(path: str):
    dot = path.rfind(".")
    return LANG_BY_EXT.get(path[dot:].lower()) if dot >= 0 else None


def java_available() -> bool:
    try:
        from .java_extract import available
        return available()
    except Exception:
        return False


def failed_ir(path: str, lang: str, why: str) -> dict:
    return {"path": path, "lang": lang, "imports": [], "symbols": [], "failed": why[:200]}


def extract_file(path: str, lang: str, text: str) -> dict:
    """Never raises: a file that cannot be parsed still yields an (empty) IR with a reason."""
    try:
        if lang == "python":
            from .py_extract import extract
        elif lang == "java":
            from .java_extract import extract
        else:
            return failed_ir(path, lang, "unsupported language")
        return extract(path, text)
    except SyntaxError as e:
        return failed_ir(path, lang, "syntax error: %s" % (e.msg,))
    except ImportError as e:
        ir = failed_ir(path, lang, "parser not installed: %s" % (e,))
        ir["nocache"] = True
        return ir
    except RecursionError:
        return failed_ir(path, lang, "too deeply nested")
    except Exception as e:  # pragma: no cover - defensive: one bad file must not stop the index
        return failed_ir(path, lang, "%s: %s" % (type(e).__name__, e))


def extract_json(args) -> str:
    """Worker entry point for the process pool: returns the IR as JSON (cheap to pickle and to cache)."""
    path, lang, text = args
    if sys.getrecursionlimit() < 6000:
        sys.setrecursionlimit(6000)
    return json.dumps(extract_file(path, lang, text), separators=(",", ":"))
