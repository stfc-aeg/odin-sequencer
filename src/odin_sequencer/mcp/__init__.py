"""Model Context Protocol (MCP) support for odin-sequencer.

This package is divided into subpackages:

- ``server``: a standalone MCP server, ``odin-sequencer-mcp``, that allows AI agents to discover
  and execute sequences, and call allowed context methods, on an odin-sequencer instance via its
  RPC interface
- ``agent``: an interactive chat agent, ``odin-sequencer-agent``, that operates an odin-sequencer
  instance through the MCP server, using a chat model of the user's choice
- ``config``: configuration parsing from the command line and an INI-style file, shared by the
  server and agent
"""
