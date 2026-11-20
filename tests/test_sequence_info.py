"""Tests for the sequence and context discovery methods of the SequenceManager."""

import json

import pytest

from odin_sequencer import SequenceManager, SequencerError

_SENTINEL = object()


@pytest.fixture
def make_seq_manager(create_paths):
    """Return a factory that creates a sequence manager with the specified files loaded."""

    def _make_seq_manager(files):
        return SequenceManager(create_paths(files))

    return _make_seq_manager


@pytest.fixture
def context_object():
    """Return a context object with a variety of attribute and parameter types."""

    class ContextObject:
        """An example context object."""

        def __init__(self):
            self.value = 1
            self.property_reads = 0

        @property
        def reading(self):
            """Count reads to detect unwanted property evaluation."""
            self.property_reads += 1
            return self.property_reads

        def increment(self, val, step=1):
            """Increment a value by a step."""
            return val + step

        def scale(self, factor: float):
            """Scale by an annotated factor."""

        def variadic(self, *args, **kwargs):
            """Accept any arguments."""

        def keyword_only(self, *, mode="fast"):
            """Accept a keyword-only argument."""

        def odd_defaults(self, marker=_SENTINEL, items=[]):  # noqa: B006
            """Have defaults that are not JSON-serialisable or are empty lists."""

        @staticmethod
        def static_helper():
            """Do nothing statically."""

        def _private(self):
            pass

    return ContextObject()


@pytest.fixture
def context_info(context_object):
    """Return the context info for a manager containing the example context object."""
    manager = SequenceManager()
    manager.add_context("ctx", context_object)
    return manager.get_context_info()


def test_get_sequence_info_empty():
    """Test that a manager with no loaded modules returns empty sequence info."""
    assert SequenceManager().get_sequence_info() == {}


def test_get_sequence_info_structure(make_seq_manager):
    """Test that sequence info is structured by module and sequence with parameter details."""
    manager = make_seq_manager(["basic_sequences.py"])
    info = manager.get_sequence_info()

    assert list(info.keys()) == ["basic_sequences"]
    assert set(info["basic_sequences"].keys()) == {
        "basic_read", "basic_write", "basic_return_value"
    }
    assert info["basic_sequences"]["basic_read"] == {"doc": "", "params": {}}
    assert info["basic_sequences"]["basic_return_value"]["params"] == {
        "value": {"kind": "positional_or_keyword", "required": False, "type": "int", "default": 0}
    }


def test_get_sequence_info_list_params(make_seq_manager):
    """Test that list parameter types and defaults are reported correctly."""
    manager = make_seq_manager(["sequences_with_list_params.py"])
    params = manager.get_sequence_info()["sequences_with_list_params"]["print_float_list"]["params"]

    assert params == {
        "val": {
            "kind": "positional_or_keyword", "required": False, "type": "list-float",
            "default": [1.5]
        }
    }


def test_get_sequence_info_is_json_serialisable(make_seq_manager):
    """Test that sequence info can be serialised to JSON."""
    manager = make_seq_manager(["basic_sequences.py", "sequences_with_list_params.py"])
    json.dumps(manager.get_sequence_info())


def test_get_sequence_info_ignores_parameter_tree_value(make_seq_manager):
    """Test that sequence info is unaffected by the parameter tree value used by the UI."""
    manager = make_seq_manager(["basic_sequences.py"])
    _, setter = manager.sequence_modules["basic_sequences"]["basic_return_value"]["value"]["value"]
    setter(42)

    param = manager.get_sequence_info()["basic_sequences"]["basic_return_value"]["params"]["value"]
    assert "value" not in param
    assert param["default"] == 0


def test_get_context_info_empty():
    """Test that a manager with no context returns empty context info."""
    assert SequenceManager().get_context_info() == {}


def test_get_context_info_structure(context_info):
    """Test that context info reports type, docstring and public methods only."""
    assert list(context_info.keys()) == ["ctx"]
    assert context_info["ctx"]["type"] == "ContextObject"
    assert context_info["ctx"]["doc"] == "An example context object."
    assert set(context_info["ctx"]["methods"].keys()) == {
        "increment", "scale", "variadic", "keyword_only", "odd_defaults", "static_helper"
    }
    json.dumps(context_info)


def test_get_context_info_method_entry(context_info):
    """Test that a method entry has its signature, docstring and parameter details."""
    assert context_info["ctx"]["methods"]["increment"] == {
        "signature": "(val, step=1)",
        "doc": "Increment a value by a step.",
        "params": {
            "val": {"kind": "positional_or_keyword", "required": True, "type": None},
            "step": {
                "kind": "positional_or_keyword", "required": False, "type": "int", "default": 1
            },
        },
    }


def test_get_context_info_annotated_param(context_info):
    """Test that the type of an annotated parameter is taken from its annotation."""
    params = context_info["ctx"]["methods"]["scale"]["params"]
    assert params == {
        "factor": {"kind": "positional_or_keyword", "required": True, "type": "float"}
    }


def test_get_context_info_variadic_params(context_info):
    """Test that *args and **kwargs are reported with their kinds and are not required."""
    params = context_info["ctx"]["methods"]["variadic"]["params"]
    assert params == {
        "args": {"kind": "var_positional", "required": False, "type": None},
        "kwargs": {"kind": "var_keyword", "required": False, "type": None},
    }


