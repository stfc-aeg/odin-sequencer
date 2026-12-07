=====
Usage
=====

To use Command Sequencer in a project::

    import odin_sequencer


MCP server
==========

odin-sequencer includes a standalone `Model Context Protocol <https://modelcontextprotocol.io>`_
(MCP) server, ``odin-sequencer-mcp``, which allows AI agents such as Claude Code to discover and
execute sequences, and to call allowed context methods. The MCP server runs as a separate process
and communicates with the sequencer only through its RPC interface, so it never runs inside the
odin-control server.

Installation
------------

The MCP server requires Python 3.10 or later. Install it with the ``mcp`` extra::

    pip install "odin-sequencer[mcp]"

Enabling RPC in the sequencer
-----------------------------

The sequencer adapter must have its RPC server enabled. See ``config/odin_sequencer_rpc.cfg`` for
an example::

    [adapter.odin_sequencer]
    module = odin_sequencer.adapter.SequencerAdapter
    sequence_location = examples/rpc/sequences
    enable_rpc = true
    rpc_addr = 127.0.0.1
    rpc_ctrl_port = 5555
    rpc_log_port = 6666

Running and configuring the MCP server
--------------------------------------

The MCP server is normally launched by the agent's MCP client, using the stdio transport. It can
also serve the streamable HTTP transport (``--transport streamable-http``). The HTTP endpoint has
no authentication: see :ref:`mcp-network-exposure` before binding it to anything other than
``127.0.0.1``.

Diagnostic messages are written to stderr at the level set by ``log_level``, in the same format as
odin-control, e.g. ``[D 261125 10:22:35 app:368] Context method calls are disabled``. The prefix
is coloured by level when stderr is a terminal. With the streamable HTTP transport, each request is
logged at ``INFO`` level.

Options can be given on the command line and/or in an INI-style configuration file specified with
``--config``. Command-line options take priority over the file, which takes priority over the
defaults. Unknown sections or options in the file are rejected, so that a typo cannot silently
change the configuration. Run ``odin-sequencer-mcp --help`` for the full list of options. An
annotated example is provided in ``config/mcp_server.cfg``::

    [sequencer]
    address = 127.0.0.1    ; sequencer RPC server address and ports
    ctrl_port = 5555
    log_port = 6666

    [server]
    transport = streamable-http ; stdio (the default) or streamable-http
    host = 127.0.0.1       ; host and port for streamable-http
    port = 8000
    log_level = INFO       ; diagnostics are written to stderr; the default is WARNING
    max_log_lines = 200    ; new log lines returned in each execution status
    log_buffer_size = 2000 ; recent log lines retained, available via get_recent_logs
    max_list_items = 100   ; sequences or context methods listed at once

    [context]
    timeout = 60           ; timeout for context method calls, in seconds
    allow =
        test_device.read_reg
        test_device.write_reg
    allow_during_execution = false

Discovering sequences and context methods
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Real deployments may load many sequences, so the agent discovers them in two steps, to avoid
filling its context with the details of every sequence. ``list_sequences`` lists sequence names
with the summary (first) line of each docstring, and ``describe_sequence`` returns a sequence's
full docstring and parameters. If more sequences match than ``max_list_items``, the listing shows
only the number of sequences in each module, and the agent narrows it by module or a name pattern.
Context methods are discovered in the same way, with ``list_contexts`` and
``describe_context_method``. The first line of each docstring should therefore summarise what the
sequence or method does.

Context method allowlist
~~~~~~~~~~~~~~~~~~~~~~~~

Context objects often control hardware directly, so calls to context methods are **disabled by
default**. To allow them, list glob patterns of the form ``context.method`` in the ``allow`` option
of the ``[context]`` section, one per line or comma-separated, or with one or more
``--allow-context-method`` command-line options, e.g. ``--allow-context-method 'psu.get_*'``.
Patterns given on the command line replace those in the file rather than adding to them, so the
effective allowlist always comes from a single place. It is logged at the ``INFO`` level when the
server starts.

