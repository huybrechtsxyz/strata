# Graph View Grouping and Search — Work

- Status: in-progress (phases 1-4 built; phase 5 to do)
- Last updated: 2026-12-07

## Overview

The VS Code extension's **Graph** view is one flat list: one entry per document that names another document, sorted
by `kind/name`, each expanding to the references it makes. That works for a small solution. At scale, with
deployments per customer, per project and per ring, the list grows with every deployment, and finding "my
deployment" means scrolling. A team using it on a real solution asked for a tree instead: grouped by customer, by the
solution's layering or by its folders, showing deployments by default, with a search.

This doc designs a **Group by** switch, a **Show** switch (deployments by default, or every document) and a search
that reaches every document whatever the grouping, then plans the build.

## What a real solution says about its own structure

The team's solution (read 2026-12-07, strata 2.16):

- **Customers are tenants.** Each customer is a `tenant` document under `customers/{code}`, and a deployment names its
  tenant (`spec.tenant`). "Group by customer" is "group by tenant".
- **Its folders are its layering.** Deployments and their environments live at
  `deploy/hubs/{hub}/{spoke}/{project}/{ring}`, and the configuration's `spec.paths` declares that as path
  conventions (`hub-path`, `spoke-path`, `project-path`, `ring-path`), each segment with a `pattern` and a
  `description`. A project is one customer project (`<tenant>p<nn>`).
- **Templates are partial deployments.** The leaves `extends` a template under `stacks/` (`partial: true`), which
  declares `layers` and `tenant` as `${param:...}`: a template has no tenant or layer values of its own, and one
  template serves leaves in every hub, spoke and project.
- **`ring` and `wave` are not used.** The ring is a folder segment instead.
- **`meta.labels` carry only `version`.** `meta.tags` repeat hub, spoke, tenant and project as a flat list
  (`["deployment", "zone-eu", "contoso-001", "contoso", "contosop01"]`).
- **Every CLI call costs about 6 seconds there, 5 of them start-up** (`strata version` alone takes 5). The view makes
  two calls today, one after the other (`graph edges`, then `graph unreferenced`): about 13 seconds per refresh.

## Design

### D1. The view

Two switches and two search actions in the view's title bar; the same document items at the bottom of every grouping,
each expanding to its references, tagged by `via`, as today.

```text
GRAPH  Deployments · Tenant                      ⊞ Group by  👁 Show  🔍 Find  ⏷ Filter  ⟳
  ▸ Unreferenced
  ▸ Templates
  ▾ contoso
      deployment/api-contoso-001-contosop01-dev
      deployment/api-contoso-001-contosop01-prd
      deployment/web-contoso-001-contosop01-prd
  ▸ fabrikam
  ▸ No tenant
```

