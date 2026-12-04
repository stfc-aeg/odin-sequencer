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

odin-sequencer also includes an interactive command-line chat agent, ``odin-sequencer-agent``,
which operates an odin-sequencer instance through the MCP server. It is built with
`LangChain <https://docs.langchain.com>`_, so it can use a chat model from any provider LangChain
supports, including Claude or Gemini on Vertex AI, OpenAI or an OpenAI-compatible server, and
local models served by Ollama.

Installation
------------

The agent requires Python 3.11 or later. Install it with the ``agent`` extra, together with the
extra for your model provider::

    pip install "odin-sequencer[agent,agent-vertex]"    # Claude or Gemini on Vertex AI
    pip install "odin-sequencer[agent,agent-openai]"    # OpenAI or an OpenAI-compatible server
    pip install "odin-sequencer[agent,agent-ollama]"    # Ollama

Other providers supported by LangChain's ``init_chat_model`` can be used by installing their
``langchain-<provider>`` package.

Running and configuring the agent
---------------------------------

As for the MCP server, options can be given on the command line and/or in an INI-style
configuration file specified with ``--config``, and command-line options take priority. Run
``odin-sequencer-agent --help`` for the full list of options. An annotated example is provided in
``config/mcp_agent.cfg``::

    [mcp]
    url = http://127.0.0.1:8000/mcp
    ; server_config = config/mcp_server.cfg

    [model]
    model = google_anthropic_vertex:claude-opus-5-5
    ; base_url = http://localhost:11434

    [agent]
    log_level = WARNING

    [provider.google_anthropic_vertex]
    max_tokens = 16000
    ; project = my-gcp-project
    location = global

The agent reaches the MCP server in one of two ways; give exactly one of:

``url``
    the URL of an MCP server already running with the streamable HTTP transport, e.g. started with
    ``odin-sequencer-mcp --config config/mcp_server.cfg``.

``server_config``
    an MCP server configuration file. The agent launches the server itself over stdio, using the
    same Python environment, and stops it on exit. The transport set in the server's configuration
    is ignored.

Either one given on the command line (``--url`` or ``--server-config``) replaces the other in the
file.

The ``model`` option is required and has the form ``provider:model``, e.g. ``openai:gpt-5`` or
``ollama:qwen3:8b``; the model name may itself contain colons. ``base_url`` sets the address of
the provider's API, for example a self-hosted model server.

Each ``[provider.<name>]`` section gives keyword arguments passed to the chat model when the
model's provider is ``<name>``, so settings for several providers can be kept in one file and
selected with ``--model``. Unlike the other sections, the keys of these sections are not checked.
Their values are converted to Python literals where possible (numbers, ``true`` and ``false``,
quoted strings, lists), and are otherwise used as strings.

Credentials are not set in the configuration file. Each provider reads them from its own
environment variables, e.g. ``OPENAI_API_KEY``; Vertex AI uses Google application default
credentials (``gcloud auth application-default login``).

For Claude on Vertex AI (``google_anthropic_vertex``), ``project`` and ``location`` may be left
out of the provider section. The project is then taken from the ``GOOGLE_CLOUD_PROJECT`` (or
``CLOUD_ML_PROJECT_ID``) environment variable, or else from the application default credentials,
i.e. the gcloud default project. The location is taken from the ``GOOGLE_CLOUD_REGION`` (or
``CLOUD_ML_REGION``) environment variable, but otherwise defaults to ``us-central1``, which may not
serve the model you want, so set it in the provider section or the environment. Note that the
``ANTHROPIC_VERTEX_PROJECT_ID`` and ``GOOGLE_CLOUD_LOCATION`` variables are not used.

Using the agent
---------------

Type a request at the ``>`` prompt, and type ``exit`` or press Ctrl-D to quit. The agent follows
the instructions published by the MCP server: it discovers sequences and reads their descriptions
before running them. In a terminal, replies are rendered as Markdown as they stream, a spinner
shows what the agent is doing, each tool call is shown, and progress notifications from the server
are printed while a sequence runs. A toolbar below the prompt shows the model, the connection to
the MCP server and the number of tokens used in the session.

Prompts are kept in a history file between sessions (``history_file``, by default
``~/.odin-sequencer-agent-history``) and can be recalled with the up and down keys. Press
Esc-Enter to start a new line within a prompt.

The conversation history is kept for the whole session, so later requests can refer to earlier
ones. When input or output is not a terminal, e.g. when requests are piped in, the agent reads
lines with plain input and prints plain text, so that it can be scripted.

Approving changes
~~~~~~~~~~~~~~~~~

Before calling any tool that the MCP server does not mark as read-only (``execute_sequence``,
``abort_sequence``, ``reload_sequences`` and ``call_context_method``), the agent describes the
call, e.g. the sequence to run and its parameters, and asks for approval:

``y``
    run it.

``a``
    run it, and allow it without asking for the rest of the session. This covers the specific
    sequence (with any parameters) or context method, not every sequence or method;
    ``abort_sequence`` and ``reload_sequences`` are allowed as a whole.

anything else
    reject it, with an optional reason that is passed back to the model.

The discovery and status tools run without asking. As with other clients, the context method
allowlist of the MCP server still limits which context methods can be called at all.

Cancelling
~~~~~~~~~~

Press Ctrl-C while the agent is replying, or when asked for approval, to cancel the current request
without leaving the agent; the conversation can then continue. Cancelling the agent does not stop a
sequence it started, so if a sequence is still running the agent asks whether to abort it.

Commands
~~~~~~~~

Input starting with ``/`` is a command, handled by the agent itself without the model. Press Tab to
complete command names.

``/help``
    show the commands.

``/tools``
    list the MCP server's tools, and which need approval.

``/sequences [module] [pattern]``
    list sequences, optionally in a module and/or with names matching a pattern, e.g.
    ``/sequences *add*``. A single argument containing ``*``, ``?`` or ``[`` is taken as a pattern,
    and otherwise as a module.

``/status``
    show the status of the current or most recent sequence execution.

``/abort``
    abort the running sequence, after confirmation.

``/approvals [reset]``
    show what is allowed without asking for the rest of the session, or reset it.

``/clear``
    start a new conversation, so that the agent no longer sees earlier messages. Approvals are
    kept.

``/exit``, ``/quit``
    quit the agent.

Commands that call the MCP server's tools, such as ``/abort``, call them directly: typing the
command is taken as approval.
