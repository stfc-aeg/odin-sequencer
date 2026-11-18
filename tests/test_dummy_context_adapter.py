"""Tests for the DummyContextAdapter and DummyContextController."""

import json
import logging
from unittest.mock import Mock

import pytest

from odin_sequencer.dummy_context import (
    DummyContextAdapter,
    DummyContextController,
    DummyContextError,
)


@pytest.fixture
def controller():
    """Return a controller with default options."""
    return DummyContextController({})


def make_request(body=None):
    """Return a mock HTTP request with JSON headers and an optional JSON body."""
    request = Mock()
    request.headers = {"Accept": "application/json", "Content-Type": "application/json"}
    request.query_arguments = {}
    request.body = json.dumps(body).encode() if body is not None else b""
    return request


def test_default_options(controller):
    """Test the default context name, sequencer adapter and initial register value."""
    assert controller.context_name == "test_device"
    assert controller.sequencer_adapter == "odin_sequencer"
    assert controller.device.read_reg(0) == 123


def test_custom_options():
    """Test that options from the configuration file, given as strings, are applied."""
    controller = DummyContextController(
        {"sequencer_adapter": "seq", "context_name": "psu", "initial_value": "7"}
    )
    assert (controller.sequencer_adapter, controller.context_name) == ("seq", "psu")
    assert controller.device.read_reg(0) == 7


def test_invalid_initial_value():
    """Test that a non-integer initial value is rejected."""
    with pytest.raises(DummyContextError, match="Invalid initial_value option: 'abc'"):
        DummyContextController({"initial_value": "abc"})


def test_initialize_adds_context(controller):
    """Test that the device is added to the sequencer as a context on initialisation."""
    sequencer = Mock()
    controller.initialize({"odin_sequencer": sequencer, "other": Mock()})
    sequencer.add_context.assert_called_once_with("test_device", controller.device)


def test_initialize_without_sequencer(controller, caplog):
    """Test that a missing sequencer adapter is logged as an error rather than raised."""
    with caplog.at_level(logging.ERROR):
        controller.initialize({"other": Mock()})
    assert "sequencer adapter odin_sequencer is not loaded" in caplog.text
    assert "loaded adapters: other" in caplog.text


def test_get(controller):
    """Test getting the full parameter tree, including registers written to the device."""
    controller.device.write_reg(10, [1, 2])
    assert controller.get("") == {
        "context_name": "test_device",
        "sequencer_adapter": "odin_sequencer",
        "registers": {"0": 123, "10": 1, "11": 2},
    }
    # A single parameter's value is returned directly
    assert controller.get("registers") == {"0": 123, "10": 1, "11": 2}


def test_get_registers_with_mixed_addresses(controller):
    """Test that registers written with non-integer addresses don't break the snapshot."""
    controller.device.write_reg(2, 5)
    controller.device.write_reg("status", "ok")
    assert list(controller.get("registers")) == ["0", "2", "status"]


def test_get_with_metadata(controller):
    """Test getting parameters with metadata."""
    result = controller.get("context_name", with_metadata=True)
    assert result == {"value": "test_device", "writeable": False, "type": "str"}


def test_get_invalid_path(controller):
    """Test that getting an invalid path raises a controller error."""
    with pytest.raises(DummyContextError):
        controller.get("missing")


@pytest.mark.parametrize("path, data", [
    ("registers", {"5": 42, "10": [1, 2]}),
    ("", {"registers": {"5": 42, "10": [1, 2]}}),
])
def test_set_registers(controller, path, data):
    """Test writing registers, including multiple values to successive registers."""
    controller.set(path, data)
    assert [controller.device.read_reg(reg) for reg in (5, 10, 11, 12)] == [42, 1, 2, 0]


@pytest.mark.parametrize("data, message", [
    ({"five": 1}, "Invalid register address 'five'"),
    (5, "must be set with an object"),
])
def test_set_registers_invalid(controller, data, message):
    """Test that invalid register writes are rejected without changing any registers."""
    with pytest.raises(DummyContextError, match=message):
        controller.set("registers", data)
    assert controller.get("registers") == {"0": 123}


def test_set_read_only(controller):
    """Test that read-only parameters cannot be set."""
    with pytest.raises(DummyContextError):
        controller.set("context_name", "other")


class TestAdapter:
    """Tests of the adapter, using the default request handling of ApiAdapter."""

    def setup_method(self):
        """Create an adapter with default options."""
        self.adapter = DummyContextAdapter()

    def test_get(self):
        """Test a GET request returns the parameter tree."""
        response = self.adapter.get("registers", make_request())
        assert response.status_code == 200
        assert response.data == {"0": 123}

    def test_put(self):
        """Test a PUT request writes registers and returns the updated values."""
        response = self.adapter.put("registers", make_request({"5": [1, 2]}))
        assert response.status_code == 200
        assert response.data == {"0": 123, "5": 1, "6": 2}
        assert self.adapter.controller.device.read_reg(6) == 2

    def test_put_invalid(self):
        """Test that an invalid PUT request returns an error response."""
        response = self.adapter.put("registers", make_request({"five": 1}))
        assert response.status_code == 400
        assert "Invalid register address" in response.data["error"]

    def test_delete_not_supported(self):
        """Test that DELETE requests are not supported."""
        response = self.adapter.delete("registers", make_request())
        assert response.status_code == 405

    def test_initialize_and_cleanup(self):
        """Test that the adapter initialises and cleans up its controller."""
        sequencer = Mock()
        self.adapter.initialize({"odin_sequencer": sequencer, "dummy_context": self.adapter})
        sequencer.add_context.assert_called_once()
        self.adapter.cleanup()
