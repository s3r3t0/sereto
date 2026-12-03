import importlib.metadata
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Self, TypeVar

from pydantic import DirectoryPath, ValidationError, validate_call
from typing_extensions import ParamSpec

from sereto.config import Config, VersionConfig
from sereto.enums import Risk, TargetExposure
from sereto.exceptions import SeretoPathError, SeretoValueError
from sereto.logging import logger
from sereto.models.config import ConfigModel, validate_target_ids_unchanged
from sereto.models.person import Person
from sereto.models.settings import Settings
from sereto.models.version import ProjectVersion, SeretoVersion
from sereto.plot import risks_plot
from sereto.sereto_types import TypeProjectId
from sereto.settings import load_settings_function
from sereto.target import Target
from sereto.utils import copy_skel

P = ParamSpec("P")
R = TypeVar("R")


@dataclass
class Project:
    _settings: Settings | None = None
    _project_path: DirectoryPath | None = None
    _config: Config | None = None

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            self._settings = load_settings_function()
        return self._settings

    @property
    def path(self) -> DirectoryPath:
        if self._project_path is None:
            self._project_path = get_project_path_from_dir(dir=Path.cwd(), dir_subtree=self.settings.projects_path)
        return self._project_path

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = self._load_config()
        return self._config

    def _load_config(self) -> Config:
        return Config.load_from(
            self.path / "config.json",
            templates=self.settings.templates_path,
            risk_due_dates=self.settings.risk_due_dates,
        )

    def reload(self) -> None:
        """Re-read the project configuration (incl. targets and findings) from disk.

        The configuration is cached on first access, so long-running consumers (e.g. the TUI) must call this to pick
        up changes made to the project files in the meantime. The new configuration is loaded completely before it
        replaces the cached one, so concurrent readers never observe a missing or partially loaded configuration.

        Raises:
            Exception: If loading fails. The previously cached configuration is kept intact.
        """
        self._config = self._load_config()

    def replace_config(self, edited: str, current_config: ConfigModel | None = None) -> None:
        """Validate and save edited JSON without loading the previous config."""
        # Validate the edited JSON data
        try:
            model = ConfigModel.model_validate_json(edited, context={"project_path": self.path})
        except ValidationError as exc:
            raise SeretoValueError(f"invalid config\n\n{exc}") from exc
        # Validate current config if available
        if current_config is None and self.config_path.exists():
            try:
                current_config = ConfigModel.model_validate_json(
                    self.config_path.read_bytes(), context={"project_path": self.path}
                )
            except ValidationError:
                logger.warning("Replacing an invalid config; target ID changes cannot be checked.")
        # Validate target IDs against each other
        if current_config is not None:
            validate_target_ids_unchanged(current_config, model, self.path)

        config = Config.from_model(
            model,
            path=self.config_path,
            templates=self.settings.templates_path,
            risk_due_dates=self.settings.risk_due_dates,
        )
        config.save()
        self._config = config

    def _load_config(self) -> Config:
        return Config.load_from(
            self.path / "config.json",
            templates=self.settings.templates_path,
            risk_due_dates=self.settings.risk_due_dates,
        )

    def reload(self) -> None:
        """Re-read the project configuration (incl. targets and findings) from disk.

        The configuration is cached on first access, so long-running consumers (e.g. the TUI) must call this to pick
        up changes made to the project files in the meantime. The new configuration is loaded completely before it
        replaces the cached one, so concurrent readers never observe a missing or partially loaded configuration.

        Raises:
            Exception: If loading fails. The previously cached configuration is kept intact.
        """
        self._config = self._load_config()

    def replace_config(self, edited: str, current_config: ConfigModel | None = None) -> None:
        """Validate and save edited JSON without loading the previous config."""
        # Validate the edited JSON data
        try:
            model = ConfigModel.model_validate_json(edited, context={"project_path": self.path})
        except ValidationError as exc:
            raise SeretoValueError(f"invalid config\n\n{exc}") from exc
        # Validate current config if available
        if current_config is None and self.config_path.exists():
            try:
                current_config = ConfigModel.model_validate_json(
                    self.config_path.read_bytes(), context={"project_path": self.path}
                )
            except ValidationError:
                logger.warning("Replacing an invalid config; target ID changes cannot be checked.")
        # Validate target IDs against each other
        if current_config is not None:
            validate_target_ids_unchanged(current_config, model, self.path)

        config = Config.from_model(
            model,
            path=self.config_path,
            templates=self.settings.templates_path,
            risk_due_dates=self.settings.risk_due_dates,
        )
        config.save()
        self._config = config

    @validate_call
    def ensure_dir(self, relative_path: str | Path) -> Path:
        """Ensure a directory inside the project exists, creating it if necessary.

        Args:
            relative_path: Path relative to the project root (e.g. "pdf" or "reports/html").

        Returns:
            Absolute Path to the ensured directory.

        Raises:
            SeretoValueError: If the path is absolute or escapes the project root.
            SeretoPathError: If a non-directory object exists at the target path.
        """
        rel = Path(relative_path)
        if rel == Path("") or rel == Path("."):
            return self.path

        if rel.is_absolute():
            raise SeretoValueError("relative_path must be relative, not absolute")

        dest = (self.path / rel).resolve()
        project_root = self.path.resolve()

        if not dest.is_relative_to(project_root):
            raise SeretoValueError("relative_path points outside the project root")

        if dest.exists() and not dest.is_dir():
            raise SeretoPathError("a non-directory object already exists at the requested path")

        if not dest.exists():
            dest.mkdir(parents=True)

        return dest

    @property
    def config_path(self) -> Path:
        """Get the path to the project configuration file."""
        return self.path / "config.json"

    @classmethod
    def load_from(cls, path: DirectoryPath) -> Self:
        if not is_project_dir(path):
            raise SeretoPathError("not a project directory")
        return cls(_project_path=path)


