"""bridge.py - bridge between the odin-sequencer MCP server and the sequencer RPC interface.

This module implements the SequencerBridge class, which manages the RPC client connections used by
the MCP server, tracks the execution of sequences in the background so that agents can poll their
status and abort them, captures sequence log output, enforces the context method allowlist and
converts results into JSON-serialisable data.

The bridge is synchronous and has no dependency on the MCP SDK, so that it can be tested in
isolation. The MCP server calls it from worker threads.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import collections
import contextlib
import difflib
import fnmatch
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

from ...rpc.client import (
    OdinSequencerClient,
    OdinSequencerClientCancelled,
    OdinSequencerClientError,
)
from ...rpc.protocol import ExecuteParams, ExecuteScope

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover
    import numpy

logger = logging.getLogger(__name__)


class BridgeError(Exception):
    """Exception raised for errors that should be reported back to the agent."""

    pass


class BridgeTimeoutError(BridgeError):
    """Exception raised when the sequencer does not respond within the timeout."""

    pass


class _BridgeCancelled(BridgeError):
    """Exception raised internally when a request is cancelled, e.g. for a lost execution."""

    pass


class BridgeSequencerError(BridgeError):
    """Exception raised when the sequencer returns an error response to a request.

    This indicates that the request reached the sequencer and failed there, e.g. because a sequence
    or context method raised an exception, as opposed to a communication failure.
    """

    pass


def _summary(doc: Optional[str]) -> str:
    """Return the summary line of a docstring, i.e. its first non-blank line.

    :param doc: the docstring, which may be empty or None
    :return: the summary line, or an empty string if there is none
    """
    for line in (doc or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _matches(name: str, pattern: Optional[str]) -> bool:
    """Check whether a name matches an optional case-insensitive glob pattern.

    :param name: the name to check
    :param pattern: glob pattern, e.g. "*voltage*", or None to match any name
    :return: True if the name matches, or no pattern is given
    """
    return pattern is None or fnmatch.fnmatch(name.lower(), pattern.lower())


def _drain_log_socket(client: Any) -> None:
    """Discard any log messages queued on a client's log socket.

    :param client: RPC client whose log socket is drained; clients without one are ignored
    """
    log_socket = getattr(client, "log_socket", None)
    if log_socket is None:
        return
    while log_socket.poll(0):
        log_socket.recv_multipart()


class _ClientSlot:
    """A lazily-connected RPC client protected by a lock.

    The underlying ZeroMQ sockets are not thread-safe, so each slot serialises access to its
    client. The client is created on first use and discarded after a timeout or transport error,
    so that a fresh connection is made on the next call. Discarding after a timeout is essential,
    since a late response would otherwise be returned as the response to the next request.
    """

    def __init__(
        self, name: str, factory: Callable[[], Any], endpoint: str = "sequencer"
    ) -> None:
        """Initialise the client slot.

        :param name: name of the slot, used in error messages
        :param factory: callable returning a new connected RPC client
        :param endpoint: description of the sequencer endpoint, used in connection error messages
        """
        self.name = name
        self._factory = factory
        self.endpoint = endpoint
        self._client = None
        self.lock = threading.Lock()
        # Cleared when the slot is abandoned, e.g. for a lost execution
        self.active = True

    def call(self, func: Callable[[Any], Any]) -> Any:
        """Call func with the connected client, serialised by the slot lock.

        :param func: callable taking the RPC client as its only argument
        :return: the value returned by func
        :raises BridgeError: as for call_unlocked
        """
        with self.lock:
            return self.call_unlocked(func)

    def call_unlocked(self, func: Callable[[Any], Any]) -> Any:
        """Call func with the connected client. The caller must hold the slot lock.

        The client is connected first if necessary. It is discarded after a timeout,
        cancellation or communication error, but kept after an error response from the sequencer.

        :param func: callable taking the RPC client as its only argument
        :return: the value returned by func
        :raises BridgeSequencerError: if the sequencer returns an error response
        :raises BridgeTimeoutError: if the sequencer does not respond within the timeout
        :raises _BridgeCancelled: if the request is cancelled
        :raises BridgeError: if the connection fails or another communication error occurs
        """
        if self._client is None:
            try:
                self._client = self._factory()
            except OdinSequencerClientError as error:
                logger.debug("Connection to sequencer failed (%s): %s", self.name, error)
                raise BridgeError(
                    f"Unable to connect to the sequencer at {self.endpoint}: no response (is "
                    "odin-control running with RPC enabled?)"
                ) from error

        try:
            return func(self._client)
        except OdinSequencerClientCancelled as error:
            # A late response may still arrive, so the client cannot be reused
            self.discard()
            raise _BridgeCancelled(str(error)) from error
        except OdinSequencerClientError as error:
            # An error response from the sequencer; the connection itself is still good. Report
            # the error data, which describes the underlying exception, if available.
            detail = error.data if isinstance(getattr(error, "data", None), str) else str(error)
            raise BridgeSequencerError(detail) from error
        except TimeoutError as error:
            self.discard()
            raise BridgeTimeoutError(
                f"Timeout waiting for response from sequencer ({self.name})"
            ) from error
        except Exception as error:
            self.discard()
            raise BridgeError(
                f"Communication error with sequencer ({self.name}): {error}"
            ) from error

    def discard(self, close: bool = True) -> None:
        """Discard the current client so that a new connection is made on next use.

        :param close: close the discarded client if True
        """
        client, self._client = self._client, None
        if client is not None and close:
            # Best effort: the client is being discarded anyway
            with contextlib.suppress(Exception):
                client.close()


class _Execution:
    """State of a sequence execution started by the bridge."""

    def __init__(self, sequence: str, params: Dict[str, Any], slot: _ClientSlot) -> None:
        """Initialise the execution state.

        :param sequence: name of the sequence being executed
        :param params: keyword arguments passed to the sequence
        :param slot: client slot used to execute the sequence
        """
        self.sequence = sequence
        self.params = params
        self.started = time.monotonic()
        self.finished: Optional[float] = None
        self.done = threading.Event()
        self.cancel = threading.Event()
        self.slot: _ClientSlot = slot
        self.result: Any = None
        self.error: Optional[str] = None
        self.error_type: Optional[str] = None
        self.abort_requested = False
        self.lost = False
        self.server_idle_since: Optional[float] = None
        self.unreachable_since: Optional[float] = None


class SequencerBridge:
    """Bridge between the MCP server and the odin-sequencer RPC interface.

    The bridge uses three RPC clients so that operations do not block each other:

    - an execution client, used only to execute sequences in a background thread. Log messages
      received while waiting for a sequence to complete are captured in a bounded buffer.
    - a control client, used for discovery, status, abort and reload requests.
    - a context client, used for context method calls, which may be slow (e.g. hardware access).

    Every RPC client receives all log messages, so the control and context clients discard them.
    """

    #: Terminal execution states
    TERMINAL_STATES = ("completed", "aborted", "failed", "lost")

    # The parameters are independent settings, each with a default, so are not grouped
    def __init__(  # noqa: PLR0913
        self,
        address: str = "127.0.0.1",
        ctrl_port: int = 5555,
        log_port: int = 6666,
        *,
        allowed_context_methods: Iterable[str] = (),
        control_timeout: float = 10.0,
        context_timeout: float = 60.0,
        allow_context_during_execution: bool = False,
        log_buffer_size: int = 2000,
        max_log_lines: int = 200,
        max_array_elements: int = 1000,
        max_list_items: int = 100,
        lost_grace: float = 5.0,
        unreachable_grace: float = 30.0,
        client_factory: Callable[..., Any] = OdinSequencerClient,
    ) -> None:
        """Initialise the bridge.

        :param address: address of the sequencer RPC server
        :param ctrl_port: RPC control port
        :param log_port: RPC log port
        :param allowed_context_methods: glob patterns of the form 'context.method' that context
                                        method calls must match; context calls are disabled if empty
        :param control_timeout: timeout in seconds for control requests
        :param context_timeout: timeout in seconds for context method calls
        :param allow_context_during_execution: allow context method calls while a sequence is
                                               executing; they are refused if False, since
                                               sequences are expected to access the hardware
                                               they need themselves while running
        :param log_buffer_size: maximum number of captured log lines retained
        :param max_log_lines: maximum number of log lines returned in a single status snapshot
        :param max_array_elements: arrays larger than this are summarised rather than returned
        :param max_list_items: maximum number of sequences or context methods listed at once;
                               larger listings are replaced by an overview of the number in each
                               module or context
        :param lost_grace: seconds the server must report no execution, while the bridge is still
                           waiting for a result, before the execution is considered lost
        :param unreachable_grace: seconds the sequencer must be unreachable, while the bridge is
                                  still waiting for a result, before the execution is considered
                                  lost
        :param client_factory: callable used to create RPC clients (for testing)
        """
        self.address = address
        self.allowed_context_methods = list(allowed_context_methods)
        self.control_timeout_ms = int(control_timeout * 1000)
        self.context_timeout_ms = int(context_timeout * 1000)
        self.allow_context_during_execution = allow_context_during_execution
        self.max_log_lines = max_log_lines
        self.max_array_elements = max_array_elements
        self.max_list_items = max_list_items
        self.lost_grace = lost_grace
        self.unreachable_grace = unreachable_grace

        def make_factory(print_func: Callable[[str], None]) -> Callable[[], Any]:
            """Return a factory creating clients that pass log messages to print_func."""
            return lambda: client_factory(
                address, ctrl_port=ctrl_port, log_port=log_port, emit_exceptions=True,
                print_func=print_func
            )

        self._make_factory = make_factory
        self._endpoint = f"tcp://{address}:{ctrl_port}"
        self._exec_slot = self._new_exec_slot()
        self._control_slot = _ClientSlot(
            "control", make_factory(self._discard_log), self._endpoint
        )
        self._context_slot = _ClientSlot(
            "context", make_factory(self._discard_log), self._endpoint
        )

        self._log_lock = threading.Lock()
        self._log_lines: Deque[Tuple[int, str]] = collections.deque(maxlen=log_buffer_size)
        self._log_count = 0
        self._log_cursor = 0

        self._state_lock = threading.Lock()
        self._execution: Optional[_Execution] = None
        # Sequence information used to validate executions, with the sequences version reported
        # by the sequencer when it was fetched; only accessed with the state lock held
        self._sequence_cache: Optional[Tuple[int, Dict[str, Any]]] = None

    def _new_exec_slot(self) -> _ClientSlot:
        """Create the slot for the execution client, which captures sequence log messages.

        Log messages are only captured while the slot is active, so that a client abandoned with
        a lost execution cannot add stale or duplicate messages to the log.

        :return: the new execution client slot
        """
        def capture(message: str) -> None:
            """Capture a log message if the slot is still active."""
            # slot is bound when the closure is called, after the slot has been created
            if slot.active:
                self._capture_log(message)

        slot = _ClientSlot("execution", self._make_factory(capture), self._endpoint)
        return slot

    # ----------------------------------------------------------------------------------------
    # Logging
    # ----------------------------------------------------------------------------------------

    def _capture_log(self, message: str) -> None:
        """Capture a log message received by the execution client.

        :param message: log message to add to the buffer
        """
        with self._log_lock:
            self._log_lines.append((self._log_count, message))
            self._log_count += 1

    @staticmethod
    def _discard_log(message: str) -> None:
        """Discard log messages received by the control and context clients.

        :param message: log message, which is ignored
        """
        pass

    def _latest_log(self) -> Optional[str]:
        """Return the most recent captured log line.

        :return: the most recent log line, or None if none have been captured
        """
        with self._log_lock:
            return self._log_lines[-1][1] if self._log_lines else None

    def _take_new_logs(self) -> Dict[str, Any]:
        """Return log lines not yet returned to the agent and advance the cursor.

        At most max_log_lines of the most recent new lines are returned.

        :return: dictionary with the new lines in "logs", oldest first, and, if earlier lines
                 were dropped, their number in "logs_omitted" and an explanation in "logs_note"
        """
        with self._log_lock:
            lines = [line for (n, line) in self._log_lines if n >= self._log_cursor]
            self._log_cursor = self._log_count
        omitted = max(0, len(lines) - self.max_log_lines)
        result: Dict[str, Any] = {"logs": lines[omitted:]}
        if omitted:
            result["logs_omitted"] = omitted
            result["logs_note"] = (
                f"{omitted} earlier log lines omitted; call get_recent_logs with a larger count "
                "to see more"
            )
        return result

    def recent_logs(self, count: int = 50) -> List[str]:
        """Return the most recent captured log lines.

        :param count: maximum number of lines to return
        :return: list of log lines, oldest first
        """
        with self._log_lock:
            lines = [line for (_, line) in self._log_lines]
        return lines[-count:] if count > 0 else []

    # ----------------------------------------------------------------------------------------
    # Discovery
    # ----------------------------------------------------------------------------------------

    def _control_request(
        self, method: str, params: Any = None, timeout_ms: Optional[int] = None
    ) -> Any:
        """Make a request using the control client.

        :param method: RPC method name
        :param params: parameters of the request
        :param timeout_ms: timeout in milliseconds, defaulting to the control timeout
        :return: the result of the request
        :raises BridgeError: if the request fails, as for _ClientSlot.call_unlocked
        """
        timeout = timeout_ms if timeout_ms is not None else self.control_timeout_ms
        return self._control_slot.call(lambda c: c.request(method, params, timeout=timeout))

    def list_sequences(self) -> Dict[str, Any]:
        """Return information about the sequences loaded into the sequencer.

        :return: dictionary of sequence information keyed by module name, then sequence name
        :raises BridgeError: if the request to the sequencer fails
        """
        return self._control_request("get_sequences")

    def is_context_method_allowed(self, context: str, method: str) -> bool:
        """Check whether a context method matches an allowlist pattern.

        :param context: name of the context
        :param method: name of the method
        :return: True if calls to the method are allowed
        """
        name = f"{context}.{method}"
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in self.allowed_context_methods)

    def list_contexts(self) -> Dict[str, Any]:
        """Return information about the contexts and methods the agent is allowed to call.

        Contexts and methods not matching the allowlist are omitted.

        :return: dictionary of context information keyed by context name, containing only the
                 allowed methods; empty if context method calls are disabled
        :raises BridgeError: if the request to the sequencer fails
        """
        if not self.allowed_context_methods:
            return {}

        contexts = self._control_request("get_contexts")
        allowed = {}
        for name, info in contexts.items():
            methods = {
                method: method_info for method, method_info in info.get("methods", {}).items()
                if self.is_context_method_allowed(name, method)
            }
            if methods:
                allowed[name] = dict(info, methods=methods)
        return allowed

    def _current_sequences(self) -> Dict[str, Any]:
        """Return the current sequence information, using the cache if it is up to date.

        The sequencer status is requested to obtain the sequences version, so this normally
        costs only a small status request rather than fetching all sequence information.

        :return: dictionary of sequence information keyed by module name, then sequence name
        :raises BridgeError: if a request to the sequencer fails
        """
        with self._state_lock:
            status = self.get_status()
            return self._cached_sequences(status.get("sequences_version"))

    def sequence_listing(
        self, module: Optional[str] = None, pattern: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return a compact listing of the sequences, with the summary line of each docstring.

        If more sequences match than max_list_items, the sequences are not listed: if they are
        in more than one module, the number matching in each module is returned instead, so that
        the listing can be narrowed; if they are all in one module, only the first max_list_items
        are listed, in name order.

        :param module: only list sequences in this module, if given
        :param pattern: only list sequences whose names match this case-insensitive glob pattern
        :return: dictionary with the "total" number of sequences loaded, the number "matched",
                 and either "sequences" (module name to sequence name to summary) or "modules"
                 (module name to number of matching sequences), with a "message" if the listing
                 is incomplete or empty and the number of sequences "omitted" if truncated
        :raises BridgeError: if a request to the sequencer fails
        """
        sequences = self._current_sequences()
        total = sum(len(module_sequences) for module_sequences in sequences.values())

        matched: Dict[str, Dict[str, str]] = {}
        for module_name in sorted(sequences):
            if module is not None and module_name != module:
                continue
            module_sequences = sequences[module_name]
            names = sorted(name for name in module_sequences if _matches(name, pattern))
            if names:
                matched[module_name] = {
                    name: _summary(module_sequences[name].get("doc")) for name in names
                }

        count = sum(len(module_sequences) for module_sequences in matched.values())
        listing: Dict[str, Any] = {"total": total, "matched": count}
        limit = self.max_list_items

        if count == 0:
            listing["sequences"] = {}
            listing["message"] = "No sequences match the given module or pattern"
        elif count <= limit:
            listing["sequences"] = matched
        elif len(matched) > 1:
            listing["modules"] = {name: len(seqs) for name, seqs in matched.items()}
            listing["message"] = (
                f"{count} sequences match, more than the {limit} that can be listed at once, so "
                "only the number in each module is shown. Call list_sequences with a module "
                "and/or pattern to list them."
            )
        else:
            module_name, module_sequences = next(iter(matched.items()))
            listing["sequences"] = {module_name: dict(list(module_sequences.items())[:limit])}
            listing["omitted"] = count - limit
            listing["message"] = (
                f"Only the first {limit} of {count} matching sequences in module "
                f"'{module_name}' are listed. Call list_sequences with a pattern (e.g. "
                "'*voltage*') to narrow the listing."
            )
        return listing

    def describe_sequence(self, name: str) -> Dict[str, Any]:
        """Return full information about a sequence.

        :param name: name of the sequence
        :return: dictionary with the sequence "name", its "module", its "doc" docstring and its
                 "params", describing each parameter's kind, whether it is required, its type
                 and its default value
        :raises BridgeError: if the sequence does not exist or a request to the sequencer fails
        """
        sequences = self._current_sequences()
        for module_name, module_sequences in sequences.items():
            if name in module_sequences:
                info = module_sequences[name]
                return {
                    "name": name, "module": module_name, "doc": info.get("doc", ""),
                    "params": info.get("params", {}),
                }
        raise self._unknown_sequence_error(name, sequences)

    @staticmethod
    def _unknown_sequence_error(name: str, sequences: Dict[str, Any]) -> BridgeError:
        """Create an error for an unknown sequence, suggesting similarly named sequences.

        :param name: the unknown sequence name
        :param sequences: sequence information keyed by module name, then sequence name
        :return: the error to raise
        """
        names = sorted(seq for module_sequences in sequences.values() for seq in module_sequences)
        message = f"Unknown sequence '{name}'."
        if not names:
            return BridgeError(f"{message} No sequences are loaded.")
        close = difflib.get_close_matches(name, names, n=5)
        if close:
            message += f" Did you mean: {', '.join(close)}?"
        return BridgeError(f"{message} Use list_sequences to find sequences.")

    def context_listing(
        self, context: Optional[str] = None, pattern: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return a compact listing of the allowed context methods.

        Each context is listed with its type and docstring summary, and each allowed method with
        its signature and docstring summary. If more methods match than max_list_items, the
        methods are not listed: if they are in more than one context, the number matching in
        each context is returned instead; if they are all in one context, only the first
        max_list_items are listed, in name order.

        :param context: only list methods of this context, if given
        :param pattern: only list methods whose names match this case-insensitive glob pattern
        :return: dictionary with the "total" number of allowed methods, the number "matched",
                 and "contexts", mapping context name to its "type", "summary" and either its
                 "methods" (method name to "signature" and "summary") or "method_count", with a
                 "message" if the listing is incomplete or empty, or context calls are disabled
        :raises BridgeError: if a request to the sequencer fails
        """
        if not self.allowed_context_methods:
            return {
                "total": 0, "matched": 0, "contexts": {},
                "message": "Context method calls are disabled on this server",
            }

        contexts = self.list_contexts()
        total = sum(len(info.get("methods", {})) for info in contexts.values())

        matched: Dict[str, Tuple[Dict[str, Any], Dict[str, Dict[str, str]]]] = {}
        for context_name in sorted(contexts):
            if context is not None and context_name != context:
                continue
            info = contexts[context_name]
            methods = {
                method: {
                    "signature": method_info.get("signature", ""),
                    "summary": _summary(method_info.get("doc")),
                }
                for method, method_info in sorted(info.get("methods", {}).items())
                if _matches(method, pattern)
            }
            if methods:
                context_entry = {"type": info.get("type", ""), "summary": _summary(info.get("doc"))}
                matched[context_name] = (context_entry, methods)

        count = sum(len(methods) for _, methods in matched.values())
        listing: Dict[str, Any] = {"total": total, "matched": count}
        limit = self.max_list_items

        if count == 0:
            listing["contexts"] = {}
            listing["message"] = "No allowed context methods match the given context or pattern"
        elif count <= limit:
            listing["contexts"] = {
                name: dict(entry, methods=methods) for name, (entry, methods) in matched.items()
            }
        elif len(matched) > 1:
            listing["contexts"] = {
                name: dict(entry, method_count=len(methods))
                for name, (entry, methods) in matched.items()
            }
            listing["message"] = (
                f"{count} context methods match, more than the {limit} that can be listed at "
                "once, so only the number in each context is shown. Call list_contexts with a "
                "context and/or pattern to list them."
            )
        else:
            name, (entry, methods) = next(iter(matched.items()))
            listing["contexts"] = {name: dict(entry, methods=dict(list(methods.items())[:limit]))}
            listing["omitted"] = count - limit
            listing["message"] = (
                f"Only the first {limit} of {count} matching methods of context '{name}' are "
                "listed. Call list_contexts with a pattern (e.g. 'read_*') to narrow the listing."
            )
        return listing

    def describe_context_method(self, context: str, method: str) -> Dict[str, Any]:
        """Return full information about an allowed context method.

        :param context: name of the context
        :param method: name of the method
        :return: dictionary with the "context", "method", "signature", "doc" docstring and
                 "params", in the same form as for describe_sequence
        :raises BridgeError: if context method calls are disabled, the method is not allowed or
                             does not exist, or a request to the sequencer fails
        """
        self._check_context_method_allowed(context, method)
        method_info = self.list_contexts().get(context, {}).get("methods", {}).get(method)
        if method_info is None:
            raise BridgeError(
                f"Unknown context method '{context}.{method}'. Use list_contexts to see the "
                "methods that can be called."
            )
        return {
            "context": context, "method": method,
            "signature": method_info.get("signature", ""), "doc": method_info.get("doc", ""),
            "params": method_info.get("params", {}),
        }

    def get_status(self) -> Dict[str, Any]:
        """Return the execution status reported by the sequencer.

        :return: status dictionary, including "is_executing", "sequence", "progress" and
                 "sequences_version"
        :raises BridgeError: if the request to the sequencer fails
        """
        return self._control_request("get_status")

    # ----------------------------------------------------------------------------------------
    # Sequence execution
    # ----------------------------------------------------------------------------------------

    def _cached_sequences(self, version: Optional[int]) -> Dict[str, Any]:
        """Return sequence information, fetching it only if the cached copy may be out of date.

        The information is cached with the sequences version reported by the sequencer, and
        fetched again only when the version changes, i.e. when the loaded sequences may have
        changed. If the sequencer reloads between reporting the version and returning the
        information, newer information is cached under the older version, so it is fetched again
        next time; the cache is never stale for the version it is held under. If the sequencer
        does not report a version, the information is fetched every time. The caller must hold
        the state lock.

        :param version: sequences version from the sequencer status, or None if not reported
        :return: dictionary of sequence information keyed by module name, then sequence name
        :raises BridgeError: if the request to the sequencer fails
        """
        if version is not None and self._sequence_cache is not None:
            cached_version, sequences = self._sequence_cache
            if cached_version == version:
                return sequences

        sequences = self.list_sequences()
        if version is not None:
            self._sequence_cache = (version, sequences)
        return sequences

    def _validate_sequence(
        self, name: str, params: Dict[str, Any], version: Optional[int] = None
    ) -> None:
        """Check that the sequence exists and the parameters are valid for it.

        The caller must hold the state lock.

        :param name: name of the sequence
        :param params: keyword arguments for the sequence
        :param version: sequences version from the sequencer status, used to decide whether
                        cached sequence information can be used
        :raises BridgeError: if the sequence does not exist, a parameter is not accepted by it,
                             or the sequencer cannot be contacted
        """
        sequences = self._cached_sequences(version)
        for module_sequences in sequences.values():
            if name in module_sequences:
                seq_params = module_sequences[name].get("params", {})
                break
        else:
            raise self._unknown_sequence_error(name, sequences)

        accepts_any = any(p.get("kind") == "var_keyword" for p in seq_params.values())
        unknown = sorted(set(params) - set(seq_params))
        if unknown and not accepts_any:
            raise BridgeError(
                f"Unknown parameter(s) for sequence '{name}': {', '.join(unknown)}. "
                f"Valid parameters: {', '.join(seq_params) or 'none'}"
            )

    def start_sequence(self, name: str, params: Optional[Dict[str, Any]] = None) -> None:
        """Start executing a sequence in the background.

        :param name: name of the sequence to execute
        :param params: keyword arguments to pass to the sequence
        :raises BridgeError: if the sequence or parameters are invalid, a sequence is already
                             executing, or the sequencer cannot be contacted
        """
        params = dict(params or {})

        with self._state_lock:
            if self._execution and not self._execution.done.is_set():
                self._refresh_execution(self._execution)
                if not self._execution.lost:
                    raise BridgeError(
                        f"Sequence '{self._execution.sequence}' is already executing. Wait for it "
                        "to complete or abort it before starting another."
                    )

            status = self.get_status()
            if status.get("is_executing"):
                raise BridgeError(
                    f"Sequence '{status.get('sequence')}' is already executing on the sequencer "
                    "(started by another client). Wait for it to complete or abort it."
                )

            self._validate_sequence(name, params, status.get("sequences_version"))

            # Connect the execution client now so that connection errors are reported directly,
            # and discard log messages queued since the last execution (e.g. from context calls)
            with self._exec_slot.lock:
                self._exec_slot.call_unlocked(_drain_log_socket)

            # Discard any logs from previous executions not yet returned to the agent
            with self._log_lock:
                self._log_cursor = self._log_count

            execution = _Execution(name, params, self._exec_slot)
            self._execution = execution

        thread = threading.Thread(
            target=self._run_execution, args=(execution,), name=f"execute-{name}", daemon=True
        )
        thread.start()

    def _run_execution(self, execution: _Execution) -> None:
        """Execute a sequence using the execution client and record the outcome.

        If the execution is lost, its request is cancelled: the client is closed from this thread
        (ZeroMQ sockets must not be closed from another thread) and the thread exits.

        :param execution: the execution to run, updated with its result or error
        """
        try:
            execution.result = execution.slot.call(
                lambda c: c.request(
                    "execute",
                    ExecuteParams(
                        scope=ExecuteScope.SEQUENCE, method=execution.sequence, args=[],
                        kwargs=execution.params
                    ),
                    cancel=execution.cancel,
                )
            )
        except _BridgeCancelled:
            logger.debug("Execution of '%s' abandoned", execution.sequence)
        except BridgeSequencerError as error:
            execution.error = str(error)
            execution.error_type = "sequence"
        except BridgeError as error:
            execution.error = str(error)
            execution.error_type = "communication"
        except Exception as error:  # pragma: no cover - defensive
            # Without this, the execution would be reported as completed with no result
            logger.exception("Unexpected error executing sequence '%s'", execution.sequence)
            execution.error = f"Unexpected error: {error}"
            execution.error_type = "communication"
        finally:
            if not execution.lost:
                execution.finished = time.monotonic()
            execution.done.set()

    def _refresh_execution(self, execution: _Execution) -> Optional[Dict[str, Any]]:
        """Get the sequencer status for a running execution, updating its lost state.

        An execution is considered lost if the bridge is still waiting for its result but either
        the sequencer has reported no sequence executing for lost_grace seconds (e.g. it was
        restarted), or the sequencer has been unreachable for unreachable_grace seconds (e.g. it
        has stopped). Without this, the execution thread could wait indefinitely. The waiting
        thread and its client are abandoned, and a new execution client is created on next use.
        The caller must hold the state lock.

        :param execution: the execution to check
        :return: the sequencer status, or None if the execution is finished or the sequencer is
                 unreachable
        """
        if execution.done.is_set() or execution.lost:
            return None

        now = time.monotonic()
        try:
            status = self.get_status()
        except BridgeError:
            if execution.unreachable_since is None:
                execution.unreachable_since = now
            elif now - execution.unreachable_since >= self.unreachable_grace:
                self._mark_lost(execution, (
                    "Lost contact with the sequencer: it has not responded for "
                    f"{self.unreachable_grace:g} seconds, so the outcome of the sequence is unknown"
                ))
            return None

        execution.unreachable_since = None
        if status.get("is_executing"):
            execution.server_idle_since = None
        elif execution.server_idle_since is None:
            execution.server_idle_since = now
        elif now - execution.server_idle_since >= self.lost_grace:
            self._mark_lost(execution, (
                "Lost track of the sequence: the sequencer reports no sequence executing but no "
                "result was received (was the sequencer restarted?)"
            ))
        return status

    def _mark_lost(self, execution: _Execution, error: str) -> None:
        """Mark an execution as lost, abandoning its execution thread and client.

        Marking an execution that is already lost has no effect. The caller must hold the state
        lock.

        :param execution: the execution to mark as lost
        :param error: error message describing why the execution was lost
        """
        if execution.lost:
            return
        execution.lost = True
        execution.error = error
        execution.error_type = "communication"
        execution.finished = time.monotonic()
        self._abandon(execution)
        # The execution thread holds the old slot lock until it exits, so use a fresh slot. Only
        # replace the current slot if it belongs to this execution, not to a newer one.
        if self._exec_slot is execution.slot:
            self._exec_slot = self._new_exec_slot()

    @staticmethod
    def _abandon(execution: _Execution) -> None:
        """Stop capturing logs for an execution and cancel its request, so its thread exits.

        :param execution: the execution to abandon
        """
        execution.slot.active = False
        execution.cancel.set()

    def poll_execution(self, timeout: float = 1.0) -> Dict[str, Any]:
        """Wait up to timeout seconds for the current execution to finish and report progress.

        Unlike execution_status, this does not consume captured log lines, so it can be called
        repeatedly while waiting.

        :param timeout: maximum time to wait in seconds
        :return: dictionary with "state", "sequence", "progress" and "latest_log" keys;
                 "latest_log" is omitted if no sequence has been executed
        """
        execution = self._execution
        if execution is None:
            return {"state": "idle", "sequence": None, "progress": None}

        # Wait without the state lock held, so that other requests are not blocked
        execution.done.wait(max(0.0, timeout))

        with self._state_lock:
            status = self._refresh_execution(execution)
        progress = self._progress_from_status(status) if status is not None else None

        return {
            "state": self._state(execution),
            "sequence": execution.sequence,
            "progress": progress,
            "latest_log": self._latest_log(),
        }

    @staticmethod
    def _progress_from_status(status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Extract reported progress from a sequencer status.

        :param status: status dictionary returned by get_status
        :return: dictionary with "current" and "total" keys, or None if no progress has been
                 reported
        """
        progress = status.get("progress") or {}
        current, total = progress.get("current", -1), progress.get("total", -1)
        if current is None or total is None or current < 0 or total < 0:
            return None
        return {"current": current, "total": total}

    @staticmethod
    def _state(execution: _Execution) -> str:
        """Return the state of an execution.

        :param execution: the execution
        :return: "running", or one of the TERMINAL_STATES
        """
        if execution.lost:
            return "lost"
        if not execution.done.is_set():
            return "running"
        if execution.error is not None:
            return "failed"
        # The sequencer cannot confirm that a sequence honoured an abort request, so a sequence
        # that ends without error after one was requested is reported as aborted
        return "aborted" if execution.abort_requested else "completed"

    def execution_status(self) -> Dict[str, Any]:
        """Return a full status snapshot of the current or most recent execution.

        The snapshot includes any log lines captured since the previous snapshot.

        :return: dictionary describing the execution state, result or error, progress and logs
        """
        execution = self._execution
        if execution is None:
            snapshot: Dict[str, Any] = {
                "state": "idle", "message": "No sequence has been executed by this server"
            }
            try:
                server_status = self.get_status()
                if server_status.get("is_executing"):
                    snapshot["message"] = (
                        f"Sequence '{server_status.get('sequence')}' is executing on the sequencer "
                        "(started by another client)"
                    )
                    snapshot["progress"] = self._progress_from_status(server_status)
            except BridgeError:
                pass
            return snapshot

        with self._state_lock:
            status = self._refresh_execution(execution)
        state = self._state(execution)
        end = execution.finished if execution.finished is not None else time.monotonic()
        snapshot = {
            "state": state,
            "sequence": execution.sequence,
            "params": execution.params,
            "elapsed_s": round(end - execution.started, 1),
        }
        if execution.abort_requested:
            snapshot["abort_requested"] = True

        if state == "running":
            snapshot["progress"] = (
                self._progress_from_status(status) if status is not None else None
            )
        elif state in ("completed", "aborted"):
            snapshot["result"] = self.to_jsonable(execution.result)
        else:
            snapshot["error"] = execution.error
            snapshot["error_type"] = execution.error_type

        snapshot.update(self._take_new_logs())
        return snapshot

    def abort_sequence(self) -> Dict[str, Any]:
        """Request that the currently executing sequence is aborted.

        Sequences must check for abort requests to stop early; the sequencer waits for the
        sequence to stop before acknowledging the request.

        :return: dictionary with "aborted", False if the sequence had not stopped within the
                 control timeout, and a "message"
        :raises BridgeError: if the request to the sequencer fails for a reason other than a
                             timeout
        """
        execution = self._execution
        if execution is not None and not execution.done.is_set():
            execution.abort_requested = True

        try:
            self._control_request("abort")
        except BridgeTimeoutError:
            return {
                "aborted": False,
                "message": "Abort requested, but the sequence has not yet stopped. Sequences "
                           "only stop at points where they check for an abort request.",
            }

        return {"aborted": True, "message": "Sequence execution aborted"}

    def reload_sequences(self) -> bool:
        """Reload the sequence modules in the sequencer.

        :return: True if the reload succeeded
        :raises BridgeError: if the request to the sequencer fails
        """
        return bool(self._control_request("reload"))

    # ----------------------------------------------------------------------------------------
    # Context method calls
    # ----------------------------------------------------------------------------------------

    def _check_context_method_allowed(self, context: str, method: str) -> None:
        """Check that context method calls are enabled and the method matches the allowlist.

        :param context: name of the context
        :param method: name of the method
        :raises BridgeError: if context method calls are disabled or the method is not allowed
        """
        if not self.allowed_context_methods:
            raise BridgeError(
                "Context method calls are disabled. Start the MCP server with "
                "--allow-context-method to enable them."
            )
        if not self.is_context_method_allowed(context, method):
            raise BridgeError(
                f"Calling '{context}.{method}' is not allowed. Use list_contexts to see the "
                "methods that can be called."
            )

    def call_context_method(
        self, context: str, method: str, args: Optional[List[Any]] = None,
        kwargs: Optional[Dict[str, Any]] = None
    ) -> Any:
        """Call a method on a sequencer context object.

        Unless allow_context_during_execution is set, the call is refused if a sequence is
        executing, whether started by this server or another client. The sequencer status is
        checked immediately before the call, so this protects against calls made while a sequence
        is known to be running, not against a sequence started at the same moment.

        :param context: name of the context
        :param method: name of the method to call
        :param args: positional arguments for the method
        :param kwargs: keyword arguments for the method
        :return: the JSON-serialisable result of the method call
        :raises BridgeError: if the method is not allowed, a sequence is executing, or the call
                             fails
        """
        self._check_context_method_allowed(context, method)
        if not self.allow_context_during_execution:
            status = self.get_status()
            if status.get("is_executing"):
                raise BridgeError(
                    "Context method calls are not allowed while a sequence is executing "
                    f"('{status.get('sequence')}'). Sequences access the hardware they need "
                    "themselves while running. Wait for the sequence to complete or abort it."
                )

        params = ExecuteParams(
            scope=ExecuteScope.CONTEXT, context=context, method=method, args=list(args or []),
            kwargs=dict(kwargs or {})
        )
        result = self._context_slot.call(
            lambda c: c.request("execute", params, timeout=self.context_timeout_ms)
        )
        return self.to_jsonable(result)

    # ----------------------------------------------------------------------------------------
    # Result serialisation
    # ----------------------------------------------------------------------------------------

    def to_jsonable(self, value: Any) -> Any:
        """Convert a result value into JSON-serialisable data.

        Numpy arrays are converted to a dictionary with dtype, shape and data. Arrays with more
        than max_array_elements elements are summarised instead. Tuples become lists, numpy
        scalars become Python scalars and other unsupported objects become their repr.

        :param value: the value to convert
        :return: the JSON-serialisable equivalent of the value
        """
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if np is not None:
            if isinstance(value, np.ndarray):
                return self._array_to_jsonable(value)
            if isinstance(value, np.generic):
                return value.item()
        if isinstance(value, (list, tuple)):
            return [self.to_jsonable(v) for v in value]
        if isinstance(value, dict):
            return {str(k): self.to_jsonable(v) for k, v in value.items()}
        return repr(value)

    def _array_to_jsonable(self, array: "numpy.ndarray") -> Dict[str, Any]:
        """Convert a numpy array into a dictionary, summarising it if too large.

        :param array: the array to convert
        :return: dictionary with "type", "dtype" and "shape", plus either the "data", or, for
                 arrays larger than max_array_elements, a summary with "truncated", "message",
                 "head" and, for numeric arrays, "min", "max" and "mean"
        """
        info: Dict[str, Any] = {
            "type": "ndarray", "dtype": str(array.dtype), "shape": list(array.shape)
        }
        if array.size <= self.max_array_elements:
            info["data"] = array.tolist()
            return info

        info["truncated"] = True
        info["message"] = (
            f"Array has {array.size} elements, more than the limit of {self.max_array_elements}; "
            "a summary is returned instead of the data"
        )
        info["head"] = array.ravel()[:20].tolist()
        # Statistics are only added for arrays that support them, e.g. not arrays of strings
        with contextlib.suppress(TypeError, ValueError):
            info.update(
                min=array.min().item(), max=array.max().item(), mean=float(array.mean())
            )
        return info

    def close(self) -> None:
        """Close all RPC client connections."""
        execution = self._execution
        busy_slot = None
        if execution is not None and not execution.done.is_set():
            # The execution thread closes its own client once its request is cancelled
            self._abandon(execution)
            busy_slot = execution.slot
        for slot in (self._exec_slot, self._control_slot, self._context_slot):
            if slot is not busy_slot:
                slot.discard()
