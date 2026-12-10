"""Unified SeReTo TUI application.

This module provides the single continuous TUI that replaces/pushes screens on top
of each other. The entry point is :func:`launch_tui`.

Screen stack (outermost → innermost):
  ProjectBrowserScreen  – always present
  ConfigScreen / RenderScreen / FindingSearchScreen / plugin's screen(s)
  FindingPreviewScreen  – modal pushed on top of FindingSearchScreen
  AddSubFindingScreen   – modal pushed on top of FindingSearchScreen
"""

from __future__ import annotations

import asyncio
import json
import shutil
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal, cast, override

import click
from pydantic import TypeAdapter, ValidationError
from rich.console import RenderableType
from rich.markup import escape
from rich.syntax import Syntax
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.errors import NoWidget
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.types import NoSelection
from textual.widget import Widget
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Rule,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)

from sereto.config import VersionConfig
from sereto.enums import Environment, Risk, TargetExposure
from sereto.exceptions import SeretoPathError, SeretoValueError
from sereto.finding import FindingGroup, Findings
from sereto.models.config import ConfigModel
from sereto.models.date import TYPES_WITH_ALLOWED_RANGE, Date, DateRange, DateType, SeretoDate
from sereto.models.locator import get_locator_types
from sereto.models.person import Person, PersonType
from sereto.models.settings import Settings
from sereto.models.target import TargetDastModel, TargetMobileModel, TargetModel, TargetSastModel
from sereto.models.version import ProjectVersion
from sereto.project import Project, is_project_dir, new_project
from sereto.retest import add_retest
from sereto.sereto_types import TypeProjectId
from sereto.settings import load_settings_function
from sereto.target import Target
from sereto.tui.finding import SearchWidget
from sereto.tui.snapshot import ProjectSnapshot
from sereto.tui.watcher import ProjectsDirWatcher, ProjectWatcher
from sereto.tui.widgets.input import InputWithLabel

_PROJECT_ID_ADAPTER = TypeAdapter(TypeProjectId)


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


# ── Parent screen for poppable screens ─────────────────────────────────────────
class _PoppableScreen(Screen[None]):
    """Base for screens that exit via Escape with priority over child widgets."""

    BINDINGS = [Binding("escape", "pop_screen", "Back", priority=True)]

    def action_pop_screen(self) -> None:
        self.app.pop_screen()


# ── Delete Confirmation dialog ───────────────────────────────────────────────────────
class DeleteConfirmationScreen(ModalScreen[bool]):
    """Generic yes/no modal. Dismisses with 'True' on Confirm, 'False' on Cancel."""

    AUTO_FOCUS = "#confirm-yes"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Static(self._message, id="confirm-message", markup=True)
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", variant="default", id="confirm-no")
                yield Button("Confirm", variant="success", id="confirm-yes")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")

    def action_cancel(self) -> None:
        self.dismiss(False)


