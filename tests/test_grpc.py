"""
Tests for the gRPC servicer (runconf_ui.grpc_service.runconf_service).

Integration tests boot a real Runconf against the consolidated example config
provided by conftest.py.
"""

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, sentinel

import click
import grpc
import pytest
import pytest_asyncio
from click.testing import CliRunner
from google.protobuf.wrappers_pb2 import StringValue
from grpc import aio
from runconfschema.bootstrap_pb2 import BootRequest
from runconfschema.common_pb2 import OutcomeFlag
from runconfschema.configuration_access_pb2 import (
    ConfigurationOutcome,
    DropDownSelection,
    Initialisation,
    Open,
    RequestConfigurationInfo,
)
from runconfschema.main_controls_pb2 import RunconfCommand, RunconfCommandRequest
from runconfschema.runconf_services_pb2_grpc import RunconfServiceStub
from runconfschema.state_pb2 import (
    GroupNodes,
    NodeGroup,
    RequestNodeGroups,
    RequestNodeStatus,
    RequestReset,
    RequestSetNodeValue,
)
from runconfschema.state_pb2 import NodeStatus as NodeStatusRpc
from runconfschema.subscription_pb2 import RequestSubscribe

from runconf_ui import RepoManagerType, RunconfContext
from runconf_ui.apps import runconf_ui_main
from runconf_ui.exceptions import RunconfUIException
from runconf_ui.grpc_service import server as grpc_server
from runconf_ui.grpc_service import service_base
from runconf_ui.grpc_service.handlers import boot as boot_handlers
from runconf_ui.grpc_service.handlers import nodes as node_handlers
from runconf_ui.grpc_service.handlers import subscription as subscription_handlers
from runconf_ui.grpc_service.runconf_service import (
    RunconfService,
)
from runconf_ui.state_tree import NodeStatus, State
from runconf_ui.utils.rendering import ConfigInfo, DrawItem

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class Aborted(Exception):
    """What a real aio ServicerContext.abort() raises (grpc's AbortError)."""

    def __init__(self, code, details):
        super().__init__(details)
        self.code = code
        self.details = details


class FakeContext:
    """Stands in for grpc.aio.ServicerContext; abort() raises like the real one."""

    def __init__(self):
        self.trailing_metadata = None
        self.aborted = None

    def set_trailing_metadata(self, metadata):
        self.trailing_metadata = tuple(metadata)

    async def abort(self, code, details="", trailing_metadata=()):
        self.aborted = (code, details)
        raise Aborted(code, details)


class FakeVersion:
    """A non-string version, to check the servicer str()s what it sends."""

    def __init__(self, label: str):
        self.label = label

    def __str__(self):
        return self.label

    def __repr__(self):
        return f"FakeVersion({self.label!r})"


def make_context(**overrides) -> RunconfContext:
    fields = {
        "apparatus": "np04",
        "conf_directory": Path("/not/a/real/dir"),
        "repo_type": RepoManagerType.LOCAL,
    }
    fields.update(overrides)
    return RunconfContext(**fields)


@pytest.fixture
def backend():
    """A fake Runconf instance with sensible defaults."""
    rc = MagicMock(name="Runconf()")
    rc.apparatus = "np04"
    rc.get_current_version.return_value = "v5.2.0"
    rc.get_default_version.return_value = "v5.1.0"
    rc.get_daq_versions.return_value = ["v5.1.0", "v5.2.0"]
    rc.get_sessions.return_value = ["session-a", "session-b"]
    return rc


@pytest.fixture
def runconf_cls(monkeypatch, backend):
    """Replace Runconf; keep the real context helper."""
    cls = MagicMock(name="Runconf", return_value=backend)
    monkeypatch.setattr(boot_handlers, "Runconf", cls)
    return cls


@pytest.fixture
def deps(monkeypatch, runconf_cls, backend):
    """Additionally replace the BootRequest -> context helper."""
    ctx = make_context()
    ctx_factory = MagicMock(name="context_from_boot_request", return_value=ctx)
    monkeypatch.setattr(boot_handlers, "context_from_boot_request", ctx_factory)
    return SimpleNamespace(
        runconf_cls=runconf_cls, ctx_factory=ctx_factory, backend=backend, ctx=ctx
    )


def shutdown_executor(service) -> None:
    executor = getattr(service, "_executor", None)
    if executor is not None:
        executor.shutdown(wait=True)


@pytest.fixture
def service():
    svc = RunconfService(log_to_terminal=False)
    yield svc
    shutdown_executor(svc)


@pytest.fixture
def grpc_context():
    return FakeContext()


async def boot(service, grpc_context, request=sentinel.boot_request):
    return await service.boot(request, grpc_context)


async def initialise(service, grpc_context, request=sentinel.init_request):
    return await service.initialise(request, grpc_context)


async def open_config(service, grpc_context=None):
    return await service.open_configuration(Open(), grpc_context or FakeContext())


async def get_node(service, path, node_group=NodeGroup.TOGGLES, grpc_context=None):
    request = RequestNodeStatus(path=path, node_group=node_group)
    return await service.get_node_state(request, grpc_context or FakeContext())


async def node_groups(service, grpc_context=None):
    return await service.get_node_groups(
        RequestNodeGroups(), grpc_context or FakeContext()
    )


async def config_info(service, grpc_context=None):
    request = RequestConfigurationInfo()
    return await service.get_configuration_info(request, grpc_context or FakeContext())


async def command(service, cmd, grpc_context=None):
    request = RunconfCommandRequest(command=cmd)
    return await service.runconf_command(request, grpc_context or FakeContext())


async def reset_nodes(service, grpc_context=None):
    return await service.reset_node_state(RequestReset(), grpc_context or FakeContext())


async def set_node(
    service, path, node_group=NodeGroup.TOGGLES, grpc_context=None, **value
):
    request = RequestSetNodeValue(path=path, node_group=node_group, **value)
    return await service.set_node_state(request, grpc_context or FakeContext())


async def select(service, key, value, grpc_context=None):
    request = DropDownSelection(key=key, value=value)
    return await service.select_dropdown(request, grpc_context or FakeContext())


# ---------------------------------------------------------------------------
# boot: happy path
# ---------------------------------------------------------------------------


class TestBootSuccess:
    @pytest.mark.asyncio
    async def test_builds_context_from_request_and_passes_it_to_runconf(
        self, service, grpc_context, deps
    ):
        await boot(service, grpc_context)

        deps.ctx_factory.assert_called_once_with(sentinel.boot_request)
        deps.runconf_cls.assert_called_once_with(deps.ctx)

    @pytest.mark.asyncio
    async def test_returns_initialisation_message(self, service, grpc_context, deps):
        init = await boot(service, grpc_context)

        assert isinstance(init, Initialisation)
        assert init.daq_version == "v5.2.0"
        assert init.apparatus == "np04"
        assert dict(init.structure) == {"version": "v5.1.0"}
        assert list(init.dropdowns["version"].values) == ["v5.1.0", "v5.2.0"]
        assert list(init.dropdowns["session"].values) == ["session-a", "session-b"]

    @pytest.mark.asyncio
    async def test_keeps_the_backend(self, service, grpc_context, deps):
        await boot(service, grpc_context)

        assert service._runconf is deps.backend


