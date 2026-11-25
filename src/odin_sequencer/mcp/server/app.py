"""app.py - MCP server for odin-sequencer.

This module implements a standalone Model Context Protocol (MCP) server that allows AI agents to
discover and execute sequences, and call allowed context methods, on an odin-sequencer instance.
The server communicates with the sequencer only via its RPC interface, using a SequencerBridge.

Long-running sequences are handled by starting them in the background and waiting for a bounded
time. If a sequence has not completed by then, the agent can poll its status, or abort it. While
waiting, progress is reported to the client with MCP progress notifications.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import functools
import json
import logging
import time
from typing import Any, Callable, Optional

import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..log import setup_logging
from .bridge import BridgeError, SequencerBridge
from .config import parse_config

INSTRUCTIONS = """\
This server controls an odin-sequencer instance, which runs sequences: Python functions that \
perform operations on a scientific instrument or control system. Context objects expose methods \
on the system (often hardware) that can be called directly, if allowed by the server.

Recommended workflow:
1. Call list_sequences to find sequences, with the summary line of each docstring. If there are \
too many to list, it shows the number in each module instead: call it again with a module and/or \
a name pattern to narrow the listing.
2. Always call describe_sequence to read a sequence's full docstring and parameters before \
running it.
3. Call list_contexts to find context objects and the methods you are allowed to call, and \
describe_context_method to read a method's docstring and parameters before calling it.
4. Run a sequence with execute_sequence. Short sequences return their result directly. If a \
sequence is still running when the wait time expires, the state is "running": call \
get_execution_status to keep waiting, or abort_sequence to stop it. A sequence stopped by \
abort_sequence ends in the state "aborted", with any partial "result" it returned.

If a sequence fails, "error" describes the error (e.g. "ValueError: ...") and "error_type" says \
what failed: "sequence" means the sequence itself raised the error; "communication" means \
contact with the sequencer was lost, so the outcome is unknown - check get_execution_status \
before retrying. A state of "lost" also means the outcome is unknown.

Parameter "type" values are hints inferred from default values (e.g. a parameter with default 0 \
reports "int" but may accept floats). Types like "list-int" denote lists of that element type. \
Only one sequence can execute at a time.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

logger = logging.getLogger(__name__)


async def _call(func: Callable[..., Any], *args: Any) -> Any:
    """Call a blocking bridge method in a worker thread, mapping errors to tool errors.

    :param func: the bridge method to call
    :param args: positional arguments for the method
    :return: the value returned by the method
    :raises ToolError: if the method raises a BridgeError, so that the error is reported to the
                       agent
    """
    try:
        return await anyio.to_thread.run_sync(functools.partial(func, *args))
    except BridgeError as error:
        raise ToolError(str(error)) from error


def _progress_message(poll: dict[str, Any]) -> str:
    """Build a short progress message from an execution poll result.

    :param poll: dictionary returned by SequencerBridge.poll_execution
    :return: message with the sequence name, any progress and the latest log line, truncated to
             200 characters
    """
    message = f"{poll['sequence']}"
    if poll.get("progress"):
        message += f" {poll['progress']['current']}/{poll['progress']['total']}"
    if poll.get("latest_log"):
        message += f": {poll['latest_log']}"
    return message[:200]


async def _wait_for_execution(
    bridge: SequencerBridge, ctx: Context, wait_s: float, poll_interval: float, max_wait_s: float
) -> dict[str, Any]:
    """Wait for the current execution, reporting progress, then return a status snapshot.

    :param bridge: the SequencerBridge used to communicate with the sequencer
    :param ctx: the MCP request context, used to report progress to the client
    :param wait_s: maximum time in seconds to wait for the execution to complete
    :param poll_interval: interval in seconds at which execution progress is polled and reported
    :param max_wait_s: upper limit applied to wait_s
    :return: status snapshot of the execution
    """
    wait_s = min(max(0.0, wait_s), max_wait_s)
    start = time.monotonic()
    deadline = start + wait_s
    last_progress = -1.0

    while True:
        remaining = deadline - time.monotonic()
        poll = await _call(bridge.poll_execution, max(0.0, min(poll_interval, remaining)))
        if poll["state"] != "running" or remaining <= 0:
            break

        # Progress values must increase; use the sequence's own progress if it reports any,
        # otherwise the elapsed time in seconds
        if poll["progress"]:
            progress, total = float(poll["progress"]["current"]), poll["progress"]["total"]
        else:
            progress, total = float(int(time.monotonic() - start)), None
        if progress > last_progress:
            last_progress = progress
            await ctx.report_progress(progress, total, _progress_message(poll))

    return await _call(bridge.execution_status)


