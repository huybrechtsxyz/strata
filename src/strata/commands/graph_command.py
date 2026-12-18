#!/usr/bin/env python3
"""`strata graph` — what the documents of a solution reference, and which nothing uses.

A group (ADR-0069), one question per subcommand, each taking `--path` like the
other newer commands:

- `graph edges`: every cross-document reference, resolved or not; `--from`, `--to`, `--depth` and `--via`
  narrow it to a question ("what uses this artifact?").
- `graph reach`: what one deployment reaches, as `validate` judges reachability.
- `graph nodes`: every document, with how many edges leave it and point at it, and what a view groups it by
  (tenant, tenants, layers, labels, tags); `--edges` adds the edges, for a view that wants both in one call.
- `graph unreferenced`: the cleanup candidates (documents nothing uses).
- `graph rename`: the edits that rename a document and every reference to it; `--write` makes them.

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
from strata.controllers.document_reachability import Node, cleanup_candidates, reference_edges, tenants_reaching
from strata.controllers.document_rename import RenamePlan, apply_rename, plan_rename
from strata.controllers.graph_controller import GraphEdge, GraphNode, build_nodes, build_reference_graph
from strata.controllers.graph_query import Reached, parse_node_spec, query_edges, reach, spec_is_known
from strata.controllers.graph_spans import edge_spans, name_spans
from strata.controllers.semantic_checks import document_layers, path_convention_levels
from strata.controllers.solution_context import SolutionContext, open_solution
from strata.controllers.solution_controller import IndexEntry
from strata.models.common_models import PlatformKind
from strata.models.deployment_model import DeploymentModel
from strata.utils.diagnostics import Diagnostics
from strata.utils.errors import UsageError
from strata.utils.layout import display_path
from strata.utils.yaml_spans import Span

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
        subcommands = ", ".join(self.list_commands(ctx))
        if name is not None and name.startswith("-"):
            # `strata graph -o json`: the old flat form's options with no PATH (what a 2.15-era extension runs).
            raise click.UsageError(
                f"'strata graph [OPTIONS]' was replaced by 'strata graph edges [OPTIONS]': "
                f"run 'strata graph edges {' '.join(args)}'. Subcommands: {subcommands}.",
                ctx=ctx,
            )
        if name is not None and self.get_command(ctx, name) is None:
            raise click.UsageError(
                f"'strata graph PATH' was replaced by 'strata graph edges --path PATH': "
                f"run 'strata graph edges --path {name}'. Subcommands: {subcommands}.",
                ctx=ctx,
            )
        return super().resolve_command(ctx, args)


@click.group(
    "graph",
    cls=_GraphGroup,
    invoke_without_command=True,
    # An option of an old flat form (`-o json`, `--unreferenced -o json`) must reach `resolve_command()`, which names
    # the replacement, instead of stopping at "no such option" or "no such command".
    context_settings={"ignore_unknown_options": True},
)
@click.option("--unreferenced", is_flag=True, default=False, hidden=True)
@click.pass_context
def graph_command(ctx: click.Context, unreferenced: bool) -> None:
    """Show what the documents of the solution reference, and which nothing uses.

    \b
    strata graph edges         every cross-document reference, resolved or not
    strata graph nodes         every document, with its in/out edge counts
    strata graph reach NAME    what one deployment reaches
    strata graph unreferenced  the documents nothing uses (cleanup candidates)
    strata graph rename KIND/NAME NEW
                               rename a document and every reference to it
    """
    if unreferenced:  # with no subcommand; with one, `resolve_command()` has already said so
        raise click.UsageError(
            "'strata graph --unreferenced' was replaced by 'strata graph unreferenced [--path PATH]'.", ctx=ctx
        )
    if ctx.invoked_subcommand is None:
        # Bare `strata graph` listed every edge before ADR-0069: a script still running it must fail, not get help
        # text and exit 0.
        raise click.UsageError(
            f"'strata graph' needs a subcommand; the edge list it printed is now 'strata graph edges'. "
            f"Subcommands: {', '.join(graph_command.list_commands(ctx))}.",
            ctx=ctx,
        )


@graph_command.command("edges")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@click.option("--from", "from_text", metavar="KIND[/NAME]", default=None, help="Only the edges leaving it.")
@click.option("--to", "to_text", metavar="KIND[/NAME]", default=None, help="Only the edges pointing at it.")
@click.option(
    "--depth",
    type=click.IntRange(min=1),
    default=None,
    help="With --from or --to: follow the edges this many levels (default 1).",
)
@click.option(
    "--via",
    "via",
    type=click.Choice(["reference", "store", "token", "pin"]),
    multiple=True,
    help="Only edges found this way (repeatable).",
)
@click.option(
    "--spans",
    is_flag=True,
    default=False,
    help="JSON: give each edge the span of its reference in the source file (`span`), for an editor to link it.",
)
@output_option
@quiet_option
@verbose_option
def graph_edges(
    path: Path | None,
    from_text: str | None,
    to_text: str | None,
    depth: int | None,
    via: tuple[str, ...],
    spans: bool,
    output: str,
    quiet: bool,
    verbose: bool,
) -> None:
    """Show every cross-document reference in the solution.

    Walks up from --path (default: the current directory) to find the solution
    root, then lists every reference each document declares — which document
    it points at, and whether that target actually exists.

    \b
    --to artifact/api           what uses artifact api
    --from deployment/prd       what deployment prd names
    --from deployment/prd --depth 3
                                and what those name, three levels down
    --to module --via pin       every pin on a module

    With --spans, each JSON edge also has `span`: where the file names the
    target (1-based lines and columns, end exclusive, columns in UTF-16
    units), or null where it does not, such as a field inherited through
    extends.

    \b
    Exit codes:
      0  always — an unresolved reference is shown, not failed on; run
         `strata validate` for pass/fail
      2  not inside a solution, or bad arguments
      1  system failure
    """
    with command_run("graph edges", output=output, quiet=quiet, verbose=verbose) as run:
        from_spec = parse_node_spec(from_text) if from_text else None
        to_spec = parse_node_spec(to_text) if to_text else None
        querying = from_spec is not None or to_spec is not None
        if depth is not None and not querying:
            raise UsageError("--depth follows edges from --from or --to: give one of them.")
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        index = context.controller.index
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        # Phase 1 (schema) only — a graph of *what resolves to what* needs no
        # cross-document resolution pass of its own; `resolved` below is
        # computed directly against the index.
        edges = build_reference_graph(index, conditional=True)
        selected = query_edges(
            edges,
            from_spec=from_spec,
            to_spec=to_spec,
            depth=depth or 1,
            via=frozenset(via) if via else None,  # type: ignore[arg-type]  # Choice limits it to EdgeVia
        )
        run.step(f"found {len(selected)} reference(s) across {len(index)} document(s)")

        findings = Diagnostics()
        findings.extend(context.diagnostics)
        for spec in (from_spec, to_spec):
            if spec is not None and not spec_is_known(index, edges, spec):
                findings.info(
                    f"Nothing in the solution is '{spec}': no document, and no reference names it.",
                    code="graph_query_unmatched",
                    hint="Check the spelling; 'strata graph nodes' lists every document.",
                )

        if output == "console":
            _print_graph(
                [edge for edge, _level in selected],
                context.root,
                empty="(no edge matches)" if querying or via else None,
            )

        run.report(findings, root=context.root, document_count=len(index))
        if isinstance(run.reporter, JsonReporter):
            chosen = [edge for edge, _level in selected]
            places = edge_spans(chosen) if spans else None
            run.reporter.data = {
                "edges": [
                    _edge_row(
                        edge,
                        context.root,
                        level if querying else None,
                        with_span=places is not None,
                        place=places[position] if places else None,
                    )
                    for position, (edge, level) in enumerate(selected)
                ]
            }
        run.ok = True


@graph_command.command("reach")
@click.argument("deployment", metavar="DEPLOYMENT")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@output_option
@quiet_option
@verbose_option
def graph_reach(deployment: str, path: Path | None, output: str, quiet: bool, verbose: bool) -> None:
    """List what one deployment reaches: every document its deploy reads.

    DEPLOYMENT is a deployment's name (or deployment/NAME). The walk is the
    one 'strata validate' uses to judge document_unreferenced, for this one
    deployment: its resolved chain (extends and tenant defaults folded), the
    references of each document reached and their ${value:} tokens. A version
    pin is not followed (it does not deploy what it names); 'strata graph
    edges --from deployment/NAME --depth N' shows every edge, pins included.
    A partial deployment may be asked about too.

    \b
    Exit codes:
      0  always — a name nothing indexes is listed with resolved false
      2  not inside a solution, no such deployment, or bad arguments
      1  system failure
    """
    with command_run("graph reach", output=output, quiet=quiet, verbose=verbose) as run:
        name = deployment.removeprefix(f"{PlatformKind.DEPLOYMENT.value}/")
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        index = context.controller.index
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        try:
            reached = reach(index, name)
        except UsageError as exc:
            if context.ok:
                raise
            raise UsageError(f"{exc} Some documents did not load: run 'strata validate' to see why.") from exc
        run.step(f"deployment/{name} reaches {len(reached)} document(s)")
        if output == "console":
            _print_reached(reached, context.root)

        run.report(context.diagnostics, root=context.root, document_count=len(index))
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = {
                "deployment": name,
                "reached": [_reached_row(item, context.root) for item in reached],
            }
        run.ok = True


@graph_command.command("rename")
@click.argument("document", metavar="KIND/NAME")
@click.argument("new_name", metavar="NEW_NAME")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@click.option("--write", is_flag=True, default=False, help="Make the edits in the files. Without it, only list them.")
@output_option
@quiet_option
@verbose_option
def graph_rename(
    document: str, new_name: str, path: Path | None, write: bool, output: str, quiet: bool, verbose: bool
) -> None:
    """Rename a document and every reference to it.

    Changes the document's meta.name and every place the solution names it:
    a field, a store: artifact variable, the name inside a ${value:} or
    ${artifact:} token, a version pin's key. An images pin is left: its key
    is a service's name. Files are not moved.

    Without --write it lists the edits (JSON: data.edits, each with its file
    and span), for a review or an editor; with --write it makes them. It
    refuses, and changes nothing, when a reference is not written in a file
    (a name a template or a parameter set fills in), or when a document did
    not load: a rename that misses a reference breaks the solution.

    Other places the old name is written as a word (a parameter set value, a
    label, a comment) are listed, not changed.

    \b
    strata graph rename provider/azure-main azure-west
    strata graph rename artifact/api api-gateway --write

    \b
    Exit codes:
      0  the edits are listed, or made with --write
      3  the rename would miss a reference, or a document did not load
      2  not inside a solution, no such document, the new name taken or
         invalid, or bad arguments
      1  system failure
    """
    with command_run("graph rename", output=output, quiet=quiet, verbose=verbose) as run:
        spec = parse_node_spec(document)
        if spec.name is None:
            raise UsageError(f"'{document}': give the document as KIND/NAME, e.g. provider/azure-main.")
        context = open_solution(resolve_work_path(path))
        solution = context.controller.solution
        index = context.controller.index
        run.describe(solution=solution.meta.name if solution else "(unnamed)", root=context.root)

        plan = plan_rename(index, PlatformKind(spec.kind), spec.name, new_name)
        findings = Diagnostics()
        if context.controller.failed:
            findings.extend(context.diagnostics)
            findings.error(
                f"{len(context.controller.failed)} file(s) or document(s) did not load: a reference in them would be "
                "missed.",
                code="rename_solution_not_loaded",
                hint="Fix what 'strata validate' reports, then rename.",
            )
            plan.edits = []
        findings.extend(plan.diagnostics)

        written: list[str] = []
        if findings.ok and write:
            written = apply_rename(plan)
            run.step(f"renamed {spec.kind}/{spec.name} to {new_name} in {len(written)} file(s)")
        elif findings.ok:
            run.step(f"{len(plan.edits)} edit(s) in {len(plan.files)} file(s); --write makes them")
        if output == "console":
            _print_rename(plan, context.root, written=bool(written))

        run.report(findings, root=context.root, document_count=len(index))
        if isinstance(run.reporter, JsonReporter):
            run.reporter.data = _rename_data(plan, context.root, written)
        run.ok = findings.ok


def _rename_data(plan: RenamePlan, root: Path, written: list[str]) -> dict[str, Any]:
    return {
        "kind": plan.kind,
        "name": plan.name,
        "new_name": plan.new_name,
        "edits": [
            {
                "path": display_path(edit.path, root),
                "span": edit.span.as_dict(),
                "text": plan.new_name,
                "document": edit.document,
                "location": edit.location,
                "via": edit.via,
            }
            for edit in plan.edits
        ],
        "mentions": [
            {"path": display_path(mention.path, root), "span": mention.span.as_dict(), "line": mention.line}
            for mention in plan.mentions
        ],
        "written": [display_path(path, root) for path in written],
    }


def _print_rename(plan: RenamePlan, root: Path, *, written: bool) -> None:
    if not plan.edits:
        return
    click.echo(f"{plan.kind}/{plan.name} -> {plan.new_name}{'' if written else ' (not written: --write makes it)'}")
    for edit in plan.edits:
        place = f"{display_path(edit.path, root)}:{edit.span.line}:{edit.span.column}"
        click.echo(f"  {place:<50} {edit.document} {edit.location}")


@graph_command.command("nodes")
@click.option("--path", type=click.Path(file_okay=False, path_type=Path), default=None, help=_PATH_HELP)
@click.option(
    "--edges",
    "with_edges",
    is_flag=True,
    default=False,
    help="Also list every edge, as 'strata graph edges' does: both in one run.",
)
@click.option(
    "--spans",
    is_flag=True,
    default=False,
    help="JSON: give each node the span of its meta.name (`name_span`), and with --edges each edge its `span`.",
)
@output_option
@quiet_option
@verbose_option
def graph_nodes(path: Path | None, with_edges: bool, spans: bool, output: str, quiet: bool, verbose: bool) -> None:
    """List every document of the solution, with how many edges leave it and point at it.

    A document with no edge is listed too. The counts are over the edges
    'strata graph edges' shows, whatever way they were found (a field, a
    store: artifact variable, a token, a pin); a reference that does not
    resolve counts as going out, and is not a document of its own.

    The JSON rows also carry what a view groups a document by: its tenant,
    the tenants of the deployments that reach it, the layer segments its
    folder gives under the configuration's spec.paths, its labels and tags,
    whether it is partial, and why 'strata graph unreferenced' lists it.
    With --spans, each row also has `name_span`, where its meta.name value
    is in the file, and each edge `span`, as 'strata graph edges --spans'.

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

        edges = build_reference_graph(index, conditional=True)
        resolved, _ = resolve_deployment_chains(index)
        findings = Diagnostics()
        findings.extend(context.diagnostics)
        # One reference graph for both walks: who reaches each document, and what nothing reaches.
        reference_graph = reference_edges(index, resolved)
        candidates = _cleanup_candidates(context, resolved, findings, "graph nodes", reference_graph)
        nodes = build_nodes(
            index,
            edges,
            resolved=resolved,
            tenants=tenants_reaching(index, resolved, reference_graph),
            layers=document_layers(index, context.root, solution, resolved),
            unreferenced={(entry.ref.kind.value, entry.ref.name): reason for entry, reason in candidates},
        )
        run.step(f"found {len(nodes)} document(s)")

        if output == "console":
            _print_nodes(nodes, context.root)
            if with_edges:
                click.echo()
                _print_graph(edges, context.root)

        run.report(findings, root=context.root, document_count=len(index))
        if isinstance(run.reporter, JsonReporter):
            rows = [_node_row(node, context.root) for node in nodes]
            if spans:
                for row, place in zip(rows, name_spans(nodes), strict=True):
                    row["name_span"] = place.as_dict() if place else None
            data: dict[str, Any] = {"nodes": rows, "conventions": path_convention_levels(index)}
            if with_edges:
                places = edge_spans(edges) if spans else None
                data["edges"] = [
                    _edge_row(
                        edge, context.root, with_span=places is not None, place=places[position] if places else None
                    )
                    for position, edge in enumerate(edges)
                ]
            run.reporter.data = data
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
        # aside, `_cleanup_candidates()`).
        resolved, _ = resolve_deployment_chains(context.controller.index)
        findings = Diagnostics()
        findings.extend(context.diagnostics)
        candidates = _cleanup_candidates(context, resolved, findings, "graph unreferenced")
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


