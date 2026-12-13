"""MCP server over stdio: the analyzer as tools for coding agents (Hermes Agent, Claude Code, Cursor, ...).

No third-party packages are needed: MCP over stdio is one JSON-RPC 2.0 message per line. Both
protocol generations are served, chosen per request:

* handshake versions (2024-11-05 .. 2025-11-25): initialize, then tools/list and tools/call
* the stateless version (2026-07-28): every request carries its protocol version in ``_meta``;
  server/discover advertises what is supported

A client that speaks both probes with server/discover first and stays on the newer protocol.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import traceback

from . import __version__
from .mcp_tools import Toolbox
from .sources import neutral_dir

HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODERN_VERSIONS = ("2026-07-28",)
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
UNSUPPORTED_PROTOCOL_VERSION = -32022
TOOLS_TTL_MS = 300000       # the tool list only changes with a new release of this package

INSTRUCTIONS = (
    "CodeRepoAnalyzer answers structural questions about a Python or Java repository from a static code graph. "
    "Start with repo_map. Before changing or deleting code, call blast_radius on the symbols you plan to touch and "
    "read the must-test tier and the tests to run. After editing, call diff_impact and run the tests it lists. "
    "Symbols can be given as a bare name, Class.method, a dotted qualified name or a file path; find_symbol gives "
    "exact names. Results come from static analysis: reflection, string-built calls and dynamic dispatch can be "
    "missed, so treat 'likely safe' as a hint, not a proof. Pass `repo` (an absolute path) to analyse a "
    "repository other than the directory the server was started in."
)


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _error(rid, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": err}


def _id_key(rid):
    """Hashable form of a request id (1 and "1" are different ids); None when it is not a valid id."""
    if isinstance(rid, bool) or not isinstance(rid, (str, int)):
        return None
    return (type(rid).__name__, rid)


def _is_modern(params) -> bool:
    """True when the request carries the 2026-07-28 per-request envelope."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    return isinstance(meta, dict) and VERSION_KEY in meta


class Server:
    """Turns one decoded JSON-RPC message into its response. Holds no per-connection state."""

    def __init__(self, toolbox=None, name="coderepoanalyzer", title="CodeRepoAnalyzer", version=__version__,
                 instructions=INSTRUCTIONS):
        self.toolbox = toolbox or Toolbox()
        self.info = {"name": name, "title": title, "version": version}
        self.instructions = instructions

    # ------------------------------------------------------------------ entry point
    def handle(self, msg):
        """The response for a request, or None for a notification (and for anything that needs no reply)."""
        if not isinstance(msg, dict):
            return _error(None, INVALID_REQUEST, "expected a JSON-RPC object")
        method, rid = msg.get("method"), msg.get("id")
        if "id" in msg and _id_key(rid) is None:
            return _error(None, INVALID_REQUEST, "id must be a string or an integer")
        if not isinstance(method, str):
            if "result" in msg or "error" in msg:
                return None                              # a reply to something we never asked: ignore
            return _error(rid, INVALID_REQUEST, "missing method")
        if "id" not in msg:
            return None                                  # notifications are never answered
        params = msg.get("params")
        if params is None:
            params = {}
        try:
            if not isinstance(params, dict):
                raise RpcError(INVALID_PARAMS, "params must be an object")
            return {"jsonrpc": "2.0", "id": rid, "result": self._dispatch(method, params)}
        except RpcError as e:
            return _error(rid, e.code, e.message, e.data)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return _error(rid, INTERNAL_ERROR, "Internal server error")

    # ------------------------------------------------------------------ routing
    def _dispatch(self, method, params):
        if method == "initialize":                       # the handshake only exists in the older versions
            return self._initialize(params)
        modern = _is_modern(params)
        if modern:
            self._check_envelope(params["_meta"])
        if method == "server/discover":
            if not modern:
                raise RpcError(INVALID_PARAMS, "params._meta must carry %r and %r" % (VERSION_KEY, CAPABILITIES_KEY))
            result = {"supportedVersions": list(MODERN_VERSIONS), "capabilities": {"tools": {"listChanged": False}},
                      "instructions": self.instructions, "ttlMs": TOOLS_TTL_MS, "cacheScope": "public"}
        elif method == "ping" and not modern:            # removed from the protocol in 2026-07-28
            result = {}
        elif method == "tools/list":
            result = {"tools": self.toolbox.specs()}
            if modern:
                result.update({"ttlMs": TOOLS_TTL_MS, "cacheScope": "public"})
        elif method == "tools/call":
            result = self._call(params)
        else:
            raise RpcError(METHOD_NOT_FOUND, "Method not found: %s" % method)
        if modern:
            result["resultType"] = "complete"
            result["_meta"] = {SERVER_INFO_KEY: self._server_info(True)}
        return result

    def _server_info(self, with_title):
        return dict(self.info) if with_title else {k: v for k, v in self.info.items() if k != "title"}

    def _initialize(self, params):
        requested = params.get("protocolVersion")
        version = requested if requested in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[-1]
        return {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self._server_info(version >= "2025-06-18"), "instructions": self.instructions}

    @staticmethod
    def _check_envelope(meta):
        if CAPABILITIES_KEY not in meta:
            raise RpcError(INVALID_PARAMS, "params._meta is missing the required key %r" % CAPABILITIES_KEY)
        version = meta[VERSION_KEY]
        if not isinstance(version, str):
            raise RpcError(INVALID_PARAMS, "%r must be a string" % VERSION_KEY)
        if version not in MODERN_VERSIONS:
            raise RpcError(UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
                           {"supported": list(MODERN_VERSIONS) + list(reversed(HANDSHAKE_VERSIONS)), "requested": version})

    def _call(self, params):
        name, args = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            raise RpcError(INVALID_PARAMS, "tools/call needs a tool name")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        try:
            text, failed = self.toolbox.call(name, args)
        except KeyError:
            raise RpcError(INVALID_PARAMS, "Unknown tool: %s" % name)
        return {"content": [{"type": "text", "text": text}], "isError": bool(failed)}


