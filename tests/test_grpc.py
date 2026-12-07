"""
Tests for the gRPC servicer (runconf_ui.grpc_service.runconf_service).

Integration tests boot a real Runconf against the consolidated example config
provided by conftest.py.
"""

import asyncio
import inspect
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, sentinel

import grpc
import pytest
import pytest_asyncio
from runconfschema.bootstrap_pb2 import BootRequest
from runconfschema.configuration_access_pb2 import Initialisation
from runconfschema.state_pb2 import ResponseNodeStatus

from runconf_ui import RepoManagerType, RunconfContext
from runconf_ui.exceptions import RunconfGrpcAbort, RunconfUIException
from runconf_ui.grpc_service import runconf_service as svc_mod
from runconf_ui.grpc_service.mixins import LockedMixin, QueueMixin
from runconf_ui.grpc_service.runconf_service import (
    RunconfService,
    ServiceState,
    requires,
)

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
    monkeypatch.setattr(svc_mod, "Runconf", cls)
    return cls


@pytest.fixture
def deps(monkeypatch, runconf_cls, backend):
    """Additionally replace the BootRequest -> context helper."""
    ctx = make_context()
    ctx_factory = MagicMock(name="context_from_boot_request", return_value=ctx)
    monkeypatch.setattr(svc_mod, "context_from_boot_request", ctx_factory)
    return SimpleNamespace(
        runconf_cls=runconf_cls, ctx_factory=ctx_factory, backend=backend, ctx=ctx
    )


def shutdown_executor(service) -> None:
    executor = getattr(service, "_executor", None)
    if executor is not None:
        executor.shutdown(wait=True)


@pytest.fixture
def service():
    svc = RunconfService()
    yield svc
    shutdown_executor(svc)


@pytest.fixture
def grpc_context():
    return FakeContext()


async def boot(service, grpc_context, request=sentinel.boot_request):
    return await service.boot(request, grpc_context)


async def initialise(service, grpc_context, request=sentinel.init_request):
    return await service.initialise(request, grpc_context)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_new_service_has_no_backend(service):
    assert service._runconf is None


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
    async def test_stores_backend_on_service(self, service, grpc_context, deps):
        await boot(service, grpc_context)

        assert service._runconf is deps.backend

    @pytest.mark.asyncio
    async def test_returns_initialisation_message(self, service, grpc_context, deps):
        init = await boot(service, grpc_context)

        assert isinstance(init, Initialisation)
        assert init.daq_version == "v5.2.0"
        assert init.apparatus == "np04"
        assert dict(init.structure) == {"version": "v5.1.0"}

    @pytest.mark.asyncio
    async def test_dropdowns_contain_versions_and_sessions(
        self, service, grpc_context, deps
    ):
        init = await boot(service, grpc_context)

        assert set(init.dropdowns.keys()) == {"version", "session"}
        assert list(init.dropdowns["version"].values) == ["v5.1.0", "v5.2.0"]
        assert list(init.dropdowns["session"].values) == ["session-a", "session-b"]

    @pytest.mark.asyncio
    async def test_does_not_abort(self, service, grpc_context, deps):
        await boot(service, grpc_context)

        assert grpc_context.aborted is None

    @pytest.mark.asyncio
    async def test_sends_revision_in_trailing_metadata(
        self, service, grpc_context, deps
    ):
        await boot(service, grpc_context)

        assert grpc_context.trailing_metadata == ((service.revision_key, "0"),)

    @pytest.mark.asyncio
    async def test_moves_service_to_booted(self, service, grpc_context, deps):
        deps.backend.configuration = None

        await boot(service, grpc_context)

        assert service.state is ServiceState.BOOTED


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
    async def test_missing_default_version_becomes_empty_string(
        self, service, grpc_context, deps
    ):
        deps.backend.get_default_version.return_value = None

        init = await boot(service, grpc_context)

        assert dict(init.structure) == {"version": ""}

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

    @pytest.mark.asyncio
    async def test_choices_map_display_string_back_to_original_object(
        self, service, grpc_context, deps
    ):
        v1, v2 = FakeVersion("v5.1.0"), FakeVersion("v5.2.0")
        deps.backend.get_daq_versions.return_value = [v1, v2]

        await boot(service, grpc_context)

        assert service._choices["version"] == {"v5.1.0": v1, "v5.2.0": v2}
        assert service._choices["session"] == {
            "session-a": "session-a",
            "session-b": "session-b",
        }

    @pytest.mark.asyncio
    async def test_dropdown_order_follows_backend_order(
        self, service, grpc_context, deps
    ):
        deps.backend.get_sessions.return_value = ["zulu", "alpha", "mike"]

        init = await boot(service, grpc_context)

        assert list(init.dropdowns["session"].values) == ["zulu", "alpha", "mike"]

    @pytest.mark.asyncio
    async def test_empty_backend_lists_give_empty_dropdowns(
        self, service, grpc_context, deps
    ):
        deps.backend.get_daq_versions.return_value = []
        deps.backend.get_sessions.return_value = []

        init = await boot(service, grpc_context)

        assert list(init.dropdowns["version"].values) == []
        assert list(init.dropdowns["session"].values) == []

    @pytest.mark.asyncio
    async def test_values_with_same_string_form_are_collapsed(
        self, service, grpc_context, deps
    ):
        first, second = FakeVersion("v5.1.0"), FakeVersion("v5.1.0")
        deps.backend.get_daq_versions.return_value = [first, second]

        init = await boot(service, grpc_context)

        assert list(init.dropdowns["version"].values) == ["v5.1.0"]
        assert service._choices["version"]["v5.1.0"] is second  # last one wins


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

    @pytest.mark.asyncio
    async def test_second_boot_keeps_original_backend(
        self, service, grpc_context, deps
    ):
        await boot(service, grpc_context)
        original = service._runconf

        with pytest.raises(Aborted):
            await boot(service, grpc_context)

        assert service._runconf is original
        deps.runconf_cls.assert_called_once()