def _cleanup_candidates(
    context: SolutionContext,
    resolved: dict[str, DeploymentModel],
    findings: Diagnostics,
    command: str,
    edges: dict[Node, set[Node]] | None = None,
) -> list[tuple[IndexEntry, str]]:
    """`(entry, reason)` for every document nothing uses, sorted: `cleanup_candidates()` plus the artifacts nothing
    names. Those are read through the deployments' effective images, which needs a solution that loaded cleanly (a
    staged artifact is left out); when they cannot be judged, `findings` says so, since an empty artifact part must
    not read as "no unused artifact". `command` is the one that ran, for the hint; `edges` the reference graph,
    when the caller already built it."""
    index = context.controller.index
    candidates = cleanup_candidates(index, resolved, edges)
    if context.ok:
        for name in unreferenced_artifacts(context):
            artifact = index.get(PlatformKind.ARTIFACT, name)
            if artifact is not None:
                candidates.append((artifact, "artifact_unreferenced"))
    elif index.names_of(PlatformKind.ARTIFACT):
        findings.info(
            f"{'Unused artifacts are not marked' if command == 'graph nodes' else 'Artifacts are not listed'}: "
            "whether a deployment uses one is read through its effective images, "
            "which needs a solution that loads without errors.",
            code="graph_artifacts_skipped",
            hint=f"Fix the errors above, then run 'strata {command}' again.",
        )
    return sorted(candidates, key=lambda item: (item[0].ref.kind.value, item[0].ref.name))