# ---------------------------------------------------------------------------
# boot: BootRequest -> RunconfContext (real helper, mocked Runconf)
# ---------------------------------------------------------------------------


class TestBootRequestTranslation:
    @pytest.mark.asyncio
    async def test_required_fields_reach_runconf(
        self, service, grpc_context, runconf_cls
    ):
        request = BootRequest(
            apparatus="np04",
            manager_type="local",
            conf_directory="/confs",
            output_directory="/out",
        )

        await boot(service, grpc_context, request)

        runconf_cls.assert_called_once_with(
            make_context(conf_directory=Path("/confs"), output_directory=Path("/out"))
        )

    @pytest.mark.asyncio
    async def test_optional_fields_reach_runconf(
        self, service, grpc_context, runconf_cls
    ):
        request = BootRequest(
            apparatus="np02",
            manager_type="remote",
            conf_directory="/confs",
            config_file_name="np02.data.xml",
            base_url="https://base.example",
            ops_url="https://ops.example",
        )

        await boot(service, grpc_context, request)

        (ctx,), _ = runconf_cls.call_args
        assert ctx.repo_type is RepoManagerType.REMOTE
        assert ctx.config_file_name == "np02.data.xml"
        assert ctx.base_url == "https://base.example"
        assert ctx.ops_url == "https://ops.example"

    @pytest.mark.asyncio
    async def test_unset_output_directory_uses_default(
        self, service, grpc_context, runconf_cls
    ):
        request = BootRequest(
            apparatus="np04", manager_type="local", conf_directory="/c"
        )

        await boot(service, grpc_context, request)

        (ctx,), _ = runconf_cls.call_args
        assert ctx.output_directory == Path("shifter-configs")
        assert ctx.config_file_name is None

    @pytest.mark.asyncio
    @pytest.mark.xfail(
        strict=True,
        reason="Known gap: context_from_boot_request runs outside boot()'s try, "
        "so a bad manager_type escapes as a bare ValueError, not a gRPC abort.",
    )
    async def test_invalid_manager_type_aborts(
        self, service, grpc_context, runconf_cls
    ):
        request = BootRequest(apparatus="np04", manager_type="carrier-pigeon")

        with pytest.raises(Aborted):
            await boot(service, grpc_context, request)


# ---------------------------------------------------------------------------
# boot: value formatting
# ---------------------------------------------------------------------------


class TestInitialisationFormatting:
    @pytest.mark.asyncio
    async def test_missing_current_version_becomes_empty_string(
        self, service, grpc_context, deps
    ):
        deps.backend.get_current_version.return_value = None

        init = await boot(service, grpc_context)

        assert init.daq_version == ""

    @pytest.mark.asyncio
    async def test_path_versions_and_sessions_are_stringified(
        self, service, grpc_context, deps
    ):
        # LocalRepoManager hands back Paths for both versions and sessions.
        conf_dir = Path("/confs")
        session = conf_dir / "local-1x1-config.data.xml"
        deps.backend.get_current_version.return_value = conf_dir
        deps.backend.get_daq_versions.return_value = [conf_dir]
        deps.backend.get_sessions.return_value = [session]

        init = await boot(service, grpc_context)

        assert init.daq_version == "/confs"
        assert list(init.dropdowns["version"].values) == ["/confs"]
        assert list(init.dropdowns["session"].values) == [str(session)]


# ---------------------------------------------------------------------------
# boot: already booted
# ---------------------------------------------------------------------------


class TestBootTwice:
    @pytest.mark.asyncio
    async def test_second_boot_aborts_with_already_exists(
        self, service, grpc_context, deps
    ):
        await boot(service, grpc_context)

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.ALREADY_EXISTS
        assert "already initialized" in exc.value.details
        deps.runconf_cls.assert_called_once()  # original backend kept


# ---------------------------------------------------------------------------
# boot: expected failures -> INTERNAL, state reset
# ---------------------------------------------------------------------------


class TestBootExpectedFailures:
    @pytest.mark.asyncio
    async def test_runconf_constructor_failure_aborts_internal(
        self, service, grpc_context, deps
    ):
        deps.runconf_cls.side_effect = RunconfUIException("ui broke")

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert exc.value.details == "Failed to initialize Runconf service: ui broke"
        assert service._runconf is None

    @pytest.mark.asyncio
    async def test_failure_while_building_initialisation_resets_state(
        self, service, grpc_context, deps
    ):
        deps.backend.get_sessions.side_effect = OSError("disk gone")

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert service._runconf is None


# ---------------------------------------------------------------------------
# boot: unexpected failures
# ---------------------------------------------------------------------------


class TestBootUnexpectedFailures:
    @pytest.mark.asyncio
    @pytest.mark.xfail(
        strict=True,
        reason="Known bug: an unexpected error after Runconf() succeeds leaves "
        "_runconf set, so every later boot returns ALREADY_EXISTS.",
    )
    async def test_unexpected_error_during_initialisation_resets_state(
        self, service, grpc_context, deps
    ):
        deps.backend.get_sessions.side_effect = RuntimeError("kaboom")

        with pytest.raises(RuntimeError):
            await boot(service, grpc_context)

        assert service._runconf is None


# ---------------------------------------------------------------------------
# initialise
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestInitialise:
    @pytest_asyncio.fixture
    async def booted_service(self, service, deps):
        await boot(service, FakeContext())
        return service

    async def test_matches_what_boot_returned(self, service, deps):
        booted = await boot(service, FakeContext())

        assert await initialise(service, FakeContext()) == booted

    async def test_rereads_backend_without_rebooting(self, booted_service, deps):
        deps.backend.get_sessions.return_value = ["session-c"]

        init = await initialise(booted_service, FakeContext())

        assert list(init.dropdowns["session"].values) == ["session-c"]
        assert booted_service._choices["session"] == {"session-c": "session-c"}
        deps.runconf_cls.assert_called_once()

    async def test_expected_error_aborts_internal_and_stays_booted(
        self, booted_service, deps, grpc_context
    ):
        deps.backend.get_sessions.side_effect = OSError("disk gone")

        with pytest.raises(Aborted) as exc:
            await initialise(booted_service, grpc_context)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert exc.value.details == "Cannot read server state: disk gone"
        assert booted_service._runconf is deps.backend


# ---------------------------------------------------------------------------
# select_dropdown
# ---------------------------------------------------------------------------

SUCCESS, FAIL = OutcomeFlag.SUCCESS, OutcomeFlag.FAIL


