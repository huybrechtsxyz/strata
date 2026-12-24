# Changelog — Strata VS Code Extension

All notable changes to this extension are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/); this project follows the same versioning as
the `strata` CLI it wraps: every strata release publishes the extension with the CLI's version. A
version with no section here made no change to the extension. For 1.x, see the
[v1 changelog](https://github.com/huybrechtsxyz/strata/blob/v1.11.2/src/vscode/CHANGELOG.md).

## [Unreleased]

## [2.20.0] - 2026-12-24

The editor features below need strata 2.20; against an older CLI the extension asks once, then works as before:
the Graph view without links, problems placed by key, and no hover, completion, quick fixes or rename.

### Added

- **References are links in the editor.** Every reference in a solution file (a field naming a document, a
  `${value:}` or `${artifact:}` token, a version pin) is underlined: Ctrl+click or F12 opens the document it names at
  its `meta.name`, Alt+F12 peeks at it. Shift+F12 lists every place that names a document. The
  positions come from `strata graph nodes --edges --spans`, so a file with unsaved changes has no links until it is
  saved; a save reloads the Graph view. The new setting `strata.linkReferences` turns both off.
- **Hover on a value token** (`${var:REGION}`, `${artifact:api.image_tag}`, `${deployment:tenant}`...) shows its value
  in each deployment, grouped where they agree, the selected deployment first, with a link to where it is declared.
  Secrets show their store, never their value. `strata.tokenHover`.
- **Completion of tokens.** `${` offers the kinds; `${var:`, `${secret:`, `${feature:`, `${deployment:`, `${artifact:`
  and `${output:` what each can name, with the selected deployment's value as the detail. `strata.tokenCompletion`.
- **Problems land on the field they are about.** The extension asks `strata validate` where each finding belongs,
  so a problem in the second document of a file, or about a field written twice, is underlined where it is, and a
  missing field underlines its parent.
- **Quick fixes for problems.** Where `strata validate` gives a fix with a finding, the light bulb offers it: the
  name it suggests for an unknown reference, removing a stale or unused pin, a repeated version or an unread
  parameter value. A file edited since the last validation offers none until it is saved. `strata.quickFixes`.
- **Rename a document with F2.** On a document's `meta.name`, or on a reference to it, F2 renames the document and
  every reference in the solution, as one edit Ctrl+Z undoes. Strata refuses when it would miss a reference, and
  says why; renaming a deployment asks first. Follows `strata.linkReferences`.
- **Reference counts above each document**, behind the new setting `strata.referenceCodeLens` (off by default):
  `N references` above a document's `meta.name` when something names it, which lists them inline, and
  **Reveal in Graph**, which selects the document in the Graph view.

### Fixed

- **Problems in the second and later documents of a file** were filed on a file that does not exist, so they never
  showed. They now show on the file.

## [2.18.1] - 2026-12-09

### Added

- **Go to the document a reference names.** A resolved reference in the Graph view has two buttons: **Go to
  Referenced Document** opens the document it names, on its `meta.name` line, also in a file of several documents;
  **Reveal Referenced Document in Graph** selects it in the tree, switching Show or clearing the filter when they
  hide it, as Find does. A click on the reference still opens the field that names it.

## [2.17.0] - 2026-12-08

Group by Layers, the Shared group, the wider search and the one call need strata 2.17; against an older CLI the
view works as before, with Layers listed as needing 2.17.

### Added

- **Group by Layers.** One level per segment of the path convention a document's folder matches
  (`hub: zone-eu` › `spoke: …` › `ring: prd`), each level's tooltip the segment's description from `spec.paths`;
  a document outside every convention goes under "Not in a layer".
- **Shared.** With every document shown and grouped by tenant, a document goes under the tenant whose deployments
  use it, and under **Shared** when several tenants' do.
- **Find and Filter match more.** Besides name, path and tenant: the tenants that use a document, its layer
  segments (`ring:prd`), its tags and its label values.
- **One CLI call per refresh.** Against strata 2.17 the view asks `strata graph nodes --edges` once instead of
  three commands, and loads every document with it, so Find and All documents need no further call.

### Changed

- **The Graph view is a tree.** It lists the deployments grouped by layers (with strata 2.17, when the solution
  declares path conventions; by tenant otherwise), each expanding to its references as before, instead of one flat
  list of every document. **Group by** in the view's title bar groups by layers, tenant, folder
  (a chain of single-child folders as one, as the Explorer shows them) or kind, or lists them flat; **Show** switches
  between deployments (the default), deployments without templates, and every document. The choices are kept per
  workspace, and the view's title says which are set. A grouping that cannot place a document puts it in a trailing
  group ("No tenant").
- **Templates in a group of their own.** The partial deployments the others `extends` are shown once, in a Templates
  group, each expanding to its references and to **Used by**: the deployments that extend it, grouped as the view is.
- **Find a document.** **Find** (the search icon, or **Strata: Find Document...**) lists every document, whatever
  Show says, matched on `kind/name`, path and tenant, and reveals the one chosen in the tree. When Show or the filter
  hides it, Show switches and the filter is cleared, and the status bar says so. The button on an item opens its file
  instead.
- **Filter the tree.** **Filter** (the funnel, or **Strata: Filter Graph...**) keeps the documents whose name, path or
  tenant holds every word typed, case ignored, with the groups above them, expanded. A template stays when a
  deployment that extends it matches, with only those under Used by; Unreferenced is filtered too. The view's title
  shows the filter, and the filled funnel clears it.
- **A refresh runs its CLI calls at the same time** (`graph edges`, `graph unreferenced`, `deploy list`, and
  `graph nodes` while every document is shown), instead of one after the other.

## [2.16.0] - 2026-12-07

Works with any strata 2.x CLI. The `store`, `token` and `pin` edges and the `extends` fix need CLI 2.16; an older
CLI draws only the fields that always name a document.

### Changed

- **The Graph view asks `strata graph edges`**, the command `strata graph` became in 2.16. A CLI from before the
  change is recognised from its answer, including one that refuses `--path`, and asked with `strata graph`
  instead.

### Added

- **Edges say how they were found.** A reference that is not a field that always names a document is tagged and
  coloured by how it was found: `store` (a `store: artifact` variable), `token` (a `${...}` token) or `pin` (a
  version pin). Its tooltip says what that means.
- **An Unreferenced group** at the top of the Graph view lists the documents nothing uses
  (`strata graph unreferenced`), each with the reason; a click opens the file. Against a CLI from before the group
  it asks `strata graph --unreferenced`, and when the list cannot be had the group is left out.

### Fixed

- **An environment's or tenant's `extends` is shown.** The CLI left that edge out of the graph until 2.16.

## [2.7.0] - 2026-11-14

### Added

- **A finding's hint in the Problems panel.** When strata says what to do about a finding, the hint is shown under
  its message (`Hint: ...`), in the Problems panel and the hover.

## [2.0.0] - 2026-11-02

The extension rebuilt for strata v2. It replaces 1.x on the same Marketplace listing.

### Changed (breaking)

- **Needs a strata v2 solution and CLI.** Activates on `strata.yaml` instead of
  `.strata/solution.json`, and runs the `strata` CLI 2.x.
- **1.x features not carried over:** the Workspace, Files, Repositories, Environments, Tools and
  Audit views; Build and Deploy commands; CodeLens; the `strata` task type; diagrams; the help
  pane; and the `@strata` chat participant. Build, deploy and audit run from the CLI; scaffolded
  agent skills replace the chat participant. To keep 1.x: in the Extensions view, open the gear
  menu on **Strata**, choose **Install Specific Version...**, pick **1.11.2**, then turn off
  **Auto Update** for it.

### Added

- **Get started walkthrough** (Help > Welcome): install the CLI, open a solution, validate,
  explore the graph, and turn on autocomplete and agent skills.
- **Update Solution Files command** (`strata.updateSolution`) — runs `strata sln update` after a
  modal confirmation, refreshing `.strata/` (including the JSON Schemas behind YAML autocomplete) and
  the strata agent skill (`.claude/skills/strata/`, unless its generated marker was removed), and
  creating any missing `.vscode/`/`.github/`/`.claude/` scaffold files. Other existing files are
  never overwritten. The changed files are listed in a new **Strata** output channel.
- **Workspace `.venv` auto-detection** — when `strata.cliPath` is left at its default (`"strata"`),
  the CLI wrapper now checks for `.venv`/`venv` (`Scripts/strata.exe` on Windows, `bin/strata`
  elsewhere) in the workspace folder before falling back to `PATH`. An explicit `strata.cliPath`
  override still always wins.
- **Validation diagnostics** — `strata validate` runs on save (debounced) and on
  **Strata: Validate Solution**; findings are grouped by source file and shown in the Problems
  panel, with the reported field path resolved to a line via a dotted-path heuristic
  (`fieldLocation.ts`).
- **Graph view** — a "Graph" tree view (Strata Activity Bar container) backed by `strata graph`:
  one entry per document, expanding to the references it declares; unresolved references are
  flagged. **Strata: Refresh Graph** re-runs it; clicking a reference opens its declaring file at
  that field via **Strata: Open Reference Location**.
- **Status bar** — shows the CLI version once resolved, or the reason it couldn't be (CLI not
  found, or any other failure), from a single `strata version` call.
- **Deployment selector** — a status bar item and **Strata: Select Deployment**, backed by
  `strata deploy list`; the choice is kept per workspace and scopes the two views below.
- **Integrations view** — `strata integration list`: readiness icon, type and tool version, the
  problems and what uses each integration; an inline action runs `strata integration check`.
- **Policies view** — `strata policy list`: phase, enforcement and last result per policy;
  inline actions run `strata policy check` (one, or all from the view title) and
  `strata policy findings`, whose findings appear as child rows (`[allowlisted]`/`[unrated]`
  marked, issue links clickable, 10 per target).
- **`strata.cliPath`** / **`strata.validateOnSave`** settings.
