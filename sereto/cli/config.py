import importlib.metadata
import json
import shutil
from collections.abc import Iterable

import click
from prompt_toolkit.shortcuts import yes_no_dialog
from pydantic import DirectoryPath, TypeAdapter, ValidationError, validate_call
from rich import box
from rich.table import Table

from sereto.cli.date import allows_range
from sereto.cli.utils import Console
from sereto.config import Config, VersionConfig
from sereto.enums import OutputFormat
from sereto.exceptions import SeretoValueError
from sereto.models.config import ConfigModel, VersionConfigModel
from sereto.models.date import Date, DateRange, DateType, SeretoDate
from sereto.models.person import Person, PersonType
from sereto.models.target import AnyTargetModel, TargetDastModel, TargetMobileModel, TargetModel, TargetSastModel
from sereto.models.version import ProjectVersion, SeretoVersion
from sereto.project import Project
from sereto.target import Target

_DATES_ADAPTER = TypeAdapter(list[Date])
_ALL_DATES_ADAPTER = TypeAdapter(dict[str, list[Date]])
_PEOPLE_ADAPTER = TypeAdapter(list[Person])
_ALL_PEOPLE_ADAPTER = TypeAdapter(dict[str, list[Person]])
_TARGETS_ADAPTER = TypeAdapter(list[AnyTargetModel])
_ALL_TARGETS_ADAPTER = TypeAdapter(dict[str, list[AnyTargetModel]])

# -------------
# sereto config
# -------------


@validate_call
def edit_config(
    project: Project,
    non_interactive: bool = False,
    extra_json: str | None = None,
) -> None:
    """Edit the configuration file in default CLI editor.

    When `non_interactive` is True, the config is updated from `extra_json` without opening an editor.
    Otherwise, a valid config is normalized before opening the editor so migrated target IDs are preserved.
    Invalid config text is opened unchanged so it can be repaired.

    Args:
        project: Project's representation.
        non_interactive: If True, run non-interactively.
        extra_json: A JSON string with config fields to update.
    """

    sereto_ver = importlib.metadata.version("sereto")
    config = project.config_path

    # If the config file does not exist, create it with default values
    if not config.is_file():
        Config(
            sereto_version=SeretoVersion.from_str(sereto_ver),
            version_configs={
                ProjectVersion.from_str("v1.0"): VersionConfig(
                    version=ProjectVersion.from_str("v1.0"),
                    id="",
                    name="",
                    version_description="Initial",
                    risk_due_dates=project.settings.risk_due_dates,
                ),
            },
            path=config,
            risk_due_dates=project.settings.risk_due_dates,
        ).save()

    if non_interactive:
        if extra_json is None:
            raise SeretoValueError("'--extra' is required in non-interactive mode.")
        try:
            extra = json.loads(extra_json)
        except json.JSONDecodeError as e:
            raise SeretoValueError(f"Invalid JSON in '--extra': {e}") from e

        if not isinstance(extra, dict):
            raise SeretoValueError("Value of '--extra' must be a JSON object")

        # Apply changes from extra JSON to the candidate configuration for validation before actual editing
        current = project.config
        candidate = current.to_model().model_dump(mode="json")
        version_config = candidate["version_configs"][str(current.last_version)]
        skip_fields = {"version_configs", "targets", "dates", "people"}

        for key, value in extra.items():
            if key in skip_fields:
                continue
            elif key in VersionConfigModel.model_fields:
                version_config[key] = value
            elif key in ConfigModel.model_fields:
                candidate[key] = value
            else:
                raise SeretoValueError(f"Unknown config field: '{key}'")

        current.update(json.dumps(candidate), templates=project.settings.templates_path)
    else:
        original_text = config.read_bytes().decode("utf-8")
        current_config = None
        try:
            # Adopt existing target dirs with legacy naming conventions before opening in the editor
            current_config = ConfigModel.model_validate_json(original_text, context={"project_path": project.path})
        except ValidationError:
            editor_text = original_text
        else:
            # Current configuration is valid
            original_config = json.loads(original_text)
            missing_target_ids = any(
                "id" not in target
                for version_config in original_config["version_configs"].values()
                for target in version_config.get("targets", [])
            )
            needs_normalization = missing_target_ids or original_config["sereto_version"] != str(
                current_config.sereto_version
            )
            editor_text = current_config.model_dump_json(indent=2) if needs_normalization else original_text

        edited = click.edit(text=editor_text, extension=".json")
        if edited is not None:
            # Changes have been made in the editor, try replace the config with the edited
            project.replace_config(edited, current_config=current_config)


