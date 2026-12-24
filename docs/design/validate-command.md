# `strata validate` Command — Design

- Status: current — implemented
- Last updated: 2026-12-18

## Overview

`strata validate [PATH] [--strict] [--deployment NAME]` checks every document in a solution:
schema (Phase 1) plus cross-document reference/semantic/version-pin checks
(Phase 2). Grounded directly in `src/strata/commands/validate_command.py`
and the controller layer it calls (`solution_context.py`,
`solution_controller.py`, `references.py`, `deployment_resolution.py`,
`semantic_checks.py`, `version_pins.py`) — this is the first fully-wired
command in v2 and the reference shape every future command (`build`,
`deploy`) should follow.

## Current Design

### CLI surface — deliberately diverges from v1

- **No `-f FILE`.** v2 addresses documents by `(kind, name)` and discovers
  them by walking up to `strata.yaml` ([ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md)),
  so validation is always "this solution", not "this file". `PATH` (optional,
  defaults to cwd) is just where to start looking for the solution root.
- **No `--deep`.** v1 made cross-reference checking opt-in because it
  needed an initialised workspace with an active profile; discovery gives
  v2 the whole index for free, so that precondition is gone. Checked
  against real usage (ADR-0020): all four production invocations passed
  `--deep` anyway. The complete check is now the unconditional default.
- **`--strict`**: treat warnings as errors (for release pipelines that must
  not ship a stale pin).
- **`--deployment NAME`** (repeatable): check only what those deployments
  need, as `build run` and `deploy` do. See "Scoped to deployments" below.
- **`--spans`**: in JSON, each finding also has `span`, where in its file it
  belongs, for an editor to underline it. See "Where a finding belongs" below.
- Exit codes: `0` valid, `1` system failure, `2` not inside a solution/bad
  arguments, `3` validation errors found.

### Flow

```
validate_command()
  └─ open_solution(path)                       # solution_context.py
       ├─ find_solution_root(path)              # walk up to strata.yaml
       └─ SolutionController(root).load()       # Phase 1: discover + schema-validate every document
  └─ if context.ok:
       └─ context.resolve()                     # Phase 2, four passes in order:
            1. validate_references(index, solution)          # references.py
            2. resolve_deployment_chains(index)               # deployment_resolution.py
            3. run_semantic_checks(index, resolved_deployments)  # semantic_checks.py
            4. check_version_pins(index, solution)            # version_pins.py
     else:
       skip Phase 2 (a document that failed schema validation never
       entered the index — running Phase 2 anyway would turn one real
       error into a screenful of derived noise)
```

### Phase 1 — discovery + schema validation (`solution_controller.py`)

Recursively scans from the solution root; a file's own `kind:` field
selects which `BaseService` subclass validates it (`SERVICE_BY_KIND`, one
entry per kind — solution, configuration, providerconfig, topologyconfig,
provider, resource, dns, network, firewall, module, namespace, topology,
workspace, integration, tenant, environment, deployment, version). A YAML
file with no strata `apiVersion` is skipped silently (real repos are full
of Helm values/CI YAML); a strata-versioned file with an unrecognised
`kind` is an error (that's a typo). Duplicate `(kind, name)` is a hard
error. Every entry keeps its source path for error messages — this is now
the sole place provenance lives, since `file:` fields were removed from the
schema.

### Phase 2 — four passes, all over the already-loaded index

1. **Reference existence** (`references.py`) — walks every field marked
   `References(...)` (via `Annotated`, `reference_fields.py`) and checks the
   named document exists in the index, with typo-suggestion via
   `difflib.get_close_matches`. Deliberately does **not** check topology
   components/namespaces (those name workspace-local instances, not
   documents — `WorkspaceService.validate_topology_references` covers that
   scope separately, inside pass 3).
2. **`extends` chain resolution + tenant defaults** (`deployment_resolution.py`) —
   folds a deployment's `extends` ancestry into one complete document
   (cycle detection unconditional; a `partial: true` intermediate link is
   resolved but not itself required to be complete), then folds a
   referenced Tenant's `properties`/`custom`/`environments` in as a base
   layer underneath ([ADR-0024](../decisions/0024-tenant-defaults-merge.md)).
   Produces `resolved_deployments: dict[str, DeploymentModel]`, consumed by
   pass 3 so a deployment that only gets `workspace`/`environments` through
   `extends` is checked against its complete form.
3. **Semantic checks** (`semantic_checks.py`) — the "seven checks that
   existed but were never called": content-consistency checks between
   already-reference-resolved document pairs (deployments, tenants,
   providers, resources, workspaces, and deployment value tokens against a
   real `Environment`). Each was already a tested method on its owning
   service, built alongside that kind, and finally wired here — this is
   what closes the "parked Phase 2 validator" gap described in
   [solution-loading-and-phase2-validation.md](solution-loading-and-phase2-validation.md).
4. **Version pin checks** (`version_pins.py`) — per Version document (not
   per deployment referencing it, to avoid double-reporting): does a pin's
   target exist, and is pinning it even meaningful (e.g. a `remotes` pin
   naming a `fetch: external` remote is an **error** — CI already placed
   that remote, the pin cannot take effect; anything else unresolved is a
   **warning**, per [ADR-0019](../decisions/0019-version-pinning.md)).

### `SolutionContext.require_valid()`

A second entry point (`resolve()` + raise `ValidationError` on failure),
for any future command that needs to *act* on configuration rather than
just report on it (`build`, `deploy`) — building/deploying from a
partially-loaded index is never correct. `validate` itself uses `resolve()`
directly since it needs to render findings regardless of outcome.

### Scoped to deployments

`resolve(deployments=[...])` and `require_valid(deployments=[...])` fail only
on what those deployments need (`validation_scope.py`): the documents they
reach through references, `extends`, `${value:}` tokens and an environment's
or tenant's bases, plus every document of a solution-wide kind. Every
document is still loaded and every check still runs over the whole index;
the findings are filtered afterwards, by file. A load error stops the run
only when the scope needs its document, so the short-circuit above applies
to the scope. What was left out is one `outside_scope` info finding, and
`SolutionContext.scope_outcome`, which `build run` and the deploy's audit
manifest record as `validation`.

Every command that takes a deployment opens the solution through
`commands/solution_open.py`'s `open_valid()`, scoped to it, except `audit`,
whose DEPLOYMENT names records. A passing command reports the scope's
notices through `CommandRun.carry()`. `validate --deployment` skips the
unused-artifact lint, which judges every deployment. The design and the
audits behind it are in [scoped-validation.md](scoped-validation.md).

### Where a finding belongs

A finding names its file (`source`) and a dotted path in a document
(`location`). A file may hold several documents, so a finding the code
computed for one names it too: `document`, `kind/name`, set wherever a check
reports on an `IndexEntry` (`source=str(entry.source), document=str(entry.ref)`),
by the loader from the raw `kind` and `meta.name`, and by
`Diagnostics.extend(..., document=)` for findings a service made without
one. The loader also names the second and later documents of a file
`path (document N)` in `source`.

With `--spans`, `JsonReporter` places each finding (`YamlSpans.finding_span()`):

- **The document:** the position from a `(document N)` suffix; else
  `document` when the file holds it; else the file's only document; else the
  one document where the whole location exists. Otherwise `span` is `null`.
- **The text:** a scalar's value (a short form the model reads into a longer
  one, `- azure-main` for `- provider: azure-main`, is placed on that value);
  a section's key; for a location the file does not write, such as a missing
  required field, the key of its deepest parent that it does.
