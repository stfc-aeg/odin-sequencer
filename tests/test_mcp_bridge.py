"""Tests for the SequencerBridge used by the odin-sequencer MCP server."""

import threading
import time

import pytest

from odin_sequencer.mcp.server.bridge import BridgeError, BridgeTimeoutError, SequencerBridge

from .fake_sequencer import FakeSequencer, make_factory

np = pytest.importorskip("numpy")

INT_PARAM = {"kind": "positional_or_keyword", "required": False, "type": "int", "default": 0}


def add(seq, a=0, b=0):
    """Add two numbers, logging the operation."""
    seq.log(f"Adding {a} and {b}")
    return a + b


def fail(seq):
    """Log a message then raise an exception."""
    seq.log("About to fail")
    raise ValueError("deliberate failure")


def wait_until(predicate, timeout=5.0):
    """Wait until predicate returns True, failing the test on timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail("Timed out waiting for condition")
        time.sleep(0.01)


@pytest.fixture
def sequencer():
    """Return a fake sequencer with some sequences and a context."""
    seq = FakeSequencer()
    seq.add_sequence("add", add, {"a": INT_PARAM, "b": INT_PARAM}, doc="Add two numbers.")
    seq.add_sequence("fail", fail)

    class Device:
        def read_reg(self):
            return 123

        def write_reg(self, reg, vals):
            return None

        def get_array(self):
            return np.arange(4)

        def scale(self, value, factor=1, offset=0):
            return value * factor + offset

    method_info = {"signature": "()", "doc": "", "params": {}}
    seq.add_context("test_device", Device(), {
        "type": "Device", "doc": "",
        "methods": {"read_reg": method_info, "write_reg": method_info, "get_array": method_info},
    })
    seq.add_context("psu", object(), {
        "type": "PSU", "doc": "", "methods": {"set_voltage": method_info},
    })
    return seq


@pytest.fixture
def make_bridge(sequencer):
    """Return a factory creating bridges connected to the fake sequencer."""
    bridges = []

    def _make_bridge(**kwargs):
        bridge = SequencerBridge(client_factory=make_factory(sequencer), **kwargs)
        bridges.append(bridge)
        return bridge

    yield _make_bridge

    for bridge in bridges:
        bridge.close()


def run_to_completion(bridge, timeout=5.0):
    """Wait for the current execution to finish and return its status snapshot."""
    wait_until(lambda: bridge.poll_execution(0.05)["state"] != "running", timeout)
    return bridge.execution_status()


def test_list_sequences(make_bridge, sequencer):
    """Test that sequences are listed as reported by the sequencer."""
    assert make_bridge().list_sequences() == sequencer.get_sequences()


def test_list_contexts_disabled_without_allowlist(make_bridge):
    """Test that no contexts are listed if context method calls are not allowed."""
    assert make_bridge().list_contexts() == {}


def test_list_contexts_filtered_by_allowlist(make_bridge):
    """Test that only allowed methods, and contexts with allowed methods, are listed."""
    bridge = make_bridge(allowed_context_methods=["test_device.read_*"])
    contexts = bridge.list_contexts()

    assert list(contexts) == ["test_device"]
    assert list(contexts["test_device"]["methods"]) == ["read_reg"]
    assert contexts["test_device"]["type"] == "Device"


def test_context_listing(make_bridge):
    """Test listing allowed context methods with their signatures and summaries."""
    listing = make_bridge(allowed_context_methods=["test_device.*"]).context_listing()
    assert listing["total"] == listing["matched"] == 3
    assert listing["contexts"] == {"test_device": {
        "type": "Device", "summary": "",
        "methods": {name: {"signature": "()", "summary": ""}
                    for name in ("get_array", "read_reg", "write_reg")},
    }}


def test_context_listing_disabled(make_bridge):
    """Test that the context listing says context method calls are disabled."""
    listing = make_bridge().context_listing()
    assert listing["contexts"] == {}
    assert "disabled" in listing["message"]


def test_context_listing_filtered_and_overview(make_bridge):
    """Test narrowing the context listing, and the overview when too many methods match."""
    bridge = make_bridge(allowed_context_methods=["*"], max_list_items=2)

    overview = bridge.context_listing()
    assert overview["contexts"]["test_device"]["method_count"] == 3
    assert overview["contexts"]["psu"]["method_count"] == 1
    assert "Call list_contexts with a context and/or pattern" in overview["message"]

    filtered = bridge.context_listing(pattern="*_REG")
    assert list(filtered["contexts"]["test_device"]["methods"]) == ["read_reg", "write_reg"]

    truncated = bridge.context_listing(context="test_device")
    assert list(truncated["contexts"]["test_device"]["methods"]) == ["get_array", "read_reg"]
    assert truncated["omitted"] == 1


def test_describe_context_method(make_bridge):
    """Test describing an allowed context method."""
    bridge = make_bridge(allowed_context_methods=["test_device.read_*"])
    assert bridge.describe_context_method("test_device", "read_reg") == {
        "context": "test_device", "method": "read_reg", "signature": "()", "doc": "",
        "params": {},
    }
    with pytest.raises(BridgeError, match="not allowed"):
        bridge.describe_context_method("test_device", "write_reg")


def test_describe_unknown_context_method(make_bridge):
    """Test describing an allowed but non-existent context method."""
    bridge = make_bridge(allowed_context_methods=["test_device.*"])
    with pytest.raises(BridgeError, match="Unknown context method 'test_device.nope'"):
        bridge.describe_context_method("test_device", "nope")


def test_call_context_method_disabled(make_bridge):
    """Test that context method calls are rejected if no allowlist is configured."""
    with pytest.raises(BridgeError, match="disabled"):
        make_bridge().call_context_method("test_device", "read_reg")


def test_call_context_method_error(make_bridge, sequencer):
    """Test that an exception raised by a context method is reported with its type."""
    bridge = make_bridge(allowed_context_methods=["test_device.write_reg"])
    with pytest.raises(BridgeError, match=r"^TypeError: .*write_reg\(\) missing"):
        bridge.call_context_method("test_device", "write_reg")


def test_call_context_method_not_allowed(make_bridge):
    """Test that calls to methods not matching the allowlist are rejected."""
    bridge = make_bridge(allowed_context_methods=["test_device.read_reg"])
    with pytest.raises(BridgeError, match="not allowed"):
        bridge.call_context_method("test_device", "write_reg", [1, 2])


def test_call_context_method_allowed(make_bridge):
    """Test that allowed context method calls return serialised results."""
    bridge = make_bridge(allowed_context_methods=["test_device.*"])
    assert bridge.call_context_method("test_device", "read_reg") == 123
    assert bridge.call_context_method("test_device", "get_array") == {
        "type": "ndarray", "dtype": str(np.arange(4).dtype), "shape": [4], "data": [0, 1, 2, 3]
    }


def test_call_context_method_forwards_kwargs(make_bridge):
    """Test that positional and keyword arguments are both passed to the context method."""
    bridge = make_bridge(allowed_context_methods=["test_device.*"])
    assert bridge.call_context_method("test_device", "scale", [2], {"factor": 3}) == 6
    assert bridge.call_context_method(
        "test_device", "scale", kwargs={"value": 2, "offset": 1}
    ) == 3


def test_call_context_method_refused_while_executing(make_bridge, sequencer,
                                                     blocking_sequence):
    """Test that context method calls are refused while this bridge's sequence is executing."""
    bridge = make_bridge(allowed_context_methods=["test_device.*"])
    bridge.start_sequence("blocker")
    wait_until(lambda: sequencer.is_executing)

    with pytest.raises(BridgeError, match=r"while a sequence is executing \('blocker'\)"):
        bridge.call_context_method("test_device", "read_reg")

    blocking_sequence.set()
    run_to_completion(bridge)
    assert bridge.call_context_method("test_device", "read_reg") == 123


