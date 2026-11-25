"""Chat agent for odin-sequencer, using the tools of its MCP server.

An interactive command-line agent, ``odin-sequencer-agent``, built with LangChain, that operates
an odin-sequencer instance through the MCP server, asking the user to approve any tool call that
may change the system:

- ``app``: the ``odin-sequencer-agent`` entry point
- ``chat``: the LangChain agent and interactive chat session
- ``config``: the agent's configuration options

The agent requires Python 3.11 or later and the ``agent`` extra, with the extra for the chosen
model provider, e.g. ``odin-sequencer[agent,agent-vertex]``.
"""
