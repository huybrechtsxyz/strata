#!/usr/bin/env python3
"""`strata validate` — check a whole solution.

Takes no `-f FILE`. v2 addresses documents by `(kind, name)` and discovers
them by walking up to `strata.yaml` (ADR-0015), so validation is always
"this solution", not "this file". Every real v1 invocation passed
`-f $DEPLOYMENT_FILE`, and that argument simply has nothing to refer to now.

There is no `--deep` either. v1 made cross-reference checking opt-in because
it needed an initialised workspace with an active profile; discovery hands v2
the whole index for free, so the precondition is gone. All four production
invocations passed `--deep` anyway — nobody wanted the shallow check, so the
complete one is the default. If a fast path is ever needed it becomes
`--schema-only`: the weak mode should be the one you ask for, not the one you
get by forgetting.
"""

from pathlib import Path

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, resolve_work_path, verbose_option
from strata.commands.run import command_run
from strata.controllers.artifact_usage import check_unused_artifacts
from strata.controllers.solution_context import open_solution
from strata.utils.diagnostics import Diagnostics


@click.command("validate")
@click.argument(
    "path",
    type=click.Path(file_okay=False, path_type=Path),
    required=False,
)
@output_option
@quiet_option
@verbose_option
@click.option(
    "--strict",
    is_flag=True,
    default=False,
    help="Treat warnings as errors. For release pipelines that must not ship a stale pin.",
)
@click.option(
    "--deployment",
    "deployments",
    multiple=True,
    metavar="NAME",
    help="Check only what this deployment needs, as 'build run' and 'deploy' do. Repeat for several. Findings on "
    "other documents are counted in one 'outside_scope' line, not reported.",
)
@click.option(
    "--spans",
    is_flag=True,
    default=False,
    help="JSON: give each finding the span of the field it is about (`span`), for an editor to underline it.",
)
def validate_command(
    path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
    strict: bool,
    deployments: tuple[str, ...],
    spans: bool,
) -> None:
    """Validate every document in the solution.

    Walks up from PATH (default: the current directory) to find the solution
    root, then checks every document it contains. With --deployment, only
    what those deployments need fails the run: the documents they reach,
    and the documents every deployment uses (configuration, integrations,
    attribute configs).

    \b
    Exit codes:
      0  valid
      2  not inside a solution, bad arguments, or --deployment names no deployment
      3  validation errors found
      1  system failure

    With --spans, each JSON finding also has `span`: the value of the field
    it is about, the key of a section, or for a missing field the key of its
    nearest parent (1-based, columns in UTF-16 units); null where unknown.
    """
    with command_run("validate", output=output, quiet=quiet, verbose=verbose) as run:
        if isinstance(run.reporter, JsonReporter):
            run.reporter.spans = spans
        # Loading first means the header can name the solution. Validation is
        # a local file walk finishing well under a second; streaming progress
        # matters when a phase is genuinely slow (fetching remotes, deploying),
        # and the reporter already supports it.
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        document_count = len(context.controller.index)

        run.describe(
            solution=solution.meta.name if solution else "(unnamed)",
            root=context.root,
            **({"scope": ", ".join(deployments)} if deployments else {}),
        )
        run.step(f"discovered {document_count} documents")

        if deployments:
            # The scope decides which load errors count, so there is no "did everything load" gate here. The unused
            # artifact lint is left out: it judges every deployment's images, which a scope does not cover.
            context.resolve(deployments=deployments)
            if context.scope_outcome is None or context.scope_outcome.checked:
                run.step("checked what the scope needs")
            else:
                run.step("cross-document checks skipped — a document the scope needs did not load")
        elif context.ok:
            run.step("schema validated")
            context.resolve()
            run.step("cross-document references and semantics checked")
            if context.ok:
                # A lint finding over every deployment's images; on a broken solution it would only add noise.
                context.diagnostics.extend(check_unused_artifacts(context))
        else:
            # Cross-document checks run over the index, and a document that
            # failed schema validation never entered it. Running them anyway
            # turns one real error into a screenful of derived noise.
            run.step("cross-document checks skipped — some documents did not load")

        run.report(context.diagnostics, root=context.root, document_count=document_count)
        run.ok = _is_ok(context.diagnostics, strict=strict)


def _is_ok(diagnostics: Diagnostics, *, strict: bool) -> bool:
    """Whether the run passed, honouring `--strict`."""
    if not diagnostics.ok:
        return False
    return not (strict and diagnostics.warnings)
