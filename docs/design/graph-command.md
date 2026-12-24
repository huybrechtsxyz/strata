# `strata graph` — Design

- Status: current
- Last updated: 2026-12-18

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
| `graph rename KIND/NAME NEW`    | The edits that rename a document and every reference to it      | `data.edits[]`      |

The flat forms it replaced fail with exit 2 and a message naming the command to run instead: `strata graph PATH`
(now `graph edges --path PATH`), `strata graph -o json` (now `graph edges -o json`), `strata graph --unreferenced`
(now `graph unreferenced`), and bare `strata graph`, which listed every edge and now names `graph edges` and the
subcommands. Bare `strata graph` does not show help and exit 0: a script that used to get the edge list would take
that for success. `strata graph --help` shows the subcommands.

The four queries are schema-only: they open the solution without `require_valid()` and resolve no more than they need. A
graph of what points at what is meaningful even when another document is broken, and an AI exploring a
half-written solution needs it most then. They exit 0 whatever they find (an unresolved reference is shown, not
failed on; `strata validate` is the pass/fail), and 2 for a bad argument or outside a solution.

Every JSON row that names a file carries `path`, relative to the solution root (absolute only for a file outside
it), beside the absolute `source_path`. `path` is stable across machines and is the one to quote. With `--spans`, `graph edges` and
`graph nodes` also say where in the file (see [Spans](#spans)).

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
| `layers` | `{"follows": NAME, "segments": {SEGMENT: VALUE}}`: the `spec.paths` convention the path checks hold the document to, by their own rule (`semantic_checks.document_layers()`): the one a deployment's resolved `layers.follows` names (inherited through `extends` too) when its directory matches that convention's `pattern`, as the `layers` check reads it, else the first declared in-scope convention whose `pattern` and `filename_pattern` match. `segments` are its directory captures in pattern order. `null` outside every convention, when none matches, or without a single configuration. Read from the path for every document, environments included; never checked. |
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

## Spans

`graph edges --spans` gives each JSON edge a `span`, where its source file names the target, and `graph nodes
--spans` gives each node a `name_span`, where its `meta.name` value is (and, with `--edges`, each edge its `span`).
An editor links them ([editor-language-features.md](editor-language-features.md)). Without `--spans` neither key is present, so
a consumer tells "no place" (`null`) from an older CLI (no key).

```json
"span": { "line": 7, "column": 14, "end_line": 7, "end_column": 18 }
```

- **Coordinates.** 1-based lines and columns, the end exclusive, in the file as saved. Columns count UTF-16 code
  units, as VS Code and the Language Server Protocol do. Lines break at `\n`, `\r\n` and `\r`; a byte-order mark is
  not counted.
- **What a span covers.** A `reference` or `store` edge: the value naming the target, without quotes; the name alone
  when the value holds more; the short value when the file uses a short form the model reads into a longer one
  (`- azure-main` for `- provider: azure-main`). A `token` edge: the whole `${value:...}` or `${artifact:...}` token,
  inside a longer or block scalar too; two tokens naming one target in one value get one span each, in order. A `pin`
  edge: the pin's key.
- **Only where the file names the target.** `utils/yaml_spans.py` composes each file once with PyYAML, finds the
  document by `kind` and `meta.name`, and walks the edge's `location` (a key holding a dot is one segment);
  `controllers/graph_spans.py` checks the text it lands on names the target. Otherwise `span` is `null`, never a
  guess: a field inherited through `extends`, a list position a merge shifted, a name a parameter set fills in, a
  file that does not parse.

The walk costs nothing measurable beside strata's start-up: on haven (55 documents, 63 edges) `graph nodes --edges`
takes the same time with and without `--spans`, and every edge and name is placed.

## The VS Code Graph view

The extension's **Graph** view is a tree of the solution's documents, read from the commands above. It computes
nothing about the graph itself: every value it groups or searches by comes from `graph nodes`, and every reference
under a document from `graph edges`.

```text
GRAPH  Deployments · Layers
  ▸ Unreferenced
  ▸ Templates
  ▾ hub: zone-eu
    ▾ spoke: contoso-001
      ▾ project: contosop01
        ▸ ring: dev
        ▾ ring: prd
            deployment/api-contoso-001-contosop01-prd
            deployment/web-contoso-001-contosop01-prd
  ▸ Not in a layer
```

The view's description says what is shown, how it is grouped, and the filter (`Deployments · Layers · filter:
contoso`). Show and Group by are kept per workspace; the filter is not kept across a reload.

### Show

| Show | Documents in the tree |
| --- | --- |
| **Deployments** (default) | Every deployment: templates in the Templates group, the others grouped. |
| **Deployments without templates** | The same, without the Templates group. |
| **All documents** | Every document, grouped the same way. |

With Deployments everything else is one click away: a deployment expands to its references (workspace,
environments, tenant, versions, the template it `extends`). A click on a reference opens the field that names the
document; the two buttons on a resolved one go to the document it names, on its `meta.name` line (**Go to Referenced
Document**), or select it in the tree as Find does (**Reveal Referenced Document in Graph**). **Unreferenced**
(`graph unreferenced`'s list) stays at the top whatever Show says: it is its own list, not part of the grouping.

### Group by

| Grouping | Levels | A document it cannot place |
| --- | --- | --- |
| **Layers** (default) | one level per segment of the path convention the document follows, `hub: zone-eu` › … › `ring: prd`, with the segment's description from `spec.paths` as its tooltip | "Not in a layer" |
| **Tenant** | tenant › documents; a document several tenants use under **Shared** | "No tenant" |
| **Folder** | one level per folder; a chain of single-child folders as one (`deploy/hubs/zone-eu`), as the Explorer shows it | none |
| **Kind** | kind › documents | none |
| **Flat** | none | none |

Layers is the default when the solution declares path conventions, Tenant otherwise. Groups sort by name, documents
by `kind/name`, the trailing group last; empty groups are not shown.

- **Layers** reads a node's `layers` and the convention levels in `data.conventions`. One convention's levels sit
  beside another's (`code: contoso` beside `hub: zone-eu`), and a level's tooltip comes from the conventions its
  documents follow, since two conventions may name the same segment.
- **Tenant** places a deployment under its resolved tenant and a tenant under itself. With All documents, any other
  document goes under the one tenant in its `tenants`, under **Shared** when there are several, and under "No
  tenant" when there are none; a document's own tenant wins over the tenants that reach it.

### Templates

A template (a partial deployment) is shown once, in a **Templates** group above the grouping, not inside every
layer or tenant that uses it. It has no tenant or layer values of its own (they are `${param:...}`), so it belongs to
no single group, and a copy under each would read as "contoso's prd template" while an edit to it changes every
customer's deployments. A template expands to its references and to **Used by**: the deployments that `extends` it,
grouped as the view is, read from the edges already loaded. Only a partial deployment is a template; a partial
environment or tenant base is shown as the document it is.

### Find and Filter

Every document has one search text: `kind/name`, its path, its tenant and the tenants that use it, its layer
segments (`ring:prd`), its tags and its label values (a list or mapping as its JSON), and `template` for a template.
Teams set nothing new: these are values strata already reads.

- **Find** (`Strata: Find Document`) lists every document, whatever Show says, and reveals the one chosen in the
  tree; its detail line shows the tenant and layer segments, so Find matches what the filter does. A document Show
  or the filter hides switches Show to All documents or clears the filter, and the status bar says so.
- **Filter** (`Strata: Filter Graph`) keeps the documents whose search text holds every word typed, case ignored,
  with the groups above them, expanded. A template stays when a deployment that extends it matches, with only those
  under Used by; otherwise a filter on a tenant would drop every template. Unreferenced is filtered too.
- VS Code's own tree find searches only the items already loaded, so it misses a match in a collapsed group.

### Calls and refresh

The view calls the CLI on refresh only; Show, Group by, Find and Filter rebuild the tree from what is loaded.

- **strata 2.17 or later:** one call, `graph nodes --edges`. Its answer may be up to 256 MB; a larger one falls back
  to the calls below for that refresh.
- **Older CLIs:** `graph edges`, `graph unreferenced` and `deploy list` at the same time, plus `graph nodes` while
  Show is All documents or once Find has needed it. Layers is listed as needing strata 2.17, and a stored Layers
  choice shows as Tenant.

The client tells the two apart by the answer, not by a version number: an older CLI rejects `--edges` as a usage
error. It then keeps to the older calls, so an old CLI pays the failed call once, and asks the one call again when a
refresh reports another CLI version, so an upgrade shows Layers without a reload.

The tree is built in `graphTree.ts`, which imports nothing from VS Code and is unit tested with `node:test`
(`npm run test:unit`); `graphViewProvider.ts` loads the data and maps the tree to `TreeItem`s. Ids are stable across
refreshes, so expansion survives one and `reveal` works.

### Reference links in the editor

The same load gives the editor its links. The one call asks `graph nodes --edges --spans`; a CLI before 2.20 rejects
`--spans` as an unknown option, and the client asks again without it and stops asking for the session, so an older
CLI still gets the one call, with no links. `referenceIndex.ts` (no VS Code import, unit tested like `graphTree.ts`)
indexes the placed edges by source file and by target, and each document's `name_span` by file; edges without a span,
unresolved ones and targets that are no document give no link. `referenceNavigation.ts` serves three providers for
YAML files on disk:

- **Document links:** each placed reference, opening the target file at its `meta.name` line (`#L<line>`), the
  tooltip naming `kind/name` and its path.
- **Go to Definition** (F12, and Peek with Alt+F12): the reference under the cursor, to the target's `meta.name`.
- **Find All References** (Shift+F12): on a reference, the places naming its target; elsewhere, the places naming
  the document the cursor is in. That document is the one between the file's `---` markers around the cursor, as
  the open text has them.
- **CodeLens** (`strata.referenceCodeLens`, off by default, as VS Code's own reference lenses are): above each placed
  `meta.name`, `N references` when something names the document (it opens them inline) and `Reveal in Graph`. Most
  deployments are named by nothing, so a count of 0 is not shown. The lenses follow each load of the graph.

- **Rename** (F2) on a placed `meta.name` or a reference: `strata graph rename` (see [Rename](#rename)) gives the
  edits, applied as one workspace edit (one Ctrl+Z, a preview with Shift+Enter). A refusal is shown as the CLI says
  it; a warning (a deployment) asks first; other mentions are shown after. With a YAML file unsaved, it asks for a
  save first: the CLI reads the files as saved.

The spans describe the file as saved. A document with unsaved changes, or saved since the last load, gets no links
and no definition, never one pointing at the wrong text. A save of a YAML file marks it so and reloads the graph a
second after the last save, which also refreshes the tree. `strata.linkReferences` (default on) turns off both the
providers and the reload.

## Rename

`strata graph rename KIND/NAME NEW_NAME [--write]` renames a document: its `meta.name`, and every place the solution
names it. The places are the edges pointing at it (`build_reference_graph(conditional=True)`), placed by their
spans (see [Spans](#spans)), so the rename is exactly as complete as the graph
(`controllers/document_rename.py`):

| Reference                                  | What changes                                   |
| ------------------------------------------ | ---------------------------------------------- |
| The document's `meta.name`                 | The value                                      |
| A field naming it (`reference`, `store`)   | The value, or the name inside a longer one     |
| A `${value:}` or `${artifact:}` token      | The name inside the token, nothing else of it  |
| A `charts`, `artifacts` or `assets` pin    | The pin's key                                  |
| An `images` pin                            | Nothing: its key is a service's name           |

Without `--write`, the edits are listed (JSON `data.edits[]`: `path`, `span`, `text`, `document`, `location`,
`via`), for a review or an editor; with it, they are made, each file keeping its line breaks and byte-order mark.
`data.written` lists the files written.

- **Refuses, writing nothing** (exit 3), when a reference is not written where the graph finds it (a name a
  template or a parameter set fills in: `rename_reference_not_written`), when the document's own file does not
  write `meta.name` (`rename_name_not_written`), or when a document did not load (`rename_solution_not_loaded`): a
  rename that misses one reference leaves a broken solution. An inherited reference is no edge of its own (only
  the base writes it), so `extends` does not block a rename.
- **Usage errors** (exit 2): no such document, the new name taken by a document of the same kind, not a valid
  `meta.name`, or the same.
- **Other mentions** (`rename_other_mentions`, information; `data.mentions[]`): every other place a solution file
  writes the old name as a word (a parameter set value, a label, a comment, another kind's document of that name).
  They may or may not mean this document, so they are listed, not changed.
- **Files are not moved.** strata finds a document by its content; a file or folder named after it is reported
  (`rename_path_named_after`), and `strata validate` checks the path conventions after a move.
- **A deployment** warns (`rename_deployment_identity`): its name keys its state, output and audit records, and
  pipelines name it, so renamed it deploys as a new deployment.

The VS Code extension runs it without `--write` on F2 and applies the edits as one workspace edit (see
[Reference links in the editor](#reference-links-in-the-editor)).

## Consumers

- **The VS Code Graph view** (`graphViewProvider.ts`) draws `graph edges` grouped by source document, tags and
  colours an edge by `via` (`reference` looks plain), and shows an **Unreferenced** group from `graph unreferenced`.
  Its grouping and search read the `graph nodes` fields, and from 2.17 it asks `graph nodes --edges` once (see
  [The VS Code Graph view](#the-vs-code-graph-view)).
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
- **Folders of a remote checkout, in the Graph view.** Group by Folder reads a node's `path`, which is absolute
  for a document from a `spec.discovery.remotes` checkout outside the solution root, so such documents group by
  their absolute folders (on Windows, not at all). The CLI could give the path relative to the folder the
  document was discovered in, as the path checks take it; left until a team uses such a checkout.
- **More of the Graph view:** a view starting from one deployment (`graph reach`; Find and a deployment's
  references cover most of it), grouping by two properties at once (Layers already nests), refreshing on its
  own, and a shorter CLI start-up, which is its own work.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) — `strata graph` becomes a command group,
  breaking `graph PATH` in a minor release.
- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md) — references are `(kind, meta.name)`,
  never paths.
- [ADR-0019](../decisions/0019-version-pinning.md) — version pins.
- [ADR-0026](../decisions/0026-pinnable-artifact-references.md) — `store: artifact`.
- [unreferenced-documents.md](unreferenced-documents.md) — `graph unreferenced` and the reachability walk.
- [path-conventions.md](path-conventions.md) — `spec.paths`, the segments the `layers` field hands out.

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
- The Graph view was one flat list of every document that names another. On a team's solution (deployments per
  customer, project and ring) that list was unusable, and they asked for a tree. Their solution settled the
  groupings: customers are tenants, and the folders are the layering, already declared as `spec.paths`
  conventions with segment descriptions, so neither needed a new label. Deployments are shown by default
  because the rest is one click away through a deployment's references.
- Layers became the default grouping once the team had used it on their solution; Tenant stays the default
  where no conventions are declared, since Layers would then put everything under "Not in a layer".
- Templates are kept apart, with Used by, rather than copied under every group that uses them: a copy reads as
  one customer's template while an edit to it changes them all. The team kept this after using it.
- The view's layers must name the convention `validate` holds a document to. A first build picked the
  convention with the most captures, and a second missed an inherited `layers.follows` and a followed
  convention whose filename did not match; `document_layers()` now sits beside the path checks and reuses their
  matching, reading the resolved deployment as the `layers` check does.
- `tenants` first walked once per deployment and re-read every `${value:}` token on each visit, growing with
  deployments × documents; it now walks once per tenant over one graph shared with the unreferenced walk.
  Measured on the team's solution (219 documents), the walks were never the cost: `graph nodes --edges` takes
  about 8 seconds, as long as the three parallel calls it replaced, of which importing strata is about 4,
  finding unused artifacts 1.5 and loading the solution 1.2. The one call saves processes, not time; caching
  the unused artifacts is the lever if a refresh must get faster.
- The extension tells a 2.17 CLI from an older one by the answer (a usage error on `--edges`), not by a version
  number, as it already did for the `graph` group; it re-asks when the CLI's version changes, so an upgrade
  needs no reload.
- 2026-12-18: `graph rename`, and F2 in the VS Code extension.