# ---------------------------------------------------------------------------
# boot: expected failures -> INTERNAL, state reset
# ---------------------------------------------------------------------------

EXPECTED_ERRORS = [
    pytest.param(RunconfUIException("ui broke"), id="RunconfUIException"),
    pytest.param(KeyError("missing key"), id="KeyError"),
    pytest.param(ValueError("bad value"), id="ValueError"),
    pytest.param(OSError("disk gone"), id="OSError"),
    pytest.param(FileNotFoundError("no configs"), id="FileNotFoundError"),
]


class TestBootExpectedFailures:
    def test_expected_errors_tuple_is_what_tests_assume(self):
        assert set(svc_mod._EXPECTED_ERRORS) == {
            RunconfUIException,
            KeyError,
            ValueError,
            OSError,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", EXPECTED_ERRORS)
    async def test_runconf_constructor_failure_aborts_internal(
        self, service, grpc_context, deps, error
    ):
        deps.runconf_cls.side_effect = error

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert exc.value.details.startswith("Failed to initialize Runconf service:")
        assert str(error) in exc.value.details
        assert service._runconf is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "method",
        [
            "get_current_version",
            "get_default_version",
            "get_daq_versions",
            "get_sessions",
        ],
    )
    @pytest.mark.parametrize("error", EXPECTED_ERRORS)
    async def test_failure_while_building_initialisation_resets_state(
        self, service, grpc_context, deps, method, error
    ):
        getattr(deps.backend, method).side_effect = error

        with pytest.raises(Aborted) as exc:
            await boot(service, grpc_context)

        assert exc.value.code == grpc.StatusCode.INTERNAL
        assert service._runconf is None

    @pytest.mark.asyncio
    async def test_can_boot_again_after_expected_failure(
        self, service, grpc_context, deps
    ):
        deps.runconf_cls.side_effect = [OSError("first try fails"), deps.backend]

        with pytest.raises(Aborted):
            await boot(service, grpc_context)
        init = await boot(service, grpc_context)

        assert service._runconf is deps.backend
        assert init.apparatus == "np04"
        assert deps.runconf_cls.call_count == 2


# ---------------------------------------------------------------------------
# boot: unexpected failures
# ---------------------------------------------------------------------------


