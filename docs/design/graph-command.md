# `strata graph` — Design

- Status: current
- Last updated: 2026-12-06

## Overview

`strata graph` shows how the documents of a solution relate: which document names which, and how. It is the closest
thing strata has to a queryable model of the solution itself. Three readers use it:

- A person asking "what uses this artifact?", "what does this deployment deploy?" or "can I delete this?".
- The VS Code Graph view, which draws the edges and the documents nothing uses.
- An AI asked to explain or change a solution. The schema export ([schema-export.md](schema-export.md)) tells it
  what a document *can* contain; the graph tells it how the documents of this solution *actually* relate, without
  reading every file and guessing the links.

It answers relationships, not values (see [Not covered](#not-covered)).

## Subcommands

`strata graph` is a command group ([ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md)), one
question per subcommand. Each takes `--path` (where to start looking for the solution) and `--output json`.

| Command                         | Answers                                                        | JSON                |
| ------------------------------- | -------------------------------------------------------------- | ------------------- |
| `graph edges`                   | What names what: every cross-document reference, or a query     | `data.edges[]`      |
| `graph nodes`                   | Every document, with how many edges leave it and point at it    | `data.nodes[]`      |
| `graph reach DEPLOYMENT`        | Everything one deployment deploys                               | `data.reached[]`    |
| `graph unreferenced`            | The documents nothing uses (cleanup candidates)                 | `data.unreferenced[]` |

The flat forms it replaced fail with exit 2 and a message naming the command to run instead: `strata graph PATH`
(now `graph edges --path PATH`), `strata graph -o json` (now `graph edges -o json`), `strata graph --unreferenced`
(now `graph unreferenced`), and bare `strata graph`, which listed every edge and now names `graph edges` and the
subcommands. Bare `strata graph` does not show help and exit 0: a script that used to get the edge list would take
that for success. `strata graph --help` shows the subcommands.

All four are schema-only: they open the solution without `require_valid()` and resolve no more than they need. A
graph of what points at what is meaningful even when another document is broken, and an AI exploring a
half-written solution needs it most then. They exit 0 whatever they find (an unresolved reference is shown, not
failed on; `strata validate` is the pass/fail), and 2 for a bad argument or outside a solution.

Every JSON row that names a file carries `path`, relative to the solution root (absolute only for a file outside
it), beside the absolute `source_path`. `path` is stable across machines and is the one to quote.

## Edges

`graph_controller.build_reference_graph()` builds them; `strata validate`'s reference checks and the reachability
walk read the same functions, so they cannot drift. An edge is `source_kind`, `source_name`, `source_path`,
`location` (a dotted path in the source document, such as `spec.variables.2.value`), `target_kind`, `target_name`,
`resolved` (whether a document of that kind and name is indexed) and `via`, how it was found:

| `via`       | Found in                                                                                     | Console tag |
| ----------- | -------------------------------------------------------------------------------------------- | ----------- |
| `reference` | A field annotated `References(kind)`, which always names a document                          | (none)      |
| `store`     | A `store: artifact` variable's `value`, naming an artifact                                   | `[store]`   |
| `token`     | An `${artifact:NAME.FIELD}` token (to the artifact) or a `${value:KIND.NAME.PATH}` token      | `[token]`   |
| `pin`       | A version document's pin: `charts` to the module, `images` to every module that runs the service, `artifacts` and `assets` to that document | `[pin]` |

The `reference` edges come from `extract_references()` and `references_in()` over each document's indexed model.
An environment or tenant is indexed resolved, and resolution drops `extends`; a field the resolved document leaves
empty is read from the document as written (`IndexEntry.written`), so the edge to its base is drawn. Every other
field comes from the resolved document, because a template keeps fields such as a tenant's `environments` untyped
as written and names their targets only once its parameter sets fill them in.

The other three come from `conditional_references.py`: one walk per kind of reference, each yielding where it found
the name. `artifact_usage.referenced_artifacts()` and the reachability walk read the same walks. They read the
document as written. A `store: artifact` value that still holds `${param:...}` (a template's value before its
parameter sets fill it in) is read from the resolved document instead, at the same variable (matched by `key`, since
an `extends` merge can reorder the list), so the edge names the artifact a deployment would use; the edge keeps the
location as written. A token cannot nest a `${param:}`, so no other name is templated. An `images` pin no module
runs draws nothing (`stale_pin` reports it).
A `${value:}` token may name a kind strata does not know; the edge is drawn, unresolved.

`build_reference_graph()` draws them only when asked (`conditional=True`, which every `graph` subcommand passes).
Reachability reads the `reference` edges alone: a pin does not deploy what it names, and reachability follows
`${value:}` tokens itself.

Remote references (a `RemoteReference`, which names an entry in the solution manifest) and `remotes` pins are not
drawn: a remote is not a document in this graph.

### Queries

`graph edges` takes four optional flags that narrow it to a question:

- `--to KIND[/NAME]`: the edges pointing at a document, or at any document of a kind
- `--from KIND[/NAME]`: the edges leaving it
- `--depth N` (with `--from` or `--to`, default 1): follow the edges N levels, forward from `--from`, backward from
  `--to`
- `--via reference|store|token|pin` (repeatable): only edges found that way

`--via` applies first, so a walk follows only the edges it keeps. A walk expands each document once (a cycle ends),
and follows only resolved targets (a dangling one has no edges of its own). `--from` with `--to` selects the edges
between the two, at depth 1 only. The edges keep the order `graph edges` lists them in, level by level, and each
JSON row gains `depth`, the level it was found at, whenever `--from` or `--to` is given. An unknown kind is a usage
error; a spec that names no document and no edge's target is the information `graph_query_unmatched`, so a typo
in a name does not read as "nothing uses it". `graph_query.query_edges()` does the work.

## Nodes

`graph nodes` lists every indexed document, sorted by kind and name, with `in` (edges pointing at it) and `out`
(edges it declares, resolved or not), counted over the edges `graph edges` draws, whatever their `via`. A document
naming the same target from two fields counts twice, as `graph edges` lists it twice. A dangling target is not a
node; it stays an edge with `resolved: false`. The console dims a document with `in 0`.

`in 0` is not "unused": a deployment is a starting point, and kinds bound by type (`integration`,
`attributeconfig`, `providerconfig`) are never named. `graph unreferenced` is the cleanup question.

Each JSON row also carries what a view groups a document by, every key always present:

| Field | Value |
| --- | --- |
| `tenant` | A deployment's resolved `spec.tenant`; a tenant document's own name (a partial tenant base has none); else `null`. A value still holding `${` (a template's `${param:tenant}`) is `null`. |
| `tenants` | The tenants of the deployable deployments (not partial, with a workspace) that reach the document, sorted: the walk `graph reach` makes, from each tenant's deployments (one walk per tenant, over a graph with every document's tokens read once). `[]` when none. A document two tenants reach is shared. |
| `partial` | `partial: true` as written: a base others `extends`. |
| `layers` | `{"follows": NAME, "segments": {SEGMENT: VALUE}}`: the `spec.paths` convention the path checks hold the document to, by their own rule (`semantic_checks.document_layers()`): the one a deployment names in `layers.follows` when its file matches it, else the first declared in-scope convention whose `pattern` and `filename_pattern` match. `segments` are its directory captures in pattern order. `null` outside every convention, when none matches, or without a single configuration. Read from the path for every document, environments included; never checked. |
| `labels`, `tags` | `meta.labels` and `meta.tags` as written, or `null`. |
| `unreferenced` | The reason `graph unreferenced` lists the document for, or `null`. |

`data.conventions` lists each convention once, `{"name", "segments": [{"name", "description"}]}`, its segments the
directory pattern's captures in order: the level names (and tooltips) of a grouping by layers.

`--edges` adds `data.edges`, the rows `graph edges` gives with no query, so a consumer that wants both (the VS Code
Graph view) pays strata's start-up once. On the console the edges follow the nodes, as `graph edges` prints them.

## Reach

`graph reach DEPLOYMENT` (a name, or `deployment/NAME`) lists what one deployment reaches: the walk
`reached_documents()` runs from every deployable deployment to judge `document_unreferenced`, run from this one
(`graph_query.reach()`). It follows the resolved deployment (its `extends` chain and tenant defaults folded), the
`reference` edges of each document reached, and their `${value:}` tokens. It does not follow pins or `store`
variables: an artifact's use is judged separately (`referenced_artifacts()`), so an artifact a deployment names only
through a variable is not listed.

`graph edges --from deployment/NAME --depth N` is the other walk over the same solution: the edges as written,
`extends` as an edge of its own and pins included, to a chosen depth. `reach` is for deployments only and has no
depth.

Any deployment may be asked about, partial or without a workspace: what a base reaches is a fair question. Rows are
`kind`, `name`, `path`, `source_path` and `resolved`; `resolved: false` is a name nothing indexes (the console marks
it with a red `!`), which the walk returns so a reader can tell a missing document apart. A name no deployment has
exits 2, listing the deployments, and points at `strata validate` when documents did not load.

## Unreferenced

`graph unreferenced` lists the documents nothing uses, with a `reason` per row. It is designed in
[unreferenced-documents.md](unreferenced-documents.md), with the `strata validate` findings it mirrors.

## Consumers

- **The VS Code Graph view** (`graphViewProvider.ts`) draws `graph edges` grouped by source document, tags and
  colours an edge by `via` (`reference` looks plain), and shows an **Unreferenced** group from `graph unreferenced`.
  Its grouping (by tenant, layers, folder or kind) and search read the `graph nodes` fields, and from 2.17 it asks
  `graph nodes --edges` once.
  It computes nothing about the graph itself. The extension is versioned apart from the CLI and runs whatever
  `strata` it finds: when the envelope's `command` is `graph` (a CLI from before the group, which read `edges` or
  `unreferenced` as its `PATH`), it asks the old form instead. When the unreferenced list cannot be had, the group
  is left out rather than shown empty.
- **The agent skill** (`templates/agent/strata/SKILL.md`) names the subcommands, the queries and what `via` means.
  A copy installed in a solution's repo changes only when `strata sln update` refreshes it.

## Examples on `config/`

"What uses this artifact?":

```text
$ strata graph edges --path config --to artifact/example-api
workspace/main  (workspaces/main.yaml)
    spec.custom.api_image -> artifact/example-api  [token]
version/prd  (versions/prd.yaml)
    spec.pins.artifacts.example-api -> artifact/example-api  [pin]
environment/prd  (environments/prd.yaml)
    spec.variables.2.value -> artifact/example-api  [store]
```

"What does this deployment name, and what do those name?":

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

`version/platform` has no block of its own: its only pin names the `infra` remote, which is not a document.

"Everything this deployment deploys" (20 documents, abridged):

```text
$ strata graph reach prd-contoso-deployment --path config
  artifact/portainer  (artifacts/portainer.yaml)
  asset/api-default  (assets/api-default.yaml)
  asset/contoso-api  (assets/contoso-api.yaml)
  deployment/deploy-base  (deployments/base.yaml)
  ...
  workspace/main  (workspaces/main.yaml)
```

`artifact/example-api` is not among them (a `store` variable and a pin, which reach does not follow); everything
past depth 2 is (the workspace's namespaces, modules, resources and `asset/api-default`).

"Can I delete it?" (abridged, the name column narrowed):

```text
$ strata graph nodes --path config
  artifact/example-api            in   3  out   0  (artifacts/example-api.yaml)
  deployment/deploy-base          in   4  out   1  (deployments/base.yaml)
  integration/terraform           in   0  out   0  (integrations/terraform.yaml)
  workspace/main                  in   1  out   9  (workspaces/main.yaml)
```

An AI reads `in: 3` from `graph nodes -o json`, then the three edges from `graph edges --to`, and needs no other
file.

## Not covered

- **References inside one document** (a step's `depends_on` or `provisioner`, a provisioner's `depends_on`) are
  not edges: they would need nodes below document level (`workspace/main#step/plan`). Revisit if a consumer needs
  them.
- **Values.** What a value resolves to for a deployment is `strata values get`, which resolves layering, tokens
  and stores; a deployment's attributes and effective images are `deploy list`, `deploy images` and
  `deploy status` ([effective-images.md](effective-images.md)). The graph says *which* documents feed a value
  (`graph edges --to`), not what it is. A query language over documents and their values (in the style of a
  GraphQL API) would be another feature.
- **Derived edges** (deployment -> what it reaches through `extends` and tenant defaults) are a query (`reach`),
  never stored edges: `resolve_deployment_chains()` already folds them.
- **What points at a document, in the Graph view.** The tree shows each document's outgoing edges and the
  unreferenced list; `graph edges --to` answers the other direction on the command line.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) — `strata graph` becomes a command group,
  breaking `graph PATH` in a minor release.
- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md) — references are `(kind, meta.name)`,
  never paths.
