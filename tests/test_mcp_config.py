"""Tests for configuration parsing of the odin-sequencer MCP server."""

import textwrap

import pytest

from odin_sequencer.mcp.config import split_items
from odin_sequencer.mcp.server.config import McpServerConfig, parse_config

FULL_CONFIG = """\
[sequencer]
address = 192.168.0.10
ctrl_port = 15555
log_port = 16666

[server]
transport = streamable-http   ; inline comment
host = 0.0.0.0
port = 9000
log_level = INFO
max_log_lines = 50
log_buffer_size = 500
max_list_items = 25

[context]
timeout = 12.5
allow =
    test_device.read_*
    # A commented-out pattern
    test_device.write_reg
allow_during_execution = yes
"""


@pytest.fixture
def write_config(tmp_path):
    """Return a function writing a config file and returning its path."""
    def _write_config(content):
        path = tmp_path / "mcp.cfg"
        path.write_text(textwrap.dedent(content))
        return str(path)
    return _write_config


def parse_error(capsys, argv):
    """Parse configuration expecting an error, returning the error message."""
    with pytest.raises(SystemExit) as excinfo:
        parse_config(argv)
    assert excinfo.value.code == 2
    return capsys.readouterr().err


def test_defaults():
    """Test that defaults are used when no options are given."""
    config = parse_config([])
    assert config == McpServerConfig()
    assert config.allow_context_methods == []
    assert config.allow_context_methods_source == "none"


def test_command_line_options():
    """Test that options are parsed from the command line."""
    config = parse_config([
        "--allow-context-method", "a.*", "--allow-context-method", "b.c",
        "--ctrl-port", "1234", "--transport", "streamable-http",
    ])
    assert config.allow_context_methods == ["a.*", "b.c"]
    assert config.allow_context_methods_source == "command line"
    assert config.ctrl_port == 1234
    assert config.transport == "streamable-http"
    assert (config.address, config.log_port) == ("127.0.0.1", 6666)


def test_file_options(write_config):
    """Test that all options are parsed from a config file, with the correct types."""
    path = write_config(FULL_CONFIG)
    config = parse_config(["--config", path])

    assert config == McpServerConfig(
        address="192.168.0.10", ctrl_port=15555, log_port=16666,
        transport="streamable-http", host="0.0.0.0", port=9000, log_level="INFO",
        max_log_lines=50, log_buffer_size=500, max_list_items=25,
        context_timeout=12.5, allow_context_during_execution=True,
        allow_context_methods=["test_device.read_*", "test_device.write_reg"],
        config_file=path, allow_context_methods_source=f"config file {path}",
    )


def test_command_line_overrides_file(write_config):
    """Test that command-line options override the file, keeping other file values."""
    path = write_config(FULL_CONFIG)
    config = parse_config(["--config", path, "--ctrl-port", "5555", "--log-level", "DEBUG"])

    assert config.ctrl_port == 5555
    assert config.log_level == "DEBUG"
    assert config.log_port == 16666
    assert config.address == "192.168.0.10"


def test_command_line_allowlist_replaces_file(write_config):
    """Test that allow patterns on the command line replace those in the file."""
    path = write_config(FULL_CONFIG)
    config = parse_config(["--config", path, "--allow-context-method", "psu.get_*"])

    assert config.allow_context_methods == ["psu.get_*"]
    assert config.allow_context_methods_source == "command line"


@pytest.mark.parametrize("allow, expected", [
    ("a.*, b.c,c.d", ["a.*", "b.c", "c.d"]),
    ("\n    a.*, b.c\n    c.d", ["a.*", "b.c", "c.d"]),
    ("", []),
])
def test_file_allowlist_formats(write_config, allow, expected):
    """Test comma-separated, multi-line and empty allowlists in the config file."""
    path = write_config(f"[context]\nallow = {allow}\n")
    assert parse_config(["--config", path]).allow_context_methods == expected


def test_missing_file(capsys, tmp_path):
    """Test that a missing config file is reported."""
    err = parse_error(capsys, ["--config", str(tmp_path / "missing.cfg")])
    assert "Failed to parse configuration file" in err


