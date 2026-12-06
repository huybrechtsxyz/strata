# Querying the solution graph - Work

- Status: draft
- Last updated: 2026-12-06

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

- Since plan step 2 (2026-12-06), `strata graph` is a group: `graph edges [--path PATH]` lists edges grouped by
  source document, in index order, and `graph unreferenced` is the former `--unreferenced`. Before, it was the flat
  `strata graph [PATH]`; the rest of this section describes the edges as they were before step 4. On `config/`: 35 edges across 36
  documents, none unresolved; 43 since step 4 added the conditional edges.
- Edges come only from fields annotated `References(kind)`, through `extract_references()` and
  `references_in()` (`graph_controller.build_reference_graph`), read off each document's *indexed* model. For an
  environment or a tenant that model is already resolved, and resolution drops `extends`; since 2026-12-06 that
  field is read from the document as written (gap 6, fixed). The same walk drives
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

1. ~~**Conditional references have no edge.**~~ Drawn since plan step 4 (2026-12-06), `via` `store`, `token` or
   `pin` (`conditional_references.py`). A field is a reference only when a sibling says so, or the name is
   inside a string, so it cannot carry `References()`. Each is validated by a dedicated check:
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
6. ~~**An environment's or tenant's `extends` has no edge.**~~ Fixed 2026-12-06 (plan step 1).
   `build_reference_graph()` read the indexed model, which for these kinds is the resolved one, without `extends`:
   an environment `prd` that `extends: base` gave "found 0 reference(s) across 2 document(s)". Parameter sets were
   suspected too, but resolution keeps `meta.params` (a test now guards it). The graph now reads a field from
   `entry.written` when the resolved document names nothing in it, and every other field from the resolved
   document: a template keeps fields such as a tenant's `environments` untyped as written, so only the resolved
   document names their targets. Because reachability reads the same edges, a non-partial environment that only a
   reached environment extends is now reached; `strata validate` used to report it as `document_unreferenced`.

## Current Design / Progress

Nothing proposed below is built; `--unreferenced` took the place of G4's `--orphans`. G8 is decided
(ADR-0069); the rest are proposed:

- **G1 - Edges carry how they were found.** Add `via` to `GraphEdge`: `reference` (an annotated field,
  today's edges), `store` (a `store: artifact` variable), `pin` (a version pin), `token` (a `${value:}` or
  `${artifact:}` token). Additive JSON: the Graph view keeps working, and can colour by `via`.
- **G2 - Conditional edges come from the existing walks, extended to say where.** One walk per kind of
  reference, shared by the graph and today's callers, for the reason `graph_controller.py` already gives. As they
  stand the walks lose what an edge needs (verified 2026-12-06):
  - `referenced_artifacts()` reports a `store: artifact` variable as `variable:KEY`, without the document that
    declares it, and a token as `token:KIND/NAME`, without its location.
  - `_value_token_targets()` returns targets only, with no location.
  - `check_version_pins()` returns diagnostics, not targets. Pins are read from `pins.iter_pins()` instead.

  So each walk is extended to yield `(source document, location, target)`, and its current callers
  (`--unreferenced`, `artifact_unused`, reachability) take what they need from that. Mapping: a `store: artifact`
  variable is `store`, an `${artifact:}` or `${value:}` token is `token`, a pin is `pin`; a module service's
  `artifact` is already an annotated field (`reference`). Pin targets: `images` to the module that runs the
  service, `charts` to the module, `artifacts` and `assets` to that document; `remotes` stay omitted (gap 5).
  The new edges are read from the document as written, except where a template leaves a field untyped (as the
  gap 6 fix does).
- **G3 - A derived edge from a deployment to what it reaches stays a query, not a stored edge.**
  Deployment -> environment -> artifact crosses `extends` and tenant defaults, which
  `resolve_deployment_chains()` already folds. Store direct edges only. "What does deployment X reach"
  is computed over them plus that resolution, as `reached_documents()` already does for every deployment at
  once; the query runs it for one.
