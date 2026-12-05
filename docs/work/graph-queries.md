# Querying the solution graph - Work

- Status: draft
- Last updated: 2026-12-05

## Overview

`strata graph` shows the cross-document references of a solution. It is the closest thing strata has to
a queryable model of the solution itself: what exists, and what points at what. Two readers want more
from it than it gives today:

- A person (or the VS Code Graph view) asking "what uses this artifact?", "which deployments does this
  version document affect?", "what does this deployment reach?".
- An AI asked to explain or change a solution. The schema export
  ([schema-export.md](../design/schema-export.md)) tells it what a document *can* contain. The
  graph is the other half: how the documents of this solution *actually* relate. Without it an AI has
  to read every file and guess the links.

"What is unreferenced?" is answered since `strata graph --unreferenced`
([unreferenced-documents.md](../design/unreferenced-documents.md)). The other questions are not, because the
edges are incomplete and there are no queries (see [Current state](#current-state)). This doc designs completing
the edges and querying them. Not in `docs/design/` because none of that is built.

## Current state

Verified against the source on 2026-12-05 (2.15.1).

- `strata graph [PATH]` is a flat command, not a group. It lists edges grouped by source document, in
  index order. On `config/`: 35 edges across 36 documents, none unresolved.
- Edges come only from fields annotated `References(kind)`, through `extract_references()` and
  `references_in()` (`graph_controller.build_reference_graph`). The same walk drives
  `validate_references` and the reachability behind `--unreferenced`, so they cannot drift. Since this doc was
  written, more fields carry `References()`: a deployment's `version` (one name or a list), a module service's
  `artifact`, a template's parameter sets, and an asset's integration. On `config/` the edges run from
  deployments (to deployments through `extends`, environments, versions, tenants, assets, a workspace and a
  provider), workspaces (to resources, a provider, a namespace, a DNS zone, an asset), namespaces (to modules),
  a module (to an artifact), a tenant (to an environment), an asset (to an integration) and the configuration.
- It is schema-only (`open_solution`, no `require_valid()`), always exits 0, and shows dangling
  references as `resolved: false` instead of failing.
- JSON: `data.edges[]` with `source_kind`, `source_name`, `source_path`, `location`, `target_kind`,
  `target_name`, `resolved`. The VS Code Graph view renders this and nothing else
  (`strataClient.ts` calls `strata graph [path]`; `graphViewProvider.ts` groups the edges by source).
- **`--unreferenced`** lists cleanup candidates instead of edges, as `data.unreferenced[]` (`kind`, `name`,
  `path`, `reason`): documents no deployable deployment reaches (`unreferenced`), partial bases nothing extends
  (`base_unused`), version documents no deployment lists (`version_unlisted`), and artifacts no deployment uses
  (`artifact_unreferenced`, only when the solution loads without errors; otherwise an info
  `graph_artifacts_skipped`). These are the sets `strata validate` reports. The Graph view does not show them.
- **Two walks the graph does not use yet** already find what its edges miss:
  - `document_reachability.reached_documents()` follows, from each deployable deployment, every reference edge,
    the resolved deployment's own fields (through `extends`) and every `${value:kind.name...}` token in a reached
    document. It is "what does deployment X reach", computed for `--unreferenced` but not exposed per deployment.
  - `artifact_usage.referenced_artifacts()` lists every document that names an artifact, with where:
    `variable:KEY` (a `store: artifact` variable), `token:KIND/NAME` (an `${artifact:NAME.FIELD}` token),
    `service:MODULE/SERVICE` (a module service's `artifact`) and `pin:VERSION` (a version document's
    `pins.artifacts`).
- The agent skill lists `strata graph [PATH]` and `--unreferenced` in its command table.

### Gaps

1. **Conditional references have no edge.** A field is a reference only when a sibling says so, or the name is
   inside a string, so it cannot carry `References()`. Each is validated by a dedicated check instead:
   - `store: artifact` variable `value` -> artifact (it is also what links a deployment to an artifact)
   - `${artifact:NAME.FIELD}` tokens -> artifact
   - `kind: version` pins, keyed by image (module service), chart (module), remote, artifact or asset name
     (`pins.images`, `pins.charts`, `pins.remotes`, `pins.artifacts`, `pins.assets`)
   - `${value:kind.name.path}` tokens in any string field
2. **Same-document references have no edge.** Step `depends_on`, a step's `provisioner`, and a
   provisioner's `depends_on` name things inside one document. Whether the graph should go below
   document granularity is open.
3. **Nodes with no edges are invisible in the edge listing.** `--unreferenced` now finds the documents nothing
   uses, for the kinds it judges, but the default output is still a list of edges: a consumer cannot tell a
   document with no references from one that does not exist without a second call.
4. **No queries.** The only filters are "every edge" and `--unreferenced`. There is no "who points at X", "what
   does X point at", or transitive closure, although the reach of a deployment is computed internally.
5. **Remote references are omitted** on purpose (a remote is a manifest entry, not a document).

## Current Design / Progress

Nothing of G1-G5 is built; `--unreferenced` took the place of G4's `--orphans`. Proposed decisions:

- **G1 - Edges carry how they were found.** Add `via` to `GraphEdge`: `reference` (an annotated field,
  today's edges), `store` (a `store: artifact` variable), `pin` (a version pin), `token` (a `${value:}` or
  `${artifact:}` token). Additive JSON: the Graph view keeps working, and can colour by `via`.
- **G2 - Conditional edges reuse the existing walks.** Edge building calls the lookups that already find these
  references, instead of a second walk, for the reason `graph_controller.py` already gives:
  `referenced_artifacts()` for every edge into an artifact (its `variable:`, `token:`, `service:` and `pin:`
  prefixes map to `store`, `token`, `reference` and `pin`), `check_version_pins` in `version_pins.py` for the
  pins of the other kinds, and the value-token walk `document_reachability` uses (`_value_token_targets()`)
  for `${value:}` tokens.
- **G3 - A derived edge from a deployment to what it reaches stays a query, not a stored edge.**
  Deployment -> environment -> artifact crosses `extends` and tenant defaults, which
  `resolve_deployment_chains()` already folds. Store direct edges only. "What does deployment X reach"
  is computed over them plus that resolution, as `reached_documents()` already does for every deployment at
  once; the query runs it for one.
- **G4 - Queries are flags on the existing command, not subcommands.** `strata graph` takes a
  positional `PATH` that the extension passes, so turning it into a group would break it. Add, all
  optional and combinable:
  - `--to kind[/name]`: edges pointing at it
  - `--from kind[/name]`: edges leaving it
  - `--depth N` with `--from`/`--to`: follow edges N levels (default 1)
  - `--via reference|store|pin|token`: restrict by edge type
  - `--unreferenced` (built) stays the way to find unused documents; it does not combine with the others.
- **G5 - Output gains nodes.** `data.nodes[]` (`kind`, `name`, `source_path`, `in`, `out` counts) beside
  `data.edges[]`, so a document with no edges is visible and a consumer does not have to infer the node set from
  edges. Additive.
- **G6 - Stays schema-only and exit 0.** A graph of what points at what is meaningful even when another
  document is broken, and an AI exploring a half-written solution needs it most then. Same contract as
  today, and as `--unreferenced`, which needs a clean solution only for its artifact part.
- **G7 - Deployment attributes and effective values are not graph facts.** `deploy list` (tenant,
  version, ring, filters), `deploy images` (the tag after a pin, where it came from) and `deploy status` (whether
  a deployment runs its pins) report attributes and derived values. See
  [effective-images.md](../design/effective-images.md). The graph answers relationships.
- **G8 - Subcommands (`graph nodes`, `graph edges`, `graph reach`) only with a deliberate break.** The
  positional `PATH` would become a subcommand name. The "before 2.0.0" window has passed (2.15.1), and commands
  are mixed today: `validate` and `graph` take a positional `PATH`, while `deploy list`, `render` and the other
  newer commands take `--path`. A route without a break: add `--path` to `graph` beside the positional, move the
  extension to it, and only then consider subcommands in a major release.

### For AI readers

- The JSON envelope is already the stable contract (`{ok, command, version, context, summary,
  diagnostics, data}`); the extension relies on it.
- `--to`/`--from`/`--depth` keep a query small, so a model asks "what uses artifact catalog" and gets a
  few edges instead of the whole graph.
- Absolute `source_path` values tie an edge to a file. Consider also emitting the path relative to the
  solution root, which is stable across machines and what an AI should quote. `--unreferenced`'s `path` is
  absolute too.
- The agent skill already lists `strata graph` and `--unreferenced`; the queries join that line when they are
  built.

## Related Decisions

- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md) - references are
  `(kind, meta.name)`, never paths
- [ADR-0019](../decisions/0019-version-pinning.md) - version pins
- [ADR-0026](../decisions/0026-pinnable-artifact-references.md) - `store: artifact`
- [ADR-0065](../decisions/0065-remove-version-spec-workspace-in-2-7.md) - `Version.spec.workspace` removed
- [unreferenced-documents.md](../design/unreferenced-documents.md) - `--unreferenced` and the reachability walk

## Remaining Work / Open Questions

### Implementation plan

- [ ] 1. `via` on `GraphEdge`, `reference` only; update the Graph view type and tests
- [ ] 2. Conditional edges: `store` and artifact `token` first, from `referenced_artifacts()` (it links
  deployments to artifacts), then `pin`, then `${value:}` `token`
- [ ] 3. `data.nodes[]` with in/out counts (unused documents: done, `--unreferenced`)
- [ ] 4. `--from`, `--to`, `--depth`, `--via`; `--from deployment/NAME` reach through `reached_documents()`
- [ ] 5. Graph view: colour or group by `via`, and show `--unreferenced`; no new CLI calls beyond that one
- [ ] 6. Docs and the agent skill: the queries, and `via` meanings
- [ ] 7. `--path` on `graph` beside the positional `PATH` (G8), and the extension moved to it

### Open questions

- Do same-document references (step `depends_on`) belong in the graph? It means nodes below document
  level, with ids like `workspace/main#step/plan`.
- `--depth` on a graph that crosses `extends`: follow the raw edge, or the resolved one? `reached_documents()`
  follows the resolved deployment; a raw `--depth` would follow `extends` as an edge.
- Group conversion (G8): in a major release after `--path`, or never?
- ~~Is `Version.spec.workspace` (a plain reference) enough, or should the "every referrer agrees" rule
  also appear as an edge?~~ Moot: the field was removed in 2.7 (ADR-0065).
- ~~Should `--orphans` ignore kinds that are roots by design (solution-level documents, a deployment
  nothing extends)?~~ Answered by `--unreferenced`: deployments are starting points, a partial base is judged as
  `base_unused`, and kinds bound by type rather than by name (`configuration`, `providerconfig`,
  `topologyconfig`, `attributeconfig`, `integration`) are not judged.

### Release fit

Completing the edges and adding queries is new, additive capability: a minor release. Steps 1 and 3 are small
and could go first; step 4's reach is mostly exposing `reached_documents()`.

## Changelog

- 2026-10-30: created. Findings from reading `graph_controller.py` and `graph_command.py`, and from the
  `deploy list` / `deploy images` discussion in [effective-images.md](../design/effective-images.md).
- 2026-12-05: brought up to date with 2.15.1. `--unreferenced` (built) replaces G4's `--orphans` and closes most
  of gap 3; more fields are annotated references (a deployment's versions, a module service's artifact, a
  template's parameter sets, an asset's integration); `${artifact:}` tokens join gap 1; G2 reuses
  `referenced_artifacts()` and G3 `reached_documents()`; G8's "before 2.0.0" window has passed, with `--path`
  proposed instead; the release fit no longer names rc2.
