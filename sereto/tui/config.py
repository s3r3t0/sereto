"""TUI representation of a project configuration."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

from pydantic import ValidationError
from rich.console import RenderableType
from rich.markup import escape
from rich.syntax import Syntax
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.screen import ModalScreen
from textual.types import NoSelection
from textual.widget import Widget
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)
from tomlkit.exceptions import TOMLKitError

from sereto.config import Config, VersionConfig
from sereto.enums import Environment, TargetExposure
from sereto.exceptions import SeretoConflictError, SeretoException, SeretoPathError
from sereto.models.date import TYPES_WITH_ALLOWED_RANGE, Date, DateRange, DateType, SeretoDate
from sereto.models.locator import get_locator_types
from sereto.models.person import Person, PersonType
from sereto.models.target import TargetDastModel, TargetMobileModel, TargetModel, TargetSastModel
from sereto.project import Project
from sereto.target import Target
from sereto.tui.app import PoppableScreen
from sereto.tui.plugins import ScreenFactory, TuiPlugin
from sereto.tui.project import _PROJECT_ID_ADAPTER, ProjectBrowserScreen
from sereto.tui.widgets.input import InputWithLabel

if TYPE_CHECKING:
    from sereto.tui.app import SeretoUnifiedApp


class ConfigPlugin(TuiPlugin):
    label = "Config"
    id = "config"
    binding = "c"
    screen: ClassVar[ScreenFactory] = staticmethod(lambda app: ConfigScreen())


type _ConfigFormData = TargetModel | Date | Person
# Type alias for the kind of field in a target form used by _TargetFieldSpec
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


# ── Custom widgets definitions ─────────────────────────────────────────────────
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


# ── Form modals ────────────────────────────────────────────────────────────────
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
                    target_initial = self._initial if isinstance(self._initial, TargetModel) else None
                    yield InputWithLabel(
                        Input(
                            value=target_initial.id or "" if target_initial else "",
                            id="modal-target-id",
                            placeholder="Optional target ID",
                        ),
                        "ID",
                    )
                    yield InputWithLabel(
                        Input(
                            value=target_initial.name if target_initial else "",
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
                            value=target_initial.category if target_initial else Select.NULL,
                            disabled=target_initial is not None,
                        )
                    yield Vertical(id="modal-target-specific-fields")
                    yield self._field_row(
                        "Locators",
                        _LocatorListWidget(
                            target_initial.model_dump(mode="json")["locators"] if target_initial else [],
                            id="modal-target-locators",
                        ),
                    )
                    yield self._json_field_row(
                        "Documents",
                        "modal-target-documents",
                        target_initial.model_dump(mode="json")["documents"] if target_initial else [],
                        '[{"type": "doc_type", "value": "doc_value", "description": "optional_description"}]',
                    )
                    extra = target_initial.model_extra if target_initial else None
                    yield self._json_field_row(
                        "Extra fields",
                        "modal-target-extra",
                        extra or {},
                        "{}",
                    )
                elif self._kind == "date":
                    date_initial = self._initial if isinstance(self._initial, Date) else None
                    match date_initial.date if date_initial else None:
                        case DateRange(start=start, end=end):
                            initial_start, initial_end = str(start), str(end)
                        case SeretoDate() as start:
                            initial_start, initial_end = str(start), ""
                        case _:
                            initial_start = initial_end = ""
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
                            value=initial_start,
                            id="modal-date-start",
                            placeholder="DD-Mmm-YYYY",
                        ),
                        "Start",
                    )
                    yield InputWithLabel(
                        Input(
                            value=initial_end,
                            id="modal-date-end",
                            placeholder="DD-Mmm-YYYY (optional)",
                        ),
                        "End",
                        id="modal-date-end-row",
                    )
                else:
                    person_initial = self._initial if isinstance(self._initial, Person) else None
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
                            value=person_initial.name or "" if person_initial else "",
                            id="modal-person-name",
                            placeholder="Full name",
                        ),
                        "Name",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.business_unit or "" if person_initial else "",
                            id="modal-person-bu",
                            placeholder="Business unit",
                        ),
                        "BU",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.email or "" if person_initial else "",
                            id="modal-person-email",
                            placeholder="user@example.com",
                        ),
                        "Email",
                    )
                    yield InputWithLabel(
                        Input(
                            value=person_initial.role or "" if person_initial else "",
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

    # ── Form submission and dismissal ────────────────────────────────────────────
    @on(Button.Pressed, "#config-record-cancel")
    def handle_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#config-record-save")
    def handle_save(self) -> None:
        if self._kind == "target":
            target_initial = self._initial if isinstance(self._initial, TargetModel) else None
            if target_initial is not None:
                category = target_initial.category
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
            self.dismiss(model)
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
                date = Date(type=DateType(date_type), date=date_value)
            except (ValueError, ValidationError) as exc:
                self.notify(str(exc), title="Invalid date", severity="error", markup=False)
                return
            self.dismiss(date)
        else:
            person_type = cast(PersonType | NoSelection, self.query_one("#modal-person-type", Select).value)
            if isinstance(person_type, NoSelection):
                self.notify("Select a person type.", severity="warning", timeout=3)
                return
            name = self.query_one("#modal-person-name", Input).value.strip()
            if not name:
                self.notify("Person name is required.", severity="warning", timeout=3)
                return
            try:
                person = Person(
                    type=PersonType(person_type),
                    name=name,
                    business_unit=self.query_one("#modal-person-bu", Input).value.strip() or None,
                    email=self.query_one("#modal-person-email", Input).value.strip() or None,
                    role=self.query_one("#modal-person-role", Input).value.strip() or None,
                )
            except ValidationError as exc:
                self.notify(str(exc), title="Invalid person", severity="error", markup=False)
                return
            self.dismiss(person)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_submit(self) -> None:
        self.handle_save()

    # ── Date fields ──────────────────────────────────────────────────────────────
    @on(Select.Changed, "#modal-date-type")
    def handle_date_type_changed(self, event: Select.Changed) -> None:
        self._set_date_end_visibility(cast(DateType | NoSelection, event.value))

    def _set_date_end_visibility(self, date_type: DateType | NoSelection) -> None:
        end_row = self.query_one("#modal-date-end-row", InputWithLabel)
        end_input = self.query_one("#modal-date-end", Input)
        end_row.display = date_type in TYPES_WITH_ALLOWED_RANGE
        if not end_row.display:
            end_input.value = ""

    # ── Target field layout and visibility ───────────────────────────────────────
    @on(Select.Changed, "#modal-target-category")
    async def handle_target_category_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, NoSelection):
            self.query_one("#modal-target-specific-fields", Vertical).remove_children()
            return
        await self._rebuild_target_specific_fields(str(event.value))

    async def _rebuild_target_specific_fields(self, category: str) -> None:
        # Clear the container before rebuilding the target-specific fields
        container = self.query_one("#modal-target-specific-fields", Vertical)
        container.remove_children()
        # Obtain the target model
        model = (
            self._initial if isinstance(self._initial, TargetModel) and self._initial.category == category else None
        )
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

    # ── Reading and validating target fields ─────────────────────────────────────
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


# ── Target/Person JSON detail view modal ───────────────────────────────────────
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


type _SaveOutcome = Literal["added", "updated"]


def _save_date(config: Config, version_config: VersionConfig, date: Date, edit_index: int | None) -> _SaveOutcome:
    """Persist a validated date; edit_index is the existing record's 1-based position."""
    if edit_index is None:
        version_config.add_date(date)
    else:
        version_config.dates[edit_index - 1] = date
    config.save()
    return "added" if edit_index is None else "updated"