# ── Target JSON view modal ─────────────────────────────────────────────────────
class RecordDetailScreen(ModalScreen[None]):
    """Read-only modal showing plain content or labeled detail rows."""

    BINDINGS = [Binding("escape", "close", "Close", priority=True)]

    def __init__(
        self,
        title: str,
        content: RenderableType | None = None,
        *,
        details: tuple[tuple[str, str, str | None], ...] | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._content = content
        self._details = details

    def compose(self) -> ComposeResult:
        title_escaped = escape(self._title)
        title_prefix, separator, title_suffix = title_escaped.partition("  ")

        title_markup = f"[cyan]{title_prefix}[/cyan]{separator}{title_suffix}"

        with Vertical(id="record-detail-dialog"):
            yield Label(f"[b]{title_markup}[/b]", id="record-detail-title")
            with ScrollableContainer(id="record-detail-body"):
                if self._details is None:
                    yield Static(self._content or "", id="record-detail-content", expand=True)
                else:
                    for icon, tooltip, value in self._details:
                        with Horizontal(classes="record-detail-row"):
                            icon_widget = Static(icon, classes="record-detail-icon")
                            icon_widget.tooltip = tooltip
                            yield icon_widget
                            yield Static(value or "—", classes="record-detail-value")
            with Horizontal(id="record-detail-buttons"):
                yield Button("Close", variant="default", id="record-detail-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True)
class _TargetFormData:
    model: TargetModel


@dataclass(frozen=True)
class _DateFormData:
    type: DateType
    start: str
    end: str


@dataclass(frozen=True)
class _PersonFormData:
    type: PersonType
    name: str
    business_unit: str
    email: str
    role: str


type _ConfigFormData = _TargetFormData | _DateFormData | _PersonFormData


type _TargetFieldKind = Literal["input", "switch", "optional_bool", "select", "json", "presence_switch"]


@dataclass(frozen=True)
class _TargetFieldSpec:
    path: str
    label: str
    kind: _TargetFieldKind
    widget_id: str
    placeholder: str = ""
    options: tuple[tuple[str, object], ...] = ()
    json_type: type[list[Any]] | type[dict[str, Any]] | None = None
    allow_blank: bool = True
    dependent_paths: tuple[str, ...] = ()


_TARGET_FIELD_SPECS: dict[str, tuple[_TargetFieldSpec, ...]] = {
    "dast": (
        _TargetFieldSpec(
            "dst_ips_dynamic",
            "Dynamic IPs",
            "switch",
            "modal-target-dst-ips-dynamic",
            dependent_paths=("dst_ips_dynamic_details",),
        ),
        _TargetFieldSpec(
            "dst_ips_dynamic_details", "Dynamic IPs details", "input", "modal-target-dst-ips-dynamic-details"
        ),
        _TargetFieldSpec(
            "src_ips",
            "Source IPs",
            "json",
            "modal-target-src-ips",
            '["192.0.2.1", "198.51.100.0/24"]',
            json_type=list,
        ),
        _TargetFieldSpec(
            "ip_filtering",
            "IP filtering",
            "switch",
            "modal-target-ip-filtering",
            dependent_paths=("ip_allowed",),
        ),
        _TargetFieldSpec("ip_allowed", "IP allowed", "optional_bool", "modal-target-ip-allowed"),
        _TargetFieldSpec(
            "authentication",
            "Authentication",
            "switch",
            "modal-target-authentication",
            dependent_paths=("credentials_provided",),
        ),
        _TargetFieldSpec(
            "credentials_provided", "Credentials provided", "optional_bool", "modal-target-credentials-provided"
        ),
        _TargetFieldSpec(
            "exposure",
            "Exposure",
            "select",
            "modal-target-exposure",
            options=tuple((value.value.title(), value.value) for value in TargetExposure),
            allow_blank=False,
        ),
        _TargetFieldSpec(
            "environment",
            "Environment",
            "select",
            "modal-target-environment",
            options=tuple((value.value.title(), value.value) for value in Environment),
            allow_blank=False,
        ),
        _TargetFieldSpec(
            "waf_present",
            "WAF present",
            "switch",
            "modal-target-waf-present",
            dependent_paths=("waf_whitelisted",),
        ),
        _TargetFieldSpec("waf_whitelisted", "WAF whitelisted", "optional_bool", "modal-target-waf-whitelisted"),
    ),
    "sast": (
        _TargetFieldSpec(
            "code_origin",
            "Code origin",
            "select",
            "modal-target-code-origin",
            options=(("Version control", "vcs"), ("Archive", "archive")),
            dependent_paths=("code_origin_name",),
        ),
        _TargetFieldSpec("code_origin_name", "Code origin name", "input", "modal-target-code-origin-name"),
        _TargetFieldSpec(
            "code_integrity",
            "Code integrity",
            "json",
            "modal-target-code-integrity",
            '{"file_1_name_with_hash_type": "hash1", "file_2_name_with_hash_type": "hash2"}',
            json_type=dict,
        ),
        _TargetFieldSpec(
            "source_code_analyzer_files",
            "Src code analyzer files",
            "json",
            "modal-target-analyzer-files",
            '["file1", "file2"]',
            json_type=list,
        ),
    ),
    "mobile": (
        _TargetFieldSpec(
            "android",
            "Android",
            "presence_switch",
            "modal-target-android-enabled",
            dependent_paths=(
                "android.package_name",
                "android.version_name",
                "android.version_code",
                "android.file_integrity",
            ),
        ),
        _TargetFieldSpec("android.package_name", "Android package name", "input", "modal-target-package-name"),
        _TargetFieldSpec("android.version_name", "Android version name", "input", "modal-target-version-name"),
        _TargetFieldSpec("android.version_code", "Android version code", "input", "modal-target-version-code"),
        _TargetFieldSpec(
            "android.file_integrity",
            "Android file integrity",
            "json",
            "modal-target-android-integrity",
            '{"file_1_name_with_hash_type": "hash1", "file_2_name_with_hash_type": "hash2"}',
            json_type=dict,
        ),
        _TargetFieldSpec(
            "ios",
            "iOS",
            "presence_switch",
            "modal-target-ios-enabled",
            dependent_paths=(
                "ios.bundle_id",
                "ios.short_version_string",
                "ios.version",
                "ios.file_integrity",
            ),
        ),
        _TargetFieldSpec("ios.bundle_id", "iOS Bundle ID", "input", "modal-target-bundle-id"),
        _TargetFieldSpec(
            "ios.short_version_string",
            "iOS short version",
            "input",
            "modal-target-short-version-string",
        ),
        _TargetFieldSpec("ios.version", "iOS version", "input", "modal-target-ios-version"),
        _TargetFieldSpec(
            "ios.file_integrity",
            "iOS file integrity",
            "json",
            "modal-target-ios-integrity",
            '{"file_1_name_with_hash_type": "hash1", "file_2_name_with_hash_type": "hash2"}',
            json_type=dict,
        ),
    ),
}


class _LocatorRow(Horizontal):
    """Editable locator type, value, and description row."""

    def __init__(self, locator: dict[str, Any] | None = None) -> None:
        super().__init__(classes="locator-row")
        locator = locator or {}
        self._initial_type = str(locator.get("type", "url"))
        self._initial_value = str(locator.get("value", ""))
        self._initial_description = str(locator.get("description") or "")

    def compose(self) -> ComposeResult:
        locator_types = get_locator_types()
        yield Select[str](
            [(locator_type.replace("_", " ").title(), locator_type) for locator_type in locator_types],
            value=self._initial_type,
            allow_blank=False,
            classes="locator-type",
        )
        yield Input(
            value=self._initial_value,
            placeholder="Value",
            classes="locator-value",
        )
        yield Input(
            value=self._initial_description,
            placeholder="Description (optional)",
            classes="locator-description",
        )
        yield Button("\u2716", variant="error", classes="locator-remove")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("locator-remove"):
            self.remove()

    def value(self) -> dict[str, str] | None:
        locator_type = cast(str | NoSelection, self.query_one(".locator-type", Select).value)
        locator_value = self.query_one(".locator-value", Input).value.strip()
        description = self.query_one(".locator-description", Input).value.strip()
        if not locator_value:
            if description:
                raise ValueError("Locator value is required.")
            return None
        if isinstance(locator_type, NoSelection):
            raise ValueError("Locator type is required.")
        locator = {"type": locator_type, "value": locator_value}
        if description:
            locator["description"] = description
        return locator


class _LocatorListWidget(Widget):
    """Dynamic list of editable target locators."""

    def __init__(self, locators: list[dict[str, Any]], *, id: str) -> None:
        super().__init__(id=id, classes="locator-list")
        self._initial_locators = locators

    def compose(self) -> ComposeResult:
        self._rows = Vertical(classes="locator-rows")
        with self._rows:
            for locator in self._initial_locators:
                yield _LocatorRow(locator)
        yield Button("Add locator", variant="primary", classes="locator-add")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("locator-add"):
            row = _LocatorRow()
            self._rows.mount(row)
            row.call_after_refresh(row.query_one(".locator-type", Select).focus)

    def values(self) -> list[dict[str, str]]:
        return [value for row in self.query(_LocatorRow) if (value := row.value()) is not None]


class ConfigRecordFormScreen(ModalScreen[_ConfigFormData | None]):
    """Modal form for adding or editing a target, date, or person."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+s", "submit", "Submit", priority=True),
    ]

    def __init__(
        self,
        kind: str,
        *,
        categories: list[str] | None = None,
        initial: _ConfigFormData | None = None,
    ) -> None:
        super().__init__()
        self._kind = kind
        self._categories = categories or []
        self._initial = initial

    def compose(self) -> ComposeResult:
        with Vertical(id="config-record-dialog"):
            with ScrollableContainer(id="config-record-fields"):
                if self._kind == "target":
                    target_initial = self._initial if isinstance(self._initial, _TargetFormData) else None
                    yield InputWithLabel(
                        Input(
                            value=target_initial.model.id or "" if target_initial else "",
                            id="modal-target-id",
                            placeholder="Optional target ID",
                        ),
                        "ID",
                    )
                    yield InputWithLabel(
                        Input(
                            value=target_initial.model.name if target_initial else "",
                            id="modal-target-name",
                            placeholder="Target name",
                        ),
                        "Name",
                    )
                    with Horizontal(classes="field-row"):
                        yield Label("Category", classes="field-label")
                        yield Select[str](
                            [(category, category.lower()) for category in self._categories],
                            id="modal-target-category",
                            prompt="Select category…",
                            value=target_initial.model.category if target_initial else Select.NULL,
                            disabled=target_initial is not None,
                        )
                    yield Vertical(id="modal-target-specific-fields")
                    yield self._field_row(
                        "Locators",
                        _LocatorListWidget(
                            target_initial.model.model_dump(mode="json")["locators"] if target_initial else [],
                            id="modal-target-locators",
                        ),
                    )
                    yield self._json_field_row(
                        "Documents",
                        "modal-target-documents",
                        target_initial.model.model_dump(mode="json")["documents"] if target_initial else [],
                        '[{"type": "doc_type", "value": "doc_value", "description": "optional_description"}]',
                    )
                    extra = target_initial.model.model_extra if target_initial else None
                    yield self._json_field_row(
                        "Extra fields",
                        "modal-target-extra",
                        extra or {},
                        "{}",
                    )
                elif self._kind == "date":
                    date_initial = self._initial if isinstance(self._initial, _DateFormData) else None
                    with Horizontal(classes="field-row"):
                        yield Label("Type", classes="field-label")
                        yield Select[DateType](
                            [(date_type.value.replace("_", " ").title(), date_type) for date_type in DateType],
                            value=date_initial.type if date_initial else Select.NULL,
                            id="modal-date-type",
                            prompt="Select type…",
                        )
                    yield InputWithLabel(
                        Input(
                            value=date_initial.start if date_initial else "",
                            id="modal-date-start",
                            placeholder="DD-Mmm-YYYY",
                        ),
                        "Start",
                    )
                    yield InputWithLabel(
                        Input(
                            value=date_initial.end if date_initial else "",
                            id="modal-date-end",
                            placeholder="DD-Mmm-YYYY (optional)",
                        ),
                        "End",
                        id="modal-date-end-row",
                    )
                else:
                    person_initial = self._initial if isinstance(self._initial, _PersonFormData) else None
                    with Horizontal(classes="field-row"):
                        yield Label("Type", classes="field-label")
                        yield Select[PersonType](
                            [(person_type.value.replace("_", " ").title(), person_type) for person_type in PersonType],
                            value=person_initial.type if person_initial else Select.NULL,
                            id="modal-person-type",
                            prompt="Select type…",
                        )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.name if person_initial else "",
                            id="modal-person-name",
                            placeholder="Full name",
                        ),
                        "Name",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.business_unit if person_initial else "",
                            id="modal-person-bu",
                            placeholder="Business unit",
                        ),
                        "BU",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.email if person_initial else "",
                            id="modal-person-email",
                            placeholder="user@example.com",
                        ),
                        "Email",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.role if person_initial else "",
                            id="modal-person-role",
                            placeholder="Role",
                        ),
                        "Role",
                    )
            with Horizontal(id="config-record-buttons"):
                yield Button("Cancel", id="config-record-cancel")
                yield Button("Save", variant="success", id="config-record-save")

    def on_mount(self) -> None:
        action = "Edit" if self._initial is not None else "Add"
        self.query_one("#config-record-dialog").border_title = f"{action} {self._kind}"
        if self._kind == "date":
            date_type = cast(DateType | NoSelection, self.query_one("#modal-date-type", Select).value)
            self._set_date_end_visibility(date_type)

    @on(Select.Changed, "#modal-date-type")
    def handle_date_type_changed(self, event: Select.Changed) -> None:
        self._set_date_end_visibility(cast(DateType | NoSelection, event.value))

    def _set_date_end_visibility(self, date_type: DateType | NoSelection) -> None:
        end_row = self.query_one("#modal-date-end-row", InputWithLabel)
        end_input = self.query_one("#modal-date-end", Input)
        end_row.display = date_type in TYPES_WITH_ALLOWED_RANGE
        if not end_row.display:
            end_input.value = ""

    @on(Select.Changed, "#modal-target-category")
    async def handle_target_category_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, NoSelection):
            self.query_one("#modal-target-specific-fields", Vertical).remove_children()
            return
        await self._rebuild_target_specific_fields(str(event.value))

    @staticmethod
    def _target_model_class(category: str) -> type[TargetModel]:
        match category:
            case "dast":
                return TargetDastModel
            case "sast":
                return TargetSastModel
            case "mobile":
                return TargetMobileModel
            case _:
                return TargetModel

    @staticmethod
    def _field_row(label: str, widget: Widget) -> Horizontal:
        return Horizontal(Label(label, classes="field-label"), widget, classes="field-row target-field-row")

    @classmethod
    def _json_field_row(cls, label: str, widget_id: str, value: object, placeholder: str) -> Horizontal:
        return cls._field_row(
            label,
            TextArea(
                json.dumps(value, indent=2) if value else "",
                language="json",
                id=widget_id,
                classes="target-json-field",
                placeholder=placeholder,
            ),
        )

    @staticmethod
    def _optional_bool_select(widget_id: str, value: bool | None) -> Select[bool]:
        return Select(
            [("Yes", True), ("No", False)],
            id=widget_id,
            prompt="Not specified",
            value=value if value is not None else Select.NULL,
        )

    @staticmethod
    def _value_at_path(data: dict[str, Any], path: str) -> Any:
        value: Any = data
        for part in path.split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    def _target_field_widget(self, spec: _TargetFieldSpec, value: Any) -> Widget:
        widget: Widget
        match spec.kind:
            case "input":
                widget = Input(value=str(value) if value is not None else "", id=spec.widget_id)
            case "switch":
                widget = Switch(value=bool(value), id=spec.widget_id)
            case "presence_switch":
                widget = Switch(value=value is not None, id=spec.widget_id)
            case "optional_bool":
                widget = self._optional_bool_select(spec.widget_id, value if isinstance(value, bool) else None)
            case "select":
                widget = Select(
                    spec.options,
                    value=value if value is not None else Select.NULL,
                    prompt="Not specified",
                    allow_blank=spec.allow_blank,
                    id=spec.widget_id,
                )
            case "json":
                widget = TextArea(
                    json.dumps(value, indent=2) if value else "",
                    language="json",
                    id=spec.widget_id,
                    classes="target-json-field",
                    placeholder=spec.placeholder,
                )
        if spec.dependent_paths:
            widget.add_class("target-visibility-controller")
        return widget

    async def _rebuild_target_specific_fields(self, category: str) -> None:
        # Clear the container before rebuilding the target-specific fields
        container = self.query_one("#modal-target-specific-fields", Vertical)
        container.remove_children()
        # Obtain the target model
        target_initial = self._initial if isinstance(self._initial, _TargetFormData) else None
        model = target_initial.model if target_initial and target_initial.model.category == category else None
        if model is None:
            model = self._target_model_class(category)(category=category, name="temporary")
        # Extract values from the model
        values = model.model_dump(mode="json")
        rows = [
            self._field_row(spec.label, self._target_field_widget(spec, self._value_at_path(values, spec.path)))
            for spec in _TARGET_FIELD_SPECS.get(category, ())
        ]

        await container.mount(*rows)
        # Set the initial visibility of dependent fields.
        for spec in _TARGET_FIELD_SPECS.get(category, ()):
            if spec.dependent_paths:
                value = self._value_at_path(values, spec.path)
                self._set_target_dependents_visibility(spec, self._target_dependency_enabled(spec, value))

    @staticmethod
    def _target_dependency_enabled(spec: _TargetFieldSpec, value: Any) -> bool:
        if spec.kind in ("switch", "presence_switch"):
            return bool(value)
        if spec.kind == "select":
            return value is not None and not isinstance(value, NoSelection)
        return bool(value)

    def _set_target_dependents_visibility(self, controller: _TargetFieldSpec, visible: bool) -> None:
        category = cast(str | NoSelection, self.query_one("#modal-target-category", Select).value)
        if isinstance(category, NoSelection):
            return
        specs_by_path = {spec.path: spec for spec in _TARGET_FIELD_SPECS.get(category, ())}
        for dependent_path in controller.dependent_paths:
            dependent = specs_by_path[dependent_path]
            field_row = self.query_one(f"#{dependent.widget_id}").parent
            if field_row is None:
                raise RuntimeError(f"Target field {dependent.path!r} is not mounted")
            field_row.display = visible

    def _update_target_dependency(self, widget_id: str | None, value: Any) -> None:
        category = cast(str | NoSelection, self.query_one("#modal-target-category", Select).value)
        if isinstance(category, NoSelection):
            return
        for spec in _TARGET_FIELD_SPECS.get(category, ()):
            if spec.widget_id == widget_id and spec.dependent_paths:
                self._set_target_dependents_visibility(spec, self._target_dependency_enabled(spec, value))
                return

    @on(Switch.Changed, ".target-visibility-controller")
    def handle_target_switch_dependency_changed(self, event: Switch.Changed) -> None:
        self._update_target_dependency(event.switch.id, event.value)

    @on(Select.Changed, ".target-visibility-controller")
    def handle_target_select_dependency_changed(self, event: Select.Changed) -> None:
        self._update_target_dependency(event.select.id, event.value)

    def _read_json(self, widget_id: str, label: str, expected_type: type[list[Any]] | type[dict[str, Any]]) -> Any:
        text = self.query_one(f"#{widget_id}", TextArea).text.strip()
        if not text:
            return expected_type()
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{label} contains invalid JSON: {exc.msg}") from exc
        if not isinstance(value, expected_type):
            raise ValueError(f"{label} must be a JSON {'array' if expected_type is list else 'object'}.")
        return value

    def _optional_bool_value(self, widget_id: str) -> bool | None:
        value = cast(bool | NoSelection, self.query_one(f"#{widget_id}", Select).value)
        return None if isinstance(value, NoSelection) else value

    @staticmethod
    def _set_value_at_path(data: dict[str, Any], path: str, value: Any) -> None:
        parts = path.split(".")
        parent = data
        for part in parts[:-1]:
            child = parent.get(part)
            if not isinstance(child, dict):
                child = {}
                parent[part] = child
            parent = child
        parent[parts[-1]] = value

    def _read_target_field(self, spec: _TargetFieldSpec) -> Any:
        selector = f"#{spec.widget_id}"
        match spec.kind:
            case "input":
                return self.query_one(selector, Input).value.strip() or None
            case "switch" | "presence_switch":
                return self.query_one(selector, Switch).value
            case "optional_bool":
                return self._optional_bool_value(spec.widget_id)
            case "select":
                value = self.query_one(selector, Select).value
                return None if isinstance(value, NoSelection) else value
            case "json":
                if spec.json_type is None:
                    raise TypeError(f"JSON field {spec.path!r} has no expected type")
                return self._read_json(spec.widget_id, spec.label, spec.json_type)

    def _build_target_model(self, category: str, name: str) -> TargetModel:
        model_class = self._target_model_class(category)
        extra = self._read_json("modal-target-extra", "Extra fields", dict)
        conflicting = sorted(extra.keys() & set(model_class.model_fields))
        if conflicting:
            raise ValueError(f"Extra fields duplicate declared fields: {', '.join(conflicting)}")

        payload: dict[str, Any] = {
            **extra,
            "id": self.query_one("#modal-target-id", Input).value.strip() or None,
            "category": category,
            "name": name,
            "locators": self.query_one("#modal-target-locators", _LocatorListWidget).values(),
            "documents": self._read_json("modal-target-documents", "Documents", list),
        }

        specs = _TARGET_FIELD_SPECS.get(category, ())
        # Read and collect the values of all fields that other fields depend on
        controller_values = {spec.path: self._read_target_field(spec) for spec in specs if spec.dependent_paths}
        # Determine which dependent fields should be omitted based on its controller's enabled/disabled status
        disabled_paths = {
            dependent_path
            for spec in specs
            if spec.dependent_paths and not self._target_dependency_enabled(spec, controller_values[spec.path])
            for dependent_path in spec.dependent_paths
        }
        presence_switch_specs: list[_TargetFieldSpec] = []
        # Iterate over all fields
        for spec in specs:
            # Skip presence switch fields for now; they are handled separately at the end
            if spec.kind == "presence_switch":
                presence_switch_specs.append(spec)
                continue
            if spec.path in disabled_paths:
                # Skip this field because it is dependent on a controller that is currently disabled
                continue
            value = controller_values[spec.path] if spec.path in controller_values else self._read_target_field(spec)
            self._set_value_at_path(payload, spec.path, value)
        for spec in presence_switch_specs:
            if not controller_values[spec.path]:
                self._set_value_at_path(payload, spec.path, None)

        return model_class.model_validate(payload, strict=False)

    @on(Button.Pressed, "#config-record-cancel")
    def handle_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#config-record-save")
    def handle_save(self) -> None:
        if self._kind == "target":
            target_initial = self._initial if isinstance(self._initial, _TargetFormData) else None
            if target_initial is not None:
                category = target_initial.model.category
            else:
                selected_category = cast(str | NoSelection, self.query_one("#modal-target-category", Select).value)
                if isinstance(selected_category, NoSelection):
                    self.notify("Select a category.", severity="warning", timeout=3)
                    return
                category = selected_category
            name = self.query_one("#modal-target-name", Input).value.strip()
            if not name:
                self.notify("Enter a target name.", severity="warning", timeout=3)
                return
            try:
                model = self._build_target_model(category, name)
            except (ValueError, ValidationError) as exc:
                self.notify(str(exc), title="Invalid target", severity="error", markup=False)
                return
            self.dismiss(_TargetFormData(model))
        elif self._kind == "date":
            date_type = cast(DateType | NoSelection, self.query_one("#modal-date-type", Select).value)
            if isinstance(date_type, NoSelection):
                self.notify("Select a date type.", severity="warning", timeout=3)
                return
            start_text = self.query_one("#modal-date-start", Input).value.strip()
            end_text = self.query_one("#modal-date-end", Input).value.strip()
            if not start_text:
                self.notify("Start date is required.", severity="warning", timeout=3)
                return
            try:
                start = SeretoDate(start_text)
                date_value: SeretoDate | DateRange = start
                if end_text:
                    date_value = DateRange(start=start, end=SeretoDate(end_text))
                Date(type=DateType(date_type), date=date_value)
            except (ValueError, ValidationError) as exc:
                self.notify(str(exc), title="Invalid date", severity="error", markup=False)
                return
            self.dismiss(
                _DateFormData(
                    DateType(date_type),
                    start_text,
                    end_text,
                )
            )
        else:
            person_type = cast(PersonType | NoSelection, self.query_one("#modal-person-type", Select).value)
            if isinstance(person_type, NoSelection):
                self.notify("Select a person type.", severity="warning", timeout=3)
                return
            if not self.query_one("#modal-person-name", Input).value.strip():
                self.notify("Person name is required.", severity="warning", timeout=3)
                return
            result = _PersonFormData(
                PersonType(person_type),
                self.query_one("#modal-person-name", Input).value.strip(),
                self.query_one("#modal-person-bu", Input).value.strip(),
                self.query_one("#modal-person-email", Input).value.strip(),
                self.query_one("#modal-person-role", Input).value.strip(),
            )
            try:
                Person(
                    type=result.type,
                    name=result.name or None,
                    business_unit=result.business_unit or None,
                    email=result.email or None,
                    role=result.role or None,
                )
            except ValidationError as exc:
                self.notify(str(exc), title="Invalid person", severity="error", markup=False)
                return
            self.dismiss(result)

    # ── Actions ───────────────────────────────────────────────────────────────
    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_submit(self) -> None:
        self.handle_save()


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


# ── Finding search screen ──────────────────────────────────────────────────────
class FindingSearchScreen(_PoppableScreen):
    """Full-screen wrapper around :class:`SearchWidget` for the unified TUI.

    Pushed on top of :class:`ProjectBrowserScreen` when the user wants to add a
    new finding to the currently selected project.
    """

    def compose(self) -> ComposeResult:
        search = SearchWidget()
        search.id = "search"
        yield Header()
        yield search
        yield Footer()

    def on_mount(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        all_targets = [t for v in app.project.config.versions for t in app.project.config.at_version(v).targets]
        if not all_targets:
            self.notify(
                "No targets found in this project. Add them via 'Config' button.", severity="warning", timeout=3
            )
            app.pop_screen()
            return
        self.query_one(SearchWidget).input_field.focus()

    def action_focus_search(self) -> None:
        """Re-focus the search input after a sub-finding has been saved."""
        self.query_one(SearchWidget).input_field.focus()


# ── Config screen ──────────────────────────────────────────────────────────────
class ConfigScreen(_PoppableScreen):
    """Screen for managing the project configuration (general info, targets, dates, people)."""

    SUB_TITLE = "Project Configuration"
    TAB_NAVIGATION_GROUP = Binding.Group("Switch tab", compact=True)
    RECORD_NAVIGATION_GROUP = Binding.Group("Prev/Next", compact=True)

    BINDINGS = [
        Binding("a", "add_new", "Add"),
        # Not `priority`, so the focused widget (e.g. an Input moving its cursor) handles the arrow keys first
        Binding("left", "previous_tab", "Previous tab", key_display="←", group=TAB_NAVIGATION_GROUP),
        Binding("right", "next_tab", "Next tab", key_display="→", group=TAB_NAVIGATION_GROUP),
        Binding(
            "up",
            "cursor_up",
            "Prev record",
            priority=True,
            key_display="↑",
            group=RECORD_NAVIGATION_GROUP,
        ),
        Binding(
            "down",
            "cursor_down",
            "Next record",
            priority=True,
            key_display="↓",
            group=RECORD_NAVIGATION_GROUP,
        ),
        Binding("enter", "view_selected", "View"),
        Binding("e", "edit_selected", "Edit"),
        Binding("r", "remove_selected", "Remove"),
    ]

    # Entry points that just select their matching tab (`tab-<entry_point>`),
    # e.g. `sereto config targets add` → launch_tui(entry_point="targets").
    TABS: ClassVar[frozenset[str]] = frozenset({"targets", "dates", "people"})

    _GENERAL_INPUTS: ClassVar[tuple[str, ...]] = ("#cfg-id", "#cfg-name", "#cfg-version-desc")

    def __init__(self, initial_tab: str | None = None, selected_record_row: Horizontal | None = None) -> None:
        super().__init__()
        self._initial_tab = initial_tab
        self._selected_record_row = selected_record_row
        self._record_rows: dict[str, list[Horizontal]] = {}
        # The version whose configuration is displayed (the app's selected version may change on reload)
        self._shown_version: str | None = None
        self._record_dialog: (
            tuple[DeleteConfirmationScreen | ConfigRecordFormScreen, TargetModel | Date | Person, str | None] | None
        ) = None

    @property
    def _active_vc(self) -> VersionConfig:
        return self.app.project.config.at_version(self.app.selected_project_version)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    @property
    def _active_tab(self) -> str:
        return self.query_one("#config-tabs", TabbedContent).active

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if not self.is_mounted:
            return True
        if self._active_tab == "tab-general":
            return action not in {
                "cursor_up",
                "cursor_down",
                "add_new",
                "view_selected",
                "edit_selected",
                "remove_selected",
            }
        return not (self._active_tab == "tab-dates" and action == "view_selected")

    @staticmethod
    def _table_header(add_btn_id: str, *columns: tuple[str, str]) -> ComposeResult:
        """Yield a light-table header row: (label, css-class) column pairs + a trailing 'Add new' button."""
        with Horizontal(classes="table-header"):
            for label, css_class in columns:
                yield Static(label, classes=f"table-header-cell {css_class}")
            yield Button("Add new", id=add_btn_id, variant="success", classes="table-header-add-btn")

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="config-tabs"):
            with TabPane("General", id="tab-general"), ScrollableContainer(id="general-form"):
                yield InputWithLabel(Input(value=self._active_vc.id, id="cfg-id"), "ID")
                yield InputWithLabel(Input(value=self._active_vc.name, id="cfg-name"), "Name")
                yield InputWithLabel(Input(value=self._active_vc.version_description, id="cfg-version-desc"), "Desc")
                with Horizontal(classes="config-add-row"):
                    yield Button("Save", variant="success", id="save-general")
            with TabPane("Targets", id="tab-targets"), Vertical(classes="tab-container"):
                yield from self._table_header(
                    "scroll-add-targets-btn",
                    ("Category", "table-header-category"),
                    ("Name", "table-header-name"),
                )
                with ScrollableContainer(id="targets-form"):
                    yield Vertical(id="targets-list")
            with TabPane("Dates", id="tab-dates"), Vertical(classes="tab-container"):
                yield from self._table_header(
                    "scroll-add-dates-btn",
                    ("Type", "table-header-type"),
                    ("Start date", "table-header-start"),
                    ("End date", "table-header-end"),
                )
                with ScrollableContainer(id="dates-form"):
                    yield Vertical(id="dates-list")
            with TabPane("People", id="tab-people"), Vertical(classes="tab-container"):
                yield from self._table_header(
                    "scroll-add-people-btn",
                    ("Type", "table-header-type"),
                    ("Name", "table-header-name"),
                )
                with ScrollableContainer(id="people-form"):
                    yield Vertical(id="people-list")
        yield Footer()

    def on_mount(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        # Disable the sliding animation on the tab underline bar
        from textual.widgets import Tabs

        _tabs = self.query_one("#config-tabs").query_one(Tabs)
        _orig_highlight = _tabs.__class__._highlight_active
        _tabs._highlight_active = lambda animate=True: _orig_highlight(_tabs, animate=False)  # type: ignore[method-assign]
        tab = self._initial_tab
        if tab is None and app.entry_point in self.TABS:
            tab = f"tab-{app.entry_point}"
        if tab is not None:
            self.query_one("#config-tabs", TabbedContent).active = tab
        # Load project's configuration data
        self._shown_version = app.selected_project_version
        self._general_values = self._current_general_values()
        self._refresh_targets()
        self._refresh_dates()
        self._refresh_people()
        self.watch(app, "project_revision", self._on_project_reloaded, init=False)

    def _current_general_values(self) -> dict[str, str]:
        vc = self._active_vc
        return dict(zip(self._GENERAL_INPUTS, (vc.id, vc.name, vc.version_description), strict=True))

    def _on_project_reloaded(self) -> None:
        """Show the re-read configuration, keeping the selected record and unsaved edits in the General tab.

        If the displayed version no longer exists (the app then selects another one), the unsaved edits and the
        selection belong to the removed version, so they are discarded instead.
        """
        version_changed = self.app.selected_project_version != self._shown_version  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        self._shown_version = self.app.selected_project_version  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        self._close_stale_record_dialog()
        new_values = self._current_general_values()
        for selector, new_value in new_values.items():
            input_widget = self.query_one(selector, Input)
            # Compare the current input value with its latest snapshot
            if version_changed or input_widget.value == self._general_values.get(selector):
                # Only overwrite inputs the user has not edited yet
                input_widget.value = new_value
        self._general_values = new_values

        # Re-select the same record by identity, not position: external edits may insert/remove records before it.
        # If the record was removed (or cannot be identified), nothing is selected.
        selected = self._selected_record_row
        selected_key = None
        if isinstance(selected, (_TargetRow, _DateRow, _PersonRow)) and not version_changed:
            selected_key = selected.record_key
        self.clear_record_selection()
        self._refresh_targets()
        self._refresh_dates()
        self._refresh_people()
        rows = self._record_rows.get(self._active_tab, [])
        if selected in rows and not version_changed:
            # The list was unchanged, so its rows (including the selected one) were kept
            self.select_record(selected)
        elif selected_key is not None:
            for row in rows:
                if isinstance(row, (_TargetRow, _DateRow, _PersonRow)) and row.record_key == selected_key:
                    self.select_record(row)
                    break

    def _track_record_dialog(
        self,
        dialog: DeleteConfirmationScreen | ConfigRecordFormScreen,
        original: TargetModel | Date | Person | None,
    ) -> None:
        self._record_dialog = (dialog, original, self._shown_version) if original is not None else None

    def _close_stale_record_dialog(self) -> None:
        if self._record_dialog is None:
            return
        dialog, original, version = self._record_dialog
        if dialog not in self.app.screen_stack:
            self._record_dialog = None
            return
        version_changed = version != self._shown_version
        if not version_changed:
            records: Iterable[TargetModel | Date | Person]
            if isinstance(original, TargetModel):
                records = (target.data for target in self._active_vc.targets)
            elif isinstance(original, Date):
                records = self._active_vc.dates
            else:
                records = self._active_vc.people
            if any(record == original for record in records):
                # The record still exists unchanged – no need to close the dialog
                return

        self._record_dialog = None
        dialog.dismiss(None)
        self.notify(
            "The dialog was closed because its version is no longer displayed. Nothing was changed."
            if version_changed
            else "The dialog was closed because the record was changed or removed outside of the TUI. "
            "Nothing was changed.",
            title="Version changed" if version_changed else "Record changed",
            severity="warning",
            timeout=5,
        )

    # ── Button handlers ────────────────────────────────────────────────────────
    @on(Button.Pressed, "#save-general")
    def handle_save_general(self) -> None:
        self._do_save_general()

    @on(Button.Pressed, "#scroll-add-targets-btn, #scroll-add-dates-btn, #scroll-add-people-btn")
    def handle_add_record(self, event: Button.Pressed) -> None:
        """Open the matching record form from a table header's Add new button."""
        button_id = event.button.id or ""
        tab_name = button_id.removeprefix("scroll-add-").removesuffix("-btn")
        if tab_name == "targets":
            self._open_target_form()
        elif tab_name == "dates":
            self._open_date_form()
        elif tab_name == "people":
            self._open_person_form()

    @staticmethod
    def _row_of(widget: Widget) -> _TargetRow | _DateRow | _PersonRow | None:
        """Return the record row containing *widget* (e.g. its Edit/Remove button)."""
        for node in widget.ancestors:
            if isinstance(node, (_TargetRow, _DateRow, _PersonRow)):
                return node
        return None

    # Rows and dialogs refer to a record by its value, not its position: the project may be reloaded (e.g. after an
    # external change) while a dialog is open, shifting positions. The record is looked up again before changing it.
    def _is_version_shown(self, version: str | None) -> bool:
        """Check that a dialog opened for *version* still applies to the displayed version (notify if not)."""
        if version == self._shown_version:
            return True
        self.notify(
            f"Version {version} is no longer displayed. Nothing was changed.",
            title="Version changed",
            severity="warning",
            timeout=5,
        )
        return False

    def _locate[T](self, records: Iterable[T], original: T, kind: str) -> int | None:
        """Return the current (1-based) position of the record equal to *original*.

        Returns `None` (and notifies) if the record was changed or removed in the meantime, so nothing is modified.
        """
        for index, record in enumerate(records, start=1):
            if record == original:
                return index
        self.notify(
            f"The {kind} was changed or removed outside of the TUI in the meantime. Nothing was changed.",
            title="Record changed",
            severity="warning",
            timeout=5,
        )
        return None

    def _save_failed(self, exc: Exception, title: str) -> None:
        """Report a failed save and re-read the project, discarding the unsaved in-memory changes.

        This also picks up external changes if the save was rejected because the file changed on disk.
        """
        self.notify(str(exc), title=title, severity="error", markup=False)
        cast(SeretoUnifiedApp, self.app).reload_project()

    @on(Button.Pressed, ".config-ppl-remove-btn, .config-targets-remove-btn, .config-date-remove-btn")
    def handle_remove(self, event: Button.Pressed) -> None:
        event.button.focus()
        row = self._row_of(event.button)
        if row is not None:
            self._confirm_remove(row)

    def _confirm_remove(self, row: _TargetRow | _DateRow | _PersonRow) -> None:
        """Push a Yes/No confirmation, then delete the row's record on confirm."""
        version = self._shown_version

        def on_confirm(confirmed: bool | None) -> None:
            if not confirmed:
                return
            if isinstance(row, _TargetRow):
                self._do_remove_target(row.record.data, version)
            elif isinstance(row, _DateRow):
                self._do_remove_date(row.record, version)
            else:
                self._do_remove_person(row.record, version)

        dialog = DeleteConfirmationScreen(f"Remove this {row.kind}?")
        self._track_record_dialog(dialog, row.record.data if isinstance(row, _TargetRow) else row.record)
        self.app.push_screen(dialog, callback=on_confirm)

    @on(Button.Pressed, ".config-ppl-edit-btn, .config-targets-edit-btn, .config-date-edit-btn")
    def handle_edit(self, event: Button.Pressed) -> None:
        event.button.focus()
        row = self._row_of(event.button)
        if row is not None:
            self._edit_row(row)

    def _edit_row(self, row: _TargetRow | _DateRow | _PersonRow) -> None:
        if isinstance(row, _TargetRow):
            self._open_target_form(row.record)
        elif isinstance(row, _DateRow):
            self._open_date_form(row.record)
        else:
            self._open_person_form(row.record)

    def view_record(self, row: _TargetRow | _DateRow | _PersonRow) -> None:
        if isinstance(row, _TargetRow):
            self.show_target_detail(row.record)
        elif isinstance(row, _PersonRow):
            self.show_person_detail(row.record)

    def select_record(self, row: Horizontal) -> None:
        self.clear_record_selection()
        row.add_class("selected")
        self._selected_record_row = row

    def clear_record_selection(self) -> None:
        self.query(".target-row.selected, .date-row.selected, .person-row.selected").remove_class("selected")
        self._selected_record_row = None
        self.refresh_bindings()

    def on_draggable_widget_drag_started(self, event: DraggableWidget.DragStarted) -> None:
        # Avoid the selected style clashing with the dragging style; the row is re-selected on drop
        self.clear_record_selection()

    def on_draggable_widget_dropped(self, event: DraggableWidget.Dropped) -> None:
        self.select_record(event.draggable)
        if isinstance(event.draggable, (_TargetRow, _DateRow, _PersonRow)):
            self._save_order(event.draggable)

    def _save_order(self, moved: _TargetRow | _DateRow | _PersonRow) -> None:
        """Persist the displayed order of *moved*'s list (after a drag and drop) to the configuration."""
        container = moved.parent
        if not isinstance(container, Widget):
            return
        rows = [row for row in container.children if isinstance(row, type(moved))]
        vc = self._active_vc
        kind: Literal["target", "date", "person"]
        records: list[TargetModel] | list[Date] | list[Person]
        refresh: Callable[[], None]
        match moved:
            case _TargetRow():
                kind, records = "target", [t.data for t in vc.targets]
                refresh, tab = self._refresh_targets, "tab-targets"
            case _DateRow():
                kind, records, refresh, tab = "date", vc.dates, self._refresh_dates, "tab-dates"
            case _PersonRow():
                kind, records, refresh, tab = "person", vc.people, self._refresh_people, "tab-people"

        # Rows carry the (1-based) config index of their record; make sure they still describe the current list
        if len(rows) != len(records) or any(
            not 1 <= row.index <= len(records) or records[row.index - 1] != _displayed_record(row) for row in rows
        ):
            self.notify(
                f"The {kind} list was changed outside of the TUI in the meantime. Nothing was changed.",
                title="Records changed",
                severity="warning",
                timeout=5,
            )
            refresh()
            return

        order = [row.index - 1 for row in rows]
        if order == sorted(order):
            # No real change in order
            return
        try:
            vc.reorder_data(kind, order)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        except Exception as exc:
            self._save_failed(exc, f"Failed to save {kind} order")
            return

        # The rows are already in the new order; only their config indexes and the navigation order are stale
        for new_index, row in enumerate(rows, start=1):
            row.index = new_index
        self._record_rows[tab] = list(rows)

    @on(TabbedContent.TabActivated, "#config-tabs")
    def handle_tab_activated(self) -> None:
        self.clear_record_selection()

    def show_target_detail(self, target: Target) -> None:
        title = f"{target.data.category.upper()}  {target.data.name}"
        content = Syntax(
            target.data.model_dump_json(indent=2, exclude_none=True),
            "json",
            line_numbers=False,
            word_wrap=True,
        )
        self.app.push_screen(RecordDetailScreen(title=title, content=content))

    def show_person_detail(self, person: Person) -> None:
        type_label = person.type.value.replace("_", " ").title()
        title = f"{type_label}  {person.name or '(no name)'}"
        details = (
            ("🏢", "Business unit", person.business_unit),
            ("📧", "Email", person.email),
            ("👔", "Role", person.role),
        )
        self.app.push_screen(RecordDetailScreen(title=title, details=details))

    # ── List refresh ───────────────────────────────────────────────────────────
    # A save in the TUI is followed by a reload (the watcher sees the written file); rebuilding unchanged rows would
    # make the list flash, so the rows are only rebuilt if they do not already show the records in this order.
    def _shows(self, tab: str, records: list[TargetModel] | list[Date] | list[Person]) -> bool:
        rows = self._record_rows.get(tab)
        return rows is not None and [
            _displayed_record(row) for row in rows if isinstance(row, (_TargetRow, _DateRow, _PersonRow))
        ] == list(records)

    def _refresh_targets(self) -> None:
        if self._shows("tab-targets", [t.data for t in self._active_vc.targets]):
            return
        container = self.query_one("#targets-list", Vertical)
        container.remove_children()
        rows: list[Horizontal] = []
        for i, t in enumerate(self._active_vc.targets, start=1):
            row = _TargetRow(t, i)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-targets"] = rows

    def _refresh_dates(self) -> None:
        if self._shows("tab-dates", self._active_vc.dates):
            return
        container = self.query_one("#dates-list", Vertical)
        container.remove_children()
        rows: list[Horizontal] = []
        # Rows are shown in configuration order, which the user can change by dragging them
        for index, d in enumerate(self._active_vc.dates, start=1):
            row = _DateRow(d, index)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-dates"] = rows

    def _refresh_people(self) -> None:
        if self._shows("tab-people", self._active_vc.people):
            return
        container = self.query_one("#people-list", Vertical)
        container.remove_children()
        rows: list[Horizontal] = []
        for index, p in enumerate(self._active_vc.people, start=1):
            row = _PersonRow(p, index)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-people"] = rows

    # ── Targets tab actions ────────────────────────────────────────────────────
    def _open_target_form(self, target: Target | None = None) -> None:
        original = target.data if target is not None else None
        initial = _TargetFormData(original) if original is not None else None
        version = self._shown_version
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        dialog = ConfigRecordFormScreen("target", categories=app.categories, initial=initial)
        self._track_record_dialog(dialog, original)
        self.app.push_screen(
            dialog,
            callback=lambda result: self._save_target(result, original, version),
        )

    def _save_target(self, result: _ConfigFormData | None, original: TargetModel | None, version: str | None) -> None:
        if not isinstance(result, _TargetFormData) or not self._is_version_shown(version):
            return
        target_model = result.model

        if original is not None:
            project = self.app.project  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            vc = self._active_vc
            index = self._locate((t.data for t in vc.targets), original, "target")
            if index is None:
                return
            target = vc.targets[index - 1]
            old_path = target.path
            new_path = old_path.parent / (target_model.uname + target.version.path_suffix)

            if new_path != old_path:
                conflicting_target = any(
                    existing.data.uname == target_model.uname
                    for existing_index, existing in enumerate(vc.targets)
                    if existing_index != index - 1
                )
                if conflicting_target:
                    self.notify(
                        f"A target named {target_model.name!r} already exists in this category.",
                        title="Failed to update target",
                        severity="error",
                        markup=False,
                    )
                    return
                if new_path.exists():
                    self.notify(
                        f"Target directory already exists: {new_path}",
                        title="Failed to update target",
                        severity="error",
                        markup=False,
                    )
                    return

            renamed = False
            try:
                if new_path != old_path:
                    old_path.rename(new_path)
                    renamed = True

                vc.targets[index - 1] = Target.load(
                    data=target_model,
                    path=new_path,
                    version=target.version,
                    templates=project.settings.templates_path,
                )
                project.config.save()
            except Exception as exc:
                vc.targets[index - 1] = target
                if renamed:
                    try:
                        new_path.rename(old_path)
                    except OSError as rollback_exc:
                        self.notify(
                            str(rollback_exc),
                            title="Failed to restore target directory",
                            severity="error",
                            markup=False,
                        )
                self._save_failed(exc, "Failed to update target")
                return

            self._refresh_targets()
            self.notify(target_model.name, title="Target updated", timeout=3)
            for screen in self.app.screen_stack:
                if isinstance(screen, ProjectBrowserScreen):
                    screen.refresh_content()
                    break
            return

        project = self.app.project  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        try:
            new_target = Target.new(
                data=target_model,
                project_path=project.path,
                templates=project.settings.templates_path,
                version=self._active_vc.version,
            )
            self._active_vc.add_target(new_target)
            project.config.save()
        except Exception as exc:
            self._save_failed(exc, "Failed to create target")
            return

        self._refresh_targets()
        self.notify(target_model.name, title="Target added", timeout=3)

        # Refresh the project browser to show the new target
        for screen in self.app.screen_stack:
            if isinstance(screen, ProjectBrowserScreen):
                screen.refresh_content()
                break

    def _do_remove_target(self, original: TargetModel, version: str | None) -> None:
        if not self._is_version_shown(version):
            return
        vc = self._active_vc
        index = self._locate((t.data for t in vc.targets), original, "target")
        if index is None:
            return
        try:
            target_path = vc.targets[index - 1].path
            vc.delete_target(index)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            if target_path.is_dir():
                shutil.rmtree(target_path)
            self._selected_record_row = None
            self._refresh_targets()
            self.notify("Target removed.", timeout=3)
            # Refresh the project browser to show the updated targets
            for screen in self.app.screen_stack:
                if isinstance(screen, ProjectBrowserScreen):
                    screen.refresh_content()
                    break
        except Exception as exc:
            self._save_failed(exc, "Failed to remove target")

    # ── General tab actions ────────────────────────────────────────────────────
    def _do_save_general(self) -> None:
        vc = self._active_vc
        id_val = self.query_one("#cfg-id", Input).value.strip()
        name_val = self.query_one("#cfg-name", Input).value.strip()
        desc_val = self.query_one("#cfg-version-desc", Input).value.strip()

        if id_val:
            try:
                _PROJECT_ID_ADAPTER.validate_python(id_val)
            except ValidationError:
                self.notify(
                    "Project ID must be 1–20 characters: letters, digits, '.', '_', '-'.",
                    severity="error",
                )
                return
        else:
            id_val = vc.id  # keep the existing ID if the input is empty

        if not name_val:
            name_val = vc.name  # keep the existing name if the input is empty

        vc.id = id_val
        vc.name = name_val
        vc.version_description = desc_val

        try:
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            self._general_values = self._current_general_values()
            for selector, value in self._general_values.items():
                self.query_one(selector, Input).value = value
            self.notify("General settings saved.", timeout=3)
            # Update the project select options to reflect the new name/ID
            for screen in self.app.screen_stack:
                if isinstance(screen, ProjectBrowserScreen):
                    screen.refresh_project_select()
                    break

        except Exception as exc:
            self._save_failed(exc, "Save failed")

    # ── Dates tab actions ──────────────────────────────────────────────────────
    def _open_date_form(self, date: Date | None = None) -> None:
        initial: _DateFormData | None = None
        version = self._shown_version
        if date is not None:
            match date.date:
                case DateRange():
                    start, end = str(date.date.start), str(date.date.end)
                case _:
                    start, end = str(date.date), ""
            initial = _DateFormData(date.type, start, end)
        dialog = ConfigRecordFormScreen("date", initial=initial)
        self._track_record_dialog(dialog, date)
        self.app.push_screen(
            dialog,
            callback=lambda result: self._save_date(result, date, version),
        )

    def _save_date(self, result: _ConfigFormData | None, original: Date | None, version: str | None) -> None:
        if not isinstance(result, _DateFormData) or not self._is_version_shown(version):
            return
        if not result.start:
            self.notify("Start date is required.", severity="warning", timeout=3)
            return

        try:
            start = SeretoDate(result.start)
        except ValueError:
            self.notify(f"Invalid start date: {result.start!r}. Use DD-Mmm-YYYY.", severity="error", markup=False)
            return

        date_value: SeretoDate | DateRange

        if result.end:
            try:
                end = SeretoDate(result.end)
            except ValueError:
                self.notify(f"Invalid end date: {result.end!r}. Use DD-Mmm-YYYY.", severity="error", markup=False)
                return
            try:
                date_value = DateRange(start=start, end=end)
            except Exception as exc:
                self.notify(str(exc), title="Invalid date range", severity="error", markup=False)
                return
        else:
            date_value = start

        try:
            new_date = Date(type=result.type, date=date_value)
        except Exception as exc:
            self.notify(str(exc), title="Failed to save date", severity="error", markup=False)
            return

        index = None
        if original is not None:
            index = self._locate(self._active_vc.dates, original, "date")
            if index is None:
                return
        if any(
            existing.type == new_date.type
            for existing_index, existing in enumerate(self._active_vc.dates, start=1)
            if existing_index != index
        ):
            self.notify(
                f"A date of type {new_date.type.value!r} already exists.",
                title="Failed to save date",
                severity="error",
                markup=False,
            )
            return
        try:
            if index is not None:
                self._active_vc.dates[index - 1] = new_date
            else:
                self._active_vc.add_date(new_date)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        except Exception as exc:
            self._save_failed(exc, "Failed to save date")
            return

        self._refresh_dates()
        self.notify("Date updated." if index is not None else "Date added.", timeout=3)

    def _do_remove_date(self, original: Date, version: str | None) -> None:
        if not self._is_version_shown(version):
            return
        index = self._locate(self._active_vc.dates, original, "date")
        if index is None:
            return
        try:
            self._active_vc.delete_date(index)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            self._refresh_dates()
            self.notify("Date removed.", timeout=3)
        except Exception as exc:
            self._save_failed(exc, "Failed to remove date")

    # ── People tab actions ─────────────────────────────────────────────────────
    def _open_person_form(self, person: Person | None = None) -> None:
        version = self._shown_version
        initial = (
            _PersonFormData(
                person.type,
                person.name or "",
                person.business_unit or "",
                person.email or "",
                person.role or "",
            )
            if person is not None
            else None
        )
        dialog = ConfigRecordFormScreen("person", initial=initial)
        self._track_record_dialog(dialog, person)
        self.app.push_screen(
            dialog,
            callback=lambda result: self._save_person(result, person, version),
        )

    def _save_person(self, result: _ConfigFormData | None, original: Person | None, version: str | None) -> None:
        if not isinstance(result, _PersonFormData) or not self._is_version_shown(version):
            return

        try:
            new_person = Person(
                type=result.type,
                name=result.name or None,
                business_unit=result.business_unit or None,
                email=result.email or None,
                role=result.role or None,
            )
        except Exception as exc:
            self.notify(str(exc), title="Failed to save person", severity="error", markup=False)
            return

        index = None
        if original is not None:
            index = self._locate(self._active_vc.people, original, "person")
            if index is None:
                return
        try:
            if index is not None:
                self._active_vc.people[index - 1] = new_person
            else:
                self._active_vc.add_person(new_person)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        except Exception as exc:
            self._save_failed(exc, "Failed to save person")
            return

        self._refresh_people()
        self.notify("Person updated." if index is not None else "Person added.", timeout=3)

    def _do_remove_person(self, original: Person, version: str | None) -> None:
        if not self._is_version_shown(version):
            return
        index = self._locate(self._active_vc.people, original, "person")
        if index is None:
            return
        try:
            self._active_vc.delete_person(index)
            self.app.project.config.save()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            self._refresh_people()
            self.notify("Person removed.", timeout=3)
        except Exception as exc:
            self._save_failed(exc, "Failed to remove person")

    # ── Actions ───────────────────────────────────────────────────────────────
    def action_add_new(self) -> None:
        if self._active_tab == "tab-targets":
            self._open_target_form()
        elif self._active_tab == "tab-dates":
            self._open_date_form()
        elif self._active_tab == "tab-people":
            self._open_person_form()

    def _switch_tab(self, offset: int) -> None:
        tabs = self.query_one("#config-tabs", TabbedContent)
        pane_ids = [pane.id for pane in tabs.query(TabPane) if pane.id is not None]

        current_index = pane_ids.index(tabs.active)
        tabs.active = pane_ids[(current_index + offset) % len(pane_ids)]

    def action_previous_tab(self) -> None:
        self._switch_tab(-1)

    def action_next_tab(self) -> None:
        self._switch_tab(1)

    def _move_record_selection(self, offset: int) -> None:
        rows = self._record_rows.get(self._active_tab, [])
        if not rows:
            return

        selected_row = self._selected_record_row
        if not isinstance(selected_row, (_TargetRow, _DateRow, _PersonRow)) or selected_row not in rows:
            row = rows[0] if offset > 0 else rows[-1]
        else:
            current_index = rows.index(selected_row)
            row = rows[(current_index + offset) % len(rows)]

        self.select_record(row)
        row.scroll_visible(animate=False)

    def action_cursor_up(self) -> None:
        self._move_record_selection(-1)

    def action_cursor_down(self) -> None:
        self._move_record_selection(1)

    def action_edit_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _DateRow, _PersonRow)):
            self._edit_row(row)

    def action_remove_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _DateRow, _PersonRow)):
            self._confirm_remove(row)

    def action_view_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _PersonRow)):
            self.view_record(row)