@pytest.mark.asyncio
class TestSelectDropdown:
    @pytest_asyncio.fixture
    async def booted_service(self, service, deps):
        deps.backend.configuration = None
        deps.backend.get_current_session.return_value = None
        await boot(service, FakeContext())
        return service

    async def test_version_sets_version_and_resets_session(self, booted_service, deps):
        reply = await select(booted_service, "Version", "v5.1.0")

        assert reply.response.outcome == SUCCESS
        deps.backend.set_daq_version.assert_called_once_with("v5.1.0")
        deps.backend.set_daq_session.assert_called_once_with(None)
        assert list(reply.resets) == ["session"]

    async def test_session_passes_the_original_object(self, service, deps):
        session = Path("/confs/local-1x1-config.data.xml")
        deps.backend.get_sessions.return_value = [session]
        deps.backend.configuration = None
        await boot(service, FakeContext())

        reply = await select(service, "session", str(session))

        assert reply.response.outcome == SUCCESS
        deps.backend.set_daq_session.assert_called_once_with(session)
        deps.backend.set_daq_version.assert_not_called()
        assert list(reply.resets) == []

    async def test_update_lists_dropdowns_after_the_change(self, booted_service, deps):
        deps.backend.get_sessions.return_value = ["session-z"]

        reply = await select(booted_service, "version", "v5.1.0")

        assert list(reply.update["session"].values) == ["session-z"]
        assert booted_service._choices["session"] == {"session-z": "session-z"}

    async def test_success_publishes_a_snapshot(self, booted_service, deps):
        q: asyncio.Queue = asyncio.Queue()
        booted_service._subscribers.add(q)
        deps.backend.get_current_version.return_value = "v5.1.0"
        ctx = FakeContext()

        await select(booted_service, "version", "v5.1.0", ctx)

        update = q.get_nowait()
        assert dict(update.snapshot.selection) == {"version": "v5.1.0"}
        assert not update.snapshot.config_open
        assert ctx.trailing_metadata == ((booted_service.revision_key, "1"),)

    @pytest.mark.parametrize(
        ("key", "value", "error"),
        [
            ("session", "nope", "nope is not an available session"),
            ("colour", "red", "Unknown dropdown 'colour'"),
        ],
        ids=["unknown-value", "unknown-key"],
    )
    async def test_bad_selection_fails_without_changing_anything(
        self, booted_service, deps, key, value, error
    ):
        q: asyncio.Queue = asyncio.Queue()
        booted_service._subscribers.add(q)
        ctx = FakeContext()

        reply = await select(booted_service, key, value, ctx)

        assert reply.response.outcome == FAIL
        assert error in reply.response.error.message
        deps.backend.set_daq_version.assert_not_called()
        deps.backend.set_daq_session.assert_not_called()
        assert q.empty()
        assert ctx.trailing_metadata == ((booted_service.revision_key, "0"),)
        assert set(reply.update) == {"version", "session"}  # still sent

    async def test_failure_listing_dropdowns(self, booted_service, deps):
        deps.backend.get_sessions.side_effect = OSError("disk gone")

        reply = await select(booted_service, "version", "v5.1.0")

        assert reply.response.outcome == FAIL
        assert reply.response.message == "Failed to list dropdown values"
        assert reply.response.error.message == "disk gone"


# ---------------------------------------------------------------------------
# open_configuration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestOpenConfiguration:
    @pytest_asyncio.fixture
    async def booted_service(self, service, deps, monkeypatch):
        deps.backend.configuration = None
        deps.backend.get_current_session.return_value = None

        def open_selected_session():
            deps.backend.configuration = MagicMock(name="Configuration")

        deps.backend.open_selected_session.side_effect = open_selected_session
        monkeypatch.setattr(
            service_base,
            "full_runconf_state",
            lambda rc: [GroupNodes(group_id="Detector")],
        )
        await boot(service, FakeContext())
        return service

    async def test_opens_and_returns_groups(self, booted_service, deps):
        reply = await open_config(booted_service)

        assert reply.response.outcome == SUCCESS
        assert [g.group_id for g in reply.groups] == ["Detector"]
        assert booted_service._runconf.configuration is not None

    async def test_publishes_open_snapshot(self, booted_service):
        q: asyncio.Queue = asyncio.Queue()
        booted_service._subscribers.add(q)
        ctx = FakeContext()

        await open_config(booted_service, ctx)

        snapshot = q.get_nowait().snapshot
        assert snapshot.config_open
        assert [g.group_id for g in snapshot.groups] == ["Detector"]
        assert ctx.trailing_metadata == ((booted_service.revision_key, "1"),)

    async def test_failure_is_a_fail_response(self, booted_service, deps):
        deps.backend.open_selected_session.side_effect = RunconfUIException(
            "No session selected!"
        )
        q: asyncio.Queue = asyncio.Queue()
        booted_service._subscribers.add(q)

        reply = await open_config(booted_service)

        assert reply.response.outcome == FAIL
        assert reply.response.error.message == "No session selected!"
        assert q.empty()
        assert booted_service._runconf.configuration is None


# ---------------------------------------------------------------------------
# get_node_state / set_node_state
# ---------------------------------------------------------------------------


class FakeNode:
    def __init__(self, label, value):
        self.label, self.value, self.tooltip = label, value, f"{label} tip"

    def get(self):
        return self.value


class NodeStore:
    """In-memory nodes: toggle Detector/crt with a child plane1, adjustable Rates/rate."""

    def __init__(self):
        self.crt = FakeNode("crt", True)
        self.plane1 = FakeNode("plane1", True)
        self.rate = FakeNode("rate", 10)
        self.trigger = FakeNode("trigger", None)

    def excludable(self):
        child = State.INCLUDED if self.crt.value else State.PARENT_EXCLUDED
        if self.crt.value and not self.plane1.value:
            child = State.EXCLUDED
        return {
            "Detector": {
                "crt": NodeStatus(self.crt, self._state(self.crt), None),
                "crt__plane1": NodeStatus(self.plane1, child, self.crt),
            }
        }

    def adjustable(self):
        return {
            "Rates": {
                "trigger__rate": NodeStatus(self.rate, State.INCLUDED, self.trigger)
            }
        }

    def reopen(self):
        """What open_selected_session does: back to the values in the saved config."""
        self.crt.value, self.plane1.value, self.rate.value = True, True, 10

    def toggle(self, group_id, node_id):
        node = {"crt": self.crt, "crt__plane1": self.plane1}[node_id]
        node.value = not node.value

    def set_value(self, group_id, node_id, value):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"rate must be an int, got {value!r}")
        self.rate.value = value

    @staticmethod
    def _state(node):
        return State.INCLUDED if node.value else State.EXCLUDED