- **G4 - Queries are flags on `graph edges`.** All optional and combinable:
  - `--to kind[/name]`: edges pointing at it
  - `--from kind[/name]`: edges leaving it
  - `--depth N` with `--from`/`--to`: follow edges N levels (default 1)
  - `--via reference|store|pin|token`: restrict by edge type
  Finding unused documents is `graph unreferenced` (today's `--unreferenced`, G8); it takes none of these.
- **G5 - Nodes are their own subcommand.** `graph nodes` returns `data.nodes[]` (`kind`, `name`, `path`,
  `source_path`, `in`, `out`), so a document with no edges is visible and a consumer does not have to infer the
  node set from edges. `graph edges` returns only `data.edges[]`; one question per subcommand is the point of G8.
  Counts are over every edge, whatever `via`; a dangling target is not a node (it shows as an edge with
  `resolved: false`).
- **G6 - Stays schema-only and exit 0.** A graph of what points at what is meaningful even when another
  document is broken, and an AI exploring a half-written solution needs it most then. Same contract as
  today, and as `--unreferenced`, which needs a clean solution only for its artifact part.
- **G7 - Deployment attributes and effective values are not graph facts.** `deploy list` (tenant,
  version, ring, filters), `deploy images` (the tag after a pin, where it came from) and `deploy status` (whether
  a deployment runs its pins) report attributes and derived values. See
  [effective-images.md](../design/effective-images.md). The graph answers relationships. The same holds for
  asking for one value ("what is `API_IMAGE_TAG` for this deployment?"): that is `strata values get` on a
  deployment, which resolves layering, tokens and stores. The graph can say *which* documents feed a value
  (`graph edges --to`), not what it resolves to. A general query language over documents and their values (in the
  style of a GraphQL API) would be a different feature, not an extension of this one.
- **G8 - `strata graph` becomes a group, and the break is accepted (decided 2026-12-06).** Subcommands, each
  taking `--path` like `deploy list`, `render` and the other newer commands:
  - `graph edges`: today's edge listing, with the G4 queries
  - `graph nodes`: every document with its in/out counts (G5)
  - `graph reach deployment/NAME`: what one deployment reaches, through `reached_documents()` (G3)
  - `graph unreferenced`: today's `--unreferenced`, same output

  Bare `strata graph` shows the group's help; it does not default to `edges`, so a script that still passes a path
  fails visibly instead of being reinterpreted. `strata graph [PATH]` and `strata graph --unreferenced` stop
  working: the positional `PATH` would be read as a
  subcommand name, so there is no transition through a release that accepts both. The VS Code extension
  (`strataClient.ts`) and the agent skill move in the same release. This follows the precedent of ADR-0065: strata
  has two users, both reachable directly, so a break ships in a minor release with an ADR and a clear error rather
  than waiting for 3.0. Two consequences the precedent does not cover (both in ADR-0069 too):
  - The extension is versioned on its own (2.0.0) and runs whatever `strata` is on PATH, so a new extension can
    meet an old CLI and the reverse. It asks `graph edges` and, when the envelope's `command` is `graph` (an old
    CLI that read `edges` as its `PATH`), asks the old `graph PATH` instead. Built in step 2.
  - The agent skill is a template copied into each solution's repo (`templates/agent/strata/SKILL.md`). Copies
    already installed keep naming `graph PATH` until they are refreshed; the release notes say how.

  Recorded in
  [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md).
- **G9 - `graph reach deployment/NAME`.** `walk_references(index, reference_edges(index, resolved), [node])`:
  what `reached_documents()` does for every deployable deployment, for one. Its output lists reached documents
  with `resolved` (the walk also returns names nothing indexes, which a reader must be able to tell apart) and is
  allowed for any deployment, partial or without a workspace, since asking what a base reaches is a fair question.
- **G10 - Paths relative to the solution root.** Every node, edge and `unreferenced` row gains `path`, relative to
  the solution root (absolute only for a file outside it), beside the absolute `source_path`. Stable across
  machines and what an AI should quote. Decided now because the output breaks anyway (G8).

