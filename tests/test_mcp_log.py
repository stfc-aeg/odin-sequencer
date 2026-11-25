"""Tests for the diagnostic logging of the odin-sequencer MCP server and agent."""

import io
import logging
import re
import sys

import pytest

from odin_sequencer.mcp.log import LogFormatter, setup_logging, stream_supports_color

PREFIX = r"\d{6} \d{2}:\d{2}:\d{2} test_mcp_log:\d+\]"


def make_record(level=logging.INFO, msg="hello", args=(), exc_info=None):
    """Make a log record as if logged from this module."""
    return logging.getLogger("test").makeRecord(
        "test", level, __file__, 42, msg, args, exc_info
    )


@pytest.fixture
def root_logger():
    """Restore the root logger's handlers and level after a test."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)


def test_format():
    """Test that records are formatted as by odin-control (Tornado)."""
    formatted = LogFormatter(color=False).format(make_record())
    assert re.fullmatch(rf"\[I {PREFIX} hello", formatted)


@pytest.mark.parametrize("level, letter", [
    (logging.DEBUG, "D"), (logging.INFO, "I"), (logging.WARNING, "W"), (logging.ERROR, "E"),
    (logging.CRITICAL, "C"),
])
def test_level_letters(level, letter):
    """Test the level letter at the start of each line."""
    assert LogFormatter(color=False).format(make_record(level)).startswith(f"[{letter} ")


@pytest.mark.parametrize("level, code", [
    (logging.DEBUG, 4), (logging.INFO, 2), (logging.WARNING, 3), (logging.ERROR, 1),
    (logging.CRITICAL, 5),
])
def test_color(level, code):
    """Test that colour wraps only the prefix, in the level's colour."""
    formatted = LogFormatter(color=True).format(make_record(level))
    assert re.fullmatch(rf"\033\[3{code}m\[. {PREFIX}\033\[0m hello", formatted)


def test_unknown_level_is_not_colored():
    """Test that a level without a colour is left uncoloured."""
    formatted = LogFormatter(color=True).format(make_record(25))
    assert "\033" not in formatted


def test_continuation_lines_indented():
    """Test that continuation lines of a message are indented by four spaces."""
    formatted = LogFormatter(color=False).format(make_record(msg="one\ntwo\nthree"))
    assert formatted.endswith("one\n    two\n    three")


def test_exception_indented():
    """Test that an exception traceback follows the message, indented by four spaces."""
    try:
        raise ValueError("bad value")
    except ValueError:
        record = make_record(logging.ERROR, "failed", exc_info=sys.exc_info())
    lines = LogFormatter(color=False).format(record).split("\n")
    assert lines[0].endswith("failed")
    assert lines[1] == "    Traceback (most recent call last):"
    assert lines[-1] == "    ValueError: bad value"
    assert all(line.startswith("    ") for line in lines[1:])


def test_bad_message():
    """Test that a message that can't be formatted is reported rather than raising."""
    formatted = LogFormatter(color=False).format(make_record(msg="%d", args=("x",)))
    assert "Bad message (TypeError(" in formatted


class FakeTerminal(io.StringIO):
    """Stream that claims to be a terminal."""

    def isatty(self):
        """Return True, as for a terminal."""
        return True


def test_stream_supports_color(monkeypatch):
    """Test detection of streams that support colour."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert stream_supports_color(FakeTerminal())
    assert not stream_supports_color(io.StringIO())

    monkeypatch.setenv("TERM", "dumb")
    assert not stream_supports_color(FakeTerminal())

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NO_COLOR", "1")
    assert not stream_supports_color(FakeTerminal())


def test_stream_supports_color_failure():
    """Test that a stream that fails to answer is taken not to support colour."""
    class Broken:
        def isatty(self):
            raise ValueError("closed")

    assert not stream_supports_color(Broken())


def test_setup_logging(root_logger):
    """Test that setup_logging installs a single formatted handler at the given level."""
    setup_logging("INFO")
    assert root_logger.level == logging.INFO
    assert len(root_logger.handlers) == 1
    handler = root_logger.handlers[0]
    assert isinstance(handler.formatter, LogFormatter)
    assert handler.stream is sys.stderr

    setup_logging("DEBUG")
    assert root_logger.level == logging.DEBUG
    assert len(root_logger.handlers) == 1


def test_mcp_server_keeps_logging_configuration(root_logger):
    """Test that creating an MCP server after setup_logging doesn't add its own handler."""
    pytest.importorskip("mcp")
    from mcp.server.mcpserver import MCPServer

    setup_logging("WARNING")
    handlers = list(root_logger.handlers)
    MCPServer(name="test")
    assert root_logger.handlers == handlers


def test_run_streamable_http(monkeypatch):
    """Test that uvicorn is run without its own log configuration, at the server's level."""
    pytest.importorskip("mcp")
    uvicorn = pytest.importorskip("uvicorn")
    from mcp.server.mcpserver import MCPServer

    from odin_sequencer.mcp.server.app import run_streamable_http

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    run_streamable_http(MCPServer(name="test"), "127.0.0.1", 8765, "WARNING")
    [(app, kwargs)] = calls
    assert kwargs == {
        "host": "127.0.0.1", "port": 8765, "log_config": None, "log_level": "warning",
    }
    assert app is not None