def test_get_context_info_keyword_only_param(context_info):
    """Test that a keyword-only parameter is reported with its kind."""
    params = context_info["ctx"]["methods"]["keyword_only"]["params"]
    assert params == {
        "mode": {"kind": "keyword_only", "required": False, "type": "str", "default": "fast"}
    }


def test_get_context_info_odd_defaults(context_info):
    """Test that non-serialisable defaults become reprs and empty lists have a list type."""
    params = context_info["ctx"]["methods"]["odd_defaults"]["params"]
    assert params["marker"]["type"] == "object"
    assert params["marker"]["default"] == repr(_SENTINEL)
    assert params["items"] == {
        "kind": "positional_or_keyword", "required": False, "type": "list", "default": []
    }


def test_get_context_info_does_not_evaluate_properties(context_object):
    """Test that building context info does not evaluate properties of context objects."""
    manager = SequenceManager()
    manager.add_context("ctx", context_object)
    manager.get_context_info()

    assert context_object.property_reads == 0


def test_get_context_info_builtin_object():
    """Test that context info handles objects with builtin methods."""
    manager = SequenceManager()
    manager.add_context("data", {"a": 1})
    info = manager.get_context_info()

    assert info["data"]["type"] == "dict"
    assert info["data"]["methods"]["get"]["params"]["key"] == {
        "kind": "positional_only", "required": True, "type": None
    }
    json.dumps(info)


STATUS_MODULE = '''
provides = ["probe", "failing"]


def probe(steps=4):
    """Set progress and capture the manager status mid-execution."""
    set_progress(1, steps)
    get_context("recorder").capture()
    return steps


def failing(steps=4):
    """Raise an error after setting progress."""
    set_progress(2, steps)
    raise ValueError("deliberate failure")
'''


@pytest.fixture
def status_manager(tmp_path):
    """Return a manager with status test sequences and a context that records its status."""
    module_path = tmp_path / "status_sequences.py"
    module_path.write_text(STATUS_MODULE)
    manager = SequenceManager(module_path)

    class Recorder:
        def __init__(self):
            self.statuses = []

        def capture(self):
            self.statuses.append(manager.get_status())

    recorder = Recorder()
    manager.add_context("recorder", recorder)
    return manager, recorder


def test_get_status_idle():
    """Test the status of a manager that is not executing a sequence."""
    assert SequenceManager().get_status() == {
        "is_executing": False, "sequence": None, "progress": {"current": -1, "total": -1},
        "sequences_version": 0,
    }


@pytest.mark.parametrize("call", ["execute", "attribute"])
def test_get_status_during_execution(status_manager, call):
    """Test the status reported while a sequence is executing, however it is called."""
    manager, recorder = status_manager
    if call == "execute":
        manager.execute("probe", steps=5)
    else:
        manager.probe(steps=5)

    assert recorder.statuses == [{
        "is_executing": True, "sequence": "probe", "progress": {"current": 1, "total": 5},
        "sequences_version": manager.sequences_version,
    }]
    status = manager.get_status()
    assert status["is_executing"] is False
    assert status["sequence"] is None


def test_get_status_progress_reset_on_execute(status_manager):
    """Test that progress from a previous execution is reset when a new one starts."""
    manager, recorder = status_manager
    manager.set_progress(7, 9)
    manager.execute("probe", steps=3)

    assert recorder.statuses[0]["progress"] == {"current": 1, "total": 3}


def test_get_status_cleared_after_failure(status_manager):
    """Test that the running sequence is cleared when a sequence raises an exception."""
    manager, _ = status_manager
    with pytest.raises(SequencerError):
        manager.execute("failing")

    status = manager.get_status()
    assert status["is_executing"] is False
    assert status["sequence"] is None
    assert status["progress"] == {"current": 2, "total": 4}


def test_get_status_is_json_serialisable(status_manager):
    """Test that the status can be serialised to JSON."""
    manager, _ = status_manager
    json.dumps(manager.get_status())


def test_sequences_version_changes_on_load_and_reload(status_manager, tmp_path):
    """Test that the sequences version changes when sequences are loaded or reloaded."""
    manager, _ = status_manager
    version = manager.sequences_version
    assert manager.get_status()["sequences_version"] == version

    manager.reload()
    assert manager.sequences_version > version
    version = manager.sequences_version

    other_path = tmp_path / "other_sequences.py"
    other_path.write_text("provides = ['other']\n\ndef other():\n    pass\n")
    manager.load(other_path)
    assert manager.sequences_version > version


def test_sequences_version_changes_on_failed_load(status_manager, tmp_path):
    """Test that the sequences version changes even if loading fails part-way."""
    manager, _ = status_manager
    version = manager.sequences_version
    bad_path = tmp_path / "bad_sequences.py"
    bad_path.write_text("provides = ['bad']\n\ndef bad(:\n")

    with pytest.raises(SequencerError):
        manager.load(bad_path)
    assert manager.sequences_version > version


def test_sequences_version_unchanged_on_execute(status_manager):
    """Test that executing a sequence does not change the sequences version."""
    manager, _ = status_manager
    version = manager.sequences_version
    manager.execute("probe", steps=2)
    assert manager.sequences_version == version