class TestBootUnexpectedFailures:
    @pytest.mark.asyncio
    async def test_unexpected_error_from_runconf_propagates_unwrapped(
        self, service, grpc_context, deps
    ):
        deps.runconf_cls.side_effect = RuntimeError("kaboom")

        with pytest.raises(RuntimeError, match="kaboom"):
            await boot(service, grpc_context)

        assert service._runconf is None  # never assigned

    @pytest.mark.asyncio
    async def test_context_helper_failure_propagates_and_skips_runconf(
        self, service, grpc_context, deps
    ):
        deps.ctx_factory.side_effect = ValueError("bad boot request")

        with pytest.raises(ValueError, match="bad boot request"):
            await boot(service, grpc_context)

        deps.runconf_cls.assert_not_called()
        assert service._runconf is None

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
# Lifecycle state and @rpc guards
# ---------------------------------------------------------------------------

# Guards as in the pre-mixin backend. Stub handlers are only checked for refusals.
NEEDS_BOOT = [
    "initialise",
    "select_dropdown",
    "open_configuration",
    "get_configuration_info",  # reports config_open itself, so no open config needed
]
NEEDS_OPEN = ["get_node_state", "set_node_state"]
ALL_RPCS = ["boot", *NEEDS_BOOT, *NEEDS_OPEN, "runconf_command"]
# Still empty stubs: safe to call with a bare mock backend
BOOT_LEVEL_STUBS = [n for n in NEEDS_BOOT if n != "initialise"]


def set_state(service, state: ServiceState) -> None:
    if state is ServiceState.NOT_BOOTED:
        service._runconf = None
        return
    service._runconf = MagicMock(name="Runconf()")
    service._runconf.configuration = (
        None if state is ServiceState.BOOTED else MagicMock(name="Configuration")
    )


class TestServiceState:
    def test_new_service_is_not_booted(self, service):
        assert service.state is ServiceState.NOT_BOOTED

    def test_backend_without_configuration_is_booted(self, service):
        set_state(service, ServiceState.BOOTED)
        assert service.state is ServiceState.BOOTED

    def test_backend_with_configuration_is_open(self, service):
        set_state(service, ServiceState.CONFIG_OPEN)
        assert service.state is ServiceState.CONFIG_OPEN


class TestRequiresGuard:
    def test_allows_listed_state(self, service):
        requires(ServiceState.NOT_BOOTED)(service)  # no exception

    def test_refuses_with_failed_precondition_by_default(self, service):
        with pytest.raises(RunconfGrpcAbort) as exc:
            requires(ServiceState.CONFIG_OPEN)(service)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == "Not booted; call boot first"

    def test_message_names_the_missing_step(self, service):
        set_state(service, ServiceState.BOOTED)

        with pytest.raises(RunconfGrpcAbort) as exc:
            requires(ServiceState.CONFIG_OPEN)(service)

        assert (
            exc.value.details == "No configuration open; call open_configuration first"
        )

    def test_custom_code_and_details(self, service):
        set_state(service, ServiceState.BOOTED)
        guard = requires(
            ServiceState.NOT_BOOTED, code=grpc.StatusCode.ABORTED, details="nope"
        )

        with pytest.raises(RunconfGrpcAbort) as exc:
            guard(service)

        assert (exc.value.code, exc.value.details) == (grpc.StatusCode.ABORTED, "nope")


