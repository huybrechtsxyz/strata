# Editor Language Features

- Status: current — implemented (2.20.0). In the YAML editor, the VS Code extension links references, places
  problems on the field they are about, explains value tokens, offers quick fixes and renames documents, all from
  CLI answers.

## Overview

A senior DevOps engineer who opens a solution expects to move through it as through code: from a reference to the
document it names, from a document to everything that uses it, from a token to where its value comes from, from a
problem to its fix. Before this the extension did none of it inside the editor; schema hover and completion came only
from the Red Hat YAML extension, through the schemas strata exports ([schema-export.md](schema-export.md)).

| Feature                  | Gesture                                                                  | CLI answer                         | Setting (default)                 |
| ------------------------ | ------------------------------------------------------------------------ | ---------------------------------- | --------------------------------- |
| Reference links          | Ctrl+click a reference; F12, Alt+F12 (Peek)                               | `graph nodes --edges --spans`      | `strata.linkReferences` (on)      |
| Find All References      | Shift+F12 on a reference, or anywhere in a document                      | the same                           | `strata.linkReferences` (on)      |
| Reference counts         | `N references · Reveal in Graph` above each `meta.name`                   | the same                           | `strata.referenceCodeLens` (off)  |
| Problems in place        | the Problems panel and squiggles, on the field and in the right document | `validate --spans`                 | —                                 |
| Token hover              | the pointer on `${var:REGION}` and the other kinds                        | `values tokens --spans`            | `strata.tokenHover` (on)          |
| Token completion         | typing `${`, then `${var:` and the other kinds                            | the same                           | `strata.tokenCompletion` (on)     |
| Quick fixes              | Ctrl+. on a problem                                                      | `validate --spans` (`fixes`)       | `strata.quickFixes` (on)          |
| Rename                   | F2 on a `meta.name` or a reference; Shift+Enter previews                  | `graph rename`                     | follows `strata.linkReferences`   |

## Current Design

### The CLI decides, the extension renders

Every rule about where something sits in a file, what a token resolves to, which fix settles a finding and what a
rename changes lives in the CLI and is tested there; the extension shows the answers
([vscode-integrations-policies-views.md](vscode-integrations-policies-views.md)). The extension keeps no runtime
dependency and no YAML parser: the token under the cursor is found in the line's text, everything else comes from the
CLI. What the extension decides by itself (which entries to offer, how to group them) is in pure modules with no
VS Code import, tested with `node:test` (`npm run test:unit`): `referenceIndex.ts`, `tokenIndex.ts`,
`quickFixes.ts`, `documentRename.ts`.

### Spans

One contract places everything: a `span` of 1-based `line`, `column`, `end_line` and `end_column`, end exclusive, in
the file as saved. Columns count UTF-16 code units, as VS Code and the Language Server Protocol do; lines break at
`\n`, `\r\n` and `\r`; a byte-order mark is not counted. `utils/yaml_spans.py` (`YamlSpans`) composes each file once
with PyYAML's node marks, picks the document by `kind` and `meta.name`, and walks a dotted location through it; a key
holding a dot is one segment. A span is given only where the file names the target; otherwise `null`, never a guess,
and the key is always present under `--spans`, so a consumer tells "no place" from an older CLI.