@validate_call
def show_config(
    config: Config, output_format: OutputFormat, all: bool = False, version: ProjectVersion | None = None
) -> None:
    """Display the configuration for a project.

    Args:
        config: Configuration of the project.
        output_format: Format of the output.
        all: Whether to show values from all versions or just the last one.
        version: Show config at specific version, e.g. 'v1.0'.
    """
    if version is None:
        version = config.last_version

    version_config = config.at_version(version)

    match output_format:
        case OutputFormat.table:
            Console().print(f"\n\n[blue]{version_config.id} - {version_config.name}\n", justify="center")
            show_targets_config(config=config, output_format=OutputFormat.table, all=all, version=version)
            show_dates_config(config=config, output_format=OutputFormat.table, all=all, version=version)
            show_people_config(config=config, output_format=OutputFormat.table, all=all, version=version)
        case OutputFormat.json:
            if all:
                Console().print_json(config.to_model().model_dump_json())
            else:
                Console().print_json(version_config.to_model().model_dump_json())


# -------------------
# sereto config dates
# -------------------


@validate_call
def add_dates_config(
    config: Config,
    version: ProjectVersion | None = None,
    date_type: DateType | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> None:
    """Add date to the configuration.

    Args:
        config: Configuration of the project.
        version: The version of the project. If not provided, the last version is used.
        date_type: The type of the date event.
        start_date: The start date str in DD-Mmm-YYYY format.
        end_date: The end date str in DD-Mmm-YYYY format.
    """
    if version is None:
        version = config.last_version

    new_date = _build_date_from_options(date_type=date_type, start_date=start_date, end_date=end_date)

    # Add the date to the configuration
    config.at_version(version).add_date(new_date)

    # Write the configuration
    config.save()


def _build_date_from_options(
    date_type: DateType | None,
    start_date: str | None,
    end_date: str | None,
) -> Date:
    """Build a Date from CLI options for the non-interactive flow."""
    if date_type is None or not start_date:
        raise SeretoValueError(
            "Both '--type' and '--date' must be provided. Optionally, '--end' can also be provided for a date range."
        )
    if end_date and not allows_range(date_type):
        raise SeretoValueError("End date is not allowed for date types that do not allow ranges.")

    parsed_start = SeretoDate(start_date)
    parsed_end = SeretoDate(end_date) if end_date else parsed_start
    value: SeretoDate | DateRange = (
        DateRange(start=parsed_start, end=parsed_end)
        if allows_range(date_type) and parsed_start != parsed_end
        else parsed_start
    )
    return Date(type=date_type, date=value)


@validate_call
def _get_dates_table(version_config: VersionConfigModel, version: ProjectVersion) -> Table:
    """Get table of dates from specified VersionConfig."""
    table = Table(
        "%",
        "Type",
        "From",
        "To",
        title=f"Dates {version}",
        box=box.MINIMAL,
    )

    for ix, d in enumerate(version_config.dates, start=1):
        match d.date:
            case DateRange():
                table.add_row(
                    str(ix),
                    d.type.value,
                    str(d.date.start),
                    str(d.date.end),
                )
            case _:
                table.add_row(str(ix), d.type.value, str(d.date), "[yellow]n/a")

    return table


@validate_call
def show_dates_config(
    config: Config,
    output_format: OutputFormat,
    all: bool,
    version: ProjectVersion | None,
) -> None:
    """Display the configured dates.

    By default, if neither of `version` and `all` arguments are used, dates from the latest version are displayed.

    Args:
        config: Configuration of the project.
        output_format: Select format of the output.
        all: Show dates from all versions.
        version: Show dates from specific version.
    """
    if version is None:
        version = config.last_version

    match output_format:
        case OutputFormat.table:
            for ver in config.versions if all else [version]:
                Console().line()
                table = _get_dates_table(version_config=config.at_version(version=ver).to_model(), version=ver)
                Console().print(table, justify="center")
        case OutputFormat.json:
            if all:
                all_dates = _ALL_DATES_ADAPTER.validate_python(
                    {str(ver): config.at_version(version=ver).dates for ver in config.versions}
                )
                Console().print_json(_ALL_DATES_ADAPTER.dump_json(all_dates).decode("utf-8"))
            else:
                dates = _DATES_ADAPTER.validate_python(config.at_version(version).dates)
                Console().print_json(_DATES_ADAPTER.dump_json(dates).decode("utf-8"))


# --------------------
# sereto config people
# --------------------


@validate_call
def add_people_config(
    config: Config,
    version: ProjectVersion | None = None,
    person_type: PersonType | None = None,
    person_name: str | None = None,
    business_unit: str | None = None,
    email: str | None = None,
    role: str | None = None,
) -> None:
    """Add person to the configuration.

    Args:
        config: Configuration of the project.
        version: The version of the project. If not provided, the last version is used.
        person_type: The type of the person.
        person_name: The name of the person.
        business_unit: The business unit of the person.
        email: The email address of the person.
        role: The role of the person.
    """
    if version is None:
        version = config.last_version

    new_person = _build_person_from_options(
        person_type=person_type,
        person_name=person_name,
        business_unit=business_unit,
        email=email,
        role=role,
    )

    # Add the person to the configuration
    config.at_version(version).add_person(new_person)

    # Write the configuration
    config.save()


def _build_person_from_options(
    person_type: PersonType | None,
    person_name: str | None,
    business_unit: str | None,
    email: str | None,
    role: str | None,
) -> Person:
    """Build a Person from CLI options for the non-interactive flow."""
    if person_type is None:
        raise SeretoValueError("Person type must be provided.")
    return Person(
        type=person_type,
        name=person_name or None,
        business_unit=business_unit or None,
        email=email or None,
        role=role or None,
    )


@validate_call
def _get_person_table(version_config: VersionConfigModel, version: ProjectVersion) -> Table:
    """Get table of people from specified VersionConfig."""
    table = Table(
        "%",
        "Type",
        "Name",
        "BU",
        "Email",
        "Role",
        title=f"People {version}",
        box=box.MINIMAL,
    )

    for ix, person in enumerate(version_config.people, start=1):
        table.add_row(
            str(ix),
            person.type,
            person.name if person.name is not None else "[yellow]n/a",
            (person.business_unit if person.business_unit is not None else "[yellow]n/a"),
            person.email if person.email is not None else "[yellow]n/a",
            person.role if person.role is not None else "[yellow]n/a",
        )

    return table


@validate_call
def show_people_config(config: Config, output_format: OutputFormat, all: bool, version: ProjectVersion | None) -> None:
    """Display the configured people.

    By default, if neither of `version` and `all` arguments are used, people from the latest version are displayed.

    Args:
        config: Configuration of the project.
        output_format: Select format of the output.
        all: Show people from all versions.
        version: Show people from specific version.
    """
    if version is None:
        version = config.last_version

    match output_format:
        case OutputFormat.table:
            for ver in config.versions if all else [version]:
                Console().line()
                table = _get_person_table(version_config=config.at_version(version=ver).to_model(), version=ver)
                Console().print(table, justify="center")
        case OutputFormat.json:
            if all:
                all_people = _ALL_PEOPLE_ADAPTER.validate_python(
                    {str(ver): config.at_version(version=ver).people for ver in config.versions}
                )
                Console().print_json(_ALL_PEOPLE_ADAPTER.dump_json(all_people).decode("utf-8"))
            else:
                people = _PEOPLE_ADAPTER.validate_python(config.at_version(version).people)
                Console().print_json(_PEOPLE_ADAPTER.dump_json(people).decode("utf-8"))


# ---------------------
# sereto config targets
# ---------------------


@validate_call
def add_target(
    project_path: DirectoryPath,
    templates: DirectoryPath,
    config: Config,
    categories: Iterable[str],
    version: ProjectVersion | None = None,
    category: str | None = None,
    target_name: str | None = None,
    extra_json: str | None = None,
) -> None:
    """Add target to the configuration.

    Args:
        project_path: Path to the project directory.
        templates: Path to the templates directory.
        config: Configuration of the project.
        categories: List of all categories.
        version: The version of the project. If not provided, the last version is used.
        category: Category of the target.
        target_name: Name of the target.
        extra_json: Extra target fields as a JSON string.
    """
    if version is None:
        version = config.last_version

    new_target_model = _build_target_from_options(
        category=category, target_name=target_name, categories=categories, extra_json=extra_json
    )
    version_config = config.at_version(version)
    version_config.validate_new_target(new_target_model)

    # Create the target instance, including on the filesystem
    new_target = Target.new(data=new_target_model, project_path=project_path, templates=templates, version=version)

    # Add the target to the configuration
    version_config.add_target(new_target)

    # Write the configuration
    config.save()


def _build_target_from_options(
    category: str | None,
    target_name: str | None,
    categories: Iterable[str],
    extra_json: str | None = None,
) -> TargetModel:
    """Build a TargetModel from CLI options for the non-interactive flow."""

    if not category or not target_name:
        raise SeretoValueError("Both category and target name must be provided when using non-interactive mode.")

    category = category.lower()
    categories = list(categories)

    if category not in categories:
        raise SeretoValueError(f"Invalid category '{category}'. Must be one of: {', '.join(categories)}.")

    try:
        extra = json.loads(extra_json) if extra_json else {}
    except json.JSONDecodeError as e:
        raise SeretoValueError(f"Invalid JSON in '--extra': {e}") from e

    if not isinstance(extra, dict):
        raise SeretoValueError("'--extra' must be a JSON object, e.g. '{\"environment\": \"production\"}'")

    model_class: type[TargetModel]
    match category:
        case "dast":
            model_class = TargetDastModel
        case "sast":
            model_class = TargetSastModel
        case "mobile":
            model_class = TargetMobileModel
        case _:
            model_class = TargetModel

    reserved = {"category", "name"}
    valid_fields = set(model_class.model_fields.keys()) - reserved
    for key in extra:
        if key not in valid_fields:
            raise SeretoValueError(
                f"Unknown field '{key}' for category '{category}'. "
                f"Valid extra fields: {', '.join(sorted(valid_fields)) or 'none'}."
            )

    try:
        data = {"category": category, "name": target_name, **extra}
        return model_class.model_validate(data, strict=False)
    except Exception as e:
        if isinstance(e, ValidationError):
            errors = "; ".join(f"{' -> '.join(str(loc) for loc in err['loc'])}: {err['msg']}" for err in e.errors())
            raise SeretoValueError(f"Invalid value(s) in '--extra': {errors}") from e
        raise


@validate_call
def delete_target(
    config: Config, index: int, version: ProjectVersion | None = None, interactive: bool = False
) -> None:
    """Delete target from the configuration by its index.

    Args:
        config: Configuration of the project.
        index: Index to item which should be deleted. First item is 1.
        version: The version of the project. If not provided, the last version is used.
        interactive: Whether to ask for confirmations.
    """
    if version is None:
        version = config.last_version

    # Extract the filesystem path before deleting the values
    version_config = config.at_version(version)
    target_path = version_config.targets[index - 1].path

    # Delete the date from the configuration
    version_config.delete_target(index=index)

    # Write the configuration
    config.save()

    # Delete target from the filesystem
    if (
        target_path.is_dir()
        and interactive
        and yes_no_dialog(title="Confirm", text=f"Delete '{target_path}' from the filesystem?").run()
    ):
        shutil.rmtree(target_path)


@validate_call
def _get_target_table(version_config: VersionConfigModel, version: ProjectVersion) -> Table:
    """Get table of targets from specified VersionConfig."""
    table = Table(
        "%",
        "Category",
        "Name",
        title=f"Targets {version}",
        box=box.MINIMAL,
    )
    for ix, target in enumerate(version_config.targets, start=1):
        table.add_row(str(ix), target.category, target.name)

    return table


@validate_call
def show_targets_config(
    config: Config, output_format: OutputFormat, all: bool, version: ProjectVersion | None
) -> None:
    """Display the configured targets.

    By default, if neither of `version` and `all` arguments are used, targets from the latest version are displayed.

    Args:
        config: Configuration of the project.
        output_format: Select format of the output.
        all: Show targets from all versions.
        version: Show targets from the specified project's version.
    """
    if version is None:
        version = config.last_version

    match output_format:
        case OutputFormat.table:
            for ver in config.versions if all else [version]:
                Console().line()
                table = _get_target_table(version_config=config.at_version(version=ver).to_model(), version=ver)
                Console().print(table, justify="center")
        case OutputFormat.json:
            if all:
                all_targets = _ALL_TARGETS_ADAPTER.validate_python(
                    {
                        str(ver): [t.to_model() for t in config.at_version(version=ver).targets]
                        for ver in config.versions
                    }
                )
                Console().print_json(_ALL_TARGETS_ADAPTER.dump_json(all_targets).decode("utf-8"))
            else:
                target_models = [t.to_model() for t in config.at_version(version).targets]
                targets = _TARGETS_ADAPTER.validate_python(target_models)
                Console().print_json(_TARGETS_ADAPTER.dump_json(targets).decode("utf-8"))
