import json
import operator
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import reduce
from pathlib import Path
from typing import Literal, Self, overload

from pydantic import DirectoryPath, FilePath, InstanceOf, NonNegativeInt, TypeAdapter, ValidationError, validate_call
from pydantic_core import PydanticSerializationError

from sereto.enums import Risk, TargetExposure
from sereto.exceptions import SeretoConflictError, SeretoPathError, SeretoValueError
from sereto.models.config import ConfigModel, VersionConfigModel, validate_target_ids_unchanged
from sereto.models.date import Date, DateRange, DateType, SeretoDate
from sereto.models.person import Person, PersonType
from sereto.models.target import TargetModel, parse_target_model, target_directory_name
from sereto.models.version import ProjectVersion, SeretoVersion, validate_version
from sereto.risk import Risks
from sereto.sereto_types import TypeRiskDueDates
from sereto.target import Target

# First line validation checks
_RISK_DUE_DATES_ADAPTER = TypeAdapter(TypeRiskDueDates)
_TARGETS_ADAPTER = TypeAdapter(list[InstanceOf[Target]])
_DATES_ADAPTER = TypeAdapter(list[InstanceOf[Date]])
_PEOPLE_ADAPTER = TypeAdapter(list[InstanceOf[Person]])


def _validate_runtime_field[T](value: object, adapter: TypeAdapter[T], name: str) -> None:
    try:
        adapter.validate_python(value, strict=True)
    except ValidationError as exc:
        raise SeretoValueError(f"invalid {name}\n\n{exc}") from exc


