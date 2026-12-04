import asyncio
import importlib
import importlib.metadata
import importlib.util
import shutil
import sys
from contextlib import suppress
from pathlib import Path

import click
from prompt_toolkit import prompt
from pydantic import FilePath, TypeAdapter, ValidationError, validate_call

from sereto.cli.commands import repl_cd_impl, sereto_ls, sereto_repl
from sereto.cli.config import (
    add_dates_config,
    add_people_config,
    add_target,
    delete_target,
    edit_config,
    show_config,
    show_dates_config,
    show_people_config,
    show_targets_config,
)
from sereto.cli.finding import add_finding, show_findings
from sereto.cli.settings import edit_settings
from sereto.cli.utils import AliasedGroup, Console, guard_ni_only_options
from sereto.crypto import decrypt_file
from sereto.enums import OutputFormat, Risk
from sereto.exceptions import SeretoException, SeretoPathError, SeretoValueError, handle_exceptions
from sereto.keyring import get_password, set_password
from sereto.logging import LogLevel, is_logging_configured, logger, setup_logging
from sereto.models.date import DateType
from sereto.models.person import PersonType
from sereto.models.settings import Settings
from sereto.models.version import ProjectVersion
from sereto.oxipng import run_oxipng
from sereto.pdf import (
    find_and_generate_pdf_finding_group,
    generate_all_pdf_finding_groups,
    generate_pdf_report,
    generate_pdf_sow,
    generate_pdf_target,
)
from sereto.project import Project, new_project
from sereto.retest import add_retest
from sereto.sereto_types import PASSWORD_MAX_LENGTH, PASSWORD_MIN_LENGTH, TypePassword, TypeProjectId
from sereto.source_archive import (
    create_source_archive,
    embed_attachment_to_pdf,
    extract_source_archive,
    retrieve_source_archive,
)
from sereto.tui.app import launch_tui, register_tui_plugin
from sereto.utils import copy_skel, replace_strings


@click.group(cls=AliasedGroup, context_settings={"help_option_names": ["-h", "--help"]}, invoke_without_command=True)
@click.version_option(version=importlib.metadata.version("sereto"))
@click.option(
    "--log-level",
    "log_level",
    type=click.Choice([level.value for level in LogLevel], case_sensitive=False),
    show_default=True,
    help="Set log verbosity for terminal output.",
)
@click.pass_context
def cli(ctx: click.Context, log_level: LogLevel | None) -> None:
    """Security Reporting Tool.

    This tool provides various commands for managing and generating security reports.
    Launches the interactive TUI when no subcommand is provided.
    """
    if log_level is not None or not is_logging_configured():
        setup_logging(log_level)

    ctx.obj = Project()

    # If no subcommand is invoked, launch the TUI
    if ctx.invoked_subcommand is None:
        asyncio.run(launch_tui())


def is_in_repl_shell() -> bool:
    """Return True when the command execution is inside the REPL session."""
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return False
    return ctx.meta.get("in_repl", False)


@cli.command()
@handle_exceptions
@click.argument("project_id")
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option("-n", "--name", "project_name", default=None, help="Name of the project.")
@click.pass_obj
@validate_call
def new(ctx: Project, project_id: TypeProjectId, non_interactive: bool, project_name: str | None) -> None:
    """Create a new project.

    \b
    Example:
        ```sh
        sereto new PT01234
        sereto new PT01234 -N --name 'Test Project'
        ```
    \f

    Args:
        ctx: Project's representation.
        project_id: The ID of the project to be created.
        non_interactive: If True, run non-interactively.
        project_name: The name of the project.
    """
    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={"project_name": "--name"},
    )

    if non_interactive:
        if not project_name:
            raise SeretoValueError("'--name' is required in non-interactive mode.")
    else:
        Console().print("[cyan]We will ask you a few questions to set up the new project.\n")
        project_name = prompt("Name of the project: ")

    new_project(
        projects_path=ctx.settings.projects_path,
        templates_path=ctx.settings.templates_path,
        risk_due_dates=ctx.settings.risk_due_dates,
        id=project_id,
        name=project_name,
        people=ctx.settings.default_people,
    )

    # Only change the working directory when this command runs from inside REPL.
    if is_in_repl_shell():
        repl_cd_impl(project_id=project_id)


@cli.command()
@handle_exceptions
@click.pass_obj
def ls(ctx: Project) -> None:
    """List all available projects."""
    sereto_ls(settings=ctx.settings)


@cli.command()
def repl() -> None:
    """Start an interactive shell (REPL) for SeReTo."""
    sereto_repl(cli=cli)