@pytest.mark.asyncio
class TestNodeState:
    @pytest_asyncio.fixture
    async def store(self, service, deps):
        store = NodeStore()
        deps.backend.get_excludable_values.side_effect = store.excludable
        deps.backend.get_adjustable_values.side_effect = store.adjustable
        deps.backend.toggle.side_effect = store.toggle
        deps.backend.set_value.side_effect = store.set_value
        deps.backend.open_selected_session.side_effect = store.reopen
        await boot(service, FakeContext())
        deps.backend.configuration = MagicMock(name="Configuration")  # config open
        return store

    @pytest.fixture
    def subscriber(self, service):
        q: asyncio.Queue = asyncio.Queue()
        service._subscribers.add(q)
        return q

    # ---- get_node_state ----

    async def test_get_toggle(self, service, store):
        reply = await get_node(service, ["Detector", "crt", "plane1"])

        assert reply.response.outcome == SUCCESS
        (node,) = reply.nodes
        assert list(node.node_path) == ["Detector", "crt", "plane1"]
        assert node.node_state == NodeStatusRpc.INCLUDED

    async def test_get_adjustable_uses_adjustable_values(self, service, store):
        reply = await get_node(
            service, ["Rates", "trigger", "rate"], NodeGroup.ADJUSTABLE
        )

        (node,) = reply.nodes
        assert node.int_value == 10
        assert node.node_group == NodeGroup.ADJUSTABLE

    @pytest.mark.parametrize(
        "path", [["Detector", "nope"], ["Detector"]], ids=["unknown-node", "too-short"]
    )
    async def test_get_missing_node_fails(self, service, store, path):
        reply = await get_node(service, path)

        assert reply.response.outcome == FAIL
        assert list(reply.nodes) == []

    # ---- set_node_state ----

    async def test_exclude_toggle_returns_every_changed_node(
        self, service, store, subscriber
    ):
        ctx = FakeContext()

        reply = await set_node(
            service,
            ["Detector", "crt"],
            grpc_context=ctx,
            node_status_value=NodeStatusRpc.EXCLUDED,
        )

        assert reply.response.outcome == SUCCESS
        states = {tuple(n.node_path): n.node_state for n in reply.nodes}
        assert states == {
            ("Detector", "crt"): NodeStatusRpc.EXCLUDED,
            ("Detector", "crt", "plane1"): NodeStatusRpc.PARENT_EXCLUDED,
        }
        assert subscriber.get_nowait().nodes == reply
        assert ctx.trailing_metadata == ((service.revision_key, "1"),)

    async def test_setting_current_state_changes_nothing(
        self, service, store, deps, subscriber
    ):
        reply = await set_node(
            service, ["Detector", "crt"], node_status_value=NodeStatusRpc.INCLUDED
        )

        assert reply.response.outcome == SUCCESS
        assert list(reply.nodes) == []
        deps.backend.toggle.assert_not_called()
        assert subscriber.empty()

    async def test_set_adjustable_value(self, service, store, deps):
        reply = await set_node(
            service, ["Rates", "trigger", "rate"], NodeGroup.ADJUSTABLE, int_value=25
        )

        assert reply.response.outcome == SUCCESS
        deps.backend.set_value.assert_called_once_with("Rates", "trigger__rate", 25)
        (node,) = reply.nodes
        assert node.int_value == 25

    @pytest.mark.parametrize(
        ("path", "node_group", "value", "error"),
        [
            (["Detector", "crt"], NodeGroup.TOGGLES, {}, "node_value not set"),
            (
                ["Detector", "crt"],
                NodeGroup.TOGGLES,
                {"node_status_value": NodeStatusRpc.PARENT_EXCLUDED},
                "PARENT_EXCLUDED is derived",
            ),
            (["Detector"], NodeGroup.TOGGLES, {"bool_value": False}, "Path must be"),
            (
                ["Detector", "nope"],
                NodeGroup.TOGGLES,
                {"node_status_value": NodeStatusRpc.EXCLUDED},
                "nope",
            ),
            (
                ["Rates", "trigger", "rate"],
                NodeGroup.ADJUSTABLE,
                {"string_value": "fast"},
                "rate must be an int",
            ),
        ],
        ids=[
            "no-value",
            "parent-excluded",
            "too-short",
            "unknown-node",
            "backend-rejects",
        ],
    )
    async def test_bad_set_fails_without_publishing(
        self, service, store, subscriber, path, node_group, value, error
    ):
        reply = await set_node(service, path, node_group, **value)

        assert reply.response.outcome == FAIL
        assert error in reply.response.error.message
        assert list(reply.nodes) == []
        assert subscriber.empty()


@pytest.mark.asyncio
class TestResetNodeState:
    """reset_node_state reopens the selected session, dropping unsaved changes."""

    @pytest_asyncio.fixture
    async def store(self, service, deps, monkeypatch):
        monkeypatch.setattr(
            service_base,
            "full_runconf_state",
            lambda rc: [GroupNodes(group_id="Detector")],
        )
        store = NodeStore()
        deps.backend.get_excludable_values.side_effect = store.excludable
        deps.backend.get_adjustable_values.side_effect = store.adjustable
        deps.backend.toggle.side_effect = store.toggle
        deps.backend.open_selected_session.side_effect = store.reopen
        deps.backend.get_current_session.return_value = None
        await boot(service, FakeContext())
        deps.backend.configuration = MagicMock(name="Configuration")  # config open
        return store

    async def test_restores_and_returns_every_node(self, service, store, deps):
        await set_node(
            service, ["Detector", "crt"], node_status_value=NodeStatusRpc.EXCLUDED
        )

        reply = await reset_nodes(service)

        assert reply.response.outcome == SUCCESS
        deps.backend.open_selected_session.assert_called_once()
        states = {tuple(n.node_path): n.node_state for n in reply.nodes}
        assert states == {
            ("Detector", "crt"): NodeStatusRpc.INCLUDED,
            ("Detector", "crt", "plane1"): NodeStatusRpc.INCLUDED,
            ("Rates", "trigger", "rate"): NodeStatusRpc.INCLUDED,
        }

    async def test_publishes_a_snapshot(self, service, store):
        q: asyncio.Queue = asyncio.Queue()
        service._subscribers.add(q)
        ctx = FakeContext()

        await reset_nodes(service, ctx)

        snapshot = q.get_nowait().snapshot
        assert snapshot.config_open
        assert [g.group_id for g in snapshot.groups] == ["Detector"]
        assert ctx.trailing_metadata == ((service.revision_key, "1"),)

    async def test_failure_is_a_fail_response(self, service, store, deps):
        deps.backend.open_selected_session.side_effect = RunconfUIException(
            "No session selected!"
        )
        q: asyncio.Queue = asyncio.Queue()
        service._subscribers.add(q)

        reply = await reset_nodes(service)

        assert reply.response.outcome == FAIL
        assert reply.response.message == "Reset failed"
        assert reply.response.error.message == "No session selected!"
        assert q.empty()


# ---------------------------------------------------------------------------
# runconf_command
# ---------------------------------------------------------------------------