```text
GRAPH  Deployments · Layers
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

The view's description (beside its title) says what is shown and how: `Deployments · Tenant`, and
`Deployments · Tenant · filter: contoso` while a filter is on. Both switches are kept per workspace
(`workspaceState`), so a reload keeps them.

### D2. Show

A pick list with the current choice marked:

| Show | Documents in the tree |
| --- | --- |
| **Deployments** (default) | Every deployment. Templates (`partial`) in the Templates group, the others grouped. |
| **Deployments without templates** | The same, without the Templates group. |
| **All documents** | Every document, grouped the same way; templates still in their group. |

**Unreferenced** stays at the top in every choice: it is its own list (the cleanup candidates), not part of the
grouping.

With Deployments, everything else stays one click away: a deployment expands to its references (workspace,
environments, tenant, versions, the template it `extends`), each opening its file.

### D3. Group by

A pick list with the current choice marked; a grouping the CLI cannot feed is listed, not selectable, with the reason
("needs strata 2.17").

| Grouping | Levels | A document it cannot place |
| --- | --- | --- |
| **Tenant** (default) | tenant › documents | "No tenant" |
| **Layers** | one level per path-convention segment, `hub: zone-eu` › … › `ring: prd`; the segment's description as the level's tooltip | "Not in a layer" |
| **Folder** | the document's directory, one level per folder; a chain of single-child folders shown as one (`deploy/hubs/zone-eu`), as the Explorer does | none (a document at the root sits at the top) |
| **Kind** | kind › documents | none |
| **Flat** | none: today's list | none |

Groups sort by name; documents by `kind/name`; the trailing group ("No tenant", "Not in a layer") last. Empty groups
are not shown.

**Which tenant a document belongs to:**

- a deployment: its resolved `spec.tenant`, from `deploy list` or `graph nodes` (D7);
- a tenant document: its own name;
- with All documents, any other document: the tenants of the deployments that reach it (D7's `tenants`). One tenant:
  under that tenant. Several: under **Shared**. None: under "No tenant". Against a 2.16 CLI, which does not give
  `tenants`, these go under "No tenant".

**Which layer:** the segments D7's `layers` gives (the path convention matching the document's directory). The levels
follow that convention's segment order, so documents under `customers/{code}` group as `code: contoso` beside the
`hub:` groups. Layers needs D7; against a 2.16 CLI it is not selectable.

### D4. Templates

A template (a `partial` deployment) is a shared definition: one file, used by many leaves across hubs, tenants and
projects. It is shown **once, in a Templates group** above the grouping, not inside every layer or tenant that uses
it:

- it has no tenant or layer values of its own (they are `${param:...}`), so it belongs to no single group, and a copy
  under each would read as "contoso's prd template" while an edit to it changes every customer's deployments;
- shown once and apart, its reach is visible: a template expands to its references and to **Used by** (n), the
  deployments that `extends` it, grouped as the view is (Used by › contoso › …). Used by comes from the edges the view
  already has (`deployment/X --spec.extends--> deployment/TEMPLATE`), with no extra call;
- a leaf still reaches it in one click, through its `extends` reference.

Inside Templates, templates sort by name (no grouping: there are few, and they have no group values).

### D5. Search

Every document carries one **search text**: `kind/name`, its path, its tenant (or tenants), its layer segments
(`hub: zone-eu`), its tags and its label values. A team sets nothing new: these are values strata already reads.
Against a 2.16 CLI the search text holds `kind/name`, path and tenant.

- **VS Code's own tree find** (`Ctrl+Alt+F`, or typing in the focused tree) works as it does in any tree. It searches
  the items already loaded only, so a match inside a collapsed group is not found.
- **Find** (`Strata: Find Document`, the search icon and the Command Palette): a pick list of every document,
  whatever Show says. Label `kind/name`; description the path; detail the tenant and layer segments; matched on
  label, description and detail (`matchOnDescription`, `matchOnDetail`). Choosing one reveals it in the tree,
  expanding its groups, and selects it; the button on the item opens its file instead. A document the current Show
  hides (an environment while Show is Deployments) switches Show to All documents first, and says so in the status
  bar for a few seconds.
- **Filter** (`Strata: Filter Graph`, the funnel icon): an input box. The tree keeps the documents whose search text
  contains every word typed (case ignored), with the groups above them; Templates and Unreferenced are filtered the
  same way. The description shows `filter: contoso`; the funnel becomes a **Clear Filter** button (a filled funnel)
  while a filter is on. The filter is not kept across a reload.

### D6. Calls and refresh

The view's data comes from the CLI on refresh only; switching Show or Group by, finding and filtering rebuild the
tree from what is loaded, with no CLI call.

- **CLI 2.17 or later:** one call, `strata graph nodes --edges --output json` (D7): documents with their tenant,
  tenants, layers, labels, tags, `partial` and cleanup reason, plus the edges. One process instead of three. Measured
  on the team's solution (Phase 3): about 8 seconds, as long as the three parallel calls take together, since the
  new fields resolve the deployment chains and walk the graph as `graph unreferenced` does. The gain is one process
  on the machine instead of three, and every field read from one load of the solution, not a faster refresh.
- **CLI 2.16:** `graph edges`, `graph unreferenced` and `deploy list`, run **at the same time** rather than one after
  the other: about 7 seconds instead of 13 today, despite the third call. With Deployments that is enough: every
  deployment has edges, and an edge row carries its source's path. All documents also needs `graph nodes` (an edge
  row does not carry its target's path, so a document that names nothing has no path otherwise): it is added to the
  same parallel calls while Show is All documents, and the first switch to All documents loads it.
- **CLI 2.15 or earlier:** as 2.16, through the old `graph` forms the view already falls back to.

The client tells 2.17 from 2.16 by the answer: `graph nodes --edges` rejected as a usage error (exit 2) means the
older calls.

### D7. CLI: `graph nodes` gives what the view groups by

`strata graph nodes` rows gain, each always present:

| Field | Value |
| --- | --- |
| `tenant` | A deployment's resolved `spec.tenant`; a tenant document's own name; else `null`. A value still holding `${` is `null`. |
| `tenants` | The tenants of the deployable deployments (not partial, with a workspace) that reach this document, sorted; the walk `graph reach` and `strata validate` use. `[]` when none. |
| `partial` | `true` for a partial deployment, else `false`. |
| `layers` | `{"follows": NAME, "segments": {SEGMENT: VALUE, ...}}`: the path convention the path checks hold the document to (the one a deployment's `layers.follows` names when its file matches it, else the first declared that matches, filename pattern included), and its directory captures in pattern order. `null` when the document is outside every convention's scope, none matches, or the solution has no single configuration. |
| `labels` | `meta.labels` as written, or `null`. |
| `tags` | `meta.tags` as written, or `null`. |
| `unreferenced` | The cleanup reason `graph unreferenced` gives, or `null`. |

`data` gains `conventions`: `[{"name": ..., "segments": [{"name": ..., "description": ...}]}]`, each convention once,
for the level names and tooltips.

`--edges` adds `data.edges`, the rows `graph edges` gives (same fields, same order), so the view needs one call. The
console output is unchanged by the new fields; `--edges` on the console prints the nodes, then the edges as
`graph edges` does.

The fields are additive: a script reading `graph nodes` today is unaffected. `layers` is derived from the path for
every document under a convention's scope, environments included; it never feeds validation.
`docs/design/path-conventions.md` says segments are "never auto-populated from the real path … (no consumer of a
derived value exists yet)": this is that consumer, read-only.

### D8. Extension structure

- **`src/providers/graphTree.ts` (new), no `vscode` import:** builds the tree from the loaded data, the Show and Group
  by choices and the filter, as plain objects (`GroupNode`, `DocumentNode`, `UsedByNode`) with ids and parents. Pure,
  so it can be unit tested without VS Code.
- **`graphViewProvider.ts`:** loads (D6), keeps the loaded data, asks `graphTree.ts` for the tree, and maps its nodes
  to `TreeItem`s; edges under a document stay as today.
- **Ids:** group `group:<grouping>:<values above it>`, document `doc:<kind>/<name>`, used-by
  `usedby:<template>:<deployment>`. Stable across refreshes, so expansion survives a refresh, and `getParent` is a
  lookup, so `reveal` works.
- **`extension.ts`:** `vscode.window.createTreeView('strataGraph', ...)` instead of `registerTreeDataProvider`, for
  `reveal`, `description` and `message`.
- **`strataClient.ts`:** `graphView()` (the 2.17 call), with the 2.16 calls in parallel as the fallback; types
  `GraphNodeRow`, `GraphViewData`.
- **Commands** (`package.json`): `strata.graphGroupBy`, `strata.graphShow`, `strata.graphFind`, `strata.graphFilter`,
  `strata.graphClearFilter`; title-bar icons `group-by-ref-type`, `eye`, `search`, `filter` and `filter-filled`; the
  context key `strata.graphFiltered` chooses between the last two.

## Implementation plan

One PR per phase. The extension is published with each strata release, at the CLI's version, so phases 1 and 2 can go
out in a 2.16.x release before the CLI work.

### Phase 1. The tree, Show and Group by (extension, CLI 2.16) — done

Built as planned, with two differences: Layers is left out of the Group by list until Phase 4 rather than listed and
disabled, and the step that turns the CLI's answers into documents (`documentsOf()`) moved into `graphTree.ts` with
the tree, so it is tested too. Tried against the team's solution's real `graph edges`, `graph nodes` and `deploy
list` output: Tenant gives one group per customer, Folder gives hub › spoke › project › ring (a hub with one spoke
shows as one `hub/spoke` entry, as the Explorer compacts it), and a template no deployment extends has no Used by.
Not yet run in VS Code itself.

- `graphTree.ts`: Flat, Kind, Folder and Tenant; Show's three choices; Templates with Used by; Unreferenced; "No
  tenant"; folder chains compacted.
- `graphViewProvider.ts` on `graphTree.ts`; `createTreeView`; ids and `getParent`.
- `strataClient.ts`: `graph edges`, `graph unreferenced` and `deploy list` in parallel, plus `graph nodes` while
  Show is All documents.
- Show and Group by pick lists, kept in `workspaceState`; the view description.
- **Tests:** a first unit-test setup for code without `vscode`: `node --test` over the compiled `out/` (no new
  dependency), wired as `npm run test:unit`, and run in CI's extension job. Cases for `graphTree.ts`: each grouping,
  each Show choice, templates apart with Used by, a document no group places, compaction, ids stable across two
  builds, `getParent` for every node.
- **Docs:** extension README (the Graph view section, the commands table), walkthrough `graph.md`, extension
  CHANGELOG, DEVELOPMENT.md (the unit tests).

### Phase 2. Find and Filter (extension, CLI 2.16) — done

Built as planned, with three choices D5 left open:

- **A template matches through its users.** Filtered on `contoso`, a template stays when a deployment that extends it
  matches, with only those under Used by; a template that matches itself keeps all its users. Otherwise a filter on a
  tenant would drop every template, since a template has no tenant of its own.
- **A filtered tree is expanded.** Groups are expanded while a filter is on (their ids change with it, so VS Code
  takes the new state rather than the one it remembers), and collapse back when it is cleared.
- **Find loads every document once.** Find lists what is loaded at once and `graph nodes` meanwhile, when it is not
  loaded yet (a busy bar on the pick list); later refreshes keep loading it, so the next Find is immediate. A found
  document the filter hides clears the filter, as one Show hides switches Show; the status bar says which.

The search text also holds `template` for a template. Tried against the team's solution's real output: a filter on one
customer keeps its deployments and environments, and the templates they extend with only that customer's deployments
under Used by. Not yet run in VS Code itself.

- The search text per document (`graphTree.ts`), the filter applied in the build.
- `Strata: Find Document`: pick list, reveal, Show switched when needed.
- `Strata: Filter Graph` and `Clear Filter`, the context key, the description.
- **Tests:** search text, filter (several words, case, groups kept, Templates and Unreferenced filtered), the node to
  reveal for a found document.
- **Docs:** README, walkthrough, CHANGELOG.

### Phase 3. `graph nodes` gives tenant, tenants, layers, labels, tags and `--edges` (CLI, 2.17) — done

Built as planned, with these differences:

- **`partial` is any document's `partial: true` as written**, not deployments only: environments and tenants have
  bases too, and the field costs nothing more.
- **The layers come from `semantic_checks.py`** (`document_layers()`, `path_convention_levels()`), beside the path
  checks, so a document's path is taken relative to the folder it was discovered in exactly as `_check_paths()`
  takes it (a remote checkout included). They pick the convention by the path checks' own rule
  (`_matching_convention()`, `layers.follows` first): a first build picked the one with the most captures and
  ignored `filename_pattern`, so the view could name a convention `validate` does not hold the document to
  (code review).
- **`tenants` walks once per tenant** (`tenants_reaching()` in `document_reachability.py`), from all that tenant's
  deployable deployments, over a graph with every document's `${value:}` tokens read once; it shares one
  `reference_edges()` with the unreferenced walk. A first build walked once per deployment and re-read the tokens on
  every visit, which grows with deployments × documents (code review). A template is reached by every tenant whose
  leaves extend it, so its `tenants` lists them all. A partial tenant base is no tenant of its own.
- **The unreferenced reasons include unused artifacts**: the command's `_cleanup_candidates()` is now shared by
  `graph nodes` and `graph unreferenced`, so both give the same reasons.

Tried against the team's solution: 219 documents, 396 edges, its six conventions. A leaf gives `hub`, `spoke`,
`project` and `ring`; 49 documents are reached by more than one tenant (Shared); a template has no tenant or layers.
`graph nodes --edges` takes about 8 seconds there (D6). Measured in-process: importing strata takes about 4 seconds,
loading the solution about 1.2, the unused artifacts (read through the deployments' effective images) about 1.5;
the tenant walks 0.01 (0.06 the first way), the edges, chains and layers under 0.1 together. The artifacts are the
one part worth caching if a refresh must get faster.

- `graph_controller.py`: `GraphNode` gains the D7 fields; `build_nodes()` takes the resolved deployments and the path
  conventions.
- The layers by the path checks' own rule, beside them in `semantic_checks.py`; directory captures only.
- `tenants` from one walk per deployable deployment (`reference_edges()` and `walk_references()` from
  `document_reachability.py`), each walk adding its tenant to every document it reaches.
- `graph_command.py`: `_node_row()` with the new fields; `data.conventions`; `--edges`; `unreferenced` from
  `cleanup_candidates()`.
- **Tests:** `test_graph_controller.py` (each field; a templated tenant is `null`; a document reached by two tenants;
  a document outside every scope; the most specific convention; no or two configurations), `test_commands_graph.py`
  (JSON fields, `--edges` equals `graph edges`, console unchanged; the convention chosen as `validate` would).
- **Docs:** `docs/design/graph-command.md` (Nodes), `docs/design/path-conventions.md` (the derived value and its one
  consumer), CHANGELOG, the agent skill's graph row.

### Phase 4. Layers, tenants for all documents, the one call (extension, CLI 2.17) — done

Built as planned, with these choices:

- **The client remembers which CLI it has.** The first refresh asks `graph nodes --edges`; a 2.16 CLI rejects
  the option (exit 2, `No such option`, no envelope) and one from before 2.16 answers as `graph`. Either way the
  view uses the Phase 1 calls from then on, so an old CLI pays the failed call once. It notes the version that
  refused: when a later refresh's answer gives another version (the CLI was upgraded), it asks the one call again
  at once, so Layers appears without a reload (code review).
- **Layers chosen against an old CLI** is listed with "needs strata 2.17", and picking it says why instead of
  grouping everything under "Not in a layer". A stored Layers choice shows as Tenant until the CLI gives
  layers.
- **A Layers level is `segment: value`**, its tooltip the segment's description in the conventions its documents
  follow (two conventions may both name a `zone`; code review); a convention's levels sit beside another's
  (`code: contoso` beside `hub: zone-eu`).
- **Only a partial deployment is a template.** The CLI's `partial` is any base; a partial environment or tenant
  is shown as the document it is (code review).
- **Find's detail line shows the layer segments**, so Find matches `ring: prd` as the filter does; the Filter
  prompt names every value it matches (code review).
- **Shared** sits after the tenants and before "No tenant". A document's own tenant wins over the tenants
  that reach it, so a deployment stays under its tenant.
- **The search text** gains the tenants, `segment:value` per layer segment, tags and label values.
- Every deployment is read from `graph nodes`, since 2.17 needs no `deploy list`: a template that names nothing
  is still shown.

Tried against the team's solution's real 2.17 output: Layers gives hub › spoke › project › ring with the
descriptions from their `spec.paths`; Tenant with All documents puts 39 documents under Shared. Not yet run in
VS Code itself.

- `strataClient.ts`: `graph nodes --edges` first, the Phase 1 calls when it is a usage error.
- `graphTree.ts`: the Layers grouping (levels from `layers`, tooltips from `data.conventions`); Tenant with All
  documents from `tenants` (Shared); the search text gains segments, tags and labels.
- Layers selectable only when the data has `layers`.
- **Tests:** Layers grouping and its trailing group, Shared, the fallback chosen by a usage error.
- **Docs:** README, walkthrough, CHANGELOG.

### Phase 5. Try it on the team's solution, then graduate

- Run each phase's build in the Extension Development Host against the team's solution: the groupings, Find, Filter,
  refresh time.
- Fold this doc into `docs/design/graph-command.md` (a "VS Code Graph view" section) with a History, and delete it.

## Decisions

- **GV1. Show: Deployments by default, All documents on request.** Decided 2026-12-07 with the team.
- **GV2. Customers are tenants; Tenant is the default grouping.** Decided 2026-12-07 with the team (customers);
  default proposed.
- **GV3. Templates once, apart, with Used by** (D4). Proposed; open for the team.
- **GV4. Search over every value the graph returns**, by Find and Filter (D5). Decided 2026-12-07: no new labels.
- **GV5. The CLI adds the grouping values and `--edges` to `graph nodes`** (D7), so the view needs one call.
  Proposed.
- **GV6. Against a 2.16 CLI the view runs its calls in parallel** (D6), so the new tree does not make a refresh
  slower. Proposed.

## Questions for the team

- **Templates:** apart, each showing which deployments use it (proposed), or a copy inside every layer and tenant of
  the deployments that use it?
- **Default grouping:** Tenant (proposed), or Layers once the CLI gives it?

## Out of scope

- **Folders of a remote checkout outside the solution root.** Group by Folder reads a document's `path`, which
  is absolute for such a document, so it groups by the absolute folders (on Windows, not at all). The CLI could
  give the path relative to the folder the document was discovered in, as the path checks take it. Found in code
  review; left until a team uses such a checkout.
- **A view that starts from one deployment** and shows everything it uses (`graph reach`). Find and a deployment's
  references cover most of it; revisit once grouping is in use.
- **Grouping by two properties at once** (Tenant › Ring). Layers already nests; a general "group by A then B" waits
  for a team that asks.
- **Auto-refresh.** The view still refreshes on request.
- **strata's start-up time** (about 5 seconds per call on the team's machine). D6 avoids paying it more often; making
  it shorter is its own work.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) — `strata graph` became a command group;
  `graph nodes` lists every document.
- [graph-command.md](../design/graph-command.md) — the graph commands this view reads.
- [path-conventions.md](../design/path-conventions.md) — `spec.paths`, the named segments D7 hands out.

## Changelog

- 2026-12-07: Created from the team's request, with the options read from their solution.
- 2026-12-07: Customers are tenants; Show switch with Deployments as the default (GV1); templates in a group of
  their own (proposed, GV3); search over every value the graph returns (GV4).
- 2026-12-07: Phase 1 built: the tree, Show, Group by (Tenant, Folder, Kind, Flat), Templates with Used by, the
  calls in parallel, and the extension's first unit tests.
- 2026-12-07: Phase 4 built: Layers, Shared, the wider search, one call against 2.17 with the older calls as
  the fallback.
- 2026-12-07: Phase 3 built: `graph nodes` gives the grouping fields and `data.conventions`, and `--edges`. Measured:
  the one call takes as long as the three parallel ones (D6 corrected).
- 2026-12-07: Phase 2 built: Find, Filter and Clear Filter; a template matched through its users; a filtered tree
  expanded.
- 2026-12-07: Design (D1-D8) and implementation plan (phases 1-5). Measured a CLI call at about 6 seconds on the
  team's solution, so the view makes one call on 2.17 and parallel calls before (D6, GV5, GV6).
