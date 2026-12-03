#!/usr/bin/env python3
"""`strata deploy explain` - the AI's explanation of a failed deploy, on demand (docs/design/ai-output-review.md, P5b).

The command layer over `controllers/deployment_explain_read.py`. Reads the solution's git audit sink, like `strata
deploy status`; every error it can raise is a `StrataError`, which `command_run()` maps to its exit code.
"""

from pathlib import Path
from typing import Any

import click

from strata.commands.exit_codes import EXIT_FAILURE
from strata.commands.json_output import JsonReporter
from strata.commands.markdown_delivery import deliver_markdown
from strata.commands.options import output_option, quiet_option, verbose_option
from strata.commands.run import command_run
from strata.commands.solution_open import open_valid
from strata.controllers.deployment_explain_read import OnDemandExplanation, explain_on_demand
from strata.utils.diagnostics import Diagnostics

#: Where `--summary` keeps the explanation when no `--out` is given: the job summary reads it from a file.
EXPLAIN_FILENAME = "deploy-explain.md"


@click.command("explain")
@click.argument("deployment")
@click.option(
    "--execution-id",
    default=None,
    metavar="ID",
    help="Explain this failed run (its execution id, as 'strata audit changes' lists it) instead of the newest.",
)
@click.option(
    "--again",
    is_flag=True,
    default=False,
    help="Ask the model anew, even when the record already holds an explanation.",
)
@click.option(
    "--integration",
    default=None,
    metavar="NAME",
    help="The 'review' integration to ask, instead of the workspace's review.explain_integration or "
    "review.integration.",
)
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    metavar="FILE",
    help="Write the explanation to FILE instead of printing it.",
)
@click.option(
    "--summary",
    is_flag=True,
    default=False,
    help="Also show the explanation on the pipeline run's summary (Azure Pipelines, GitHub Actions).",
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
def deploy_explain_command(
    deployment: str,
    execution_id: str | None,
    again: bool,
    integration: str | None,
    out: Path | None,
    summary: bool,
    path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Explain why a deploy of DEPLOYMENT failed, from its record in the solution's 'git' audit sink.

    Takes the newest deploy or destroy; when it succeeded there is nothing to explain. --execution-id picks an
    earlier failed run. A record already explained at the failure (review.explain_failures) shows that explanation
    without asking the model; --again asks anew.

    The model reads the run's audit record only, as at the failure: its steps, recorded errors and failed checks,
    masked and checked before the call. The answer is AI-written advice; an evidence line the run never recorded is
    dropped. Nothing is written back to the sink: print it, write it with --out, or show it on the run with
    --summary.

    DEPLOYMENT also picks the sink's credentials and the integration's.

    \b
    Exit codes:
      0  explained, or nothing to explain
      1  no explanation: the model gave no answer, or the sink's remote could not be reached
      2  bad arguments: an unknown deployment, integration or execution id, a run that did not fail, no integration
         to ask, or no (or several) readable audit sinks
      3  the solution is invalid
    """
    with command_run("deploy explain", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_valid(run, path, deployment)
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, deployment=deployment)

        result = explain_on_demand(context, deployment, execution_id=execution_id, again=again, integration=integration)

        findings = Diagnostics()
        findings.extend(result.diagnostics)
        delivered = True
        if result.note is not None:
            findings.info(result.note, code="deploy_explain_nothing_to_explain")
        elif result.stored:
            findings.info(
                "The record's own explanation, written at the failure; --again asks the model anew.",
                code="deploy_explain_stored",
            )
        if result.markdown is not None:
            delivered = deliver_markdown(
                result.markdown,
                context.root,
                out=out,
                summary=summary,
                output=output,
                findings=findings,
                summary_filename=EXPLAIN_FILENAME,
                what="explanation",
                code_prefix="deploy_explain",
            )
        run.report(findings, root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = _to_json(result)
        explained = result.record is None or result.explanation is not None
        run.ok = explained and delivered
        run.failure_code = EXIT_FAILURE


def _to_json(result: OnDemandExplanation) -> dict[str, Any]:
    record = result.record
    return {
        "record": None
        if record is None
        else {
            "deployment": record.deployment,
            "execution_id": record.execution_id,
            "action": record.action,
            "status": record.status,
            "started_at": record.started_at,
        },
        "stored": result.stored,
        "explanation": None if result.explanation is None else result.explanation.model_dump(exclude_none=True),
        "markdown": result.markdown,
        "note": result.note,
    }