@dataclass
class VersionConfig:
    version: ProjectVersion
    id: str
    name: str
    version_description: str
    risk_due_dates: TypeRiskDueDates
    targets: list[Target] = field(default_factory=list)
    dates: list[Date] = field(default_factory=list)
    people: list[Person] = field(default_factory=list)

    @validate_call
    def to_model(self) -> VersionConfigModel:
        """Convert to a file model without checking the full working state."""
        return VersionConfigModel(
            id=self.id,
            name=self.name,
            version_description=self.version_description,
            targets=[target.to_model() for target in self.targets],
            dates=self.dates,
            people=self.people,
        )

    def validate(self, project_path: Path) -> VersionConfigModel:
        """Check runtime config fields and return a freshly validated config-file snapshot."""
        self._check_runtime(project_path)
        _validate_target_directories((self,))
        try:
            return VersionConfigModel.model_validate_json(json.dumps(self._config_payload()))
        except (ValidationError, PydanticSerializationError, TypeError) as exc:
            raise SeretoValueError(f"invalid version config\n\n{exc}") from exc

    def _check_runtime(self, project_path: Path) -> None:
        validate_version(self.version, ProjectVersion)
        _validate_runtime_field(self.risk_due_dates, _RISK_DUE_DATES_ADAPTER, "risk_due_dates")
        _validate_runtime_field(self.targets, _TARGETS_ADAPTER, "version config targets")
        _validate_runtime_field(self.dates, _DATES_ADAPTER, "version config dates")
        _validate_runtime_field(self.people, _PEOPLE_ADAPTER, "version config people")
        try:
            for target in self.targets:
                target.check_runtime(project_path, expected_version=self.version)
        except SeretoValueError as exc:
            raise SeretoValueError(f"invalid version config\n\n{exc}") from exc

    def _config_payload(self) -> dict[str, object]:
        """Collect JSON-ready field values without constructing intermediate models."""
        return {
            "id": self.id,
            "name": self.name,
            "version_description": self.version_description,
            "targets": [target.data.model_dump(mode="json", warnings="error") for target in self.targets],
            "dates": [date.model_dump(mode="json", warnings="error") for date in self.dates],
            "people": [person.model_dump(mode="json", warnings="error") for person in self.people],
        }

    @classmethod
    @validate_call
    def from_model(
        cls,
        model: VersionConfigModel,
        version: ProjectVersion,
        project_path: DirectoryPath,
        templates: DirectoryPath,
        risk_due_dates: TypeRiskDueDates,
    ) -> Self:
        targets: list[Target] = []
        for target in model.targets:
            directory_name = target_directory_name(target.id, version)
            target_path = project_path / directory_name
            if not target_path.is_dir():
                raise SeretoPathError(
                    f"Target directory not found: '{target_path}'. "
                    f"Check id for target {target.name!r} in {version}; "
                    f"the expected directory name is '{directory_name}'."
                )
            targets.append(Target.load(data=target, path=target_path, version=version, templates=templates))
        return cls(
            version=version,
            id=model.id,
            name=model.name,
            version_description=model.version_description,
            targets=targets,
            dates=model.dates,
            people=model.people,
            risk_due_dates=risk_due_dates,
        )

    def due_date_for(self, risk: Risk, exposure: TargetExposure = TargetExposure.external) -> SeretoDate | None:
        """Get the due date for a specific risk level and target exposure.

        Mixed exposure uses the stricter (external) deadlines.
        """
        effective_exposure = TargetExposure.external if exposure == TargetExposure.mixed else exposure
        due_dates = self.risk_due_dates.get(effective_exposure, {})

        if risk not in due_dates:
            return None

        report_sent_date = self.filter_dates(
            type=[DateType.report_sent, DateType.review, DateType.pentest_ongoing], last_date=True
        )
        if report_sent_date is None:
            return None

        # Calculate the due date by adding the risk's due timedelta to the report sent date
        return report_sent_date + due_dates[risk]

    @validate_call
    def filter_targets(
        self,
        category: str | Iterable[str] | None = None,
        name: str | None = None,
        inverse: bool = False,
    ) -> list[Target]:
        """Filter targets based on specified criteria.

        The regular expressions support the syntax of Python's `re` module.

        Args:
            category: The category of the target. Can be a single category, a list of categories, or None.
            name: Regular expression to match the name of the target.
            inverse: If True, return the inverse of the usual results.

        Returns:
            A list of targets matching the criteria.
        """
        # Prepare categories for filtering
        match category:
            case str():
                categories: list[str] | None = [category]
            case Iterable():
                categories = list(category)
            case None:
                categories = None

        filtered_targets = [
            t
            for t in self.targets
            if (categories is None or t.data.category in categories) and (name is None or re.search(name, t.data.name))
        ]

        if inverse:
            return [t for t in self.targets if t not in filtered_targets]
        return filtered_targets

    @validate_call
    def select_target(
        self,
        categories: Iterable[str],
        selector: int | str | None = None,
    ) -> Target:
        # only single target present
        if selector is None:
            if len(self.targets) != 1:
                raise SeretoValueError(
                    f"cannot select target; no selector provided and there are {len(self.targets)} targets present"
                )
            return self.targets[0]

        # by id (case-insensitive, matching the uniqueness rule for IDs)
        if isinstance(selector, str):
            matching = [t for t in self.targets if t.data.id.casefold() == selector.casefold()]
            match len(matching):
                case 0:
                    pass
                case 1:
                    return matching[0]
                case _:
                    raise SeretoValueError(f"multiple targets with id {selector!r} found")

        # by index
        if isinstance(selector, int) or selector.isnumeric():
            ix = selector - 1 if isinstance(selector, int) else int(selector) - 1
            if not (0 <= ix <= len(self.targets) - 1):
                raise SeretoValueError("target index out of range")

            return self.targets[ix]

        # by unique category
        if selector in categories:
            filtered_targets = [t for t in self.targets if t.data.category == selector]
            match len(filtered_targets):
                case 0:
                    raise SeretoValueError(f"category {selector!r} does not contain any target")
                case 1:
                    return filtered_targets[0]
                case _:
                    raise SeretoValueError(
                        f"category {selector!r} contains multiple targets, use unique name when querying"
                    )

        raise SeretoValueError(f"no target matching selector {selector!r} found")

    @validate_call
    @overload
    def filter_dates(
        self,
        type: str | DateType | Iterable[str] | Iterable[DateType] | None = ...,
        start: str | SeretoDate | None = ...,
        end: str | SeretoDate | None = ...,
        *,
        first_date: Literal[True],
        last_date: Literal[False] = False,
        inverse: bool = False,
    ) -> SeretoDate | None: ...

    @overload
    def filter_dates(
        self,
        type: str | DateType | Iterable[str] | Iterable[DateType] | None = ...,
        start: str | SeretoDate | None = ...,
        end: str | SeretoDate | None = ...,
        *,
        first_date: Literal[False] = False,
        last_date: Literal[True],
        inverse: bool = False,
    ) -> SeretoDate | None: ...

    @overload
    def filter_dates(
        self,
        type: str | DateType | Iterable[str] | Iterable[DateType] | None = ...,
        start: str | SeretoDate | None = ...,
        end: str | SeretoDate | None = ...,
        *,
        first_date: Literal[False],
        last_date: Literal[False],
        inverse: bool = False,
    ) -> list[Date]: ...

    def filter_dates(
        self,
        type: str | DateType | Iterable[str] | Iterable[DateType] | None = None,
        start: str | SeretoDate | None = None,
        end: str | SeretoDate | None = None,
        *,
        first_date: bool = False,
        last_date: bool = False,
        inverse: bool = False,
    ) -> list[Date] | SeretoDate | None:
        """Filter dates based on specified criteria.

        The start and end dates are inclusive. For date ranges, a date is considered matching if it completely overlaps
        with the specified range.

        Args:
            type: The type of the date. Can be `DateType`, a list of `DateType`s, or None.
            start: Only dates on or after this date will be included.
            end: Only dates on or before this date will be included.
            first_date: If True, return the earliest date matching the criteria. Even for date ranges, only the start
                date  is considered. The type returned is `SeretoDate` or None.
            last_date: If True, return the latest date matching the criteria. Even for date ranges, only the end date
                is considered. The type returned is `SeretoDate` or None.
            inverse: If True, return the inverse of the usual results.

        Returns:
            For first_date or last_date = True, returns SeretoDate or None. Otherwise, returns a list[Date].
        """
        # Check for invalid parameter combinations
        if first_date and last_date:
            raise SeretoValueError("cannot specify both first_date and last_date")
        if (first_date or last_date) and inverse:
            raise SeretoValueError("cannot specify inverse with first_date or last_date")

        match type:
            case str():
                type = [DateType(type)]
            case Iterable():
                type = [DateType(t) for t in type]
            case None:
                pass

        if isinstance(start, str):
            start = SeretoDate(start)
        if isinstance(end, str):
            end = SeretoDate(end)

        filtered_dates = [
            d
            for d in self.dates
            if (type is None or d.type in type)
            and (
                start is None
                or (isinstance(d.date, DateRange) and d.date.start >= start)
                or (not isinstance(d.date, DateRange) and d.date >= start)
            )
            and (
                end is None
                or (isinstance(d.date, DateRange) and d.date.end <= end)
                or (not isinstance(d.date, DateRange) and d.date <= end)
            )
        ]

        if first_date:
            single_dates = [d.date.start if isinstance(d.date, DateRange) else d.date for d in filtered_dates]
            return min(single_dates, default=None)

        if last_date:
            single_dates = [d.date.end if isinstance(d.date, DateRange) else d.date for d in filtered_dates]
            return max(single_dates, default=None)

        if inverse:
            return [d for d in self.dates if d not in filtered_dates]
        return filtered_dates

    @validate_call
    def filter_people(
        self,
        type: str | PersonType | Iterable[str] | Iterable[PersonType] | None = None,
        name: str | None = None,
        business_unit: str | None = None,
        email: str | None = None,
        role: str | None = None,
        inverse: bool = False,
    ) -> list[Person]:
        """Filter people based on specified criteria.

        The regular expressions support the syntax of Python's `re` module.

        Args:
            type: The type of the person. Can be a single type, a list of types, or None.
            name: Regular expression to match the name of the person.
            business_unit: Regular expression to match the business unit of the person.
            email: Regular expression to match the email of the person.
            role: Regular expression to match the role of the person.
            inverse: If True, return the inverse of the usual results.

        Returns:
            A list of people matching the criteria.
        """
        match type:
            case str():
                type = [PersonType(type)]
            case Iterable():
                type = [PersonType(t) for t in type]
            case None:
                pass

        filtered_people = [
            p
            for p in self.people
            if (type is None or p.type in type)
            and (name is None or (p.name is not None and re.search(name, p.name)))
            and (business_unit is None or (p.business_unit is not None and re.search(business_unit, p.business_unit)))
            and (email is None or (p.email is not None and re.search(email, p.email)))
            and (role is None or (p.role is not None and re.search(role, p.role)))
        ]

        if inverse:
            return [p for p in self.people if p not in filtered_people]
        return filtered_people

    def validate_new_target(self, data: TargetModel) -> None:
        """Validate a proposed target without changing the configuration."""
        model = self.to_model()
        model.targets = [*model.targets, parse_target_model(data)]

    @validate_call
    def add_target(self, target: Target) -> Self:
        """Add a target to the configuration.

        Args:
            target: The target to add.

        Returns:
            The configuration with the added target.
        """
        self.validate_new_target(target.data)
        self.targets.append(target)
        return self

    @validate_call
    def delete_target(self, index: int) -> Self:
        """Delete a target from the configuration.

        Args:
            index: The index of the target to delete. First item is 1.

        Returns:
            The configuration with the target deleted.
        """
        # Convert to 0-based index
        index -= 1

        # Check if the index is in the allowed range
        if not 0 <= index <= len(self.targets) - 1:
            raise SeretoValueError("index out of range")

        # Delete the target
        del self.targets[index]

        return self

    @validate_call
    def add_date(self, date: Date) -> Self:
        """Add a date to the configuration.

        Args:
            date: The date to add.

        Returns:
            The configuration with the added date.
        """
        self.dates.append(date)
        return self

    @validate_call
    def delete_date(self, index: int) -> Self:
        """Delete a date from the configuration.

        Args:
            index: The index of the date to delete. First item is 1.

        Returns:
            The configuration with the date deleted.
        """
        # Convert to 0-based index
        index -= 1

        # Check if the index is in the allowed range
        if not 0 <= index <= len(self.dates) - 1:
            raise SeretoValueError("index out of range")

        # Delete the date
        del self.dates[index]

        return self

    @validate_call
    def add_person(self, person: Person) -> Self:
        """Add a person to the configuration.

        Args:
            person: The person to add.

        Returns:
            The configuration with the added person.
        """
        self.people.append(person)
        return self

    @validate_call
    def delete_person(self, index: int) -> Self:
        """Delete a person from the configuration.

        Args:
            index: The index of the person to delete. First item is 1.

        Returns:
            The configuration with the person deleted.
        """
        # Convert to 0-based index
        index -= 1

        # Check if the index is in the allowed range
        if not 0 <= index <= len(self.people) - 1:
            raise SeretoValueError("index out of range")

        # Delete the person
        del self.people[index]

        return self

    @property
    def report_sent_date(self) -> SeretoDate | None:
        """Get the report sent date

        It has fallback to the review date and last date of the pentest ongoing.
        """
        if (report_sent := self.filter_dates(type=DateType.report_sent, last_date=True)) is not None:
            return report_sent
        else:
            return self.filter_dates(type=[DateType.review, DateType.pentest_ongoing], last_date=True)

    @property
    def total_open_risks(self) -> NonNegativeInt:
        """Get the total number of open risks across all risk levels."""
        return sum(t.findings.risks.sum_open for t in self.targets)

    @property
    def sum_risks(self) -> Risks:
        """Get the sum of risks across all targets."""
        if not self.targets:
            return Risks()
        return reduce(operator.add, (t.findings.risks for t in self.targets))

    @property
    def report_name(self) -> str:
        """Get the report file name based on the project ID and version."""
        version = f" {self.version}" if self.version > ProjectVersion.from_str("v1.0") else ""
        return f"{self.id} - Report{version}.pdf"

    @property
    def sow_name(self) -> str:
        """Get the SoW file name based on the project ID and version."""
        version = f" {self.version}" if self.version > ProjectVersion.from_str("v1.0") else ""
        return f"{self.id} - Statement of Work{version}.pdf"


