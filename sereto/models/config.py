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

STABLE_TARGET_IDS_VERSION = SeretoVersion.from_str("0.11.0")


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
        # Case-insensitive, because target directories may appear on a case-insensitive filesystem
        seen: set[str] = set()
        for target in self.targets:
            if target.id.casefold() in seen:
                raise ValueError(f"duplicate target id (case-insensitive): {target.id!r}")
            seen.add(target.id.casefold())
        return self


class ConfigModel(SeretoBaseModel):
    """Model representing the full project configuration in config.json file.

    Attributes:
        sereto_version: Version of SeReTo that produced the config, at least 0.11.0 for stable target IDs.
        version_configs: Configuration for each version of the Project.
    """

    sereto_version: SeretoVersion
    version_configs: dict[ProjectVersion, VersionConfigModel]

    @field_validator("version_configs", mode="before")
    @classmethod
    def adopt_existing_target_directories(cls, value: Any, info: ValidationInfo) -> Any:
        """Adopt name-based directories only for configs older than the stable-ID format."""
        # Check if the config is already migrated to stable target IDs
        version = info.data.get("sereto_version")
        if not isinstance(version, SeretoVersion) or version >= STABLE_TARGET_IDS_VERSION:
            return value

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
                                "Verify and resolve the ambiguity manually."
                            )
                        if not existing_id_directory:
                            target["id"] = legacy_id
                            if isinstance(old_id, str) and old_id.strip() and old_id != legacy_id:
                                logger.warning(
                                    "Replacing ID '{}' of target '{}' in {} with '{}' to adopt directory '{}'",
                                    old_id,
                                    target["name"],
                                    version,
                                    legacy_id,
                                    legacy_name,
                                )
                            else:
                                logger.info(
                                    "Adopting target directory '{}' with ID '{}' in {}",
                                    legacy_name,
                                    legacy_id,
                                    version,
                                )
                targets.append(target)
            versions[version] = {**config, "targets": targets}
        return versions

    @model_validator(mode="after")
    def mark_target_ids_migrated(self, info: ValidationInfo) -> Self:
        """Advance the version only after legacy (name-based targets' dirs) adoption and validation."""
        project_path = info.context.get("project_path") if info.context else None
        if isinstance(project_path, Path) and self.sereto_version < STABLE_TARGET_IDS_VERSION:
            self.sereto_version = STABLE_TARGET_IDS_VERSION.model_copy(deep=True)
        return self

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


def _target_name_key(target: AnyTargetModel) -> str:
    return lower_alphanum(f"{target.category} {target.name}")


def validate_target_ids_unchanged(current: ConfigModel, updated: ConfigModel, project_path: Path) -> None:
    """Reject an update that would change the ID of an existing target.

    In each version present in both configurations, an ID of a current target is protected when its
    target directory exists in `project_path`. Other current IDs, such as IDs generated while loading
    a config that no longer matches the filesystem, are not protected, so such a config can be repaired.

    Each target in the updated configuration must:

    - keep its protected ID unchanged, including letter case, or
    - keep an unprotected current ID (the missing directory is reported when the config is loaded), or
    - use a new ID whose target directory already exists, adopting that directory.

    A target whose normalized category and name match a target with a protected ID must keep that ID
    while that target is still present, so swapping the IDs (or names) of two targets in one edit is
    rejected. A protected target that is removed releases its name for another target.

    Raises:
        SeretoValueError: If any target ID was changed or introduced without an existing directory.
    """
    for version in current.version_configs.keys() & updated.version_configs.keys():
        current_targets = current.version_configs[version].targets
        current_ids = {target.id for target in current_targets}
        protected = [
            target for target in current_targets if (project_path / target_directory_name(target.id, version)).is_dir()
        ]
        protected_ids = {target.id for target in protected}
        protected_by_casefold = {target_id.casefold(): target_id for target_id in protected_ids}
        ids_by_name = {_target_name_key(target): target.id for target in protected}
        updated_targets = updated.version_configs[version].targets
        updated_ids = {target.id for target in updated_targets}

        for target in updated_targets:
            existing_id = protected_by_casefold.get(target.id.casefold())
            if existing_id is not None and existing_id != target.id:
                raise SeretoValueError(
                    f"Target IDs cannot be changed: ID {target.id!r} of target {target.name!r} in {version} "
                    f"differs only in letter case from existing ID {existing_id!r}."
                )
            previous_id = ids_by_name.get(_target_name_key(target))
            # The previous owner of the name is still present (swap), or a protected ID was replaced.
            if (
                previous_id is not None
                and previous_id != target.id
                and (previous_id in updated_ids or target.id not in protected_ids)
            ):
                raise SeretoValueError(
                    f"Target IDs cannot be changed: target {target.name!r} in {version} has ID {target.id!r}, "
                    f"expected {previous_id!r}. To swap target names, rename one target to a temporary name first."
                )
            if target.id in current_ids:
                continue
            if not (project_path / target_directory_name(target.id, version)).is_dir():
                raise SeretoValueError(
                    f"Target IDs cannot be changed: ID {target.id!r} of target {target.name!r} in {version} "
                    "does not belong to any existing target or directory. Add new targets with "
                    "'sereto config targets add' or the TUI."
                )
