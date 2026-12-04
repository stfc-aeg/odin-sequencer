"""SequencerController module

Module which facilitates communication to the command sequencer manager.

Viktor Bozhinov, STFC.
"""

import logging
import threading
import time

from collections import deque
from datetime import datetime
from odin_sequencer import SequenceManager, SequencerError
from odin_control.adapters.parameter_tree import ParameterTree, ParameterTreeError


class SequencerController:
    """SequencerController object representing the command sequencer manager.

    Facilitates communcation to the command sequence manager.
    """

    def __init__(self, options):
        """Initialise the SequencerController object.

        This constructor initialises the SequencerController object, creating a command
        sequencer manager, and building a parameter tree for it which allows clients
        to communicate with the manager.
        """

        self.initial_path_or_paths = options.get("sequence_location")

        self.detect_module_modifications = False
        self.reload = False
        self.module_reload_failed = False
        self.reload_status_msg = ""
        self.execute_seq_name = ""
        self.process_tasks = []
        self.process_group_tasks = {}
        self.log_messages = []
        self.last_message_timestamp = ""
        self.thread = None
        self.process_monitor_thread = None

        self.log_messages_deque = deque(maxlen=250)
        self.path_or_paths = []
        self.sequence_modules = {}

        self.manager = SequenceManager()
        self.manager.register_logger(self.log)
        self.manager_initialised = False
        self._initialise_manager()

        self.rpc_server = None
        if options.get("enable_rpc", False):
            try:
                from odin_sequencer.rpc.server import RpcServer
            # The RPC subpackage uses syntax that needs Python 3.10, so on older versions it
            # fails to compile, rather than to import
            except (ImportError, SyntaxError):
                logging.error(
                    "Unable to start RPC server: it requires Python 3.10 or later and the "
                    "odin-sequencer[rpc] extra to be installed"
                )
            else:
                rpc_options = {k: v for k, v in options.items() if k.startswith("rpc_")}
                self.rpc_server = RpcServer(self, self.manager, rpc_options)

        self.param_tree = self._build_param_tree()

    def cleanup(self, abort_timeout=10.0):
        """Clean up the controller when the sequencer is shut down.

        This is called by the adapter when the odin-control server shuts down. If a sequence is
        executing, it is asked to abort and given up to abort_timeout seconds to stop, so that it
        is not left running without any way to control it. Sequences only stop at points where
        they check for an abort request; one still running after the timeout is terminated when
        the process exits. The RPC server, if enabled, is then closed.

        :param abort_timeout: maximum time in seconds to wait for an executing sequence to stop
        """
        if self.manager.is_executing:
            logging.info("Sequencer shutting down, aborting the executing sequence")
            self.manager.abort_sequence = True
            deadline = time.monotonic() + abort_timeout
            while self.manager.is_executing and time.monotonic() < deadline:
                time.sleep(0.05)
            if self.manager.is_executing:
                logging.warning(
                    "Executing sequence did not stop within %g seconds of an abort request and "
                    "will be terminated", abort_timeout
                )
            else:
                logging.info("Executing sequence aborted")
            self.manager.abort_sequence = False

        if self.rpc_server is not None:
            self.rpc_server.close()

    def _initialise_manager(self, raise_on_error=False):
        """Initialises the command sequence manager and sets up paramters accordingly. This is
        called during initialisation of the SequencerController or subsequently on reload if the
        manager has not been correctly initialised before. This allows the SequencerController to
        instantiate a valid manager even if there are errors in the sequences.
        """

        try:
            self.manager.load(self.initial_path_or_paths)
            self.manager.resolve()
            # path_or_paths needed for when some modules fail to reload
            self.path_or_paths = list(self.manager.file_paths.values())
            self.sequence_modules = self.manager.sequence_modules
            self.manager_initialised = True
        except SequencerError as e:
            err_msg = "Failed to load command sequence manager: {}".format(e)
            self.log(err_msg, level="error")
            logging.error(err_msg)
            if raise_on_error:
                raise SequencerError(err_msg)

    def _build_param_tree(self):
        """Builds the parameter tree and as well as being called in the constructor, it is
        also called in set_reload so that the the parameter tree can get updated regardless
        of the outcome of the reloading process (i.e. adding information about any new sequences
        that were added in the loaded module or vice versa).
        """

        return ParameterTree(
            {
                "sequence_modules": self.sequence_modules,
                "detect_module_modifications": (
                    lambda: self.detect_module_modifications,
                    self.set_detect_module_modifications,
                ),
                "module_modifications_detected": (self.module_modifications_detected, None),
                "reload": {
                    "execute": (lambda: self.reload, self.set_reload),
                    "success": (lambda: not self.module_reload_failed, None),
                    "status": (lambda: self.reload_status_msg, None)
                },
                "execute": (lambda: self.execute_seq_name, self.execute_sequence),
                "is_executing": (lambda: self.manager.is_executing, None),
                "execution_progress": (lambda: self.manager.progress, None),
                "abort": (None, self.abort_sequence),
                "is_aborting": (lambda: self.manager.abort_sequence, None),
                "process_tasks": (lambda: self.process_tasks, None),
                "log_messages": (lambda: self.log_messages, None),
                "last_message_timestamp": (
                    lambda: self.last_message_timestamp,
                    self.get_log_messages,
                ),
            }
        )

    def get(self, path, kwargs=None):
        """Get parameters from the underlying parameter tree.

        This method simply wraps underlying ParameterTree method so that an exceptions can be
        re-raised with an appropriate SequencerError.

        :param path: path of parameter tree to get
        :returns: parameter tree at that path as a dictionary
        """
        if path == "log_messages":
            # Use query parameter if present
            timestamp = kwargs.get("last_message_timestamp", [""])[0] if kwargs else ""
            return self.get_log_messages(timestamp)

        try:
            return self.param_tree.get(path)
        except ParameterTreeError as error:
            raise SequencerError(error)

    def set(self, path, data):
        """Set parameter in the parameter tree.

        This method simply wraps underlying ParameterTree method so that an exceptions can be
        re-raised with an appropriate SequencerError.

        :param path: path of parameter tree to set values for
        :param data: dictionary of new data values to set in the parameter tree
        """
        try:
            self.param_tree.set(path, data)
        except ParameterTreeError as error:
            self.log(str(error), level="error")
            raise SequencerError(error)

    def set_detect_module_modifications(self, detect_module_modifications):
        """Enable/ disable detect module modifications.

        This method enables or disables the detect module modifications process based on the bool
        value that is passed to it. Exceptions are raised if True is passed while the detect module
        modifications process is enabled, or False is passed while the detect module modifications
        process is disabled.

        :param detect_module_modifications
        """
        if detect_module_modifications:
            try:
                self.manager.enable_module_watching()
            except SequencerError as error:
                raise SequencerError(
                    "A problem occurred while trying to start the "
                    + "Detect Modifications process: {}".format(error)
                )
        else:
            try:
                self.manager.disable_module_watching()
            except SequencerError as error:
                raise SequencerError(
                    "A problem occurred while trying to stop the "
                    + "Detect Modifications process: {}".format(error)
                )

        self.detect_module_modifications = detect_module_modifications

    def module_modifications_detected(self):
        """Check whether module modifications were detected.

        This method checks if module modifications were detected only if the the detect module
        modifications process is enabled.

        :return: False if the detect module modifications process is not enabled or not module
                modifications were detected, otherwise True
        """
        if self.detect_module_modifications is False:
            return False

        return self.manager.module_modifications_detected()

    def set_reload(self, reload):
        """This method attempts to start the reloading process if True is passed to it. It takes
        different routes depending on different states. If the manager has not yet been correctly
        initialised, that is attemped first. Otherwise, if module modifications process is enabled,
        it reloads the loaded modules that get modified during the process, otherwise it reloads
        all the loaded modules. An exception is raised if a problem occurs during the reloading
        process and sets module_reload_failed to True. The _build_param_tree is called regardless
        of the outcome of the reloading process. Exceptions are also raised if there are no
        modules loaded in the manager or a sequence is being executed.
        """

        if not self.manager_initialised:
            self._initialise_manager(True)
            self.param_tree = self._build_param_tree()
            return

        sequence_modules = self.param_tree.get("sequence_modules")

        if not sequence_modules:
            raise SequencerError(
                "Cannot start the reloading process as there are no sequence modules loaded"
            )

        if self.manager.is_executing:
            raise SequencerError(
                "Cannot start the reloading process while a sequence is being executed"
            )

        if reload:
            try:
                if self.module_reload_failed:
                    self._load_failed_modules()
                else:
                    self._reload()
                # Resolving at the end to avoid dependency issues
                self.manager.resolve()
                self.module_reload_failed = False
                self.reload_status_msg = "Modules successfully reloaded!"
            except SequencerError as error:
                self.module_reload_failed = True
                self.reload_status_msg = f"A problem occurred during the reloading process: {error}"
                logging.error(
                    self.reload_status_msg
                )
            finally:
                self.param_tree = self._build_param_tree()

    def _reload(self):
        """This method reloads the loaded modules that get modified during the detect module
        modifications process (if enabled), otherwise it reloads all the loaded modules.
        """
        modified_module_paths = None

        if self.detect_module_modifications and self.module_modifications_detected():
            modified_module_paths = self.manager.get_modified_module_paths()

        # All modules are reloaded when manager's reload receives None for the file_paths arg
        self.manager.reload(file_paths=modified_module_paths, resolve=False)

    def _load_failed_modules(self):
        """This method attempts to load the modules that failed to previously reload

        If module_reload_failed is True, next time the set_reload method is called, this method
        will take all the module paths from path_or_paths (contains all module paths that were
        initially loaded into the manager), compares them against the manager's path_or_paths
        (contains all module paths that are currently loaded) and attempt to load the ones that
        are missing. It also attempts to reload any loaded modules that were modified.
        """
        for path in self.path_or_paths:
            if path not in self.manager.file_paths.values():
                self.manager.load(path_or_paths=path, resolve=False)

        # Reload any modules that were modified during the above load process
        if self.module_modifications_detected():
            self._reload()

    def execute_sequence(self, seq_name):
        """Attempt to execute the passed sequence.

        This method attempts to execute passed sequence name. Before doing that, it will check if
        the sequence is loaded and will raise an exception if it is not. If it is, it will get
        the parameter values that were set for that sequence from the parameter tree (only if the
        sequence has parameters). The execution happens on a separate thread so that the main thread
        does not get blocked if the sequence takes a long time to execute.Exceptions are raised if
        the method is called while the reloading process is in progress or a sequence is being
        executed.
        """
        if self.manager.is_executing:
            raise SequencerError(
                "Cannot execute command sequence while another one is being executed"
            )

        if self.reload:
            raise SequencerError(
                "Cannot execute command sequence while the reloading process is in progress"
            )

        sequence_modules = self.param_tree.get("sequence_modules")
        if not any(seq_name in seq_module for seq_module in sequence_modules.values()):
            raise SequencerError("Missing command sequence: {}".format(seq_name))

        (seq_mod, seq) = next(
            (
                (mod_name, seq_module[seq_name])
                for (mod_name, seq_module) in sequence_modules.items()
                if seq_name in seq_module
            ),
            None,
        )

        kwargs = self._get_seq_param_values(seq)
        self.manager.reset_progress()
        self.execute_seq_name = seq_mod + "/" + seq_name
        # Use a daemon thread so that a running sequence cannot prevent the sequencer from shutting
        # down; sequences are asked to abort when the controller is cleaned up
        self.thread = threading.Thread(
            target=self._execute, args=(seq_name,), kwargs=kwargs, daemon=True
        )
        self.thread.start()

    def _execute(self, seq_name, **kwargs):
        try:
            self.manager.execute(seq_name, **kwargs)
        except SequencerError as error:
            self.manager.log_message('Execution error: {}: {}'.format(seq_name, error), level="error")
            logging.error("Sequence execution error: {}: {}".format(seq_name, error))
        finally:
            self.execute_seq_name = ""
            if self.manager.abort_sequence:
                self.manager.log_message(
                    'Execution of sequence "{}" aborted'.format(seq_name), level="warning"
                )
                logging.info("Execution of sequence {} aborted".format(seq_name))
                self.manager.abort_sequence = False

    def abort_sequence(self, abort):
        if abort and not self.manager.is_executing:
            raise SequencerError("Cannot abort when no sequence is executing")

        logging.debug("Aborting sequence with value {}".format(abort))
        self.manager.abort_sequence = abort

    def start_process_task(self, task_uuid):
        """Add task uuid to the process_tasks list"""
        self.process_tasks.append(task_uuid)

    def finish_process_task(self, task_uuid):
        """Remove task uuid from the process_tasks list"""
        try:
            self.process_tasks.remove(task_uuid)
        except ValueError as error:
            raise SequencerError(
                "Empty process task list while trying to remove {}".format(task_uuid)
            )

    def start_process_group_task(self, task_uuid, group_uuid):
        """
        Add task uuid to the process_group_tasks dictionary if it's the first group task
        add the group uuid to the process_tasks list
        """
        if group_uuid in self.process_group_tasks.keys():
            self.process_group_tasks[group_uuid].append(task_uuid)
            return False
        else:
            self.process_group_tasks[group_uuid] = [task_uuid]
            return True

    def finish_process_group_task(self, task_uuid, group_uuid):
        """
        Remove task uuid from the process_group_tasks dictionary if it's the last group task
        remove the group uuid from the process_tasks list
        """
        try:
            if len(self.process_group_tasks[group_uuid]) > 1:
                self.process_group_tasks[group_uuid].remove(task_uuid)
                return False
            else:
                self.process_group_tasks.pop(group_uuid)
                return True
        except ValueError as error:
            raise SequencerError('Empty process task list while trying to remove group {} and task {}'.format(group_uuid, task_uuid))

    def log(self, message, level):
        """This method is registered as a logger with the manager. Doing this results
        in all the print or log messages in the loaded sequences to be passed to this method. The method
        intercepts each print/log message, adds a timestamp to it and puts it onto the deque.
        The method also supports a level argument to specify a log level.
        """
        timestamp = datetime.now()

        # Default level and ensuring type safety
        level = str(level) if level else "info"
        if not isinstance(message, str):
            message = str(message)
        self.log_messages_deque.append((timestamp, message, level))

    def get_log_messages(self, last_message_timestamp):
        """This method gets the log messages that are appended to the log message deque by the
        log function, and adds them to the log_messages variable. If a last message timestamp is
        provided, it will only get the subsequent log messages if there are any, otherwise it will
        get all of the messages from the deque.
        """
        logs = []
        if last_message_timestamp:
            self.last_message_timestamp = last_message_timestamp
            last_message_timestamp = datetime.strptime(last_message_timestamp,
                                                    "%Y-%m-%d %H:%M:%S.%f")

            # Casting the deque to a list so that messages are not popped
            for index, (timestamp, log_message, level) in enumerate(list(self.log_messages_deque)):
                if timestamp > last_message_timestamp:
                    logs = list(self.log_messages_deque)[index:]
                    break
        else:
            logs = list(self.log_messages_deque)

        log_messages = [(str(timestamp), log_message, level) for timestamp, log_message, level in logs]
        return {"log_messages": log_messages}

    def _get_seq_param_values(self, seq):
        """This method gets parameter values for the provided sequence from the parameter tree.
        The values get casted if the parameter is a list. An exception is raised if a problem
        occurs during the casting process.

        :return: dictionary containing the sequence parameters and the values that were set
        """
        kwargs = {}
        for param_name in seq:
            param_val = seq[param_name]["value"]
            param_type = seq[param_name]["type"]

            if param_type.startswith("list"):
                list_type = param_type.split("-")[1]

                if list_type != "str":
                    try:
                        param_val = self._cast_list(list_type, param_val)
                    except ValueError as error:
                        raise SequencerError(
                            "Invalid list: {} - {}".format(param_name, error)
                        )

            kwargs.update({param_name: param_val})

        return kwargs

    def _cast_list(self, list_type, list_val):
        """This method decides the type of list casting that is required."""
        if list_type == "bool":
            list_val = map(self._val_to_bool, list_val)
        elif list_type == "int":
            list_val = map(self._val_to_int, list_val)
        elif list_type == "float":
            list_val = map(self._val_to_float, list_val)

        return list(list_val)

    def _add_context(self, name, obj):
        """This method adds an object to the manager context."""
        self.manager.add_context(name, obj)

    def _start_process_monitor(self, process_monitor):
        """Start thread in background for the process monitor."""
        self.process_monitor_thread = threading.Thread(
            target=process_monitor,
            args=(
                self.log,
                self.start_process_task,
                self.finish_process_task,
                self.start_process_group_task,
                self.finish_process_group_task,
            ),
            daemon=True,
        )
        self.process_monitor_thread.start()

    @staticmethod
    def _val_to_bool(val):
        if not isinstance(val, str):
            val = str(val)

        if val.lower().strip() == "true":
            return True
        elif val.lower().strip() == "false":
            return False
        else:
            raise ValueError("'{}' is not a bool value".format(val))

    @staticmethod
    def _val_to_int(val):
        if not isinstance(val, str):
            val = str(val)

        try:
            return int(val.strip())
        except ValueError:
            raise ValueError("'{}' is not an int value".format(val))

    @staticmethod
    def _val_to_float(val):
        if not isinstance(val, str):
            val = str(val)

        try:
            return float(val.strip())
        except ValueError:
            raise ValueError("'{}' is not a float value".format(val))
