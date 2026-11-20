"""config.py - configuration parsing for the odin-sequencer MCP server.

Configuration options can be given on the command line and/or in an INI-style file specified with
the --config option, following the model of odin-control. Command-line options take priority over
the file, which takes priority over default values. An example file:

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

import argparse
import configparser
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


class ConfigError(Exception):
    """Exception raised for configuration errors."""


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


@dataclass(frozen=True)
class _Option:
    """Definition of a configuration option, available on the command line and in the file."""

    name: str
    section: str
    key: str
    switch: str
    help: str
    option_type: Callable[[str], Any] = str
    choices: Optional[Tuple[str, ...]] = None
    multiple: bool = False


def positive_int(value: str) -> int:
    """Convert a string to an integer of at least 1.

    :param value: string to convert
    :return: the positive integer
    :raises ValueError: if the value is not an integer or is less than 1
    """
    number = int(value)
    if number < 1:
        raise ValueError(f"{value} is not a positive integer")
    return number


# Used in argparse and config file error messages, e.g. "expected positive integer"
positive_int.__name__ = "positive integer"

_BOOLEAN_VALUES = {
    "true": True, "yes": True, "on": True, "1": True,
    "false": False, "no": False, "off": False, "0": False,
}


def boolean(value: str) -> bool:
    """Convert a string to a boolean, accepting the same values as configparser.

    :param value: string to convert, e.g. "true", "yes", "on" or "1" for True (case-insensitive)
    :return: the boolean value
    :raises ValueError: if the value is not a recognised boolean
    """
    try:
        return _BOOLEAN_VALUES[value.strip().lower()]
    except KeyError:
        raise ValueError(f"{value} is not a boolean") from None


# Used in config file error messages, e.g. "expected boolean"
boolean.__name__ = "boolean"

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
TRANSPORTS = ("stdio", "streamable-http")

OPTIONS = (
    _Option("address", "sequencer", "address", "--address", "sequencer RPC server address"),
    _Option("ctrl_port", "sequencer", "ctrl_port", "--ctrl-port", "sequencer RPC control port",
            int),
    _Option("log_port", "sequencer", "log_port", "--log-port", "sequencer RPC log port", int),
    _Option("transport", "server", "transport", "--transport", "MCP transport",
            choices=TRANSPORTS),
    _Option("host", "server", "host", "--host", "host for streamable-http transport"),
    _Option("port", "server", "port", "--port", "port for streamable-http transport", int),
    _Option("log_level", "server", "log_level", "--log-level",
            "logging level for server diagnostics, written to stderr", choices=LOG_LEVELS),
    _Option("max_log_lines", "server", "max_log_lines", "--max-log-lines",
            "maximum number of new log lines returned to the agent in each execution status; "
            "earlier lines can be retrieved with get_recent_logs", positive_int),
    _Option("log_buffer_size", "server", "log_buffer_size", "--log-buffer-size",
            "number of recent sequence log lines retained by the server", positive_int),
    _Option("max_list_items", "server", "max_list_items", "--max-list-items",
            "maximum number of sequences or context methods listed at once; larger listings show "
            "the number in each module or context instead, so the agent can narrow them",
            positive_int),
    _Option("context_timeout", "context", "timeout", "--context-timeout",
            "timeout in seconds for context method calls", float),
    _Option("allow_context_during_execution", "context", "allow_during_execution",
            "--allow-context-during-execution",
            "allow context method calls while a sequence is executing. Sequences are expected to "
            "access the hardware they need themselves while running, so such calls are refused "
            "unless this is enabled", boolean),
    _Option("allow_context_methods", "context", "allow", "--allow-context-method",
            "allow calls to context methods matching a glob pattern of the form "
            "'context.method', e.g. 'test_device.read_reg' or 'psu.*'. May be repeated, and "
            "replaces any patterns in the config file. Context method calls are disabled if no "
            "patterns are given", multiple=True),
)

_DEFAULTS = {f.name: f.default for f in fields(McpServerConfig) if f.default is not MISSING}


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser from the option definitions.

    All options default to None, so that options not given on the command line do not override
    values from the config file.

    :return: the argument parser
    """
    parser = argparse.ArgumentParser(
        description="MCP server for odin-sequencer, communicating with the sequencer via RPC"
    )
    parser.add_argument("--config", metavar="FILE", help="INI-style configuration file to parse")

    for option in OPTIONS:
        kwargs: Dict[str, Any] = {"dest": option.name, "default": None}
        help_text = option.help
        if option.multiple:
            kwargs.update(action="append", metavar="PATTERN")
        elif option.option_type is boolean:
            # Provides --option and --no-option, so the file value can be overridden either way
            kwargs.update(action=argparse.BooleanOptionalAction)
            help_text += f" (default: {_DEFAULTS[option.name]})"
        else:
            kwargs.update(type=option.option_type, choices=option.choices)
            help_text += f" (default: {_DEFAULTS[option.name]})"
        help_text += f" [file: {option.section}.{option.key}]"
        parser.add_argument(option.switch, help=help_text, **kwargs)

    return parser


