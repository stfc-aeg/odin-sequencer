"""Fake sequencer and RPC client for testing the MCP bridge and server without ZeroMQ.

FakeSequencer holds shared server-side state: sequences, contexts, execution status and abort
handling. FakeClient mimics the OdinSequencerClient request interface, delivering log messages
emitted by sequences to every connected client, as the real RPC log channel does.
"""

import collections
import threading
import time

from odin_sequencer.rpc.client import OdinSequencerClientCancelled, OdinSequencerClientError
from odin_sequencer.rpc.protocol import ExecuteScope, RpcErrorCode
from odin_sequencer.rpc.util import describe_exception


def server_error(method, error):
    """Return a client error in the form raised for an error response from the RPC server."""
    message, data = f"Error calling method {method}", describe_exception(error)
    return OdinSequencerClientError(
        f"{message} : {data}", code=RpcErrorCode.InternalError, message=message, data=data
    )


class FakeSequencer:
    """Shared fake sequencer state."""

    def __init__(self):
        """Initialise empty fake sequencer state."""
        self.sequences = {}  # name -> (function, info dict)
        self.contexts = {}  # name -> (object, info dict)
        self.clients = []
        self.client_count = 0
        self.connect_error = None
        self.request_error = None  # exception raised by the next request, if set
        self.execute_error = None  # exception raised by the next execute request, if set
        self.unreachable = False  # if set, new requests time out, as if the sequencer stopped
        self.is_executing = False
        self.current = None
        self.progress = {"current": -1, "total": -1}
        self.abort_flag = False
        self.external_execution = False
        self.sequences_version = 0
        self.report_version = True  # if cleared, get_status omits sequences_version
        self.request_counts = collections.Counter()  # requests received, by method
        self.lock = threading.Lock()

    def add_sequence(self, name, func, params=None, doc="", module="test_module"):
        """Add a sequence. func is called as func(seq, **kwargs), where seq is this object."""
        self.sequences[name] = (func, module, {"doc": doc, "params": params or {}})
        self.sequences_version += 1

    def add_context(self, name, obj, info):
        """Add a context object with its context info."""
        self.contexts[name] = (obj, info)

    def log(self, message):
        """Send a log message to all connected clients."""
        for client in list(self.clients):
            client.print_func(message)

    def set_progress(self, current, total):
        """Set the progress of the executing sequence."""
        self.progress = {"current": current, "total": total}

    def get_sequences(self):
        """Return sequence info grouped by module, as get_sequences does."""
        info = {}
        for name, (_, module, seq_info) in self.sequences.items():
            info.setdefault(module, {})[name] = seq_info
        return info

    def get_status(self):
        """Return the execution status, as get_status does."""
        executing = self.is_executing or self.external_execution
        status = {
            "is_executing": executing,
            "sequence": self.current if self.is_executing else (
                "external_seq" if self.external_execution else None
            ),
            "progress": dict(self.progress),
        }
        if self.report_version:
            status["sequences_version"] = self.sequences_version
        return status

    def execute_sequence(self, name, kwargs):
        """Execute a sequence, tracking execution state and mapping errors to client errors."""
        if name not in self.sequences:
            raise OdinSequencerClientError(f"Missing command sequence: {name}")
        func = self.sequences[name][0]
        self.is_executing, self.current = True, name
        self.progress = {"current": -1, "total": -1}
        try:
            return func(self, **kwargs)
        except Exception as error:
            raise server_error("execute", error) from error
        finally:
            self.is_executing, self.current = False, None

    def abort(self, timeout_ms):
        """Request an abort and wait for the executing sequence to stop."""
        if not self.is_executing:
            raise OdinSequencerClientError("Abort error : no sequence is executing")
        self.abort_flag = True
        deadline = time.monotonic() + (timeout_ms or 10000) / 1000
        while self.is_executing:
            if time.monotonic() > deadline:
                raise TimeoutError("Timeout waiting for response from sequencer")
            time.sleep(0.01)
        self.abort_flag = False
        return True


class FakeClient:
    """Fake OdinSequencerClient implementing the request interface used by the bridge."""

    def __init__(self, sequencer, address, ctrl_port=5555, log_port=6666, emit_exceptions=True,
                 print_func=print):
        """Connect to the fake sequencer, failing if a connection error is configured."""
        if sequencer.connect_error:
            raise OdinSequencerClientError(sequencer.connect_error)
        self.sequencer = sequencer
        self.print_func = print_func
        self.closed = False
        sequencer.client_count += 1
        sequencer.clients.append(self)

    def close(self):
        """Disconnect from the fake sequencer."""
        self.closed = True
        if self in self.sequencer.clients:
            self.sequencer.clients.remove(self)

    def request(self, method, params=None, timeout=None, cancel=None):
        """Handle an RPC request using the fake sequencer state."""
        seq = self.sequencer
        seq.request_counts[method] += 1
        if seq.unreachable:
            raise TimeoutError("Timeout waiting for response from sequencer")
        if seq.request_error is not None:
            error, seq.request_error = seq.request_error, None
            raise error
        if method == "get_sequences":
            return seq.get_sequences()
        if method == "get_contexts":
            return {name: info for name, (_, info) in seq.contexts.items()}
        if method == "get_status":
            return seq.get_status()
        if method == "reload":
            seq.sequences_version += 1
            return True
        if method == "abort":
            return seq.abort(timeout)
        if method == "execute":
            if cancel is None:
                return self._execute(params)
            return self._cancellable_execute(params, cancel)
        raise OdinSequencerClientError(f"Method not found : {method}")

    def _cancellable_execute(self, params, cancel):
        """Handle an execute request in a separate thread, returning early if cancelled.

        As with the real client, the request continues on the sequencer after cancellation.
        """
        outcome = {}

        def run():
            try:
                outcome["result"] = self._execute(params)
            except BaseException as error:
                outcome["error"] = error

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        while worker.is_alive():
            if cancel.is_set():
                raise OdinSequencerClientCancelled()
            worker.join(0.01)
        if "error" in outcome:
            raise outcome["error"]
        return outcome["result"]

    def _execute(self, params):
        """Handle an execute request for a sequence or context method."""
        seq = self.sequencer
        if seq.execute_error is not None:
            error, seq.execute_error = seq.execute_error, None
            raise error
        if params.scope == ExecuteScope.SEQUENCE:
            return seq.execute_sequence(params.method, params.kwargs)
        obj = seq.contexts[params.context][0]
        try:
            return getattr(obj, params.method)(*params.args, **params.kwargs)
        except Exception as error:
            raise server_error("execute", error) from error


def make_factory(sequencer):
    """Return a client factory, compatible with OdinSequencerClient, for the fake sequencer."""

    def factory(address, **kwargs):
        return FakeClient(sequencer, address, **kwargs)

    return factory
