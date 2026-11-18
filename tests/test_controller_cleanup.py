"""Tests for SequencerController cleanup when the sequencer is shut down."""

import logging
import socket
import textwrap
import threading
import time

import pytest

from odin_sequencer.controller import SequencerController

SEQUENCES = """\
import time

provides = ["abortable", "stubborn"]


def abortable():
    \"\"\"Loop until aborted.\"\"\"
    for _ in range(1000):
        if abort_sequence():
            return "aborted"
        time.sleep(0.01)
    return "completed"


def stubborn(duration=1.0):
    \"\"\"Sleep without checking for an abort request.\"\"\"
    time.sleep(duration)
    return "completed"
"""


def free_port():
    """Return a free TCP port on localhost."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def make_controller(tmp_path):
    """Return a factory creating controllers with test sequences, cleaned up afterwards."""
    path = tmp_path / "cleanup_sequences.py"
    path.write_text(textwrap.dedent(SEQUENCES))
    controllers = []

    def _make_controller(**options):
        controller = SequencerController({"sequence_location": str(path), **options})
        controllers.append(controller)
        return controller

    yield _make_controller

    for controller in controllers:
        if controller.rpc_server is not None:
            controller.rpc_server.close()


def start(controller, name, **kwargs):
    """Start executing a sequence in a background thread and wait until it is executing."""
    thread = threading.Thread(
        target=controller.manager.execute, args=(name,), kwargs=kwargs, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not controller.manager.is_executing:
        assert time.monotonic() < deadline, "Sequence did not start"
        time.sleep(0.01)
    return thread


def test_cleanup_when_idle(make_controller):
    """Test that cleanup returns immediately when no sequence is executing."""
    controller = make_controller()
    start_time = time.monotonic()
    controller.cleanup()
    assert time.monotonic() - start_time < 0.5


def test_cleanup_aborts_executing_sequence(make_controller, caplog):
    """Test that cleanup aborts an executing sequence that checks for abort requests."""
    controller = make_controller()
    thread = start(controller, "abortable")

    with caplog.at_level(logging.INFO):
        start_time = time.monotonic()
        controller.cleanup(abort_timeout=5)
        elapsed = time.monotonic() - start_time

    thread.join(1)
    assert not controller.manager.is_executing
    assert elapsed < 1
    assert controller.manager.abort_sequence is False
    assert "Executing sequence aborted" in caplog.text


def test_cleanup_gives_up_on_sequence_ignoring_abort(make_controller, caplog):
    """Test that cleanup waits only up to the timeout for a sequence that ignores aborts."""
    controller = make_controller()
    thread = start(controller, "stubborn", duration=2.0)

    with caplog.at_level(logging.WARNING):
        start_time = time.monotonic()
        controller.cleanup(abort_timeout=0.2)
        elapsed = time.monotonic() - start_time

    assert 0.2 <= elapsed < 1
    assert controller.manager.is_executing
    assert "did not stop within 0.2 seconds" in caplog.text
    thread.join(3)


def test_cleanup_closes_rpc_server(make_controller):
    """Test that cleanup closes the RPC server, and that closing it again has no effect."""
    pytest.importorskip("zmq")
    controller = make_controller(
        enable_rpc=True, rpc_ctrl_port=free_port(), rpc_log_port=free_port()
    )
    rpc_server = controller.rpc_server
    assert rpc_server is not None

    controller.cleanup()
    assert rpc_server.ctrl_channel.closed
    assert rpc_server.log_channel.closed

    # Logging and closing again after the server is closed are harmless
    rpc_server.logger("message after close", None)
    rpc_server.close()