def unpack(reply, message_type):
    out = message_type()
    assert reply.details.Unpack(out)
    return out


@pytest.mark.asyncio
class TestGetNodeGroups:
    @pytest_asyncio.fixture
    async def open_service(self, service, deps, monkeypatch):
        monkeypatch.setattr(
            node_handlers,
            "full_runconf_state",
            lambda rc: [GroupNodes(group_id="Detector"), GroupNodes(group_id="Rates")],
        )
        await boot(service, FakeContext())
        deps.backend.configuration = MagicMock(name="Configuration")  # config open
        return service

    async def test_returns_every_group(self, open_service):
        q: asyncio.Queue = asyncio.Queue()
        open_service._subscribers.add(q)

        reply = await node_groups(open_service)

        assert reply.response.outcome == SUCCESS
        assert [g.group_id for g in reply.groups] == ["Detector", "Rates"]
        assert q.empty()  # read-only

    async def test_failure_is_a_fail_response(self, open_service, monkeypatch):
        def broken(rc):
            raise OSError("config unreadable")

        monkeypatch.setattr(node_handlers, "full_runconf_state", broken)

        reply = await node_groups(open_service)

        assert reply.response.outcome == FAIL
        assert reply.response.message == "Failed to read node groups"
        assert reply.response.error.message == "config unreadable"


@pytest.mark.asyncio
class TestGetConfigurationInfo:
    @pytest_asyncio.fixture
    async def booted_service(self, service, deps):
        deps.backend.configuration = None
        deps.backend.config_info = None
        deps.backend.get_config_tree_items.return_value = []
        await boot(service, FakeContext())
        return service

    async def test_before_a_config_is_open(self, booted_service):
        reply = await config_info(booted_service)

        assert reply.response.outcome == SUCCESS
        assert not reply.config_open
        assert reply.apparatus == "np04"
        for name in ("daq_version", "config_file", "current_file", "session_name"):
            assert not reply.HasField(name)
        assert list(reply.config_tree) == []

    async def test_with_a_config_open(self, booted_service, deps):
        deps.backend.configuration = MagicMock(name="Configuration")
        deps.backend.config_info = ConfigInfo(
            daq_version=None,
            apparatus="np04",
            config_file=Path("/confs/np04.data.xml"),
            current_file="/tmp/np04.data.xml",
            session_name="np04-session",
        )
        deps.backend.get_config_tree_items.return_value = [
            DrawItem(
                "segments",
                children=[DrawItem("root@Segment", State.EXCLUDED)],
            )
        ]

        reply = await config_info(booted_service)

        assert reply.config_open
        assert not reply.HasField("daq_version")  # None stays unset
        assert reply.config_file == "/confs/np04.data.xml"
        assert reply.session_name == "np04-session"
        (relationship,) = reply.config_tree
        assert relationship.label == "segments"
        assert not relationship.HasField("state")
        (segment,) = relationship.children
        assert (segment.label, segment.state) == (
            "root@Segment",
            NodeStatusRpc.EXCLUDED,
        )

    async def test_tree_failure_is_a_fail_response(self, booted_service, deps):
        deps.backend.get_config_tree_items.side_effect = OSError("gone")

        reply = await config_info(booted_service)

        assert reply.response.outcome == FAIL
        assert reply.response.message == "Failed to read configuration"


@pytest.mark.asyncio
class TestRunconfCommand:
    @pytest_asyncio.fixture
    async def open_service(self, service, deps, monkeypatch):
        monkeypatch.setattr(
            service_base,
            "full_runconf_state",
            lambda rc: [GroupNodes(group_id="Detector")],
        )
        deps.backend.get_current_session.return_value = None
        deps.backend.final_save_path = Path("saved/np04.data.xml")
        await boot(service, FakeContext())
        deps.backend.configuration = MagicMock(name="Configuration")  # config open
        return service

    @pytest.fixture
    def subscriber(self, service):
        q: asyncio.Queue = asyncio.Queue()
        service._subscribers.add(q)
        return q

    # ---- no backend needed ----

    async def test_quit_works_before_boot_and_requests_shutdown(
        self, service, subscriber
    ):
        reply = await command(service, RunconfCommand.QUIT)

        assert reply.response.outcome == SUCCESS
        assert reply.command == RunconfCommand.QUIT
        assert subscriber.get_nowait().shutdown == reply
        assert service.quit_requested.is_set()

    async def test_help_works_before_boot_and_changes_nothing(
        self, service, subscriber
    ):
        reply = await command(service, RunconfCommand.HELP)

        assert reply.response.outcome == SUCCESS
        assert "runconf_command" in unpack(reply, StringValue).value
        assert subscriber.empty()
        assert not service.quit_requested.is_set()

    async def test_unknown_command_aborts(self, service, grpc_context):
        with pytest.raises(Aborted) as exc:
            await command(service, 99, grpc_context)

        assert exc.value.code == grpc.StatusCode.INVALID_ARGUMENT

    @pytest.mark.parametrize("cmd", [RunconfCommand.CREATE_QUIT, RunconfCommand.RESET])
    async def test_backend_commands_refused_before_boot(
        self, service, grpc_context, cmd
    ):
        with pytest.raises(Aborted) as exc:
            await command(service, cmd, grpc_context)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == "Not booted; call boot first"

    # ---- CREATE_QUIT ----

    async def test_create_quit_saves_and_requests_shutdown(
        self, open_service, deps, subscriber
    ):
        reply = await command(open_service, RunconfCommand.CREATE_QUIT)

        assert reply.response.outcome == SUCCESS
        deps.backend.save_config.assert_called_once()
        saved = unpack(reply, StringValue).value
        assert saved == str(Path("saved/np04.data.xml").absolute())
        assert subscriber.get_nowait().shutdown == reply
        assert open_service.quit_requested.is_set()

    async def test_create_quit_without_open_config_fails(
        self, open_service, deps, subscriber
    ):
        deps.backend.configuration = None

        reply = await command(open_service, RunconfCommand.CREATE_QUIT)

        assert reply.response.outcome == FAIL
        assert reply.response.message == "No configuration open; nothing to create"
        deps.backend.save_config.assert_not_called()
        assert subscriber.empty()
        assert not open_service.quit_requested.is_set()

    async def test_failed_save_does_not_shut_down(self, open_service, deps, subscriber):
        deps.backend.save_config.side_effect = OSError("disk full")

        reply = await command(open_service, RunconfCommand.CREATE_QUIT)

        assert reply.response.outcome == FAIL
        assert reply.response.message == "CREATE_QUIT failed"
        assert reply.response.error.message == "disk full"
        assert subscriber.empty()
        assert not open_service.quit_requested.is_set()

    # ---- RESET ----

    async def test_reset_refused_without_open_config(
        self, open_service, deps, grpc_context
    ):
        deps.backend.configuration = None

        with pytest.raises(Aborted) as exc:
            await command(open_service, RunconfCommand.RESET, grpc_context)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        deps.backend.open_selected_session.assert_not_called()

    async def test_reset_reopens_and_publishes_snapshot(
        self, open_service, deps, subscriber
    ):
        reply = await command(open_service, RunconfCommand.RESET)

        assert reply.response.outcome == SUCCESS
        deps.backend.open_selected_session.assert_called_once()
        groups = unpack(reply, ConfigurationOutcome).groups
        assert [g.group_id for g in groups] == ["Detector"]
        assert subscriber.get_nowait().snapshot.config_open
        assert not open_service.quit_requested.is_set()