# ── Config row widgets ─────────────────────────────────────────────────────────
class _NonSelectableStatic(Static):
    """A static widget that prevents selection of config row contents."""

    ALLOW_SELECT = False


class _ButtonHitArea(Horizontal):
    """Invisible container that expands a row button's clickable area."""

    def __init__(self, button: Button) -> None:
        super().__init__(classes="config-row-button-hit-area")
        self._button = button

    def compose(self) -> ComposeResult:
        yield self._button

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.post_message(Button.Pressed(self._button))


class RecordRow(Horizontal):
    """Base class for rows representing records."""

    @property
    def record_key(self) -> tuple[str, object] | None:
        raise NotImplementedError

    @property
    def kind(self) -> str:
        raise NotImplementedError


class DraggableWidget(RecordRow):
    """Row that can be reordered among its siblings by dragging it with the mouse."""

    DEFAULT_CSS = """
    DraggableWidget { height: auto; }
    DraggableWidget.-dragging { background: #404040; color: $text; outline: tall $accent; text-style: bold; }
    .-drag-active > DraggableWidget:hover { background: transparent; }
    .-drag-active > DraggableWidget.-dragging { background: #404040; }
    """

    dragging: bool = False
    # Presses on these (e.g. row action buttons) must not start a drag, otherwise the mouse capture steals their click
    NO_DRAG_WIDGETS: tuple[type[Widget], ...] = (Button, _ButtonHitArea)

    class DragStarted(Message):
        """Posted when the mouse is pressed on a draggable widget."""

    class Dropped(Message):
        """Posted when the mouse is released on a draggable widget (after a drag or a plain click)."""

        def __init__(self, draggable: DraggableWidget) -> None:
            super().__init__()
            self.draggable = draggable

    def _set_drag_state(self, dragging: bool) -> None:
        self.dragging = dragging
        self.set_class(dragging, "-dragging")
        # Lets CSS suppress the hover highlight on sibling rows while a drag is in progress
        if isinstance(self.parent, Widget):
            self.parent.set_class(dragging, "-drag-active")

    def _is_drag_handle(self, event: events.MouseDown) -> bool:
        # `event.widget` is unset for events bubbled from the terminal driver, so look up the widget under the pointer
        try:
            node: Widget | None = self.screen.get_widget_at(*event.screen_offset)[0]
        except NoWidget:
            return False
        while node is not None and node is not self:
            if isinstance(node, self.NO_DRAG_WIDGETS):
                return False
            node = node.parent if isinstance(node.parent, Widget) else None
        return True

    def on_mouse_down(self, event: events.MouseDown) -> None:
        """Handle mouse down event for drag and drop."""
        if not self._is_drag_handle(event):
            return
        # Redirect upcoming mouse events to the draggable widget
        self.capture_mouse()
        self._set_drag_state(True)
        self.post_message(self.DragStarted())

    def on_mouse_up(self, event: events.MouseUp) -> None:
        """Handle mouse up event for drag and drop."""
        # Detach the mouse events from the widget
        self.release_mouse()
        was_dragging = self.dragging
        self._set_drag_state(False)
        if was_dragging:
            self.post_message(self.Dropped(self))

    def on_mouse_release(self, event: events.MouseRelease) -> None:
        """Clear the drag state if the mouse capture is lost without a mouse up."""
        self._set_drag_state(False)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        """Handle mouse move event for drag and drop."""
        parent = self.parent
        if not self.dragging or not isinstance(parent, Widget):
            return
        y = event.screen_y
        for sibling in self.siblings:
            # The siblings are aligned vertically, so only the y coordinate needs to be checked
            if sibling.region.y <= y < sibling.region.bottom:
                # Take the sibling's place once the pointer would be over the moved row afterwards (deciding by the
                # hit half would never move single-line rows up, and rows of different heights would flicker)
                if sibling.region.y < self.region.y:
                    if y < sibling.region.y + self.region.height:
                        parent.move_child(self, before=sibling)
                elif y >= sibling.region.bottom - self.region.height:
                    parent.move_child(self, after=sibling)
                return


