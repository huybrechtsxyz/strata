#!/usr/bin/env python3
"""`strata graph` — what the documents of a solution reference, and which nothing uses.

A group (ADR-0069), one question per subcommand, each taking `--path` like the
other newer commands:

- `graph edges`: every cross-document reference, resolved or not.
- `graph nodes`: every document, with how many edges leave it and point at it.
- `graph unreferenced`: the cleanup candidates (documents nothing uses).

Not a validator. `validate` already reports an unresolved reference as an
error; this command's job is the opposite one: show the *shape* of a
solution, including references that do not resolve, so a human (or a VS Code
tree view) can see what points at what. Finding a dangling reference here is
informational, never a failure — asking "why doesn't this reference
resolve?" is exactly when you want the command not to have already exited
non-zero on you.

The old flat forms (`strata graph PATH`, `strata graph --unreferenced`) fail
with a message naming their replacement, never Click's generic "no such
command": a script written for 2.15 learns what to run instead.

No `-f FILE`, same reasoning as `validate_command`: v2 discovers the whole
solution from `strata.yaml`, so there is no single file to ask about.
"""

from dataclasses import asdict
from pathlib import Path
from typing import Any

import click

from strata.commands.json_output import JsonReporter
from strata.commands.options import output_option, quiet_option, resolve_work_path, verbose_option
from strata.commands.run import command_run
from strata.controllers.artifact_usage import unreferenced_artifacts
from strata.controllers.deployment_resolution import resolve_deployment_chains
from strata.controllers.document_reachability import cleanup_candidates
from strata.controllers.graph_controller import GraphEdge, GraphNode, build_nodes, build_reference_graph
from strata.controllers.solution_context import open_solution
from strata.controllers.solution_controller import IndexEntry
from strata.models.common_models import PlatformKind
from strata.utils.diagnostics import Diagnostics
from strata.utils.layout import display_path

_PATH_HELP = "Where to start looking for the solution. Defaults to the current directory."


class _GraphGroup(click.Group):
    """A group that recognises the flat forms it replaced (ADR-0069) and names their replacement."""

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if ctx.params.get("unreferenced"):
            raise click.UsageError(
                "'strata graph --unreferenced' was replaced by 'strata graph unreferenced [--path PATH]'.",
                ctx=ctx,
            )
        name = args[0] if args else None
        if name is not None and not name.startswith("-") and self.get_command(ctx, name) is None:
            raise click.UsageError(
                f"'strata graph PATH' was replaced by 'strata graph edges --path PATH': "
                f"run 'strata graph edges --path {name}'. Subcommands: {', '.join(self.list_commands(ctx))}.",
                ctx=ctx,
            )
        return super().resolve_command(ctx, args)


