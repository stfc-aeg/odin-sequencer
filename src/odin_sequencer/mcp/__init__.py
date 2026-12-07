"""Model Context Protocol (MCP) support for odin-sequencer.

This package is divided into subpackages:

- ``server``: a standalone MCP server, ``odin-sequencer-mcp``, that allows AI agents to discover
  and execute sequences, and call allowed context methods, on an odin-sequencer instance via its
  RPC interface
- ``config``: configuration parsing from the command line and an INI-style file
- ``log``: diagnostic logging in the format of odin-control

The chat agent for the MCP server is a separate project, odin-sequencer-agent, which also uses
``config`` and ``log``, so their public names should be kept stable.
"""
