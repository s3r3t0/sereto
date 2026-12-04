"""Unified SeReTo TUI application.
This module provides the single continuous TUI that pushes screens on top
of each other. The entry point is :func:`launch_tui`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from textual.app import App
from textual.binding import Binding
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen, Screen
from textual.timer import Timer

from sereto.exceptions import SeretoValueError
from sereto.models.settings import Settings
from sereto.project import Project, is_project_dir
from sereto.settings import load_settings_function
from sereto.tui.plugins import TuiPlugin as TuiPlugin
from sereto.tui.plugins import register_tui_alias
from sereto.tui.plugins import register_tui_plugin as register_tui_plugin
from sereto.tui.project import ProjectBrowserScreen
from sereto.tui.watcher import ProjectsDirWatcher, ProjectWatcher


class PoppableScreen(Screen[None]):
    """Base for screens that exit via Escape with priority over child widgets."""

    BINDINGS = [Binding("escape", "pop_screen", "Back", priority=True)]

    def action_pop_screen(self) -> None:
        app = cast("SeretoUnifiedApp", self.app)
        app.pop_screen()


# ── File-system change messages ────────────────────────────────────────────────
RELOAD_DEBOUNCE = 0.2
"""Seconds without further file-system changes before the TUI reloads (coalesces bursts of events into one reload)."""


class ProjectFilesChanged(Message, bubble=False):
    """Posted to the app (from the watcher thread) when files of the watched project changed."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path


class ProjectsDirChanged(Message, bubble=False):
    """Posted to the app (from the watcher thread) when a project was added to, removed from or renamed in the
    projects directory, or the identity files (e.g. `config.json` with the ID and name) of any project changed."""


