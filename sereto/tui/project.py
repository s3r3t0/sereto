"""Project browser and project creation screens."""

from __future__ import annotations

import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter, ValidationError
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.screen import Screen
from textual.types import NoSelection
from textual.widgets import Button, Footer, Header, Input, Label, Rule, Select, Static

from sereto.enums import Risk
from sereto.exceptions import SeretoPathError
from sereto.models.config import ConfigModel
from sereto.project import Project, is_project_dir, new_project
from sereto.retest import add_retest
from sereto.sereto_types import TypeProjectId
from sereto.tui.plugins import get_tui_action_path, list_tui_actions
from sereto.tui.widgets.input import InputWithLabel

if TYPE_CHECKING:
    from sereto.tui.app import SeretoUnifiedApp


_PROJECT_ID_ADAPTER = TypeAdapter(TypeProjectId)


class NewProjectScreen(Screen[bool]):
    """Full-page form for creating a new SeReTo project.

    Dismisses with ``True`` when a project was created, ``False`` when cancelled.
    """

    SUB_TITLE = "New Project"

    BINDINGS = [Binding("escape", "cancel", "Cancel", priority=True)]

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="new-project-layout"):
            yield Label("Create a New Project", id="new-project-title")
            yield Rule()
            yield InputWithLabel(
                Input(placeholder="e.g. PT01234  (max 20 chars: a-z A-Z 0-9 . _ -)", id="new-project-id"),
                "Project ID",
            )
            yield InputWithLabel(
                Input(placeholder="e.g. Pentest", id="new-project-name"),
                "Name",
            )
            with Horizontal(id="new-project-buttons"):
                yield Button("Create", variant="success", id="new-project-create")
                yield Button("Cancel", variant="default", id="new-project-cancel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#new-project-id", Input).focus()

    @on(Input.Submitted)
    def _on_submitted(self) -> None:
        self._do_create()

    @on(Button.Pressed, "#new-project-create")
    def _on_create(self) -> None:
        self._do_create()

    @on(Button.Pressed, "#new-project-cancel")
    def _on_cancel(self) -> None:
        self.dismiss(False)

    def _do_create(self) -> None:
        id_input = self.query_one("#new-project-id", Input)
        name_input = self.query_one("#new-project-name", Input)

        project_id = id_input.value.strip()
        project_name = name_input.value.strip()

        if not project_id:
            self.notify("Project ID is required.", severity="warning")
            id_input.focus()
            return

        if not project_name:
            self.notify("Project name is required.", severity="warning")
            name_input.focus()
            return

        try:
            _PROJECT_ID_ADAPTER.validate_python(project_id)
        except ValidationError:
            self.notify(
                "Project ID must be 1–20 characters: letters, digits, '.', '_', '-'.",
                severity="error",
            )
            id_input.focus()
            return

        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        try:
            project = new_project(
                projects_path=app.settings.projects_path,
                templates_path=app.settings.templates_path,
                risk_due_dates=app.settings.risk_due_dates,
                id=project_id,
                name=project_name,
                people=app.settings.default_people,
            )
            app.current_project = project
        except SeretoPathError as exc:
            self.notify(str(exc), severity="error")
            return
        except Exception as exc:
            self.notify(f"Failed to create project: {exc}", severity="error")
            return

        self.notify(f"Project '{project_id}' created.", severity="information", timeout=4)
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


# ── Risk label helpers ─────────────────────────────────────────────────────────
_RISK_STYLE: dict[Risk, str] = {
    Risk.critical: "bold red3",
    Risk.high: "bold dark_orange",
    Risk.medium: "bold yellow1",
    Risk.low: "bold chartreuse2",
    Risk.info: "bold dodger_blue2",
}


def _risk_text(risk: Risk) -> Text:
    return Text(risk.capitalize(), style=_RISK_STYLE.get(risk, ""))