_VERSION_CONFIGS_ADAPTER = TypeAdapter(dict[InstanceOf[ProjectVersion], InstanceOf[VersionConfig]])


def _validate_target_directories(configs: Iterable[VersionConfig]) -> None:
    """Reject resolved target paths shared across version configs without checking existence."""
    seen: dict[Path, tuple[str, ProjectVersion]] = {}
    for config in configs:
        for target in config.targets:
            path = target.path.resolve()
            if path in seen:
                previous_id, previous_version = seen[path]
                raise SeretoPathError(
                    f"Target directory '{path}' is shared by target {previous_id!r} in {previous_version} "
                    f"and target {target.data.id!r} in {config.version}. "
                    "Each target needs a separate directory; use 'target_<id>_<version>'."
                )
            seen[path] = (target.data.id, config.version)


@dataclass
class Config:
    sereto_version: SeretoVersion
    version_configs: dict[ProjectVersion, VersionConfig]
    path: FilePath
    risk_due_dates: TypeRiskDueDates
    # Content of the file when this configuration was loaded or last saved, `None` if the file did not exist
    _disk_content: bytes | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _validate_target_directories(self.version_configs.values())
        if self._disk_content is None:
            self._disk_content = self._read_disk_content()

    def __post_init__(self) -> None:
        _validate_target_directories(self.version_configs.values())

    @classmethod
    @validate_call
    def load_from(cls, path: FilePath, templates: DirectoryPath, risk_due_dates: TypeRiskDueDates) -> Self:
        config, content = ConfigModel.load_with_content(path)
        return cls.from_model(config, path, templates, risk_due_dates, disk_content=content)

    @classmethod
    def from_model(
        cls,
        config: ConfigModel,
        path: Path,
        templates: DirectoryPath,
        risk_due_dates: TypeRiskDueDates,
        disk_content: bytes | None = None,
    ) -> Self:
        """Build a working configuration from a config-file model.

        `disk_content` is the file content the model was parsed from; if omitted, the current file content is used.
        """
        return cls(
            sereto_version=config.sereto_version,
            version_configs={
                version: VersionConfig.from_model(
                    model=version_config,
                    version=version,
                    project_path=path.parent,
                    templates=templates,
                    risk_due_dates=risk_due_dates,
                )
                for version, version_config in config.version_configs.items()
            },
            path=path,
            risk_due_dates=risk_due_dates,
            _disk_content=disk_content,
        )

    def to_model(self) -> ConfigModel:
        """Convert to a file model without checking the full working state."""
        return ConfigModel(
            sereto_version=self.sereto_version,
            version_configs={version: config.to_model() for version, config in self.version_configs.items()},
        )

    def _read_disk_content(self) -> bytes | None:
        try:
            return self.path.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            return None

    def validate(self) -> ConfigModel:
        """Return a detached, validated config-file snapshot after checking runtime config state.

        This does not write to disk or validate findings; findings are stored in separate files.
        """
        self._check_runtime()
        try:
            payload = {
                "sereto_version": str(self.sereto_version),
                "version_configs": {
                    str(version): config._config_payload() for version, config in self.version_configs.items()
                },
            }
            return ConfigModel.model_validate_json(json.dumps(payload))
        except (ValidationError, PydanticSerializationError, TypeError) as exc:
            raise SeretoValueError(f"invalid config\n\n{exc}") from exc

    def _check_runtime(self) -> None:
        if not isinstance(self.path, Path):
            raise SeretoPathError("invalid config path: expected Path")
        validate_version(self.sereto_version, SeretoVersion)
        _validate_runtime_field(self.risk_due_dates, _RISK_DUE_DATES_ADAPTER, "risk_due_dates")
        _validate_runtime_field(self.version_configs, _VERSION_CONFIGS_ADAPTER, "config version_configs")
        for version, config in self.version_configs.items():
            validate_version(version, ProjectVersion)
            config._check_runtime(self.path.parent)
            if config.version != version:
                raise SeretoValueError(
                    f"Configuration version {config.version} does not match its version key {version}."
                )
        _validate_target_directories(self.version_configs.values())

    def save(self) -> None:
        """Validate the current state and create or update the config file.

        Validation failures leave the file unchanged. This does not undo mutations already
        made to the in-memory configuration.
        """
        self._write_snapshot(self.validate())

    def update(self, data: str | ConfigModel, templates: DirectoryPath) -> None:
        """Validate and persist an edit before updating both the file on disk and live configuration."""
        try:
            payload = data.model_dump_json(warnings="error") if isinstance(data, ConfigModel) else data
            model = ConfigModel.model_validate_json(payload)
        except (ValidationError, PydanticSerializationError) as exc:
            raise SeretoValueError(f"invalid config\n\n{exc}") from exc

        validate_target_ids_unchanged(self.to_model(), model, self.path.parent)

        updated = self.from_model(model, self.path, templates, self.risk_due_dates, disk_content=self._disk_content)
        updated.save()

        self.sereto_version = updated.sereto_version
        self.version_configs = updated.version_configs
        self._disk_content = updated._disk_content

    def _write_snapshot(self, model: ConfigModel) -> None:
        """Write the given configuration model to the config file, creating it if missing.

        Raises:
            SeretoConflictError: If the file changed on disk since this configuration was loaded (or last saved), so
                saving would silently overwrite those changes. Reload the configuration and apply the change again.
        """
        current = self._read_disk_content()
        # A file removed in the meantime is simply recreated, nothing on disk would be overwritten
        if current is not None and current != self._disk_content:
            raise SeretoConflictError(
                f"'{self.path}' was changed outside of this session since it was loaded; reload it and try again"
            )
        content = (model.model_dump_json(indent=2) + "\n").encode("utf-8")
        mode = "wb" if self.path.is_file() else "xb"
        try:
            with self.path.open(mode) as file:
                file.write(content)
        except FileExistsError as exc:
            raise SeretoPathError(f"Cannot create configuration file: '{self.path}' already exists.") from exc
        self._disk_content = content
        
    def update(self, data: str | ConfigModel, templates: DirectoryPath) -> None:
        """Validate JSON or model data, then save and apply configuration changes."""
        try:
            model = ConfigModel.model_validate_json(data.model_dump_json() if isinstance(data, ConfigModel) else data)
        except ValidationError as exc:
            raise SeretoValueError(f"invalid config\n\n{exc}") from exc

        for new_version, new_version_config in model.version_configs.items():
            if new_version not in self.version_configs:
                continue
            # Same version in both - check that target IDs are not changed since they are considered immutable
            existing_ids = {target.data.id for target in self.version_configs[new_version].targets}
            if any(target.id not in existing_ids for target in new_version_config.targets):
                raise SeretoValueError("Target IDs cannot be changed.")

        updated = Config(
            sereto_version=model.sereto_version,
            version_configs={
                version: VersionConfig.from_model(
                    model=version_config,
                    version=version,
                    project_path=self.path.parent,
                    templates=templates,
                    risk_due_dates=self.risk_due_dates,
                )
                for version, version_config in model.version_configs.items()
            },
            path=self.path,
            risk_due_dates=self.risk_due_dates,
        )
        original_content = self.path.read_bytes()
        try:
            updated.save()
        except OSError as exc:
            try:
                # Attempt to restore the original configuration content in case of failure
                self.path.write_bytes(original_content)
            except OSError as rollback_exc:
                logger.error("Failed to restore configuration '{}': {}", self.path, rollback_exc)
            raise SeretoPathError(f"Failed to apply configuration edit: {exc}") from exc

        self.sereto_version = updated.sereto_version
        self.version_configs = updated.version_configs

    @property
    def versions(self) -> list[ProjectVersion]:
        """Get a sorted list of project versions in ascending order."""
        return sorted(list(self.version_configs.keys()))

    @validate_call
    def at_version(self, version: str | ProjectVersion) -> VersionConfig:
        """Return the configuration at a specific version.

        Args:
            version: Selects which version of the configuration should be returned.

        Returns:
            Configuration for the project at the specified version.

        Raises:
            SeretoValueError: If the specified version is unknown.
        """
        if isinstance(version, str):
            version = ProjectVersion.from_str(version)

        if version not in self.versions:
            raise SeretoValueError(f"version '{version}' not found")

        return self.version_configs[version]

    @property
    def first_version(self) -> ProjectVersion:
        """Get the first version present in the configuration."""
        return self.versions[0]

    @property
    def last_version(self) -> ProjectVersion:
        """Get the last version present in the configuration."""
        return self.versions[-1]

    @property
    def first_config(self) -> VersionConfig:
        """Get the configuration for the first project version."""
        return self.at_version(self.first_version)

    @property
    def last_config(self) -> VersionConfig:
        """Get the configuration for the last project version."""
        return self.at_version(self.last_version)

    def due_date(
        self,
        risk: Risk,
        exposure: TargetExposure = TargetExposure.external,
        reported_on: SeretoDate | None = None,
    ) -> SeretoDate | None:
        """Get the due date for a specific risk level and target exposure.

        For findings discovered during a retest, the `reported_on` date can be specified.
        Mixed exposure uses the stricter (external) deadlines.
        """
        effective_exposure = TargetExposure.external if exposure == TargetExposure.mixed else exposure
        due_dates = self.risk_due_dates.get(effective_exposure, {})

        if risk not in due_dates:
            return None

        report_sent_date = (
            self.first_config.filter_dates(
                type=[DateType.report_sent, DateType.review, DateType.pentest_ongoing], last_date=True
            )
            if reported_on is None
            else reported_on
        )
        if report_sent_date is None:
            return None

        # Calculate the due date by adding the risk's due timedelta to the report sent date
        return report_sent_date + due_dates[risk]

    @validate_call
    def add_version_config(
        self, version: ProjectVersion, config: VersionConfigModel, templates: DirectoryPath
    ) -> Self:
        """Add a new version configuration to the project.

        Args:
            version: The version of the new configuration.
            config: The configuration to add.

        Returns:
            The updated configuration.

        Raises:
            SeretoValueError: If the specified version already exists.
        """
        if version in self.versions:
            raise SeretoValueError(f"version '{version}' already exists")

        new_version_config = VersionConfig.from_model(
            model=config,
            version=version,
            project_path=self.path.parent,
            templates=templates,
            risk_due_dates=self.risk_due_dates,
        )
        _validate_target_directories([*self.version_configs.values(), new_version_config])
        self.version_configs[version] = new_version_config

        return self

    @validate_call
    def replace_version_config(
        self, version: ProjectVersion, config: VersionConfigModel, templates: DirectoryPath
    ) -> Self:
        """Replace an existing version configuration.

        Args:
            version: The version of the configuration to replace.
            config: The new configuration.
            templates: The path to the templates directory.

        Returns:
            The updated configuration.

        Raises:
            SeretoValueError: If the specified version does not exist.
        """
        if version not in self.versions:
            raise SeretoValueError(f"version '{version}' does not exist")

        new_version_config = VersionConfig.from_model(
            model=config,
            version=version,
            project_path=self.path.parent,
            templates=templates,
            risk_due_dates=self.risk_due_dates,
        )
        _validate_target_directories(
            [vc for existing_version, vc in self.version_configs.items() if existing_version != version]
            + [new_version_config]
        )
        self.version_configs[version] = new_version_config

        return self