@cli.command()
@handle_exceptions
@click.option("-f", "--file", required=True, help="Path to the source.sereto file.", type=Path)
@click.pass_obj
@validate_call
def decrypt(ctx: Project, file: FilePath) -> None:
    """Extract the SeReTo project from the encrypted archive."""
    source_tgz = decrypt_file(file=file, keep_original=True)
    extract_source_archive(file=source_tgz, output_dir=ctx.settings.projects_path, keep_original=False)


@cli.command()
@handle_exceptions
@click.option("-f", "--file", required=True, help="Path to the PDF file.", type=Path)
@click.pass_obj
@validate_call
def unpack(ctx: Project, file: FilePath) -> None:
    """Unpack the SeReTo project from the report's PDF."""
    attachment: Path | None = None

    with suppress(SeretoValueError):
        attachment = retrieve_source_archive(pdf=file, name="source.sereto")

    if attachment is not None:
        source_tgz = decrypt_file(file=attachment, keep_original=False)
    else:
        source_tgz = retrieve_source_archive(pdf=file, name="source.tgz")

    extract_source_archive(file=source_tgz, output_dir=ctx.settings.projects_path, keep_original=False)


@cli.command()
@handle_exceptions
@click.option(
    "--generated",
    is_flag=True,
    default=False,
    help="Also delete generated layout files (layouts/generated).",
)
@click.pass_obj
def clean(ctx: Project, generated: bool) -> None:
    """Delete auxilary files created during the PDF build."""
    if (build_dir := ctx.path / ".build").is_dir():
        shutil.rmtree(build_dir)

    generated_dir = ctx.path / "layouts" / "generated"
    if generated and generated_dir.is_dir():
        shutil.rmtree(generated_dir)


@cli.command()
@handle_exceptions
@click.pass_obj
@validate_call
def oxipng(ctx: Project) -> None:
    """Lossless PNGs compression."""
    run_oxipng(project_path=ctx.path)


# -------------
# sereto config
# -------------


@cli.group(cls=AliasedGroup)
def config() -> None:
    """Project's configuration.

    This group of commands allows you to manage the configuration of a project.
    """


@config.command(name="edit")
@handle_exceptions
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option(
    "-e",
    "--extra",
    "extra_json",
    default=None,
    help='Extra config fields as a JSON string (e.g. \'{"name": "My Project"}\').',
)
@click.pass_obj
@validate_call
def config_edit(
    ctx: Project,
    non_interactive: bool,
    extra_json: str | None,
) -> None:
    """Launch editor with project's configuration file.\f

    Args:
        ctx: Project's representation.
        non_interactive: If True, run non-interactively.
        extra_json: A JSON string with config fields to update.
    """

    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={"extra_json": "--extra"},
    )

    edit_config(
        project=ctx,
        non_interactive=non_interactive,
        extra_json=extra_json,
    )


@config.command(name="show")
@handle_exceptions
@click.option("-v", "--version", help="Show config at specific version, e.g. 'v1.0'.")
@click.option(
    "-a",
    "--all",
    is_flag=True,
    show_default=True,
    default=False,
    help="Show all versions.",
)
@click.option(
    "-o",
    "--output-format",
    type=click.Choice([of for of in OutputFormat]),
    default=OutputFormat.table,
    help="Output format.",
)
@click.pass_obj
@validate_call
def config_show(ctx: Project, version: ProjectVersion | None, all: bool, output_format: OutputFormat) -> None:
    """Show the projects's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to show. If None, the last version is used.
        all: Flag to show all versions of the configuration.
        output_format: The output format for displaying the configuration.
    """
    show_config(config=ctx.config, output_format=output_format, all=all, version=version)


# -------------------
# sereto config dates
# -------------------


@config.group(cls=AliasedGroup, name="dates")
def config_dates() -> None:
    """Configuration of dates.

    This group of commands allows you to manage the dates configuration of a project.
    """


@config_dates.command(name="add")
@handle_exceptions
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option(
    "-t",
    "--type",
    "date_type",
    type=click.Choice([dt.value for dt in DateType], case_sensitive=False),
    help="Type of the date event.",
)
@click.option("-d", "--date", "start_date", default=None, help="Date in DD-Mmm-YYYY format (e.g. '01-Jan-2025').")
@click.option("-e", "--end", "end_date", default=None, help="End date for ranges in DD-Mmm-YYYY format.")
@click.pass_obj
@validate_call
def config_dates_add(
    ctx: Project,
    version: ProjectVersion | None,
    non_interactive: bool,
    date_type: str | None,
    start_date: str | None,
    end_date: str | None,
) -> None:
    """Add date to the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to add the date to. If None, the last version is used.
        non_interactive: If True, run non-interactively.
        date_type: The type of the date event.
        start_date: The date string in DD-Mmm-YYYY format.
        end_date: The end date string for ranges in DD-Mmm-YYYY format.
    """

    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={"version": "--version", "date_type": "--type", "start_date": "--date", "end_date": "--end"},
    )

    if not non_interactive:
        asyncio.run(launch_tui(entry_point="dates", project=ctx, exit_after_action=True))
        return

    add_dates_config(
        config=ctx.config,
        version=version,
        date_type=DateType(date_type) if date_type else None,
        start_date=start_date,
        end_date=end_date,
    )


