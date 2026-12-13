"""Talk to `cra mcp` through the official MCP Python client, the library Hermes Agent uses.

Skipped when the `mcp` package is not installed (pip install -e ".[interop]").
The sequence mirrors Hermes: try server/discover first, fall back to the initialize handshake.
"""
import asyncio
import os
import sys

import pytest

pytest.importorskip("mcp")

from mcp import ClientSession, StdioServerParameters      # noqa: E402
from mcp.client.stdio import stdio_client                 # noqa: E402

from conftest import copy_fixture                         # noqa: E402

TOOLS = ["repo_map", "find_symbol", "explain_symbol", "blast_radius", "diff_impact"]


def params(root):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    return StdioServerParameters(command=sys.executable, args=["-m", "coderepoanalyzer", "mcp"], cwd=root, env=env)


async def session_run(root, opening):
    async with stdio_client(params(root)) as (read, write):
        async with ClientSession(read, write) as session:
            opened = await getattr(session, opening)()
            listed = await session.list_tools()
            mapped = await session.call_tool("repo_map", {"limit": 5})
            radius = await session.call_tool("blast_radius", {"symbols": ["apply_tax"]})
            vague = await session.call_tool("explain_symbol", {"symbol": "place_order"})
            try:
                await session.call_tool("no_such_tool", {})
                unknown = None
            except Exception as exc:                        # the client raises on a protocol error
                unknown = str(exc)
            return {"opened": opened, "version": session.protocol_version, "instructions": session.instructions,
                    "tools": listed.tools, "map": mapped, "radius": radius, "vague": vague, "unknown": unknown}


def check(out):
    assert [t.name for t in out["tools"]] == TOOLS
    assert all(t.annotations.read_only_hint for t in out["tools"])
    assert all(t.input_schema["type"] == "object" for t in out["tools"])
    assert "repo_map" in out["instructions"]
    assert out["map"].is_error is False and "REPO MAP" in out["map"].content[0].text
    assert out["radius"].is_error is False and "## Must test" in out["radius"].content[0].text
    assert out["vague"].is_error is True and "ambiguous" in out["vague"].content[0].text
    assert out["unknown"] and "no_such_tool" in out["unknown"]


def test_official_client_handshake(tmp_path):
    out = asyncio.run(session_run(copy_fixture("py_shop", tmp_path), "initialize"))
    assert out["opened"].server_info.name == "coderepoanalyzer"
    assert out["version"] == out["opened"].protocol_version
    check(out)


def test_official_client_stateless(tmp_path):
    if not hasattr(ClientSession, "discover"):
        pytest.skip("this version of the mcp package predates the 2026-07-28 protocol")
    out = asyncio.run(session_run(copy_fixture("py_shop", tmp_path), "discover"))
    assert out["version"] == "2026-07-28" and "2026-07-28" in out["opened"].supported_versions
    check(out)