class ProjectBrowserScreen(Screen[None]):
    """Dropdown project selector with a detail panel filling the remaining space."""

    SUB_TITLE = "Project Browser"

    def __init__(self, name: str | None = None, id: str | None = None, classes: str | None = None) -> None:
        super().__init__(name, id, classes)
        for entry in list_tui_actions():
            if entry.binding:
                self._bindings.bind(entry.binding, f"open_plugin({entry.id!r})", entry.label)
        self._version_options: list[tuple[str, str]] = []
        self._project_options: list[tuple[str, Path]] | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="browser-layout"):
            with Horizontal(id="project-select-row"):
                yield Select[Path]([], id="project-select", prompt="Select a project…")
                yield Select[str](
                    [("v1.0", "v1.0")],  # Temporary placeholder, will be replaced when project loads
                    id="version-select",
                    allow_blank=False,
                )
                yield Button("Retest", id="retest-btn", variant="warning", tooltip="Add retest version")
                yield Button("+", id="new-project-btn", variant="success", tooltip="Create new project")
            yield Horizontal(id="action-bar")  # buttons injected at mount
            with ScrollableContainer(id="content-panel"):
                yield Vertical(id="content-container")
        yield Footer()

    def on_mount(self) -> None:
        # Initially hide version select if no project
        app: SeretoUnifiedApp = self.app  # type: ignore
        if not app.current_project:
            self.query_one("#version-select", Select).display = False
            self.query_one("#retest-btn", Button).display = False

        self._populate_action_bar()
        self._load_projects()
        self.watch(app, "project_revision", self._on_project_reloaded, init=False)
        self.watch(app, "projects_revision", self._on_projects_changed, init=False)

        self.query_one("#content-container", Vertical).mount(Static(self._welcome_text()))

        # If the app was launched with an entry point, try to activate right away
        if app.entry_point is not None:
            self._open_entry(app.entry_point, at_launch=True)

    def _populate_action_bar(self) -> None:
        """Inject one Button per registered action into the action bar."""
        bar = self.query_one("#action-bar", Horizontal)
        for action in list_tui_actions():
            if action.show_in_bar:
                bar.mount(Button(action.label, id=f"action-{action.id}", variant="primary", classes="action-btn"))

    @on(Button.Pressed, ".action-btn")
    def _on_action_btn(self, event: Button.Pressed) -> None:
        entry_id = (event.button.id or "").removeprefix("action-")
        self.action_open_plugin(entry_id)

    def action_open_plugin(self, entry_id: str) -> None:
        """Open the screen of the registered plugin with the given id."""
        self._open_entry(entry_id)

    def _open_entry(self, entry_id: str, *, at_launch: bool = False) -> None:
        path = get_tui_action_path(entry_id)
        if not path:
            return
        *precursors, action = path
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if action.requires_project and app.current_project is None:
            if at_launch:
                app.exit(return_code=1, message="[Error] Not inside project's (sub)directory!")

            else:
                self.notify("Select a project first.", severity="warning", timeout=3)
            return
        for precursor in precursors:
            app.push_screen(precursor.screen(app))
        screen = action.screen(app)
        if at_launch:
            app.push_launch_screen(screen)
        else:
            app.push_screen(screen)

    @on(Button.Pressed, "#new-project-btn")
    def _on_new_project_btn(self) -> None:
        def _on_created(created: bool | None) -> None:
            if created:
                self._load_projects()
                project_select = self.query_one("#project-select", Select)
                project_select.value = self.app.project.path  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        self.app.push_screen(NewProjectScreen(), _on_created)

    @on(Button.Pressed, "#retest-btn")
    def _on_retest_btn(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore
        try:
            add_retest(project=app.project)
            # Reload the project to update version list
            app.project.reload()
            app.selected_project_version = str(app.project.config.last_version)
            self._sync_version_select(app.project)
            self.notify("Retest version added successfully.", severity="information", timeout=3)
        except Exception as e:
            self.notify(f"Failed to add retest: {e}", severity="error", timeout=5)

    # ── Project loading ────────────────────────────────────────────────────────
    def _load_projects(self, auto_select: bool = True) -> None:
        """Populate the project select from the projects directory.

        Args:
            auto_select: Select (and activate) the project in the current working directory. Otherwise, the current
                selection is kept without re-activating the project, or cleared if the project no longer exists.
        """
        app: SeretoUnifiedApp = self.app  # type: ignore
        select = self.query_one("#project-select", Select)
        container = self.query_one("#content-container", Vertical)

        try:
            project_dirs = sorted(d for d in app.settings.projects_path.iterdir() if is_project_dir(d))
        except (OSError, PermissionError):
            container.remove_children()
            container.mount(Static(Text("Cannot read projects directory.", style="red")))
            return

        if not project_dirs:
            self._set_project_options([])
            container.remove_children()
            container.mount(Static(Text("No projects found.", style="dim")))
            return

        options: list[tuple[Text, Path]] = []
        for project_dir in project_dirs:
            try:
                label = self._project_label(ConfigModel.load_from(project_dir / "config.json"))
            except Exception:
                label = Text.assemble((project_dir.name, "bold cyan"), "  [unreadable]")
            options.append((label, project_dir))

        self._set_project_options(options)
        if not auto_select:
            return

        # Auto-select if cwd is inside a known project
        cwd = Path.cwd()
        if is_project_dir(cwd):
            for _, path in options:
                if path == cwd:
                    select.value = path
                    # Eagerly activate so entry_point logic in on_mount sees the project
                    self._do_activate_project(path)
                    break

    @staticmethod
    def _project_label(config: ConfigModel) -> Text:
        """Build the project select's option label from the project's last version config.

        Only the configuration file is parsed (not the targets and findings), as this runs for every project.
        """
        last_vc = config.version_configs[max(config.version_configs)]
        return Text.assemble((last_vc.id, "bold cyan"), f"  {last_vc.name}")

    def _set_project_options(self, options: list[tuple[Text, Path]]) -> None:
        """Update the project select's options, keeping the selection without re-activating the selected project."""
        app: SeretoUnifiedApp = self.app  # type: ignore
        select = self.query_one("#project-select", Select)
        plain = [(label.plain, path) for label, path in options]
        if plain != self._project_options:
            self._project_options = plain
            selected = select.value
            # Changing the options resets the value; restoring it must not activate the project again (which would
            # e.g. reset the selected version)
            with select.prevent(Select.Changed):
                select.set_options(options)
                if any(path == selected for _, path in options):
                    select.value = selected
        if app.current_project is not None and not is_project_dir(app.current_project.path):
            self.notify(f"Project '{app.current_project.path.name}' was removed.", severity="warning", timeout=5)
            with select.prevent(Select.Changed):
                select.clear()
            self._deactivate_project()

    def _deactivate_project(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore
        container = self.query_one("#content-container", Vertical)
        container.remove_children()
        container.mount(Static(self._welcome_text(), markup=True))
        app.current_project = None
        app.categories = []
        app.selected_project_version = None
        self.query_one("#version-select", Select).display = False
        self.query_one("#retest-btn", Button).display = False

    # ── Selection handler ──────────────────────────────────────────────────────
    @on(Select.Changed, "#version-select")
    def on_render_version_selected(self, event: Select.Changed) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore
        app.selected_project_version = str(event.value) if not isinstance(event.value, NoSelection) else None
        self.refresh_content()

    @on(Select.Changed, "#project-select")
    def on_project_selected(self, event: Select.Changed) -> None:
        container = self.query_one("#content-container", Vertical)
        version_select = self.query_one("#version-select", Select)
        retest_button = self.query_one("#retest-btn", Button)

        app: SeretoUnifiedApp = self.app  # type: ignore

        if isinstance(event.value, NoSelection):
            self._deactivate_project()
            return

        project_path = Path(str(event.value))  # Guaranteed non-NoSelection after isinstance check above
        try:
            self._do_activate_project(project_path)
            version_select.display = True
            retest_button.display = True
        except Exception:
            container.remove_children()
            container.mount(
                Static(
                    self._error_content(
                        title=f"Failed to load: {project_path.name}",
                        detail=traceback.format_exc(),
                    ),
                    markup=True,
                )
            )
            version_select.display = False
            retest_button.display = False
            app.selected_project_version = None

    def _do_activate_project(self, project_path: Path) -> None:
        """Load the project from disk and make it the app's current project."""
        app: SeretoUnifiedApp = self.app  # type: ignore
        try:
            project = Project.load_from(project_path)
            app.current_project = project
            app.categories = sorted(c.upper() for c in project.settings.categories)
            app.selected_project_version = str(project.config.last_version)
            self._sync_version_select(project)
            self._populate_content_panel(project)
        except Exception:
            app.current_project = None
            app.selected_project_version = None
            app.categories = []
            raise

    def _sync_version_select(self, project: Project) -> None:
        """Update the version dropdown to match the project's versions and the app's selected version."""
        app: SeretoUnifiedApp = self.app  # type: ignore
        selected = app.selected_project_version
        version_select = self.query_one("#version-select", Select)
        options = [(str(v), str(v)) for v in project.config.versions]
        if options != self._version_options:
            version_select.set_options(options)
            self._version_options = options
        if selected is not None and version_select.value != selected:
            version_select.value = selected

    def _on_project_reloaded(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore
        if app.current_project is None:
            return

        self._sync_version_select(app.current_project)
        self.refresh_content()

    # ── Content builders ───────────────────────────────────────────────────────
    @staticmethod
    def _welcome_text() -> str:
        return "[dim]Select a project from the dropdown above to view its details.[/dim]"

    def _populate_content_panel(self, project: Project) -> None:
        """Populate the content panel with widgets: stats boxes and target list."""
        app: SeretoUnifiedApp = self.app  # type: ignore
        version_str = app.selected_project_version
        if version_str is None:
            return
        vc = project.config.at_version(version_str)
        container = self.query_one("#content-container", Vertical)
        container.remove_children()

        # Calculate risk counts
        risk_counts: dict[Risk, int] = {risk: 0 for risk in Risk}
        for target in vc.targets:
            for group in target.findings.groups:
                risk_counts[group.risk] += 1

        # Stats box row
        stats_row = Horizontal(classes="browser-stats-row")
        container.mount(stats_row)

        for risk in [Risk.critical, Risk.high, Risk.medium, Risk.low, Risk.info]:
            count = risk_counts[risk]
            label = risk.value.capitalize()
            stat_text = Text.assemble(f"{count} ", (label, _RISK_STYLE[risk]))
            stat_box = Static(stat_text, classes=f"browser-stat-box browser-stat-{risk.value}")
            stats_row.mount(stat_box)

        # Targets list
        targets_list = Vertical(classes="browser-targets-list")
        container.mount(targets_list)

        if not vc.targets:
            targets_list.mount(Static("[dim]No targets. Add them via 'Config' button.[/dim]", markup=True))
        else:
            for target in vc.targets:
                # Target header: CATEGORY + name
                target_text = Text.assemble(
                    (target.data.category.upper(), "bold medium_purple"),
                    " ",
                    (target.data.name, "bold"),
                )
                target_item = Static(target_text, classes="browser-target-item")
                targets_list.mount(target_item)
                # Findings under this target
                if target.findings.groups:
                    for group in target.findings.groups:
                        count = len(group.sub_findings)
                        finding_text = Text.assemble(
                            ("  ▪ ", "dim"),
                            _risk_text(group.risk),
                            "  ",
                            group.suggested_name,
                            (f"  ({count} sub-finding{'s' if count != 1 else ''})", "dim"),
                        )
                        targets_list.mount(Static(finding_text, classes="browser-finding-item"))

    @staticmethod
    def _error_content(title: str, detail: str) -> Text:
        text = Text()
        text.append(title, style="bold red")
        text.append("\n")
        text.append("\n\n")
        text.append(detail, style="dim")
        return text

    def refresh_content(self) -> None:
        """Refresh the project detail panel for the currently active project."""
        app: SeretoUnifiedApp = self.app  # type: ignore
        if app.current_project is None:
            return
        self._populate_content_panel(app.current_project)

    def refresh_project_select(self) -> None:
        """Rebuild the project select options, preserving the current selection.

        Called after a project's ID or name has been changed in the ConfigScreen or outside the TUI (in any project),
        and whenever projects are added to, removed from or renamed in the projects directory, so the dropdown reflects
        the current state.
        """
        self._load_projects(auto_select=False)

    def _on_projects_changed(self) -> None:
        self.refresh_project_select()