class SeretoUnifiedApp(App[None]):
    """The single continuous SeReTo TUI.

    Screens are pushed on top of each other; the base is always
    :class:`ProjectBrowserScreen`.

    File-system changes made outside the TUI flow through a single pipeline: the watchers' observer threads post
    `ProjectFilesChanged`/`ProjectsDirChanged` to the app, which debounces them (`RELOAD_DEBOUNCE`), reloads the data
    and increments `project_revision`/`projects_revision`. Screens displaying project data watch these reactives and
    rebuild themselves accordingly.
    """

    CSS_PATH = ["app.tcss", "finding.tcss"]
    TITLE = "SeReTo"
    SUB_TITLE = "Security Reporting Tool"

    # Override the default (hidden) Ctrl+Q binding so it appears in the footer.
    BINDINGS = [Binding("ctrl+q", "quit", "Quit", priority=True)]

    project_revision: reactive[int] = reactive(0, init=False)
    """Incremented after the current project was re-read from disk."""
    projects_revision: reactive[int] = reactive(0, init=False)
    """Incremented after the list of projects (or a project's identity) changed on disk."""

    def __init__(
        self,
        entry_point: str | None = None,
        project: Project | None = None,
        plugin_context: object | None = None,
        *,
        settings: Settings | None = None,
        exit_after_action: bool = False,
    ) -> None:
        super().__init__()
        self.settings = settings if settings is not None else load_settings_function()
        self.entry_point = entry_point
        self._exit_after_action = exit_after_action
        self.plugin_context = plugin_context
        self._watching = False
        self._project_watcher: ProjectWatcher | None = None
        self._projects_watcher: ProjectsDirWatcher | None = None
        self._project_reload_timer: Timer | None = None
        self._projects_reload_timer: Timer | None = None
        self._reload_failed = False
        self._current_project: Project | None = None
        self.selected_project_version: str | None = None
        self.categories: list[str] = []
        try:
            if project is not None and is_project_dir(project.path):
                self.current_project = project
                self.selected_project_version = str(project.config.last_version)
                self.categories = sorted(c.upper() for c in project.settings.categories)
        except Exception:
            self.current_project = None
            self.selected_project_version = None
            self.categories = []

    @property
    def project(self) -> Project:
        """Enforces current_project to be not None, consumed by :class:`~sereto.tui.finding.SearchWidget`
        and :class:`~sereto.tui.finding.AddSubFindingScreen`."""
        if self.current_project is None:
            raise SeretoValueError("no project selected")
        return self.current_project

    @property
    def current_project(self) -> Project | None:
        """The active project, whose directory is watched for changes."""
        return self._current_project

    @current_project.setter
    def current_project(self, project: Project | None) -> None:
        self._current_project = project
        self._sync_project_watcher()

    def on_mount(self) -> None:
        self._watching = True
        self.push_screen(ProjectBrowserScreen())
        self._start_projects_watcher()
        self._sync_project_watcher()

    def on_unmount(self) -> None:
        self._watching = False
        for watcher in (self._project_watcher, self._projects_watcher):
            if watcher is not None:
                watcher.stop()
        self._project_watcher = None
        self._projects_watcher = None

    def action_focus_search(self) -> None:
        """Focus the finding search input and refresh the project browser detail panel."""
        from sereto.tui.finding import FindingSearchScreen

        for screen in reversed(self.screen_stack):
            if isinstance(screen, FindingSearchScreen):
                screen.action_focus_search()

        for screen in self.screen_stack:
            if isinstance(screen, ProjectBrowserScreen):
                screen.refresh_content()
                break

    # ── File-system change propagation ─────────────────────────────────────────
    # watcher thread → post message → debounce (timer) → reload → increment revision → screens rebuild
    def _start_projects_watcher(self) -> None:
        watcher = ProjectsDirWatcher(self.settings.projects_path, lambda: self.post_message(ProjectsDirChanged()))
        try:
            watcher.start()
        except OSError as exc:
            self.notify(
                f"Cannot watch projects directory, new and removed projects will not be detected: {exc}",
                severity="warning",
                timeout=5,
            )
            return
        self._projects_watcher = watcher

    def _sync_project_watcher(self, restart: bool = False) -> None:
        """Make sure the watcher observes the directory of the current project (while the app is running).

        Args:
            restart: Restart the watcher even if it watches the same path (e.g. after the directory was replaced).
        """
        path = self._current_project.path if self._watching and self._current_project is not None else None
        if self._project_watcher is not None:
            if self._project_watcher.path == path and not restart:
                return
            self._project_watcher.stop()
            self._project_watcher = None
        # A pending reload and a failed one belong to the previous project
        if self._project_reload_timer is not None:
            self._project_reload_timer.stop()
            self._project_reload_timer = None
        self._reload_failed = False
        if path is None:
            return
        watcher = ProjectWatcher(path, lambda: self.post_message(ProjectFilesChanged(path)))
        try:
            watcher.start()
        except OSError as exc:
            self.notify(
                f"Cannot watch project directory, external changes will not be detected: {exc}",
                severity="warning",
                timeout=5,
            )
        # Keep the (possibly not started) watcher, so a failure is not retried and reported on each project change
        self._project_watcher = watcher

    def _restart_timer(self, timer: Timer | None, callback: Callable[[], None]) -> Timer:
        if timer is not None:
            timer.stop()
        return self.set_timer(RELOAD_DEBOUNCE, callback)

    def on_project_files_changed(self, message: ProjectFilesChanged) -> None:
        # Late messages from the watcher of a previously selected project are dropped
        if self.current_project is None or message.path != self.current_project.path:
            return
        self._project_reload_timer = self._restart_timer(self._project_reload_timer, self.reload_project)

    def on_projects_dir_changed(self, _: ProjectsDirChanged) -> None:
        self._projects_reload_timer = self._restart_timer(self._projects_reload_timer, self._reload_projects)

    def _reload_projects(self) -> None:
        """Handle a changed list of projects and notify the screens (via `projects_revision`)."""
        self._projects_reload_timer = None
        if self._projects_watcher is not None:
            # Watch newly added project directories before re-reading them, so no change is missed in between
            self._projects_watcher.sync_project_dirs()
        if self.current_project is not None:
            if not is_project_dir(self.current_project.path):
                # The active project was removed: return to the project browser, which deactivates it
                while len(self.screen_stack) > 1 and not isinstance(self.screen, ProjectBrowserScreen):
                    self.pop_screen()
            elif self._project_watcher is not None and not self._project_watcher.watches_current_directory():
                # The project directory was replaced (e.g. moved away and another one moved to its path): the
                # watcher still observes the old directory, and the displayed data comes from it
                self._sync_project_watcher(restart=True)
                self.reload_project()
        self.projects_revision += 1

    def reload_project(self) -> None:
        """Re-read the current project from disk and notify the screens (via `project_revision`)."""
        if self._project_reload_timer is not None:
            self._project_reload_timer.stop()
            self._project_reload_timer = None
        project = self.current_project
        # A removed project is handled by `_reload_projects`
        if project is None or not is_project_dir(project.path):
            return
        try:
            project.reload()
        except Exception as exc:
            # E.g. a file just being written by an editor; its next change triggers another reload. Until then, the
            # previously loaded data is shown, and saving the configuration is rejected as it changed on disk.
            self._reload_failed = True
            self.notify(
                f"{exc}\n\nShowing the last successfully loaded data until the project can be read again.",
                title="Failed to reload project",
                severity="error",
                markup=False,
                timeout=10,
            )
            return
        if self._reload_failed:
            self._reload_failed = False
            self.notify("The project was reread successfully.", title="Project reloaded", timeout=3)
        versions = [str(v) for v in project.config.versions]
        if self.selected_project_version not in versions:
            previous = self.selected_project_version
            self.selected_project_version = str(project.config.last_version)
            if previous is not None:
                self.notify(
                    f"Version {previous} no longer exists, switched to {self.selected_project_version}.",
                    title="Version removed",
                    severity="warning",
                    markup=False,
                    timeout=8,
                )
        self.project_revision += 1

    # ── Auto-exit handling ─────────────────────────────────────────────────────
    def push_launch_screen(self, screen: Screen[Any]) -> None:
        if self._exit_after_action:

            def on_screen_changed(active: Screen[Any]) -> None:
                # Modal forms and previews above the launch screen are part of its workflow
                if active is not screen and (screen not in self.screen_stack or not isinstance(active, ModalScreen)):
                    self.cancel_launch_auto_exit()

            self.screen_change_signal.subscribe(self, on_screen_changed, immediate=True)
        self.push_screen(screen)

    def cancel_launch_auto_exit(self) -> None:
        if self._exit_after_action:
            self._exit_after_action = False
            self.screen_change_signal.unsubscribe(self)

    def finish_action(self, entry_point: str, message: str) -> bool:
        """Report success; exit only if auto-exit is still pending for this entry point."""
        if not self._exit_after_action or self.entry_point != entry_point:
            return False
        self.cancel_launch_auto_exit()
        self.exit(message=message)
        return True


