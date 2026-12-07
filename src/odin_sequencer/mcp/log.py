"""log.py - diagnostic logging for the odin-sequencer MCP server and agent.

Log output is written to stderr in the same format as odin-control, which adopts the format of
Tornado's log formatter, e.g.:

    [I 261125 10:22:35 app:341] Context method calls are disabled

The bracketed prefix gives the level (D, I, W, E or C), the date and time, and the module and line
number. When stderr is a terminal that supports colour, the prefix is coloured by level, as in
odin-control. Continuation lines of a message, and exception tracebacks, are indented by four
spaces.

The agent is a separate project, odin-sequencer-agent, which also uses setup_logging, so its
signature should be kept stable.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import logging
import os
import sys
from typing import Any, Dict, Optional, TextIO


def stream_supports_color(stream: TextIO) -> bool:
    """Return whether a stream is a terminal that supports colour.

    Colour is not used if the NO_COLOR environment variable is set, or TERM is "dumb".

    :param stream: the stream, e.g. sys.stderr
    :return: True if colour can be used
    """
    try:
        return (
            stream.isatty()
            and os.environ.get("TERM", "") != "dumb"
            and not os.environ.get("NO_COLOR")
        )
    except Exception:  # noqa: BLE001
        # It's always better to fall back to plain output than to fail at startup
        return False


class LogFormatter(logging.Formatter):
    """Log formatter replicating the format and colours of Tornado's, as used by odin-control."""

    DEFAULT_FORMAT = (
        "%(color)s[%(levelname)1.1s %(asctime)s %(module)s:%(lineno)d]%(end_color)s %(message)s"
    )
    DEFAULT_DATE_FORMAT = "%y%m%d %H:%M:%S"
    #: terminal colour numbers for each level: blue, green, yellow, red and magenta
    DEFAULT_COLORS = {
        logging.DEBUG: 4,
        logging.INFO: 2,
        logging.WARNING: 3,
        logging.ERROR: 1,
        logging.CRITICAL: 5,
    }
    RESET = "\033[0m"

    def __init__(self, color: Optional[bool] = None) -> None:
        """Initialise the formatter.

        :param color: whether to colour the prefix of each line by level. By default, colour is
                      used if stderr is a terminal that supports it.
        """
        super().__init__(datefmt=self.DEFAULT_DATE_FORMAT)
        if color is None:
            color = stream_supports_color(sys.stderr)
        self._colors: Dict[int, str] = {}
        if color:
            self._colors = {
                level: f"\033[3{code}m" for level, code in self.DEFAULT_COLORS.items()
            }

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record.

        :param record: the record
        :return: the formatted record, with continuation lines indented by four spaces
        """
        try:
            record.message = record.getMessage()
        except Exception as error:  # noqa: BLE001 - any error from the message is reported in it
            record.message = f"Bad message ({error!r}): {record.__dict__!r}"

        record.asctime = self.formatTime(record, self.datefmt)
        fields: Dict[str, Any] = dict(record.__dict__)
        fields["color"] = self._colors.get(record.levelno, "")
        fields["end_color"] = self.RESET if fields["color"] else ""
        formatted = self.DEFAULT_FORMAT % fields

        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            formatted = formatted.rstrip() + "\n" + record.exc_text
        return formatted.replace("\n", "\n    ")


def setup_logging(level: str) -> None:
    """Send log output to stderr in odin-control's format, at the given level.

    Any handlers already on the root logger are replaced, so that calling this more than once,
    or after a library has added its own handler, doesn't duplicate output. Call this before
    creating the MCP server: the MCP SDK then leaves the logging configuration alone.

    :param level: logging level name, e.g. "INFO"
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(LogFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