class _DateRow(DraggableWidget):
    """Single row in the dates table: type, start date, end date + Edit/Remove buttons."""

    def __init__(self, date: Date, index: int) -> None:
        super().__init__(classes="date-row")
        self._date = date
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @index.setter
    def index(self, value: int) -> None:
        self._index = value

    @property
    @override
    def kind(self) -> str:
        return "date"

    @property
    def record(self) -> Date:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._date

    @property
    @override
    def record_key(self) -> tuple[str, object] | None:
        """Identifies the record within a version config, independently of its position (dates are unique by type)."""
        return (self.kind, self._date.type)

    def compose(self) -> ComposeResult:
        type_label = self._date.type.value.replace("_", " ").title()
        yield _NonSelectableStatic(f"[cyan]{type_label}[/cyan]", classes="date-type", markup=True)

        match self._date.date:
            case DateRange():
                start_text, end_text = str(self._date.date.start), str(self._date.date.end)
            case _:
                start_text, end_text = str(self._date.date), "\u2014"
        yield _NonSelectableStatic(start_text, classes="date-start")
        yield _NonSelectableStatic(end_text, classes="date-end")

        yield _ButtonHitArea(
            Button(
                "Edit",
                variant="primary",
                id=f"edit-date-{self._index}",
                classes="config-date-edit-btn",
                tooltip="Edit date",
            )
        )
        yield _ButtonHitArea(
            Button(
                "Remove",
                variant="error",
                id=f"remove-date-{self._index}",
                classes="config-date-remove-btn",
                tooltip="Remove date",
            )
        )

    def on_click(self, event: events.Click) -> None:
        if not isinstance(self.screen, ConfigScreen):
            return
        self.screen.select_record(self)


