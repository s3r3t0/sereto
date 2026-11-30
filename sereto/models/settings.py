import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Self

from annotated_types import MinLen
from click import get_app_dir
from pydantic import (
    DirectoryPath,
    Field,
    FilePath,
    ValidationError,
    field_validator,
    model_validator,
    validate_call,
)
from rich.markup import escape

from sereto.enums import FileFormat, Risk, TargetExposure
from sereto.exceptions import SeretoCalledProcessError, SeretoPathError, SeretoValueError
from sereto.logging import logger
from sereto.models.base import SeretoBaseModel, SeretoBaseSettings
from sereto.models.person import Person
from sereto.sereto_types import TypeCategories
from sereto.utils import replace_strings


class RenderTool(SeretoBaseModel):
    """Commands used in recipes.

    Attributes:
        name: name of the tool
        command: command to run
        args: list of arguments to pass to the command
    """

    name: str
    command: str
    args: list[str]

    @validate_call
    def run(
        self, cwd: DirectoryPath | None = None, input: bytes | None = None, replacements: dict[str, str] | None = None
    ) -> bytes:
        # Prepare the command
        command = [self.command] + self.args
        if replacements is not None:
            command = replace_strings(text=command, replacements=replacements)
        logger.info("Running command: {}", " ".join(command))
        command_preview = escape(" ".join(command))
        logger.info("[bold bright_cyan]▶ Running command[/]: [italic dim]{}[/]", command_preview, markup=True)

        env = os.environ.copy()
        python_bin_dir = str(Path(sys.executable).parent)
        path_entries = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
        if python_bin_dir not in path_entries:
            env["PATH"] = os.pathsep.join([python_bin_dir, *path_entries]) if path_entries else python_bin_dir

        # Run the command and measure the execution time
        start_time = time.time()
        try:
            # Commands come from the user's own render recipes; run as an argument list, never through a shell
            result = subprocess.run(command, cwd=cwd, input=input, capture_output=True, env=env)  # noqa: S603
        except FileNotFoundError:
            raise SeretoPathError(
                f"command {command[0]!r} not found; make sure it is installed and available in PATH"
            ) from None
        end_time = time.time()

        # Check if the command failed
        if result.returncode != 0:
            stderr_raw = result.stderr.decode("utf-8", errors="replace").rstrip()
            stderr = escape(stderr_raw) if stderr_raw else "no stderr output"
            logger.error(
                "[bold bright_red]✖ Command failed[/] (exit code {}): [italic dim]{}[/]\n"
                "[bright_black]┌─ stderr ────────────────────────────────────────────[/]\n"
                "[bright_black]│[/] [red]{}[/]\n"
                "[bright_black]└──────────────────────────────────────────────────────[/]",
                result.returncode,
                command_preview,
                stderr,
                markup=True,
            )
            raise SeretoCalledProcessError("command execution failed")

        # Report success
        logger.info("Command finished in {:.2f} s", end_time - start_time)

        # Return the command output
        return result.stdout


class BaseRecipe(SeretoBaseModel):
    """Base recipe for rendering and converting files using `RenderTool`s.

    Attributes:
        name: name of the recipe
        tools: list of `RenderTool` names to run
    """

    name: str
    tools: Annotated[list[str], MinLen(1)]


class RenderRecipe(BaseRecipe):
    """Recipe for rendering files using `RenderTool`s.

    Attributes:
        name: name of the recipe
        tools: list of `RenderTool` names to run
        intermediate_format: supported `FileFormat`
    """

    intermediate_format: FileFormat = Field(strict=False, default=FileFormat.tex)


class ConvertRecipe(BaseRecipe):
    """Recipe for converting between file formats using `RenderTool`s.

    Attributes:
        name: name of the recipe
        tools: list of `RenderTool` names to run
        input_format: input file format
        output_format: output file format
    """

    input_format: FileFormat = Field(strict=False)
    output_format: FileFormat = Field(strict=False)