### Examples on `config/`

Every example is real output (the nodes abridged).

**The gap, as it was before step 4.** `artifact/example-api` is used three times, but `strata graph` had no edge
into it:

```yaml
# environments/prd.yaml - a store: artifact variable (gap 1)
- key: API_IMAGE_TAG
  store: artifact
  value: example-api
# workspaces/main.yaml - an ${artifact:} token (gap 1)
custom:
  api_image: ${artifact:example-api.image_ref}
# versions/prd.yaml - a version pin (gap 1)
pins:
  artifacts:
    example-api: 1.4.2
```

The only artifact edge came from an annotated field: `module/portainer spec.services.0.artifact ->
artifact/portainer`. Since step 4, `strata graph edges --path config` draws all three (real output, in among the
other edges):

```text
workspace/main  (workspaces/main.yaml)
    spec.custom.api_image -> artifact/example-api  [token]
version/prd  (versions/prd.yaml)
    spec.pins.images.db -> module/authentik  [pin]
    spec.pins.charts.authentik -> module/authentik  [pin]
    spec.pins.artifacts.example-api -> artifact/example-api  [pin]
    spec.pins.artifacts.portainer -> artifact/portainer  [pin]
    spec.pins.assets.contoso-api -> asset/contoso-api  [pin]
environment/contoso-env  (environments/contoso-env.yaml)
    spec.variables.0.value -> tenant/contoso  [token]
environment/prd  (environments/prd.yaml)
    spec.variables.2.value -> artifact/example-api  [store]
```

`graph unreferenced` counts `example-api` as used through `referenced_artifacts()`, which now reads the same walks.

**"What uses this artifact?"** (G1, G2, G4):

```text
$ strata graph edges --path config --to artifact/example-api
workspace/main  (workspaces/main.yaml)
    spec.custom.api_image -> artifact/example-api  [token]
version/prd  (versions/prd.yaml)
    spec.pins.artifacts.example-api -> artifact/example-api  [pin]
environment/prd  (environments/prd.yaml)
    spec.variables.2.value -> artifact/example-api  [store]
```

The edges keep the order `graph edges` lists them in (discovery order), level by level. JSON rows gain `depth`,
the level each edge was found at, whenever `--from` or `--to` is given.

**"What does this deployment reach?"** (G3, G4). With `--depth 2`, the edges of what it points at are followed too:

```text
$ strata graph edges --path config --from deployment/prd-contoso-deployment --depth 2
deployment/prd-contoso-deployment  (deployments/prd-contoso.yaml)
    spec.extends -> deployment/deploy-base
    spec.environments.0 -> environment/prd
    spec.tenant -> tenant/contoso
    spec.version.0 -> version/platform
    spec.version.1 -> version/prd
    spec.assets.0.asset -> asset/contoso-api
version/prd  (versions/prd.yaml)
    spec.pins.images.db -> module/authentik  [pin]
    spec.pins.charts.authentik -> module/authentik  [pin]
    spec.pins.artifacts.example-api -> artifact/example-api  [pin]
    spec.pins.artifacts.portainer -> artifact/portainer  [pin]
    spec.pins.assets.contoso-api -> asset/contoso-api  [pin]
environment/prd  (environments/prd.yaml)
    spec.variables.2.value -> artifact/example-api  [store]
deployment/deploy-base  (deployments/base.yaml)
    spec.workspace -> workspace/main
tenant/contoso  (customers/contoso.yaml)
    spec.environments.0 -> environment/contoso-env
asset/contoso-api  (assets/contoso-api.yaml)
    spec.location.integration -> integration/git-customers
```

`version/platform` has no line of its own: its only pin names the `infra` remote, which is not a document (gap 5).
Without `--depth`, only the first block is shown. `--via reference` leaves out the pins and the `store` edge, and
the walk follows only what is left.

**"Everything this deployment deploys"** (G3, G9). The same walk without a depth limit, but over the resolved
deployment and without pins, is `graph reach`: `reached_documents()` for this one deployment, the walk `validate`
judges `document_unreferenced` by:

