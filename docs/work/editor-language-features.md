# Editor Language Features - Work

- Status: in-progress
- Last updated: 2026-12-18

## Overview

The strata CLI covers the whole lifecycle, from `sln init` to `audit changes`, and the VS Code extension shows
three of its answers beside the code: the reference graph, integration readiness and policies. Inside the YAML editor
itself the extension does nothing yet: no link, no go-to-definition, no find references, no hover, no completion, no
quick fix. It registers none of those providers. The editor's schema hover and completion come from the Red Hat YAML
extension through the schemas strata exports ([schema-export.md](../design/schema-export.md)).

A senior DevOps engineer who opens a solution expects to move through it as through code: from a reference to the
document it names, from a document to everything that uses it, from a token to where its value comes from. This doc
collects what the CLI and the extension still miss for that engineer (see [Ideas](#ideas)), and designs the first
one, reference navigation (see [Design: reference navigation](#design-reference-navigation)), then token hover and
completion (see [Design: token hover and completion](#design-token-hover-and-completion)), quick fixes (see
[Design: quick fixes](#design-quick-fixes)) and renaming a document (see [Design: rename](#design-rename)).

## Current Design / Progress

P1 to P7 are built on `feat/editor-navigation`.

- **P7:** `strata graph rename KIND/NAME NEW_NAME [--write]`
  ([graph-command.md](../design/graph-command.md#rename), `controllers/document_rename.py`,
  `edge_spans(names_only=True)` for the name inside a token, `YamlSpans.offset()`), and in the extension
  `documentRename.ts` (pure) and `renameProvider.ts`: F2 on a `meta.name` or a reference. On a copy of `config/`,
  renaming `artifact/example-api` changes four files (its name, a token, a pin key, a `store: artifact` variable),
  lists three comments that mention it, and the solution validates as before. On cfg-int every one of the 396
  edges is placed, so no rename there is refused for a reference without a place.

- **P6:** findings carry `fixes` (`Fix`, `FixAction` in `utils/diagnostics.py`), and `validate --spans` gives each its
  text edits ([validate-command.md](../design/validate-command.md#fixes), `YamlSpans.replacement()` and
  `YamlSpans.removal()`); in the extension `quickFixes.ts` (pure) and `quickFixProvider.ts`, behind
  `strata.quickFixes`. Seven codes have a fix. On a broken copy of `config/`, a misspelt provider offers its two
  close names and a stale chart pin its removal, two lines whole; the pin's two findings (`stale_pin`,
  `version_pin_unused`) share one light bulb entry.

- **P5:** `strata values tokens [DEPLOYMENT]... --spans`
  ([values-secrets-command.md](../design/values-secrets-command.md#values-tokens-what-a-token-can-name),
  `controllers/token_catalog.py`, `YamlSpans.declaration_span()`), and in the extension `tokenIndex.ts` (pure) and
  `tokenAssist.ts`: hover grouping deployments that agree, completion of kinds and keys, `strata.tokenHover` and
  `strata.tokenCompletion`. On `config/`, 86 rows for 4 deployments in about 4.5 seconds; every declaration placed
  but `${deployment:file}`, which no field writes. `${var:API_IMAGE_TAG}` shows `1.4.2` for the two deployments that
  pin it and `1.0.0` for the two that do not.

- **P4:** `strata validate --spans` places each finding
  ([validate-command.md](../design/validate-command.md#where-a-finding-belongs)), and the extension uses it, keeping
  `findFieldRange()` only as the fallback for an older CLI or an unplaced finding. A finding now names its document
  (`document`, `kind/name`): set at the 111 places a check reports on an `IndexEntry`, by the loader, and through
  `Diagnostics.extend()`. A missing field is placed on its nearest parent's key, a short form on its value. On a
  broken copy of `config/` every one of the 17 findings is placed, the second resource of `resources/networking.yaml`
  included, which the heuristic put on the first. Found on the way: the extension filed findings on
  `path (document N)`, a file that does not exist; fixed.

- **P3:** a CodeLens above each document's `meta.name`, behind `strata.referenceCodeLens` (off by default):
  `N references` when something names it, and `Reveal in Graph`.

- **P2:** document links, Go to Definition and Find All References in the extension
  ([graph-command.md](../design/graph-command.md#reference-links-in-the-editor)), from the spans the Graph view now
  asks for; a save reloads them (`strata.linkReferences`). On haven every resolved reference (63) becomes a link.
  Find All References came with P2 rather than P3: it is one more provider over the same index.
- **P1:** `strata graph edges --spans` and `graph nodes --spans`
  ([graph-command.md](../design/graph-command.md#spans)). On `config/` (43 edges, 36 documents) and haven (63 edges,
  55 documents) every edge and every name gets a span, and the walk adds no measurable time to the call. Short forms the
  model reads into a longer one (`- azure-main` for `- provider: azure-main`) are placed at the short value.

What exists besides:

| Area             | CLI                                                                                            |
| ---------------- | ---------------------------------------------------------------------------------------------- |
| Author           | `sln init/update`, `validate`, `render`, `path get/list`, `graph edges/nodes/reach/unreferenced` |
| Values           | `values list/get/resolve/set/generate/rotate/status/mask`                                      |
| Versions         | `version new/set/show/update/digest`, `promote status/view/apply`                              |
| Build and deploy | `build run`, `deploy list/steps/setup/check/plan/apply/run/destroy/output/verify/images/status/report/explain` |
| Governance       | `policy list/check/findings`, `integration list/check`, `audit status/changes`                 |

| Area        | VS Code extension                                                                                       |
| ----------- | ------------------------------------------------------------------------------------------------------- |
| Views       | Graph ([graph-command.md](../design/graph-command.md#the-vs-code-graph-view)), Integrations, Policies ([vscode-integrations-policies-views.md](../design/vscode-integrations-policies-views.md)) |
| Diagnostics | `strata validate` on save, mapped to a line by `fieldLocation.ts`                                       |
| Navigation  | From a Graph row only: Open Reference Location, Go to Referenced Document, Reveal in Graph              |
| Other       | Deployment picker in the status bar, Update Solution Files, a walkthrough                               |

## Ideas

Ranked by how often an engineer would reach for it. Each becomes its own phase or its own doc once started.

1. **Reference navigation in the editor.** Ctrl+click from `workspace: core` or `${value:module.api.image}` to the
   document it names; F12 and Peek; Shift+F12 on a document's `meta.name` for everything that uses it. Designed
   below.
2. **Drift detection for scheduled pipelines.** `deploy plan` exits 0 whether or not there are changes, so a nightly
   job cannot tell "no changes" from "drift" without reading `_review.json` (`--summary`). An opt-in exit code for
   changes, as Terraform's `-detailed-exitcode`, but not 2: strata already exits 2 for bad arguments.
3. **Compare two deployments.** A diff of the resolved documents, values (secrets masked) or pins between, say, tst
   and prd, before a promotion. `promote status` covers pins only; `render` shows one document.
4. **Run from the editor.** A task provider (or commands) for `validate`, `build run`, `deploy plan` and `deploy run`
   on the selected deployment, in a terminal, so problem matchers and the deployment picker apply.
5. **Hover and completion for tokens.** Hover on `${var:X}`, `${secret:X}` or `${output:step.key}`: where the value
   comes from (store, document, step), the value itself for a variable, masked for a secret. Completion of step names
   and keys inside `${output:`, of variable keys inside `${var:`.
6. **Quick fixes for diagnostics.** A code action per diagnostic that has one obvious fix: add a missing `hosts`
   entry, remove an unused one, add a missing document stub. Needs a fix hint in the diagnostic envelope, so the
   rule stays in the CLI.
7. **A deployment status view.** `deploy status` and `audit status` as a panel: what ran where, when, with which pins,
   and whether it still matches.
8. **Shell completion for the CLI.** Click's completion (`_STRATA_COMPLETE`), documented for bash, zsh and
   PowerShell, with deployment and document names completed from the solution.

## Design: reference navigation

### What the engineer gets

| Feature                 | Gesture                                                                                 |
| ----------------------- | --------------------------------------------------------------------------------------- |
| **Document links**      | Every reference is underlined on hover; Ctrl+click opens the target at its `meta.name`. The tooltip names `kind/name` and its file. |
| **Go to Definition**    | F12 on a reference opens the target; Alt+F12 peeks it inline.                           |
| **Find All References** | Shift+F12 on a document's `meta.name` (or anywhere in its header) lists every field in the solution that names it. |
| **CodeLens** (later)    | `4 references · Reveal in Graph` above each `meta.name`.                                |

A reference here is any edge `strata graph edges` draws, whatever its `via`: an annotated field (`workspace: core`),
a `store: artifact` value, a `${artifact:}` or `${value:}` token, a version pin. An unresolved edge gets no link:
`strata validate` already reports it, and there is nothing to open.

### Facts the design rests on

- Each edge carries `source_kind`, `source_name`, `source_path` (absolute), `location` (a dotted path such as
  `spec.variables.2.value`), `target_kind`, `target_name`, `resolved` and `via`
  ([graph-command.md](../design/graph-command.md#edges)).
- The Graph view already loads every edge and every document in one call, `graph nodes --edges`. On `config/` (36
  documents, 43 edges) that call takes about 6 seconds on this machine, most of it start-up.
- Locations are dotted paths, not positions. Two helpers turn them into lines, both "best effort, not a parser":
  - `findFieldRange()` (`fieldLocation.ts`) finds the *first* line in the file with the path's last key, ignoring
    list indices and which document of a multi-document file it is in. For `spec.variables.2.value` it lands on the
    first `value:` in the file. Good enough to point a diagnostic at roughly the right place; wrong for a link.
  - `documentNameLine()` (`graphTree.ts`) finds a document's `meta.name` line in a multi-document file. Reliable for
    strata's layout, but a second YAML reading of its own.
- Some edges have no place in the file: a `reference` edge read from the resolved document names a field the file
  does not write when it came through `extends`.
- The VSIX ships no `node_modules` (`.vscodeignore`) and the extension has no runtime dependency and no bundler.
- The extension is a renderer: rules live in the CLI, the extension shows its answers
  ([vscode-integrations-policies-views.md](../design/vscode-integrations-policies-views.md)).

### Positions: who knows where a reference is

A link needs the exact span of the reference: the value of `workspace: core`, or just `${value:module.api.image}`
inside a longer string. Four ways to get it:

| Option                                    | For                                                     | Against                                                                 |
| ----------------------------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------- |
| A. The existing heuristic                 | No work                                                 | Wrong span for any repeated key; a wrong link is worse than none        |
| B. A YAML parser in the extension (`yaml`) | Positions in the unsaved text                           | First runtime dependency, so a bundler; a second path walker to keep in step with the CLI's `location` |
| **C. The CLI reports spans**              | One reader of the YAML; every consumer gets them; the extension stays a renderer | Spans describe the saved file; a little more CLI work per graph call |
| D. A language server (`strata lsp`)       | Live analysis of unsaved text, every LSP editor          | A long-running Python process, a new dependency (`pygls`), and a protocol to own; far larger than this feature |

**Proposed: C.** The CLI already knows the location; it is the only place that knows which document of a file and
which list entry a dotted path means. The span contract it publishes is what a language server would serve later,
so D stays open without throwaway work (open question 1).

### CLI contract

`graph edges` and `graph nodes --edges` gain `--spans`. With it, each edge whose location exists in the source file
as written gets a `span`, and each node gets a `name_span`, the span of its `meta.name` value:

```json
{
  "source_kind": "deployment", "source_name": "prd", "location": "spec.workspace",
  "target_kind": "workspace", "target_name": "core", "resolved": true, "via": "reference",
  "span": { "line": 7, "column": 14, "end_line": 7, "end_column": 18 }
}
```

- **Coordinates.** 1-based lines and columns, end exclusive, in the file as saved. Columns count UTF-16 code
  units, as VS Code and the Language Server Protocol do, so a character outside the Basic Multilingual Plane before
  a reference does not shift it. Lines break at `\n`, `\r\n` and `\r`, as VS Code breaks them; a byte-order mark is
  not counted. The extension subtracts one.
- **The span is the reference, not the field.**
  - `reference` and `store`: the value naming the target, without its quotes. When the value holds more than the
    name, the name inside it.
  - `token`: the whole `${value:...}` or `${artifact:...}` token naming the target, inside a longer or block scalar
    too. Two tokens naming the same target in one value get one span each, in order.
  - `pin`: the pin's key (`api:` under `spec.pins.charts`), which is the name.
- **A span only where the file names the target.** The walk checks the text it lands on: the value equals or holds
  the name, the token names the target, the pin's key is the name. Otherwise `span: null`, never a guess. That covers
  a location the file does not write (a field inherited through `extends`), a list position an `extends` merge
  shifted, a name a parameter set fills in (`${param:...}`), and a field whose Python name differs from its YAML key.
  The key is always present with `--spans`, so a consumer tells "no place" from "old CLI".
- **Short forms.** A value the model reads into a longer form (`- azure-main` for `- provider: azure-main`) is not
  at the edge's location; a shorter location is tried, and its value placed only when it is the name itself.
- **How.** For each source file holding an edge, compose the file once with PyYAML's composer (`yaml.compose_all`,
  which keeps a start and end mark per node), pick the document by `kind` and `meta.name`, and walk the location's
  segments through mappings and sequences. A key holding a dot (`app.kubernetes.io/name`) is matched as one segment.
  A token's span is found by searching the scalar's source text between its marks. Only with `--spans`, so other
  callers pay nothing.
- **One walk.** A new `yaml_spans.py` in `utils` holds the walk; `validate` can use it later for its diagnostics
  (phase P4).

### Extension

- **One reference index.** `referenceIndex.ts`, pure TypeScript with no `vscode` import, so `node:test` covers it:
  edges by source file (for links and definitions) and by target `kind/name` (for references), node `name_span`s by
  file. The Graph view's load fills it; no extra CLI call.
- **Providers**, registered for `{ scheme: 'file', language: 'yaml' }` and answering only for files the index knows:
  `DocumentLinkProvider`, `DefinitionProvider`, `ReferenceProvider`. A link's target is the target file with a
  `#L<line>` fragment at its `name_span`; a definition is a `Location` at that span.
- **Find All References on a document.** On a reference, its target. Elsewhere, the document between the file's
  `---` markers around the cursor, read from the open text; without markers, the nearest `meta.name` above.
- **Staleness.** Spans describe the saved file. A dirty document, or one saved since the last load, gets no links and
  no definition. A save reloads the index a second after the last save, with the call the Graph view makes, which
  refreshes the tree too. `strata.linkReferences` turns off the providers and the reload.
- **Older CLI.** A CLI before 2.20 rejects `--spans`; the client asks again without it and stops asking for the
  session. No links then: the heuristic is not used for them. The Graph view's own commands keep working as they do.

### Tests

- pytest for `yaml_spans.py`: multi-document files, nested lists, quoted, flow and block scalars, a token in the
  middle of a string and two tokens in one, a location inherited through `extends` (no span), CRLF files, non-ASCII
  text before the reference (columns in characters, not bytes).
- pytest for `graph edges --spans` and `graph nodes --edges --spans` JSON on a small solution.
- `node:test` for `referenceIndex.ts`: lookups by file and by target, the nearest-document rule, dirty documents.

### Phases

| Phase | Scope                                                                                                               |
| ----- | ------------------------------------------------------------------------------------------------------------------- |
| P1    | CLI: `yaml_spans.py`, `--spans` on `graph edges` and `graph nodes --edges`, docs in `graph-command.md`              |
| P2    | Extension: reference index, document links, Go to Definition and Find All References, refresh on save             |
| P3    | Extension: CodeLens behind a setting (`strata.referenceCodeLens`, off by default)                                  |
| P4    | `validate --spans`, findings naming their document, the extension placing problems with them                     |
| P5    | `values tokens`; the extension's hover and completion for tokens                                                   |
| P6    | `fixes` on findings and their edits under `validate --spans`; the extension's quick fixes                          |
| P7    | `graph rename`; F2 in the extension                                                                                |

## Design: token hover and completion

### What the engineer gets

| Feature        | Gesture                                                                                              |
| -------------- | ---------------------------------------------------------------------------------------------------- |
| **Hover**      | The pointer on `${var:REGION}` shows, per deployment, the store, the value, and the environment that declares it, with a link to the declaration. The selected deployment comes first. |
| **Completion** | Typing `${` offers the token kinds; `${var:`, `${secret:`, `${feature:`, `${deployment:`, `${artifact:` and `${output:` offer what each can name. |

The value depends on the deployment: `REGION` is `westeurope` in one and `northeurope` in another. A hover that showed
one value would hide the question an engineer most often asks of a token, so it shows every deployment, as a table.

### Facts the design rests on

- **Values are declared, not only resolved.** `var`, `secret` and `feature` keys are declared in environments, each
  with a store and a value or a reference (`values list --declared-only`, `value_controller.list_values()`). A
  `constant` store holds the value itself; any other store holds a reference: an environment variable's name, a vault
  secret's name, an artifact. All of it is in the documents: no store is contacted.
- **A `constant` secret's value is the secret.** `values list --declared-only` prints it today. The hover never does:
  the CLI masks it (`mask_secret()`), so the rule stays in the CLI.
- **The other kinds are computed offline too.** `${deployment:KEY}` by `semantic_checks.deployment_tokens()`,
  `${artifact:NAME.FIELD}` by `artifact_tokens.artifact_token_values()` with the pin that won
  (`effective_artifact_tag()`), steps by the deployment's workspace (`spec.execution`). Output keys are not declared
  anywhere: they exist only after a step ran ([output-declarations.md](../design/output-declarations.md)), so
  completion offers the step, not the key.
- **`${value:}` is already a link** (P2). Its hover is the link's tooltip. `${param:}` is a load-time token whose
  values come from parameter sets; left out of P5.
- **The token under the cursor is syntax**, the same `VALUE_TOKEN_PATTERN` in every file, so the extension finds it in
  the line itself. Hover and completion work in unsaved text: only the data comes from the saved solution.

### CLI contract

`strata values tokens [DEPLOYMENT]... [--spans] -o json`: what each token can name, per deployment, with no store
access. Without `DEPLOYMENT`, every deployment that is not partial. One row per token and deployment:

```json
{"token": "var:REGION", "kind": "var", "key": "REGION", "deployment": "prd",
 "store": "constant", "value": "westeurope", "ref": null, "description": "...",
 "source": {"kind": "environment", "name": "prd", "path": "environments/prd.yaml"},
 "span": {"line": 18, "column": 12, "end_line": 18, "end_column": 18}}
```

- **`value`** is the value when the solution holds it: a `constant` variable or feature, a `${deployment:}` built-in,
  an artifact's effective field. `null` for a secret, always, and for a value a store holds.
- **`ref`** is what the store is asked for (`EXAMPLE_DB_PASSWORD`, a vault secret name, an artifact name). A
  `constant` secret's `ref` is the secret, so it is masked.
- **`source`** is the document to edit: the environment whose declaration won the merge (`value_sources()`), the
  deployment for a built-in, the version document whose pin won or the artifact for an artifact field, the workspace
  for a step.
- **`span`**, with `--spans`: the declaration's key in `source` (`key: REGION`, the step's `name:`, the deployment's
  field), `null` when that file does not write it (a field inherited through `extends`).
- **Kinds:** `var`, `secret`, `feature`, `deployment`, `artifact` and `output` (one row per step: `key` is the step
  name, `value` `null`).
- **Valid solution only**, as every `values` command: an invalid one exits 3 with its findings. The extension keeps the
  last answer it had, so a typo elsewhere does not take the hover away.

### Extension

- **One token index.** `tokenIndex.ts`, pure TypeScript with no `vscode` import, tested with `node:test`: the token
  at a column of a line (escaped `$${` skipped), the hover's Markdown for a token, and the completion context and
  candidates for the text before the cursor.
- **Hover**: a table of deployments, value (or store and `ref`) and the declaring file, linked to its span.
  Deployments that show the same value from the same declaration share a row, so twenty deployments on one value are
  one line. The selected deployment's row (the status bar's picker) first, its name in bold; past ten rows, the
  rest are counted, not listed; the deployments that cannot resolve the token are named. A token no deployment
  declares says so; a `${output:}` names the step and says its keys exist after a run.
- **Completion**: after `${`, the kinds, each with one line of help. After `${KIND:`, the keys any deployment
  declares, the selected deployment's value as the detail; `${output:` the steps; `${artifact:` `NAME.FIELD`. A `}`
  is added when the next character is not one.
- **When it loads.** On the first hover or completion, then after each save (with the graph refresh). The index is
  keyed by token, not by position, so a dirty document is served.
- **Settings:** `strata.tokenHover` and `strata.tokenCompletion`, both on by default.
- **Older CLI.** A CLI before 2.20 has no `values tokens`; the client stops asking and both features stay silent.

### Tests

- CLI: rows per kind; a `constant` secret masked; `source` the winning environment of a tenant's and a deployment's;
  spans on a declaration, `null` for an inherited one; an artifact pinned by a version; one deployment or all; exit 3
  on an invalid solution.
- `node:test` for `tokenIndex.ts`: the token at a column, escapes, the hover table and its ordering, completion
  contexts and candidates.

## Design: quick fixes

### What the engineer gets

The light bulb (**Ctrl+.**) on a problem offers the change that settles it, when there is one obvious change: the
name the message suggests for an unknown one, or removing what is stale. Applied as an ordinary edit, so **Ctrl+Z**
undoes it, and the save that follows validates again.

### Facts the design rests on

- **The CLI already knows most fixes.** Of 251 finding codes, a few say what to write ("did you mean 'azure-main'?")
  or name an entry that only needs to go (a pin whose target is gone). Most need a decision: which environment
  declares a missing key, which of two conflicting pins wins, whether to delete a whole document. Those keep their
  hint, and get no fix.
- **A fix is about the document; an edit is about the text.** The check that finds the problem knows the location and
  the new value, not how the file is written. `YamlSpans` knows the text (P1, P4). So a check states a `Fix` and the
  JSON reporter turns it into edits, under `--spans`, as it places findings.
- **Editing YAML text keeps comments and layout**, which a load and dump would lose. Two edits are enough here: write
  a scalar, or delete whole lines.

### CLI contract

[validate-command.md, "Fixes"](../design/validate-command.md#fixes): `fixes` per finding, `title`, `action`
(`replace` or `remove`), `location`, `value`, `expected`; with `--spans`, `edits` (`[{"span", "text"}]`) or `null`
where no tidy edit exists. The first codes: `unknown_reference`, `unknown_remote`, `remote_integration_unknown`
(replace), `stale_pin`, `version_pin_unused`, `version_listed_twice`, `param_unused` (remove).

### Extension

- **`quickFixes.ts`**, pure and tested with `node:test`: which fixes to offer (those with edits; the only one of its
  problem is preferred, for Auto Fix), one entry for the same fix of two problems, and whether a replacement still
  reads what the CLI expected.
- **`quickFixProvider.ts`**: a `CodeActionProvider` for YAML files, building a `WorkspaceEdit` from the edits.
- **Stale spans.** The spans are the file as the last run read it. No fix is offered in a file with unsaved changes,
  or saved since that run (until the next run ends), and a replacement is checked against the text it replaces.
- **Setting:** `strata.quickFixes`, on by default. An older CLI gives no `fixes`, and the light bulb stays empty.

### Tests

- CLI: `Fix` in JSON and through `Diagnostics.extend()`; `replacement()` and `removal()` (quotes, the comment of the
  next entry, a list dash, the last line without a break, flow collections, the only entry); `validate --spans`
  applying each edit to its file gives the fixed file; no edits without `--spans`; a fix per code in its check's
  tests.
- `node:test` for `quickFixes.ts`.

### Later

- **A key misspelt** (`provisoners`, pydantic's `extra_forbidden`): a rename, once the schema error suggests the field.
- **A missing document**: creating a file means choosing its path and a minimal `spec`, a decision for the engineer.
- **An undeclared token key**: which environment should declare it is a decision too.

## Design: rename

### What the engineer gets

F2 on a document's `meta.name`, or on a reference to it, asks for the new name and renames the document and every
reference to it, across files, as one edit: Shift+Enter previews it, Ctrl+Z undoes it. A name is how every document
is found (ADR-0015), so renaming one by hand means finding every field, token and pin that names it; Find All
References (P2) lists them, and this changes them.

### Facts the design rests on

- **The graph is the list.** Every place the solution names a document is an edge pointing at it
  (`build_reference_graph(conditional=True)`), and P1 placed every edge on `config/`, haven and cfg-int. A rename
  is that list with the new name written over each span.
- **Not every span is the name.** A token's span is the whole `${artifact:api.image_ref}` (the link wants it), so the
  rename takes the token pattern's `name` group. An `images` pin is drawn to the module that runs the service, but
  its key is the service's name: it is left.
- **An inherited reference is no edge of its own.** A deployment that `extends` a base naming a workspace has no edge
  to it; the base's written field is the one edge, and renaming it renames the inheritance. A reference the graph
  finds but cannot place (a name a parameter set fills in) is where a rename could miss: it refuses.
- **Names leak beyond references.** A parameter set value, a label, a comment or a document of another kind can
  hold the same word, and only the engineer knows whether it means this document. A deployment's name keys its state
  and audit records. Files are found by content, not by name, but a path convention may expect the name.

### CLI contract

[graph-command.md, "Rename"](../design/graph-command.md#rename): `data.edits[]` (`path`, `span`, `text`, `document`,
`location`, `via`), `data.mentions[]` and `data.written`; refusals as errors with exit 3 and no edits; usage errors
(exit 2) for no such document, a taken, invalid or unchanged name; `rename_other_mentions`,
`rename_path_named_after` (information) and `rename_deployment_identity` (warning). Without `--write` it writes
nothing: the editor applies the edits itself, so the rename sits in its undo stack.

### Extension

- **What is under the cursor** comes from the reference index (P2): a link's target, or a placed `meta.name`
  (`ReferenceNavigation.renameTarget()`). A file changed since the index was built asks for a save; so does any
  unsaved YAML file at rename time, since the CLI reads the files as saved.
- **`documentRename.ts`**, pure and tested with `node:test`: the CLI's answer as an outcome (refused with its
  message, or edits with warnings to confirm and notes to show), and the name's range inside a token for the rename
  box.
- **`renameProvider.ts`**: `prepareRename` (the name's range and placeholder, or why not here), `provideRenameEdits`
  (the CLI, a modal for a warning, the edits as one `WorkspaceEdit`, the notes as a message).
- **No new setting**: it follows `strata.linkReferences`, as the links it starts from.

### Tests

- CLI: the edits of each kind of reference, a token's name only, nothing written without `--write`; `--write` gives
  a solution that validates; CRLF kept; an `images` pin left and listed as a mention; a deployment's warning; usage
  errors; a refusal for an unplaced reference and for a document that did not load, writing nothing.
- `YamlSpans.offset()` the inverse of a span start, in UTF-16 units.
- `node:test` for `documentRename.ts`.

### Later

- **Moving the file** when a path convention or the file name follows the name: a file operation in the same
  workspace edit (`WorkspaceEdit.renameFile`), once the CLI says where the file belongs.
- **Remote consumers**: a solution that names this one's documents through `@remote/` is not seen.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md): `strata graph` as a command group, the
  edges this feature reads.
- [ADR-0053](../decisions/0053-schemas-are-the-ai-readable-modelling-reference.md): the exported schemas, which give
  the editor its hover and completion through the YAML language server.
- [graph-command.md](../design/graph-command.md): edges, nodes, and the Graph view's calls and refresh.
- [vscode-integrations-policies-views.md](../design/vscode-integrations-policies-views.md): the extension as a
  renderer of CLI answers.

## Remaining Work / Open Questions

1. **A language server, and when?** `strata lsp` (pygls) would give live analysis of unsaved text and serve
   JetBrains, Neovim and others. Worth it once hover, completion or quick fixes need answers per keystroke. P5 and P6
   did not: the token under the cursor is read from the line, and a fix waits for the save. Until then the
   CLI-per-save model holds, and the span contract carries over.
2. **Refresh cost on save.** `graph nodes --edges` takes about 6 seconds on `config/`. Is a refresh per save
   acceptable on a large solution, or does the index need a narrower call (`graph edges --from` the saved file's
   documents, plus `--to` them)?
3. **`${output:step.key}` links.** Outputs name a step, not a document, so no edge exists. P5's hover names the step
   and links to its `name:`; output keys are known only after a run, so they are neither checked nor completed.
4. ~~**CodeLens default.**~~ Decided: off by default, as VS Code's own reference lenses are, since lenses make a long
   file taller; when on, the count shows only on a document something names (most deployments are named by nothing),
   and `Reveal in Graph` on every document.
5. **Remote references.** A `RemoteReference` names a solution manifest entry, not a document, and is not an edge.
   Link it to the manifest entry?

## Changelog

- 2026-12-18: P7 designed and built: `graph rename`, `document_rename.py`, a token's name group; `documentRename.ts`
  and `renameProvider.ts` for F2.
- 2026-12-18: P6 designed and built: `Fix` on findings, `YamlSpans.replacement()` and `removal()`, edits under
  `validate --spans`; `quickFixes.ts` and `quickFixProvider.ts`, `strata.quickFixes`.
- 2026-12-18: P5 built: `values tokens`, `token_catalog.py`, `tokenIndex.ts`, `tokenAssist.ts`; deployments that
  agree share a hover row; descriptions shown whole.
- 2026-12-18: P5 designed: `values tokens`, hover with a value per deployment, completion of token keys.
- 2026-12-17: P4 built: `Diagnostic.document`, `validate --spans`, `YamlSpans.finding_span()`; the extension's
  problems placed by span, and filed on the right file for a `(document N)` source.
- 2026-12-17: P3 built: the CodeLens, open question 4 decided (off by default, no count of 0).
- 2026-12-17: P2 built: `referenceIndex.ts`, `referenceNavigation.ts`, `strata.linkReferences`; Find All References
  moved into P2; the cursor's document found by `---` markers.
- 2026-12-17: P1 built: `--spans`, `utils/yaml_spans.py` and `controllers/graph_spans.py`; columns in UTF-16 units;
  a span only where the file names the target; short forms placed at the short value.
- 2026-12-17: Created. The CLI's and the extension's features today, eight ideas for a senior DevOps engineer, and a
  design for reference navigation: spans from the CLI (`--spans`), document links, Go to Definition and Find All
  References in the extension.