class Render(SeretoBaseModel):
    """Rendering settings.

    Attributes:
        report_recipes: list of `RenderRecipe`s for rendering reports
        finding_group_recipes: list of `RenderRecipe`s for rendering finding groups
        sow_recipes: list of `RenderRecipe`s for rendering SoWs
        target_recipes: list of `RenderRecipe`s for rendering targets
        convert_recipes: list of `ConvertRecipe`s for converting between file formats
        tools: list of `RenderTool`s used in recipes
    """

    report_recipes: Annotated[list[RenderRecipe], MinLen(1)]
    finding_group_recipes: Annotated[list[RenderRecipe], MinLen(1)]
    sow_recipes: Annotated[list[RenderRecipe], MinLen(1)]
    target_recipes: Annotated[list[RenderRecipe], MinLen(1)]
    convert_recipes: Annotated[list[ConvertRecipe], MinLen(1)]
    tools: Annotated[list[RenderTool], MinLen(1)]

    @model_validator(mode="after")
    def render_validator(self) -> Self:
        tool_names = [tool.name for tool in self.tools]
        if len(tool_names) != len(set(tool_names)):
            raise ValueError("tools with duplicate name detected")

        all_recipes = (
            self.report_recipes
            + self.finding_group_recipes
            + self.sow_recipes
            + self.target_recipes
            + self.convert_recipes
        )
        for recipe in all_recipes:
            if not all(tool in tool_names for tool in recipe.tools):
                raise ValueError(f"unknown tools in recipe {recipe.name!r}")
        return self

    @validate_call
    def get_report_recipe(self, name: str | None) -> RenderRecipe:
        """Get a report recipe by name.

        Args:
            name: The name of the recipe to get. If None, the first recipe is returned.
        """
        if name is None:
            return self.report_recipes[0]

        if len(res := [r for r in self.report_recipes if r.name == name]) != 1:
            raise SeretoValueError(f"no report recipe found with name {name!r}")

        return res[0]

    @validate_call
    def get_finding_group_recipe(self, name: str | None) -> RenderRecipe:
        """Get a finding group recipe by name.

        Args:
            name: The name of the recipe to get. If None, the first recipe is returned.
        """
        if name is None:
            return self.finding_group_recipes[0]

        if len(res := [r for r in self.finding_group_recipes if r.name == name]) != 1:
            raise SeretoValueError(f"no finding recipe found with name {name!r}")

        return res[0]

    @validate_call
    def get_sow_recipe(self, name: str | None) -> RenderRecipe:
        """Get a SoW recipe by name.

        Args:
            name: The name of the recipe to get. If None, the first recipe is returned.
        """
        if name is None:
            return self.sow_recipes[0]

        if len(res := [r for r in self.sow_recipes if r.name == name]) != 1:
            raise SeretoValueError(f"no SoW recipe found with name {name!r}")

        return res[0]

    @validate_call
    def get_target_recipe(self, name: str | None) -> RenderRecipe:
        """Get a target recipe by name.

        Args:
            name: The name of the recipe to get. If None, the first recipe is returned.
        """
        if name is None:
            return self.target_recipes[0]

        if len(res := [r for r in self.target_recipes if r.name == name]) != 1:
            raise SeretoValueError(f"no target recipe found with name {name!r}")

        return res[0]

    @validate_call
    def get_convert_recipe(
        self, name: str | None, input_format: FileFormat, output_format: FileFormat
    ) -> ConvertRecipe:
        """Get a convert recipe by name, input format, and output format.

        Args:
            name: The name of the recipe to get. If None, the first matching recipe is returned.
            input_format: The input file format.
            output_format: The output file format.
        """
        acceptable_recipes = [
            r for r in self.convert_recipes if r.input_format == input_format and r.output_format == output_format
        ]
        if len(acceptable_recipes) == 0:
            raise SeretoValueError(f"no convert recipe found for {input_format.value} -> {output_format.value}")

        if name is None:
            return acceptable_recipes[0]

        if len(res := [r for r in acceptable_recipes if r.name == name]) != 1:
            raise SeretoValueError(
                f"no convert recipe found for {input_format.value} -> {output_format.value} with name {name!r}"
            )

        return res[0]