- **Coordinates** as `graph --spans` gives them
  ([graph-command.md](graph-command.md#spans)): 1-based, end exclusive,
  columns in UTF-16 units.

The VS Code extension asks for spans and uses them; a finding without one
(an older CLI, or `null`) falls back to the extension's search for the key.

### Fixes

A finding with one obvious fix carries it in JSON as `fixes`, best first: a
`Fix` (`utils/diagnostics.py`) with a `title`, an `action` and the `location`
it changes, stated in terms of the document. The console shows the `hint`
instead. Two actions:

- **`replace`:** write `value` in place of the scalar at `location`, which
  reads `expected`.
- **`remove`:** delete the mapping entry or list item at `location`.

| Code                         | Fix                                                              |
| ---------------------------- | ---------------------------------------------------------------- |
| `unknown_reference`          | Replace with each name the message suggests ("did you mean")     |
| `unknown_remote`             | The same, for a remote name                                      |
| `remote_integration_unknown` | The same, for a remote's integration                             |
| `stale_pin`                  | Remove the pin                                                   |
| `version_pin_unused`         | Remove the pin                                                   |
| `version_listed_twice`       | Remove the last repetition from `spec.version`                   |
| `param_unused`               | Remove the value from `spec.values` (not a whole parameter set)  |

A fix is only offered when it settles the finding without a decision the
engineer must make: deleting a document, or choosing which of two conflicting
pins wins, is left to the hint.

With `--spans`, each fix also gets `edits`, `[{"span", "text"}]`, an empty
`text` deleting the span (`YamlSpans.replacement()`, `YamlSpans.removal()`):

- **A replacement** spans the scalar inside its quotes, and only when it reads
  `expected` and `value` reads back as the same string in its style.
- **A removal** spans whole lines, from the entry's first line to the start of
  the line after its last; blank and comment lines after it stay, as they may
  belong to the next entry.
- **`edits` is `null`** where the file does not allow a tidy edit: a flow
  collection (`[a, b]`), the only entry of its collection (its key would be
  left empty), a first key sharing its line with a list dash, or a file whose
  text no longer reads what the finding names.

```json
{
  "code": "stale_pin",
  "location": "spec.pins.artifacts.ghost",
  "fixes": [
    {
      "title": "Remove the pin",
      "action": "remove",
      "location": "spec.pins.artifacts.ghost",
      "edits": [{"span": {"line": 8, "column": 1, "end_line": 10, "end_column": 1}, "text": ""}]
    }
  ]
}
```

The VS Code extension offers the fixes with edits in the light bulb; the
design is in [editor-language-features.md](editor-language-features.md#quick-fixes).

## Related Decisions

- [ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md) — discovery loader this command is built on
- [ADR-0016](../decisions/0016-kind-field-validation.md) — `kind` mismatch rejection, part of Phase 1
- [ADR-0019](../decisions/0019-version-pinning.md) — version pin check severities
- [ADR-0020](../decisions/0020-v1-consumer-feature-priority.md) — real-usage evidence that `--deep` should be the default
- [ADR-0024](../decisions/0024-tenant-defaults-merge.md) — tenant defaults folded into pass 2
- [solution-loading-and-phase2-validation.md](solution-loading-and-phase2-validation.md) — the loader and the cross-document checks this command runs


## History

- `--schema-only` (an opt-out fast path skipping Phase 2's full solution load) was named in the module docstring as intended but was never built - there is currently no way to skip Phase 2.
- Remote-qualified references (`@remote/name`) are not implemented - the index key already reserves a `remote` slot, always `None` today.
- 2026-12-18: findings carry `fixes`, and `--spans` gives each its text edits, for the editor's quick fixes.