def _split_patterns(value: str) -> List[str]:
    """Split a multi-valued option on newlines and commas, dropping empty items.

    :param value: raw option value
    :return: list of items
    """
    return [item.strip() for line in value.splitlines() for item in line.split(",")
            if item.strip()]


def parse_config_file(path: str) -> Dict[str, Any]:
    """Parse an INI-style config file.

    Unknown sections and keys are rejected, so that typos (e.g. in the context method allowlist)
    are not silently ignored.

    :param path: path of the config file
    :return: dictionary of the option values given in the file, converted to their types and
             keyed by option name
    :raises ConfigError: if the file cannot be read or contains invalid options or values
    """
    file_parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";", "#"))
    try:
        with open(path) as config_file:
            file_parser.read_file(config_file)
    except (OSError, configparser.Error) as error:
        raise ConfigError(f"Failed to parse configuration file {path}: {error}") from error

    known = {(option.section, option.key): option for option in OPTIONS}
    known_sections = {option.section for option in OPTIONS}

    values = {}
    for section in file_parser.sections():
        if section not in known_sections:
            raise ConfigError(
                f"Unknown section [{section}] in configuration file {path}. "
                f"Valid sections: {', '.join(sorted(known_sections))}"
            )
        for key, raw in file_parser.items(section):
            option = known.get((section, key))
            if option is None:
                valid = sorted(k for (s, k) in known if s == section)
                raise ConfigError(
                    f"Unknown option '{key}' in section [{section}] of configuration file "
                    f"{path}. Valid options: {', '.join(valid)}"
                )
            values[option.name] = _convert(option, raw, path)

    return values


def _convert(option: _Option, raw: str, path: str) -> Any:
    """Convert and validate a raw option value from the config file.

    :param option: definition of the option
    :param raw: raw value from the file
    :param path: path of the config file, used in error messages
    :return: the converted value, or a list of items for options with multiple values
    :raises ConfigError: if the value cannot be converted or is not a valid choice
    """
    where = f"{option.section}.{option.key} in configuration file {path}"
    if option.multiple:
        return _split_patterns(raw)
    try:
        value = option.option_type(raw.strip())
    except ValueError:
        raise ConfigError(
            f"Invalid value '{raw}' for {where}: expected {option.option_type.__name__}"
        ) from None
    if option.choices and value not in option.choices:
        raise ConfigError(
            f"Invalid value '{value}' for {where}: choose from {', '.join(option.choices)}"
        )
    return value


def parse_config(argv: Optional[Sequence[str]] = None) -> McpServerConfig:
    """Parse configuration from the command line and an optional config file.

    Values are resolved, in order of priority, from the command line, the config file given with
    --config, and the defaults. Errors are reported in the usual argparse way, exiting with
    status 2.

    :param argv: command-line arguments, defaulting to sys.argv[1:]
    :return: resolved configuration
    :raises SystemExit: with status 2, if the arguments or config file are invalid
    """
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    file_values = {}
    if args.config:
        try:
            file_values = parse_config_file(args.config)
        except ConfigError as error:
            parser.error(str(error))

    resolved = {}
    for option in OPTIONS:
        cli_value = getattr(args, option.name)
        if cli_value is not None:
            resolved[option.name] = cli_value
        elif option.name in file_values:
            resolved[option.name] = file_values[option.name]

    config = McpServerConfig(**resolved, config_file=args.config)
    if args.allow_context_methods is not None:
        config.allow_context_methods_source = "command line"
    elif "allow_context_methods" in file_values:
        config.allow_context_methods_source = f"config file {args.config}"

    return config