# ── Built-in TUI actions registration ──────────────────────────────────────────
def _register_builtin_actions() -> None:
    """Register built-in actions into :data:`_ACTION_REGISTRY`.

    Plugin TUI actions are registered earlier, during
    :func:`~sereto.cli.cli.load_plugins`, by calling each plugin module's
    ``register_tui_actions(register_plugin)`` function. This function only
    handles the built-in actions that are always present.
    """
    from sereto.tui.config import ConfigPlugin, ConfigScreen
    from sereto.tui.finding import FindingsAddPlugin
    from sereto.tui.render import RenderPlugin

    # Register built-in plugins which are always available via button in the ProjectBrowserScreen
    for plugin in (FindingsAddPlugin, ConfigPlugin, RenderPlugin):
        register_tui_plugin(plugin)
    # Entry-point-only aliases (e.g. `sereto config targets add`); no button,
    # and ConfigScreen itself resolves which tab to open from app.entry_point.
    for entry_id in ConfigScreen.TABS:
        register_tui_alias(entry_id, lambda _app: ConfigScreen())


# ── Entry point ────────────────────────────────────────────────────────────────
async def launch_tui(
    entry_point: str | None = None,
    project: Project | None = None,
    plugin_context: object | None = None,
    *,
    exit_after_action: bool = False,
) -> None:
    """Launch the unified SeReTo TUI.

    Args:
        entry_point: Optional initial screen to push after the project browser.
            ``"findings_add"`` pushes :class:`~sereto.tui.finding.FindingSearchScreen`.
            ``"targets"`` pushes :class:`~sereto.tui.config.ConfigScreen` with the targets tab selected.
        project: Optional already-loaded project (e.g. from REPL context).
        plugin_context: Optional opaque object for the plugin whose entry point is
            being launched (e.g. CLI-supplied credentials/options).  Read back via
            ``app.plugin_context`` inside that plugin's own screen factory.
        exit_after_action: Exit when the entry workflow reports success (for
            example, after a new date is saved). Leaving the starting screen
            or tab disarms auto-exit for the rest of the session.
    """
    _register_builtin_actions()
    # First-run prompts run their own event loop, so keep them off the TUI loop.
    settings = await asyncio.to_thread(load_settings_function)
    app = SeretoUnifiedApp(
        entry_point=entry_point,
        project=project,
        plugin_context=plugin_context,
        settings=settings,
        exit_after_action=exit_after_action,
    )
    await app.run_async()
