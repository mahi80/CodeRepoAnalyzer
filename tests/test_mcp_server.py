"""The MCP tool server: protocol behaviour in both generations, the five tools, and the stdio loop."""
import io
import json
import os
import signal
import subprocess
import sys
import threading

import pytest

from coderepoanalyzer import __version__, mcp_tools
from coderepoanalyzer.mcp_server import (HANDSHAKE_VERSIONS, MODERN_VERSIONS, Server, serve)
from coderepoanalyzer.mcp_tools import SPECS, Toolbox
from conftest import copy_fixture, edit, git

V = "io.modelcontextprotocol/protocolVersion"
CAPS = "io.modelcontextprotocol/clientCapabilities"
ENVELOPE = {V: "2026-07-28", CAPS: {}, "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"}}


@pytest.fixture
def root(tmp_path):
    return copy_fixture("py_shop", tmp_path)


@pytest.fixture
def server(root):
    return Server(Toolbox(root=root, jobs=1))


def rpc(server, method, params=None, rid=1):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return server.handle(msg)


def call(server, name, modern=False, **arguments):
    params = {"name": name, "arguments": arguments}
    if modern:
        params["_meta"] = dict(ENVELOPE)
    reply = rpc(server, "tools/call", params)
    assert "result" in reply, reply
    res = reply["result"]
    assert [c["type"] for c in res["content"]] == ["text"]
    return res["content"][0]["text"], res["isError"]


