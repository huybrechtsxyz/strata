#!/usr/bin/env python3
"""`strata version` — show the CLI's own version, or manage `kind: version`
documents (`new`/`update`/`show`/`digest`/`set`). See docs/archive/version-lifecycle.md
Phases 3-4.

`version` was a single bare command before this (`strata version` printed
the CLI's own version, nothing else) — nesting `new`/`update`/`set` under
it turns it into a Click group, `invoke_without_command=True` so the bare
behaviour survives unchanged: `strata version` with no subcommand still
just prints the version; only `strata version <subcommand>` reaches the
new surface.

`--ring`/`--order`/`--wave` are deliberately not options here yet —
`VersionSpecModel.promotion` (docs/design/promotion.md "The tags") does not
exist in the schema yet, so there is nothing real for them to set. Add
them once that phase ships, rather than accepting and silently discarding
them now.
"""

from dataclasses import asdict
from pathlib import Path
from typing import cast

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, resolve_work_path, verbose_option
from strata.commands.run import command_run
from strata.controllers.artifact_usage import unreferenced_artifacts
from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.path_controller import get_path
from strata.controllers.solution_context import open_solution
from strata.controllers.version_composition import listing_deployments, version_scope
from strata.controllers.version_controller import ReconcileRow, reconcile_version, scaffold_version, set_version_pin
from strata.controllers.version_digest import version_digest
from strata.models.common_models import PlatformKind
from strata.models.version_model import PIN_CATEGORIES, VersionModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError
from strata.utils.layout import display_path
from strata.utils.version import get_version

_PATH_HELP = "Where to start looking for the solution. Defaults to the current directory."


@click.group("version", invoke_without_command=True)
@click.pass_context
def version_command(ctx: click.Context) -> None:
    """Show the strata version."""
    if ctx.invoked_subcommand is None:
        click.echo(get_version())