def test_call_context_method_refused_while_executing_elsewhere(make_bridge, sequencer):
    """Test that context method calls are refused while another client's sequence executes."""
    sequencer.external_execution = True
    bridge = make_bridge(allowed_context_methods=["test_device.*"])
    with pytest.raises(BridgeError, match="while a sequence is executing \\('external_seq'\\)"):
        bridge.call_context_method("test_device", "read_reg")


def test_call_context_method_allowed_while_executing(make_bridge, sequencer):
    """Test that context method calls can be allowed while a sequence is executing."""
    sequencer.external_execution = True
    bridge = make_bridge(
        allowed_context_methods=["test_device.*"], allow_context_during_execution=True
    )
    assert bridge.call_context_method("test_device", "read_reg") == 123


def test_start_unknown_sequence(make_bridge):
    """Test that starting an unknown sequence suggests listing sequences, not naming them all."""
    with pytest.raises(BridgeError, match="Unknown sequence 'nope'. Use list_sequences") as error:
        make_bridge().start_sequence("nope")
    assert "add" not in str(error.value)


def test_unknown_sequence_suggests_close_matches(make_bridge):
    """Test that an unknown sequence name suggests similarly named sequences."""
    with pytest.raises(BridgeError, match="Did you mean: add\\?"):
        make_bridge().start_sequence("ad")
    with pytest.raises(BridgeError, match="Did you mean: add\\?"):
        make_bridge().describe_sequence("ad")