@config_dates.command(name="delete")
@handle_exceptions
@click.option("-i", "--index", required=True, type=int, help="Date index to be deleted.")
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def config_dates_delete(ctx: Project, index: int, version: ProjectVersion | None) -> None:
    """Delete date from the project's configuration.\f

    Args:
        ctx: Project's representation.
        index: The index of the date to be deleted. You can obtain the index by running `sereto config dates show`.
        version: The specific version of the configuration to delete the date from. If None, the last version is used.
    """
    if version is None:
        version = ctx.config.last_version

    # Delete the date from the configuration
    ctx.config.at_version(version).delete_date(index=index)

    # Write the configuration
    ctx.config.save()


@config_dates.command(name="show")
@handle_exceptions
@click.option("-v", "--version", help="Show dates from specific version, e.g. 'v1.0'.")
@click.option(
    "-a",
    "--all",
    is_flag=True,
    show_default=True,
    default=False,
    help="Show dates from all versions.",
)
@click.option(
    "-o",
    "--output-format",
    type=click.Choice([of for of in OutputFormat]),
    default=OutputFormat.table,
    help="Output format.",
)
@click.pass_obj
@validate_call
def config_dates_show(ctx: Project, version: ProjectVersion | None, all: bool, output_format: OutputFormat) -> None:
    """Show dates from the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to show dates from. If None, the last version is used.
        all: Flag to show dates from all versions of the configuration.
        output_format: The output format for displaying the dates.
    """
    show_dates_config(config=ctx.config, output_format=output_format, all=all, version=version)


# --------------------
# sereto config people
# --------------------


@config.group(cls=AliasedGroup, name="people")
def config_people() -> None:
    """Configuration of people.

    This group of commands allows you to manage the people configuration of a project.
    """
    pass


@config_people.command(name="add")
@handle_exceptions
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option(
    "-t",
    "--type",
    "person_type",
    type=click.Choice([pt.value for pt in PersonType], case_sensitive=False),
    help="Type of the person.",
)
@click.option("-n", "--name", "person_name", default=None, help="Full name of the person.")
@click.option("-b", "--business-unit", default=None, help="Business unit.")
@click.option("-e", "--email", default=None, help="Email address.")
@click.option("-r", "--role", default=None, help="Role within the organization.")
@click.pass_obj
@validate_call
def config_people_add(
    ctx: Project,
    version: ProjectVersion | None,
    non_interactive: bool,
    person_type: str | None,
    person_name: str | None,
    business_unit: str | None,
    email: str | None,
    role: str | None,
) -> None:
    """Add person to the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to add the person to. If None, the last version is used.
        non_interactive: If True, run non-interactively.
        person_type: The type of the person.
        person_name: The name of the person.
        business_unit: The business unit of the person.
        email: The email address of the person.
        role: The role of the person.
    """

    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={
            "version": "--version",
            "person_type": "--type",
            "person_name": "--name",
            "business_unit": "--business-unit",
            "email": "--email",
            "role": "--role",
        },
    )

    if not non_interactive:
        # Interactive mode, launch the TUI for adding a person
        asyncio.run(launch_tui(entry_point="people", project=ctx, exit_after_action=True))
        return

    # Non-interactive mode, build the person from the provided options
    add_people_config(
        config=ctx.config,
        version=version,
        person_type=PersonType(person_type) if person_type else None,
        person_name=person_name,
        business_unit=business_unit,
        email=email,
        role=role,
    )


@config_people.command(name="delete")
@handle_exceptions
@click.option("-i", "--index", required=True, type=int, help="Person index to be deleted.")
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def config_people_delete(ctx: Project, index: int, version: ProjectVersion | None) -> None:
    """Delete person from the project's configuration.\f

    Args:
        ctx: Project's representation.
        index: The index of the person to be deleted. You can obtain the index by running `sereto config people show`.
        version: The specific version of the configuration to delete the person from. If None, the last version is
            used.
    """
    if version is None:
        version = ctx.config.last_version

    # Delete the date from the configuration
    ctx.config.at_version(version).delete_person(index=index)

    # Write the configuration
    ctx.config.save()


