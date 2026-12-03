#!/usr/bin/env python3
"""`strata deploy status` - which deployments do not run the pins they are pinned to (docs/design/deployed-state.md).

The command layer over `controllers/deployed_state.py`. Reads the solution's git audit sink, like `strata audit
status`; every error it can raise is a `StrataError`, which `command_run()` maps to its exit code.
"""

from pathlib import Path
from typing import Any

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.commands.solution_open import open_valid
from strata.controllers.deployed_state import DeployedState, DeployedStateRow, deployed_state
from strata.controllers.deployment_records import LastAttempt, PinDifference
from strata.utils.diagnostics import Diagnostics


@click.command("status")
@click.argument("deployment", required=False)
@click.option("--workspace", default=None, metavar="NAME", help="Only deployments running this workspace.")
@click.option(
    "--ring", default=None, metavar="RING", help="Only deployments whose version document is tagged with this ring."
)
@click.option(
    "--key",
    "keys",
    multiple=True,
    metavar="PATTERN",
    help="Only pins whose category/target matches this glob (assets/contoso-api, assets/c10*), and only the "
    "deployments that use one. Repeatable; quote the pattern.",
)
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="Exit 3 when a deployment is behind or was never deployed: a pipeline gate.",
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
def deploy_status_command(
    deployment: str | None,
    workspace: str | None,
    ring: str | None,
    keys: tuple[str, ...],
    check: bool,
    path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Show whether each deployment runs the pins it is pinned to.

    Compares each deployment's last complete, successful deploy, as its audit record in the solution's 'git' audit
    sink says, with the pins it has now. A deploy that took its version documents from --pin is compared with those
    documents as they are now; any other with what the deployment lists now. A failed, partial or --stage/--scope run
    never counts; it is shown as the last attempt.

    \b
    States:
      current    every pin is what the last deploy ran
      behind     a pin changed, was added or was removed since (~, +, -)
      never      no complete, successful deploy is recorded
      destroyed  a destroy is newer than the last deploy
      unknown    nothing to compare, with the reason (a record from before strata 2.15)

    DEPLOYMENT also picks the sink's credentials, as for 'strata audit status'. See 'strata audit status' for the
    latest record of each deployment, whatever it was.

    \b
    Exit codes:
      0  read; with --check, every deployment is current, destroyed or unknown
      3  with --check: a deployment is behind or was never deployed, or no deployment matches; or the solution is
         invalid
      2  bad arguments, an unknown --key category, or no (or several) readable audit sinks
      1  system failure: the sink's remote could not be reached
    """
    with command_run("deploy status", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_valid(run, path, deployment)
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, deployment=deployment)

        result = deployed_state(context, deployment, workspace=workspace, ring=ring, keys=keys)

        if output == "console":
            _print_rows(result.rows)
        findings = Diagnostics()
        findings.extend(result.diagnostics)
        if check and not result.rows:
            # A gate that checked nothing must not pass: the name, the filters or --key selected no deployment.
            findings.error(
                "No deployment matches, so --check verified nothing. DEPLOYMENT must be deployable, and --workspace, "
                "--ring and --key must select at least one deployment that uses a matching pin.",
                code="deploy_status_nothing_checked",
            )
        if check:
            for row in result.rows:
                if row.state in ("behind", "never"):
                    findings.error(
                        f"Deployment '{row.deployment}' is {row.state}: "
                        + (
                            ", ".join(_difference_text(d) for d in row.differences)
                            if row.state == "behind"
                            else "no complete, successful deploy is recorded"
                        ),
                        code=f"deployment_{row.state}",
                    )
        run.report(findings, root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = _to_json(result)
        run.ok = not (check and (result.behind or not result.rows))


def _difference_text(difference: PinDifference) -> str:
    deployed = difference.deployed if difference.deployed is not None else "not pinned"
    pinned = difference.pinned if difference.pinned is not None else "not pinned"
    return f"{difference.key} {deployed} -> {pinned}"


def _attempt_text(attempt: LastAttempt) -> str:
    # A successful attempt is always restricted: a complete, successful deploy or destroy decides the state instead.
    failed = f"last {attempt.action} {attempt.status}" + (f" at {attempt.failed_step}" if attempt.failed_step else "")
    if not attempt.restricted:
        return f"({failed}, {attempt.started_at})"
    narrowed = " ".join(
        [*(f"--stage {stage}" for stage in attempt.stages), *(f"--scope {scope}" for scope in attempt.scopes)]
    )
    if attempt.status == "success":
        return f"(last run restricted to {narrowed}, {attempt.started_at})"
    return f"({failed}, restricted to {narrowed}, {attempt.started_at})"


def _print_rows(rows: list[DeployedStateRow]) -> None:
    if not rows:
        click.echo("  (no deployments match)")
        return
    headers = ("DEPLOYMENT", "STATE", "DEPLOYED AT", "BY")
    table = [(row.deployment, row.state, row.deployed_at or "-", row.deployed_by or "-") for row in rows]
    widths = [max(len(header), *(len(line[i]) for line in table)) for i, header in enumerate(headers)]
    click.echo("  " + "  ".join(header.ljust(width) for header, width in zip(headers, widths, strict=True)).rstrip())
    indent = " " * (2 + widths[0] + 2)
    for row, line in zip(rows, table, strict=True):
        text = "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True))
        if row.last_attempt is not None:
            text += "  " + _attempt_text(row.last_attempt)
        click.echo("  " + text.rstrip())
        if row.reason:
            click.echo(f"{indent}{row.reason}")
        for difference in row.differences:
            deployed = difference.deployed or ""
            pinned = difference.pinned or ""
            change = {"~": f"{deployed} -> {pinned}", "+": pinned, "-": deployed}[difference.mark]
            click.echo(f"{indent}{difference.mark}  {difference.key}  {change}")


def _to_json(result: DeployedState) -> dict[str, Any]:
    return {
        "deployments": [
            {
                "deployment": row.deployment,
                "workspace": row.workspace,
                "ring": row.ring,
                "state": row.state,
                "reason": row.reason,
                "deployed_at": row.deployed_at,
                "deployed_by": row.deployed_by,
                "execution_id": row.execution_id,
                "differences": [
                    {"key": d.key, "change": d.mark, "deployed": d.deployed, "pinned": d.pinned}
                    for d in row.differences
                ],
                "last_attempt": None
                if row.last_attempt is None
                else {
                    "action": row.last_attempt.action,
                    "status": row.last_attempt.status,
                    "started_at": row.last_attempt.started_at,
                    "failed_step": row.last_attempt.failed_step,
                    "stages": list(row.last_attempt.stages),
                    "scopes": list(row.last_attempt.scopes),
                },
            }
            for row in result.rows
        ],
        "behind": result.behind,
    }