@pytest.fixture
def many_sequences(sequencer):
    """Add 5 sequences in module 'power' and 3 in 'motion', alongside the 2 in 'test_module'."""
    for i in range(5):
        sequencer.add_sequence(
            f"set_voltage_{i}", add, module="power", doc=f"Set voltage {i}.\n\nMore detail."
        )
    for i in range(3):
        sequencer.add_sequence(f"move_{i}", add, module="motion", doc=f"Move axis {i}.")
    return sequencer


def test_sequence_listing(make_bridge):
    """Test listing sequences with the summary line of each docstring."""
    assert make_bridge().sequence_listing() == {
        "total": 2, "matched": 2,
        "sequences": {"test_module": {"add": "Add two numbers.", "fail": ""}},
    }


def test_sequence_listing_overview_when_too_many(make_bridge, many_sequences):
    """Test that the number in each module is shown when too many sequences match."""
    listing = make_bridge(max_list_items=6).sequence_listing()
    assert listing["total"] == listing["matched"] == 10
    assert listing["modules"] == {"motion": 3, "power": 5, "test_module": 2}
    assert "sequences" not in listing
    assert "Call list_sequences with a module and/or pattern" in listing["message"]


@pytest.mark.parametrize("module, pattern, expected", [
    ("motion", None, {"motion": {"move_0": "Move axis 0.", "move_1": "Move axis 1.",
                                 "move_2": "Move axis 2."}}),
    (None, "*VOLTAGE_[01]", {"power": {"set_voltage_0": "Set voltage 0.",
                                       "set_voltage_1": "Set voltage 1."}}),
    ("power", "*_4", {"power": {"set_voltage_4": "Set voltage 4."}}),
])
def test_sequence_listing_filtered(make_bridge, many_sequences, module, pattern, expected):
    """Test narrowing the sequence listing by module and/or case-insensitive name pattern."""
    listing = make_bridge(max_list_items=6).sequence_listing(module, pattern)
    assert listing["sequences"] == expected
    assert listing["matched"] == sum(len(seqs) for seqs in expected.values())
    assert listing["total"] == 10


def test_sequence_listing_truncated_in_one_module(make_bridge, many_sequences):
    """Test that a single module with too many matches lists the first sequences by name."""
    listing = make_bridge(max_list_items=3).sequence_listing(module="power")
    assert list(listing["sequences"]["power"]) == ["set_voltage_0", "set_voltage_1",
                                                   "set_voltage_2"]
    assert listing["omitted"] == 2
    assert "Call list_sequences with a pattern" in listing["message"]


def test_sequence_listing_no_matches(make_bridge):
    """Test that a listing with no matches says so."""
    listing = make_bridge().sequence_listing(module="nope")
    assert listing["sequences"] == {}
    assert listing["matched"] == 0
    assert "No sequences match" in listing["message"]


