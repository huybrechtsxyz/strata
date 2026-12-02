#!/usr/bin/env python3
"""`strata audit status`/`strata audit changes` — read back audit records
from the solution's configured durable `git` sink (docs/design/
audit-commands.md).

Phases 4 and 7 of that doc's Implementation Plan — the command layer over
`controllers/audit_read.py`'s `audit_status()`/`audit_changes()`.

No `try`/`except` around either controller call on purpose: every error
either can raise (`UsageError` for no/multiple readable sinks or a
malformed `--since`/`--until`, `AuditReadError` for a sink that can't be
synced) is a `StrataError` subclass, and `command_run()`'s own context
manager (`commands/run.py`) already catches every `StrataError` and maps
it to the right exit code.
"""

from pathlib import Path
from typing import Any

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.commands.solution_open import open_valid
from strata.controllers.audit_read import (
    DeploymentChangeRecord,
    DeploymentStatusRecord,
    audit_changes,
    audit_status,
)


@click.group("audit")
def audit_command() -> None:
    """Read back audit trail records from a configured durable sink."""


@audit_command.command("status")
@click.argument("deployment", required=False)
@click.option(
    "--path",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where to start looking for the solution. Defaults to the current directory.",
)
@output_option
@quiet_option
@verbose_option
def status_command(deployment: str | None, path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """Show the latest audit record per deployment (or just DEPLOYMENT).

    Reads from the solution's configured 'git' audit sink
    (spec.audit.sinks[].git) — never local files, since most real
    deployments run in ephemeral CI (docs/design/audit-commands.md). Fails
    fast, before any network access, if no readable sink is configured, or
    if more than one is (only one is supported so far).

    DEPLOYMENT with no records yet is not an error — the sink is reachable,
    there is just nothing recorded for it.

    DEPLOYMENT also picks the credentials: when the sink's remote names an
    integration, its token or SSH key is resolved from DEPLOYMENT's
    environments, as a deploy does for the push. Without DEPLOYMENT the
    sink is read with your own git credentials.

    The latest record is shown whatever its outcome. To see whether each
    deployment runs the pins it is pinned to, use 'strata deploy status'.

    \b
    Exit codes:
      0  the sink was read successfully, even if DEPLOYMENT has no records yet
      2  bad arguments, not inside a solution, or no/multiple readable audit sinks configured
      3  the solution itself is invalid
      1  system failure — the sink's remote could not be reached
    """
    with command_run("audit status", output=output, quiet=quiet, verbose=verbose) as run:
        # Not scoped to DEPLOYMENT: it names audit records, which outlive a deployment's document.
        context = open_valid(run, path, None)
        solution = context.controller.solution

        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, deployment=deployment)

        records, diagnostics = audit_status(context, deployment)

        if output == "console":
            _print_status_table(records)

        run.report(diagnostics, root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"deployments": [_to_json(record) for record in records]}
        run.ok = True


def _print_status_table(records: list[DeploymentStatusRecord]) -> None:
    """Render one line per deployment: name, action, status, version, deployed_by,
    completed_at, and whether a change_reference is present.

    Mirrors `values_command.py`'s `_print_declared_list()` convention
    (dynamic per-column width via `ljust()`, a `(no ...)` placeholder for an
    empty result) rather than inventing a second table layout.
    """
    if not records:
        click.echo("  (no audit records found)")
        return

    headers = ("DEPLOYMENT", "ACTION", "STATUS", "VERSION", "DEPLOYED BY", "COMPLETED AT")
    deployment_w = max(len(headers[0]), max(len(r.deployment) for r in records))
    action_w = max(len(headers[1]), max(len(r.action) for r in records))
    status_w = max(len(headers[2]), max(len(_status_cell(r)) for r in records))
    version_w = max(len(headers[3]), max(len(r.version) for r in records))
    deployed_by_w = max(len(headers[4]), max(len(r.deployed_by) for r in records))
    completed_at_w = max(len(headers[5]), max(len(r.completed_at) for r in records))

    click.echo(
        f"  {headers[0].ljust(deployment_w)}  {headers[1].ljust(action_w)}  {headers[2].ljust(status_w)}  "
        f"{headers[3].ljust(version_w)}  {headers[4].ljust(deployed_by_w)}  {headers[5].ljust(completed_at_w)}  "
        "CHANGE REF"
    )
    for record in records:
        change_ref = (
            f"{record.change_reference.system}:{record.change_reference.id}" if record.change_reference else "-"
        )
        click.echo(
            f"  {record.deployment.ljust(deployment_w)}  {record.action.ljust(action_w)}  "
            f"{_status_cell(record).ljust(status_w)}  {record.version.ljust(version_w)}  "
            f"{record.deployed_by.ljust(deployed_by_w)}  {record.completed_at.ljust(completed_at_w)}  {change_ref}"
        )


def _to_json(record: DeploymentStatusRecord) -> dict[str, Any]:
    """`DeploymentStatusRecord` -> a plain, JSON-serialisable mapping.

    Not `dataclasses.asdict()` (`graph_command.py`'s convention for its own,
    all-`str`-field `GraphEdge`): `change_reference` is a pydantic model,
    not a nested dataclass, so `asdict()` would leave it as a live object
    `json.dumps()` cannot serialise rather than recursing into it.
    """
    return {
        "deployment": record.deployment,
        "action": record.action,
        "status": record.status,
        "version": record.version,
        "deployed_by": record.deployed_by,
        "completed_at": record.completed_at,
        "commit_sha": record.commit_sha,
        "failed_step": record.failed_step,
        "change_reference": record.change_reference.model_dump(exclude_none=True) if record.change_reference else None,
    }