# The complexity reported for this function comes from the number of nested tool and resource
# registrations, each of which is simple, rather than from branching logic
def build_server(  # noqa: C901
    bridge: SequencerBridge, poll_interval: float = 1.0, max_wait_s: float = 300.0
) -> MCPServer:
    """Build the MCP server, registering tools and resources that use the specified bridge.

    :param bridge: the SequencerBridge used to communicate with the sequencer
    :param poll_interval: interval in seconds at which execution progress is polled and reported
    :param max_wait_s: maximum wait time in seconds an agent may request in a single tool call
    :return: the configured MCPServer instance
    """
    server = MCPServer(name="odin-sequencer", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    async def list_sequences(
        module: Optional[str] = None, pattern: Optional[str] = None
    ) -> dict[str, Any]:
        """List the sequences loaded into the sequencer, with the summary line of each docstring.

        Returns the "total" number of sequences loaded, the number "matched" and "sequences",
        keyed by module name, then sequence name, with each sequence's summary. If too many
        sequences match to list at once, "modules" gives the number matching in each module
        instead, and "message" explains how to narrow the listing. Use describe_sequence to get
        a sequence's full docstring and parameters.

        :param module: only list sequences in this module
        :param pattern: only list sequences whose names match this case-insensitive glob
                        pattern, e.g. "*voltage*"
        """
        return await _call(bridge.sequence_listing, module, pattern)

    @server.tool(annotations=READ_ONLY)
    async def describe_sequence(name: str) -> dict[str, Any]:
        """Describe a sequence: its full docstring and parameters.

        Always read a sequence's docstring before running it. Returns the sequence "name", its
        "module", its "doc" docstring and "params" describing each parameter's kind, whether it
        is required, its type and its default value.

        :param name: name of the sequence
        """
        return await _call(bridge.describe_sequence, name)

    @server.tool(annotations=READ_ONLY)
    async def list_contexts(
        context: Optional[str] = None, pattern: Optional[str] = None
    ) -> dict[str, Any]:
        """List the sequencer context objects and the methods you are allowed to call on them.

        Returns the "total" number of allowed methods, the number "matched" and "contexts",
        keyed by context name, each with its "type", docstring "summary" and "methods", giving
        each method's "signature" and docstring "summary". If too many methods match to list at
        once, each context has a "method_count" instead, and "message" explains how to narrow
        the listing. Only methods allowed by the server configuration are included. Use
        describe_context_method to get a method's full docstring and parameters.

        :param context: only list methods of this context
        :param pattern: only list methods whose names match this case-insensitive glob pattern,
                        e.g. "read_*"
        """
        return await _call(bridge.context_listing, context, pattern)

    @server.tool(annotations=READ_ONLY)
    async def describe_context_method(context: str, method: str) -> dict[str, Any]:
        """Describe an allowed context method: its signature, full docstring and parameters.

        Read a method's docstring before calling it. Returns the "context", "method",
        "signature", "doc" docstring and "params", in the same form as for describe_sequence.

        :param context: name of the context object
        :param method: name of the method
        """
        return await _call(bridge.describe_context_method, context, method)

    @server.tool(annotations=DESTRUCTIVE)
    async def execute_sequence(
        ctx: Context, name: str, params: Optional[dict[str, Any]] = None, wait_s: float = 30.0
    ) -> dict[str, Any]:
        """Execute a sequence, waiting up to wait_s seconds for it to complete.

        Read the sequence's docstring with describe_sequence first. Parameters are passed by name
        in params; omitted parameters take their default values.

        Returns a status snapshot with a "state" of "completed" (with "result"), "aborted" (an
        abort was requested and the sequence then ended; "result" holds whatever it returned,
        typically a partial result), "failed" (with
        "error" and "error_type": "sequence" if the sequence raised the error, "communication" if
        contact with the sequencer was lost), "lost" (outcome unknown, e.g. the sequencer was
        restarted) or "running" if it is still executing after wait_s seconds; in that case call
        get_execution_status to keep waiting or abort_sequence to stop it. The snapshot includes
        "logs" output by the sequence and, while running, any "progress" it has reported.
        Only one sequence can execute at a time.

        :param name: name of the sequence to execute
        :param params: parameter values keyed by parameter name
        :param wait_s: maximum time in seconds to wait for the sequence to complete
        """
        await _call(bridge.start_sequence, name, params or {})
        return await _wait_for_execution(bridge, ctx, wait_s, poll_interval, max_wait_s)

    @server.tool(annotations=READ_ONLY)
    async def get_execution_status(ctx: Context, wait_s: float = 30.0) -> dict[str, Any]:
        """Get the status of the current or most recent sequence execution.

        If a sequence is running, waits up to wait_s seconds for it to complete. Returns a status
        snapshot in the same form as execute_sequence, including any log output since the
        previous status.

        :param wait_s: maximum time in seconds to wait for a running sequence to complete
        """
        return await _wait_for_execution(bridge, ctx, wait_s, poll_interval, max_wait_s)

    @server.tool(annotations=DESTRUCTIVE)
    async def abort_sequence() -> dict[str, Any]:
        """Abort the currently executing sequence.

        Sequences only stop at points where they check for an abort request, so some sequences
        may not stop immediately, or at all. Use get_execution_status to see the outcome.

        Returns {"aborted": true, "message": ...} once the sequence has stopped, or "aborted"
        false if it has not stopped yet.
        """
        return await _call(bridge.abort_sequence)

    @server.tool(annotations=DESTRUCTIVE)
    async def call_context_method(
        context: str, method: str, args: Optional[list[Any]] = None,
        kwargs: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Call a method on a sequencer context object.

        Context methods may act directly on the system (e.g. hardware), so read the method's
        docstring with describe_context_method first. Pass parameters whose kind is
        "positional_only" or "var_positional" in args, in order, and all others by name in
        kwargs. Calls are refused while a sequence is executing, unless the server allows them:
        sequences access the hardware they need themselves while running.

        Returns {"result": ...} with the method's return value, converted to JSON. Numpy arrays
        are returned with their "dtype", "shape" and "data", or summarised if they are large.

        :param context: name of the context object
        :param method: name of the method to call
        :param args: positional arguments
        :param kwargs: keyword arguments
        """
        result = await _call(bridge.call_context_method, context, method, args, kwargs)
        return {"result": result}

    @server.tool(annotations=DESTRUCTIVE)
    async def reload_sequences() -> dict[str, Any]:
        """Reload the sequence modules in the sequencer, picking up any changes to them.

        Returns whether the reload succeeded ("reloaded") and the updated listing of sequences,
        in the same form as list_sequences.
        """
        reloaded = await _call(bridge.reload_sequences)
        return {"reloaded": reloaded, **await _call(bridge.sequence_listing)}

    @server.tool(annotations=READ_ONLY)
    def get_recent_logs(count: int = 50) -> dict[str, Any]:
        """Get the most recent log output captured from sequences executed by this server.

        Use this to see log lines omitted from an execution status ("logs_omitted"). The server
        retains a limited number of recent lines (2000 by default).

        Returns {"logs": [...]} with up to count lines, oldest first.

        :param count: maximum number of lines to return
        """
        return {"logs": bridge.recent_logs(count)}

    @server.resource(
        "sequencer://sequences", name="sequences", mime_type="application/json",
        description="Listing of the sequences loaded into the sequencer, in the same form as "
                    "list_sequences",
    )
    def sequences_resource() -> str:
        """Return the listing of the sequences loaded into the sequencer.

        :return: JSON-encoded sequence listing
        """
        return json.dumps(bridge.sequence_listing())

    @server.resource(
        "sequencer://contexts", name="contexts", mime_type="application/json",
        description="Listing of the allowed context methods, in the same form as list_contexts",
    )
    def contexts_resource() -> str:
        """Return the listing of the allowed context methods.

        :return: JSON-encoded context method listing
        """
        return json.dumps(bridge.context_listing())

    return server


def run_streamable_http(server: MCPServer, host: str, port: int, log_level: str) -> None:
    """Run the MCP server with the streamable HTTP transport, using uvicorn.

    This replaces MCPServer.run("streamable-http"), so that uvicorn doesn't install its own log
    configuration: its log output then goes through the root logger, in the same format as the
    server's, and respects the server's logging level.

    :param server: the MCP server
    :param host: host to serve on
    :param port: port to serve on
    :param log_level: logging level name, e.g. "INFO"
    """
    import uvicorn

    app = server.streamable_http_app(host=host)
    uvicorn.run(app, host=host, port=port, log_config=None, log_level=log_level.lower())


def main(argv: Optional[list[str]] = None) -> None:
    """Run the odin-sequencer MCP server.

    Configuration is parsed from the command line and an optional INI-style file given with
    --config. See odin_sequencer.mcp.server.config for details.

    :param argv: command-line arguments, defaulting to sys.argv[1:]
    """
    config = parse_config(argv)

    # Diagnostics go to stderr, since stdout carries the MCP stdio transport. This must be set up
    # before the MCPServer is created, so that the MCP SDK leaves the logging configuration alone
    setup_logging(config.log_level)
    if config.allow_context_methods:
        logger.debug(
            "Context method calls allowed from %s: %s", config.allow_context_methods_source,
            ", ".join(config.allow_context_methods)
        )
        logger.debug(
            "Context method calls while a sequence is executing are %s",
            "allowed" if config.allow_context_during_execution else "refused"
        )
    else:
        logger.debug("Context method calls are disabled")

    bridge = SequencerBridge(
        config.address, config.ctrl_port, config.log_port,
        allowed_context_methods=config.allow_context_methods,
        context_timeout=config.context_timeout,
        allow_context_during_execution=config.allow_context_during_execution,
        max_log_lines=config.max_log_lines,
        max_list_items=config.max_list_items,
        log_buffer_size=config.log_buffer_size,
    )
    server = build_server(bridge)

    try:
        if config.transport == "stdio":
            server.run("stdio")
        else:
            run_streamable_http(server, config.host, config.port, config.log_level)
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