```text
$ strata graph reach prd-contoso-deployment --path config
  artifact/portainer  (artifacts/portainer.yaml)
  asset/api-default  (assets/api-default.yaml)
  asset/contoso-api  (assets/contoso-api.yaml)
  deployment/deploy-base  (deployments/base.yaml)
  ...
  version/prd  (versions/prd.yaml)
  workspace/main  (workspaces/main.yaml)
```

20 documents. `artifact/example-api` is not among them: reachability does not follow a `store` variable or a pin
(an artifact's use is judged separately, by `referenced_artifacts()`). Everything past depth 2 is: the workspace's
namespaces, modules, resources and assets (`asset/api-default`, from `workspace/main`). A name nothing indexes is
listed with a red `!` (`resolved: false` in JSON).

**A `${value:}` token** (G1). `environments/contoso-env.yaml` holds `value: "${value:tenant.contoso.meta.name}"`,
which becomes:

```text
environment/contoso-env  (environments/contoso-env.yaml)
    spec.variables.0.value -> tenant/contoso  [token]
```

**The JSON** (G1, G5). Each edge (`graph edges`) carries `via`, and `data.nodes[]` (`graph nodes`) lists every
document, including those with no edges. The two come from separate commands; they are shown together here:

```json
{
  "data": {
    "edges": [
      {
        "source_kind": "environment", "source_name": "prd", "source_path": "E:/.../config/environments/prd.yaml",
        "location": "spec.variables.2.value",
        "target_kind": "artifact", "target_name": "example-api",
        "resolved": true, "via": "store"
      }
    ],
    "nodes": [
      { "kind": "artifact", "name": "example-api", "path": "artifacts/example-api.yaml",
        "source_path": "E:/.../config/artifacts/example-api.yaml", "in": 3, "out": 0 },
      { "kind": "providerconfig", "name": "azure", "path": "registries/azure.yaml",
        "source_path": "E:/.../config/registries/azure.yaml", "in": 1, "out": 0 }
    ]
  }
}
```

An AI asked "can I delete `artifact/example-api`?" reads `in: 3` and the three edges, and needs no other file. On
the console, `strata graph nodes --path config` prints one line per document (real output, abridged and with the name column narrowed):

```text
  artifact/example-api            in   3  out   0  (artifacts/example-api.yaml)
  deployment/deploy-base          in   4  out   1  (deployments/base.yaml)
  integration/terraform           in   0  out   0  (integrations/terraform.yaml)
  workspace/main                  in   1  out   9  (workspaces/main.yaml)
```

`in 0` is not "unused": a deployment is a starting point, and kinds bound by type (`integration`,
`attributeconfig`) are never named. `graph unreferenced` is the cleanup question.

### For AI readers

- The JSON envelope is already the stable contract (`{ok, command, version, context, summary,
  diagnostics, data}`); the extension relies on it.
- `--to`/`--from`/`--depth` keep a query small, so a model asks "what uses artifact catalog" and gets a
  few edges instead of the whole graph. `graph reach` answers "what does this deployment deploy" in one call.
- Absolute `source_path` values tie an edge to a file; `path` (G10) is the one an AI should quote.
- The agent skill already lists `strata graph` and `--unreferenced`; the queries join that line when they are
  built.

## Related Decisions

- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md) - references are
  `(kind, meta.name)`, never paths
- [ADR-0019](../decisions/0019-version-pinning.md) - version pins
- [ADR-0026](../decisions/0026-pinnable-artifact-references.md) - `store: artifact`
- [ADR-0065](../decisions/0065-remove-version-spec-workspace-in-2-7.md) - `Version.spec.workspace` removed
- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) - `strata graph` becomes a command group
- [unreferenced-documents.md](../design/unreferenced-documents.md) - `--unreferenced` and the reachability walk

## Remaining Work / Open Questions

### Implementation plan

Reordered 2026-12-06: the conversion comes before anything that adds to the command, so nothing is built on
the old command and moved.

