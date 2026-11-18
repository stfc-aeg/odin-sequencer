"""Tests for the RPC server utilities, in particular error responses from dispatched methods."""

import sys

import pytest

pytest.importorskip("zmq")

from odin_sequencer.exceptions import SequencerError  # noqa: E402
from odin_sequencer.rpc.exceptions import RpcServerError  # noqa: E402
from odin_sequencer.rpc.protocol import RpcErrorCode, RpcErrorResponse  # noqa: E402
from odin_sequencer.rpc.util import describe_exception, dispatched_method  # noqa: E402

CLIENT_ID = b"1234-5678"


def manager_style_wrap(error):
    """Raise error wrapped in a SequencerError, in the same way as SequenceManager.execute."""
    try:
        raise error
    except SequencerError:
        raise
    except:  # noqa: E722 - replicates the manager
        raise SequencerError(sys.exc_info()[1])


class Dispatcher:
    """A minimal object with dispatched methods raising various exceptions."""

    @dispatched_method()
    def execute(self, error):
        """Raise the specified exception, wrapped as the sequence manager does."""
        manager_style_wrap(error)

    @dispatched_method()
    def abort(self):
        """Raise an RPC server error."""
        raise RpcServerError(code=RpcErrorCode.AbortError, message="Abort error",
                             data="no sequence is executing")


def call(method, *args):
    """Call a dispatched method as the RPC server does, returning the response."""
    return method(Dispatcher(), CLIENT_ID, 1, *args)


@pytest.mark.parametrize("error, expected", [
    (ValueError("The answer"), "ValueError: The answer"),
    (KeyError("missing"), "KeyError: 'missing'"),
    (SequencerError("Missing command sequence: nope"),
     "SequencerError: Missing command sequence: nope"),
])
def test_dispatched_method_error_describes_exception(error, expected):
    """Test that errors report the original exception type and message, without the client id."""
    response = call(Dispatcher.execute, error)

    assert isinstance(response, RpcErrorResponse)
    assert response.error.code == RpcErrorCode.InternalError
    assert response.error.message == "Error calling method execute"
    assert response.error.data == expected
    assert CLIENT_ID.decode() not in response.error.message


def test_dispatched_method_rpc_server_error():
    """Test that RPC server errors keep their code and report their message and data."""
    response = call(Dispatcher.abort)

    assert response.error.code == RpcErrorCode.AbortError
    assert response.error.message == "Error calling method abort"
    assert response.error.data == "Abort error: no sequence is executing"


def test_describe_exception_with_explicit_cause():
    """Test that a SequencerError raised from another exception describes the cause."""
    try:
        try:
            raise TypeError("bad type")
        except TypeError as cause:
            raise SequencerError("wrapped") from cause
    except SequencerError as error:
        assert describe_exception(error) == "TypeError: bad type"
