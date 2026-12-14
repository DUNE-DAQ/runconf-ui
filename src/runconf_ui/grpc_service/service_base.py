"""
State and helpers shared by every RunconfService handler group.
"""

from pathlib import Path
from typing import Any

import grpc
from runconfschema import configuration_access_pb2, subscription_pb2

from runconf_ui.exceptions import RunconfGrpcAbort, RunconfUIException
from runconf_ui.runconf import Runconf

from .grpc_helpers import full_runconf_state
from .mixins import LockedMixin, QueueMixin

_EXPECTED_ERRORS = (RunconfUIException, KeyError, ValueError, OSError)

_NOT_BOOTED = "Not booted; call boot first"
_NOT_OPEN = "No configuration open; call open_configuration first"


class RunconfServiceBase(LockedMixin, QueueMixin):
    """The backend, the precondition checks, and the messages built from backend state."""

    def __init__(self, log_to_terminal: bool = True):
        """
        :param log_to_terminal: also log to the terminal. Turn off when the server
            shares a process with the TUI, or the logs draw over it.
        """
        self._log_to_terminal = log_to_terminal
        self._runconf: Runconf | None = None  # Set by boot / start
        # Dropdown values go over the wire as strings; map them back to the
        # backend's own values (e.g. Path for local sessions). Set by _dropdowns.
        self._choices: dict[str, dict[str, Any]] = {}
        LockedMixin.__init__(self)
        QueueMixin.__init__(self)

    @property
    def runconf(self) -> Runconf:
        """The booted backend. Handlers check first (_check_booted / _check_config_open)."""
        if self._runconf is None:
            raise RuntimeError("Runconf backend used before boot")
        return self._runconf

    def _check_booted(self) -> None:
        """Refuse the call until boot has run. Call inside rpc_scope."""
        if self._runconf is None:
            raise RunconfGrpcAbort(grpc.StatusCode.FAILED_PRECONDITION, _NOT_BOOTED)

    def _check_config_open(self) -> None:
        """Refuse the call until a configuration is open. Call inside rpc_scope."""
        if self._runconf is None:
            raise RunconfGrpcAbort(grpc.StatusCode.FAILED_PRECONDITION, _NOT_BOOTED)
        if self._runconf.configuration is None:
            raise RunconfGrpcAbort(grpc.StatusCode.FAILED_PRECONDITION, _NOT_OPEN)

    def _reset(self) -> subscription_pb2.ServerState:
        """Reopen the selected session, dropping unsaved changes, and publish the
        fresh state. Used by reset_node_state and the RESET command."""
        self.runconf.open_selected_session()
        state = self._server_state()
        self.publish(snapshot=state)
        return state

    # ---- messages built from backend state ----

    def _initialisation(self) -> configuration_access_pb2.Initialisation:
        return configuration_access_pb2.Initialisation(
            daq_version=str(self.runconf.get_current_version() or ""),
            apparatus=self.runconf.apparatus,
            # structure holds the initial value for each dropdown
            structure={"version": str(self.runconf.get_default_version() or "")},
            dropdowns=self._dropdowns(),
        )

    def _dropdowns(self) -> dict[str, configuration_access_pb2.DropDownContent]:
        self._choices = {
            "version": {str(v): v for v in self.runconf.get_daq_versions()},
            "session": {str(s): s for s in self.runconf.get_sessions()},
        }
        return {
            k: configuration_access_pb2.DropDownContent(values=list(v))
            for k, v in self._choices.items()
        }

    def _choice(self, key: str, value: str) -> str | Path | None:
        if not value:
            return None
        try:
            return self._choices[key][value]
        except KeyError:
            raise ValueError(
                f"{value} is not an available {key} in dropdown {list(self._choices[key].keys())}"
            )

    def _server_state(self) -> subscription_pb2.ServerState:
        """Everything a frontend needs to draw the shared state from scratch."""

        selection = {}
        for key, value in (
            ("version", self.runconf.get_current_version()),
            ("session", self.runconf.get_current_session()),
        ):
            if value is not None:
                selection[key] = str(value)
        state = subscription_pb2.ServerState(
            initialisation=self._initialisation(),
            selection=selection,
            config_open=self.runconf.configuration is not None,
        )
        if state.config_open:
            state.groups.extend(full_runconf_state(self.runconf))
        return state