def _save_person(
    config: Config, version_config: VersionConfig, person: Person, edit_index: int | None
) -> _SaveOutcome:
    if edit_index is None:
        version_config.add_person(person)
    else:
        version_config.people[edit_index - 1] = person
    config.save()
    return "added" if edit_index is None else "updated"


class _TargetRenameConflict(SeretoConflictError):
    """The target cannot be renamed to an existing name or directory."""


_TARGET_SAVE_ERRORS = (OSError, SeretoException, ValueError, TOMLKitError)


def _save_target(project: Project, vc: VersionConfig, model: TargetModel, edit_index: int | None) -> _SaveOutcome:
    templates = project.settings.templates_path
    if edit_index is None:
        vc.add_target(Target.new(data=model, project_path=project.path, templates=templates, version=vc.version))
        project.config.save()
        return "added"

    index = edit_index - 1
    target = vc.targets[index]
    old_path = target.path
    new_path = old_path.parent / (model.uname + target.version.path_suffix)
    renamed = new_path != old_path
    if renamed:
        if any(other.data.uname == model.uname for i, other in enumerate(vc.targets) if i != index):
            raise _TargetRenameConflict(f"A target named {model.name!r} already exists in this category.")
        if new_path.exists():
            raise _TargetRenameConflict(f"Target directory already exists: {new_path}")
        old_path.rename(new_path)

    try:
        vc.targets[index] = Target.load(data=model, path=new_path, version=target.version, templates=templates)
        project.config.save()
    except _TARGET_SAVE_ERRORS as exc:
        vc.targets[index] = target
        if renamed:
            try:
                new_path.rename(old_path)
            except OSError as rollback_exc:
                raise SeretoPathError(f"{exc}\nFailed to restore target directory: {rollback_exc}") from rollback_exc
        raise
    return "updated"


