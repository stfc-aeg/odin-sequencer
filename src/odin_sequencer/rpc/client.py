"""client.py - RPC client implementation for odin-sequencer.

This module provides the OdinSequencerClient class for interacting with the odin-sequencer RPC
server. It allows sending requests, receiving responses, and managing contexts for remote procedure
calls.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import random
import threading
import time
from typing import Any, Dict, List

import zmq

from .protocol import ExecuteParams, ExecuteScope, RpcErrorResponse, RpcRequest, RpcResponseAdapter


class OdinSequencerClientError(Exception):
    """Exception raised for errors encountered in the OdinSequencerClient.

    Used to signal errors returned from the RPC server or client-side failures. For errors
    returned by the server, the code, message and data of the error response are available as
    attributes; the data typically describes the underlying exception as "<type>: <message>".
    """

    def __init__(self, msg: str, code: int | None = None, message: str | None = None,
                 data: Any = None):
        """Initialise the exception.

        Args:
            msg: the full error message
            code: the RPC error code, if the error was returned by the server
            message: the RPC error message, if the error was returned by the server
            data: the RPC error data, if the error was returned by the server

        """
        super().__init__(msg)
        self.code = code
        self.message = message
        self.data = data


class OdinSequencerClientCancelled(OdinSequencerClientError):
    """Exception raised when waiting for a response is cancelled by the caller.

    After a request is cancelled, its response may still arrive later, so the client should be
    closed and replaced rather than reused.
    """

    def __init__(self, msg: str = "Request cancelled while waiting for a response"):
        """Initialise the exception."""
        super().__init__(msg)


class OdinSequencerClient:
    """Client for interacting with odin-sequencer via remote procedure calls (RPC).

    This class manages ZeroMQ connections to the sequencer server, sends requests,
    receives responses, and provides methods for sequence and context operations.
    """

    def __init__(
        self, seq_address: str, ctrl_port: int = 5555, log_port: int = 6666, emit_exceptions=True,
        print_func=print
    ):
        """Initialize the OdinSequencerClient.

        Args:
            seq_address: Address of the sequencer server.
            ctrl_port: Control port for RPC requests.
            log_port: Log port for receiving log messages.
            emit_exceptions: Whether to raise exceptions on RPC errors.

        """
        self.ctrl_endpoint = f"tcp://{seq_address}:{ctrl_port}"
        self.log_endpoint = f"tcp://{seq_address}:{log_port}"
        self._emit_exceptions = emit_exceptions
        self.print_func = print_func

        self.ctx = zmq.Context()

        self.ctrl_socket = self.ctx.socket(zmq.DEALER)
        identity = "{:04x}-{:04x}".format(random.randrange(0x10000), random.randrange(0x10000))
        self.ctrl_socket.setsockopt(zmq.IDENTITY, identity.encode("utf-8"))
        self.ctrl_socket.connect(self.ctrl_endpoint)

        self.log_socket = self.ctx.socket(zmq.SUB)
        self.log_socket.connect(self.log_endpoint)
        self.log_socket.subscribe("")

        self.poller = zmq.Poller()
        self.poller.register(self.ctrl_socket, zmq.POLLIN)
        self.poller.register(self.log_socket, zmq.POLLIN)

        self.request_id = 0
        self.response_adapter = RpcResponseAdapter()

        try:
            self.ping_sequencer(timeout=1000)
        except Exception:
            # Close the sockets and context now: otherwise the undelivered ping would block the
            # context from terminating when this partially-initialised client is garbage collected
            self.close()
            raise

    def close(self):
        """Close all sockets and terminate the ZeroMQ context.

        Sockets are closed with zero linger, discarding any undelivered messages. Otherwise, if the
        sequencer has stopped, a queued request would block terminating the context indefinitely.
        """
        self.ctrl_socket.close(linger=0)
        self.log_socket.close(linger=0)
        self.ctx.term()

    def _next_id(self) -> int:
        """Generate a new unique request ID for RPC calls.

        Returns:
            int: The next request ID.

        """
        self.request_id += 1
        return self.request_id

    def do_request(self, request: RpcRequest, timeout: int | None = None,
                   cancel: threading.Event | None = None) -> Any:
        """Send an RPC request and wait for the response.

        Args:
            request: The RpcRequest object to send.
            timeout: Optional timeout in milliseconds to wait for a response.
            cancel: Optional event which, when set, cancels waiting for the response.

        Returns:
            The result from the RPC response if available
        Raises:
            OdinSequencerClientError: If an error response is received and emit_exceptions is True

        """
        self.ctrl_socket.send(request.encode())

        response = self.await_response(timeout, cancel=cancel)

        if isinstance(response, RpcErrorResponse):
            error_msg = f"{response.error.message} : {response.error.data}"
            if self._emit_exceptions:
                raise OdinSequencerClientError(
                    error_msg, code=response.error.code, message=response.error.message,
                    data=response.error.data
                )
            else:
                self.print_func(error_msg)
                return None

        return response.result

    def await_response(self, timeout: int | None = None,
                       cancel: threading.Event | None = None) -> Any:
        """Wait for and return the next response from the RPC server.

        Polls both the control and log sockets, handling log messages and returning
        the decoded response from the control socket when available.

        Args:
            timeout: Optional timeout in milliseconds to wait for a response.
            cancel: Optional event which, when set, cancels waiting for the response.

        Returns:
            Any: The decoded response from the RPC server.

        Raises:
            OdinSequencerClientCancelled: If waiting for the response is cancelled
            TimeoutError: If no response is received within the timeout

        """
        response = None
        poll_timeout = 100
        # Measure elapsed time from a deadline rather than counting polls, since a poll returns
        # early whenever a message (e.g. a log message) arrives
        deadline = time.monotonic() + timeout / 1000 if timeout else None
        done = False

        while not done:
            if cancel is not None and cancel.is_set():
                raise OdinSequencerClientCancelled()
            if deadline is not None:
                poll_timeout = max(0, min(100, int((deadline - time.monotonic()) * 1000)))
            socks = dict(self.poller.poll(poll_timeout))
            if self.ctrl_socket in socks and socks[self.ctrl_socket] == zmq.POLLIN:
                reply = self.ctrl_socket.recv()
                response = self.response_adapter.decode(reply)
            if self.log_socket in socks and socks[self.log_socket] == zmq.POLLIN:
                msg = self.log_socket.recv_multipart()
                self.handle_log_message(msg)
            if response is not None:
                # Handle log messages already waiting, so that they are output before the response
                # is returned, but don't wait indefinitely if messages are arriving continuously
                self._drain_log_messages()
                done = True
            if not done and deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Timeout waiting for response from sequencer")
        return response

    def _drain_log_messages(self, max_messages: int = 1000):
        """Handle log messages that are already waiting, up to a maximum number.

        Args:
            max_messages: maximum number of messages to handle

        """
        for _ in range(max_messages):
            socks = dict(self.poller.poll(0))
            if socks.get(self.log_socket) != zmq.POLLIN:
                break
            self.handle_log_message(self.log_socket.recv_multipart())

    def handle_log_message(self, msg: List[bytes]):
        """Handle a log message received from the sequencer server.

        Args:
            msg: List of bytes representing the log message.

        """
        self.print_func(" ".join((x.decode("utf-8") for x in msg)))

    def ping_sequencer(self, timeout: int | None = None) -> bool:
        """Ping the sequencer server to check connectivity.

        Returns:
            bool: True if the server responds, False otherwise.

        """
        req = RpcRequest(method="ping", id=self._next_id())
        try:
            ping_response = self.do_request(req, timeout=timeout)
            if ping_response is True:
                self.print_func(f"Connected to odin-sequencer at {self.ctrl_endpoint}")
            return True
        except TimeoutError as error:
            error_msg = (
                f"Timeout waiting for initial response from sequencer at {self.ctrl_endpoint}"
            )
            raise OdinSequencerClientError(error_msg) from error

    def request(self, method: str, params: Any = None, timeout: int | None = None,
                cancel: threading.Event | None = None) -> Any:
        """Send an RPC request for the specified method and return the result.

        This is a lower-level alternative to the convenience methods of this class, allowing a
        timeout to be specified for any request. Note that if a request times out, a late response
        may still arrive and be returned as the response to a subsequent request, so the client
        should be closed and replaced after a timeout.

        Args:
            method: The RPC method name.
            params: Optional parameters for the method (ExecuteParams, list or dict).
            timeout: Optional timeout in milliseconds to wait for a response.
            cancel: Optional event which, when set from another thread, cancels waiting for the
                response. It is checked at least every 100 ms.

        Returns:
            The result from the RPC response.

        Raises:
            OdinSequencerClientError: If an error response is received and emit_exceptions is True
            OdinSequencerClientCancelled: If waiting for the response is cancelled
            TimeoutError: If no response is received within the timeout

        """
        req = RpcRequest(method=method, params=params if params is not None else [],
                         id=self._next_id())
        return self.do_request(req, timeout=timeout, cancel=cancel)

    def execute(self, method: str, *args, **kwargs):
        """Execute a sequence in the sequencer.

        Args:
            method: The method name to execute.
            *args: Positional arguments for the method.
            **kwargs: Keyword arguments for the method.

        Returns:
            The result of the executed method.

        """
        result = None

        req = RpcRequest(
            method="execute",
            params=ExecuteParams(
                scope=ExecuteScope.SEQUENCE, method=method, args=list(args), kwargs=kwargs
            ),
            id=self._next_id(),
        )
        try:
            result = self.do_request(req)
        except KeyboardInterrupt:
            self.print_func("Keyboard interrupt received, aborting execution")
            self.abort()
        return result

    def get_contexts(self) -> Dict[str, Any]:
        """Retrieve information about the available contexts from the sequencer.

        Returns:
            Dictionary keyed by context name, containing the type and docstring of each context
            object and the signature, docstring and parameters of each of its public methods.

        """
        req = RpcRequest(method="get_contexts", id=self._next_id())
        return self.do_request(req)

    def get_sequences(self) -> Dict[str, Any]:
        """Retrieve information about the sequences loaded into the sequencer.

        Returns:
            Dictionary keyed by module name, containing the docstring and parameter information
            (kind, type, default and whether required) for each sequence provided by that module.

        """
        req = RpcRequest(method="get_sequences", id=self._next_id())
        return self.do_request(req)

    def get_status(self) -> Dict[str, Any]:
        """Retrieve the current execution status of the sequencer.

        Returns:
            Dictionary containing the execution state ("is_executing"), the name of the running
            sequence ("sequence", or None) and its progress ("progress": {"current", "total"},
            both -1 if the sequence has not reported any progress).

        """
        req = RpcRequest(method="get_status", id=self._next_id())
        return self.do_request(req)

    def get_context(self, name: str) -> "Context":
        """Get a Context object for the specified context name.

        Args:
            name: The name of the context.

        Returns:
            Context: The context object for remote method calls.

        """
        return Context(self, name)

    def abort(self):
        """Abort the currently running sequence on the sequencer.

        Returns:
            Result of the abort operation.

        """
        abort_request = RpcRequest(method="abort", id=self._next_id())
        result = self.do_request(abort_request)
        # Flush response to abort command
        self.await_response()
        return result

    def reload(self):
        """Reload the sequences on the sequencer.

        Returns:
            Result of the reload operation.

        """
        reload_request = RpcRequest(method="reload", id=self._next_id())
        result = self.do_request(reload_request)
        self.print_func(f"Reload {'succeeded' if result else 'failed'}")

    def auto_reload(self, enable: bool):
        """Control the auto-reload mode of the sequencer.

        Args:
            enable: If true, enable auto reload mode.

        """
        auto_reload_request = RpcRequest(
            method="auto_reload",
            params={
                "enable": enable
            },
            id=self._next_id()
        )
        result = self.do_request(auto_reload_request)
        self.print_func(
            f"{'Enabling' if enable else 'Disabling'} "
            f"auto reload {'succeeded' if result else 'failed'}"
        )

    def emit_exceptions(self, emit_exceptions: bool):
        """Set whether to raise exceptions on RPC errors.

        Args:
            emit_exceptions: If True, exceptions are raised on RPC errors; otherwise,
                             errors are printed.

        """
        self._emit_exceptions = bool(emit_exceptions)

    def __getattr__(self, name: str):
        """Dynamically handle method calls on the client.

        Args:
            name: The method name to call.

        Returns:
            Callable that executes the method via RPC.

        """

        def wrapper(*args, **kwargs):
            return self.execute(name, *args, **kwargs)

        return wrapper


class Context:
    """Represents a remote context in the odin-sequencer server.

    Allows dynamic method calls on the context using attribute access.
    """

    def __init__(self, sequencer: OdinSequencerClient, name: str):
        """Initialize the Context object.

        Args:
            sequencer: The OdinSequencerClient instance.
            name: The name of the context.

        Raises:
            ValueError: If the context name is not found in the sequencer.

        """
        self.sequencer = sequencer
        self.name = name

        if self.name not in self.sequencer.get_contexts():
            raise ValueError(f"Context '{self.name}' not found in sequencer.")

    def execute(self, method: str, *args, **kwargs):
        """Execute a method on this context via RPC.

        Args:
            method: The method name to execute.
            *args: Positional arguments for the method.
            **kwargs: Keyword arguments for the method.

        Returns:
            The result of the executed method.

        """
        req = RpcRequest(
            method="execute",
            params=ExecuteParams(
                scope=ExecuteScope.CONTEXT,
                context=self.name,
                method=method,
                args=list(args),
                kwargs=kwargs,
            ),
            id=self.sequencer._next_id(),
        )
        return self.sequencer.do_request(req)

    def __getattr__(self, name: str):
        """Dynamically handle method calls on the context.

        Args:
            name: The method name to call.

        Returns:
            Callable that executes the method via RPC.

        """

        def wrapper(*args, **kwargs):
            return self.execute(name, *args, **kwargs)

        return wrapper