def test_describe_sequence(make_bridge):
    """Test describing a sequence with its full docstring and parameters."""
    assert make_bridge().describe_sequence("add") == {
        "name": "add", "module": "test_module", "doc": "Add two numbers.",
        "params": {"a": INT_PARAM, "b": INT_PARAM},
    }


def test_listing_and_describe_use_cached_sequence_info(make_bridge, sequencer):
    """Test that listing and describing sequences use the version-keyed cache."""
    bridge = make_bridge()
    bridge.sequence_listing()
    bridge.describe_sequence("add")
    bridge.start_sequence("add")
    run_to_completion(bridge)
    assert sequencer.request_counts["get_sequences"] == 1


def test_start_with_unknown_parameter(make_bridge):
    """Test that starting a sequence with an unknown parameter reports the valid parameters."""
    with pytest.raises(BridgeError, match="Unknown parameter.*'add': c. Valid parameters: a, b"):
        make_bridge().start_sequence("add", {"c": 1})


def test_sequence_info_cached_between_executions(make_bridge, sequencer):
    """Test that sequence information is fetched once while the sequences version is unchanged."""
    bridge = make_bridge()
    for a in (1, 2, 3):
        bridge.start_sequence("add", {"a": a})
        assert run_to_completion(bridge)["result"] == a

    assert sequencer.request_counts["get_sequences"] == 1


def test_cached_sequence_info_still_validates(make_bridge, sequencer):
    """Test that unknown sequences and parameters are rejected using cached information."""
    bridge = make_bridge()
    bridge.start_sequence("add")
    run_to_completion(bridge)

    with pytest.raises(BridgeError, match="Unknown sequence 'nope'"):
        bridge.start_sequence("nope")
    with pytest.raises(BridgeError, match="Unknown parameter.*'add': c"):
        bridge.start_sequence("add", {"c": 1})
    assert sequencer.request_counts["get_sequences"] == 1


@pytest.mark.parametrize("change", ["add_sequence", "reload"])
def test_sequence_info_refetched_when_version_changes(make_bridge, sequencer, change):
    """Test that sequence information is fetched again after the loaded sequences change."""
    bridge = make_bridge()
    bridge.start_sequence("add")
    run_to_completion(bridge)

    if change == "add_sequence":
        sequencer.add_sequence("double", lambda seq, x=0: 2 * x, {"x": INT_PARAM})
        bridge.start_sequence("double", {"x": 4})
        assert run_to_completion(bridge)["result"] == 8
    else:
        assert bridge.reload_sequences() is True
        bridge.start_sequence("add")
        run_to_completion(bridge)

    assert sequencer.request_counts["get_sequences"] == 2


def test_sequence_info_fetched_every_time_without_version(make_bridge, sequencer):
    """Test that sequence information is fetched for every execution if no version is reported."""
    sequencer.report_version = False
    bridge = make_bridge()
    for _ in range(2):
        bridge.start_sequence("add")
        run_to_completion(bridge)

    assert sequencer.request_counts["get_sequences"] == 2


def test_execute_sequence_completes(make_bridge):
    """Test that an executed sequence completes with its result and logs."""
    bridge = make_bridge()
    bridge.start_sequence("add", {"a": 2, "b": 3})
    status = run_to_completion(bridge)

    assert status["state"] == "completed"
    assert status["sequence"] == "add"
    assert status["params"] == {"a": 2, "b": 3}
    assert status["result"] == 5
    assert status["logs"] == ["Adding 2 and 3"]

    # Logs are only returned once
    assert bridge.execution_status()["logs"] == []
    assert bridge.recent_logs() == ["Adding 2 and 3"]


def test_execute_sequence_fails(make_bridge):
    """Test that a failing sequence reports its error."""
    bridge = make_bridge()
    bridge.start_sequence("fail")
    status = run_to_completion(bridge)

    assert status["state"] == "failed"
    assert status["error"] == "ValueError: deliberate failure"
    assert status["error_type"] == "sequence"
    assert status["logs"] == ["About to fail"]


