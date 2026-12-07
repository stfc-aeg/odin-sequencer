"""Utility functions for the sequencer RPC server.

This module provides various utility functions.

Tim Nicholls, STFC Detector Systems Software Group.
"""

import logging
from functools import wraps
from threading import Thread

from ..exceptions import SequencerError
from .exceptions import RpcServerError
from .protocol import ErrorParams, RpcErrorCode, RpcErrorResponse, RpcResponse


def describe_exception(error: Exception) -> str:
    """Describe an exception as "<type>: <message>", for reporting to RPC clients.

    The sequence manager wraps exceptions raised by sequences in a SequencerError. In that case
    the original exception is described, so that its type (e.g. ValueError) is not lost.

    :param error: exception to describe
    :return: description of the exception
    """
    if isinstance(error, SequencerError):
        original = error.__cause__ or error.__context__
        if original is not None:
            error = original
    return f"{type(error).__name__}: {error}"


def dispatched_method(in_thread=False):
    """Decorate a method for use in the RPC server dispatch table.

    This decorator enables methods to be used in the RPC server dispatch table, allowing them to
    be run directly or in a separate thread as necessary.

    :param in_thread: run method in thread (default is False)
    """

    def _decorator(method):
        @wraps(method)
        def _impl(_self, client_id, request_id, *args, **kwargs):
            def _call_method():
                """Call the method and return an appropriate response."""
                try:
                    result = method(_self, *args, **kwargs)
                    return RpcResponse(id=request_id, result=result)
                except RpcServerError as e:
                    return RpcErrorResponse(
                        id=request_id,
                        error=ErrorParams(
                            code=e.code,
                            message=f"Error calling method {method.__name__}",
                            data=f"{e.message}: {e.data}",
                        ),
                    )
                except Exception as e:
                    # Any error, e.g. raised by a sequence, is returned to the client
                    logging.debug("Error calling method %s:", method.__name__, exc_info=True)
                    return RpcErrorResponse(
                        id=request_id,
                        error=ErrorParams(
                            code=RpcErrorCode.InternalError,
                            message=f"Error calling method {method.__name__}",
                            data=describe_exception(e),
                        ),
                    )

            def _target():
                """Execute function and send back response when run in thread."""
                response = _call_method()
                _self.send_result(client_id, response)

            # If the decorated method should run in a thread, create and start one. Otherwise call
            # the method directly.
            if in_thread:
                # Use a daemon thread so that a running sequence cannot prevent the sequencer from
                # shutting down; sequences are asked to abort when the sequencer is cleaned up
                t = Thread(target=_target, daemon=True)
                t.start()
                response = None
            else:
                response = _call_method()
            return response

        return _impl

    return _decorator