class TestRpcHandlers:
    @pytest.mark.parametrize("name", ALL_RPCS)
    def test_rpcs_are_async_handlers(self, name):
        assert inspect.iscoroutinefunction(getattr(RunconfService, name))

    def test_subscribe_is_not_wrapped(self):
        assert not inspect.iscoroutinefunction(RunconfService.subscribe)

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
        set_state(service, ServiceState.BOOTED)

        with pytest.raises(Aborted) as exc:
            await getattr(service, name)(sentinel.request, grpc_context)

        assert exc.value.code == grpc.StatusCode.FAILED_PRECONDITION
        assert exc.value.details == (
            "No configuration open; call open_configuration first"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [ServiceState.BOOTED, ServiceState.CONFIG_OPEN])
    async def test_boot_refused_once_booted(self, service, grpc_context, state):
        set_state(service, state)

        with pytest.raises(Aborted) as exc:
            await service.boot(sentinel.request, grpc_context)

        assert exc.value.code == grpc.StatusCode.ALREADY_EXISTS

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [ServiceState.BOOTED, ServiceState.CONFIG_OPEN])
    @pytest.mark.parametrize("name", BOOT_LEVEL_STUBS)
    async def test_boot_level_rpcs_allowed_once_booted(
        self, service, grpc_context, name, state
    ):
        set_state(service, state)

        await getattr(service, name)(sentinel.request, grpc_context)

        assert grpc_context.aborted is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", list(ServiceState))
    async def test_runconf_command_is_never_refused(self, service, grpc_context, state):
        set_state(service, state)

        await service.runconf_command(sentinel.request, grpc_context)

        assert grpc_context.aborted is None

    @pytest.mark.asyncio
    async def test_refusal_does_not_hold_the_lock(self, service, grpc_context):
        with pytest.raises(Aborted):
            await service.get_node_state(sentinel.request, grpc_context)

        assert not service._lock.locked()


# ---------------------------------------------------------------------------
# Mixins wired into the service
# ---------------------------------------------------------------------------


class TestServiceMixins:
    def test_service_uses_both_mixins(self, service):
        assert isinstance(service, LockedMixin)
        assert isinstance(service, QueueMixin)

    def test_lock_is_ready(self, service):
        assert isinstance(service._lock, asyncio.Lock)
        assert not service._lock.locked()

    def test_backend_executor_is_set_up(self, service):
        assert service._executor._max_workers == 1

    def test_subscription_state_is_set_up(self, service):
        assert service._subscribers == set()
        assert service._pending == []
        assert service._revision == 0
        assert not service.quit_requested.is_set()

    def test_instances_do_not_share_state(self):
        a, b = RunconfService(), RunconfService()
        try:
            assert a._executor is not b._executor
            assert a._subscribers is not b._subscribers
            assert a.quit_requested is not b.quit_requested
        finally:
            shutdown_executor(a)
            shutdown_executor(b)

    @pytest.mark.asyncio
    async def test_run_in_thread_uses_backend_thread(self, service):
        name = await service.run_in_thread(lambda: threading.current_thread().name)

        assert name.startswith("runconf-backend")

    def test_publish_and_flush_reach_subscribers(self, service):
        q: asyncio.Queue = asyncio.Queue()
        service._subscribers.add(q)

        service.publish(nodes=ResponseNodeStatus())
        service.flush()

        assert q.get_nowait().revision == 1


# ---------------------------------------------------------------------------
# Internal helpers called before boot
# ---------------------------------------------------------------------------


class TestInternalsBeforeBoot:
    def test_initialisation_requires_backend(self, service):
        with pytest.raises(AssertionError, match="not initialized"):
            service._initialisation()

    def test_dropdowns_requires_backend(self, service):
        with pytest.raises(AssertionError, match="not initialized"):
            service._dropdowns()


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
    def test_apparatus_comes_from_request(self, booted):
        assert booted.init.apparatus == "dummy"

    def test_real_boot_leaves_service_booted_without_config(self, booted):
        assert booted.service.state is ServiceState.BOOTED

    def test_initialise_matches_boot(self, booted):
        init = asyncio.run(booted.service.initialise(sentinel.request, FakeContext()))

        assert init == booted.init

    def test_local_repo_version_is_conf_directory(self, booted, tmp_config_path):
        conf_dir = str(tmp_config_path.parent)
        assert booted.init.daq_version == conf_dir
        assert list(booted.init.dropdowns["version"].values) == [conf_dir]

    def test_local_repo_has_no_default_version(self, booted):
        assert dict(booted.init.structure) == {"version": ""}

    def test_consolidated_config_is_offered_as_session(self, booted, tmp_config_path):
        assert str(tmp_config_path) in list(booted.init.dropdowns["session"].values)

    def test_session_choice_maps_back_to_path(self, booted, tmp_config_path):
        assert (
            booted.service._choices["session"][str(tmp_config_path)] == tmp_config_path
        )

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