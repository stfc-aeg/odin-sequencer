"""MCP server for odin-sequencer.

A standalone MCP server that allows AI agents to discover and execute sequences, and call allowed
context methods, on an odin-sequencer instance via its RPC interface:

- ``app``: the MCP server application and the ``odin-sequencer-mcp`` entry point
- ``bridge``: SequencerBridge, which communicates with the sequencer using RPC clients
- ``config``: the server's configuration options

The server can also be run with ``python -m odin_sequencer.mcp.server``.
"""