@click.group(
    "graph",
    cls=_GraphGroup,
    invoke_without_command=True,
    # An option of an old flat form (`--unreferenced -o json`, `--path`) must reach `resolve_command()`, which names
    # the replacement, instead of stopping at "no such option".
    context_settings={"ignore_unknown_options": True},
)
@click.option("--unreferenced", is_flag=True, default=False, hidden=True)
@click.pass_context
def graph_command(ctx: click.Context, unreferenced: bool) -> None:
    """Show what the documents of the solution reference, and which nothing uses.

    \b
    strata graph edges         every cross-document reference, resolved or not
    strata graph nodes         every document, with its in/out edge counts
    strata graph unreferenced  the documents nothing uses (cleanup candidates)
    """
    if unreferenced:  # with no subcommand; with one, `resolve_command()` has already said so
        raise click.UsageError(
            "'strata graph --unreferenced' was replaced by 'strata graph unreferenced [--path PATH]'.", ctx=ctx
        )
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@graph_command.command("edges")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def graph_edges(path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """Show every cross-document reference in the solution.

    Walks up from --path (default: the current directory) to find the solution
    root, then lists every reference each document declares — which document
    it points at, and whether that target actually exists.

    \b
    Exit codes:
      0  always — an unresolved reference is shown, not failed on; run
         `strata validate` for pass/fail
      2  not inside a solution, or bad arguments
      1  system failure
    """
    with command_run("graph edges", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        document_count = len(context.controller.index)
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        # Phase 1 (schema) only — a graph of *what resolves to what* needs no
        # cross-document resolution pass of its own; `resolved` below is
        # computed directly against the index.
        edges = build_reference_graph(context.controller.index, conditional=True)
        run.step(f"found {len(edges)} reference(s) across {document_count} document(s)")

        if output == "console":
            _print_graph(edges, context.root)

        run.report(context.diagnostics, root=context.root, document_count=document_count)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"edges": [_edge_row(edge, context.root) for edge in edges]}
        run.ok = True


@graph_command.command("nodes")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def graph_nodes(path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """List every document of the solution, with how many edges leave it and point at it.

    A document with no edge is listed too. The counts are over the edges
    'strata graph edges' shows, whatever way they were found (a field, a
    store: artifact variable, a token, a pin); a reference that does not
    resolve counts as going out, and is not a document of its own.

    \b
    Exit codes:
      0  always — run `strata validate` for pass/fail
      2  not inside a solution, or bad arguments
      1  system failure
    """
    with command_run("graph nodes", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        index = context.controller.index
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        nodes = build_nodes(index, build_reference_graph(index, conditional=True))
        run.step(f"found {len(nodes)} document(s)")

        if output == "console":
            _print_nodes(nodes, context.root)

        run.report(context.diagnostics, root=context.root, document_count=len(index))
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {"nodes": [_node_row(node, context.root) for node in nodes]}
        run.ok = True


@graph_command.command("unreferenced")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def graph_unreferenced(path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """List the documents nothing uses, for a cleanup pass.

    Those no deployable deployment reaches through a reference or a ${value:}
    token, partial bases nothing extends, version documents no deployment
    lists, and artifacts no document names (a staged artifact, named but not
    deployed yet, is left out). What 'strata validate' reports as
    document_unreferenced, base_unused, version_document_unlisted/
    promotion_orphan_ring and artifact_unused.

    \b
    Exit codes:
      0  always — a candidate is listed, not failed on
      2  not inside a solution, or bad arguments
      1  system failure
    """
    with command_run("graph unreferenced", output=output, quiet=quiet, verbose=verbose) as run:
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        document_count = len(context.controller.index)
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        # Reachability follows deployments through `extends`, so their chains are resolved; nothing else of
        # the validation pass is needed, so a problem elsewhere does not hide the document list (artifacts
        # aside, below).
        resolved, _ = resolve_deployment_chains(context.controller.index)
        candidates = cleanup_candidates(context.controller.index, resolved)
        # Artifacts nothing names (`artifact_unused` as a warning): their usage is read through the deployments'
        # effective images, which needs a solution that loaded cleanly. A staged artifact is left out. When they
        # cannot be judged, say so: an empty artifact part must not read as "no unused artifact".
        findings = Diagnostics()
        findings.extend(context.diagnostics)
        if context.ok:
            for name in unreferenced_artifacts(context):
                artifact = context.controller.index.get(PlatformKind.ARTIFACT, name)
                if artifact is not None:
                    candidates.append((artifact, "artifact_unreferenced"))
        elif context.controller.index.names_of(PlatformKind.ARTIFACT):
            findings.info(
                "Artifacts are not listed: whether a deployment uses one is read through its effective images, "
                "which needs a solution that loads without errors.",
                code="graph_artifacts_skipped",
                hint="Fix the errors above, then run 'strata graph unreferenced' again.",
            )
        candidates.sort(key=lambda item: (item[0].ref.kind.value, item[0].ref.name))
        run.step(f"found {len(candidates)} unreferenced document(s) across {document_count} document(s)")
        if output == "console":
            _print_candidates(candidates, context.root)
        run.report(findings, root=context.root, document_count=document_count)
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "unreferenced": [
                    {
                        "kind": entry.ref.kind.value,
                        "name": entry.ref.name,
                        "path": display_path(str(entry.source), context.root),
                        "source_path": str(entry.source),
                        "reason": reason,
                    }
                    for entry, reason in candidates
                ]
            }
        run.ok = True


def _edge_row(edge: GraphEdge, root: Path) -> dict[str, Any]:
    """An edge for JSON: `GraphEdge` plus `path`, the source file relative to the solution root (absolute when it is
    outside it), the one to quote; `source_path` stays absolute."""
    row = asdict(edge)
    row["path"] = display_path(edge.source_path, root)
    return row


def _node_row(node: GraphNode, root: Path) -> dict[str, Any]:
    """A node for JSON: `kind`, `name`, `path` (relative, the one to quote), `source_path`, `in`, `out` (G5)."""
    return {
        "kind": node.kind,
        "name": node.name,
        "path": display_path(node.source_path, root),
        "source_path": node.source_path,
        "in": node.in_count,
        "out": node.out_count,
    }


def _print_nodes(nodes: list[GraphNode], root: Path) -> None:
    """One line per document: kind/name, its counts, and the file. A document nothing points at stands out."""
    if not nodes:
        click.echo("  (no documents found)")
        return
    width = max(len(f"{node.kind}/{node.name}") for node in nodes)
    for node in nodes:
        label = f"{node.kind}/{node.name}".ljust(width)
        counts = f"in {node.in_count:>3}  out {node.out_count:>3}"
        if node.in_count == 0:
            counts = click.style(counts, dim=True)
        click.echo(f"  {label}  {counts}  ({display_path(node.source_path, root)})")


_REASONS = {
    "unreferenced": "reached by no deployment",
    "base_unused": "partial base nothing extends",
    "version_unlisted": "listed by no deployment (fine if CI uses it through --pin)",
    "artifact_unreferenced": "named by no document",
}


def _print_candidates(candidates: list[tuple[IndexEntry, str]], root: Path) -> None:
    """One line per cleanup candidate: kind/name, why, and the file."""
    if not candidates:
        click.echo("  (every document is used)")
        return
    for entry, reason in candidates:
        click.echo(
            f"  {entry.ref.kind.value}/{entry.ref.name}  {_REASONS[reason]}  ({display_path(str(entry.source), root)})"
        )


def _print_graph(edges: list[GraphEdge], root: Path) -> None:
    """Render edges grouped by the document that declared them.

    Mirrors `format_console()`'s own grouping convention (one header per
    source, findings indented beneath it) rather than inventing a second
    layout for the same kind of report.
    """
    if not edges:
        click.echo("  (no cross-document references found)")
        return

    grouped: dict[tuple[str, str, str], list[GraphEdge]] = {}
    for edge in edges:
        grouped.setdefault((edge.source_kind, edge.source_name, edge.source_path), []).append(edge)

    for (source_kind, source_name, source_path), group in grouped.items():
        click.echo(
            click.style(f"{source_kind}/{source_name}", fg="bright_white") + f"  ({display_path(source_path, root)})"
        )
        for edge in group:
            marker = " " if edge.resolved else click.style("!", fg="red")
            # An annotated field is the common case and goes unmarked; any other way of finding an edge is named.
            via = "" if edge.via == "reference" else f"  [{edge.via}]"
            click.echo(f"  {marker} {edge.location} -> {edge.target_kind}/{edge.target_name}{via}")