# ---------------------------------------------------------------------- stdio loop
_EOF = object()




def serve(server, rin, wout) -> None:
    """Read messages from ``rin`` and write replies to ``wout`` (binary streams) until input ends.

    Tool calls run one at a time, in order, on the calling thread. A reader thread answers
    everything else straight away, so discovery, listing and pings get a reply and a cancellation
    is seen even while a long call is running.
    """
    inbox = queue.Queue()
    cancelled = set()
    lock = threading.Lock()
    alive = [True]

    def send(obj):
        data = (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        with lock:
            if not alive[0]:
                return
            try:
                wout.write(data)
                wout.flush()
            except (OSError, ValueError):                # the client went away
                alive[0] = False

    def reader():
        try:
            for raw in rin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8-sig"))
                except ValueError:
                    send(_error(None, PARSE_ERROR, "Parse error"))
                    continue
                if isinstance(msg, list) or (isinstance(msg, dict) and msg.get("method") == "tools/call"):
                    inbox.put(msg)                       # work: queued for the calling thread
                    continue
                if isinstance(msg, dict) and msg.get("method") == "notifications/cancelled":
                    params = msg.get("params")
                    key = _id_key(params.get("requestId")) if isinstance(params, dict) else None
                    if key is not None:
                        if len(cancelled) > 1000:
                            cancelled.clear()
                        cancelled.add(key)
                    continue
                reply = server.handle(msg)               # cheap and stateless: answered here
                if reply is not None:
                    send(reply)
        except (OSError, ValueError):
            pass
        finally:
            inbox.put(_EOF)

    def answer(msg):
        key = _id_key(msg.get("id")) if isinstance(msg, dict) else None
        if key is not None and key in cancelled:         # cancelled before it started
            cancelled.discard(key)
            return None
        reply = server.handle(msg)
        if key is not None and key in cancelled:         # cancelled while it ran: say nothing more about it
            cancelled.discard(key)
            return None
        return reply

    threading.Thread(target=reader, name="cra-mcp-reader", daemon=True).start()
    while alive[0]:
        msg = inbox.get()
        if msg is _EOF:
            break
        if isinstance(msg, list):                        # JSON-RPC batch (only the 2025-03-26 version has them)
            replies = [r for r in (answer(m) for m in msg) if r is not None]
            if not msg:
                send(_error(None, INVALID_REQUEST, "empty batch"))
            elif replies:
                send(replies)
        else:
            reply = answer(msg)
            if reply is not None:
                send(reply)


def main(root=None, jobs=None) -> int:
    """Serve on this process's stdin/stdout. Nothing but protocol messages may reach stdout, so the
    real stdout is set aside for them and everything else that prints (here or in a child process)
    is sent to stderr."""
    sys.stdout.flush()
    wire = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    toolbox = Toolbox(root=root, jobs=jobs)            # remembers the absolute path of the repository
    away = neutral_dir()
    if away:
        os.chdir(away)                                 # nothing started from here on runs inside that repository
    print("cra mcp %s: serving %s (%d tools)" % (__version__, toolbox.root, len(toolbox.names())), file=sys.stderr)
    try:
        serve(Server(toolbox), sys.stdin.buffer, wire)
    except KeyboardInterrupt:
        pass
    return 0