def test_execute_sequence_communication_error(make_bridge, sequencer):
    """Test that a communication failure during execution is distinguished from a sequence error."""
    sequencer.execute_error = ConnectionError("connection reset")
    bridge = make_bridge()
    bridge.start_sequence("add", {"a": 1, "b": 2})
    status = run_to_completion(bridge)

    assert status["state"] == "failed"
    assert status["error_type"] == "communication"
    assert "connection reset" in status["error"]


def test_execution_status_when_idle(make_bridge):
    """Test the status before any sequence has been executed."""
    assert make_bridge().execution_status()["state"] == "idle"


@pytest.fixture
def blocking_sequence(sequencer):
    """Add a sequence that reports progress and blocks until released or aborted."""
    release = threading.Event()

    def blocker(seq, steps=10):
        seq.set_progress(3, steps)
        seq.log("Blocking")
        while not release.is_set():
            if seq.abort_flag:
                seq.log("Aborted")
                return "aborted"
            time.sleep(0.01)
        return "released"

    sequencer.add_sequence("blocker", blocker, {"steps": INT_PARAM})
    yield release
    release.set()


def test_running_sequence_progress(make_bridge, sequencer, blocking_sequence):
    """Test that a running sequence reports its state and progress."""
    bridge = make_bridge()
    bridge.start_sequence("blocker", {"steps": 8})
    wait_until(lambda: sequencer.progress["current"] == 3)

    poll = bridge.poll_execution(0.01)
    assert poll["state"] == "running"
    assert poll["sequence"] == "blocker"
    assert poll["progress"] == {"current": 3, "total": 8}

    status = bridge.execution_status()
    assert status["state"] == "running"
    assert status["progress"] == {"current": 3, "total": 8}

    blocking_sequence.set()
    status = run_to_completion(bridge)
    assert status["state"] == "completed"
    assert status["result"] == "released"


def test_start_while_running_rejected(make_bridge, sequencer, blocking_sequence):
    """Test that a sequence cannot be started while another is executing."""
    bridge = make_bridge()
    bridge.start_sequence("blocker")
    wait_until(lambda: sequencer.is_executing)

    with pytest.raises(BridgeError, match="'blocker' is already executing"):
        bridge.start_sequence("add")


def test_start_while_executing_elsewhere_rejected(make_bridge, sequencer):
    """Test that a sequence cannot be started while another client's sequence is executing."""
    sequencer.external_execution = True
    with pytest.raises(BridgeError, match="'external_seq' is already executing.*another client"):
        make_bridge().start_sequence("add")


def test_abort_sequence(make_bridge, sequencer, blocking_sequence):
    """Test that a running sequence can be aborted."""
    bridge = make_bridge()
    bridge.start_sequence("blocker")
    wait_until(lambda: sequencer.is_executing)

    assert bridge.abort_sequence()["aborted"] is True
    status = run_to_completion(bridge)
    assert status["state"] == "aborted"
    assert status["result"] == "aborted"
    assert status["abort_requested"] is True


def test_abort_sequence_that_does_not_stop(make_bridge, sequencer):
    """Test aborting a sequence that does not check for abort requests."""
    release = threading.Event()
    sequencer.add_sequence("stubborn", lambda seq: release.wait(5))
    bridge = make_bridge(control_timeout=0.1)
    bridge.start_sequence("stubborn")
    wait_until(lambda: sequencer.is_executing)

    try:
        result = bridge.abort_sequence()
        assert result["aborted"] is False
        assert "has not yet stopped" in result["message"]
    finally:
        release.set()


def test_abort_when_not_executing(make_bridge):
    """Test that aborting when no sequence is executing reports an error."""
    with pytest.raises(BridgeError, match="no sequence is executing"):
        make_bridge().abort_sequence()


