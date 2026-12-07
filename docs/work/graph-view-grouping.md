# Graph View Grouping and Search — Work

- Status: draft
- Last updated: 2026-12-07

## Overview

The VS Code extension's **Graph** view is one flat list: one entry per document that names another document, sorted
by `kind/name`, each expanding to the references it makes. A team using it on a real solution asked for a tree
instead: grouped by the solution's layering, its folders, or a grouping of their own (by customer, say), with a way to
search for their deployment. The list only grows as deployments are added.

This doc designs a **Group by** switch for the Graph view and a search that reaches every document whatever the
grouping. Nothing is built yet.

## The problem, measured on a real solution

The integration configuration repository of the team that asked (read 2026-12-07, strata 2.16):

| | Count |
| --- | --- |
| Documents | 219 |
| Edges | 396 |
| Top-level entries in the Graph view today | 113 |
| Deployments | 56 (13 of them `partial` templates) |
| Environments | 88 |

What that solution already says about its own structure:

- **Its folders are its layering.** Deployments and their environments live at
  `deploy/hubs/{hub}/{spoke}/{project}/{ring}`, and the configuration's `spec.paths` declares that as four path
  conventions (`hub-path`, `spoke-path`, `project-path`, `ring-path`), each segment with a `pattern` and a
  `description` ("Spoke: one subscription…", "Ring of the project…"). The templates the leaves extend live under
  `stacks/`, the tenants under `customers/{code}`.
- **Layers are declared on the templates.** `stacks/*/deployment.yaml` declares
  `layers: { follows: spoke-path, segments: { hub: "${param:spoke.hub}", ... } }`; a leaf gets the values through
  `extends` and its parameter set.
- **`tenant` is set on deployments** (43 of 56; the 13 templates hold `${param:...}`). The customer is the tenant
  code; the project segment (`<tenant>p<nn>`) is one customer project.
- **`ring` and `wave` are not used** (`null` on every deployment). The ring is a folder segment instead.
- **`meta.labels` carry only `version`.** `meta.tags` repeat hub, spoke, tenant and project as a flat list
  (`["deployment", "zone-eu", "contoso-001", "contoso", "contosop01"]`): useful to search, not to group,
  since a tag does not say which level it is.

So for this team, "group by layering" and "group by folder" give the same tree; the difference is whether the levels
carry their names (`hub`, `spoke`, `project`, `ring`) or only the folder names.

## Current Design / Progress

### What the extension can read today

| Command | Gives | Covers |
| --- | --- | --- |
| `graph edges` (called today) | `source_kind`, `source_name`, `path` (relative to the root), the edges | Documents that name something |
| `graph nodes` (2.16, not called yet) | `kind`, `name`, `path`, `in`, `out` | Every document |
| `deploy list` (called by the deployment picker) | `tenant`, `ring`, `wave`, `workspace`, `environments`, `partial` | Deployments |

No command gives a document's layer segments, its labels or its tags.

### The tree, with a Group by switch

The view keeps what it shows under a document (its references, tagged by `via`) and changes only what sits above the
documents. Every grouping ends in the same document items, so search, refresh and the Unreferenced group work the
same in each.

```text
GRAPH                                          [Group by: Layers]  🔍  ⟳
  ▸ Unreferenced (4)
  ▾ hub: zone-eu
    ▾ spoke: contoso-001
      ▾ project: contosop01
        ▸ ring: dev        (3)
        ▾ ring: prd        (4)
            deployment/api-contoso-001-contosop01-prd     in 0 · out 6
            environment/api-contoso-001-contosop01-prd-env
            ...
  ▸ hub: zone-us
  ▸ Not in a layer   (stacks/, customers/, providers/, ...)
```

**Groupings** (decision GV1 picks which ship first):

| Grouping | Levels | Source | CLI change |
| --- | --- | --- | --- |
| **Kind** | `deployment` › documents | `kind` | None |
| **Folder** | `deploy` › `hubs` › `zone-eu` › … (a chain of single-child folders shown as one, as the Explorer does) | `path` | None |
| **Layers** | `hub: zone-eu` › `spoke: contoso-001` › `project: contosop01` › `ring: prd`, segment descriptions as tooltips | Path conventions | Yes: GV4 |
| **Tenant** | `contoso` › documents; templates under "Templates (partial)" | `deploy list` | None for deployments; other kinds need GV4 |
| **Label** | the values of one label key, a setting (`strata.graph.groupByLabel: customer`) | `meta.labels` | Yes: GV4 |
| **Flat** | today's list | — | None |

A document a grouping cannot place goes in one trailing group named for why: "Not in a layer", "No tenant",
"No `customer` label". It is never hidden.

**The switch** is a **Group by…** button in the view's title bar. It opens a pick list of the groupings, with the
current one marked; the choice is kept per workspace and shown in the view's description (`Graph — Layers`). A
grouping the CLI cannot feed (Layers against a 2.16 CLI) is listed but disabled, with the reason.

