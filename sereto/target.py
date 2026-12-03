import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from pydantic import DirectoryPath, ValidationError, validate_call
from pydantic_core import PydanticSerializationError

from sereto.exceptions import SeretoPathError, SeretoValueError
from sereto.finding import Findings
from sereto.logging import logger
from sereto.models.document import DocumentModel
from sereto.models.locator import LocatorModel
from sereto.models.target import (
    TARGET_ID_PATTERN,
    AnyTargetModel,
    TargetModel,
    parse_target_model,
    target_directory_name,
)
from sereto.models.version import ProjectVersion, validate_version
from sereto.utils import copy_skel


@dataclass
class Target:
    data: TargetModel
    findings: Findings
    path: DirectoryPath
    version: ProjectVersion

    @classmethod
    @validate_call
    def load(cls, data: TargetModel, path: DirectoryPath, version: ProjectVersion, templates: DirectoryPath) -> Self:
        return cls(
            data=data,
            findings=Findings.load_from(target_dir=path, target_locators=data.locators, templates=templates),
            path=path,
            version=version,
        )

    @classmethod
    @validate_call
    def new(
        cls, data: TargetModel, project_path: DirectoryPath, templates: DirectoryPath, version: ProjectVersion
    ) -> Self:
        target_path = project_path / target_directory_name(data.id, version)

        logger.info("Creating target directory: '{}'", target_path)
        target_path.mkdir()

        category_templates = templates / "categories" / data.category

        if (category_templates / "skel").is_dir():
            logger.info("Populating new target directory from: '{}'", category_templates / "skel")
            copy_skel(templates=category_templates, dst=target_path)
        else:
            logger.warning("No 'skel' directory found: '{}'", category_templates)

        return cls.load(data=data, path=target_path, version=version, templates=templates)

    @validate_call
    def to_model(self) -> TargetModel:
        return self.data

    def validate(self, project_path: Path, *, expected_version: ProjectVersion | None = None) -> AnyTargetModel:
        """Check runtime state and return a freshly validated target metadata snapshot."""
        self.check_runtime(project_path, expected_version=expected_version)
        try:
            return parse_target_model(self.data.model_dump_json(warnings="error"))
        except (ValidationError, PydanticSerializationError) as exc:
            raise SeretoValueError(f"invalid target\n\n{exc}") from exc

    def check_runtime(self, project_path: Path, *, expected_version: ProjectVersion | None = None) -> None:
        """Check target state that is not covered by parsing its config metadata."""
        if not isinstance(self.data, TargetModel):
            raise SeretoValueError("invalid target: data must be a TargetModel")
        # Loading can generate an ID, but validation must not change a live target's directory name.
        target_id = getattr(self.data, "id", None)
        if not isinstance(target_id, str) or re.fullmatch(TARGET_ID_PATTERN, target_id) is None:
            raise SeretoValueError(f"invalid target ID: {target_id!r}")
        validate_version(self.version, ProjectVersion)
        if expected_version is not None and self.version != expected_version:
            raise SeretoValueError(f"Target {target_id!r} has version {self.version}, expected {expected_version}.")
        if not isinstance(self.path, Path):
            raise SeretoPathError("invalid target path: expected Path")
        path = self.path.resolve()
        if not path.is_dir():
            raise SeretoPathError(f"Target directory not found or not a directory: '{path}'.")
        expected_path = project_path / self.directory_name
        if path != expected_path.resolve():
            raise SeretoPathError(
                f"Target {target_id!r} in {self.version} has directory '{self.path}', expected '{expected_path}'."
            )

    @property
    def directory_name(self) -> str:
        """Filesystem basename for this version's target instance.

        Returns:
            The target ID with the target prefix and version suffix.
        """
        return target_directory_name(self.data.id, self.version)

    @property
    def uname(self) -> str:
        """Deprecated alias for `directory_name`."""
        return self.directory_name

    @validate_call
    def filter_locators(self, type: str | Iterable[str]) -> list[LocatorModel]:
        """Filter locators by type.

        Args:
            type: The type of locators to filter by. Can be a single type or an iterable of types.

        Returns:
            A list of locators of the specified type.
        """
        type = [type] if isinstance(type, str) else list(type)
        return [loc for loc in self.data.locators if loc.type in type]

    @validate_call
    def filter_documents(self, type: str | Iterable[str]) -> list[DocumentModel]:
        """Filter documents by type.

        Args:
            type: The document type(s) to filter by. Can be a single type or an iterable of types.

        Returns:
            A list of documents of the specified type.
        """
        type = [type] if isinstance(type, str) else list(type)
        return [doc for doc in self.data.documents if doc.type in type]