# ---------------------------------------------------------------------------
# Refusals before boot / without an open configuration
# ---------------------------------------------------------------------------

# As in the pre-mixin backend; each RPC's own tests cover the allowed side.
NEEDS_BOOT = [
    "initialise",
    "select_dropdown",
    "open_configuration",
    "get_configuration_info",  # reports config_open itself, so no open config needed
]
NEEDS_OPEN = ["get_node_state", "set_node_state", "reset_node_state", "get_node_groups"]


class TestRpcHandlers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", NEEDS_BOOT + NEEDS_OPEN)
    async def test_refused_before_boot(self, service, grpc_context, name):
        with pytest.raises(Aborted) as exc:
            await getattr(service, name)(sentinel.request, grpc_context)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == "Not booted; call boot first"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", NEEDS_OPEN)
    async def test_refused_without_open_configuration(
        self, service, grpc_context, name
    ):
        service._runconf = MagicMock(name="Runconf()", configuration=None)

        with pytest.raises(Aborted) as exc:
            await getattr(service, name)(sentinel.request, grpc_context)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == (
            "No configuration open; call open_configuration first"
        )


# ---------------------------------------------------------------------------
# Handler groups combined into the service
# ---------------------------------------------------------------------------

RPCS = ["boot", *NEEDS_BOOT, *NEEDS_OPEN, "runconf_command", "subscribe"]


@pytest.mark.parametrize("name", RPCS)
def test_rpc_comes_from_a_handler_group_not_the_servicer_stub(name):
    from runconfschema.runconf_services_pb2_grpc import RunconfServiceServicer

    assert getattr(RunconfService, name) is not getattr(RunconfServiceServicer, name)


# ---------------------------------------------------------------------------
# Booting without an RPC, and running the server
# ---------------------------------------------------------------------------

LOCALHOST = "127.0.0.1:0"


def quit_request():
    return RunconfCommandRequest(command=RunconfCommand.QUIT)


@pytest.mark.asyncio
class TestStart:
    async def test_boots_with_terminal_logging_applied(self, deps):
        service = RunconfService(log_to_terminal=True)
        try:
            await service.start(deps.ctx)
        finally:
            service.close()

        (ctx,), _ = deps.runconf_cls.call_args
        assert ctx.log_to_terminal is True
        assert ctx.apparatus == deps.ctx.apparatus
        assert service._runconf is deps.backend

    async def test_fills_dropdown_choices(self, service, deps):
        await service.start(deps.ctx)

        assert set(service._choices) == {"version", "session"}

    async def test_boot_rpc_after_start_is_refused(self, service, deps, grpc_context):
        await service.start(deps.ctx)

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.ALREADY_EXISTS

    async def test_start_twice_raises(self, service, deps):
        await service.start(deps.ctx)

        with pytest.raises(RuntimeError, match="already initialized"):
            await service.start(deps.ctx)


@pytest.mark.asyncio
async def test_close_releases_the_backend_thread(service):
    await service.run_in_thread(lambda: None)  # the worker thread exists

    service.close()

    with pytest.raises(RuntimeError):
        await service.run_in_thread(lambda: None)


@pytest.mark.asyncio
class TestServeAsync:
    async def test_serves_rpcs_on_the_bound_port(self):
        server, service, port = await grpc_server.serve_async(LOCALHOST)
        try:
            async with aio.insecure_channel(f"127.0.0.1:{port}") as channel:
                reply = await RunconfServiceStub(channel).runconf_command(
                    RunconfCommandRequest(command=RunconfCommand.HELP)
                )
        finally:
            await server.stop(None)
            service.close()

        assert port > 0
        assert reply.response.outcome == SUCCESS
        assert service._runconf is None  # no context: waits for a boot RPC

    async def test_boots_straight_away_with_a_context(self, deps):
        server, service, _ = await grpc_server.serve_async(LOCALHOST, context=deps.ctx)
        try:
            assert service._runconf is deps.backend
        finally:
            await server.stop(None)
            service.close()

    async def test_run_until_quit_stops_on_quit(self):
        ports: list[int] = []
        task = asyncio.create_task(
            grpc_server.run_until_quit_async(LOCALHOST, on_started=ports.append)
        )
        while not ports:
            await asyncio.sleep(0.01)

        async with aio.insecure_channel(f"127.0.0.1:{ports[0]}") as channel:
            reply = await RunconfServiceStub(channel).runconf_command(quit_request())

        await asyncio.wait_for(task, timeout=5)
        assert reply.response.outcome == SUCCESS


def test_background_server_serves_and_stops():
    """For callers without an event loop of their own: the TUI and sync tests."""
    server, service, port = grpc_server.serve(LOCALHOST, log_to_terminal=False)
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            reply = RunconfServiceStub(channel).runconf_command(quit_request())
        assert reply.response.outcome == SUCCESS
        assert service.quit_requested.is_set()
    finally:
        assert server.stop(None).wait(5)

    with pytest.raises(RuntimeError):  # backend thread released
        service._executor.submit(lambda: None)


# ---------------------------------------------------------------------------
# runconf-ui-server command
# ---------------------------------------------------------------------------

LOCAL_ARGS = ["-a", "dummy", "-t", "local", "-c", "/confs", "-o", "/out"]


