"""server.py - RPC server implementation for odin-sequencer.

This module implements an RPC server for odin-sequencer. Ths server provides ZeroMQ communication
channels for clients to make RPC call using JSON-RPC, handles incoming RPC requests, dipatching
them to appropriate handlers for interaction with the sequencer. This incldues execution of loaded
sequences and method calls to contexts.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import logging
import threading
import time

import zmq
from zmq.error import ZMQError
from zmq.eventloop.zmqstream import ZMQStream

from ..exceptions import SequencerError
from .exceptions import RpcServerError
from .protocol import (
    ErrorParams,
    ExecuteParams,
    ExecuteScope,
    RpcErrorCode,
    RpcErrorResponse,
    RpcRequest,
    ValidationError,
)
from .util import describe_exception, dispatched_method


class RpcServer:
    """RPC server for odin-sequencer.

    Handles incoming RPC requests, dispatches them to registered handlers,
    manages ZeroMQ communication channels, and provides logging and error handling.
    """

    def __init__(self, sequencer, manager, options={}):
        """Initialize the RPC server with sequencer, manager, and options.

        Args:
            sequencer: The sequencer instance.
            manager: The manager instance.
            options: Optional dictionary of configuration parameters.

        """
        self.sequencer = sequencer
        self.manager = manager

        # Guards sends from sequence threads against the sockets being closed at shutdown
        self._send_lock = threading.Lock()
        self._closed = False

        rpc_addr = options.get("rpc_addr", "127.0.0.1")
        ctrl_port = options.get("rpc_ctrl_port", 5555)
        log_port = options.get("rpc_log_port", 6666)
        self.ctrl_endpoint = f"tcp://{rpc_addr}:{ctrl_port}"
        self.log_endpoint = f"tcp://{rpc_addr}:{log_port}"

        try:
            self.ctx = zmq.Context()

            self.ctrl_channel = self.ctx.socket(zmq.ROUTER)
            self.ctrl_channel.bind(self.ctrl_endpoint)
            self.ctrl_stream = ZMQStream(self.ctrl_channel)
            self.ctrl_stream.on_recv(self.handle_receive)
            logging.debug(
                "Sequencer RPC server control endpoint initialised on %s", self.ctrl_endpoint
            )

            self.log_channel = self.ctx.socket(zmq.PUB)
            self.log_channel.bind(self.log_endpoint)
            logging.debug("Sequencer RPC server log endpoint initialised on %s", self.log_endpoint)

            self.result_endpoint = "inproc://result"
            self.result_rx_channel = self.ctx.socket(zmq.PULL)
            self.result_rx_channel.bind(self.result_endpoint)
            self.result_rx_stream = ZMQStream(self.result_rx_channel)
            self.result_rx_stream.on_recv(self.handle_result)

            self.result_tx_channel = self.ctx.socket(zmq.PUSH)
            self.result_tx_channel.connect(self.result_endpoint)

        except ZMQError as error:
            logging.error("Error initializing RPC server: %s", error)

        self.dispatcher = {
            "ping": self.ping,
            "get_contexts": self.get_contexts,
            "get_sequences": self.get_sequences,
            "get_status": self.get_status,
            "execute": self.execute,
            "abort": self.abort,
            "reload": self.reload,
            "auto_reload": self.auto_reload,
        }

        self.manager.register_logger(self.logger)

    def handle_receive(self, msg):
        """Handle incoming messages from the control channel.

        Args:
            msg: The received message as a list of bytes.

        """
        client_id = msg[0]
        response = None

        try:
            request = RpcRequest.decode(msg[1])
            response = self.dispatch_request(client_id, request)

        except ValidationError as error:
            response = RpcErrorResponse(
                id=None,
                error=ErrorParams(
                    code=RpcErrorCode.InvalidRequest, message="Invalid request", data=str(error)
                ),
            )

        if response:
            if isinstance(response, RpcErrorResponse):
                self._log_error(client_id, response)

            self.ctrl_channel.send_multipart([client_id, response.encode()])

    def dispatch_request(self, client_id: bytes, request: RpcRequest):
        """Dispatch an RPC request to the appropriate handler.

        Args:
            client_id: The client identifier.
            request: The decoded RpcRequest object.

        Returns:
            The response object to be sent back to the client.

        """
        response = None

        if request.method in self.dispatcher:
            try:
                if isinstance(request.params, dict):
                    response = self.dispatcher[request.method](
                        client_id, request.id, **request.params
                    )
                elif isinstance(request.params, list):
                    response = self.dispatcher[request.method](
                        client_id, request.id, *request.params
                    )
                else:
                    response = self.dispatcher[request.method](
                        client_id, request.id, request.params
                    )
            except RpcServerError as e:
                response = RpcErrorResponse(
                    id=request.id,
                    error=ErrorParams(code=e.code, message=e.message, data=e.data)
                )
            except Exception as e:
                # Report any other error to the client, rather than letting it stop the server
                logging.debug("Error dispatching %s request:", request.method, exc_info=True)
                response = RpcErrorResponse(
                    id=request.id,
                    error=ErrorParams(
                        code=RpcErrorCode.InternalError, message="Internal error",
                        data=describe_exception(e),
                    ),
                )
        else:
            # Method not found
            response = RpcErrorResponse(
                id=request.id,
                error=ErrorParams(
                    code=RpcErrorCode.MethodNotFound,
                    message="Method not found",
                    data=request.method,
                ),
            )

        return response

    def send_result(self, client_id, response):
        """Send the result of an RPC call to the client.

        Args:
            client_id: The client identifier.
            response: The response object to send.

        """
        if isinstance(response, RpcErrorResponse):
            self._log_error(client_id, response)

        with self._send_lock:
            if self._closed:
                logging.debug("RPC server closed, discarding result for client %s", client_id)
                return
            self.result_tx_channel.send_multipart([client_id, response.encode()])

    @staticmethod
    def _log_error(client_id: bytes, response: RpcErrorResponse):
        """Log an error response, including the identity of the client it is sent to."""
        logging.error(
            "%s for client id %s : %s", response.error.message,
            client_id.decode("utf-8", errors="replace"), response.error.data
        )

    def handle_result(self, msg):
        """Handle result messages and forward them to the control channel.

        Args:
            msg: The result message as a list of bytes.

        """
        self.ctrl_channel.send_multipart(msg)

    def logger(self, message, level):
        """Log messages to the log channel.

        Args:
            *args: Message components.
            **kwargs: Additional keyword arguments.

        """
        if level:
            message = f"{level.upper()}: {message}"
        with self._send_lock:
            if not self._closed:
                self.log_channel.send_string(message)

    def close(self):
        """Close the RPC server, closing its sockets and terminating its ZeroMQ context.

        This is called when the sequencer is shut down. Results and log messages sent by sequences
        still running after this are discarded. Calling this more than once has no effect.
        """
        with self._send_lock:
            if self._closed:
                return
            self._closed = True

        for stream in (getattr(self, "ctrl_stream", None), getattr(self, "result_rx_stream", None)):
            if stream is not None:
                stream.close(linger=0)
        for channel in ("log_channel", "result_tx_channel"):
            socket = getattr(self, channel, None)
            if socket is not None:
                socket.close(linger=0)
        if getattr(self, "ctx", None) is not None:
            self.ctx.term()
        logging.debug("Sequencer RPC server closed")

    @dispatched_method()
    def ping(self):
        """Ping the RPC server to check connectivity.

        Returns:
            True if the server is reachable.

        """
        logging.debug("Ping received")
        return True

    @dispatched_method()
    def get_contexts(self):
        """Get information about available contexts from the sequencer.

        Returns:
            A dictionary keyed by context name, containing the type and docstring of each context
            object and the signature, docstring and parameters of each of its public methods.

        """
        contexts = self.manager.get_context_info()
        logging.debug("Getting contexts: %s", list(contexts.keys()))
        return contexts

    @dispatched_method()
    def get_sequences(self):
        """Get information about the sequences loaded into the sequencer.

        Returns:
            A dictionary keyed by module name, containing the docstring and parameter information
            (kind, type, default and whether required) for each sequence provided by that module.

        """
        sequences = self.manager.get_sequence_info()
        logging.debug("Getting sequences: %s", {k: list(v) for k, v in sequences.items()})
        return sequences

    @dispatched_method()
    def get_status(self):
        """Get the current execution status of the sequencer.

        Returns:
            A dictionary containing the execution state, the name of the running sequence (or
            None), the current and total steps of its progress (both -1 if the sequence
            has not reported any progress) and the sequences version, which changes whenever
            the loaded sequences may have changed, so that clients can cache sequence information.

        """
        return self.manager.get_status()

    @dispatched_method(in_thread=True)
    def execute(self, **params):
        """Execute a method in the specified scope.

        Args:
            **params: Parameters for execution.

        Returns:
            The result of the executed method.

        Raises:
            RpcServerError: If the scope is invalid.

        """
        msg = ExecuteParams(**params)

        match msg.scope:
            case ExecuteScope.SEQUENCE:
                # Execute in sequence scope
                logging.debug(
                    "Executing sequence %s with args %s and kwargs %s",
                    msg.method, msg.args, msg.kwargs
                )
                result = self.manager.execute(msg.method, *msg.args, **msg.kwargs)
                logging.debug("Execution of sequence %s completed", msg.method)
            case ExecuteScope.CONTEXT:
                # Execute in context scope
                logging.debug(
                    "Calling context method %s.%s with args %s and kwargs %s",
                    msg.context, msg.method, msg.args, msg.kwargs
                )
                ctx = self.manager._get_context(msg.context)
                result = getattr(ctx, msg.method)(*msg.args, **msg.kwargs)
                logging.debug("Call of context method %s.%s completed", msg.context, msg.method)
            case _:
                raise RpcServerError(
                    code=RpcErrorCode.InvalidScope, message="Invalid scope", data=msg.scope
                )

        return result

    @dispatched_method(in_thread=True)
    def abort(self):
        """Abort the currently running sequence.

        Returns:
            True if the sequence was aborted.

        Raises:
            RpcServerError: If no sequence is executing.

        """
        if not self.manager.is_executing:
            raise RpcServerError(
                code=RpcErrorCode.AbortError, message="Abort error", data="no sequence is executing"
            )

        self.manager.abort_sequence = True

        while self.manager.is_executing:
            time.sleep(0.1)

        logging.debug("Execution of running sequence aborted")
        self.manager.abort_sequence = False

        return True

    @dispatched_method()
    def reload(self):
        """Reload the sequences in the sequencer.

        Returns:
            True if reload was successful.

        """
        logging.debug("Reload sequences")
        self.sequencer.set_reload(True)

        return not self.sequencer.module_reload_failed

    @dispatched_method()
    def auto_reload(self, **params):
        """Control the auto-reload mode of the sequencer.

        Args:
            **params: Parameter block, expect "enable" boolean parameter

        Returns:
            True if command succeeded.

        Raises:
            RpcServerError: If no enable parameter or there was an error from the sequencer.

        """
        try:
            enable = params["enable"]
            if enable == self.manager.auto_reload:
                logging.debug(
                    "Auto reloading is already %s",
                    "enabled" if self.manager.auto_reload else "disabled"
                )
            else:
                logging.debug("Setting auto reload to %s", "enabled" if enable else "disabled")
                self.manager.set_auto_reload(enable)
        except KeyError:
            raise RpcServerError(
                code=RpcErrorCode.AutoreloadError, message="Auto reload error",
                data="no enable parameter specified"
            )
        except SequencerError as seq_error:
            raise RpcServerError(
                code=RpcErrorCode.AutoreloadError, message="Auto reload error", data=str(seq_error)
            )

        return True

