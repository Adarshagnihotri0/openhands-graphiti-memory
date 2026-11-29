"""MCP server, driven through the SDK's own request handlers with an in-memory Graphiti."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from mcp import types

from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.mcp.server import GraphitiMemoryMCPServer
from graphiti_memory.tests.fake_graphiti import FakeGraphitiClient


@pytest.fixture
def server() -> GraphitiMemoryMCPServer:
    mcp_server = GraphitiMemoryMCPServer(GraphitiConfig(repository_scope="repo"))
    fake = FakeGraphitiClient(mcp_server.config, mcp_server.logger)
    mcp_server.client = fake
    mcp_server.service.client = fake
    return mcp_server


async def call(server: GraphitiMemoryMCPServer, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    handler = server.server.request_handlers[types.CallToolRequest]
    params = types.CallToolRequestParams(name=name, arguments=arguments)
    request = types.CallToolRequest(method="tools/call", params=params)
    result = await handler(request)
    assert isinstance(result.root, types.CallToolResult)
    return result.root


def payload(result: types.CallToolResult) -> Any:
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    return json.loads(content.text)


async def test_store_then_search_and_list_recent(server):
    stored = await call(
        server,
        "remember_bug_fix",
        {"title": "Cache race", "bug_type": "race condition", "root_cause": "shared cache", "solution": "add a lock"},
    )
    assert not stored.isError
    uuid = payload(stored)["uuid"]

    found = payload(await call(server, "search_memory", {"query": "cache lock"}))
    assert found["count"] == 1
    assert found["results"][0]["uuid"] == uuid

    recent = payload(await call(server, "recent_changes", {"days": 1}))
    assert [m["uuid"] for m in recent["memories"]] == [uuid]


async def test_failures_are_reported_as_mcp_errors(server):
    missing = await call(server, "remember_decision", {"title": "No rationale"})
    assert missing.isError
    unknown = await call(server, "no_such_tool", {})
    assert unknown.isError


def test_logs_never_go_to_stdout(capsys):
    """Over stdio, stdout is the protocol channel: a log line there breaks the client."""
    GraphitiMemoryMCPServer(GraphitiConfig())
    logging.getLogger("graphiti_memory").warning("probe")
    assert "probe" not in capsys.readouterr().out


def test_stdio_server_speaks_clean_json_rpc():
    """Start the real server process and talk MCP to it: every stdout line must be JSON-RPC."""
    import os
    import subprocess
    import sys

    env = {
        **os.environ,
        "GRAPHITI_DATABASE_URI": "bolt://127.0.0.1:1",
        "GRAPHITI_LLM_API_KEY": "unused",
        "GRAPHITI_TIMEOUT_SECONDS": "2",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "graphiti_memory.mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert process.stdin is not None
    assert process.stdout is not None

    def send(message: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            }
        )
        assert json.loads(process.stdout.readline())["result"]["serverInfo"]["name"] == "graphiti-memory-server"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(json.loads(process.stdout.readline())["result"]["tools"]) == 10
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}})
        reply = json.loads(process.stdout.readline())
        assert reply["id"] == 3
    finally:
        process.stdin.close()
        process.wait(timeout=10)