@config_people.command(name="show")
@handle_exceptions
@click.option("-v", "--version", help="Show people at specific version, e.g. 'v1.0'.")
@click.option(
    "-a",
    "--all",
    is_flag=True,
    show_default=True,
    default=False,
    help="Show people from all versions.",
)
@click.option(
    "-o",
    "--output-format",
    type=click.Choice([of for of in OutputFormat]),
    default=OutputFormat.table,
    help="Output format.",
)
@click.pass_obj
@validate_call
def config_people_show(ctx: Project, version: ProjectVersion | None, all: bool, output_format: OutputFormat) -> None:
    """Show people from the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to show people from. If None, the last version is used.
        all: Flag to show people from all versions of the configuration.
        output_format: The output format for displaying the people.
    """
    show_people_config(config=ctx.config, output_format=output_format, all=all, version=version)


# ---------------------
# sereto config targets
# ---------------------


@config.group(cls=AliasedGroup, name="targets")
def config_targets() -> None:
    """Configuration of targets.

    This group of commands allows you to manage the targets configuration of a project.
    """


@config_targets.command(name="add")
@handle_exceptions
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option("-c", "--category", default=None, help="Category of the target (e.g. 'dast', 'sast', 'mobile').")
@click.option("-n", "--name", "target_name", default=None, help="Name of the target.")
@click.option(
    "-e",
    "--extra",
    "extra_json",
    default=None,
    help='Extra target fields as a JSON string (e.g. \'{"environment": "production"}\').',
)
@click.pass_obj
@validate_call
def config_targets_add(
    ctx: Project,
    version: ProjectVersion | None,
    non_interactive: bool,
    category: str | None,
    target_name: str | None,
    extra_json: str | None,
) -> None:
    """Add targets to the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to add the targets to. If None, the last version is used.
        non_interactive: If True, run non-interactively.
        category: Category of the target.
        target_name: Name of the target.
        extra_json: Extra target fields as a JSON string.
    """

    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={"version": "--version", "category": "--category", "target_name": "--name", "extra_json": "--extra"},
    )

    if not non_interactive:
        # Interactive mode, launch the TUI for adding a target
        asyncio.run(launch_tui(entry_point="targets", project=ctx, exit_after_action=True))
        return

    # Non-interactive mode, add the target using the provided options
    add_target(
        project_path=ctx.path,
        templates=ctx.settings.templates_path,
        config=ctx.config,
        categories=ctx.settings.categories,
        version=version,
        category=category,
        target_name=target_name,
        extra_json=extra_json,
    )


@config_targets.command(name="delete")
@handle_exceptions
@click.option("-i", "--index", required=True, type=int, help="Target index to be deleted.")
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def config_targets_delete(ctx: Project, index: int, version: ProjectVersion | None) -> None:
    """Delete target from the project's configuration.\f

    Args:
        ctx: Project's representation.
        index: The index of the target to be deleted. You can obtain the index by running `sereto config targets show`.
        version: The specific version of the configuration to delete the target from. If None, the last version is
            used.
    """
    delete_target(config=ctx.config, index=index, version=version, interactive=True)


@config_targets.command(name="show")
@handle_exceptions
@click.option("-v", "--version", help="Show targets at specific version, e.g. 'v1.0'.")
@click.option(
    "-a",
    "--all",
    is_flag=True,
    show_default=True,
    default=False,
    help="Show targets from all versions.",
)
@click.option(
    "-o",
    "--output-format",
    type=click.Choice([of for of in OutputFormat]),
    default=OutputFormat.table,
    help="Output format.",
)
@click.pass_obj
@validate_call
def config_targets_show(ctx: Project, version: ProjectVersion | None, all: bool, output_format: OutputFormat) -> None:
    """Show targets from the project's configuration.\f

    Args:
        ctx: Project's representation.
        version: The specific version of the configuration to show targets from. If None, the last version is used.
        all: Flag to show targets from all versions of the configuration.
        output_format: The output format for displaying the targets.
    """
    show_targets_config(config=ctx.config, output_format=output_format, all=all, version=version)


# ---------------
# sereto findings
# ---------------


@cli.group(cls=AliasedGroup)
def findings() -> None:
    """Operations with findings.

    This group of commands allows you to manage the findings of a project.
    """