class _TargetRow(DraggableWidget):
    """Single row in the targets table: category, name + Edit/Remove buttons."""

    def __init__(self, target: Target, index: int) -> None:
        super().__init__(classes="target-row")
        self._target = target
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @index.setter
    def index(self, value: int) -> None:
        self._index = value

    @property
    @override
    def kind(self) -> str:
        return "target"

    @property
    def record(self) -> Target:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._target

    @property
    @override
    def record_key(self) -> tuple[str, object] | None:
        """Identifies the record within a version config, independently of its position (by category and name)."""
        return (self.kind, (self._target.data.category, self._target.data.name))

    def compose(self) -> ComposeResult:
        yield _NonSelectableStatic(
            f"[cyan]{self._target.data.category.upper()}[/cyan]", classes="target-category", markup=True
        )
        yield _NonSelectableStatic(self._target.data.name, classes="target-name")
        yield _ButtonHitArea(
            Button(
                "Edit",
                variant="primary",
                id=f"edit-target-{self._index}",
                classes="config-targets-edit-btn",
                tooltip="Edit target",
            )
        )
        yield _ButtonHitArea(
            Button(
                "Remove",
                variant="error",
                id=f"remove-target-{self._index}",
                classes="config-targets-remove-btn",
                tooltip="Remove target",
            )
        )

    def on_click(self, event: events.Click) -> None:
        if not isinstance(self.screen, ConfigScreen):
            return
        self.screen.select_record(self)
        if event.chain == 2:
            self.screen.view_record(self)


