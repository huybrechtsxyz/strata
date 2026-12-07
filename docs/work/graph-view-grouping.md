# Graph View Grouping and Search — Work

- Status: draft
- Last updated: 2026-12-07

## Overview

The VS Code extension's **Graph** view is one flat list: one entry per document that names another document, sorted
by `kind/name`, each expanding to the references it makes. That works for a small solution. At scale, with
deployments per customer, per project and per ring, the list grows with every deployment, and finding "my
deployment" means scrolling. A team using it on a real solution asked for a tree instead: grouped by customer, by the
solution's layering or by its folders, showing deployments by default, with a search.

This doc designs a **Group by** switch, a **Show** switch (deployments only, or every document) and a search that
reaches every document whatever the grouping. Nothing is built yet.

## What a real solution says about its own structure

The team's solution (read 2026-12-07, strata 2.16):

- **Customers are tenants.** Each customer is a `tenant` document under `customers/{code}`, and a deployment names its
  tenant (`spec.tenant`). "Group by customer" is "group by tenant".
- **Its folders are its layering.** Deployments and their environments live at
  `deploy/hubs/{hub}/{spoke}/{project}/{ring}`, and the configuration's `spec.paths` declares that as path
  conventions, each segment with a `pattern` and a `description`. A project is one customer project
  (`<tenant>p<nn>`), so tenant is the level above project.
- **Templates are partial deployments.** The leaves `extends` a template under `stacks/` (`partial: true`), which
  declares `layers` and `tenant` as `${param:...}`: a template has no tenant or layer values of its own, and one
  template serves leaves in every hub, spoke and project.
- **`ring` and `wave` are not used.** The ring is a folder segment instead.
- **`meta.labels` carry only `version`.** `meta.tags` repeat hub, spoke, tenant and project as a flat list
  (`["deployment", "zone-eu", "contoso-001", "contoso", "contosop01"]`).

## Current Design / Progress

### What the extension can read today

| Command | Gives | Covers |
| --- | --- | --- |
| `graph edges` (called today) | `source_kind`, `source_name`, `path` (relative to the root), the edges | Documents that name something |
| `graph nodes` (2.16, not called yet) | `kind`, `name`, `path`, `in`, `out` | Every document |
| `deploy list` (called by the deployment picker) | `tenant`, `ring`, `wave`, `workspace`, `environments`, `partial` | Deployments |

No command gives a document's layer segments, its labels or its tags, or which tenants use a shared document.

### The view

Two switches in the view's title bar, a search, and the same document items at the bottom of every grouping (each
expanding to its references, tagged by `via`, as today):

