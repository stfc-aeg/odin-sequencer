"""config.py - configuration parsing for the odin-sequencer MCP server.

Configuration options can be given on the command line and/or in an INI-style file specified with
the --config option, as described in odin_sequencer.mcp.config. Command-line options take priority
over the file, which takes priority over default values. An example file:

    [sequencer]
    address = 127.0.0.1
    ctrl_port = 5555
    log_port = 6666

    [server]
    transport = stdio
    host = 127.0.0.1
    port = 8000
    log_level = WARNING
    max_log_lines = 200
    log_buffer_size = 2000
    max_list_items = 100

    [context]
    timeout = 60
    allow =
        test_device.read_*
        test_device.write_reg
    allow_during_execution = false

The [context] allow option lists glob patterns of context methods that agents may call, one per
line or comma-separated. Patterns given on the command line replace those in the file. Context
method calls are refused while a sequence is executing, unless allow_during_execution is true.

Tim Nicholls, STFC Detector Systems Software Group.
"""

from dataclasses import MISSING, dataclass, field, fields
from typing import List, Optional, Sequence

from ..config import LOG_LEVELS, Option, boolean, build_arg_parser, parse_options, positive_int


@dataclass
class McpServerConfig:
    """Resolved configuration of the MCP server."""

    address: str = "127.0.0.1"
    ctrl_port: int = 5555
    log_port: int = 6666
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "WARNING"
    max_log_lines: int = 200
    log_buffer_size: int = 2000
    max_list_items: int = 100
    context_timeout: float = 60.0
    allow_context_during_execution: bool = False
    allow_context_methods: List[str] = field(default_factory=list)
    config_file: Optional[str] = None
    allow_context_methods_source: str = "none"


TRANSPORTS = ("stdio", "streamable-http")

OPTIONS = (
    Option("address", "sequencer", "address", "--address", "sequencer RPC server address"),
    Option("ctrl_port", "sequencer", "ctrl_port", "--ctrl-port", "sequencer RPC control port",
           int),
    Option("log_port", "sequencer", "log_port", "--log-port", "sequencer RPC log port", int),
    Option("transport", "server", "transport", "--transport", "MCP transport",
           choices=TRANSPORTS),
    Option("host", "server", "host", "--host",
           "host for streamable-http transport, which is unauthenticated: bind to a host other "
           "than 127.0.0.1 only on a trusted network"),
    Option("port", "server", "port", "--port", "port for streamable-http transport", int),
    Option("log_level", "server", "log_level", "--log-level",
           "logging level for server diagnostics, written to stderr", choices=LOG_LEVELS),
    Option("max_log_lines", "server", "max_log_lines", "--max-log-lines",
           "maximum number of new log lines returned to the agent in each execution status; "
           "earlier lines can be retrieved with get_recent_logs", positive_int),
    Option("log_buffer_size", "server", "log_buffer_size", "--log-buffer-size",
           "number of recent sequence log lines retained by the server", positive_int),
    Option("max_list_items", "server", "max_list_items", "--max-list-items",
           "maximum number of sequences or context methods listed at once; larger listings show "
           "the number in each module or context instead, so the agent can narrow them",
           positive_int),
    Option("context_timeout", "context", "timeout", "--context-timeout",
           "timeout in seconds for context method calls", float),
    Option("allow_context_during_execution", "context", "allow_during_execution",
           "--allow-context-during-execution",
           "allow context method calls while a sequence is executing. Sequences are expected to "
           "access the hardware they need themselves while running, so such calls are refused "
           "unless this is enabled", boolean),
    Option("allow_context_methods", "context", "allow", "--allow-context-method",
           "allow calls to context methods matching a glob pattern of the form "
           "'context.method', e.g. 'test_device.read_reg' or 'psu.*'. May be repeated, and "
           "replaces any patterns in the config file. Context method calls are disabled if no "
           "patterns are given", multiple=True, metavar="PATTERN"),
)

_DEFAULTS = {f.name: f.default for f in fields(McpServerConfig) if f.default is not MISSING}


def parse_config(argv: Optional[Sequence[str]] = None) -> McpServerConfig:
    """Parse configuration from the command line and an optional config file.

    Values are resolved, in order of priority, from the command line, the config file given with
    --config, and the defaults. Errors are reported in the usual argparse way, exiting with
    status 2.

    :param argv: command-line arguments, defaulting to sys.argv[1:]
    :return: resolved configuration
    :raises SystemExit: with status 2, if the arguments or config file are invalid
    """
    parser = build_arg_parser(
        OPTIONS, _DEFAULTS,
        "MCP server for odin-sequencer, communicating with the sequencer via RPC",
    )
    parsed = parse_options(parser, OPTIONS, argv)
    args = parsed.args

    config = McpServerConfig(**parsed.resolved, config_file=args.config)
    if args.allow_context_methods is not None:
        config.allow_context_methods_source = "command line"
    elif "allow_context_methods" in parsed.file_values:
        config.allow_context_methods_source = f"config file {args.config}"

    return config
