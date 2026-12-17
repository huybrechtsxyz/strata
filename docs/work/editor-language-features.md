# Editor Language Features - Work

- Status: in-progress
- Last updated: 2026-12-17

## Overview

The strata CLI covers the whole lifecycle, from `sln init` to `audit changes`, and the VS Code extension shows
three of its answers beside the code: the reference graph, integration readiness and policies. Inside the YAML editor
itself the extension does nothing yet: no link, no go-to-definition, no find references, no hover, no completion, no
quick fix. It registers none of those providers. The editor's schema hover and completion come from the Red Hat YAML
extension through the schemas strata exports ([schema-export.md](../design/schema-export.md)).

A senior DevOps engineer who opens a solution expects to move through it as through code: from a reference to the
document it names, from a document to everything that uses it, from a token to where its value comes from. This doc
collects what the CLI and the extension still miss for that engineer (see [Ideas](#ideas)), and designs the first
one, reference navigation (see [Design: reference navigation](#design-reference-navigation)).

## Current Design / Progress

P1 to P4 are built on `feat/editor-navigation`.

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
   JetBrains, Neovim and others. Worth it once hover, completion and quick fixes (ideas 5 and 6) need answers per
   keystroke. Until then the CLI-per-save model holds, and the span contract carries over.
2. **Refresh cost on save.** `graph nodes --edges` takes about 6 seconds on `config/`. Is a refresh per save
   acceptable on a large solution, or does the index need a narrower call (`graph edges --from` the saved file's
   documents, plus `--to` them)?
3. **`${output:step.key}` links.** Outputs name a step, not a document, so no edge exists. Link them to the step in
   the workspace document once a span for steps exists, or leave them to hover (idea 5)?
4. ~~**CodeLens default.**~~ Decided: off by default, as VS Code's own reference lenses are, since lenses make a long
   file taller; when on, the count shows only on a document something names (most deployments are named by nothing),
   and `Reveal in Graph` on every document.
5. **Remote references.** A `RemoteReference` names a solution manifest entry, not a document, and is not an edge.
   Link it to the manifest entry?

## Changelog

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