```text
GRAPH — Deployments · Tenant                     [Show] [Group by]  🔍  ⏷  ⟳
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
GRAPH — Deployments · Layers                     [Show] [Group by]  🔍  ⏷  ⟳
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

The view's title says what is shown and how (`Deployments · Tenant`); both choices are kept per workspace.

**Show** (GV1):

- **Deployments** (default): the deployments a pipeline runs, grouped; the templates they extend in their own group.
  Everything else is one click away: a deployment expands to its workspace, environments, tenant and version
  documents.
- **All documents**: every document from `graph nodes`, including the ones that name nothing, grouped the same way.
  A document a grouping cannot place goes in one trailing group named for why ("No tenant", "Not in a layer"). It is
  never hidden.

**Group by** (GV2):

| Grouping | Levels | Works with | CLI change |
| --- | --- | --- | --- |
| **Tenant** | `contoso` › documents | Deployments by `spec.tenant`; with All documents, a shared document under the tenant whose deployments use it, or under "Shared" when several do | None for deployments (`deploy list`); GV5 for All documents |
| **Layers** | `hub: zone-eu` › `spoke: contoso-001` › `project: contosop01` › `ring: prd`, the segment's description as tooltip | Documents under a path convention's scope | GV5 |
| **Folder** | `deploy/hubs/zone-eu` › `contoso-001` › … (a chain of single-child folders shown as one, as the Explorer does) | Every document | None |
| **Kind** | `deployment` › documents (useful with All documents) | Every document | None |
| **Flat** | today's list | Every document | None |

A grouping the CLI cannot feed (Layers against a 2.16 CLI) is listed but disabled, with the reason.

### Templates

A template (a `partial` deployment) is a shared definition: one file, used by many leaves across hubs, tenants and
projects. Proposed: **a Templates group of its own**, shown once, not inside every layer or tenant that uses it.

- **Why not in their layers.** A template has no layer or tenant values of its own (they are `${param:...}`), so it
  belongs to no single layer; placing it would mean a copy under every layer that has a leaf using it. To a DevOps
  engineer a copy under `contoso` › `prd` reads as "this is contoso's prd template", and an edit there is in fact an
  edit to every customer's deployments. Shown once and apart, a template's reach is visible: it is shared, and its
  blast radius is everything that extends it.
- **Access stays easy.** A leaf already expands to its `extends` reference, one click to the template. And a
  template in the Templates group expands to its references and to **Used by**: the deployments that extend it,
  grouped as the view is (so "which customers use this template" is one expand). This is `graph edges --to
  deployment/NAME`, already in 2.16.
- **Hiding them** is part of the Show switch: a third choice, **Deployments without templates**, for a team that
  never edits them from the editor (GV3).

### Search

Search matches every value the view knows about a document, not only its name: `kind/name`, path, tenant, layer
segments, tags and labels (GV4). A team needs to set nothing new: the values are the ones strata already reads. Three
ways in:

1. **VS Code's own tree find** (`Ctrl+Alt+F`, or typing in the focused tree). Free, fuzzy, with a filter mode. It only
   searches items already loaded, so a match inside a collapsed group is not found.
2. **Strata: Find Document** (search icon, and the Command Palette). A searchable pick list of every document,
   whatever the Show switch says: `kind/name`, with the path, tenant and layer segments as description and detail,
   all matched by the pick list's own search. Choosing one reveals it in the tree, expanding its groups (switching
   Show to All documents if it is not shown), and selects it; a second action opens the file. The fast path for
   "take me to `api-contoso-001-contosop01-prd`".
3. **A filter on the tree** (funnel icon). Type `contoso`: the tree keeps the documents whose values contain it, with
   their groups, and the view shows `Filtered: contoso` with a clear button. The answer to "show me everything for
   this customer", in any grouping.

### What the extension needs to change

- Register the view with `createTreeView` instead of `registerTreeDataProvider`: revealing an item, the filter
  message and the title description need the `TreeView` object.
- Give every item a stable `id` (group: grouping and the values above it; document: `kind/name`), and implement
  `getParent`, so reveal works and expansion survives a refresh.
- Read `graph nodes` beside `graph edges`, so All documents includes a document that names nothing. Against a CLI
  before 2.16 the documents come from the edges, as today.
- Read `deploy list` for the deployments, their tenant and `partial` (the deployment picker already calls it; share
  one result).

## Decisions

- **GV1. Show: Deployments by default, All documents on request.** Decided 2026-12-07 with the team.
- **GV2. Groupings, and which comes first.** Tenant (customers are tenants), Folder, Kind and Flat need no CLI change
  for Deployments and ship first; Layers, and Tenant with All documents, follow GV5. Proposed default grouping:
  **Tenant**, the team's own way to name a deployment.
- **GV3. Templates.** Proposed: one Templates group, each template expanding to its references and to Used by; a
  Show choice hides them. Open for the team (see Questions).
- **GV4. Search.** Find Document and the filter both, matching every value the graph returns (name, path, tenant,
  layer segments, tags, labels). No new labels needed: a team that uses labels finds them matched too.
- **GV5. What the CLI adds to `graph nodes`.** Proposed: each row gains
  - `layers`: the path convention that matches the document's directory with the most segments, and the values it
    captures: `{"follows": "ring-path", "segments": {"hub": "zone-eu", ...}}`, for every document under a
    convention's scope (environments too, not only deployments); `null` outside every scope. A deployment's own
    declared `layers.segments` would agree (strata validates that they do); the path is the one source that covers
    every kind. Reuses `utils/path_conventions.py`'s `match_directory()`.
  - `tenant`: a deployment's resolved tenant, a tenant document's own name, else `null`.
  - `tenants`: for any other document, the tenants of the deployments that reach it (the walk `graph reach` uses), so
    All documents can place it under one tenant, or under "Shared".
  - `partial`: for a deployment, whether it is a template.
  - `labels` and `tags` from `meta`, as written.
  - in `data`, once: each convention's segment names and descriptions, for the level names and tooltips.

  `docs/design/path-conventions.md` says segments are "never auto-populated from the real path … (no consumer of a
  derived value exists yet)": this is that consumer. It is read-only and changes no validation.

## Out of scope

- **A view that starts from one deployment** and shows everything it uses (`graph reach`). Find Document and a
  deployment's references cover most of it; revisit once grouping is in use.
- **Grouping by two properties at once** (Tenant › Ring). Layers already nests; a general "group by A then B" waits
  for a team that asks.
- **Auto-refresh.** The view still refreshes on request.

## Questions for the team

- **Templates:** a Templates group of their own, each showing which deployments use it (proposed), or each template
  shown inside the layers and tenants of the deployments that use it (several copies of one file)?
- **Default grouping:** Tenant (proposed), or Layers once the CLI gives it?

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) — `strata graph` became a command group;
  `graph nodes` lists every document.
- [graph-command.md](../design/graph-command.md) — the graph commands this view reads.
- [path-conventions.md](../design/path-conventions.md) — `spec.paths`, the named segments GV5 would hand out.

## Changelog

- 2026-12-07: Created from the team's request, with the options read from their solution.
- 2026-12-07: Customers are tenants; Show switch with Deployments as the default (GV1); templates in a group of
  their own (proposed, GV3); search over every value the graph returns (GV4); counts left out.