@validate_call
def is_project_dir(path: Path) -> bool:
    """Check if the provided path is a root directory of a project.

    A project directory contains at least `.sereto` and `config.json` files.

    Args:
        path: The path to examine.

    Returns:
        True if the path is a project directory, False otherwise.
    """
    return path.is_dir() and path.exists() and (path / ".sereto").is_file() and (path / "config.json").is_file()


@validate_call
def resolve_project_directory(
    projects_path: DirectoryPath,
    project_id: TypeProjectId,
    *,
    templates_path: DirectoryPath,
) -> Path:
    """Resolve a project identifier to an on-disk path.

    First match wins: if a directory with the exact name of `project_id` exists, it is returned.
    Otherwise, all project directories are scanned and their configurations loaded to find a matching project ID.
    """
    direct_candidate = projects_path / project_id
    if is_project_dir(direct_candidate):
        return direct_candidate

    for entry in projects_path.iterdir():
        if not is_project_dir(entry) or entry == direct_candidate:
            continue

        try:
            config = Config.load_from(
                entry / "config.json",
                templates=templates_path,
                risk_due_dates={},
            )
        except (SeretoValueError, SeretoPathError):
            continue

        if any([config.at_version(ver).id == project_id for ver in config.versions]):
            return entry

    raise SeretoPathError(f"project '{project_id}' does not exist. Use 'ls' to list all projects")


@validate_call
def get_project_path_from_dir(dir: DirectoryPath | None = None, dir_subtree: DirectoryPath = Path("/")) -> Path:
    """Get the path to the project directory.

    Start the search from the 'dir' directory and go up the directory tree until the project directory is
    found or 'dir_subtree' is reached.

    Args:
        dir: The directory to start the search from. Defaults to the current working directory.
        dir_subtree: The directory to stop the search at. Defaults to the root directory.

    Raises:
        SeretoPathError: If the current working directory is not inside the project's (sub)directory.

    Returns:
        The path to the project directory.
    """
    if dir is None:
        dir = Path.cwd()

    # start from the current working directory and go up the directory tree
    for d in [dir] + list(dir.parents):
        # if the current directory is inside the subtree
        if d.is_relative_to(dir_subtree):
            # if the current directory is a project directory
            if is_project_dir(d):
                return d
        else:
            # stop the search before leaving the subtree
            break

    raise SeretoPathError("Not inside project's (sub)directory")


@validate_call
def init_build_dir(
    project: Project, version_config: VersionConfig | None = None, target: Target | None = None
) -> None:
    """Initialize the build directory."""
    if (version_config is None and target is None) or (version_config is not None and target is not None):
        raise SeretoValueError("either 'version_config' or 'target' must be specified")

    # Ensure .build/ directory exists even when there are no targets
    project.ensure_dir(".build")

    # Create target directories in .build/
    targets: list[Target]
    if target is not None:
        targets = [target]
    elif version_config is not None:
        targets = version_config.targets
    else:  # pragma: no cover - guaranteed by the check above
        raise SeretoValueError("either 'version_config' or 'target' must be specified")
    for target in targets:
        project.ensure_dir(f".build/{target.directory_name}")


@validate_call
def project_create_missing(project: Project, version_config: VersionConfig) -> None:
    """Creates missing content in the project.

    Args:
        project: The project instance.
        version_config: Configuration for a specific project version.
    """
    # Initialize the build directory
    init_build_dir(project=project, version_config=version_config)

    project.ensure_dir("layouts/generated")

    for target in version_config.targets:
        # Generate risks plot for the target
        risks_plot(risks=target.findings.risks, path=project.path / ".build" / target.directory_name / "risks.png")


@validate_call
def new_project(
    projects_path: DirectoryPath,
    templates_path: DirectoryPath,
    risk_due_dates: dict[TargetExposure, dict[Risk, timedelta]],
    id: TypeProjectId,
    name: str,
    people: list[Person],
) -> Project:
    """Generates a new project with the specified ID.

    Args:
        projects_path: The path to the projects directory.
        templates_path: The path to the templates directory.
        risk_due_dates: due dates for fixing the findings, for each risk level and target exposure, as a timedelta
        id: The ID of the new project. This should be a string that uniquely identifies the project.
        name: The name of the new project.
        people: Initial list of people from global settings.

    Raises:
        SeretoValueError: If a project with the specified ID already exists in the `projects` directory.
    """
    logger.info("Generating a new project with ID '{}'", id)

    if (new_path := projects_path / id).exists():
        raise SeretoPathError("project with specified ID already exists")
    elif not (skel_path := templates_path / "skel").is_dir():
        raise SeretoPathError(f"skel path '{skel_path}' does not exist or is not a directory")
    else:
        new_path.mkdir()

    sereto_ver = importlib.metadata.version("sereto")

    logger.info("Copying project skeleton")
    copy_skel(templates=templates_path, dst=new_path)

    config_path = new_path / "config.json"

    logger.info("Writing the config '{}'", config_path)
    Config(
        sereto_version=SeretoVersion.from_str(sereto_ver),
        version_configs={
            ProjectVersion.from_str("v1.0"): VersionConfig(
                version=ProjectVersion.from_str("v1.0"),
                id=id,
                name=name,
                version_description="Initial",
                risk_due_dates=risk_due_dates,
                people=people,
            ),
        },
        path=config_path,
        risk_due_dates=risk_due_dates,
    ).save()

    return Project.load_from(new_path)