@findings.command(name="add")
@handle_exceptions
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option(
    "-T",
    "--template",
    "template_path",
    default=None,
    help="Path to the finding template.",
)
@click.option("-n", "--name", "finding_name", default=None, help="Name for the sub-finding.")
@click.option(
    "-r",
    "--risk",
    type=click.Choice([r.value for r in Risk], case_sensitive=False),
    default=None,
    help="Risk level of the finding.",
)
@click.option("-t", "--target", "target_selector", default=None, help="Target selector (index or uname).")
@click.option("-g", "--group", "group_uname", default=None, help="Uname of an existing finding group to append to.")
@click.option("--group-name", default=None, help="Name for the new finding group (defaults to template name).")
@click.option(
    "--var",
    "variables",
    multiple=True,
    metavar="KEY=VALUE",
    help="Template variable as KEY=VALUE (repeatable; value parsed as JSON if possible).",
)
@click.option("--overwrite", is_flag=True, default=False, help="Overwrite existing sub-finding.")
@click.pass_obj
@validate_call
def finding_add(
    ctx: Project,
    non_interactive: bool,
    template_path: str | None,
    finding_name: str | None,
    risk: str | None,
    target_selector: str | None,
    group_uname: str | None,
    group_name: str | None,
    variables: tuple[str, ...],
    overwrite: bool,
) -> None:
    """Launch TUI app for searching and adding findings from templates.

    With -N/--non-interactive, runs without the TUI; --template is required.
    \f

    Args:
        ctx: Project's representation.
        non_interactive: If True, run non-interactively.
        template_path: Path to the finding template file.
        finding_name: Name for the sub-finding.
        risk: Risk level override.
        target_selector: Target selector (index or uname).
        group_uname: Uname of existing finding group to append to.
        group_name: Name for the new finding group.
        variables: Template variables as KEY=VALUE strings.
        overwrite: If True, overwrite existing sub-finding.
    """
    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={
            "template_path": "--template",
            "finding_name": "--name",
            "risk": "--risk",
            "target_selector": "--target",
            "group_uname": "--group",
            "group_name": "--group-name",
            "variables": "--var",
            "overwrite": "--overwrite",
        },
    )

    if not non_interactive:
        asyncio.run(launch_tui(entry_point="findings_add", project=ctx, exit_after_action=True))
        return

    if not template_path:
        raise SeretoValueError("'--template' is required in non-interactive mode.")

    add_finding(
        project=ctx,
        template_path=Path(template_path),
        finding_name=finding_name,
        risk=Risk(risk) if risk else None,
        target_selector=target_selector,
        group_uname=group_uname,
        group_name=group_name,
        variables=variables,
        overwrite=overwrite,
    )


@findings.command(name="show")
@handle_exceptions
# @click.option("--target", "-t", type=str, help="Specify target (required for more than one).")
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def finding_show(ctx: Project, version: ProjectVersion | None) -> None:
    """Show findings.\f

    Args:
        ctx: Project's representation.
        version: The version of the findings to show. If None, the last version is used.
    """
    if version is None:
        version = ctx.config.last_version
    show_findings(version_config=ctx.config.at_version(version))


# -----------
# sereto open
# -----------


@cli.group(cls=AliasedGroup)
def open() -> None:
    """Open report, Statement of Work (SoW), or the project's folder."""


@open.command(name="folder")
@handle_exceptions
@click.pass_obj
def open_folder(ctx: Project) -> None:
    """Open the folder containing the current project.\f

    Args:
        ctx: Project's representation.
    """
    click.launch(str(ctx.path))


@open.command(name="report")
@handle_exceptions
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def open_report(ctx: Project, version: ProjectVersion | None) -> None:
    """Open the report document in the default PDF viewer.\f

    Args:
        ctx: Project's representation.
        version: The version of the report that is opened. If None, the last version is used.
    """
    version_config = ctx.config.at_version(version) if version else ctx.config.last_config

    if not (report_path := ctx.path / "pdf" / version_config.report_name).is_file():
        raise SeretoPathError(f"File not found '{report_path}'")

    click.launch(str(report_path))