@pytest.fixture
def captured_server(monkeypatch):
    """Replace run_until_quit, recording what server_cli asks it to serve."""
    from runconf_ui.grpc_service import server

    calls = []
    monkeypatch.setattr(
        server, "run_until_quit", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    return calls


class TestBuildContext:
    def test_local_repo(self):
        ctx = runconf_ui_main.build_context(
            "dummy", "/confs", "/out", "local", None, None, None, "DEBUG"
        )

        assert ctx == RunconfContext(
            apparatus="dummy",
            conf_directory=Path("/confs"),
            repo_type=RepoManagerType.LOCAL,
            output_directory=Path("/out"),
            log_level="DEBUG",
        )

    def test_apparatus_is_required(self):
        with pytest.raises(click.UsageError, match="Apparatus must be specified"):
            runconf_ui_main.build_context(None, "/c", "/o", "local", None, None, None)

    def test_remote_urls_must_come_together(self):
        with pytest.raises(click.UsageError, match="together"):
            runconf_ui_main.build_context(
                "np04", "/c", "/o", "remote", "f.data.xml", "https://base", None
            )


class TestServerCli:
    def test_boots_from_the_options(self, captured_server):
        result = CliRunner().invoke(
            runconf_ui_main.server_cli, ["-g", "127.0.0.1:0", *LOCAL_ARGS]
        )

        assert result.exit_code == 0, result.output
        ((address, context), _) = captured_server[0]
        assert address == "127.0.0.1:0"
        assert context.apparatus == "dummy"
        assert context.repo_type is RepoManagerType.LOCAL
        assert context.conf_directory == Path("/confs")

    def test_wait_for_boot_needs_no_context(self, captured_server):
        result = CliRunner().invoke(runconf_ui_main.server_cli, ["--wait-for-boot"])

        assert result.exit_code == 0, result.output
        ((_, context), _) = captured_server[0]
        assert context is None

    def test_missing_apparatus_is_a_usage_error(self, captured_server):
        result = CliRunner().invoke(runconf_ui_main.server_cli, [])

        assert result.exit_code == 2
        assert "Apparatus must be specified" in result.output
        assert captured_server == []

    def test_announces_the_bound_port(self, captured_server, capsys):
        result = CliRunner().invoke(
            runconf_ui_main.server_cli, ["-g", "127.0.0.1:0", *LOCAL_ARGS]
        )
        (_, kwargs) = captured_server[0]

        kwargs["on_started"](43210)  # the port actually bound, not the 0 asked for

        assert result.exit_code == 0
        message = capsys.readouterr().out.strip()
        assert message == "Booted runconf-ui server for dummy on 127.0.0.1:43210"


def test_server_cli_runs_until_quit(capsys):
    """The real command: waits for boot, serves, and exits on QUIT."""
    thread = threading.Thread(
        target=runconf_ui_main.server_cli.main,
        args=(["-g", "127.0.0.1:0", "--wait-for-boot"],),
        kwargs={"standalone_mode": False},
        daemon=True,
    )
    thread.start()

    output, deadline = "", time.monotonic() + 5
    while "waiting for a boot request" not in output and time.monotonic() < deadline:
        time.sleep(0.02)
        output += capsys.readouterr().out
    port = int(output.split("127.0.0.1:")[1].split(":")[0])

    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        reply = RunconfServiceStub(channel).runconf_command(quit_request())

    thread.join(timeout=5)
    assert reply.response.outcome == SUCCESS
    assert not thread.is_alive()


# ---------------------------------------------------------------------------
# subscribe
# ---------------------------------------------------------------------------


def subscribe(service, grpc_context=None):
    return service.subscribe(RequestSubscribe(), grpc_context or FakeContext())


async def next_update(stream, timeout: float = 2):
    """The stream's next message; a timeout instead of hanging if it never comes."""
    return await asyncio.wait_for(anext(stream), timeout)


@pytest.mark.asyncio
class TestSubscribe:
    @pytest_asyncio.fixture
    async def booted_service(self, service, deps):
        deps.backend.configuration = None
        deps.backend.get_current_session.return_value = None
        await boot(service, FakeContext())
        return service

    async def test_first_message_is_a_snapshot_at_the_current_revision(
        self, booted_service
    ):
        await select(booted_service, "version", "v5.1.0")  # revision 1
        stream = subscribe(booted_service)

        first = await next_update(stream)
        await stream.aclose()

        assert first.revision == 1
        assert first.HasField("snapshot")
        assert dict(first.snapshot.selection) == {"version": "v5.2.0"}

    async def test_streams_later_changes_in_order(self, booted_service):
        stream = subscribe(booted_service)
        await next_update(stream)

        # Other calls still run while the stream is open: it doesn't hold the lock
        await select(booted_service, "version", "v5.1.0")
        await select(booted_service, "version", "v5.2.0")

        revisions = [(await next_update(stream)).revision for _ in range(2)]
        await stream.aclose()
        assert revisions == [1, 2]

    async def test_stream_ends_after_shutdown(self, booted_service):
        stream = subscribe(booted_service)
        await next_update(stream)

        await command(booted_service, RunconfCommand.QUIT)

        assert (await next_update(stream)).HasField("shutdown")
        with pytest.raises(StopAsyncIteration):
            await next_update(stream)
        assert booted_service._subscribers == set()

    async def test_closing_the_stream_unsubscribes(self, booted_service):
        stream = subscribe(booted_service)
        await next_update(stream)
        assert len(booted_service._subscribers) == 1

        await stream.aclose()

        assert booted_service._subscribers == set()

    async def test_slow_subscriber_is_dropped(self, booted_service, monkeypatch):
        monkeypatch.setattr(subscription_handlers, "SUBSCRIBER_BUFFER", 1)
        stream = subscribe(booted_service)
        await next_update(stream)

        # Nothing read in between: the second update overflows the queue
        await select(booted_service, "version", "v5.1.0")
        await select(booted_service, "version", "v5.2.0")

        with pytest.raises(StopAsyncIteration):
            await next_update(stream)
        assert booted_service._subscribers == set()

    async def test_refused_before_boot(self, service, grpc_context):
        with pytest.raises(Aborted) as exc:
            await next_update(subscribe(service, grpc_context))

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == "Not booted; call boot first"
        assert service._subscribers == set()
        assert not service._lock.locked()

    async def test_unreadable_state_aborts_internal(self, booted_service, deps):
        deps.backend.get_sessions.side_effect = OSError("disk gone")
        ctx = FakeContext()

        with pytest.raises(Aborted) as exc:
            await next_update(subscribe(booted_service, ctx))

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert exc.value.details == "Cannot read server state: disk gone"
        assert booted_service._subscribers == set()


@pytest.mark.asyncio
async def test_frontend_sees_its_own_change_on_its_stream(deps):
    """Over a real server: a change's reply carries the revision the stream reaches."""
    deps.backend.configuration = None
    deps.backend.get_current_session.return_value = None
    server, service, port = await grpc_server.serve_async(
        LOCALHOST, context=deps.ctx, log_to_terminal=False
    )
    try:
        async with aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            stub = RunconfServiceStub(channel)
            stream = stub.subscribe(RequestSubscribe())
            first = await asyncio.wait_for(stream.read(), 2)

            call = stub.select_dropdown(
                DropDownSelection(key="version", value="v5.1.0")
            )
            await call
            metadata = {k: v for k, v in await call.trailing_metadata()}
            change = await asyncio.wait_for(stream.read(), 2)

            await stub.runconf_command(quit_request())
            shutdown = await asyncio.wait_for(stream.read(), 2)
            end = await asyncio.wait_for(stream.read(), 2)
    finally:
        await server.stop(None)
        service.close()

    assert first.HasField("snapshot")
    assert change.HasField("snapshot")
    assert change.revision == int(metadata[service.revision_key]) == first.revision + 1
    assert shutdown.HasField("shutdown")
    assert end is aio.EOF


# ---------------------------------------------------------------------------
# Mixins wired into the service
# ---------------------------------------------------------------------------


class TestServiceMixins:
    def test_init_sets_up_both_mixins(self, service):
        # RunconfService.__init__ must call both mixin initialisers explicitly
        assert service._executor._max_workers == 1
        assert service._subscribers == set()
        assert service._revision == 0


# ---------------------------------------------------------------------------
# Integration — real Runconf against the consolidated example config
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def booted(consolidated_config, dummy_context):
    """Boot a real servicer end-to-end from a BootRequest built off dummy_context."""
    request = BootRequest(
        apparatus=dummy_context.apparatus,
        manager_type=str(dummy_context.repo_type),
        conf_directory=str(dummy_context.conf_directory),
        output_directory=str(dummy_context.output_directory),
    )
    service = RunconfService()
    init = asyncio.run(service.boot(request, FakeContext()))
    yield SimpleNamespace(service=service, init=init)
    shutdown_executor(service)


class TestBootIntegration:
    def test_local_repo_initialisation(self, booted, tmp_config_path):
        conf_dir = str(tmp_config_path.parent)
        assert booted.init.apparatus == "dummy"
        assert booted.init.daq_version == conf_dir
        assert list(booted.init.dropdowns["version"].values) == [conf_dir]
        assert dict(booted.init.structure) == {"version": ""}  # no default locally

    def test_real_boot_leaves_service_booted_without_config(self, booted):
        assert booted.service._runconf.configuration is None

    def test_select_session_on_real_backend(self, booted, tmp_config_path):
        service = booted.service

        reply = asyncio.run(select(service, "session", str(tmp_config_path)))
        assert reply.response.outcome == OutcomeFlag.SUCCESS
        assert service._runconf.get_current_session() == tmp_config_path

        # An empty value clears the selection again
        asyncio.run(select(service, "session", ""))
        assert service._runconf.get_current_session() is None

    def test_initialise_matches_boot(self, booted):
        init = asyncio.run(booted.service.initialise(sentinel.request, FakeContext()))

        assert init == booted.init

    def test_consolidated_config_is_offered_as_session(self, booted, tmp_config_path):
        assert str(tmp_config_path) in list(booted.init.dropdowns["session"].values)

    @pytest.mark.asyncio
    async def test_select_and_open_on_real_backend(
        self, dummy_context, tmp_config_path
    ):
        service = RunconfService()
        request = BootRequest(
            apparatus=dummy_context.apparatus,
            manager_type=str(dummy_context.repo_type),
            conf_directory=str(dummy_context.conf_directory),
            output_directory=str(dummy_context.output_directory),
        )
        try:
            await service.boot(request, FakeContext())
            await select(service, "session", str(tmp_config_path))
            reply = await open_config(service)
        finally:
            shutdown_executor(service)

        assert reply.response.outcome == OutcomeFlag.SUCCESS, reply.response
        assert service._runconf.configuration is not None
        assert reply.groups

    @pytest.mark.asyncio
    async def test_toggle_round_trip_on_real_backend(
        self, dummy_context, tmp_config_path
    ):
        service = RunconfService()
        request = BootRequest(
            apparatus=dummy_context.apparatus,
            manager_type=str(dummy_context.repo_type),
            conf_directory=str(dummy_context.conf_directory),
            output_directory=str(dummy_context.output_directory),
        )
        try:
            await service.boot(request, FakeContext())
            await select(service, "session", str(tmp_config_path))
            opened = await open_config(service)
            toggles = [
                n
                for g in opened.groups
                if g.node_group == NodeGroup.TOGGLES
                for n in g.nodes
                if n.node_state == NodeStatusRpc.INCLUDED
            ]
            path = list(toggles[0].node_path)

            off = await set_node(
                service, path, node_status_value=NodeStatusRpc.EXCLUDED
            )
            read = await get_node(service, path)
            on = await set_node(service, path, node_status_value=NodeStatusRpc.INCLUDED)
        finally:
            shutdown_executor(service)

        assert off.response.outcome == OutcomeFlag.SUCCESS, off.response
        assert path in [list(n.node_path) for n in off.nodes]
        assert read.nodes[0].node_state == NodeStatusRpc.EXCLUDED
        assert on.response.outcome == OutcomeFlag.SUCCESS, on.response

    @pytest.mark.asyncio
    async def test_groups_and_info_on_real_backend(
        self, dummy_context, tmp_config_path
    ):
        service = RunconfService()
        request = BootRequest(
            apparatus=dummy_context.apparatus,
            manager_type=str(dummy_context.repo_type),
            conf_directory=str(dummy_context.conf_directory),
            output_directory=str(dummy_context.output_directory),
        )
        try:
            await service.boot(request, FakeContext())
            before = await config_info(service)
            await select(service, "session", str(tmp_config_path))
            opened = await open_config(service)
            groups = await node_groups(service)
            info = await config_info(service)
        finally:
            shutdown_executor(service)

        assert not before.config_open
        assert groups.response.outcome == OutcomeFlag.SUCCESS, groups.response
        assert [g.group_id for g in groups.groups] == [
            g.group_id for g in opened.groups
        ]
        assert info.config_open
        assert info.session_name == "local-1x1-config"
        assert info.config_tree

    @pytest.mark.asyncio
    async def test_reset_on_real_backend(self, dummy_context, tmp_config_path):
        service = RunconfService()
        request = BootRequest(
            apparatus=dummy_context.apparatus,
            manager_type=str(dummy_context.repo_type),
            conf_directory=str(dummy_context.conf_directory),
            output_directory=str(dummy_context.output_directory),
        )
        try:
            await service.boot(request, FakeContext())
            await select(service, "session", str(tmp_config_path))
            opened = await open_config(service)
            path = next(
                list(n.node_path)
                for g in opened.groups
                if g.node_group == NodeGroup.TOGGLES
                for n in g.nodes
                if n.node_state == NodeStatusRpc.INCLUDED
            )
            await set_node(service, path, node_status_value=NodeStatusRpc.EXCLUDED)
            reply = await reset_nodes(service)
            after = await get_node(service, path)
        finally:
            shutdown_executor(service)

        assert reply.response.outcome == OutcomeFlag.SUCCESS, reply.response
        assert after.nodes[0].node_state == NodeStatusRpc.INCLUDED

    @pytest.mark.asyncio
    async def test_empty_conf_directory_aborts_internal(self, tmp_path, save_path):
        request = BootRequest(
            apparatus="dummy",
            manager_type="local",
            conf_directory=str(tmp_path),
            output_directory=str(save_path),
        )
        service = RunconfService()

        try:
            with pytest.raises(Aborted) as exc:
                await service.boot(request, FakeContext())
        finally:
            shutdown_executor(service)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert "Cannot find any configuration files" in exc.value.details
        assert service._runconf is None