# ---------------------------------------------------------------------- handshake generation
def test_initialize_negotiates_a_version_the_client_can_speak(server):
    for requested in HANDSHAKE_VERSIONS:
        res = rpc(server, "initialize", {"protocolVersion": requested, "capabilities": {}})["result"]
        assert res["protocolVersion"] == requested
        assert res["capabilities"] == {"tools": {"listChanged": False}}
        assert res["serverInfo"]["name"] == "coderepoanalyzer" and res["serverInfo"]["version"] == __version__
        assert "blast_radius" in res["instructions"]
    # a version we do not know is answered with the newest handshake version, never an error
    res = rpc(server, "initialize", {"protocolVersion": "2031-01-01", "capabilities": {}})["result"]
    assert res["protocolVersion"] == HANDSHAKE_VERSIONS[-1]
    # the display title only exists from 2025-06-18 on
    old = rpc(server, "initialize", {"protocolVersion": "2024-11-05"})["result"]["serverInfo"]
    assert "title" not in old
    assert rpc(server, "initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["title"] == "CodeRepoAnalyzer"


def test_handshake_results_carry_no_stateless_fields(server):
    listed = rpc(server, "tools/list")["result"]
    assert set(listed) == {"tools"}
    text, failed = call(server, "find_symbol", query="apply_tax")
    assert not failed and "shop.pricing.apply_tax" in text
    assert set(rpc(server, "tools/call", {"name": "find_symbol", "arguments": {"query": "x"}})["result"]) == {"content", "isError"}
    assert rpc(server, "ping")["result"] == {}


def test_tool_list_is_well_formed(server):
    tools = rpc(server, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["repo_map", "find_symbol", "explain_symbol", "blast_radius", "diff_impact"]
    for t in tools:
        schema = t["inputSchema"]
        assert schema["type"] == "object" and "repo" in schema["properties"]
        assert set(schema.get("required", [])) <= set(schema["properties"])
        assert t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False
        assert len(t["description"]) > 60 and t["title"]
        assert len("mcp__cra__" + t["name"]) <= 64                     # Hermes's limit for a prefixed tool name
    json.dumps(tools)                                                   # plain JSON, nothing exotic


# ---------------------------------------------------------------------- stateless generation
def test_discover_advertises_versions_and_capabilities(server):
    res = rpc(server, "server/discover", {"_meta": dict(ENVELOPE)}, rid="d-1")["result"]
    assert res["supportedVersions"] == list(MODERN_VERSIONS)
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    assert res["resultType"] == "complete" and res["cacheScope"] == "public" and res["ttlMs"] > 0
    assert res["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "coderepoanalyzer"
    assert "repo_map" in res["instructions"]


def test_stateless_requests_need_no_handshake(server):
    listed = rpc(server, "tools/list", {"_meta": dict(ENVELOPE)})["result"]
    assert listed["resultType"] == "complete" and listed["cacheScope"] == "public" and listed["ttlMs"] > 0
    assert len(listed["tools"]) == len(SPECS)
    reply = rpc(server, "tools/call", {"name": "repo_map", "arguments": {}, "_meta": dict(ENVELOPE)})["result"]
    assert reply["resultType"] == "complete" and reply["isError"] is False
    assert reply["_meta"]["io.modelcontextprotocol/serverInfo"]["version"] == __version__
    assert "REPO MAP" in reply["content"][0]["text"]


def test_stateless_envelope_is_validated(server):
    missing = rpc(server, "tools/list", {"_meta": {V: "2026-07-28"}})["error"]
    assert missing["code"] == -32602 and CAPS in missing["message"]
    future = rpc(server, "server/discover", {"_meta": {V: "2031-01-01", CAPS: {}}})["error"]
    assert future["code"] == -32022 and future["data"]["requested"] == "2031-01-01"
    assert future["data"]["supported"][0] == "2026-07-28" and "2025-11-25" in future["data"]["supported"]
    assert rpc(server, "tools/list", {"_meta": {V: 20260728, CAPS: {}}})["error"]["code"] == -32602
    assert rpc(server, "server/discover")["error"]["code"] == -32602          # discover only exists with the envelope
    assert rpc(server, "ping", {"_meta": dict(ENVELOPE)})["error"]["code"] == -32601   # ping was removed in 2026-07-28


# ---------------------------------------------------------------------- protocol errors
def test_unknown_tool_and_method_are_protocol_errors(server):
    assert rpc(server, "tools/call", {"name": "delete_everything", "arguments": {}})["error"] == {
        "code": -32602, "message": "Unknown tool: delete_everything"}
    assert rpc(server, "resources/list")["error"]["code"] == -32601
    assert rpc(server, "tools/call", {"name": "repo_map", "arguments": [1]})["error"]["code"] == -32602
    assert rpc(server, "tools/call", {"arguments": {}})["error"]["code"] == -32602
    assert rpc(server, "tools/list", [1, 2])["error"]["code"] == -32602


def test_messages_that_get_no_reply_or_a_request_error(server):
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/something/new", "params": {}}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 7, "result": {}}) is None        # a stray reply
    assert server.handle("hello")["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": None, "method": "tools/list"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": {"a": 1}, "method": "tools/list"})["error"]["code"] == -32600
    assert server.handle({"jsonrpc": "2.0", "id": 3})["error"]["code"] == -32600


def test_a_crashing_tool_is_an_error_result_not_a_dead_server(server, monkeypatch):
    def boom(self, repo, args):
        raise RuntimeError("kaput")
    monkeypatch.setattr(Toolbox, "_tool_repo_map", boom)
    text, failed = call(server, "repo_map")
    assert failed and "internal error in repo_map" in text and "kaput" in text
    assert not call(server, "find_symbol", query="Order")[1]                  # still serving


# ---------------------------------------------------------------------- the tools
def test_repo_map(server, root):
    text, failed = call(server, "repo_map")
    assert not failed and text.startswith("repo: %s\n" % root)
    for expected in ("# REPO MAP", "| POST | /orders | create_order |", "| database | sqlite3 |", "| Order | dataclass |"):
        assert expected in text, expected


def test_find_symbol(server):
    text, failed = call(server, "find_symbol", query="place_order")
    assert not failed and "| method | shop.services.OrderService.place_order | shop/services.py:11 |" in text
    text, _ = call(server, "find_symbol", query="order", kind="class")
    rows = [ln for ln in text.splitlines() if ln.startswith("| ") and "KIND" not in ln]
    assert rows and all(ln.startswith("| class |") for ln in rows)
    text, _ = call(server, "find_symbol", query="order", limit=2)
    assert "more (raise `limit`" in text
    text, failed = call(server, "find_symbol", query="zzz_nothing")
    assert not failed and "no symbol matches" in text                         # an empty answer is still an answer
    assert call(server, "find_symbol", query="order", kind="gadget")[1]


def test_explain_symbol(server):
    text, failed = call(server, "explain_symbol", symbol="OrderService.place_order")
    assert not failed
    for expected in ("# OrderService.place_order  [method]  shop/services.py:11", "## Input", "| customer_id | int |",
                     "returns: Order", "## Called by", "| create_order | function |", "## Tests that reach it", "test_place_order"):
        assert expected in text, expected
    text, failed = call(server, "explain_symbol", symbol="shop/pricing.py")
    assert not failed and "apply_tax" in text


def test_blast_radius_change_and_removal(server):
    text, failed = call(server, "blast_radius", symbols=["apply_tax"])
    assert not failed
    for expected in ("# BLAST RADIUS (CHANGE)  apply_tax", "## Must test (2)", "| 1.00 | order_total | function | 1 | resolved |",
                     "## Tests to run (3)", "test_order_total", "POST /orders"):
        assert expected in text, expected
    text, failed = call(server, "blast_radius", symbols=["apply_tax"], remove=True)
    assert not failed and "# BLAST RADIUS (REMOVE)" in text and "## Removal: breaks immediately (1)" in text
    # several targets at once, and forgiving argument shapes a model may produce
    text, failed = call(server, "blast_radius", symbols=["apply_tax", "OrderRepository.save"], depth="3", include_safe="true")
    assert not failed and "seeds: 2 symbol(s)" in text
    assert not call(server, "blast_radius", symbols="apply_tax")[1]
    assert not call(server, "blast_radius", symbol="apply_tax")[1]


def test_tool_mistakes_come_back_as_readable_error_results(server, tmp_path):
    text, failed = call(server, "blast_radius", symbols=["place_order"])
    assert failed and "ambiguous" in text and "shop.services.AuditedOrderService.place_order" in text
    text, failed = call(server, "explain_symbol", symbol="plase_order")
    assert failed and "no symbol or file matches 'plase_order'" in text
    text, failed = call(server, "explain_symbol", symbol="order_totl")
    assert failed and "no symbol or file matches" in text
    assert call(server, "explain_symbol")[0] == "`symbol` is required"
    assert call(server, "blast_radius", symbols=[])[1] and call(server, "blast_radius", symbols=[3])[1]
    assert call(server, "repo_map", limit="many")[0] == "`limit` must be a whole number"
    assert call(server, "repo_map", limit=True)[1]
    text, failed = call(server, "repo_map", repo=str(tmp_path / "missing"))
    assert failed and "not a directory" in text
    empty = tmp_path / "empty"
    empty.mkdir()
    text, failed = call(server, "repo_map", repo=str(empty))
    assert failed and "no .py or .java files" in text


def test_repo_argument_selects_another_repository(server, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "tool.py").write_text("def helper():\n    return 1\n\n\ndef run():\n    return helper()\n")
    text, failed = call(server, "blast_radius", symbols=["helper"], repo=str(other))
    assert not failed and text.startswith("repo: %s\n" % other) and "| run | function |" in text
    assert "REPO MAP" in call(server, "repo_map")[0]                           # the default repository is untouched


def test_the_graph_is_kept_between_calls_and_follows_edits(root):
    box = Toolbox(root=root, jobs=1)
    box.call("repo_map", {})
    first = box._graphs[root][1]
    box.call("find_symbol", {"query": "Order"})
    assert box._graphs[root][1] is first                                       # nothing changed: same graph object
    edit(root, "shop/pricing.py", "def apply_tax(", "def surcharge(x):\n    return x\n\n\ndef apply_tax(")
    text, failed = box.call("find_symbol", {"query": "surcharge"})
    assert not failed and "shop.pricing.surcharge" in text                     # the edit is visible straight away
    assert box._graphs[root][1] is not first


def test_long_results_are_cut_with_a_hint(server, monkeypatch):
    monkeypatch.setattr(mcp_tools, "MAX_CHARS", 400)
    text, failed = call(server, "repo_map")
    assert not failed and len(text) < 600 and "output cut at 400 characters" in text


def test_diff_impact_follows_the_working_tree(tmp_path):
    root = copy_fixture("py_shop", tmp_path)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    server = Server(Toolbox(root=root, jobs=1))
    text, failed = call(server, "diff_impact")
    assert not failed and "no changes to .py/.java files between HEAD and the working tree" in text
    edit(root, "shop/pricing.py", "TAX_RATE = 0.2", "TAX_RATE = 0.25")
    text, failed = call(server, "diff_impact")
    assert not failed and "# BLAST RADIUS (CHANGE)" in text and "TAX_RATE" in text and "test_order_total" in text
    git(root, "commit", "-q", "-am", "tax")
    text, failed = call(server, "diff_impact", base="HEAD~1", target="HEAD")
    assert not failed and "TAX_RATE" in text
    assert "no changes" in call(server, "diff_impact")[0]
    # a revision is never allowed to be read as a git option
    for bad in ("--output=/tmp/pwned", "-p", "HEAD; rm -rf x", "a b"):
        text, failed = call(server, "diff_impact", base=bad)
        assert failed and "not a git revision" in text, bad
    assert not os.path.exists("/tmp/pwned")
    text, failed = call(server, "diff_impact", base="no-such-branch")
    assert failed and "unknown revision" in text


def test_diff_impact_needs_git_and_subdirectories_are_flagged(tmp_path):
    plain = copy_fixture("py_shop", tmp_path)
    server = Server(Toolbox(root=plain, jobs=1))
    text, failed = call(server, "diff_impact")
    assert failed and "needs a git repository" in text
    git(plain, "init", "-q", "-b", "main")
    text, failed = call(Server(Toolbox(root=plain, jobs=1)), "repo_map", repo=os.path.join(plain, "shop"))
    assert not failed and "note: this directory is part of the git repository at" in text and "Pass repo=" in text


# ---------------------------------------------------------------------- the stdio loop
def run_lines(server, *messages):
    data = b"".join((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n" for m in messages)
    out = io.BytesIO()
    serve(server, io.BytesIO(data), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_serve_answers_every_request_one_json_object_per_line(server):
    replies = run_lines(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": "three", "method": "tools/call", "params": {"name": "find_symbol", "arguments": {"query": "apply_tax"}}},
        b"this is not json",
        b"",
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "repo_map", "arguments": {}}},
    )
    by_id = {r.get("id"): r for r in replies}
    assert set(by_id) == {1, 2, "three", 4, None}
    assert by_id[None]["error"]["code"] == -32700
    assert "shop.pricing.apply_tax" in by_id["three"]["result"]["content"][0]["text"]
    assert "REPO MAP" in by_id[4]["result"]["content"][0]["text"]
    order = [r.get("id") for r in replies if r.get("id") in ("three", 4)]
    assert order == ["three", 4]                                              # calls run in the order they arrived


def test_serve_drops_cancelled_calls_and_handles_batches(server):
    replies = run_lines(
        server,
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9, "reason": "user"}},
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "repo_map", "arguments": {}}},
        {"jsonrpc": "2.0", "id": "9", "method": "tools/call", "params": {"name": "find_symbol", "arguments": {"query": "Order"}}},
        [{"jsonrpc": "2.0", "id": 20, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/initialized"},
         {"jsonrpc": "2.0", "id": 21, "method": "tools/list"}],
        [],
    )
    singles = [r for r in replies if isinstance(r, dict)]
    assert 9 not in [r.get("id") for r in singles]                            # cancelled: nothing more is said about it
    assert "9" in [r.get("id") for r in singles]                              # "9" is a different id from 9
    batch = [r for r in replies if isinstance(r, list)]
    assert len(batch) == 1 and [r["id"] for r in batch[0]] == [20, 21]
    assert any(r.get("error", {}).get("code") == -32600 for r in singles)      # the empty batch


def test_first_index_of_a_larger_repo_while_the_connection_stays_open(tmp_path):
    """An agent keeps the pipe open while a call runs. Parsing 80+ files uses worker processes, and
    starting them must not freeze a server whose reader thread is waiting on that pipe."""
    from coderepoanalyzer.build import PARALLEL_MIN_FILES
    repo = tmp_path / "big"
    repo.mkdir()
    for i in range(PARALLEL_MIN_FILES + 10):
        (repo / ("mod_%03d.py" % i)).write_text("def f_%d(x):\n    return x + %d\n" % (i, i))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    own_group = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen([sys.executable, "-m", "coderepoanalyzer", "mcp", "-j", "2"], cwd=str(repo), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **own_group)

    def stop():                                                  # the server and any worker it started
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        elif proc.poll() is None:
            proc.kill()

    got = []
    reader = threading.Thread(target=lambda: got.append(proc.stdout.readline()), daemon=True)
    try:
        call_msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "repo_map", "arguments": {}}}
        proc.stdin.write((json.dumps(call_msg) + "\n").encode())
        proc.stdin.flush()                                       # and the pipe stays open, as with a real client
        reader.start()
        reader.join(60)
        assert got and got[0], "no reply within 60s: the server froze"
        text = json.loads(got[0])["result"]["content"][0]["text"]
        assert "%d files (python %d)" % (PARALLEL_MIN_FILES + 10, PARALLEL_MIN_FILES + 10) in text
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0
    finally:
        stop()
        reader.join(10)
        proc.stdout.close()


def test_cra_mcp_process_keeps_stdout_clean_and_exits_when_input_closes(root):
    """The real command, as an agent starts it: only protocol lines on stdout, logs on stderr, exit on EOF."""
    stateless = {"_meta": dict(ENVELOPE)}
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": stateless},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "blast_radius", "arguments": {"symbols": ["apply_tax"]}, "_meta": dict(ENVELOPE)}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "repo_map", "arguments": {}}},
    ]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    proc = subprocess.run([sys.executable, "-m", "coderepoanalyzer", "mcp"], cwd=root, env=env, timeout=120,
                          input="".join(json.dumps(m) + "\n" for m in lines).encode(), capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode()
    replies = {m["id"]: m for m in (json.loads(line) for line in proc.stdout.splitlines())}   # every line is JSON
    assert set(replies) == {1, 2, 3}
    assert replies[1]["result"]["supportedVersions"] == ["2026-07-28"]
    assert "## Must test" in replies[2]["result"]["content"][0]["text"] and replies[2]["result"]["resultType"] == "complete"
    assert "resultType" not in replies[3]["result"]
    log = proc.stderr.decode()
    assert "cra mcp %s: serving" % __version__ in log and "indexed" not in proc.stdout.decode()
