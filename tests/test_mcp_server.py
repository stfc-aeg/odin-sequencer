"""Tests for the odin-sequencer MCP server, using an in-process MCP client."""

import json
import time

import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402

from odin_sequencer.mcp.server.app import build_server  # noqa: E402
from odin_sequencer.mcp.server.bridge import SequencerBridge  # noqa: E402

from .fake_sequencer import FakeSequencer, make_factory  # noqa: E402

pytestmark = pytest.mark.anyio

INT_PARAM = {"kind": "positional_or_keyword", "required": False, "type": "int", "default": 0}


@pytest.fixture
def anyio_backend():
    """Run async tests with the asyncio backend only."""
    return "asyncio"


@pytest.fixture
def sequencer():
    """Return a fake sequencer with quick, failing and slow sequences and a context."""
    seq = FakeSequencer()

    def add(s, a=0, b=0):
        s.log(f"Adding {a} and {b}")
        return a + b

    def fail(s):
        raise ValueError("deliberate failure")

    def slow(s, steps=4):
        for step in range(steps):
            s.set_progress(step + 1, steps)
            s.log(f"Step {step + 1}")
            time.sleep(0.15)
            if s.abort_flag:
                return "aborted"
        return "done"

    seq.add_sequence("add", add, {"a": INT_PARAM, "b": INT_PARAM}, doc="Add two numbers.")
    seq.add_sequence("fail", fail)
    seq.add_sequence("slow", slow, {"steps": INT_PARAM})

    class Device:
        def read_reg(self):
            return 123

    seq.add_context("test_device", Device(), {
        "type": "Device", "doc": "",
        "methods": {"read_reg": {"signature": "()", "doc": "", "params": {}}},
    })
    return seq


@pytest.fixture
def make_client(sequencer):
    """Return a factory creating an in-process MCP client for a server with the given options."""
    bridges = []

    def _make_client(allowed=()):
        bridge = SequencerBridge(
            client_factory=make_factory(sequencer), allowed_context_methods=allowed
        )
        bridges.append(bridge)
        return Client(build_server(bridge, poll_interval=0.05))

    yield _make_client

    for bridge in bridges:
        bridge.close()


async def test_tools_and_annotations(make_client):
    """Test that the expected tools are registered with read-only/destructive annotations."""
    async with make_client() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    read_only = {
        "list_sequences", "describe_sequence", "list_contexts", "describe_context_method",
        "get_execution_status", "get_recent_logs",
    }
    destructive = {"execute_sequence", "abort_sequence", "call_context_method", "reload_sequences"}
    assert set(tools) == read_only | destructive
    for name in read_only:
        assert tools[name].annotations.read_only_hint is True
    for name in destructive:
        assert tools[name].annotations.destructive_hint is True
    assert "ctx" not in tools["execute_sequence"].input_schema["properties"]


SEQUENCE_LISTING = {
    "total": 3, "matched": 3,
    "sequences": {"test_module": {"add": "Add two numbers.", "fail": "", "slow": ""}},
}


async def test_list_sequences(make_client):
    """Test that list_sequences returns the sequence listing, and can be filtered."""
    async with make_client() as client:
        result = await client.call_tool("list_sequences")
        filtered = await client.call_tool("list_sequences", {"pattern": "a*"})

    assert not result.is_error
    assert result.structured_content == SEQUENCE_LISTING
    assert filtered.structured_content["sequences"] == {"test_module": {"add": "Add two numbers."}}


async def test_describe_sequence(make_client):
    """Test that describe_sequence returns a sequence's docstring and parameters."""
    async with make_client() as client:
        result = await client.call_tool("describe_sequence", {"name": "add"})
        unknown = await client.call_tool("describe_sequence", {"name": "nope"})

    assert result.structured_content == {
        "name": "add", "module": "test_module", "doc": "Add two numbers.",
        "params": {"a": INT_PARAM, "b": INT_PARAM},
    }
    assert unknown.is_error
    assert "Unknown sequence 'nope'" in unknown.content[0].text


async def test_list_contexts_disabled(make_client):
    """Test that list_contexts reports that context calls are disabled without an allowlist."""
    async with make_client() as client:
        result = await client.call_tool("list_contexts")

    assert result.structured_content["contexts"] == {}
    assert "disabled" in result.structured_content["message"]