class ConfigScreen(PoppableScreen):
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

    def compose(self) -> ComposeResult:
        yield Header()
        app = cast("SeretoUnifiedApp", self.app)
        tab = self._initial_tab
        if tab is None and app.entry_point in self.TABS:
            tab = f"tab-{app.entry_point}"
        with TabbedContent(id="config-tabs", initial=tab or "tab-general"):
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

    @staticmethod
    def _table_header(add_btn_id: str, *columns: tuple[str, str]) -> ComposeResult:
        """Yield a light-table header row: (label, css-class) column pairs + a trailing 'Add new' button."""
        with Horizontal(classes="table-header"):
            for label, css_class in columns:
                yield Static(label, classes=f"table-header-cell {css_class}")
            yield Button("Add new", id=add_btn_id, variant="success", classes="table-header-add-btn")

    def on_mount(self) -> None:
        app: SeretoUnifiedApp = self.app  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        # Disable the sliding animation on the tab underline bar
        from textual.widgets import Tabs

        _tabs = self.query_one("#config-tabs").query_one(Tabs)
        _orig_highlight = _tabs.__class__._highlight_active
        _tabs._highlight_active = lambda animate=True: _orig_highlight(_tabs, animate=False)  # type: ignore[method-assign]
        # Load project's configuration data
        self._shown_version = app.selected_project_version
        self._general_values = self._current_general_values()
        self._refresh_targets()
        self._refresh_dates()
        self._refresh_people()
        self.watch(app, "project_revision", self._on_project_reloaded, init=False)

    # ── Project reloads and dialog safety ────────────────────────────────────────
    @property
    def _active_vc(self) -> VersionConfig:
        return self.app.project.config.at_version(self.app.selected_project_version)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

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
        self._selected_record_row = None
        self._refresh_targets()
        self._refresh_dates()
        self._refresh_people()
        if selected_key is not None:
            for row in self._record_rows.get(self._active_tab, []):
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
        cast("SeretoUnifiedApp", self.app).reload_project()

    # ── Tab navigation and record selection ──────────────────────────────────────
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

    @on(TabbedContent.TabActivated, "#config-tabs")
    def handle_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        app = cast("SeretoUnifiedApp", self.app)
        if app.entry_point in self.TABS and event.pane.id != f"tab-{app.entry_point}":
            app.cancel_launch_auto_exit()
        self.query(".target-row.selected, .date-row.selected, .person-row.selected").remove_class("selected")
        self._selected_record_row = None
        self.refresh_bindings()

    def _switch_tab(self, offset: int) -> None:
        tabs = self.query_one("#config-tabs", TabbedContent)
        pane_ids = [pane.id for pane in tabs.query(TabPane) if pane.id is not None]

        current_index = pane_ids.index(tabs.active)
        tabs.active = pane_ids[(current_index + offset) % len(pane_ids)]

    def action_previous_tab(self) -> None:
        self._switch_tab(-1)

    def action_next_tab(self) -> None:
        self._switch_tab(1)

    def select_record(self, row: Horizontal) -> None:
        self.query(".target-row.selected, .date-row.selected, .person-row.selected").remove_class("selected")
        row.add_class("selected")
        self._selected_record_row = row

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

    # ── Shared record actions ────────────────────────────────────────────────────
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

    def action_add_new(self) -> None:
        if self._active_tab == "tab-targets":
            self._open_target_form()
        elif self._active_tab == "tab-dates":
            self._open_date_form()
        elif self._active_tab == "tab-people":
            self._open_person_form()

    @staticmethod
    def _row_of(widget: Widget) -> _TargetRow | _DateRow | _PersonRow | None:
        """Return the record row containing *widget* (e.g. its Edit/Remove button)."""
        for node in widget.ancestors:
            if isinstance(node, (_TargetRow, _DateRow, _PersonRow)):
                return node
        return None

    @on(Button.Pressed, ".config-ppl-remove-btn, .config-targets-remove-btn, .config-date-remove-btn")
    def handle_remove(self, event: Button.Pressed) -> None:
        event.button.focus()
        row = self._row_of(event.button)
        if row is not None:
            self._confirm_remove(row)

    def action_remove_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _DateRow, _PersonRow)):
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

    def action_edit_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _DateRow, _PersonRow)):
            self._edit_row(row)

    def _edit_row(self, row: _TargetRow | _DateRow | _PersonRow) -> None:
        if isinstance(row, _TargetRow):
            self._open_target_form(row.record)
        elif isinstance(row, _DateRow):
            self._open_date_form(row.record)
        else:
            self._open_person_form(row.record)

    def action_view_selected(self) -> None:
        row = self._selected_record_row
        if isinstance(row, (_TargetRow, _PersonRow)):
            self.view_record(row)

    def view_record(self, row: _TargetRow | _DateRow | _PersonRow) -> None:
        if isinstance(row, _TargetRow):
            self.show_target_detail(row.record)
        elif isinstance(row, _PersonRow):
            self.show_person_detail(row.record)

    # ── General tab ──────────────────────────────────────────────────────────────
    def _current_general_values(self) -> dict[str, str]:
        vc = self._active_vc
        return dict(zip(self._GENERAL_INPUTS, (vc.id, vc.name, vc.version_description), strict=True))

    @on(Button.Pressed, "#save-general")
    def handle_save_general(self) -> None:
        self._do_save_general()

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

    # ── Targets tab ──────────────────────────────────────────────────────────────
    def _refresh_targets(self) -> None:
        container = self.query_one("#targets-list", Vertical)
        container.remove_children()
        rows: list[Horizontal] = []
        for i, t in enumerate(self._active_vc.targets, start=1):
            row = _TargetRow(t, i)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-targets"] = rows

    def show_target_detail(self, target: Target) -> None:
        title = f"{target.data.category.upper()}  {target.data.name}"
        content = Syntax(
            target.data.model_dump_json(indent=2, exclude_none=True),
            "json",
            line_numbers=False,
            word_wrap=True,
        )
        self.app.push_screen(RecordDetailScreen(title=title, content=content))

    def _open_target_form(self, target: Target | None = None) -> None:
        original = target.data if target is not None else None
        version = self._shown_version
        app = cast("SeretoUnifiedApp", self.app)
        dialog = ConfigRecordFormScreen("target", categories=app.categories, initial=original)
        self._track_record_dialog(dialog, original)

        def on_target_form_closed(result: _ConfigFormData | None) -> None:
            if not isinstance(result, TargetModel) or not self._is_version_shown(version):
                return
            vc = self._active_vc
            edit_index = None
            if original is not None:
                edit_index = self._locate((t.data for t in vc.targets), original, "target")
                if edit_index is None:
                    return
            try:
                outcome = _save_target(app.project, vc, result, edit_index)
            except _TargetRenameConflict as exc:
                self.notify(str(exc), title="Failed to update target", severity="error", markup=False)
                return
            except _TARGET_SAVE_ERRORS as exc:
                self._save_failed(exc, "Failed to create target" if edit_index is None else "Failed to update target")
                return

            if outcome == "added" and app.finish_action("targets", "Target added."):
                return
            self._refresh_targets()
            self.notify(result.name, title="Target added" if outcome == "added" else "Target updated", timeout=3)
            for screen in app.screen_stack:
                if isinstance(screen, ProjectBrowserScreen):
                    screen.refresh_content()
                    break

        app.push_screen(dialog, callback=on_target_form_closed)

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

    # ── Dates tab ────────────────────────────────────────────────────────────────
    def _refresh_dates(self) -> None:
        container = self.query_one("#dates-list", Vertical)
        container.remove_children()
        # Keep each date paired with its real (1-based) index in the underlying config list,
        # since that's what add_date/delete_date/list-item-assignment expect — the display
        # order below is sorted and does not match it.
        indexed_dates = list(enumerate(self._active_vc.dates, start=1))
        sorted_dates = sorted(indexed_dates, key=lambda pair: self.sort_key(pair[1]), reverse=True)
        rows: list[Horizontal] = []
        for index, d in sorted_dates:
            row = _DateRow(d, index)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-dates"] = rows

    def sort_key(self, d: Date) -> tuple[SeretoDate, SeretoDate]:
        if isinstance(d.date, DateRange):
            return (d.date.start, d.date.end)
        else:
            return (d.date, d.date)

    def _open_date_form(self, date: Date | None = None) -> None:
        version = self._shown_version
        dialog = ConfigRecordFormScreen("date", initial=date)
        self._track_record_dialog(dialog, date)

        def on_date_form_closed(result: _ConfigFormData | None) -> None:
            if not isinstance(result, Date) or not self._is_version_shown(version):
                return

            app = cast("SeretoUnifiedApp", self.app)
            version_config = self._active_vc
            edit_index = None
            if date is not None:
                edit_index = self._locate(version_config.dates, date, "date")
                if edit_index is None:
                    return
            try:
                outcome = _save_date(app.project.config, version_config, result, edit_index)
            except (OSError, SeretoConflictError, ValidationError) as exc:
                self._save_failed(exc, "Failed to save date")
                return

            message = "Date added." if outcome == "added" else "Date updated."
            if outcome == "added" and app.finish_action("dates", message):
                return
            self._refresh_dates()
            self.notify(message, timeout=3)

        self.app.push_screen(dialog, callback=on_date_form_closed)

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

    # ── People tab ───────────────────────────────────────────────────────────────
    def _refresh_people(self) -> None:
        container = self.query_one("#people-list", Vertical)
        container.remove_children()
        # Same real-index caveat as _refresh_dates — display order is sorted by type.
        indexed_people = list(enumerate(self._active_vc.people, start=1))
        sorted_people = sorted(indexed_people, key=lambda pair: pair[1].type.value)
        rows: list[Horizontal] = []
        for index, p in sorted_people:
            row = _PersonRow(p, index)
            rows.append(row)
            container.mount(row)
        self._record_rows["tab-people"] = rows

    def show_person_detail(self, person: Person) -> None:
        type_label = person.type.value.replace("_", " ").title()
        title = f"{type_label}  {person.name or '(no name)'}"
        details = (
            ("🏢", "Business unit", person.business_unit),
            ("📧", "Email", person.email),
            ("👔", "Role", person.role),
        )
        self.app.push_screen(RecordDetailScreen(title=title, details=details))

    def _open_person_form(self, person: Person | None = None) -> None:
        version = self._shown_version
        dialog = ConfigRecordFormScreen("person", initial=person)
        self._track_record_dialog(dialog, person)

        def on_person_form_closed(result: _ConfigFormData | None) -> None:
            if not isinstance(result, Person) or not self._is_version_shown(version):
                return
            app = cast("SeretoUnifiedApp", self.app)
            vc = self._active_vc
            edit_index = None
            if person is not None:
                edit_index = self._locate(vc.people, person, "person")
                if edit_index is None:
                    return
            try:
                outcome = _save_person(app.project.config, vc, result, edit_index)
            except (OSError, SeretoConflictError, ValidationError) as exc:
                self._save_failed(exc, "Failed to save person")
                return

            message = "Person added." if outcome == "added" else "Person updated."
            if outcome == "added" and app.finish_action("people", message):
                return
            self._refresh_people()
            self.notify(message, timeout=3)

        self.app.push_screen(dialog, callback=on_person_form_closed)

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


class _DateRow(Horizontal):
    """Single row in the dates table: type, start date, end date + Edit/Remove buttons."""

    def __init__(self, date: Date, index: int) -> None:
        super().__init__(classes="date-row")
        self._date = date
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @property
    def kind(self) -> str:
        return "date"

    @property
    def record(self) -> Date:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._date

    @property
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


class _TargetRow(Horizontal):
    """Single row in the targets table: category, name + Edit/Remove buttons."""

    def __init__(self, target: Target, index: int) -> None:
        super().__init__(classes="target-row")
        self._target = target
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @property
    def kind(self) -> str:
        return "target"

    @property
    def record(self) -> Target:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._target

    @property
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


class _PersonRow(Horizontal):
    """Single row in the people table: type, name + Edit/Remove buttons."""

    def __init__(self, person: Person, index: int) -> None:
        super().__init__(classes="person-row")
        self._person = person
        self._index = index  # 1-based

    @property
    def index(self) -> int:
        return self._index

    @property
    def kind(self) -> str:
        return "person"

    @property
    def record(self) -> Person:
        """The record as displayed (it may differ from the current configuration after a reload)."""
        return self._person

    @property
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