def _edge_row(
    edge: GraphEdge, root: Path, level: int | None = None, *, with_span: bool = False, place: Span | None = None
) -> dict[str, Any]:
    """An edge for JSON: `GraphEdge` plus `path`, the source file relative to the solution root (absolute when it is
    outside it), the one to quote; `source_path` stays absolute. With `--from` or `--to`, `depth`: the level the
    walk found it at (1: touching the document asked about). With `--spans`, `span`: where the file names the target,
    or `None`."""
    row = asdict(edge)
    row["path"] = display_path(edge.source_path, root)
    if level is not None:
        row["depth"] = level
    if with_span:
        row["span"] = place.as_dict() if place is not None else None
    return row


def _reached_row(item: Reached, root: Path) -> dict[str, Any]:
    """A reached document for JSON. `resolved: false` is a name nothing indexes; it has no `path`."""
    source = str(item.entry.source) if item.entry is not None else None
    return {
        "kind": item.kind,
        "name": item.name,
        "path": display_path(source, root) if source else None,
        "source_path": source,
        "resolved": item.entry is not None,
    }


def _print_reached(reached: list[Reached], root: Path) -> None:
    """One line per reached document, a name nothing indexes marked with a red `!`."""
    if not reached:
        click.echo("  (it reaches no other document)")
        return
    for item in reached:
        if item.entry is None:
            click.echo(f"{click.style('!', fg='red')} {item.kind}/{item.name}  (not found)")
        else:
            click.echo(f"  {item.kind}/{item.name}  ({display_path(str(item.entry.source), root)})")


