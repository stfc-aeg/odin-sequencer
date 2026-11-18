"""Demo adapter for ODIN sequencer.

This module implements a simple adapter demonstrating how a context can be added to the odin
sequencer. It follows the odin-control adapter-controller pattern: DummyContextAdapter relies on
the default request handling of ApiAdapter, delegating to DummyContextController, which owns a
simulated TestDevice, registers it as a sequencer context and exposes its registers via a
parameter tree. The adapter accepts the following options in its configuration section:

- sequencer_adapter: name of the sequencer adapter to add the context to (default odin_sequencer)
- context_name: name of the context in the sequencer (default test_device)
- initial_value: initial value of register 0 of the device (default 123)

Rhys Evans, STFC
"""
import collections
import logging
from typing import Any, Dict, cast

from odin_control.adapters.adapter import ApiAdapter
from odin_control.adapters.base_controller import BaseController, BaseError
from odin_control.adapters.parameter_tree import ParameterTree, ParameterTreeError

from ._version import __version__


class DummyContextError(BaseError):
    """Exception raised for dummy context errors, returned to clients as HTTP 400 responses."""

    pass


class DummyContextController(BaseController):
    """Controller for the dummy context adapter.

    The controller creates a TestDevice, adds it to the sequencer as a context when the adapter is
    initialised, and provides a parameter tree to read and write the device registers via the
    adapter's REST API, e.g. GET /api/dummy_context/registers and PUT {"5": [1, 2]} to that path.
    """

    def __init__(self, options):
        """Initialise the controller.

        :param options: adapter options from the configuration (values may be strings)
        """
        self.sequencer_adapter = options.get("sequencer_adapter", "odin_sequencer")
        self.context_name = options.get("context_name", "test_device")
        try:
            initial_value = int(options.get("initial_value", 123))
        except (TypeError, ValueError) as error:
            raise DummyContextError(
                f"Invalid initial_value option: {options.get('initial_value')!r} is not an integer"
            ) from error

        self.device = TestDevice(initial_value)
        self.adapters = {}

        self.param_tree = ParameterTree({
            "context_name": (lambda: self.context_name, None),
            "sequencer_adapter": (lambda: self.sequencer_adapter, None),
            "registers": (self._get_registers, self._set_registers),
        })

    def initialize(self, adapters):
        """Add the device to the sequencer as a context, once all adapters are loaded.

        If the sequencer adapter is not loaded, an error is logged but the server continues.

        :param adapters: dictionary of the other loaded adapters, keyed by name
        """
        super().initialize(adapters)

        sequencer = self.adapters.get(self.sequencer_adapter)
        if sequencer is None:
            logging.error(
                "Unable to add context %s: sequencer adapter %s is not loaded (loaded adapters: "
                "%s)", self.context_name, self.sequencer_adapter,
                ", ".join(self.adapters) or "none"
            )
            return

        sequencer.add_context(self.context_name, self.device)
        logging.debug(
            "Added context %s to sequencer adapter %s", self.context_name, self.sequencer_adapter
        )

    def get(self, path: str, with_metadata: bool = False) -> Dict[str, Any]:
        """Get values from the parameter tree.

        :param path: path of the values to get
        :param with_metadata: include parameter metadata if True
        :return: dictionary of values
        """
        try:
            # ParameterTree.get is not annotated, so cast its result to the return type declared
            # by BaseController.get
            return cast(Dict[str, Any], self.param_tree.get(path, with_metadata))
        except ParameterTreeError as error:
            raise DummyContextError(str(error)) from error

    def set(self, path: str, data: Dict[str, Any]) -> None:
        """Set values in the parameter tree.

        :param path: path of the values to set
        :param data: values to set
        """
        try:
            self.param_tree.set(path, data)
        except ParameterTreeError as error:
            raise DummyContextError(str(error)) from error

    def cleanup(self):
        """Clean up the controller; there are no resources to release."""
        logging.debug("DummyContextController cleanup called")

    def _get_registers(self):
        """Return a snapshot of the device registers, keyed by address as strings for JSON.

        Integer addresses are sorted numerically, followed by any non-integer addresses written
        by callers of TestDevice.write_reg.
        """
        def order(item):
            reg = item[0]
            return (0, reg, "") if isinstance(reg, int) else (1, 0, str(reg))

        return {str(reg): value for reg, value in sorted(self.device.registers.items(), key=order)}

    def _set_registers(self, data):
        """Write device registers from a dictionary of address to value or list of values.

        A list of values is written to successive registers, as for TestDevice.write_reg.

        :param data: dictionary mapping register addresses (integers or strings) to values
        """
        if not isinstance(data, dict):
            raise DummyContextError(
                "Registers must be set with an object mapping register addresses to values"
            )
        writes = []
        for reg, vals in data.items():
            try:
                writes.append((int(reg), vals))
            except (TypeError, ValueError):
                raise DummyContextError(
                    f"Invalid register address {reg!r}: must be an integer"
                ) from None
        for reg, vals in writes:
            self.device.write_reg(reg, vals)


class DummyContextAdapter(ApiAdapter):
    """Dummy context adapter for the ODIN server.

    This adapter provides a simulated TestDevice context to the odin sequencer. It uses the
    default request handling of ApiAdapter, delegating to DummyContextController.
    """

    controller_cls = DummyContextController
    error_cls = DummyContextError
    version = __version__


class TestDevice():
    """Simulated register-based device for demonstrating sequencer contexts.

    This class stands in for a hardware device with integer-addressed registers. It is added to
    the sequencer context as 'test_device' by the DummyContextAdapter, allowing sequences and RPC
    clients to call its methods. It does not access any real hardware: register values are held
    in memory. Registers that have not been written read as 0, except register 0, which is
    initialised to the value given when the device is created.
    """

    def __init__(self, val):
        """Initialise the test device.

        :param val: initial value of register 0
        """
        self.registers = collections.defaultdict(int)
        self.registers[0] = val
        logging.debug("TestDevice created with register 0 = %r", val)

    def read_reg(self, reg):
        """Read the value of a device register.

        :param reg: register address to read
        :return: the value of the register, or 0 if it has not been written
        """
        value = self.registers[reg]
        logging.debug("TestDevice read register %s: %r", reg, value)
        return value

    def write_reg(self, reg, vals):
        """Write one or more values to device registers.

        A single value is written to the register at address reg. If vals is a list or tuple,
        its values are written to successive registers starting at reg, i.e. vals[0] to reg,
        vals[1] to reg + 1, and so on. Strings are written as single values.

        :param reg: address of the (first) register to write
        :param vals: value to write, or a list or tuple of values to write to successive registers
        :return: None
        """
        if isinstance(vals, (list, tuple)):
            for offset, val in enumerate(vals):
                self.registers[reg + offset] = val
            logging.debug(
                "TestDevice wrote %d values to registers %s-%s: %r",
                len(vals), reg, reg + len(vals) - 1, list(vals)
            )
        else:
            self.registers[reg] = vals
            logging.debug("TestDevice wrote %r to register %s", vals, reg)