class _PersonRow(DraggableWidget):
    """Single row in the people table: type, name + Edit/Remove buttons."""

    def __init__(self, person: Person, index: int) -> None:
        super().__init__(classes="person-row")
        self._person = person
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @index.setter
    def index(self, value: int) -> None:
        self._index = value

    @property
    @override
    def kind(self) -> str:
        return "person"

    @property
    def record(self) -> Person:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._person

    @property
    @override
    def record_key(self) -> tuple[str, object] | None:
        """Identifies the record within a version config by email; `None` if the person has no email."""
        return (self.kind, self._person.email) if self._person.email else None

    def compose(self) -> ComposeResult:
        type_label = self._person.type.value.replace("_", " ").title()
        yield _NonSelectableStatic(f"[cyan]{type_label}[/cyan]", classes="person-type-badge", markup=True)
        yield _NonSelectableStatic(self._person.name or "[dim](no name)[/dim]", classes="person-name", markup=True)
        yield _ButtonHitArea(
            Button(
                "Edit",
                variant="primary",
                id=f"edit-person-{self._index}",
                classes="config-ppl-edit-btn",
                tooltip="Edit person",
            )
        )
        yield _ButtonHitArea(
            Button(
                "Remove",
                variant="error",
                id=f"remove-person-{self._index}",
                classes="config-ppl-remove-btn",
                tooltip="Remove person",
            )
        )

    def on_click(self, event: events.Click) -> None:
        if not isinstance(self.screen, ConfigScreen):
            return
        self.screen.select_record(self)
        if event.chain == 2:
            self.screen.view_record(self)