- [x] 1. Gap 6 fix: read a resolved environment's or tenant's `extends` as written, so the edge appears. A bug
  fix that can ship on its own, before the conversion (2026-12-06)
- [x] 2. The group conversion (G8, ADR-0069): `graph edges` and `graph unreferenced` with `--path`, a clear
  error naming the replacement for the old `graph PATH` and `--unreferenced` forms, `path` (G10) on every row,
  the extension's fallback for an old CLI, and the agent skill (2026-12-06). `nodes` and `reach` join the group
  with their own steps (5, 6) rather than as empty subcommands now
- [x] 3. `via` on `GraphEdge`, `reference` only; the Graph view type and tests (2026-12-06). The console tags an
  edge only when `via` is not `reference`; the Graph view does not use `via` yet (step 7)
- [x] 4. The walks yield `(source, location, target)` (G2), their current callers adapted; then the edges:
  `store`, artifact and `${value:}` `token`, `pin` (2026-12-06). One module, `conditional_references.py`;
  `referenced_artifacts()` and reachability's `${value:}` targets read it. The edges are opt-in
  (`build_reference_graph(conditional=True)`, which `graph edges` passes): reachability keeps to annotated edges,
  since a pin does not deploy what it names, so `validate` and `graph unreferenced` are unchanged. Read from the
  document as written; a name still holding `${...}` (a template's value before its parameter sets fill it in) is
  left out, and an `images` pin no module runs draws nothing (`stale_pin` reports it)
- [x] 5. `graph nodes` with in/out counts (G5) (2026-12-06). `build_nodes()` counts over the edges `graph edges`
  draws (`conditional=True`), each occurrence once; sorted by kind and name; the console dims a node with `in 0`
- [x] 6. `--from`, `--to`, `--depth`, `--via` on `graph edges` (G4); `graph reach` (G9) (2026-12-06). One module,
  `graph_query.py`. `--via` filters before the walk; a walk expands each document once (a cycle ends) and follows
  only resolved targets; `--from` with `--to` selects the edges between them, depth 1 only. An unknown kind is a
  usage error; a spec nothing matches (no document, no edge target) is the information `graph_query_unmatched`.
  `graph reach NAME` takes a name or `deployment/NAME`, any deployment (partial included); an unknown one exits 2,
  naming the deployments, and points at `strata validate` when documents did not load
- [x] 7. Graph view: colour or group by `via`, and show `graph unreferenced` (2026-12-06). Coloured and tagged, not
  grouped: an edge found as `store`, `token` or `pin` gets its own icon, colour and tag, and a tooltip saying what
  it means; a `reference` edge looks as before. An **Unreferenced** group at the top lists `graph unreferenced`'s
  rows with the CLI's reason text, opening the file. `strataClient.unreferenced()` falls back to `graph
  --unreferenced` for an old CLI as `graph()` does; when the list cannot be had, the group is left out rather than
  shown empty
- [ ] 8. Docs, release notes (how to refresh an installed agent skill) and the agent skill: the subcommands, the
  queries, and `via` meanings

### Open questions

- Do same-document references (step `depends_on`) belong in the graph? It means nodes below document
  level, with ids like `workspace/main#step/plan`.
- ~~`--depth` on a graph that crosses `extends`: follow the raw edge, or the resolved one?~~ Both, through two
  subcommands: `graph edges --depth` follows the edges as written, `extends` included as an edge;
  `graph reach` follows the resolved deployment (`extends` and tenant defaults folded), as `reached_documents()`
  does. `edges --from --depth` stays the generic form for any kind; `reach` is for deployments only.
- ~~What does bare `strata graph` do after the group conversion?~~ Shows help (G8).
- ~~Is `Version.spec.workspace` (a plain reference) enough, or should the "every referrer agrees" rule
  also appear as an edge?~~ Moot: the field was removed in 2.7 (ADR-0065).
- ~~Should `--orphans` ignore kinds that are roots by design (solution-level documents, a deployment
  nothing extends)?~~ Answered by `--unreferenced`: deployments are starting points, a partial base is judged as
  `base_unused`, and kinds bound by type rather than by name (`configuration`, `providerconfig`,
  `topologyconfig`, `attributeconfig`, `integration`) are not judged.

### Release fit

Step 1 is a bug fix for a patch release. The group conversion (step 2) is a breaking change, accepted for a
minor release on the ADR-0065 precedent: the extension (with its version check) and the agent skill ship with
it. Steps 3-8 are additive on top and can follow in the same or later minor releases. Step 4 is the largest:
it changes walks that `validate` and `--unreferenced` rely on.

## Changelog

- 2026-10-30: created. Findings from reading `graph_controller.py` and `graph_command.py`, and from the
  `deploy list` / `deploy images` discussion in [effective-images.md](../design/effective-images.md).
- 2026-12-05: brought up to date with 2.15.1. `--unreferenced` (built) replaces G4's `--orphans` and closes most
  of gap 3; more fields are annotated references (a deployment's versions, a module service's artifact, a
  template's parameter sets, an asset's integration); `${artifact:}` tokens join gap 1; G2 reuses
  `referenced_artifacts()` and G3 `reached_documents()`; G8's "before 2.0.0" window has passed, with `--path`
  proposed instead; the release fit no longer names rc2.
- 2026-12-05: examples on `config/` added: today's gap, `--to`, `--from --depth`, a `${value:}` token, the JSON.
- 2026-12-06: G8 decided: `strata graph` becomes a group (`edges`, `nodes`, `reach`, `unreferenced`) with
  `--path`, breaking `graph PATH` and `--unreferenced` in a minor release on the ADR-0065 precedent. G4's flags
  move to `graph edges`; the examples, plan step 7 and release fit follow; the G8 open question is closed.
- 2026-12-06: `--depth` answered (`edges` raw, `reach` resolved); bare `strata graph` shows help; G7 notes that
  asking for one value is `values get`, not a graph query.
- 2026-12-06: review against the code. New gap 6 (environment and tenant `extends` and parameter sets have no
  edge, verified). G2 rewritten: the walks lose the source document or location and are extended, not just
  called. G5 reconciled with G8 (`graph nodes` separate). New G9 (`graph reach`) and G10 (relative `path`). G8
  gains the extension/CLI version mismatch and the installed agent-skill copies. Plan reordered: gap 6 fix, then
  the conversion, then the additions.
- 2026-12-06: plan step 1 built: gap 6 fixed (`extends` only; parameter sets were never lost). Reachability
  follows the new edge, which ends a false `document_unreferenced` on a full environment used only as a base.
- 2026-12-06: plan step 2 built: `strata graph` is a group with `edges` and `unreferenced` (`nodes` and `reach`
  join in steps 5 and 6), `--path`, `path` on every JSON row, old forms exit 2 naming the replacement, the
  extension's fallback recognises an old CLI from the envelope's `command`, and the agent skill names the new
  commands.
- 2026-12-06: plan step 3 built: `GraphEdge.via` (`EdgeVia`: `reference`, `store`, `pin`, `token`), always
  `reference` until step 4; JSON carries it, the console tags only the other kinds, the extension's type has it.
- 2026-12-06: plan step 4 built: gap 1 closed. `conditional_references.py` walks `store`, `token` and `pin`
  references with their locations; `referenced_artifacts()` and reachability read it; `graph edges` draws them
  (`config/`: 35 to 43 edges). Reachability still follows annotated edges only.
- 2026-12-06: plan step 5 built: `graph nodes` (`build_nodes()`), every document with `in`/`out` over the edges
  `graph edges` draws; the nodes example is real output.
- 2026-12-06: plan step 6 built: `graph edges --from/--to/--depth/--via` and `graph reach` (`graph_query.py`); the
  `--to`, `--from --depth` and `reach` examples are real output.
- 2026-12-06: plan step 7 built: the Graph view tags and colours edges by `via` and shows an **Unreferenced** group
  from `graph unreferenced`.
