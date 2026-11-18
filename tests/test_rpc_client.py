"""Tests for the odin-sequencer RPC client, using stub sockets rather than a real server."""

import time

import pytest

zmq = pytest.importorskip("zmq")

from odin_sequencer.rpc.client import OdinSequencerClient  # noqa: E402
from odin_sequencer.rpc.protocol import RpcResponse, RpcResponseAdapter  # noqa: E402


class StubSocket:
    """A stub socket returning queued messages."""

    def __init__(self, messages=None):
        """Initialise the socket with a list of queued messages."""
        self.messages = list(messages or [])

    def recv(self):
        """Return the next queued single-part message."""
        return self.messages.pop(0)

    def recv_multipart(self):
        """Return the next queued multipart message."""
        return [self.messages.pop(0)]


class StubPoller:
    """A stub poller that immediately reports log messages ready, as during heavy logging.

    If a response is configured, the control socket becomes ready after a number of polls.
    """

    def __init__(self, client, response_after=None):
        """Initialise the poller for a client, with an optional poll count for the response."""
        self.client = client
        self.response_after = response_after
        self.polls = 0

    def poll(self, timeout):
        """Return ready sockets immediately, without waiting for the timeout."""
        self.polls += 1
        socks = [(self.client.log_socket, zmq.POLLIN)]
        if self.response_after is not None and self.polls == self.response_after:
            socks.append((self.client.ctrl_socket, zmq.POLLIN))
        return socks


def make_client(response_after=None, response=None):
    """Create a client with stub sockets, without connecting to a server."""
    client = OdinSequencerClient.__new__(OdinSequencerClient)
    client.print_func = lambda *args: None
    client.response_adapter = RpcResponseAdapter()
    client.log_socket = StubSocket([b"log message"] * 100000)
    client.ctrl_socket = StubSocket([response.encode()] if response else [])
    client.poller = StubPoller(client, response_after)
    return client


def test_await_response_timeout_not_shortened_by_log_messages():
    """Test that log messages arriving quickly do not make a request time out early."""
    client = make_client()
    timeout_ms = 300

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        client.await_response(timeout=timeout_ms)
    elapsed = time.monotonic() - start

    assert elapsed >= 0.9 * timeout_ms / 1000


def test_await_response_after_many_log_messages():
    """Test that a response arriving after many log messages is returned."""
    response = RpcResponse(id=1, result=42)
    client = make_client(response_after=500, response=response)

    result = client.await_response(timeout=5000)
    assert isinstance(result, RpcResponse)
    assert result.result == 42


def test_close_does_not_hang_with_unsent_request():
    """Test that closing a client returns promptly when a request could not be delivered.

    This happens if the sequencer has stopped: the request stays queued on the control socket,
    which would block terminating the ZeroMQ context indefinitely with the default linger.
    """
    import threading

    client = OdinSequencerClient.__new__(OdinSequencerClient)
    client.ctx = zmq.Context()
    client.ctrl_socket = client.ctx.socket(zmq.DEALER)
    client.ctrl_socket.connect("tcp://127.0.0.1:1")  # nothing listening
    client.log_socket = client.ctx.socket(zmq.SUB)
    client.ctrl_socket.send(b"undeliverable request")

    closer = threading.Thread(target=client.close, daemon=True)
    closer.start()
    closer.join(timeout=5)
    assert not closer.is_alive(), "close() hung with an unsent request queued"


def test_failed_connection_does_not_hang():
    """Test that a client failing to connect cleans up without hanging.

    Without cleanup, the undelivered initial ping blocks terminating the ZeroMQ context when the
    partially-initialised client is garbage collected.
    """
    import gc
    import threading

    from odin_sequencer.rpc.client import OdinSequencerClientError

    def connect_and_collect():
        with pytest.raises(OdinSequencerClientError):
            OdinSequencerClient("127.0.0.1", ctrl_port=1, log_port=2, print_func=lambda *a: None)
        gc.collect()

    worker = threading.Thread(target=connect_and_collect, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "failed connection hung while cleaning up"


def test_await_response_cancelled():
    """Test that setting the cancel event stops waiting for a response promptly."""
    import threading

    from odin_sequencer.rpc.client import OdinSequencerClientCancelled

    client = make_client()
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()

    start = time.monotonic()
    with pytest.raises(OdinSequencerClientCancelled):
        client.await_response(cancel=cancel)
    assert time.monotonic() - start < 2.0