def _displayed_record(row: _TargetRow | _DateRow | _PersonRow) -> TargetModel | Date | Person:
    """Return the configuration record shown by *row* (for targets, their data model)."""
    return row.record.data if isinstance(row, _TargetRow) else row.record


class _FindingRow(DraggableWidget):
    """Finding group of a target in the project browser; dragging it among its siblings reorders the findings."""

    def __init__(self, group: FindingGroup, findings: Findings) -> None:
        super().__init__(classes="browser-finding-row")
        self.group = group
        self.findings = findings

    @property
    @override
    def kind(self) -> str:
        return "finding"

    @property
    @override
    def record_key(self) -> tuple[str, object] | None:
        return (self.kind, self.group.uname)

    @staticmethod
    def displayed(group: FindingGroup) -> tuple[str, Risk, str, int]:
        """What a row shows of *group*; the row does not need to be rebuilt as long as this does not change."""
        return (group.uname, group.risk, group.suggested_name, len(group.sub_findings))

    def compose(self) -> ComposeResult:
        count = len(self.group.sub_findings)
        finding_text = Text.assemble(
            ("  ▪ ", "dim"),
            _risk_text(self.group.risk),
            "  ",
            self.group.suggested_name,
            (f"  ({count} sub-finding{'s' if count != 1 else ''})", "dim"),
        )
        yield _NonSelectableStatic(finding_text, classes="browser-finding-item")


# ── Render screen ─────────────────────────────────────────────────────────────
class RenderScreen(_PoppableScreen):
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
        app = cast(SeretoUnifiedApp, self.app)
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


# ── Project browser screen ─────────────────────────────────────────────────────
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


# ── TUI plugin interface and internal registry ─────────────────────────────────
class TuiPlugin:
    """Interface that every plugin which should be also part of the TUI must implement.

    Subclass this class, set the required class attributes, and register it
    from your plugin module's ``register_tui_actions`` function.  SeReTo calls
    that function during :func:`~sereto.cli.cli.load_plugins` (when plugins are
    enabled in global settings), exactly mirroring how ``register_commands`` is
    used for CLI commands.

    Required class attributes:
        label (str): Text shown on the action-bar button within home page.
        screen (Callable[[SeretoUnifiedApp], Screen]): Factory invoked with the
            running app when the button is pressed (or the entry point is
            reached), and returning the :class:`~textual.screen.Screen` to
            push. A bare zero-arg ``Screen`` subclass also works as long as it
            tolerates the extra call-site argument being ignored (use
            ``staticmethod(lambda app: MyScreen())`` in that case). Plugins
            that need private state should build it inside the factory and
            inject it via launch_tui's ``plugin_context`` parameter.

    Optional class attributes:
        id (str): Unique key used for ``launch_tui(entry_point=…)`` routing.
            Defaults to the lower-cased class name when not set.
        requires_project (bool): When ``True`` (the default) the action is
            blocked if no project is currently selected.
        show_in_bar (bool): When ``True`` (the default) a button is rendered in
            the action bar.  Set to ``False`` for entry-point-only tokens.
        binding (str): Optional key (e.g. ``"a"``) which opens the plugin's screen
            from the project browser; shown in the footer with ``label`` as its
            description.  No key binding is created when not set.
        precursor_id (str): Optional id of another registered plugin/screen which
            should be pushed onto the stack *before* this plugin's screen.  Use
            this when the current plugin's screen requires a parent screen below
            it (e.g. a sub-screen that needs its menu screen under it).

    Plugin module convention::

        # my_plugin/__init__.py
        def register_commands(cli):
            cli.add_command(my_command)        # CLI integration

        def register_tui_actions(register_plugin):
            from my_plugin.tui_plugins import CspPlugin
            register_plugin(CspPlugin)          # TUI integration

    Plugin :class:`TuiPlugin` subclass::

        from sereto.tui import TuiPlugin
        from my_plugin.screens import MyScreen

        class MyPlugin(TuiPlugin):
            label = "Just my plugin"
            screen = staticmethod(lambda app: MyScreen())
            # requires_project = True   # default
            # show_in_bar = True        # default
            # binding = "m"             # key which opens the screen from the project browser
    """

    label: ClassVar[str]
    screen: ClassVar[Callable[[SeretoUnifiedApp], Screen[Any]] | Callable[[], Screen[Any]]]
    id: ClassVar[str | None] = None
    requires_project: ClassVar[bool] = True
    show_in_bar: ClassVar[bool] = True
    precursor_id: ClassVar[str | None] = None
    binding: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        missing = [a for a in ("label", "screen") if not hasattr(cls, a)]
        if missing:
            raise TypeError(
                f"{cls.__name__} must define the following class attribute(s): " + ", ".join(f"'{a}'" for a in missing)
            )


@dataclass(frozen=True)
class _TuiEntry:
    """Internal registry entry for ProjectBrowserScreen — not part of the public API."""

    id: str
    label: str
    requires_project: bool
    screen: Callable[[SeretoUnifiedApp], Screen[Any]]
    show_in_bar: bool = field(default=True)
    precursor_id: str | None = field(default=None)
    binding: str | None = field(default=None)


# Module-level registry — populated from built-in TuiPlugin subclasses and
# discovered plugin TuiPlugin subclasses before launch_tui() starts the app.
_ACTION_REGISTRY: list[_TuiEntry] = []