### Search

Three ways, for different questions. The first is free; GV3 decides which of the other two ship.

1. **VS Code's own tree find** (`Ctrl+Alt+F`, or typing in the focused tree). Free, fuzzy, with a filter mode. It
   only searches items already loaded, so a match inside a collapsed group is not found. Good enough within an
   expanded branch; not the answer to "where is my deployment".
2. **Strata: Find Document** (search icon in the title bar, and the Command Palette). A searchable pick list of every
   document from `graph nodes`: `kind/name`, with the path and (with GV4) the layer segments, tenant and tags as
   description and detail, all matched by the pick list's own search. Choosing one reveals it in the tree, expanding
   its groups, and selects it; a second action opens the file. Reaches every document whatever the grouping, and
   is the fast path for "take me to `api-contoso-001-contosop01-prd`".
3. **A filter on the tree** (funnel icon). Type `contoso`: the tree keeps the documents whose name, path, segments,
   tenant or tags contain it, with their groups, and the view shows `Filtered: contoso — 23 documents` with a
   clear button. The answer to "show me everything for this customer", in any grouping.

### What the extension needs to change

- Register the view with `createTreeView` instead of `registerTreeDataProvider`: revealing an item, the filter
  message and the description need the `TreeView` object.
- Give every item a stable `id` (group: grouping and path of values; document: `kind/name`), and implement
  `getParent`, so reveal works and expansion survives a refresh.
- Read `graph nodes` beside `graph edges`, so a document with no outgoing reference is in the tree too (today it
  is only in the tree when it names something). Against a CLI before 2.16, the documents come from the edges, as
  today, and the switch offers Flat, Kind and Folder.
- Read `deploy list` for the Tenant grouping (the deployment picker already calls it; share the result).

## Decisions to make

- **GV1. Which groupings ship first.** Proposed: Flat, Kind, Folder and Tenant in the first release, with no CLI
  change; Layers and Label when the CLI gives what they need (GV4). Folder is the default: in a solution that
  follows its path conventions it already is the layering.
- **GV2. The default.** Folder (proposed), or Layers when the solution declares path conventions and the CLI can
  give them. Changing the default later moves everyone's tree; the choice is kept per workspace once made.
- **GV3. Search.** Proposed: Find Document (2) and the filter (3) both; they answer different questions and share
  the same matching text. The built-in find (1) needs nothing.
- **GV4. What the CLI adds to `graph nodes`.** Proposed: each row gains
  - `layers`: the path convention that matches the document's directory with the most segments, and the values it
    captures: `{"follows": "ring-path", "segments": {"hub": "zone-eu", ...}}`, for every document under a
    convention's scope (environments too, not only deployments); `null` outside every scope. A deployment's own
    declared `layers.segments`, resolved, would agree (strata validates that they do); the path is the one source
    that covers every kind. Reuses `utils/path_conventions.py`'s `match_directory()`.
  - `tenant`: the resolved tenant of a deployment, `null` for other kinds.
  - `labels` and `tags` from `meta`, as written.
  - the convention's segment names and descriptions, once, in `data` (for the level names and tooltips).
  `docs/design/path-conventions.md` says segments are "never auto-populated from the real path … (no consumer of a
  derived value exists yet)": this is that consumer. It is read-only and changes no validation.
- **GV5. Templates.** The 13 `partial` deployments under `stacks/` have no layer values of their own. Proposed: they
  group by their folder like any document, and the Tenant grouping puts them under "Templates (partial)".
- **GV6. Counts on groups.** Proposed: each group shows how many documents it holds (`ring: prd (4)`); nothing
  more, so a refresh stays cheap.

## Out of scope

- **A view that starts from one deployment** and shows everything it uses (`graph reach`, `graph edges --from`).
  A good companion to grouping, but a separate view; revisit once grouping is in use.
- **Grouping by more than one property at once** (Tenant › Ring). The Layers grouping already nests; a general
  "group by A then B" is a later step if a team asks.
- **Auto-refresh.** The view still refreshes on request.

## Questions for the team

- **Customer:** is "customer" the tenant code, or the project (`<tenant>p<nn>`)? Layers shows both levels; Tenant
  shows only the first.
- **Deployments or everything:** when looking for "my deploy", do you want only deployments in the tree, or also
  their environments and the documents they share? (Proposed: everything, with Kind as a grouping.)
- **Templates:** should the `stacks/` templates sit with the layers they serve, or apart?
- **Search text:** would you search by deployment name, by customer code, by tag, or by path?

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md) — `strata graph` became a command group;
  `graph nodes` is the one that lists every document.
- [graph-command.md](../design/graph-command.md) — the graph commands this view reads.
- [path-conventions.md](../design/path-conventions.md) — `spec.paths`, the named segments GV4 would hand out.

## Changelog

- 2026-12-07: Created from the team's request, with the options measured on their solution.