- References: [graph-command.md, "Spans"](graph-command.md#spans); which text of a node is the reference is
  `controllers/graph_spans.py` (the value, the name inside a longer value, the whole token, a pin's key).
- Findings: [validate-command.md, "Where a finding belongs"](validate-command.md#where-a-finding-belongs); a finding
  also names its document (`document`, `kind/name`).
- Token declarations: [values-secrets-command.md, "`values tokens`"](values-secrets-command.md#values-tokens-what-a-token-can-name).

Spans describe the saved file. Each feature that edits or points into a file refuses one with unsaved changes or saved
since the CLI read it, rather than pointing at the wrong text. A save reloads, a second after the last save.

### Reference navigation

The Graph view's one call, `graph nodes --edges --spans`, also fills the reference index: placed edges by source file
and by target, and each document's `name_span`. Links, Go to Definition, Find All References and the CodeLens serve
from it, for YAML files on disk; the cursor's document is the one between the file's `---` markers.
[graph-command.md, "Reference links in the editor"](graph-command.md#reference-links-in-the-editor) has the
providers. `referenceNavigation.ts` registers them; `ReferenceNavigation.renameTarget()` says what F2 is on.

### Problems in place

`strata validate` on save asks for `--spans` and places each problem by its span, in the right document of a file of
several. `findFieldRange()` (`fieldLocation.ts`), the old key search, is only the fallback for an older CLI or a
finding without a place. A finding whose source is `path (document N)` is filed on `path`.

### Token hover and completion

`strata values tokens` lists what each token can name, per deployment, from the documents alone: no store is asked,
and a secret's value is never shown (the CLI masks a `constant` one). `tokenAssist.ts` loads it on the first hover or
completion and after each save, keeping the last good answer when a reload fails (a typo elsewhere makes the solution
invalid). `tokenIndex.ts`:

- **Hover:** a table of deployment, value (or store and reference) and the declaring file, linked to the declaration.
  Deployments that agree on the same declaration share a row; the deployment selected in the status bar comes first,
  in bold; past ten rows the rest are counted. A `${output:}` names the step and says its keys exist after a run.
- **Completion:** after `${`, the kinds with a line of help; after `${KIND:`, the keys any deployment declares, the
  selected deployment's value as the detail; `${output:` the steps, `${artifact:` `NAME.FIELD`. A `}` is added when
  the next character is not one.

The index is keyed by token, not position, so it serves unsaved text.

### Quick fixes

A check that knows the one obvious fix states it as a `Fix` (`utils/diagnostics.py`): replace with a value, or remove
an entry. Under `--spans`, the JSON reporter turns it into text edits with `YamlSpans.replacement()` (a scalar inside
its quotes) and `removal()` (whole lines, keeping a comment that belongs to the next entry), or `null` where no tidy
edit exists ([validate-command.md, "Fixes"](validate-command.md#fixes)). Seven codes have one: `unknown_reference`,
`unknown_remote`, `remote_integration_unknown` (replace), `stale_pin`, `version_pin_unused`, `version_listed_twice`,
`param_unused` (remove).

`quickFixProvider.ts` offers them as code actions. `quickFixes.ts` keeps the ones with edits, merges the same fix of two
problems into one entry, prefers the only fix of a problem for Auto Fix, and checks a replacement still reads what the
CLI expected. No fix is offered in a file with unsaved changes or saved since the run.

### Rename

`strata graph rename KIND/NAME NEW_NAME` ([graph-command.md, "Rename"](graph-command.md#rename)) plans the edits: the
document's `meta.name` and every edge pointing at it, the name inside a token only. Without `--write` it writes
nothing, so the editor applies the edits itself and the rename sits in its undo stack. `renameProvider.ts`:
`prepareRename` gives the name's range (`documentRename.nameRange()`, inside a token too) or why not here;
`provideRenameEdits` asks for unsaved YAML files to be saved, runs the CLI, asks before a warning (renaming a
deployment), and returns one `WorkspaceEdit`; the other places the old name is written are listed after.

### Older CLI

A CLI before 2.20 rejects `--spans`, has no `values tokens` and no `graph rename`. The client asks once, falls back
(the graph without spans, problems by key search) or stays silent (no links, hover, completion or rename), and stops
asking for the session.

### Out of scope

- **A language server** (`strata lsp`): live analysis of unsaved text and other editors. The CLI-per-save model
  covers every feature here; the span contract is what one would serve. Revisit when a feature needs an answer per
  keystroke.
- **`${output:step.key}` keys** are known only after a run, so they are neither checked nor completed; the step is.
- **Remote references** (`@remote/...`) name a solution manifest entry, not a document: no link.
- **Quick fixes that need a decision**: a misspelt key, a missing document, which environment declares a token.
- **Rename** does not move files, and does not see another solution naming this one's documents through a remote.

## Related Decisions

- [ADR-0069](../decisions/0069-strata-graph-becomes-a-command-group.md): `strata graph` as a command group, the
  edges these features read.
- [ADR-0053](../decisions/0053-schemas-are-the-ai-readable-modelling-reference.md): the exported schemas, which give
  the editor its schema hover and completion through the YAML language server.
- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md): documents are found by content and
  named by `meta.name`, which is why a rename has to find every place that names one.

## History

- **Who knows where a reference is.** Four options were weighed: the extension's key search (wrong for any repeated
  key; a wrong link is worse than none), a YAML parser in the extension (the first runtime dependency, and a second
  walker to keep in step with the CLI's locations), the CLI reporting spans, and a language server (a long-running
  Python process and a protocol to own). The CLI was chosen: it is the only place that knows which document and which
  list entry a dotted path means, and its contract is what a language server would serve later.
- **Columns in UTF-16 units**, not characters or bytes, so a character outside the Basic Multilingual Plane before a
  reference does not shift it in the editor.
- **A span only where the file names the target.** A location inherited through `extends`, a list position a merge
  shifted, or a name a parameter set fills in gets `null`; the walk checks the text it lands on rather than trusting
  the location. On the solutions measured, every edge and name was placed, at no measurable cost.
- **The link and the rename want different spans of a token**: the whole `${artifact:api.image_ref}` to click, only
  `api` to rename. The token pattern's named group gives the second. An `images` pin's key names a service, not the
  module the edge points at, so a rename leaves it and lists it.
- **A rename refuses rather than half-renames**: when a reference has no place in a file, or a document failed to
  load, it writes nothing. Other mentions of the name (comments, labels, parameter values) are listed, not changed:
  only the engineer knows whether they mean this document.
- **A fix is about the document, an edit about the text.** Checks state the fix; `YamlSpans` writes the edit. Editing
  the text keeps comments and layout, which a load and dump would lose; two edits (write a scalar, delete whole lines)
  covered every fix chosen.
- **The hover shows every deployment**, grouped where they agree: one value would hide the question an engineer most
  asks of a token, which differs per deployment.
- **The CodeLens is off by default**, as VS Code's own reference lenses are, since lenses make a long file taller; a
  count of 0 is not shown, because most deployments are named by nothing.
- **A reload per save was accepted.** The graph call takes about 6 seconds on a mid-size solution, mostly start-up,
  and runs in the background a second after the last save; a narrower call was not needed.
- **Findings filed on `path (document N)`**, a file that does not exist, were never shown by the editor; placing
  findings by span found it and fixed it.