def _register_entry(entry: _TuiEntry) -> None:
    """Add/replace an entry in :data:`_ACTION_REGISTRY` by id."""
    for i, existing in enumerate(_ACTION_REGISTRY):
        if existing.id == entry.id:
            _ACTION_REGISTRY[i] = entry
            return
    _ACTION_REGISTRY.append(entry)


def register_tui_plugin(plugin: type[TuiPlugin]) -> None:
    """Register a :class:`TuiPlugin` subclass in the action registry.

    Call this from your plugin module's ``register_tui_actions`` function::

        def register_tui_actions(register_plugin):
            register_plugin(CspPlugin)

    SeReTo passes this function as the ``register_plugin`` argument when
    loading plugins via :func:`~sereto.cli.cli.load_plugins`.

    Registering the same plugin id again replaces the existing entry
    instead of appending a duplicate.
    """
    entry_id = plugin.id or plugin.__name__.lower()
    _register_entry(
        _TuiEntry(
            entry_id,
            plugin.label,
            plugin.requires_project,
            plugin.screen,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            plugin.show_in_bar,
            plugin.precursor_id,
            plugin.binding,
        )
    )


# ── Project browser screen ─────────────────────────────────────────────────────
def _precursor_chain(action: _TuiEntry, _seen: frozenset[str] = frozenset()) -> list[_TuiEntry]:
    """Return ordered precursor entries for *action*, outermost first."""
    if action.precursor_id is None or action.precursor_id in _seen:
        return []  # no precursor, or cycle guard
    precursor = next((a for a in _ACTION_REGISTRY if a.id == action.precursor_id), None)
    if precursor is None:
        return []
    return [*_precursor_chain(precursor, _seen | {action.id}), precursor]


class ProjectBrowserScreen(Screen[None]):
    """Dropdown project selector with a detail panel filling the remaining space."""

    SUB_TITLE = "Project Browser"

    def __init__(self, name: str | None = None, id: str | None = None, classes: str | None = None) -> None:
        super().__init__(name, id, classes)
        for entry in _ACTION_REGISTRY:
            if entry.binding:
                self._bindings.bind(entry.binding, f"open_plugin({entry.id!r})", entry.label)
        self._version_options: list[tuple[str, str]] = []
        self._project_options: list[tuple[str, Path]] | None = None
        # What the content panel shows (see `_populate_content_panel`)
        self._shown_key: object = None
        self._targets_list: Vertical | None = None
        self._findings_lists: list[Vertical] = []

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
            action = next((a for a in _ACTION_REGISTRY if a.id == app.entry_point), None)
            if action is not None:
                self._open_entry(action)

    def _populate_action_bar(self) -> None:
        """Inject one Button per registered action into the action bar."""
        bar = self.query_one("#action-bar", Horizontal)
        for action in _ACTION_REGISTRY:
            if action.show_in_bar:
                bar.mount(Button(action.label, id=f"action-{action.id}", variant="primary", classes="action-btn"))

    @on(Button.Pressed, ".action-btn")
    def _on_action_btn(self, event: Button.Pressed) -> None:
        entry_id = (event.button.id or "").removeprefix("action-")
        self.action_open_plugin(entry_id)

    def action_open_plugin(self, entry_id: str) -> None:
        """Open the screen of the registered plugin with the given id."""
        action = next((a for a in _ACTION_REGISTRY if a.id == entry_id), None)
        if action is not None:
            self._open_entry(action)

    def _open_entry(self, action: _TuiEntry) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        if action.requires_project and app.current_project is None:
            self.notify("Select a project first.", severity="warning", timeout=3)
            return
        for precursor in _precursor_chain(action):
            self.app.push_screen(precursor.screen(app))
        self.app.push_screen(action.screen(app))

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
            self._shown_key = None  # show the (re)activated project from scratch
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

        # Calculate risk counts
        risk_counts: dict[Risk, int] = {risk: 0 for risk in Risk}
        for target in vc.targets:
            for group in target.findings.groups:
                risk_counts[group.risk] += 1

        # A reorder of findings in the TUI is followed by a reload (the watcher sees the written file); rebuilding the
        # whole panel would make it flash, so only the finding lists which do not show the current findings are rebuilt
        shown_key = (
            project.path,
            version_str,
            risk_counts,
            [(target.data.category.upper(), target.data.name) for target in vc.targets],
        )
        if (
            shown_key == self._shown_key
            and self._targets_list is not None
            and self._targets_list.is_attached
            and self._targets_list.parent is container
        ):
            # Only refresh the findings lists without rebuilding the whole panel
            for findings_list, target in zip(self._findings_lists, vc.targets, strict=True):
                self._refresh_findings_list(findings_list, target.findings)
            return
        # Rebuild the whole panel from scratch
        self._shown_key = shown_key
        self._findings_lists = []
        container.remove_children()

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
        self._targets_list = targets_list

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
                # Findings under this target; drag and drop reorders them within the target
                findings_list = Vertical(classes="browser-findings-list")
                targets_list.mount(findings_list)
                self._findings_lists.append(findings_list)
                self._refresh_findings_list(findings_list, target.findings)

    @staticmethod
    def _refresh_findings_list(findings_list: Vertical, findings: Findings) -> None:
        """Make *findings_list* show the finding groups of *findings*, rebuilding its rows only if they differ."""
        rows = [row for row in findings_list.children if isinstance(row, _FindingRow)]
        if [_FindingRow.displayed(row.group) for row in rows] == [_FindingRow.displayed(g) for g in findings.groups]:
            # Point the rows to the reloaded findings, so a following reorder works with the current data
            for row, group in zip(rows, findings.groups, strict=True):
                row.group, row.findings = group, findings
            return
        # Screen and disk data differ; rebuild the findings list from scratch
        findings_list.remove_children()
        findings_list.mount_all(_FindingRow(group, findings) for group in findings.groups)

    def on_draggable_widget_dropped(self, event: DraggableWidget.Dropped) -> None:
        """Persist the order of a target's finding groups after one of them was dragged and dropped."""
        row = event.draggable
        if not isinstance(row, _FindingRow) or not isinstance(row.parent, Widget):
            return
        event.stop()
        findings = row.findings
        order = [r.group.uname for r in row.parent.children if isinstance(r, _FindingRow)]
        if order == [g.uname for g in findings.groups]:
            # No actual change in order
            return
        try:
            findings.reorder_groups(order)
        except Exception as exc:
            self.notify(
                f"Failed to save the order of findings: {escape(str(exc))}",
                title="Reorder failed",
                severity="error",
                timeout=8,
            )
            self.refresh_content()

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


# ── Unified app ────────────────────────────────────────────────────────────────
class SeretoUnifiedApp(App[None]):
    """The single continuous SeReTo TUI.

    Screens are pushed on top of each other; the base is always
    :class:`ProjectBrowserScreen`.

    File-system changes made outside the TUI flow through a single pipeline: the watchers' observer threads post
    `ProjectFilesChanged`/`ProjectsDirChanged` to the app, which debounces them (`RELOAD_DEBOUNCE`), reloads the data
    and increments `project_revision`/`projects_revision`. Screens displaying project data watch these reactives and
    rebuild themselves.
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
    ) -> None:
        super().__init__()
        self.settings = settings if settings is not None else load_settings_function()
        self.entry_point = entry_point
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

    def action_focus_search(self) -> None:
        """Called by :class:`~sereto.tui.finding.AddSubFindingScreen` after saving.

        Walks the screen stack to find :class:`FindingSearchScreen` and focuses
        its search input. Also refreshes the project browser detail panel.
        """
        for screen in reversed(self.screen_stack):
            if isinstance(screen, FindingSearchScreen):
                screen.action_focus_search()

        for screen in self.screen_stack:
            if isinstance(screen, ProjectBrowserScreen):
                screen.refresh_content()
                break


# ── Built-in TuiPlugin registrations ──────────────────────────────────────────
class _FindingsAddPlugin(TuiPlugin):
    label = "Add finding"
    screen: Callable[[SeretoUnifiedApp], Screen[Any]] = staticmethod(lambda app: FindingSearchScreen())  # type: ignore
    id = "findings_add"
    binding = "a"


class _ConfigPlugin(TuiPlugin):
    label = "Config"
    screen: Callable[[SeretoUnifiedApp], Screen[Any]] = staticmethod(lambda app: ConfigScreen())  # type: ignore
    id = "config"
    binding = "c"


class _RenderPlugin(TuiPlugin):
    label = "Render PDF"
    screen: Callable[[SeretoUnifiedApp], Screen[Any]] = staticmethod(lambda app: RenderScreen())  # type: ignore
    id = "render"
    binding = "p"


_BUILTIN_PLUGINS: list[type[TuiPlugin]] = [
    _FindingsAddPlugin,
    _ConfigPlugin,
    _RenderPlugin,
]


def _register_builtin_actions() -> None:
    """Register built-in actions into :data:`_ACTION_REGISTRY`.

    Plugin TUI actions are registered earlier, during
    :func:`~sereto.cli.cli.load_plugins`, by calling each plugin module's
    ``register_tui_actions(register_plugin)`` function. This function only
    handles the built-in actions that are always present.
    """
    for plugin in _BUILTIN_PLUGINS:
        register_tui_plugin(plugin)
    # Entry-point-only aliases (e.g. `sereto config targets add`); no button,
    # and ConfigScreen itself resolves which tab to open from app.entry_point.
    for entry_id in ConfigScreen.TABS:
        _register_entry(_TuiEntry(entry_id, "", True, lambda app: ConfigScreen(), show_in_bar=False))


# ── Entry point ────────────────────────────────────────────────────────────────
async def launch_tui(
    entry_point: str | None = None,
    project: Project | None = None,
    plugin_context: object | None = None,
) -> None:
    """Launch the unified SeReTo TUI.

    Args:
        entry_point: Optional initial screen to push after the project browser.
            ``"findings_add"`` pushes :class:`FindingSearchScreen`.
            ``"targets"`` pushes :class:`ConfigScreen` with the targets tab selected.
        project: Optional already-loaded project (e.g. from REPL context).
        plugin_context: Optional opaque object for the plugin whose entry point is
            being launched (e.g. CLI-supplied credentials/options).  Read back via
            ``app.plugin_context`` inside that plugin's own screen factory.
    """
    _register_builtin_actions()
    # First-run prompts run their own event loop, so keep them off the TUI loop.
    settings = await asyncio.to_thread(load_settings_function)
    app = SeretoUnifiedApp(entry_point=entry_point, project=project, plugin_context=plugin_context, settings=settings)
    await app.run_async()