@open.command(name="sow")
@handle_exceptions
@click.option("-v", "--version", help="Use specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def open_sow(ctx: Project, version: ProjectVersion | None) -> None:
    """Open the Statement of Work (SoW) document in the default PDF viewer.\f

    Args:
        ctx: Project's representation.
        version: The version of the SoW that is opened. If None, the last version is used.
    """
    version_config = ctx.config.at_version(version) if version else ctx.config.last_config

    if not (sow_path := ctx.path / "pdf" / version_config.sow_name).is_file():
        raise SeretoPathError(f"File not found '{sow_path}'")

    click.launch(str(sow_path))


# ----------
# sereto pdf
# ----------


@cli.group(cls=AliasedGroup)
def pdf() -> None:
    """Render PDF documents.

    This group of commands allows you to render a PDF report or Statement of Work.
    """


@pdf.command(name="finding-group")
@handle_exceptions
@click.option("-ts", "--target-selector", help="Target selector.")
@click.option("-fs", "--finding-group-selector", help="Finding group selector.")
@click.option("-c", "--converter", help="Convert finding recipe")
@click.option("-r", "--renderer", help="Build TeX finding recipe")
@click.option("-t", "--template", default="finding_group", help="Template for the finding group.")
@click.option("-v", "--version", help="Use config at specific version, e.g. 'v1.0'.")
@click.option(
    "-a",
    "--all",
    is_flag=True,
    default=False,
    help="Render all finding groups (mutually exclusive with --target-selector / --finding-group-selector).",
)
@click.pass_obj
@validate_call
def cli_pdf_finding_group(
    ctx: Project,
    target_selector: int | str | None,
    finding_group_selector: int | str | None,
    converter: str | None,
    renderer: str | None,
    template: str,
    version: ProjectVersion | None,
    all: bool,
) -> None:
    """Generate a finding group PDF.\f

    Args:
        ctx: Project's representation.
        target_selector: The target for which the finding group is being generated.
        finding_group_selector: The finding group to be generated.
        converter: The recipe for converting the findings.
        renderer: The recipe for building TeX.
        template: The template for the finding group.
        version: The version of the configuration to use. If None, the last version is used.
        all: Flag to render all finding groups (exclusive with selectors).
    """
    # Exclusivity checks
    if all and (target_selector is not None or finding_group_selector is not None):
        raise SeretoValueError("--all cannot be used together with --target-selector or --finding-group-selector")

    if all:
        generate_all_pdf_finding_groups(
            project=ctx, template=template, converter=converter, renderer=renderer, version=version
        )
    else:
        find_and_generate_pdf_finding_group(
            project=ctx,
            template=template,
            target_selector=target_selector,
            finding_group_selector=finding_group_selector,
            converter=converter,
            renderer=renderer,
            version=version,
        )


@pdf.command(name="target")
@handle_exceptions
@click.option("-ts", "--target-selector", help="Target selector.")
@click.option("-c", "--convert-recipe", help="Convert finding recipe")
@click.option("-r", "--target-recipe", help="Build TeX target recipe")
@click.option("-t", "--template", default="target", help="Template for the target.")
@click.option("-v", "--version", help="Use config at specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def cli_pdf_target(
    ctx: Project,
    target_selector: int | str | None,
    target_recipe: str | None,
    convert_recipe: str | None,
    template: str,
    version: ProjectVersion | None,
) -> None:
    """Generate a target PDF.\f

    Args:
        ctx: Project's representation.
        target_selector: The target for which the PDF is being generated.
        target_recipe: The recipe for building the TeX target.
        convert_recipe: The recipe for converting the findings.
        template: The template for the target.
        version: The version of the configuration to use. If None, the last version is used.
    """
    generate_pdf_target(
        project=ctx,
        template=template,
        target_selector=target_selector,
        target_recipe=target_recipe,
        convert_recipe=convert_recipe,
        version=version,
    )


@pdf.command(name="report")
@handle_exceptions
@click.option("-c", "--convert-recipe", help="Convert finding recipe.")
@click.option("-r", "--report-recipe", help="Build TeX report recipe.")
@click.option("-t", "--template", default="report", help="Template for the report.")
@click.option("-v", "--version", help="Use config at specific version, e.g. 'v1.0'.")
# @click.option("-l", "--layout", help="Alternative layout for the report.")
@click.pass_obj
@validate_call
def cli_pdf_report(
    ctx: Project,
    convert_recipe: str | None,
    report_recipe: str | None,
    template: str,
    version: ProjectVersion | None,
) -> None:
    """Generate a report PDF.\f

    Args:
        ctx: Project's representation.
        convert_recipe: The recipe for converting the findings.
        report_recipe: The recipe for building the TeX report.
        template: The template for the report.
        version: The version of the configuration to use. If None, the last version is used.
    """
    # Create report PDF
    report_pdf = generate_pdf_report(
        project=ctx, template=template, report_recipe=report_recipe, convert_recipe=convert_recipe, version=version
    )

    # Create and attach source archive
    archive = create_source_archive(project_path=ctx.path, config=ctx.config)
    embed_attachment_to_pdf(attachment=archive, pdf=report_pdf, name=f"source{archive.suffix}", keep_original=False)


@pdf.command(name="sow")
@handle_exceptions
@click.option("-r", "--sow-recipe", help="Build TeX recipe")
@click.option("-v", "--version", help="Use config at specific version, e.g. 'v1.0'.")
@click.pass_obj
@validate_call
def cli_pdf_sow(ctx: Project, sow_recipe: str | None, version: ProjectVersion | None) -> None:
    """Generate a Statement of Work (SoW) PDF.\f

    Args:
        ctx: Project's representation.
        sow_recipe: The recipe for building the TeX SoW.
        version: The version of the configuration to use. If None, the last version is used.
    """
    generate_pdf_sow(project=ctx, sow_recipe=sow_recipe, version=version)


# -------------
# sereto retest
# -------------


@cli.command(name="retest")
@handle_exceptions
@click.pass_obj
def retest(ctx: Project) -> None:
    """Add retest to the project.\f

    Args:
        ctx: Project's representation.
    """
    add_retest(project=ctx)


# ---------------
# sereto settings
# ---------------


@cli.group(cls=AliasedGroup)
def settings() -> None:
    """Manage global settings.

    This group of commands allows you to display and edit the global settings.
    """


@settings.command(name="edit")
@handle_exceptions
@click.option("-N", "--non-interactive", "non_interactive", is_flag=True, default=False, help="Run non-interactively.")
@click.option(
    "-e",
    "--extra",
    "extra_json",
    default=None,
    help='Extra settings fields as a JSON string (e.g. \'{"projects_path": "/srv/projects"}\').',
)
@validate_call
def settings_edit(non_interactive: bool, extra_json: str | None) -> None:
    """Edit settings with the configured editor.

    This command opens the global settings configuration file in the default editor.
    If the configuration file does not exist, it will be created first with the default values.

    With -N/--non-interactive, the settings are updated from the JSON string provided via --extra.
    \f

    Args:
        non_interactive: If True, run non-interactively.
        extra_json: A JSON string with settings fields to update.
    """

    guard_ni_only_options(
        click_ctx=click.get_current_context(),
        non_interactive=non_interactive,
        ni_only={"extra_json": "--extra"},
    )

    edit_settings(non_interactive=non_interactive, extra_json=extra_json)


_PASSWORD_ADAPTER: TypeAdapter[TypePassword] = TypeAdapter(TypePassword)


class PasswordParamType(click.ParamType[str, object]):
    """Click parameter type accepting only passwords that satisfy `TypePassword`.

    Validating on input prevents storing a password which would later be rejected when encrypting the source archive.
    When used with a prompt, Click asks again on invalid input.
    """

    name = "password"

    def convert(self, value: object, param: click.Parameter | None, ctx: click.Context | None) -> str:
        if not isinstance(value, str):
            self.fail("password must be a string", param, ctx)
        try:
            _PASSWORD_ADAPTER.validate_python(value)
        except ValidationError:
            self.fail(
                f"password must be between {PASSWORD_MIN_LENGTH} and {PASSWORD_MAX_LENGTH} characters long",
                param,
                ctx,
            )
        return value


@settings.group(cls=AliasedGroup)
def password() -> None:
    """Manage password for the encryption of attached archives."""


@password.command(name="get")
@handle_exceptions
def settings_password_get() -> None:
    """Get the password for the encryption of attached archives.

    This will print the password from the system's keyring.
    """
    click.echo(get_password("sereto", "encrypt_attached_archive"))


@password.command(name="set")
@handle_exceptions
@validate_call
@click.option("--password", type=PasswordParamType(), prompt=True, hide_input=True, confirmation_prompt=True)
def settings_password_set(password: str) -> None:
    """Set the password for the encryption of attached archives.

    This will store the password in the system's keyring. The password must be between 8 and 100 characters long.
    \f

    Args:
        password: The password to be stored.
    """
    set_password("sereto", "encrypt_attached_archive", password)


@settings.command(name="show")
@handle_exceptions
@click.pass_obj
def settings_show(ctx: Project) -> None:
    """Display the current settings.

    This function prints the current settings of the tool, including both the set values and the default values for any
    unset settings.
    \f

    Args:
        ctx: The settings object containing the tool's global configuration.
    """
    Console().print_json(ctx.settings.model_dump_json())


# ----------------
# sereto templates
# ----------------


@cli.group(cls=AliasedGroup)
def templates() -> None:
    """Operations with templates.

    This group of commands allows you to copy project's skeleton from templates.
    """


@templates.group(cls=AliasedGroup)
def skel() -> None:
    """Project template skeleton files."""


@skel.command(name="copy")
@handle_exceptions
@click.pass_obj
def templates_skel_copy(ctx: Project) -> None:
    """Update the project's templates from the skeleton directory.

    This function copies all files from the templates skeleton directory to the project's directory, overwriting any
    existing files.
    \f

    Args:
        ctx: Project's representation.
    """
    copy_skel(templates=ctx.settings.templates_path, dst=ctx.path, overwrite=True)


@templates.group(cls=AliasedGroup)
def target_skel() -> None:
    """Target template skeleton files."""


@target_skel.command(name="copy")
@handle_exceptions
@click.option("--target", "-t", type=str, help="Specify target (required for more than one).")
@click.pass_obj
@validate_call
def templates_target_skel_copy(ctx: Project, target: str | None) -> None:
    """Update the target's templates from the skeleton directory.

    This function copies all files from the templates skeleton directory to the target's directory, overwriting any
    existing files.
    \f

    Args:
        ctx: Project's representation.
        target: Selector of a target for which the templates are being copied.
    """
    selected_target = ctx.config.last_config.select_target(categories=ctx.settings.categories, selector=target)

    copy_skel(
        templates=ctx.settings.templates_path / "categories" / selected_target.data.category,
        dst=selected_target.path,
        overwrite=True,
    )


# -----------
# sereto tui
# -----------


@cli.command()
@handle_exceptions
@click.pass_obj
@validate_call
def tui(ctx: Project) -> None:
    """Launch the unified SeReTo TUI."""
    asyncio.run(launch_tui(project=ctx))


# -----------
# entry point
# -----------


def _load_plugins_from_directory(plugins_dir: Path, command_group: click.Group) -> None:
    """Load filesystem plugins from a package directory into a Click command group."""
    if not plugins_dir.is_dir():
        raise SeretoPathError(f"Plugins directory not found: '{plugins_dir}'")

    # Ensure plugins directory is in a package-importable location
    plugins_parent = plugins_dir.parent
    if not plugins_parent.is_dir():
        raise SeretoPathError(f"Plugins parent directory not found: '{plugins_parent}'")
    if not (plugins_dir / "__init__.py").exists():
        raise SeretoPathError(f"Plugins directory '{plugins_dir}' is not a package (missing __init__.py)")
    if str(plugins_parent) not in sys.path:
        sys.path.insert(0, str(plugins_parent))
    # Compatibility for older SeReTo plugins; add plugins directory at the end of sys.path
    if str(plugins_dir) not in sys.path:
        sys.path.append(str(plugins_dir))

    # Load plugins from the directory in a deterministic order.
    for file in sorted(plugins_dir.iterdir(), key=lambda path: path.name):
        # Skip dunder files like __init__.py
        if file.name.startswith("__"):
            continue

        if file.is_dir() and (file / "__init__.py").exists():
            # It's a package
            module_name = f"plugins.{file.name}"
            module_path = file / "__init__.py"
            submodule_search_locations = [str(file)]
        elif file.suffix == ".py":
            module_name = f"plugins.{file.name[:-3]}"
            module_path = file
            submodule_search_locations = None
        else:
            continue

        # Register commands
        try:
            # Create a module specification
            spec = importlib.util.spec_from_file_location(
                module_name, module_path, submodule_search_locations=submodule_search_locations
            )
            if spec is None or spec.loader is None:
                logger.error("Failed to load plugin: {}", file.name)
                continue

            # Create a new module based on the specification
            module = importlib.util.module_from_spec(spec)

            # Execute the module to initialize it
            spec.loader.exec_module(module)
        except ModuleNotFoundError as e:
            logger.error("Module '{}' referenced in plugin '{}' not found.", e.name, file.name)
            continue
        except Exception as e:
            logger.error("Failed to load plugin '{}': {}: {}", file.name, type(e).__name__, e)
            continue

        register_commands = getattr(module, "register_commands", None)
        if register_commands is None:
            continue
        if not callable(register_commands):
            logger.error("Plugin '{}': register_commands must be callable.", file.name)
            continue

        try:
            register_commands(command_group)
        except Exception as e:
            logger.error("Failed to register plugin '{}': {}: {}", file.name, type(e).__name__, e)
            continue

        # Run the plugin's register_tui_actions function (optional TUI integration)
        register_tui_actions = getattr(module, "register_tui_actions", None)
        if register_tui_actions is not None:
            if not callable(register_tui_actions):
                logger.error("Plugin '{}': register_tui_actions must be callable.", file.name)
                continue

            try:
                register_tui_actions(register_tui_plugin)
            except Exception as e:
                logger.error("Failed to register plugin TUI actions '{}': {}: {}", file.name, type(e).__name__, e)
                continue

        logger.debug("Plugin registered: '{}'", file.name)


def load_plugins() -> None:
    """Load configured filesystem plugins into the Sereto CLI."""
    settings_path = Settings.get_path()
    if not settings_path.is_file():
        return
    settings = Settings.load_from(settings_path)

    if not settings.plugins.enabled:
        return

    plugins_dir = Path(
        replace_strings(text=settings.plugins.directory, replacements={"%TEMPLATES%": str(settings.templates_path)})
    )
    _load_plugins_from_directory(plugins_dir=plugins_dir, command_group=cli)


def entry_point() -> None:
    setup_logging()

    with suppress(SeretoException):
        load_plugins()

    cli()