def _node_row(node: GraphNode, root: Path) -> dict[str, Any]:
    """A node for JSON: `kind`, `name`, `path` (relative, the one to quote), `source_path`, `in`, `out`, and what a
    view groups it by: `tenant`, `tenants`, `partial`, `layers` (`{"follows", "segments"}` or `None`), `labels`,
    `tags`, `unreferenced` (docs/design/graph-command.md, Nodes). Every key always present."""
    return {
        "kind": node.kind,
        "name": node.name,
        "path": display_path(node.source_path, root),
        "source_path": node.source_path,
        "in": node.in_count,
        "out": node.out_count,
        "tenant": node.tenant,
        "tenants": list(node.tenants),
        "partial": node.partial,
        "layers": {"follows": node.layers[0], "segments": node.layers[1]} if node.layers else None,
        "labels": node.labels,
        "tags": node.tags,
        "unreferenced": node.unreferenced,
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


def _print_graph(edges: list[GraphEdge], root: Path, *, empty: str | None = None) -> None:
    """Render edges grouped by the document that declared them.

    Mirrors `format_console()`'s own grouping convention (one header per
    source, findings indented beneath it) rather than inventing a second
    layout for the same kind of report.
    """
    if not edges:
        click.echo(f"  {empty or '(no cross-document references found)'}")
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
