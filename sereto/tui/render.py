"""PDF rendering and build cleanup screen."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast

import click
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.types import NoSelection
from textual.widgets import (
    Button,
    Footer,
    Header,
    RichLog,
    Select,
)

from sereto.exceptions import SeretoValueError
from sereto.models.version import ProjectVersion
from sereto.project import Project
from sereto.tui.app import PoppableScreen
from sereto.tui.plugins import ScreenFactory, TuiPlugin
from sereto.tui.snapshot import ProjectSnapshot

if TYPE_CHECKING:
    from sereto.tui.app import SeretoUnifiedApp


class RenderPlugin(TuiPlugin):
    label = "Render PDF"
    id = "render"
    binding = "p"

    screen: ClassVar[ScreenFactory] = staticmethod(lambda app: RenderScreen())


class RenderScreen(PoppableScreen):
    """Screen for generating PDFs (report, SoW, targets, finding groups)."""

    SUB_TITLE = "Render PDF"

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="render-layout"):
            with Horizontal(id="render-controls"):
                yield Select[str](
                    [
                        ("Report", "report"),
                        ("SoW", "sow"),
                        ("Render finding group(s)", "fg"),
                        ("Render all finding groups", "all_fg"),
                    ],
                    id="render-type-select",
                    allow_blank=False,
                )
                with Vertical(id="fg-filters"):
                    yield Select[str]([], id="fg-target-select", allow_blank=True, prompt="All targets")
                    yield Select[str]([], id="fg-group-select", allow_blank=True, prompt="All groups")
                yield Button("Render", variant="primary", id="render-btn")
                yield Button("Clean build", variant="warning", id="render-clean-btn")
            yield RichLog(id="render-log", highlight=True, markup=True, wrap=True)
            yield Button("Open PDF", variant="success", id="open-pdf-btn", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self._last_pdf: Path | None = None
        self._preferred_group: str | None = None
        self.query_one("#render-log", RichLog).write("[dim]Select a render action above.[/dim]")
        self._reload_fg_selectors()
        # Initially hide the finding group filters
        self.query_one("#fg-filters", Vertical).display = False
        self.watch(self.app, "project_revision", self._on_project_reloaded, init=False)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _log(self, text: str) -> None:
        self.query_one("#render-log", RichLog).write(text)

    def _set_last_pdf(self, path: Path) -> None:
        self._last_pdf = path
        btn = self.query_one("#open-pdf-btn", Button)
        btn.disabled = False
        btn.label = f"Open  {path.name}"

    def _set_buttons_disabled(self, disabled: bool) -> None:
        for btn_id in (
            "#render-btn",
            "#render-clean-btn",
        ):
            self.query_one(btn_id, Button).disabled = disabled

    def _reload_fg_selectors(self) -> list[str]:
        """Repopulate the target filter (clearing the selection) and return the available target unames."""
        targets = self.app.project.config.at_version(self.app.selected_project_version).targets  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        target_options = [(f"{t.data.category.upper()}  {t.data.name}", t.data.uname) for t in targets]
        target_select = self.query_one("#fg-target-select", Select)
        fg_select = self.query_one("#fg-group-select", Select)
        target_select.set_options(target_options)
        target_select.clear()
        fg_select.set_options([])
        return [uname for _, uname in target_options]

    def _on_project_reloaded(self) -> None:
        """Refresh the finding group filters, keeping the current selection where it still exists."""
        target_select = self.query_one("#fg-target-select", Select)
        fg_select = self.query_one("#fg-group-select", Select)
        prev_target = target_select.value
        self._preferred_group = None if isinstance(fg_select.value, NoSelection) else str(fg_select.value)
        target_unames = self._reload_fg_selectors()
        # If user had previously selected a target and it still exists, re-select it
        if not isinstance(prev_target, NoSelection) and prev_target in target_unames:
            target_select.value = prev_target  # on_fg_target_changed then repopulates the groups
        else:
            self._preferred_group = None

    @on(Select.Changed, "#fg-target-select")
    def on_fg_target_changed(self, event: Select.Changed) -> None:
        fg_select = self.query_one("#fg-group-select", Select)
        if isinstance(event.value, NoSelection):
            fg_select.set_options([])
            return
        preferred_group, self._preferred_group = self._preferred_group, None
        targets = self.app.project.config.at_version(self.app.selected_project_version).targets  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        target_uname = str(event.value)
        target = next((t for t in targets if t.data.uname == target_uname), None)
        if target is None:
            fg_select.set_options([])
            return
        fg_options = [(g.name, g.uname) for g in target.findings.groups]
        fg_select.set_options(fg_options)
        # If the previously selected group still exists, select it
        if preferred_group is not None and any(uname == preferred_group for _, uname in fg_options):
            fg_select.value = preferred_group
        # Auto-select the first group if available
        elif fg_options:
            fg_select.value = fg_options[0][1]

    # ── button handlers ───────────────────────────────────────────────────────
    @on(Select.Changed, "#render-type-select")
    def on_render_type_changed(self, event: Select.Changed) -> None:
        fg_filters = self.query_one("#fg-filters", Vertical)
        # Show filters only if "Render finding group(s)" is selected
        fg_filters.display = event.value == "fg"

    @on(Button.Pressed, "#render-btn")
    def handle_render(self) -> None:
        render_type_select = self.query_one("#render-type-select", Select)
        if isinstance(render_type_select.value, NoSelection):
            self.notify("Select a render type.", severity="warning", timeout=3)
            return
        render_type = render_type_select.value
        target_sel = self.query_one("#fg-target-select", Select)
        fg_sel = self.query_one("#fg-group-select", Select)
        target_uname = None if isinstance(target_sel.value, NoSelection) else str(target_sel.value)
        fg_uname = None if isinstance(fg_sel.value, NoSelection) else str(fg_sel.value)
        app = cast("SeretoUnifiedApp", self.app)
        version = (
            ProjectVersion.from_str(app.selected_project_version) if app.selected_project_version is not None else None
        )
        self._run_render(app.project, version, render_type, target_uname, fg_uname)

    @on(Button.Pressed, "#open-pdf-btn")
    def handle_open_pdf(self) -> None:
        if self._last_pdf is not None:
            click.launch(str(self._last_pdf))

    @on(Button.Pressed, "#render-clean-btn")
    def handle_clean(self) -> None:
        self._do_clean()

    # ── workers ───────────────────────────────────────────────────────────────
    @work(thread=True)
    def _run_render(
        self,
        project: Project,
        version: ProjectVersion | None,
        kind: str,
        target_uname: str | None = None,
        fg_uname: str | None = None,
    ) -> None:
        from loguru import logger

        self.app.call_from_thread(self._set_buttons_disabled, True)
        self.app.call_from_thread(self._log, f"[bold cyan]▶ Starting {kind} render…[/bold cyan]")

        # Forward Loguru records to the RichLog for the duration of this render
        def _tui_sink(message: logger.Record) -> None:  # type: ignore[name-defined]  # ty: ignore[missing-attribute]
            record = message.record
            level = record["level"].name.lower()
            text = record["message"].rstrip()
            style_map = {
                "info": "dim",
                "success": "bold green",
                "warning": "bold yellow",
                "error": "bold red",
                "critical": "bold red",
                "debug": "dim",
            }
            style = style_map.get(level, "")
            self.app.call_from_thread(
                self._log,
                f"[{style}]{text}[/{style}]" if style else text,
            )

        sink_id = logger.add(_tui_sink, format="{message}", colorize=False)

        try:
            # Render from a frozen copy of the project, so changes made while the render is running do not affect it
            with ProjectSnapshot(project) as snapshot:
                logger.info("Rendering from a snapshot of the project at '{}'", snapshot.path)
                results = self._render_kind(snapshot.project, version, kind, target_uname, fg_uname)
            # The outputs were copied back into the project when the snapshot was closed
            results = [(label, snapshot.original_path(path)) for label, path in results]

            for label, path in results:
                self.app.call_from_thread(self._log, f"[bold green]✔ {label} saved:[/bold green] {path}")
            if len(results) == 1:
                self.app.call_from_thread(self._set_last_pdf, results[0][1])
            if kind == "all_fg":
                self.app.call_from_thread(
                    self._log,
                    f"[bold green]Done — {len(results)} finding group PDF(s) generated.[/bold green]",
                )
        except Exception as exc:
            self.app.call_from_thread(
                self._log,
                f"[bold red]✖ Error:[/bold red] {exc}",
            )
        finally:
            logger.remove(sink_id)
            self.app.call_from_thread(self._set_buttons_disabled, False)

    @staticmethod
    def _render_kind(
        project: Project,
        version: ProjectVersion | None,
        kind: str,
        target_uname: str | None,
        fg_uname: str | None,
    ) -> list[tuple[str, Path]]:
        """Render the requested document(s) and return `(label, pdf_path)` pairs."""
        from sereto.pdf import (
            find_and_generate_pdf_finding_group,
            generate_all_pdf_finding_groups,
            generate_pdf_report,
            generate_pdf_sow,
        )

        match kind:
            case "report":
                from sereto.source_archive import create_source_archive, embed_attachment_to_pdf

                pdf_path = generate_pdf_report(project=project, template="report", version=version)
                archive = create_source_archive(project_path=project.path, config=project.config)
                embed_attachment_to_pdf(
                    attachment=archive,
                    pdf=pdf_path,
                    name=f"source{archive.suffix}",
                    keep_original=False,
                )
                return [("Report", pdf_path)]
            case "sow":
                return [("SoW", generate_pdf_sow(project=project, sow_recipe=None, version=version))]
            case "fg":
                pdf_path = find_and_generate_pdf_finding_group(
                    project=project,
                    template="finding_group",
                    target_selector=target_uname,
                    finding_group_selector=fg_uname,
                    converter=None,
                    renderer=None,
                    version=version,
                )
                return [("Finding group", pdf_path)]
            case "all_fg":
                paths = generate_all_pdf_finding_groups(
                    project=project,
                    template="finding_group",
                    converter=None,
                    renderer=None,
                    version=version,
                )
                return [("Finding group", p) for p in paths]
            case _:
                raise SeretoValueError(f"unknown render type {kind!r}")

    def _do_clean(self) -> None:
        project = self.app.project  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        removed: list[str] = []
        if (build_dir := project.path / ".build").is_dir():
            shutil.rmtree(build_dir)
            removed.append(".build")
        if (gen_dir := project.path / "layouts" / "generated").is_dir():
            shutil.rmtree(gen_dir)
            removed.append("layouts/generated")
        if removed:
            self._log(f"[bold green]✔ Removed:[/bold green] {', '.join(removed)}")
        else:
            self._log("[dim]Nothing to clean.[/dim]")