DEFAULT_RENDER_CONFIG = Render(
    report_recipes=[
        RenderRecipe(name="default-report-typ", tools=["typst"], intermediate_format=FileFormat.typ),
        RenderRecipe(name="default-report-tex", tools=["latexmk"], intermediate_format=FileFormat.tex),
    ],
    finding_group_recipes=[
        RenderRecipe(name="default-finding-typ", tools=["typst-partial"], intermediate_format=FileFormat.typ),
        RenderRecipe(name="default-finding-tex", tools=["latexmk-finding"], intermediate_format=FileFormat.tex),
    ],
    sow_recipes=[
        RenderRecipe(name="default-sow-typ", tools=["typst"], intermediate_format=FileFormat.typ),
        RenderRecipe(name="default-sow-tex", tools=["latexmk"], intermediate_format=FileFormat.tex),
    ],
    target_recipes=[
        RenderRecipe(name="default-target-typ", tools=["typst-partial"], intermediate_format=FileFormat.typ),
        RenderRecipe(name="default-target-tex", tools=["latexmk-target"], intermediate_format=FileFormat.tex),
    ],
    convert_recipes=[
        ConvertRecipe(
            name="convert-md-to-typ", input_format=FileFormat.md, output_format=FileFormat.typ, tools=["pandoc-md-typ"]
        ),
        ConvertRecipe(
            name="convert-md-to-tex", input_format=FileFormat.md, output_format=FileFormat.tex, tools=["pandoc-md-tex"]
        ),
    ],
    tools=[
        RenderTool(
            name="pandoc-md-typ",
            command="pandoc",
            args=[
                "--from=markdown-implicit_figures+lists_without_preceding_blankline",
                "--to=typst",
                "--sandbox",
                "--filter=%TEMPLATES%/pandocfilters/acronyms.py",
                "--filter=%TEMPLATES%/pandocfilters/graphics.py",
            ],
        ),
        RenderTool(
            name="typst",
            command="typst",
            args=[
                "compile",
                "%DOC_EXT%",
                "--root",
                "%DIR%/..",
                "--font-path",
                "%TEMPLATES%/fonts",
            ],
        ),
        RenderTool(
            name="typst-partial",
            command="typst",
            args=[
                "compile",
                "%DOC_EXT%",
                "--root",
                "%DIR%/../..",
                "--font-path",
                "%TEMPLATES%/fonts",
            ],
        ),
        RenderTool(
            name="latexmk-finding",
            command="latexmk",
            args=[
                "-xelatex",
                "-interaction=batchmode",
                "-halt-on-error",
                "%DOC%",
            ],
        ),
        RenderTool(
            name="pandoc-md-tex",
            command="pandoc",
            args=[
                "--from=markdown-implicit_figures+lists_without_preceding_blankline",
                "--to=latex",
                "--sandbox",
                "--filter=%TEMPLATES%/pandocfilters/acronyms.py",
                "--filter=%TEMPLATES%/pandocfilters/graphics.py",
                "--filter=%TEMPLATES%/pandocfilters/verbatim.py",
            ],
        ),
        RenderTool(
            name="latexmk",
            command="latexmk",
            args=[
                "-xelatex",
                "-interaction=batchmode",
                "-halt-on-error",
                "%DOC%",
            ],
        ),
        RenderTool(
            name="latexmk-target",
            command="latexmk",
            args=[
                "-xelatex",
                "-interaction=batchmode",
                "-halt-on-error",
                "%DOC%",
            ],
        ),
    ],
)