def test_unparseable_file(capsys, write_config):
    """Test that a file that is not in INI format is reported."""
    err = parse_error(capsys, ["--config", write_config("allow = a.*\n")])
    assert "Failed to parse configuration file" in err


def test_unknown_section(capsys, write_config):
    """Test that an unknown section is reported with the valid sections."""
    err = parse_error(capsys, ["--config", write_config("[contexts]\nallow = a.*\n")])
    assert "Unknown section [contexts]" in err
    assert "context, sequencer, server" in err


def test_unknown_option(capsys, write_config):
    """Test that a misspelt option is reported rather than silently ignored."""
    err = parse_error(capsys, ["--config", write_config("[context]\nalow = a.*\n")])
    assert "Unknown option 'alow' in section [context]" in err
    assert "Valid options: allow, allow_during_execution, timeout" in err


def test_invalid_int(capsys, write_config):
    """Test that an invalid integer value is reported."""
    err = parse_error(capsys, ["--config", write_config("[sequencer]\nctrl_port = abc\n")])
    assert "Invalid value 'abc' for sequencer.ctrl_port" in err
    assert "expected int" in err


def test_invalid_choice(capsys, write_config):
    """Test that an invalid choice value is reported."""
    err = parse_error(capsys, ["--config", write_config("[server]\ntransport = sse\n")])
    assert "Invalid value 'sse' for server.transport" in err
    assert "stdio, streamable-http" in err


def test_allow_during_execution_defaults_to_false():
    """Test that context method calls during execution are refused by default."""
    assert parse_config([]).allow_context_during_execution is False


@pytest.mark.parametrize("value, expected", [
    ("true", True), ("On", True), ("1", True), ("false", False), ("NO", False), ("0", False),
])
def test_allow_during_execution_in_file(write_config, value, expected):
    """Test boolean values of allow_during_execution in the config file."""
    path = write_config(f"[context]\nallow_during_execution = {value}\n")
    assert parse_config(["--config", path]).allow_context_during_execution is expected


@pytest.mark.parametrize("file_value, flag, expected", [
    ("false", "--allow-context-during-execution", True),
    ("true", "--no-allow-context-during-execution", False),
])
def test_allow_during_execution_command_line_overrides_file(write_config, file_value, flag,
                                                            expected):
    """Test that the command-line flags override allow_during_execution in either direction."""
    path = write_config(f"[context]\nallow_during_execution = {file_value}\n")
    assert parse_config(["--config", path, flag]).allow_context_during_execution is expected


def test_invalid_boolean(capsys, write_config):
    """Test that an invalid boolean value is reported."""
    path = write_config("[context]\nallow_during_execution = maybe\n")
    err = parse_error(capsys, ["--config", path])
    assert "Invalid value 'maybe' for context.allow_during_execution" in err
    assert "expected boolean" in err


def test_log_limits_from_command_line():
    """Test that log limits can be set on the command line."""
    config = parse_config(
        ["--max-log-lines", "10", "--log-buffer-size", "100", "--max-list-items", "5"]
    )
    assert (config.max_log_lines, config.log_buffer_size, config.max_list_items) == (10, 100, 5)


@pytest.mark.parametrize("value", ["0", "-5", "many"])
def test_invalid_log_limit_in_file(capsys, write_config, value):
    """Test that a log limit in the file must be a positive integer."""
    err = parse_error(capsys, ["--config", write_config(f"[server]\nmax_log_lines = {value}\n")])
    assert f"Invalid value '{value}' for server.max_log_lines" in err
    assert "expected positive integer" in err


def test_invalid_log_limit_on_command_line(capsys):
    """Test that a log limit on the command line must be a positive integer."""
    err = parse_error(capsys, ["--log-buffer-size", "0"])
    assert "invalid positive integer value: '0'" in err


@pytest.mark.parametrize("commas, expected", [
    (True, ["a", "b", "c", "d", "e"]),
    (False, ["a, b", "c, d", "e"]),
])
def test_split_items(commas, expected):
    """Test splitting multi-valued options on newlines, and on commas unless disabled."""
    assert split_items("a, b\n  c, d\n\n e ", commas=commas) == expected
