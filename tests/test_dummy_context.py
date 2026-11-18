"""Tests for the TestDevice example context."""

import logging

import pytest

from odin_sequencer import SequenceManager
from odin_sequencer.dummy_context import TestDevice as Device  # avoid pytest collecting the class


@pytest.fixture
def device():
    """Return a test device with register 0 initialised to 123."""
    return Device(123)


def test_initial_registers(device):
    """Test that register 0 has the initial value and other registers read as 0."""
    assert device.read_reg(0) == 123
    assert device.read_reg(7) == 0


def test_write_single_value(device):
    """Test that a single value is written to the specified register."""
    device.write_reg(5, 42)
    assert device.read_reg(5) == 42
    assert device.read_reg(6) == 0


@pytest.mark.parametrize("vals", [[1, 2, 3], (1, 2, 3)])
def test_write_multiple_values(device, vals):
    """Test that multiple values are written to successive registers."""
    device.write_reg(10, vals)
    assert [device.read_reg(reg) for reg in range(9, 14)] == [0, 1, 2, 3, 0]


def test_write_string_as_single_value(device):
    """Test that a string is written to a single register rather than character by character."""
    device.write_reg(3, "abc")
    assert device.read_reg(3) == "abc"
    assert device.read_reg(4) == 0


def test_overwrite_register_zero(device):
    """Test that writing register 0 replaces its initial value."""
    device.write_reg(0, 7)
    assert device.read_reg(0) == 7


def test_read_requires_register(device):
    """Test that a register address must be given to read_reg."""
    with pytest.raises(TypeError):
        device.read_reg()


def test_debug_logging(device, caplog, capsys):
    """Test that reads and writes are logged at debug level rather than printed."""
    with caplog.at_level(logging.DEBUG):
        device.write_reg(10, [1, 2, 3])
        device.write_reg(5, 42)
        device.read_reg(11)

    assert "TestDevice wrote 3 values to registers 10-12: [1, 2, 3]" in caplog.text
    assert "TestDevice wrote 42 to register 5" in caplog.text
    assert "TestDevice read register 11: 2" in caplog.text
    assert capsys.readouterr().out == ""


def test_context_info():
    """Test the context information reported to clients for the test device."""
    manager = SequenceManager()
    manager.add_context("test_device", Device(123))
    methods = manager.get_context_info()["test_device"]["methods"]

    assert methods["read_reg"]["params"]["reg"]["required"] is True
    assert methods["write_reg"]["params"]["reg"]["required"] is True
    assert methods["write_reg"]["params"]["vals"]["required"] is True
    assert "successive registers" in methods["write_reg"]["doc"]
