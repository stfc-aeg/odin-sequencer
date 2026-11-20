"""Command sequence manager for ODIN control systems.

This module implements a command sequence manager for ODIN-based control systems. This allows
python scripts to be interactively loaded onto demand, resolve and dependencies between them
and make scripts functions available for use in a control system.

Tim Nicholls, UKRI STFC Detector Systems Software Group.
"""

import importlib.util
import inspect
import json
import sys
import os
import io

from pathlib import Path
from functools import partial
from inspect import signature
from .exceptions import SequencerError
from .watcher import FileWatcherFactory
from .sequence_logger import SequenceLogger

import logging

if sys.version_info < (3, 6, 0):  # pragma: no cover
    class ModuleNotFoundError(ImportError):  # pylint: disable=redefined-builtin
        """Derive ModuleNotFoundError exception for earlier python versions."""


class SequenceManager:
    """
    Command sequencer manager class.

    The class implements a command sequencer manager, which allows one or more command
    sequence modules, i.e. script files to be dynamically loaded and have their functions exposed
    to be executed as scripts.
    """

    def __init__(self, path_or_paths=None):
        """Initialise the command sequence manager.

        This method initialises the manager, optionally loading one or more command sequence
        module files as specified and resolving them for use.

        :param path_or_paths: path(s) to file module(s) to load
        """
        # Initialise empty data structures
        self.modules = {}
        self.requires = {}
        self.provides = {}
        self.sequence_modules = {}
        self.context = {}
        self.file_paths = {}
        self.module_watcher = None
        self.module_watching = False
        self.auto_reload = False
        self._start_hooks_called = False
        self.sequence_start_hooks = []
        self.loggers = []
        self._finish_hooks_called = False
        self.sequence_finish_hooks = []
        self._abort_sequence = False
        self._progress = {}
        self._is_executing = False
        self._current_sequence = None
        # Incremented whenever the loaded sequences may have changed, so that clients can tell
        # when cached sequence information needs to be refreshed
        self._sequences_version = 0

        self.reset_progress()

        # If one or more files have been specified, attempt to load and resolve them
        if path_or_paths:
            self.load(path_or_paths, False)
            self.resolve()

    def load(self, path_or_paths, resolve=True):
        """Load sequence module files into the manager.

        This method attempts to load the specified module file(s) into the manager, determine
        their required dependencies and what sequence functions they provide. If specified, the
        manager will then attempt to resolve all dependencies and make modules available. All
        module files in a directory are loaded if a path to a directory is specified.

        :param path_or_paths: names of file and directory paths to load. These can be of type
                                String or Path.
        :param resolve: resolve loaded modules if True (default true)
        """
        try:
            self._load(path_or_paths, resolve)
        finally:
            # Count every load, even one that fails part-way, since modules may have been added
            self._sequences_version += 1

    def _load(self, path_or_paths, resolve):
        """Load sequence module files into the manager, as described for load.

        :param path_or_paths: names of file and directory paths to load
        :param resolve: resolve loaded modules if True
        """
        if not isinstance(path_or_paths, list):
            path_or_paths = [path_or_paths]

        file_paths = []

        for path in path_or_paths:

            if not path:
                continue

            if not isinstance(path, Path):
                path = Path(path)

            # Determines if path points to a directory
            if path.suffix != '.py':
                # Retrieve and add all module file paths from the specified directory to the list
                file_paths.extend(self._retrieve_directory_files(path))
                continue

            file_paths.append(path)

        for file_path in file_paths:

            # Get the module name from the stem of the file
            module_name = file_path.stem

            # Create a module specification and attempt to load the module
            spec = importlib.util.spec_from_file_location(module_name, file_path)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except SyntaxError as import_error:
                raise SequencerError(
                    'Syntax error loading {}: {}'.format(file_path, import_error)
                )
            except (ModuleNotFoundError, ImportError) as import_error:
                raise SequencerError(
                    'Import error loading {}: {}'.format(file_path, import_error)
                )
            except FileNotFoundError:
                raise SequencerError(
                    'Sequence module file {} not found'.format(file_path)
                )

            # If the module declares which sequence functions it provides, use that, otherwise
            # assume that all functions are to be made available
            if hasattr(module, 'provides'):
                provides = module.provides
            else:
                provides = [name for name, _ in inspect.getmembers(module, inspect.isfunction)]

            sequences = {}
            for seq_name in provides:
                # Do not load the sequence if one with the same name has already been registered
                if (any(seq_name in val for val in self.provides.values()) or   # Other files
                        seq_name in sequences.keys()):                          # This file
                    raise SequencerError(
                        "Unable to load sequence '{}' from module '{}' as a sequence with the "
                        "same name has already being registered".format(seq_name, module_name)
                    )

                # Set the provided functions as attributes of this manager, so they are available
                # to be used by calling code. A reference to a partial function is set which calls
                # the execute function instead of the sequence function directly. This ensures
                # that modules get reloaded when auto reloading is enabled and the functions
                # are directly executed as callable functions from the manager itself.
                try:
                    seq_alias = seq_name + '_'
                    seq = getattr(module, seq_name)
                    setattr(self, seq_alias, seq)
                    setattr(self, seq_name, partial(self.execute, seq_alias))
                except AttributeError:
                    raise SequencerError(
                        "{} does not implement {} listed in its provided sequences".format(
                            module_name, seq_name)
                    )

                # Extract information about the sequence parameters
                seq_params = seq_params = signature(seq).parameters.values()
                self._validate_sequence_parameters(seq_name, seq_params)
                sequences[seq_name] = self._build_sequence_parameter_info(seq_params)

            # If the module declares what dependencies it requires, use that, otherwise assume there
            # are none
            if hasattr(module, 'requires'):
                requires = module.requires
            else:
                requires = []

            # Set the manager context as an attribute of the module to allow access to external
            # functionality
            setattr(module, 'get_context', self._get_context)
            setattr(module, 'abort_sequence', lambda: self._abort_sequence)
            setattr(module, 'set_progress', self.set_progress)

            # Add the module information to the manager
            self.modules[module_name] = module
            self.provides[module_name] = provides
            self.requires[module_name] = requires
            self.sequence_modules[module_name] = sequences
            self.file_paths[module_name] = file_path

            # Add the module to the watch list if module watching is enabled
            if self.module_watching and self.module_watcher:
                self.module_watcher.add_watch(file_path)

        # If requested, resolve dependencies for currently loaded modules
        if resolve:
            self.resolve()

    def _validate_sequence_parameters(self, seq_name, seq_params):
        """ Validate the parameter(s) of a sequence.

        This method validates the parameters of a sequence, if it has any, by checking whether
        they have a default value. It does additional validation if the parameter is of type
        list. It raises an exception if no default value is provided for the parameter or if
        it is None.

        :param seq_name: the name of the sequence whose parameters are validated
        :param seq_params: list of sequence paramaters that need to be validated
        """
        for param in seq_params:
            if param.default is inspect.Parameter.empty or param.default is None:
                raise SequencerError(
                    "'{}' parameter in '{}' sequence does not have a default value".format(
                        param.name, seq_name)
                )

            if type(param.default).__name__ == 'list':
                self._validate_list_parameter(seq_name, param)

    def _validate_list_parameter(self, seq_name, param):
        """ Validate a list parameter of a sequence.

        This method validates a list parameter of a sequence and ensures that it is not empty,
        does not contain a list element or elements of different types. It raises exceptions if
        any of these validations fail.

        :param param: the list parameter that needs to be validated
        :param seq_name: the name of the sequence to which the list parameter belongs to
        """
        if len(param.default) == 0:
            raise SequencerError(
                "'{}' list parameter in '{}' sequence is empty".format(param.name, seq_name)
            )

        if any(isinstance(element, list) for element in param.default):
            raise SequencerError(
                "'{}' list parameter in '{}' sequence contains a list element".format(
                    param.name, seq_name
                )
            )

        if not self._is_list_homogeneous(param.default):
            raise SequencerError(
                "'{}' list parameter in '{}' sequence contains elements of different "
                "types".format(param.name, seq_name)
            )

    @staticmethod
    def _is_list_homogeneous(list_val):
        """ This method checks whether the elements in a list are of the same type.

        param list_val: the list that needs to be checked
        :return: True if the list are of the same type, otherwise False
        """
        return not any(not type(element) == type(list_val[0]) for element in list_val)

    def _build_sequence_parameter_info(self, params):
        """This method builds a dictionary that contains the parameter names that a sequence
        accepts, with their type, default, and current value.
        The current value is implemented with a lambda function to make it settable with typical
        ParameterTree type handling.

        :param params: the parameter(s) to extract and build information for
        :return: a dictionary with information about the parameters that the sequence accepts
        """        
        sequence_info = {}

        for param in params:
            param_info = {
                "value": param.default,
                "default": param.default,
                "type": self._get_parameter_type(param.default)
            }
            sequence_info[param.name] = {
                "value": (
                    lambda p=param_info: p["value"],
                    partial(self._set_sequence_param_value, param_info)
                ),
                "default": param_info["default"],
                "type": param_info["type"]
            }

        return sequence_info

    def _set_sequence_param_value(self, param_info, value):
        """This method sets the value of a sequence parameter in the tree."""
        if self._is_executing:
            raise SequencerError(
                "Cannot set parameter value while sequence is executing"
            )
        param_info["value"] = value

    @staticmethod
    def _get_parameter_type(param_default_val):
        param_type = type(param_default_val).__name__
        if param_type == 'list' and param_default_val:
            param_type = 'list-{}'.format(type(param_default_val[0]).__name__)

        return param_type

    def reload(self, file_paths=None, module_names=None, resolve=True):
        """Reload currently loaded modules.

        This method attempts to reload all or specific sequence modules currently loaded
        into the manager. It does this by manually unloading all sequence modules and then
        loading them again and resolving their dependencies.

        :param module_names: module name(s) that require reloading (default: None)
        :param file_paths: path(s) to sequence module file(s) that require reloading (default: None)
        :param resolve: resolve loaded modules if True (default: true)
        """

        if file_paths:
            if not isinstance(file_paths, list):
                file_paths = [file_paths]

            for i, file_path in enumerate(file_paths):
                if not isinstance(file_path, Path):
                    file_path = Path(file_path)

                if file_path.stem not in self.modules:
                    raise SequencerError(
                        'Cannot reload file {} as it is not loaded into the manager'.format(
                            file_path)
                    )

                file_paths[i] = file_path

        if module_names:
            if not isinstance(module_names, list):
                module_names = [module_names]

            for module_name in module_names:
                if module_name not in self.modules:
                    raise SequencerError(
                        'Cannot reload module {} as it is not loaded into the manager'.format(
                            module_name)
                    )

                if file_paths is None:
                    file_paths = []

                file_paths.append(self.file_paths[module_name])

        if module_names is None and file_paths is None:
            file_paths = list(self.file_paths.values())

        if self.module_watching:
            self.module_watcher.remove_watch(file_paths)
        self._unload([file_path.stem for file_path in file_paths])

        self.load(file_paths, resolve)

    def _unload(self, module_names):
        """ This method unloads the specified modules by deleting them from the manager.

        :param: module_names: loaded modules that require unloading
        """

        for name in module_names:
            try:
                # The byte-compiled file associated to the module must be deleted
                # to ensure that the modified version of the module file is loaded
                os.remove(importlib.util.cache_from_source(self.file_paths[name]))
            except (FileNotFoundError, OSError):
                pass

            for provided in self.provides[name]:
                delattr(self, provided)

            del self.modules[name]
            del self.provides[name]
            del self.requires[name]
            del self.sequence_modules[name]
            del self.file_paths[name]

        self._sequences_version += 1

    def enable_module_watching(self):
        """ Enable watching for modifications in all modules that are currently loaded in the
        manager.

        This method enables watching for modifications in all the modules that are loaded in the
        manager. A module watcher is created using the factory class and the paths to all the
        loaded modules are passed to it so that it can watch the modules and detect any
        modifications. The watcher is re-enabled and the already created module watcher is reused
        if the watcher is disabled but was previously enabled. Exceptions are raised if enabling of
        module watching is attempted while enabled, or disabling while disabled.
        """
        if not self.modules:
            raise SequencerError('Cannot enable module watching when no modules are loaded')

        if not self.module_watcher:
            self.module_watcher = FileWatcherFactory.create_file_watcher(
                path_or_paths=list(self.file_paths.values()))
        else:
            self.module_watcher.add_watch(list(self.file_paths.values()))
            try:
                self.module_watcher.run()
            except SequencerError:
                raise SequencerError('Module watching has already been enabled')

        self.module_watching = True

    def disable_module_watching(self):
        """ Disable the module watcher for all modules that are currently loaded in the manager.

        This method disables the watcher so that it will no longer watch for modifications in
        all the modules that are currently loaded in the manager. An exception is raised if
        disabling of the watcher is attempted while it is disabled or while it has not been
        instantiated at all.
        """
        try:
            self.module_watcher.stop()
            self.module_watching = False
        except (AttributeError, SequencerError):
            raise SequencerError(
                'Module watching cannot be disabled as it has not been enabled')

    def module_modifications_detected(self):
        """ Check if modifications of modules were detected or not.

        :return: True if modifications were detected, otherwise False
        """
        try:
            return not self.module_watcher.modified_files_queue.empty()
        except AttributeError:
            raise SequencerError('Cannot check if modifications were detected because a ' +
                                       'module watcher has not been created')

    def get_modified_module_paths(self):
        """ Get a list of paths of the modules that were modified.

        :return: a list of paths to the modified modules
        """
        if not self.module_watcher:
            raise SequencerError('Cannot get modified module paths because a module ' +
                                       'watcher has not been created')

        paths = []
        while not self.module_watcher.modified_files_queue.empty():
            path = self.module_watcher.modified_files_queue.get()
            paths.append(path)

        return paths

    def set_auto_reload(self, enabled=True):
        """ Disable/ enable auto reloading of modules currently loaded in the manager.

        This method disables/ enables auto reloading of all the modules that are
        currently loaded in the manager. The auto reloading is not done automatically,
        but rather on demand inside the execute function before a sequence is executed.

        :param enabled: Enables auto reload if True, or disables it otherwise (default True)
        """

        if enabled:
            if self.auto_reload:
                raise SequencerError('Auto reloading has already been enabled')

            if not self.module_watching:
                try:
                    self.enable_module_watching()
                except SequencerError as error:
                    raise SequencerError(
                        'Cannot enable auto reloading due to: {}'.format(error))
        else:
            if not self.auto_reload:
                raise SequencerError(
                    'Auto reloading cannot be disabled as it has not been enabled')

        self.auto_reload = enabled

    @staticmethod
    def _retrieve_directory_files(directory_path):
        """Retrieve paths to all sequence files in a directory.

        This method retrieves the paths to all the sequence files that are stored
        in a given directory. If the given directory does not exits, an exception
        is raised. Once retrieved, the paths are stored and returned as a list.

        :param directory_path: path to directory from which to retrieve paths to sequence files
        :return: a list of Path objects to all sequence files
        """

        if not directory_path.exists():
            # Raise an excpetion if the given directory does not exist
            raise SequencerError(
                'Sequence directory {} not found'.format(directory_path)
            )

        return list(directory_path.glob('*.py'))

    def resolve(self):
        """Resolve dependencies for currently loaded modules.

        This method resolves required dependencies for currently loaded modules. If a
        required dependency is missing, an exception is raised. Once resolved, the sequence
        functions provided by required modules are exposed to other modules as necessary.
        """
        # Build the set of dependencies required across all loaded modules
        dependencies = set()
        for reqs in self.requires.values():
            dependencies.update(reqs)

        # Calculate if any dependencies are missing - if so, raise an exception.
        missing = dependencies - set(self.modules.keys())
        if missing:
            raise SequencerError(
                'Failed to resolve required command sequence modules (missing: {})'.format(
                    ','.join(missing)
                )
            )

        # Iterate over loaded modules, injecting the functions provided by required dependencies
        # into each module to make available for use in sequence functions
        for name, module in self.modules.items():
            for required in self.requires[name]:
                for provided in self.provides[required]:
                    setattr(module, provided, getattr(self.modules[required], provided))

            # Add a print attribute to each module, linking the log_message function to get
            # called when the print statement is called in any of the loaded module sequences.
            # Doing this allows the log_message function to intercept and pass the print messages
            # to an external logging function.
            setattr(module, 'print', self.print_message)
            setattr(module, 'log', SequenceLogger(self.log_message))

    def print_message(self, *args, **kwargs):
        """Log message passed to the print statement in the loaded module sequences.

        This method is injected into loaded sequence module as the print function and replicates
        default print functionality, allowing for the same formatting of strings. Messages are
        formatted and logged with all registered loggers.
        :param args: message components to be formatted and logged
        :param kwargs: additional keyword arguments to be passed to the print function
        """
        with io.StringIO() as buf:
            print(*args, **kwargs, file=buf)
            message = buf.getvalue().strip()

        self.log_message(message, level=None)


    def log_message(self, message, level):
        """Process messages passed to the print or log statements in the loaded module sequences.

        This method intercepts a string message from print or log, and passes it with a level on to
        any registered loggers. There is a minimum of one logger, from the sequencer manager.
        Messages passed in via print have None as the level.

        :param message: message to be logged
        :param level: level of the log e.g.: debug, info, warning, error, None
        """
        if self.loggers:
            for logger in self.loggers:
                logger(message, level)

    def register_logger(self, logging_func):
        """Register an external logging function.

        This method allows an external logging function to be registered so that the log_message
        function can pass the print messages to it.

        :param logging_func: the logging function to register
        """
        self.loggers.append(logging_func)

    def register_sequence_start_hook(self, start_func):
        """Register a function to be called when a sequence is executed.

        This method allows an external execution function to be registered so that the execute
        function can call it before beginning the sequence.
        Any args, kwargs, and function name will be passed to the hook function.

        :param start_func: the start function to register
        """
        self.sequence_start_hooks.append(start_func)

    def register_sequence_finish_hook(self, end_func):
        """Register a function to be called after a sequence is executed.

        This method allows an external excecution function to be registered so that the execute
        function can call it once the sequence is complete, in the finally clause.

        :param end_func: the end function to register
        """
        self.sequence_finish_hooks.append(end_func)

    def _auto_reload_modified_modules(self):
        """Reload any modified sequence modules if auto reloading is enabled."""
        if self.auto_reload and self.module_modifications_detected():
            modified_module_paths = self.get_modified_module_paths()
            if modified_module_paths:
                self.reload(modified_module_paths)

    def execute(self, sequence_name, *args, **kwargs):
        """Execute a command sequence.

        This method is a convenience for executing a loaded command sequence function, passing
        on positional and keyword arguments as appropriate. If the sequence function does not
        exist in the manager, an exception is raised. Note also that loaded sequence functions
        can be executed directly as callable attributes of the manager itself. Before calling
        the module, this method will also attempt to reload any modules that require reloading
        only if auto reloading is enabled.

        :param sequence_name: name of the loaded sequence function to execute
        :param *args: variable list of positional arguments to pass to function
        :param *kwargs: variable list of keyword arguments to pass to function
        :return: return value of called function
        """
        self._auto_reload_modified_modules()

        if not hasattr(self, sequence_name):
            raise  SequencerError(
                'Missing command sequence: {}'.format(sequence_name)
            )
        # At new execution, end hooks should be reset
        self._finish_hooks_called = False

        if self.sequence_start_hooks and not self._start_hooks_called:
            self._start_hooks_called = True
            for hook in self.sequence_start_hooks:
                hook(sequence_name, args, kwargs)

        # Sequences called as attributes of the manager re-enter this method via a partial alias,
        # so only the outermost call records the running sequence and resets progress
        outermost = not self._is_executing
        if outermost:
            self._current_sequence = sequence_name
            self.reset_progress()

        try:
            self._is_executing = True
            return getattr(self, sequence_name)(*args, **kwargs)
        except SequencerError as error:
            raise error
        except:
            raise SequencerError(sys.exc_info()[1])
        finally:
            self._is_executing = False
            if outermost:
                self._current_sequence = None
            self._start_hooks_called = False
            if self.sequence_finish_hooks and not self._finish_hooks_called:
                self._finish_hooks_called = True
                for hook in self.sequence_finish_hooks:
                    hook(sequence_name, args, kwargs)

    def add_context(self, name, obj):
        """Add an object to the manager context.

        This method adds the specified object to the manager's context dictionary. This is
        intended to allow sequence functions controlled access to specific runtime features,
        objects or functions of the enclosing application without explicit importing of complex
        dependencies.

        :param name: name of the object to be added to the context
        :param obj: object to be added to the context
        """
        self.context[name] = obj

    def _get_context(self, name):
        """Get the named object from the manager context.

        This private method is bound into loaded sequence modules to allow access to named objects
        in the manager context from sequence modules.

        :param name: name of the object to access from the context
        :return: the named object
        """
        if name not in self.context:
            raise SequencerError('Manager context does not contain {}'.format(name))

        return self.context[name]

    @staticmethod
    def _json_safe(value):
        """Return a value unchanged if it is JSON-serialisable, otherwise its repr.

        :param value: the value to check
        :return: the value, or its string representation if it cannot be serialised to JSON
        """
        try:
            json.dumps(value)
            return value
        except (TypeError, ValueError):
            return repr(value)

    def _build_callable_param_info(self, func):
        """Build JSON-serialisable information about the parameters of a callable.

        This method inspects the signature of a callable and returns a dictionary describing each
        of its parameters: its kind, whether it is required, its type (from the annotation if
        present, otherwise inferred from the default value) and its default value if it has one.

        :param func: the callable to inspect
        :return: dictionary of the form {param: {"kind", "required", "type"[, "default"]}}, or
                 an empty dictionary if the signature of the callable cannot be determined
        """
        try:
            params = signature(func).parameters.values()
        except (ValueError, TypeError):
            return {}

        empty = inspect.Parameter.empty
        variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)

        param_info = {}
        for param in params:
            if param.annotation is not empty:
                if isinstance(param.annotation, type):
                    param_type = param.annotation.__name__
                else:
                    param_type = str(param.annotation)
            elif param.default is not empty:
                param_type = self._get_parameter_type(param.default)
            else:
                param_type = None

            info = {
                "kind": param.kind.name.lower(),
                "required": param.default is empty and param.kind not in variadic,
                "type": param_type,
            }
            if param.default is not empty:
                info["default"] = self._json_safe(param.default)

            param_info[param.name] = info

        return param_info

    def get_sequence_info(self):
        """Get JSON-serialisable information about the loaded sequences.

        This method returns a dictionary describing the sequences provided by each loaded module,
        including the docstring of each sequence and the kind, type and default value of each of
        its parameters.

        :return: dictionary of the form {module: {sequence: {"doc": str, "params": {...}}}}
        """
        sequence_info = {}

        for module_name, provides in self.provides.items():
            module = self.modules[module_name]
            module_info = {}
            for seq_name in provides:
                seq_func = getattr(module, seq_name)
                module_info[seq_name] = {
                    "doc": inspect.getdoc(seq_func) or "",
                    "params": self._build_callable_param_info(seq_func),
                }
            sequence_info[module_name] = module_info

        return sequence_info

    def get_context_info(self):
        """Get JSON-serialisable information about the objects in the manager context.

        This method returns a dictionary describing each object in the manager context, including
        its type, docstring and the signature, docstring and parameters of each of its public
        methods. Parameters are described in the same form as for get_sequence_info.

        :return: dictionary of the form {context: {"type": str, "doc": str, "methods": {...}}}
        """
        context_info = {}

        for name, obj in self.context.items():
            methods = {}
            for method_name in dir(obj):
                if method_name.startswith('_'):
                    continue
                # Inspect attributes statically first so that properties are not evaluated, since
                # context objects may perform side effects (e.g. hardware access) in getters
                try:
                    static_attr = inspect.getattr_static(obj, method_name)
                except AttributeError:
                    continue
                is_method = callable(static_attr) or isinstance(
                    static_attr, (staticmethod, classmethod)
                )
                if not is_method:
                    continue
                method = getattr(obj, method_name)
                try:
                    method_signature = str(signature(method))
                except (ValueError, TypeError):
                    method_signature = "(...)"
                methods[method_name] = {
                    "signature": method_signature,
                    "doc": inspect.getdoc(method) or "",
                    "params": self._build_callable_param_info(method),
                }

            context_info[name] = {
                "type": type(obj).__name__,
                "doc": inspect.getdoc(obj) or "",
                "methods": methods,
            }

        return context_info

    def __getattr__(self, name):
        """Solves the problem with AttributeError being raised when a newly added module sequence
        is programmatically called while auto-reload is enabled.

        If a new sequence is added to a module while the auto-reload is enabled, an attribute
        of that sequence will not be added to the manager until the reload logic is not executed
        in the execute function. As a result, programmatically calling the attribute for that
        sequence raises AttributeError. By deafult __getattr__ is called whenever a missing
        attribute is called, therefore the logic here attempts to reload modules that require
        reloading. AttributeError is raised if the sequence attribute does not exist after
        reloading is attempted.

        :param name: name of the missing attribute
        """
        if self.auto_reload and self.module_modifications_detected():
            modified_module_paths = self.get_modified_module_paths()
            if modified_module_paths:
                self.reload(modified_module_paths)

        if not any(name in val for val in self.provides.values()):
            raise AttributeError("Manager has no attribute '{}'".format(name))

        return getattr(self, name)

    @property
    def abort_sequence(self):
        """Get the value of the abort_sequence flag.

        This property method returns the value of the abort sequence flag, which is exposed
        as a function to all loaded sequence modules. Testing the value of this flag allows
        sequences to abort operation (e.g. break out of a loop) when requested by the user.

        :return: boolean flag, true if a sequence abort has been requested
        """
        return self._abort_sequence

    @abort_sequence.setter
    def abort_sequence(self, abort):
        """Set the value of the abort_sequence flag.

        This setter sets the value of the abort sequence flag, which is exposed as a function to all
        loaded sequence modules. This setter is typically called under user request via the
        command sequencer API or user interface.

        :param abort: boolean abort flag, set to true to abort sequence
        """
        self._abort_sequence = abort

    def get_status(self):
        """Get JSON-serialisable information about the current execution status.

        :return: dictionary containing the execution state, the name of the running sequence (or
                 None), the current and total steps of its progress (both -1 if the
                 sequence has not reported any progress) and the sequences version, which
                 changes whenever the loaded sequences may have changed (e.g. on reload)
        """
        sequence = self._current_sequence
        # Sequences executed as attributes of the manager are run via an alias with a trailing
        # underscore; report the name the sequence was loaded with
        if sequence and sequence.endswith('_') and hasattr(self, sequence[:-1]):
            sequence = sequence[:-1]

        return {
            "is_executing": self._is_executing,
            "sequence": sequence,
            "progress": dict(self._progress),
            "sequences_version": self._sequences_version,
        }

    @property
    def sequences_version(self):
        """Get the sequences version, which changes whenever the loaded sequences may change.

        :return: the sequences version
        """
        return self._sequences_version

    @property
    def is_executing(self):
        """Get the current sequence execution status.

        This property method returns the current sequence execution status.

        :return: boolean execution status
        """
        return self._is_executing

    @property
    def progress(self):
        """Get the current sequence execution progress.

        This propery method returns the sequence progress data as a dictionary, populated with
        current and total sequence steps. This is used by the command sequencer, API and user
        interface to report current progress to the user.

        :return: dict of current and total steps in progress of a sequence
        """
        return self._progress

    def set_progress(self, current, total):
        """Set the current sequence execution progress.

        This propery method set the progress of the current sequence as current and total steps. It
        is exposed as a function to all sequence modules, allowing long-running sequences to report
        their progress through loops.

        :param current: current step
        :param total: total steps in sequence
        """
        self._progress["current"] = current
        self._progress["total"] = total

    def reset_progress(self):
        """Reset the current sequence execution progress.

        This method resets the sequence execution progress to default values. This is typically
        called by the commands sequencer before execution. If a sequence then fails to report its
        progress these values remain unchanged and can be handlede accordingly by any UI.
        """
        self._progress["current"] = -1
        self._progress["total"] = -1