async def test_call_context_method(make_client):
    """Test calling an allowed context method."""
    async with make_client(allowed=["test_device.*"]) as client:
        contexts = await client.call_tool("list_contexts")
        result = await client.call_tool(
            "call_context_method", {"context": "test_device", "method": "read_reg"}
        )

    assert list(contexts.structured_content["contexts"]) == ["test_device"]
    assert result.structured_content == {"result": 123}


async def test_describe_context_method(make_client):
    """Test that describe_context_method returns an allowed method's details."""
    async with make_client(allowed=["test_device.*"]) as client:
        result = await client.call_tool(
            "describe_context_method", {"context": "test_device", "method": "read_reg"}
        )

    assert result.structured_content == {
        "context": "test_device", "method": "read_reg", "signature": "()", "doc": "",
        "params": {},
    }


async def test_execute_sequence_completes(make_client):
    """Test that a quick sequence completes within a single execute_sequence call."""
    async with make_client() as client:
        result = await client.call_tool(
            "execute_sequence", {"name": "add", "params": {"a": 20, "b": 22}}
        )

    status = result.structured_content
    assert status["state"] == "completed"
    assert status["result"] == 42
    assert status["logs"] == ["Adding 20 and 22"]


async def test_execute_sequence_fails(make_client):
    """Test that a failing sequence is reported in the status rather than as a tool error."""
    async with make_client() as client:
        result = await client.call_tool("execute_sequence", {"name": "fail"})

    assert not result.is_error
    assert result.structured_content["state"] == "failed"
    assert result.structured_content["error"] == "ValueError: deliberate failure"
    assert result.structured_content["error_type"] == "sequence"


async def test_execute_unknown_sequence_is_tool_error(make_client):
    """Test that an invalid request is reported as a tool error."""
    async with make_client() as client:
        result = await client.call_tool("execute_sequence", {"name": "nope"})

    assert result.is_error
    assert "Unknown sequence 'nope'" in result.content[0].text


async def test_long_sequence_progress_and_polling(make_client):
    """Test that a long sequence returns running, reports progress and completes on polling."""
    progress_updates = []

    async def on_progress(progress, total, message):
        progress_updates.append((progress, total, message))

    async with make_client() as client:
        first = await client.call_tool(
            "execute_sequence", {"name": "slow", "params": {"steps": 4}, "wait_s": 0.3},
            progress_callback=on_progress,
        )
        final = await client.call_tool("get_execution_status", {"wait_s": 5})

    assert first.structured_content["state"] == "running"
    assert first.structured_content["progress"]["total"] == 4

    assert progress_updates, "expected progress notifications"
    values = [p for p, _, _ in progress_updates]
    assert values == sorted(set(values)), "progress values must strictly increase"
    assert all(total == 4 for _, total, _ in progress_updates)
    assert progress_updates[0][2].startswith("slow ")

    assert final.structured_content["state"] == "completed"
    assert final.structured_content["result"] == "done"
    all_logs = first.structured_content["logs"] + final.structured_content["logs"]
    assert all_logs == ["Step 1", "Step 2", "Step 3", "Step 4"]


async def test_abort_sequence(make_client, sequencer):
    """Test aborting a running sequence."""
    async with make_client() as client:
        first = await client.call_tool(
            "execute_sequence", {"name": "slow", "params": {"steps": 50}, "wait_s": 0.1}
        )
        abort = await client.call_tool("abort_sequence")
        final = await client.call_tool("get_execution_status", {"wait_s": 5})

    assert first.structured_content["state"] == "running"
    assert abort.structured_content["aborted"] is True
    assert final.structured_content["state"] == "aborted"
    assert final.structured_content["result"] == "aborted"
    assert final.structured_content["abort_requested"] is True


async def test_reload_sequences(make_client, sequencer):
    """Test that reload_sequences reports success and returns the sequences."""
    async with make_client() as client:
        result = await client.call_tool("reload_sequences")

    assert result.structured_content == {"reloaded": True, **SEQUENCE_LISTING}


async def test_sequences_resource(make_client, sequencer):
    """Test reading the sequences resource."""
    async with make_client() as client:
        result = await client.read_resource("sequencer://sequences")

    assert json.loads(result.contents[0].text) == SEQUENCE_LISTING


async def test_get_recent_logs(make_client):
    """Test that recent logs are available after executing a sequence."""
    async with make_client() as client:
        await client.call_tool("execute_sequence", {"name": "add", "params": {"a": 1, "b": 2}})
        result = await client.call_tool("get_recent_logs", {"count": 5})

    assert result.structured_content == {"logs": ["Adding 1 and 2"]}
