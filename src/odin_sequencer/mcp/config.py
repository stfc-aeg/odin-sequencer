"""config.py - shared configuration parsing for the odin-sequencer MCP server and agent.

Configuration options can be given on the command line and/or in an INI-style file specified with
the --config option, following the model of odin-control. Command-line options take priority over
the file, which takes priority over default values.

Each application defines its options as a sequence of Option instances, from which both the
command-line parser and the config file parser are built. Unknown sections and keys in the file
are rejected, so that typos are not silently ignored.

The agent is a separate project, odin-sequencer-agent, which imports this module, so its public
names (Option, parse_options, build_arg_parser, positive_int, passthrough_value, LOG_LEVELS)
should be kept stable.

An application may also accept free-form "passthrough" sections named <prefix>.<name>, e.g.
[provider.openai], whose keys are not checked. Their values are converted to Python literals
where possible (e.g. 16000 to an integer, true to True), and are otherwise kept as strings.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import argparse
import ast
import configparser
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple


class ConfigError(Exception):
    """Exception raised for configuration errors."""


@dataclass(frozen=True)
class Option:
    """Definition of a configuration option, available on the command line and in the file."""

    name: str
    section: str
    key: str
    switch: str
    help: str
    option_type: Callable[[str], Any] = str
    choices: Optional[Tuple[str, ...]] = None
    multiple: bool = False
    #: whether file values of an option with multiple values may also be separated by commas,
    #: rather than only by newlines, e.g. False for values that may themselves contain commas
    split_commas: bool = True
    metavar: Optional[str] = None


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


def build_arg_parser(
    options: Sequence[Option], defaults: Mapping[str, Any], description: str
) -> argparse.ArgumentParser:
    """Build a command-line argument parser from option definitions.

    All options default to None, so that options not given on the command line do not override
    values from the config file. Default values are shown in the help text only.

    :param options: definitions of the options
    :param defaults: default values of the options, keyed by option name, shown in the help text
    :param description: description of the application, shown in the help text
    :return: the argument parser
    """
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", metavar="FILE", help="INI-style configuration file to parse")

    for option in options:
        kwargs: Dict[str, Any] = {"dest": option.name, "default": None}
        help_text = option.help
        if option.multiple:
            kwargs.update(action="append", metavar=option.metavar)
        else:
            if option.option_type is boolean:
                # Provides --option and --no-option, so the file value can be overridden either way
                kwargs.update(action=argparse.BooleanOptionalAction)
            else:
                kwargs.update(type=option.option_type, choices=option.choices,
                              metavar=option.metavar)
            if option.name in defaults:
                help_text += f" (default: {defaults[option.name]})"
        help_text += f" [file: {option.section}.{option.key}]"
        parser.add_argument(option.switch, help=help_text, **kwargs)

    return parser


def split_items(value: str, commas: bool = True) -> List[str]:
    """Split a multi-valued option on newlines, and commas if allowed, dropping empty items.

    :param value: raw option value
    :param commas: whether commas also separate items
    :return: list of items
    """
    lines = value.splitlines()
    items = [item for line in lines for item in line.split(",")] if commas else lines
    return [item.strip() for item in items if item.strip()]


# Passthrough values, keyed by section prefix, then the name after the prefix, then key
Passthrough = Dict[str, Dict[str, Dict[str, Any]]]


def parse_config_file(
    path: str, options: Sequence[Option], passthrough_prefixes: Sequence[str] = ()
) -> Tuple[Dict[str, Any], Passthrough]:
    """Parse an INI-style config file.

    Unknown sections and keys are rejected, so that typos (e.g. in the context method allowlist)
    are not silently ignored. Sections named <prefix>.<name>, for a prefix in
    passthrough_prefixes, may contain any keys.

    :param path: path of the config file
    :param options: definitions of the options that may appear in the file
    :param passthrough_prefixes: prefixes of the passthrough section names accepted
    :return: tuple of a dictionary of the option values given in the file, converted to their
             types and keyed by option name, and the passthrough values, keyed by prefix, then
             the name after the prefix, then key. Every prefix is present, even if it has no
             sections.
    :raises ConfigError: if the file cannot be read or contains invalid options or values
    """
    file_parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";", "#"))
    try:
        with open(path) as config_file:
            file_parser.read_file(config_file)
    except (OSError, configparser.Error) as error:
        raise ConfigError(f"Failed to parse configuration file {path}: {error}") from error

    known = {(option.section, option.key): option for option in options}
    known_sections = {option.section for option in options}

    values = {}
    passthrough: Passthrough = {prefix: {} for prefix in passthrough_prefixes}
    for section in file_parser.sections():
        prefix, _, name = section.partition(".")
        if prefix in passthrough and name:
            passthrough[prefix][name] = {
                key: passthrough_value(raw) for key, raw in file_parser.items(section)
            }
            continue
        if section not in known_sections:
            valid_sections = sorted(known_sections)
            valid_sections += [f"{prefix}.<name>" for prefix in passthrough_prefixes]
            raise ConfigError(
                f"Unknown section [{section}] in configuration file {path}. "
                f"Valid sections: {', '.join(valid_sections)}"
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

    return values, passthrough


def passthrough_value(raw: str) -> Any:
    """Convert a raw passthrough value to a Python literal, if possible.

    Python literals such as numbers, quoted strings, lists, True, False and None are converted.
    The words true and false are also accepted as booleans, in any case. Other values, including
    unquoted text, are returned as stripped strings.

    :param raw: raw value from the file
    :return: the converted value
    """
    value = raw.strip()
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return value


def _convert(option: Option, raw: str, path: str) -> Any:
    """Convert and validate a raw option value from the config file.

    :param option: definition of the option
    :param raw: raw value from the file
    :param path: path of the config file, used in error messages
    :return: the converted value, or a list of items for options with multiple values
    :raises ConfigError: if the value cannot be converted or is not a valid choice
    """
    where = f"{option.section}.{option.key} in configuration file {path}"
    if option.multiple:
        return split_items(raw, commas=option.split_commas)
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


class ParsedOptions(NamedTuple):
    """Result of parsing the command line and config file."""

    #: the parsed command-line arguments
    args: argparse.Namespace
    #: the option values given in the config file, keyed by option name
    file_values: Dict[str, Any]
    #: the resolved option values, keyed by option name
    resolved: Dict[str, Any]
    #: passthrough values from the config file, as returned by parse_config_file
    passthrough: Passthrough


def parse_options(
    parser: argparse.ArgumentParser,
    options: Sequence[Option],
    argv: Optional[Sequence[str]] = None,
    passthrough_prefixes: Sequence[str] = (),
) -> ParsedOptions:
    """Parse the command line and optional config file, and resolve the option values.

    Values are resolved, in order of priority, from the command line, the config file given with
    --config, and the defaults. Options given in neither place are omitted from the resolved
    values, so that the defaults of the application's configuration class apply. Errors are
    reported in the usual argparse way, exiting with status 2.

    :param parser: argument parser, as built by build_arg_parser
    :param options: definitions of the options
    :param argv: command-line arguments, defaulting to sys.argv[1:]
    :param passthrough_prefixes: prefixes of the passthrough section names accepted in the file
    :return: the parsed arguments, the values given in the config file, the resolved values and
             the passthrough values
    :raises SystemExit: with status 2, if the arguments or config file are invalid
    """
    args = parser.parse_args(argv)

    file_values: Dict[str, Any] = {}
    passthrough: Passthrough = {prefix: {} for prefix in passthrough_prefixes}
    if args.config:
        try:
            file_values, passthrough = parse_config_file(
                args.config, options, passthrough_prefixes
            )
        except ConfigError as error:
            parser.error(str(error))

    resolved = {}
    for option in options:
        cli_value = getattr(args, option.name)
        if cli_value is not None:
            resolved[option.name] = cli_value
        elif option.name in file_values:
            resolved[option.name] = file_values[option.name]

    return ParsedOptions(args, file_values, resolved, passthrough)