@version_command.command("new")
@click.argument("name")
@click.option(
    "--from",
    "from_name",
    default=None,
    metavar="VERSION",
    help="Clone this existing version document's pin keys (not values/reasons) as a starting point.",
)
@click.option("--path", "start_path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def version_new(
    name: str,
    from_name: str | None,
    start_path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Scaffold a new kind: version document named NAME, in versions/NAME.yaml.

    It names no workspace: list it in the `spec.version` of the deployments that should use it (one name or a list,
    docs/design/version-composition.md). With --from, it starts with that document's pin keys, each seeded with its
    target's current value.

    \b
    Exit codes:
      0  created
      2  bad arguments (NAME already exists, --from names an unknown
         document), or not inside a solution
      1  system failure
    """
    with command_run("version new", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(start_path))
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, name=name)

        destination = scaffold_version(context.root, context.controller.index, solution, name, from_name=from_name)
        run.step(f"created {destination.relative_to(context.root)}")

        if output == "console":
            click.echo(f"\n  \u2705  Created {destination.relative_to(context.root)}.\n")

        run.report(Diagnostics(), root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"name": name, "path": str(destination)}
        run.ok = True


@version_command.command("update")
@click.argument("name")
@click.option("--path", "start_path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="Exit 3 when there is anything to add or remove, for a CI gate. Without it the candidates are "
    "reported and the exit code stays 0: a target with no pin is normal, not every target needs one.",
)
@output_option
@quiet_option
@verbose_option
def version_update(name: str, start_path: Path | None, check: bool, output: str, quiet: bool, verbose: bool) -> None:
    """Report pin-key reconciliation candidates for the kind: version document named NAME.

    Read-only — a proposal, never an auto-apply. Compares NAME's declared
    pin keys against the solution's real inventory of pinnable targets: a
    real target with no pin yet is a candidate to add (seeded with its
    current value, never invented); a pin naming a target that no longer
    exists is a candidate to remove. The operator reviews and edits by hand.

    When deployments list NAME, only the targets they use are offered, and not
    one another of their listed documents already pins (a shared core document's
    pins are not offered again for a product document). A document no deployment
    lists yet is compared with the whole solution.

    Candidates are findings: a stale pin is a warning (as in `strata validate`), a
    target with no pin yet is informational, and an artifact with no `image_tag` and no
    pin is a warning (it has no tag at all; give it one with `strata version set`). An artifact no
    deployment uses is not offered; an info finding names it (`artifact_unused`).
    With --check every candidate is an
    error and the command fails, so a pipeline can require a complete document.

    \b
    Exit codes:
      0  reported; with --check, fully reconciled — nothing to add or remove
      2  bad arguments, NAME is not an indexed version document, or not
         inside a solution
      3  with --check only: one or more add/remove candidates found
      1  system failure
    """
    with command_run("version update", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(start_path))
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, name=name)

        entry = context.controller.index.get(PlatformKind.VERSION, name)
        if entry is None:
            raise UsageError(f"No version document named '{name}' is indexed.")

        # A staged artifact (referenced, no deployment yet) is offered, so its pin can be prepared.
        unused = unreferenced_artifacts(context) if context.ok else []
        resolved, _ = resolve_deployment_chains(context.controller.index)
        rows = reconcile_version(
            context.controller.index,
            solution,
            cast(VersionModel, entry.model),
            unused_artifacts=unused,
            scope=version_scope(context.controller.index, resolved, name),
        )
        run.step(f"found {len(rows)} candidate(s)")

        if output == "console":
            _print_rows(rows)

        findings = _candidate_findings(rows, source=str(entry.source), document=str(entry.ref), check=check)
        if unused:
            findings.info(
                f"Not offered, no document references {'it' if len(unused) == 1 else 'them'}: artifact "
                f"{', '.join(repr(name) for name in unused)}. `strata validate` reports it as artifact_unused.",
                source=str(entry.source),
                document=str(entry.ref),
                code="artifact_unused",
            )
        run.report(findings, root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"name": name, "candidates": [asdict(row) for row in rows]}
        run.ok = not (check and rows)


def _candidate_findings(
    rows: list[ReconcileRow], *, source: str, document: str | None = None, check: bool
) -> Diagnostics:
    """One summary finding per kind of candidate, so the footer says what the command found.

    A stale pin is a warning and a missing pin informational; under `--check` both are errors.
    An artifact with no tag and no pin is a warning, and an error under `--check`.
    """
    diagnostics = Diagnostics()
    stale = sum(row.action == "remove" for row in rows)
    missing = sum(row.action == "add" for row in rows)
    needed = sum(row.action == "needs_value" for row in rows)
    if stale:
        record = diagnostics.error if check else diagnostics.warning
        record(
            f"{stale} stale pin{'s' if stale != 1 else ''}: the target no longer exists",
            source=source,
            document=document,
            code="stale_pin",
        )
    if missing:
        record = diagnostics.error if check else diagnostics.info
        record(
            f"{missing} target{'s' if missing != 1 else ''} with no pin yet",
            source=source,
            document=document,
            code="pin_candidate",
        )
    if needed:
        record = diagnostics.error if check else diagnostics.warning
        record(
            f"{needed} artifact{'s' if needed != 1 else ''} with no image_tag and no pin, so no tag at all",
            source=source,
            document=document,
            code="pin_needed",
        )
    return diagnostics


def _print_rows(rows: list[ReconcileRow]) -> None:
    """Render `version update` rows: a '+' for an add candidate (with its
    seed value), a '-' for a stale pin to remove."""
    if not rows:
        click.echo("  (fully reconciled \u2014 nothing to add or remove)")
        return
    for row in rows:
        if row.action == "add":
            click.echo(f"  +  {row.category}.{row.name}  (seed: {row.seed_value})")
        elif row.action == "needs_value":
            click.echo(f"  ?  {row.category}.{row.name}  (no image_tag and no pin \u2014 needs a version)")
        else:
            click.echo(f"  -  {row.category}.{row.name}  (stale \u2014 target no longer exists)")


@version_command.command("show")
@click.argument("name")
@click.option("--path", "start_path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def version_show(name: str, start_path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """Show the kind: version document named NAME: its pins, and the deployments that list it.

    A version document names no workspace (docs/design/version-composition.md): the deployments listing it in
    `spec.version` decide where it applies, directly or through `extends` (a partial base included), so they are
    what this shows.

    \b
    Exit codes:
      0  shown
      2  NAME is not an indexed version document, or not inside a solution
      1  system failure
    """
    with command_run("version show", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(start_path))
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, name=name)

        entry = context.controller.index.get(PlatformKind.VERSION, name)
        if entry is None:
            raise UsageError(f"No version document named '{name}' is indexed.")
        version = cast(VersionModel, entry.model)
        resolved, _ = resolve_deployment_chains(context.controller.index)
        deployments = listing_deployments(context.controller.index, resolved, name)
        pins = [
            {"category": category, "target": target, "version": pin.version, "status": pin.status.value}
            for category, target, pin in version.spec.pins.iter_pins()
        ]
        promotion = version.spec.promotion.model_dump(exclude_none=True) if version.spec.promotion else None
        run.step(f"found {len(pins)} pin(s), listed by {len(deployments)} deployment(s)")

        if output == "console":
            # `order` may be set without `ring` (only `ring` requires `order`), so read each part on its own.
            ring = f"  (ring {promotion.get('ring', '-')}, order {promotion.get('order', '-')})" if promotion else ""
            # A document remote's document is outside the root (spec.discovery.remotes): shown in full.
            click.echo(f"\n  {name}{ring}  {display_path(str(entry.source), context.root)}\n")
            if not pins:
                click.echo("  (no pins)")
            for pin_row in pins:
                status = "" if pin_row["status"] == "current" else f"  ({pin_row['status']})"
                click.echo(f"  {pin_row['category']}/{pin_row['target']} = {pin_row['version']}{status}")
            click.echo("\n  listed by: " + (", ".join(deployments) if deployments else "(no deployment)") + "\n")

        run.report(Diagnostics(), root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "name": name,
                "path": str(entry.source),
                "promotion": promotion,
                "pins": pins,
                "deployments": deployments,
            }
        run.ok = True


@version_command.command("digest")
@click.argument("name")
@click.option("--path", "start_path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def version_digest_command(name: str, start_path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """Print the digest of the kind: version document named NAME.

    One value for the pins the document chooses: its name and each pin's version, so a build record or a
    reviewer can state exactly which document was used. A pin's status, reason, available and reviewed, the
    description, the promotion tags, comments and formatting do not change it (docs/config/version.md, "Digest").

    \b
    Exit codes:
      0  printed
      2  NAME is not an indexed version document, or not inside a solution
      1  system failure
    """
    with command_run("version digest", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(start_path))
        solution = context.controller.solution
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root, name=name)

        entry = context.controller.index.get(PlatformKind.VERSION, name)
        if entry is None:
            raise UsageError(f"No version document named '{name}' is indexed.")
        digest = version_digest(cast(VersionModel, entry.model))
        run.step(f"digest of {name}")

        if output == "console":
            click.echo(digest)

        run.report(Diagnostics(), root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"name": name, "path": str(entry.source), "sha256": digest}
        run.ok = True


@version_command.command("set")
@click.argument("name")
@click.argument("category", type=click.Choice(PIN_CATEGORIES))
@click.argument("target")
@click.argument("value", required=False, default=None)
@click.option(
    "--available", default=None, metavar="VALUE", help="Record what's available upstream, without changing version."
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Override the refusal to change a held/unverified pin's version.",
)
@click.option("--path", "start_path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def version_set(
    name: str,
    category: str,
    target: str,
    value: str | None,
    available: str | None,
    force: bool,
    start_path: Path | None,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Set CATEGORY.TARGET's version and/or --available in the kind: version
    document named NAME.

    A surgical, comment-preserving edit (ruamel.yaml round-trip) — every
    other byte of the file (comments, ordering, unrelated pins) is left
    untouched. Never touches `reason`/`reviewed`. Creates the pin if TARGET
    is not yet declared (VALUE is then required). Refuses to change an
    existing held/unverified pin's version without --force; --available
    alone is always allowed regardless of status.

    \b
    Exit codes:
      0  set
      2  bad arguments (NAME/CATEGORY/TARGET invalid or missing, nothing
         to set, an empty VALUE/--available, a held/unverified pin without
         --force), or not inside a solution
      1  system failure
    """
    with command_run("version set", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(start_path))
        solution = context.controller.solution
        run.describe(
            solution=solution.meta.name if solution else "(unnamed)",
            root=context.root,
            name=name,
            category=category,
            target=target,
        )

        result = get_path(context.controller.index, PlatformKind.VERSION, name)
        if not result.exists:
            raise UsageError(f"No version document named '{name}' is indexed.")

        updated = set_version_pin(
            Path(cast(str, result.path)), category, target, value, available=available, force=force
        )
        pin = next((p for c, n, p in updated.spec.pins.iter_pins() if c == category and n == target), None)
        run.step(f"set {category}.{target}")

        if output == "console" and pin is not None:
            click.echo(
                f"\n  \u2705  {category}.{target} = {pin.version}"
                + (f" (available: {pin.available})" if pin.available else "")
                + "\n"
            )

        run.report(Diagnostics(), root=context.root)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "name": name,
                "category": category,
                "target": target,
                "version": pin.version if pin else None,
                "available": pin.available if pin else None,
                "status": pin.status.value if pin else None,
            }
        run.ok = True
