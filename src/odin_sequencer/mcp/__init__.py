"""Model Context Protocol (MCP) support for odin-sequencer.

This package currently implements a standalone MCP server that allows AI agents to discover and
execute sequences, and call allowed context methods, on an odin-sequencer instance via its RPC
interface:

- ``bridge``: SequencerBridge, which communicates with the sequencer using RPC clients
- ``server``: the MCP server application and the ``odin-sequencer-mcp`` entry point
- ``config``: configuration parsing from the command line and an INI-style file

It may be extended in future with MCP client or agent functionality.
"""