def test_lost_execution(make_bridge, sequencer):
    """Test that an execution is marked lost if the sequencer stops reporting it as executing."""
    release = threading.Event()

    def vanishing(seq):
        # Simulate a sequencer restart: no longer executing, but no result is ever returned
        seq.is_executing = False
        release.wait(5)

    sequencer.add_sequence("vanishing", vanishing)
    bridge = make_bridge(lost_grace=0.1)
    try:
        bridge.start_sequence("vanishing")
        wait_until(lambda: bridge.poll_execution(0.05)["state"] == "lost")

        status = bridge.execution_status()
        assert status["state"] == "lost"
        assert "Lost track" in status["error"]
        assert status["error_type"] == "communication"

        # A new sequence can be started after an execution is lost
        bridge.start_sequence("add", {"a": 1, "b": 1})
        assert run_to_completion(bridge)["result"] == 2
    finally:
        release.set()


def test_lost_execution_is_abandoned(make_bridge, sequencer):
    """Test that a lost execution's thread exits and its client stops capturing logs.

    Previously the abandoned thread kept waiting on its client, which kept capturing log
    messages, so every log line of later executions was captured twice.
    """
    late, release = threading.Event(), threading.Event()

    def vanishing(seq):
        seq.is_executing = False
        late.wait(5)
        seq.log("late line from lost execution")
        release.wait(5)

    sequencer.add_sequence("vanishing", vanishing)
    bridge = make_bridge(lost_grace=0.1)
    try:
        bridge.start_sequence("vanishing")
        execution = bridge._execution
        old_client = execution.slot._client
        wait_until(lambda: bridge.poll_execution(0.05)["state"] == "lost")

        # The execution thread exits and closes its own client
        wait_until(execution.done.is_set)
        assert old_client.closed
        assert old_client not in sequencer.clients

        # Logs from the lost execution are no longer captured
        late.set()
        time.sleep(0.05)
        assert "late line from lost execution" not in bridge.recent_logs()

        # A new execution captures each log line exactly once
        bridge.start_sequence("add", {"a": 1, "b": 1})
        status = run_to_completion(bridge)
        assert status["result"] == 2
        assert status["logs"] == ["Adding 1 and 1"]
        assert status["state"] == "completed"
    finally:
        late.set()
        release.set()


def test_marking_lost_execution_again_keeps_newer_slot(make_bridge, sequencer):
    """Test that a lost execution marked lost again does not disturb a newer execution.

    Two concurrent status requests could both find an execution lost. Previously, the second
    replaced the execution slot again, orphaning the slot used by a newer execution, so it was
    never closed.
    """
    release = threading.Event()

    def vanishing(seq):
        seq.is_executing = False
        release.wait(5)

    sequencer.add_sequence("vanishing", vanishing)
    bridge = make_bridge(lost_grace=0.1)
    try:
        bridge.start_sequence("vanishing")
        lost = bridge._execution
        wait_until(lambda: bridge.poll_execution(0.05)["state"] == "lost")
        error = lost.error

        bridge.start_sequence("add", {"a": 1, "b": 1})
        newer = bridge._execution
        assert newer.slot is bridge._exec_slot

        # Simulate a concurrent request marking the lost execution lost a second time
        with bridge._state_lock:
            bridge._mark_lost(lost, "second report")

        assert bridge._exec_slot is newer.slot
        assert lost.error == error
        assert run_to_completion(bridge)["result"] == 2
    finally:
        release.set()


def test_close_cancels_running_execution(make_bridge, sequencer, blocking_sequence):
    """Test that closing the bridge cancels a running execution so its thread exits."""
    bridge = make_bridge()
    bridge.start_sequence("blocker")
    wait_until(lambda: sequencer.is_executing)
    execution = bridge._execution
    client = execution.slot._client

    bridge.close()
    wait_until(execution.done.is_set)
    assert client.closed


def test_unreachable_sequencer(make_bridge, sequencer):
    """Test that an execution is marked lost if the sequencer stays unreachable."""
    release = threading.Event()
    sequencer.add_sequence("hang", lambda seq: release.wait(5))
    bridge = make_bridge(unreachable_grace=0.2)
    try:
        bridge.start_sequence("hang")
        wait_until(lambda: sequencer.is_executing)

        # Simulate the sequencer stopping while the sequence is executing
        sequencer.unreachable = True
        assert bridge.poll_execution(0.01)["state"] == "running"
        wait_until(lambda: bridge.poll_execution(0.05)["state"] == "lost")

        status = bridge.execution_status()
        assert status["state"] == "lost"
        assert status["error_type"] == "communication"
        assert "Lost contact with the sequencer" in status["error"]

        # A new sequence cannot be started until the sequencer is reachable again
        with pytest.raises(BridgeError):
            bridge.start_sequence("add")

        sequencer.unreachable = False
        release.set()
        wait_until(lambda: not sequencer.is_executing)
        bridge.start_sequence("add", {"a": 2, "b": 2})
        assert run_to_completion(bridge)["result"] == 4
    finally:
        release.set()