Only allowed methods are shown to the agent, and calls to any other method are refused by the MCP
server, whatever the agent or its client does.

Context method calls while a sequence is executing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A sequence that needs to read or poll hardware while it runs is expected to do so itself, rather
than relying on a controlling client or agent to do it. Calling context methods while a sequence is
executing could interfere with the hardware the sequence is driving, so by default the MCP server
refuses context method calls while any sequence is executing, whether started by the MCP server or
another client. To allow them, set ``allow_during_execution = true`` in the ``[context]`` section,
or use ``--allow-context-during-execution`` (``--no-allow-context-during-execution`` overrides a
setting in the file).

The sequencer status is checked immediately before each call, so this guards against calls made
while a sequence is known to be running; it does not prevent a sequence started by another client
at the same moment.

Connecting Claude Code
----------------------

Register the server with Claude Code, using absolute paths::

    claude mcp add --scope local odin-sequencer -- \
        /path/to/venv/bin/odin-sequencer-mcp --config /path/to/mcp_server.cfg

Then start a new Claude Code session and check the connection with ``/mcp``. Use
``--scope project`` instead to share the configuration with others via a ``.mcp.json`` file in the
project.

Safety: requiring confirmation of actions
-----------------------------------------

The MCP server marks its tools that can change the state of the system (``execute_sequence``,
``abort_sequence``, ``reload_sequences`` and ``call_context_method``) as destructive, and its
discovery and status tools as read-only. These annotations are hints to the client only: depending
on its permission mode, a client may run any tool without asking. For example, Claude Code in auto
mode runs MCP tools without prompting unless permission rules say otherwise.

When the sequencer controls real hardware, require a person to confirm each action by adding
``ask`` permission rules for the tools that change things, e.g. in the project's
``.claude/settings.json`` or the user's ``~/.claude/settings.json``:

.. code-block:: json

    {
      "permissions": {
        "ask": [
          "mcp__odin-sequencer__execute_sequence",
          "mcp__odin-sequencer__abort_sequence",
          "mcp__odin-sequencer__reload_sequences",
          "mcp__odin-sequencer__call_context_method"
        ]
      }
    }

The tool names include the name the server was registered with (``odin-sequencer`` above). The
discovery and status tools are left unprompted. Note that permission rules are enforced by the
client, whereas the context method allowlist is enforced by the MCP server itself; use the
allowlist to restrict which hardware operations are possible at all, and permission rules to
require confirmation of those that are.

.. _mcp-network-exposure:

Network exposure of the streamable HTTP transport
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The streamable HTTP transport does not authenticate clients. Anyone who can reach the server's
host and port can use every tool it offers, including ``execute_sequence``, ``abort_sequence``,
``reload_sequences`` and any allowed context methods. Client permission rules give no protection
here, because a client that ignores them can connect directly.

By default the server binds to ``127.0.0.1``, so only processes on the same machine can connect. In
this case the MCP SDK also checks the ``Host`` and ``Origin`` headers of each request, which
protects against DNS rebinding attacks from web pages open in a local browser.

Setting ``host`` to another address, e.g. ``0.0.0.0``, accepts unauthenticated connections from
the network and turns off the ``Host`` and ``Origin`` checks. Only do this on a trusted network,
such as an isolated instrument or control network, and restrict access with a firewall where
possible. The real limits on what can be done to the system are:

- the context method allowlist;
- the safety checks in the sequences themselves.

So keep the allowlist minimal, and make sure sequences refuse dangerous operations themselves.

The stdio transport is not exposed to the network. The server is a child process of the client
that launched it.


MCP agent
=========

odin-sequencer-agent is an interactive chat agent that operates an odin-sequencer instance
through the MCP server. It can use a chat model from any provider LangChain supports, asks the
user to approve any tool call that may change the system, and can be used in a terminal or served
to web browsers. It is a separate project: see
`odin-sequencer-agent <https://github.com/stfc-aeg/odin-sequencer-agent>`_ for its installation and
use. Any other MCP client, such as Claude Code, can use the server in the same way.
