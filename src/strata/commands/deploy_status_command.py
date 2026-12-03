#!/usr/bin/env python3
"""`strata deploy status` - which deployments do not run the pins they are pinned to (docs/design/deployed-state.md).

The command layer over `controllers/deployed_state.py`. Reads the solution's git audit sink, like `strata audit
status`; every error it can raise is a `StrataError`, which `command_run()` maps to its exit code.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.commands.solution_open import open_valid
from strata.controllers.deployed_state import DeployedState, DeployedStateRow, deployed_state
from strata.controllers.deployment_overview import narrate_overview, render_overview
from strata.controllers.deployment_records import LastAttempt, PinDifference
from strata.controllers.solution_context import SolutionContext
from strata.utils import layout
from strata.utils.ci_output import publish_to_pipeline
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError

#: Where `--summary` keeps the page when no `--out` is given: the job summary reads it from a file.
OVERVIEW_FILENAME = "deploy-status.md"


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
    "--format",
    "page_format",
    type=click.Choice(["console", "markdown"]),
    default="console",
    show_default=True,
    help="markdown: an overview page for a person or a team channel (needs attention first, then every deployment).",
)
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    metavar="FILE",
    help="With --format markdown: write the page to FILE instead of printing it.",
)
@click.option(
    "--summary",
    is_flag=True,
    default=False,
    help="With --format markdown: also show the page on the pipeline run's summary (Azure Pipelines, GitHub Actions).",
)
@click.option(
    "--ai",
    "ai_integration",
    default=None,
    metavar="INTEGRATION",
    help="With --format markdown: a 'review' integration writes an opening paragraph and a note per deployment that "
    "needs someone, from the same facts. Labelled as AI-written; one call.",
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
    page_format: str,
    out: Path | None,
    summary: bool,
    ai_integration: str | None,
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

    DEPLOYMENT also picks the sink's credentials, as for 'strata audit status', and those of an --ai integration.
    See 'strata audit status' for the latest record of each deployment, whatever it was.

    --format markdown renders an overview page: the counts per state, what needs attention (behind, never deployed,
    unknown, or failed since the last deploy, with the AI's cause when the failure was explained), then every
    deployment, by ring. strata never commits it: print it, write it with --out, or show it on the run with --summary.

    \b
    Exit codes:
      0  read; with --check, every deployment is current, destroyed or unknown
      3  with --check: a deployment is behind or was never deployed, or no deployment matches; or the solution is
         invalid
      2  bad arguments, an unknown --key category, or no (or several) readable audit sinks
      1  system failure: the sink's remote could not be reached
    """
    with command_run("deploy status", output=output, quiet=quiet, verbose=verbose) as run:
        if page_format != "markdown" and (out is not None or summary or ai_integration is not None):
            raise UsageError("--out, --summary and --ai need --format markdown.")
        context = open_valid(run, path, deployment)
        solution = context.controller.solution
        solution_name = solution.meta.name if solution else "(unnamed)"
        run.describe(solution=solution_name, root=context.root, deployment=deployment)

        result = deployed_state(context, deployment, workspace=workspace, ring=ring, keys=keys)

        findings = Diagnostics()
        findings.extend(result.diagnostics)
        page = None
        delivered = True
        if page_format == "markdown":
            page = _overview(context, result, solution_name, deployment, ai_integration, findings)
            delivered = _deliver(page, context.root, out=out, summary=summary, output=output, findings=findings)
        elif output == "console":
            _print_rows(result.rows)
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
            if page is not None:
                run.reporter.data["markdown"] = page
        run.ok = not (check and (result.behind or not result.rows)) and delivered


def _overview(
    context: SolutionContext,
    result: DeployedState,
    solution: str,
    deployment: str | None,
    ai_integration: str | None,
    findings: Diagnostics,
) -> str:
    """The overview page (docs/work/ai-output-review.md, P8), with the AI's paragraph when --ai names one."""
    ai = None
    if ai_integration is not None:
        ai, found = narrate_overview(context, ai_integration, result.rows, deployment=deployment)
        findings.extend(found)
    return render_overview(
        result.rows, solution=solution, sink=result.sink, generated_at=datetime.now(timezone.utc), ai=ai
    )


def _deliver(page: str, root: Path, *, out: Path | None, summary: bool, output: str, findings: Diagnostics) -> bool:
    """Print the page (console output, no --out), write it to --out, and hand it to the run's summary. False when
    the page could not be written: the command then fails, since the file it was asked for is missing."""
    target = out if out is not None else (layout.strata_dir(root) / OVERVIEW_FILENAME if summary else None)
    written = True
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(page, encoding="utf-8")
        except OSError as exc:
            findings.error(f"The overview could not be written to '{target}': {exc}", code="deploy_status_not_written")
            target, written = None, False
    if summary and target is not None:
        # Under --output json stdout holds one JSON document, so Azure Pipelines' logging commands go to stderr.
        def emit(line: str) -> None:
            click.echo(line, err=output == "json")

        try:
            publish_to_pipeline({}, target, emit=emit)
        except OSError as exc:
            findings.warning(
                f"The overview could not be handed to the pipeline: {exc}", code="deploy_status_not_published"
            )
    if out is None and output == "console":
        click.echo(page)
    return written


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
                "failed_since": row.failed_since,
                "explanation_cause": row.explanation_cause,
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