def _status_cell(record: DeploymentStatusRecord | DeploymentChangeRecord) -> str:
    """The status, naming the step a failed or partial run stopped at: `partial (apply_apps)`."""
    return f"{record.status} ({record.failed_step})" if record.failed_step else record.status


@audit_command.command("changes")
@click.argument("deployment", required=False)
@click.option(
    "--since",
    default=None,
    metavar="DATE",
    help="ISO-8601 date/datetime lower bound (inclusive), compared against each record's started_at.",
)
@click.option(
    "--until",
    default=None,
    metavar="DATE",
    help="ISO-8601 date/datetime upper bound (inclusive), compared against each record's started_at. "
    "A bare date (no time component) covers that whole day, through its last microsecond.",
)
@click.option(
    "--status",
    "status_filter",
    type=click.Choice(["success", "partial", "failed"]),
    default=None,
    help="Filter by outcome.",
)
@click.option(
    "--path",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where to start looking for the solution. Defaults to the current directory.",
)
@output_option
@quiet_option
@verbose_option
def changes_command(
    deployment: str | None,
    since: str | None,
    until: str | None,
    status_filter: str | None,
    path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """List every audit record in range, oldest to newest (or just DEPLOYMENT).

    Reads from the solution's configured 'git' audit sink, same as
    'audit status' — never local files, since most real deployments run in
    ephemeral CI (docs/design/audit-commands.md). Fails
    fast, before any network access, if --since/--until is malformed, or if
    no/multiple readable audit sinks are configured.

    Unlike 'audit status', every matching record is listed, not just the
    latest per deployment — the ISAE 3402 "enumerable sample over a
    period" ask this command exists for.

    DEPLOYMENT also picks the credentials, as for 'audit status': when the
    sink's remote names an integration, its token or SSH key is resolved
    from DEPLOYMENT's environments. Without DEPLOYMENT the sink is read with
    your own git credentials.

    \b
    Exit codes:
      0  the sink was read successfully, even if nothing matches the given filters
      2  bad arguments (including a malformed --since/--until), not inside a solution,
         or no/multiple readable audit sinks configured
      3  the solution itself is invalid
      1  system failure — the sink's remote could not be reached
    """
    with command_run("audit changes", output=output, quiet=quiet, verbose=verbose) as run:
        # Not scoped to DEPLOYMENT: it names audit records, which outlive a deployment's document.
        context = open_valid(run, path, None)
        solution = context.controller.solution

        run.describe(
            solution=solution.meta.name if solution else "(unnamed)",
            root=context.root,
            deployment=deployment,
            since=since,
            until=until,
            status=status_filter,
        )

        records, diagnostics = audit_changes(context, deployment, since=since, until=until, status=status_filter)

        if output == "console":
            _print_changes_table(records)

        run.report(diagnostics, root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"changes": [_change_to_json(record) for record in records]}
        run.ok = True


def _print_changes_table(records: list[DeploymentChangeRecord]) -> None:
    """Render one line per record, oldest to newest: deployment, action, status,
    started_at, execution_id.

    Deliberately narrower than `_print_status_table()`'s column set —
    `version`/`deployed_by`/`change_reference` are JSON-only detail here,
    to keep a potentially long oldest-to-newest list scannable. Same
    dynamic-`ljust()` convention, same empty placeholder.
    """
    if not records:
        click.echo("  (no audit records found)")
        return

    headers = ("DEPLOYMENT", "ACTION", "STATUS", "STARTED AT")
    deployment_w = max(len(headers[0]), max(len(r.deployment) for r in records))
    action_w = max(len(headers[1]), max(len(r.action) for r in records))
    status_w = max(len(headers[2]), max(len(_status_cell(r)) for r in records))
    started_at_w = max(len(headers[3]), max(len(r.started_at) for r in records))

    click.echo(
        f"  {headers[0].ljust(deployment_w)}  {headers[1].ljust(action_w)}  {headers[2].ljust(status_w)}  "
        f"{headers[3].ljust(started_at_w)}  EXECUTION ID"
    )
    for record in records:
        click.echo(
            f"  {record.deployment.ljust(deployment_w)}  {record.action.ljust(action_w)}  "
            f"{_status_cell(record).ljust(status_w)}  {record.started_at.ljust(started_at_w)}  {record.execution_id}"
        )


def _change_to_json(record: DeploymentChangeRecord) -> dict[str, Any]:
    """`DeploymentChangeRecord` -> a plain, JSON-serialisable mapping.

    Distinct name from `_to_json()` (not a reused/overloaded name in this
    module) — same `change_reference` handling `_to_json()` already
    established, plus `execution_id`/`started_at`, which `status`'s own
    one-row-per-deployment view has no use for.
    """
    return {
        "execution_id": record.execution_id,
        "deployment": record.deployment,
        "action": record.action,
        "status": record.status,
        "started_at": record.started_at,
        "completed_at": record.completed_at,
        "deployed_by": record.deployed_by,
        "version": record.version,
        "commit_sha": record.commit_sha,
        "failed_step": record.failed_step,
        "change_reference": record.change_reference.model_dump(exclude_none=True) if record.change_reference else None,
    }