DEFAULT_CATEGORIES = [
    "dast",
    "sast",
    "mobile",
    "scenario",
    "infrastructure",
    "rd",
    "portal",
    "cicd",
    "kubernetes",
    "generic",
]


class Plugins(SeretoBaseModel):
    """Plugins settings.

    Attributes:
        enabled: whether plugins are enabled
        directory: path to the directory containing plugins (`%TEMPLATES%` will be replaced with the templates path`)
    """

    enabled: bool = False
    directory: str = "%TEMPLATES%/plugins"


class Settings(SeretoBaseSettings):
    """Global settings:

    Attributes:
        projects_path: path to the directory containing all projects
        templates_path: path to the directory containing templates
        default_people: list of default people to use in new projects
        render: rendering settings
        categories: supported categories - list of strings (2-20 lower-alpha characters; also dash and underscore is
            possible in all positions except the first and last one)
        risk_due_dates: due dates for fixing the findings, for each risk level and target exposure, as a timedelta
        plugins: plugins settings

    Raises:
        SeretoPathError: If the file is not found or permission is denied.
        SeretoValueError: If the JSON file is invalid.
    """

    projects_path: DirectoryPath
    templates_path: DirectoryPath
    default_people: list[Person] = Field(default_factory=list)
    render: Render = Field(default=DEFAULT_RENDER_CONFIG)
    categories: TypeCategories = Field(default=DEFAULT_CATEGORIES)
    risk_due_dates: dict[TargetExposure, dict[Risk, timedelta]] = Field(
        default_factory=lambda: {
            TargetExposure.internal: {
                Risk.critical: timedelta(days=10),
                Risk.high: timedelta(days=30),
                Risk.medium: timedelta(days=60),
                Risk.low: timedelta(days=90),
            },
            TargetExposure.external: {
                Risk.critical: timedelta(days=5),
                Risk.high: timedelta(days=10),
                Risk.medium: timedelta(days=30),
                Risk.low: timedelta(days=90),
            },
        },
        strict=False,
    )
    plugins: Plugins = Field(default_factory=Plugins)

    @model_validator(mode="before")
    @classmethod
    def migrate_risk_due_dates(cls, data: Any) -> Any:
        """Migrate old risk_due_dates format (flat dict) to new format (nested by exposure)."""
        if isinstance(data, dict):
            risk_due_dates = data.get("risk_due_dates")

            if risk_due_dates is not None and isinstance(risk_due_dates, dict):
                # Check if this is the old format: keys are Risk values, not TargetExposure values
                keys = set(risk_due_dates.keys())
                risk_values = {r.value for r in Risk}
                exposure_values = {e.value for e in TargetExposure}

                # Old format: has risk keys but no exposure keys
                if keys.issubset(risk_values) and not keys.intersection(exposure_values):
                    # Migrate to new format: apply same due dates to both internal and external
                    # Use string keys, not enum keys, since we're in "before" mode
                    data["risk_due_dates"] = {
                        "internal": risk_due_dates.copy(),
                        "external": risk_due_dates.copy(),
                    }

        return data

    @field_validator("categories", mode="after")
    @classmethod
    def unique_categories(cls, categories: TypeCategories) -> TypeCategories:
        """Ensure that all category names are unique and preserves their original order."""

        if not categories:
            return []
        seen: set[str] = set()
        unique: TypeCategories = []
        for category in categories:
            if category is None or category in seen:
                continue
            seen.add(category)
            unique.append(category)
        return unique

    @staticmethod
    def get_path() -> Path:
        return Path(get_app_dir(app_name="sereto")) / "settings.json"

    @classmethod
    def load_from(cls, file: FilePath) -> Self:
        try:
            return cls.model_validate_json(file.read_bytes())
        except FileNotFoundError:
            raise SeretoPathError(f"file not found at '{file}'") from None
        except PermissionError:
            raise SeretoPathError(f"permission denied for '{file}'") from None
        except ValidationError as e:
            raise SeretoValueError(f"invalid settings\n\n{e}") from e