def test_reload_sequences(make_bridge):
    """Test that reloading sequences reports success."""
    assert make_bridge().reload_sequences() is True


def test_connection_failure(make_bridge, sequencer):
    """Test that a failure to connect to the sequencer is reported."""
    sequencer.connect_error = "Timeout waiting for initial response"
    with pytest.raises(BridgeError) as excinfo:
        make_bridge(address="10.0.0.1", ctrl_port=1234).list_sequences()
    assert str(excinfo.value) == (
        "Unable to connect to the sequencer at tcp://10.0.0.1:1234: no response (is odin-control "
        "running with RPC enabled?)"
    )


def test_timeout_discards_client(make_bridge, sequencer):
    """Test that a client is replaced after a timeout, so late responses are not misread."""
    bridge = make_bridge()
    bridge.list_sequences()
    count = sequencer.client_count

    sequencer.request_error = TimeoutError("Timeout")
    with pytest.raises(BridgeTimeoutError):
        bridge.list_sequences()

    bridge.list_sequences()
    assert sequencer.client_count == count + 1


def test_error_response_keeps_client(make_bridge, sequencer):
    """Test that an error response from the sequencer does not cause a reconnection."""
    bridge = make_bridge(allowed_context_methods=["psu.*", "test_device.read_reg"])

    with pytest.raises(BridgeError):
        bridge.call_context_method("psu", "set_voltage")
    count = sequencer.client_count

    # The context client that received the error response is reused for the next call
    assert bridge.call_context_method("test_device", "read_reg") == 123
    assert sequencer.client_count == count


@pytest.mark.parametrize("value, expected", [
    (None, None),
    ((1, "a", 2.5), [1, "a", 2.5]),
    ({1: (True,)}, {"1": [True]}),
])
def test_to_jsonable_basic(make_bridge, value, expected):
    """Test conversion of basic values to JSON-serialisable data."""
    assert make_bridge().to_jsonable(value) == expected


def test_to_jsonable_numpy(make_bridge):
    """Test conversion of numpy scalars and arrays, including summarising large arrays."""
    bridge = make_bridge(max_array_elements=10)
    assert bridge.to_jsonable(np.float64(1.5)) == 1.5
    assert bridge.to_jsonable(np.zeros((2, 2)))["data"] == [[0.0, 0.0], [0.0, 0.0]]

    summary = bridge.to_jsonable(np.arange(100).reshape(10, 10))
    assert summary["truncated"] is True
    assert summary["shape"] == [10, 10]
    assert "data" not in summary
    assert summary["head"] == list(range(20))
    assert (summary["min"], summary["max"], summary["mean"]) == (0, 99, 49.5)


def test_to_jsonable_other_objects(make_bridge):
    """Test that unsupported objects are converted to their repr."""
    marker = object()
    assert make_bridge().to_jsonable(marker) == repr(marker)


def test_logs_omitted_note(make_bridge, sequencer):
    """Test that a status snapshot notes when log lines are omitted."""
    def chatty(seq):
        for n in range(10):
            seq.log(f"line {n}")

    sequencer.add_sequence("chatty", chatty)
    bridge = make_bridge(max_log_lines=3)
    bridge.start_sequence("chatty")
    status = run_to_completion(bridge)

    assert status["logs"] == ["line 7", "line 8", "line 9"]
    assert status["logs_omitted"] == 7
    assert "7 earlier log lines omitted" in status["logs_note"]
    assert "get_recent_logs" in status["logs_note"]
    assert bridge.recent_logs(10) == [f"line {n}" for n in range(10)]