- [ADR-0019](../decisions/0019-version-pinning.md) — version pins.
- [ADR-0026](../decisions/0026-pinnable-artifact-references.md) — `store: artifact`.
- [unreferenced-documents.md](unreferenced-documents.md) — `graph unreferenced` and the reachability walk.

## History

- Started as a flat `strata graph [PATH]` listing only annotated fields, with `--unreferenced` added later. Flags on
  the flat command were considered for the queries and rejected: one command answering four questions with four
  output shapes. The group breaks `graph PATH` (the positional would read as a subcommand name, so no release could
  accept both); the break shipped in a minor release on the precedent of ADR-0065, because both users (the VS Code
  extension and the agent skill) are reachable directly.
- The extension meets CLIs of either age. It recognises an old one from the envelope's `command` (`graph`, not
  `graph edges`) rather than from a version number, so there is nothing to keep in step.
- An environment's or tenant's `extends` had no edge: the index holds them resolved, without it. Parameter sets
  were suspected too, but resolution keeps `meta.params`. Reading every field as written was rejected because a
  template names some targets only once resolved; the fix reads only the fields the resolved document left empty.
  Reachability follows the new edge, which ended a false `document_unreferenced` on a full environment used only
  as a base.
- The `store`, `token` and `pin` walks existed (in `referenced_artifacts()`, reachability and the pin checks) but
  lost the source document or the location an edge needs. They were rewritten as one module yielding
  `(location, target)` that the old callers now read, rather than a second set of walks for the graph.
- Conditional edges are opt-in in `build_reference_graph()` so `strata validate` did not change: counting a pin as
  reaching a module would hide a module no namespace deploys.
- `graph nodes` is a subcommand of its own rather than a `nodes` list beside the edges: one question per command.
  `--edges` later added the edges to it as an option, not as the default: on a large solution each run costs about
  five seconds of start-up, and the VS Code view asked three commands for one tree. The grouping fields were added
  to `graph nodes` rather than to `deploy list` because the view groups every document, not deployments only.
- `path` relative to the solution root was added to every row in the same release as the break, since the output
  changed anyway; `source_path` stays absolute.
