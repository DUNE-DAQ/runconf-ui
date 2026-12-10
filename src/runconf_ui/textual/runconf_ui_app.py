"""
Textual application for controlling runconf-shifter-ui.
"""

from importlib.metadata import version
from typing import Any, ClassVar

from textual import on, work
from textual.app import App
from textual.css.query import DOMQuery

from runconf_ui.runconf import Runconf
from runconf_ui.textual import messages as runconf_msg
from runconf_ui.textual.screens import (
    CreateScreen,
    ExceptionScreen,
    HelpScreen,
    MainScreen,
    QuitScreen,
)
from runconf_ui.textual.screens.popup_screens import LoadingScreen
from runconf_ui.textual.widgets import (
    AdjustableAttributeTabs,
    ConfigTreePanel,
    FileSelect,
    IncludeExcludeTabs,
    OptionsPanel,
    RichTreeTabbed,
)
from runconf_ui.utils import get_logger

# No neat way to type this sadly
NodeIterator = list[tuple[DOMQuery, Any]]


class RunconfUIApp(App):
    """Main Textual application for runconf-shifter-ui.

    Manages the TUI interface for selecting and configuring DAQ sessions,
    displaying configuration trees, and managing include/exclude and adjustable
    attributes through an interactive terminal interface.
    """

    CSS_PATH: ClassVar[str] = "runconf_shifter_ui.tcss"
    BINDINGS: ClassVar[list] = [("ctrl+q", "quit", "Quit")]

    #: Named screen modes for the application. Uses ``switch_mode`` to set the
    #: active base screen. Each entry gets its own screen stack so that
    #: ``app.query()`` correctly searches the active screen's widget tree.
    MODES: ClassVar[dict] = {
        "main": MainScreen,
    }
    DEFAULT_MODE: ClassVar[str] = "main"

    # These are still registered as named screens for push/pop overlays
    SCREENS: ClassVar[dict] = {
        "help": HelpScreen,
    }

    def __init__(self, backend: Runconf, *args, **kwargs):
        """Initialize RunconfUIApp.

        :param backend: The RunconfUIBackend instance managing configuration logic
        :param args: Positional arguments passed to App
        :param kwargs: Keyword arguments passed to App
        """
        super().__init__(*args, **kwargs)
        self.backend = backend
        # Revision of the shared state on screen (gRPC backends only), so a change
        # this frontend already shows, such as its own, is not drawn twice
        self._shown_revision = 0
        get_logger().debug("Initialised application")

    def on_mount(self) -> None:
        """Initialize the application on Textual mount event.

        Sets theme, title, and initializes file selectors.
        """
        get_logger().debug("Mounting")
        self.theme = "catppuccin-latte"
        self.title = f"Runconf-Shifter-UI v{version('runconf_ui')}"
        self.switch_mode("main")
        if self._is_shared:
            # Redraw when any frontend (this one included) changes the shared state
            self.backend.add_listener(  # type: ignore[attr-defined]
                lambda change: self.post_message(
                    runconf_msg.SharedStateChangedMessage(change)
                )
            )
        self.push_screen(LoadingScreen("Initialising..."))
        self.call_after_refresh(self._init_file_selects)
        get_logger().debug("Mounted")

    @property
    def _is_shared(self) -> bool:
        """Whether the backend's state is shared with other frontends (gRPC)."""
        return getattr(self.backend, "add_listener", None) is not None

    # ------------------------------------------------------------------ #
    # Changes made by other frontends                                      #
    # ------------------------------------------------------------------ #

    @on(runconf_msg.SharedStateChangedMessage)
    def handle_shared_state_changed(
        self, event: runconf_msg.SharedStateChangedMessage
    ) -> None:
        change = event.change
        if change.kind == "shutdown":
            self.exit(message=f"The runconf-ui server shut down: {change.message}")
            return
        if change.kind == "disconnected":
            self.handle_exception_popup(
                Exception(f"Lost the connection to the server: {change.message}")
            )
            return
        if change.revision <= self._shown_revision:
            return  # already on screen, e.g. this frontend's own change

        get_logger().debug(
            f"Showing shared {change.kind} at revision {change.revision}"
        )
        if change.kind == "snapshot":
            # Dropdowns, opening or resetting: the node structure may have changed
            self._show_file_selection()
            self._refresh_included_info(load_fresh=True)
        else:
            self._refresh_included_info(load_fresh=False)

    def _show_file_selection(self) -> None:
        """Show the shared version / session selection on the file selects."""
        for file_select in self.query(FileSelect):
            file_select.show_selection(
                self.backend.get_daq_versions(),
                self.backend.get_current_version(),
                self.backend.get_sessions(),
                self.backend.get_current_session(),
            )

    # ------------------------------------------------------------------ #
    # File select handlers                                                 #
    # ------------------------------------------------------------------ #

    @on(runconf_msg.DaqVersionSelectedMessage)
    def handle_version_selected(self, event: runconf_msg.DaqVersionSelectedMessage):
        get_logger().info(f"Selected daq version: {event.daq_version}")
        self.push_screen(LoadingScreen("Scanning for available sessions..."))  # ← first
        self._fetch_sessions_worker(event.daq_version)

    @work(thread=True)
    def _fetch_sessions_worker(self, daq_version) -> None:
        try:
            self.backend.set_daq_version(daq_version)  # ← moved into worker
            sessions = self.backend.get_sessions()
            get_logger().debug(f"Available Sessions: {sessions}")
            self.app.call_from_thread(self._apply_sessions, sessions)
        except Exception as e:
            get_logger().exception(e)
            self.app.call_from_thread(self._on_config_failed_popup, e)

    def _apply_sessions(self, sessions) -> None:
        """Populate session selects and dismiss the loading screen.

        :param sessions: List of available DAQ sessions
        """
        for file_select in self.query(FileSelect):
            file_select.enable_session_select()
            file_select.update_sessions(sessions)
        if isinstance(self.screen, LoadingScreen):
            self.pop_screen()

    @on(runconf_msg.DaqSessionSelectedMessage)
    def handle_session_selected(self, event: runconf_msg.DaqSessionSelectedMessage):
        self.backend.set_daq_session(event.daq_session)
        get_logger().info(f"Selected daq session: {event.daq_session}")
        for file_select in self.query(FileSelect):
            file_select.enable_open_button()

    # ------------------------------------------------------------------ #
    # Config load handlers                                                 #
    # ------------------------------------------------------------------ #

    @on(runconf_msg.LoadConfigMessage)
    def handle_load_config(self, _: runconf_msg.LoadConfigMessage) -> None:
        get_logger().debug("Pushing config load")
        if isinstance(self.screen, LoadingScreen):
            self.pop_screen()

        self.push_screen(LoadingScreen("Opening Configuration..."))
        self._load_config_worker()

    @work(thread=True)
    def _load_config_worker(self) -> None:
        try:
            self.backend.open_selected_session()
            self.app.call_from_thread(self._on_config_loaded)
        except Exception as e:
            self.app.call_from_thread(self._on_config_failed_popup, e)

    def _on_config_loaded(self) -> None:
        self.pop_screen()
        self._refresh_included_info(load_fresh=True)
        self.refresh()

    def _on_config_failed_popup(self, e: Exception) -> None:
        self.pop_screen()  # dismiss the loading screen first
        self.handle_exception_popup(e)

    # ------------------------------------------------------------------ #
    # Quit / create / help handlers                                        #
    # ------------------------------------------------------------------ #

    @on(runconf_msg.OpenQuitMenuMessage)
    def handle_open_quit(self):
        self.push_screen(QuitScreen(self.backend.configuration is not None))

    @on(runconf_msg.OpenCreateMenuMessage)
    def handle_open_create(self):
        self.push_screen(CreateScreen())

    @on(runconf_msg.QuitAndSaveMessage)
    def handle_quit_save(self):
        try:
            self.backend.save_config()
        except Exception as e:
            self.handle_exception_popup(e)
        self.exit()

    @on(runconf_msg.QuitAndScrapMessage)
    def handle_quit_scrap(self):
        self.exit()

    @on(runconf_msg.CancelQuitMessage)
    def handle_cancel_quit(self):
        self.pop_screen()

    @on(runconf_msg.OpenHelpMenuMessage)
    def handle_help(self):
        self.push_screen("help")

    def handle_exception_popup(self, exception: Exception) -> None:
        get_logger().error(f"Error during operation: {exception}")
        self.push_screen(ExceptionScreen(str(exception)))

    # ------------------------------------------------------------------ #
    # Node toggle handler                                                  #
    # ------------------------------------------------------------------ #

    @on(runconf_msg.NodeToggledMessage)
    def handle_node_toggled(self, event: runconf_msg.NodeToggledMessage):
        get_logger().info(f"Toggled {event.group_id} : {event.widget_id}")

        self.backend.toggle(event.group_id, event.widget_id)
        self._refresh_included_info(load_fresh=False)

    @on(runconf_msg.ValueChangedMessage)
    def handle_value_changed(self, event: runconf_msg.ValueChangedMessage):
        get_logger().info(
            f"Value changed for {event.group_id} : {event.widget_id} -> {event.new_value}"
        )

        self.backend.set_value(event.group_id, event.widget_id, event.new_value)
        self._refresh_included_info(load_fresh=False)

    # ------------------------------------------------------------------ #
    # Shared UI refresh                                                    #
    # ------------------------------------------------------------------ #

    def _refresh_included_info(self, load_fresh: bool = False) -> None:

        get_logger().debug("Refreshing included info")
        # Read first: the cache may move on while we draw, and that change will
        # arrive as its own SharedStateChangedMessage
        revision = getattr(self.backend, "revision", None) if self._is_shared else None

        dis_info = self.backend.get_excludable_values()
        adj_info = self.backend.get_adjustable_values()
        tree_views = self.backend.get_tree_views()
        config_tree = self.backend.get_config_tree()

        pairs: NodeIterator = [
            (self.query(IncludeExcludeTabs), dis_info),
            (self.query(AdjustableAttributeTabs), adj_info),
            (self.query(RichTreeTabbed), tree_views),
            (self.query(ConfigTreePanel), config_tree),
        ]
        for widgets, data in pairs:
            if not widgets:
                continue

            for widget in widgets:
                widget.load(data) if load_fresh else widget.update(data)
                get_logger().debug("Loading %s to %s", data, widget.id)

        opts_panel = self.query(OptionsPanel)
        if opts_panel:
            get_logger().debug("Loading options")
            if self.backend.configuration is None:
                opts_panel.first().disable_selected()
                get_logger().debug("Disabling Opts")
            else:
                opts_panel.first().enable_all()
                get_logger().debug("Enabling Opts")

        file_select = self.query(FileSelect)
        if file_select:
            file_select.first().update_text(self.backend.info_text)

        if revision is not None:
            self._shown_revision = max(self._shown_revision, revision)
        self.refresh()

    def _init_file_selects(self) -> None:
        if self._is_shared and self.backend.get_current_version() is not None:
            # Joining a server another frontend already uses: show its selection
            # (and any open config) rather than applying defaults, which would
            # send a new selection and reset the shared session for everyone
            self._join_shared_state()
            return
        try:
            versions = self.backend.get_daq_versions()
            get_logger().debug(f"Initialising file selects with {versions}")
            for file_select in self.query(FileSelect):
                file_select.update_versions(versions)
                file_select.set_default_version(self.backend.get_default_version())
                file_select.refresh()
                if isinstance(self.screen, LoadingScreen):
                    self.pop_screen()
        except Exception as e:
            get_logger().exception(e)
            if isinstance(self.screen, LoadingScreen):
                self.pop_screen()
            self.handle_exception_popup(e)

    def _join_shared_state(self) -> None:
        try:
            self._show_file_selection()
            self._refresh_included_info(load_fresh=True)
        except Exception as e:
            get_logger().exception(e)
            self.handle_exception_popup(e)
        finally:
            if isinstance(self.screen, LoadingScreen):
                self.pop_screen()