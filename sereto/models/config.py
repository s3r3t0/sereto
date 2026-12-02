import re
from pathlib import Path
from typing import Any, Self, cast

from pydantic import Field, FilePath, ValidationError, ValidationInfo, field_validator, model_validator, validate_call

from sereto.exceptions import SeretoPathError, SeretoValueError
from sereto.logging import logger
from sereto.models.base import SeretoBaseModel
from sereto.models.date import Date
from sereto.models.person import Person
from sereto.models.target import (
    TARGET_ID_PATTERN,
    AnyTargetModel,
    target_directory_name,
)
from sereto.models.version import ProjectVersion, SeretoVersion
from sereto.utils import lower_alphanum


class VersionConfigModel(SeretoBaseModel):
    """Model with core attributes for a specific version of the project configuration.

    Attributes:
        id: The ID of the project.
        name: The name of the project.
        version_description: The description of the version (e.g. "retest").
        targets: List of targets.
        dates: List of dates.
        people: List of people.
    """

    id: str
    name: str
    version_description: str
    targets: list[AnyTargetModel] = Field(default_factory=list)
    dates: list[Date] = Field(default_factory=list)
    people: list[Person] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_target_names(self) -> Self:
        names = [lower_alphanum(f"{target.category} {target.name}") for target in self.targets]
        if len(names) != len(set(names)):
            raise ValueError("duplicate target name within same category")
        return self

    @model_validator(mode="after")
    def unique_target_ids(self) -> Self:
        seen: set[str] = set()
        for target in self.targets:
            if target.id in seen:
                raise ValueError(f"duplicate target id: {target.id!r}")
            seen.add(target.id)
        return self


class ConfigModel(SeretoBaseModel):
    """Model representing the full project configuration in config.json file.

    Attributes:
        sereto_version: Version of SeReTo which produced the config.
        version_configs: Configuration for each version of the Project.
    """

    sereto_version: SeretoVersion
    version_configs: dict[ProjectVersion, VersionConfigModel]

    @field_validator("version_configs", mode="before")
    @classmethod
    def adopt_existing_target_directories(cls, value: Any, info: ValidationInfo) -> Any:
        """Adopt existing target directories with legacy naming conventions.

        Reject conflicting ID-based and category/name directories rather than guessing
        whether the configuration has already been migrated. Otherwise preserve existing
        ID-based directories or adopt legacy directories. Leave missing-ID generation to the target model.
        """
        project_path = info.context.get("project_path") if info.context else None
        if not isinstance(project_path, Path) or not isinstance(value, dict):
            return value

        versions = dict(cast(dict[str | ProjectVersion, Any], value))
        for version, config in versions.items():
            if not isinstance(config, dict) or not isinstance(config.get("targets"), list):
                continue
            config = cast(dict[str, Any], config)
            project_version = version if isinstance(version, ProjectVersion) else ProjectVersion.from_str(version)
            targets: list[Any] = []
            for target in config["targets"]:
                if not isinstance(target, dict):
                    targets.append(target)
                    continue
                target = dict(cast(dict[str, Any], target))
                old_id = target.get("id")
                id_directory_name = (
                    target_directory_name(old_id, project_version)
                    if isinstance(old_id, str) and re.fullmatch(TARGET_ID_PATTERN, old_id) is not None
                    else None
                )
                existing_id_directory = id_directory_name is not None and (project_path / id_directory_name).is_dir()
                if isinstance(target.get("category"), str) and isinstance(target.get("name"), str):
                    legacy_id = lower_alphanum(f"{target['category']}_{target['name']}")
                    legacy_name = target_directory_name(legacy_id, project_version)
                    if (project_path / legacy_name).is_dir():
                        if existing_id_directory and old_id != legacy_id:
                            raise ValueError(
                                f"Ambiguous target directories for target {target['name']!r} in {version}: "
                                f"both ID-based '{id_directory_name}' "
                                f"and legacy '{legacy_name}' exist. "
                                "Cannot determine whether the configuration has already been migrated. "
                                "Verify and resolve the ambiguity manually."
                            )
                        if not existing_id_directory:
                            target["id"] = legacy_id
                            logger.info(
                                "Adopting target directory '{}' with ID '{}' in {}", legacy_name, legacy_id, version
                            )
                targets.append(target)
            versions[version] = {**config, "targets": targets}
        return versions

    @classmethod
    @validate_call
    def load_from(cls, file: FilePath) -> Self:
        """Load the configuration from a JSON file.

        Args:
            file: The path to the configuration file.

        Returns:
            The configuration object.

        Raises:
            SeretoPathError: If the file is not found or permission is denied.
            SeretoValueError: If the configuration is invalid.
        """
        return cls.load_with_content(file)[0]

    @classmethod
    @validate_call
    def load_with_content(cls, file: FilePath) -> tuple[Self, bytes]:
        """Load the configuration from a JSON file, together with the exact file content it was parsed from.

        Args:
            file: The path to the configuration file.

        Returns:
            The configuration object and the file content.

        Raises:
            SeretoPathError: If the file is not found or permission is denied.
            SeretoValueError: If the configuration is invalid.
        """
        try:
            content = file.read_bytes()
            return cls.model_validate_json(content, context={"project_path": file.parent}), content
        except FileNotFoundError:
            raise SeretoPathError(f"file not found at '{file}'") from None
        except PermissionError:
            raise SeretoPathError(f"permission denied for '{file}'") from None
        except ValidationError as e:
            raise SeretoValueError(f"invalid config\n\n{e}") from e
