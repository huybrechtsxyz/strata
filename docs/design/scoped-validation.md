# Scoped Validation — Design

- Status: current
- Last updated: 2026-11-30

## Overview

Every command that acts on configuration starts by validating the solution. In a hub-and-spoke layout, spokes move
to a new platform version at different times, so until every spoke has moved, the solution holds a spoke that
doesn't validate against the platform the others use: one that names a SKU the newer platform dropped
(`unknown_reference`), or sets a field the older schema rejects. Validating the whole solution made a build of
spoke A fail because of spoke B, a document spoke A never uses. Deleting the other spokes' folders before the build
worked, but marked every build's commit record `dirty: true` and hid what was left out.

A command that names a deployment therefore validates **for that deployment**: every document is loaded and every
check runs as before, but the run fails only on what the deployment needs. Problems in other documents are counted
and named in one info line, and a load error in a document nobody in the scope needs doesn't fail the command. A
run without a deployment, such as `strata validate`, checks everything, unchanged.

## Current Design

### Loading and the five passes

`open_solution()` loads every file under the solution root and every `spec.discovery.remotes` checkout
(`SolutionController.load()`). Each document is validated against its kind's schema in `_index_document()`; one
that fails becomes a finding and never enters the index.

`SolutionContext.resolve()` then runs five passes over the whole index: reference existence, `extends` chains,
semantic checks, version pins, and promotions. If a document failed at load, it stops first: a missing document
would otherwise show up as a screenful of derived `unknown_reference` findings, and the load error is the one to
fix. `require_valid()` raises when anything is an error.

A scoped run changes neither: it filters what they find.

### The scope

A run is **scoped** when it names one or more deployments. The **scope** is the set of documents those deployments
need:

1. The selected deployments, partial or not.
2. Everything they reach, transitively: every named reference (`build_reference_graph()`, the graph
   `strata graph` draws), each resolved deployment's own references and `${value:}` tokens, the `${value:}` tokens
   of every reached document, and what an environment or tenant named before resolution (its `extends` base and
   its parameter sets: resolution drops them from the indexed model, but their files went into it). This is the walk
   `reached_documents()` does for unreferenced-document findings (`walk_references()`), started from the selected
   deployments instead of from every deployable one. A name nothing indexes is reached too, so the scope can tell
   a missing document it needs from one it doesn't.
3. The **solution-wide** documents, which apply without being named (`SOLUTION_WIDE_KINDS`): the manifest, and
   every document of the kinds bound by type (`configuration`, `providerconfig`, `topologyconfig`, `integration`)
   or by match (`attributeconfig`). These are the kinds `document_unreferenced` leaves out for the same reason.
   `parameterset`, `version` and `artifact` are reached by name (`meta.params` and `${value:}`, `spec.versions`,
   a module's `artifact`).

The code is `controllers/validation_scope.py`: `validation_scope()` builds a `ValidationScope` holding the selected
deployments, the reached `(kind, name)` set, and the files those documents live in. An unknown deployment name is
an `UnknownDeploymentError`, its own type, so a `KeyError` from a bug in the walk isn't taken for a mistyped name.

A finding fails a scoped run only when it is about a document in the scope. Otherwise it's counted and summarised
in one info line.

### Load errors

A document the loader reports instead of indexing is remembered: `SolutionController.failed` holds a
`FailedDocument` (file, kind, name, reason) for each.

| Reason                 | Failure                                         | Kind and name                     |
| ---------------------- | ----------------------------------------------- | --------------------------------- |
| `invalid`              | schema validation fails                         | from the raw mapping              |
| `unknown_kind`         | a kind this version doesn't know (a newer one)  | from the raw mapping              |
| `duplicate_document`   | a second document with an indexed kind and name | as indexed                        |
| `nested_solution`      | a `solution` document beside the manifest       | `solution`, raw name              |
| `unparseable`          | the YAML doesn't parse                          | none                              |
| `unreadable_directory` | a folder can't be listed                        | none                              |

The name is `None` when `meta.name` is missing or not a string. The findings themselves stay in the diagnostics,
unchanged. A `duplicate_document` finding names the indexed copy's file in `related`.

In a scoped run:

- **A failed document the scope needs** fails the run with its own load error. The scope needs it when a reference
  in the scope names it (kind and name). The user sees "`sku/premium` failed schema validation" with the real
  error, not "unknown sku `premium`".
- **A duplicate** is needed when its name is, whichever copy the index kept. The index keeps the copy the walk meets
  first, which may be a sibling's, so the run can't know which one a reference meant, and it fails.
- **A failed document nothing in the scope names** doesn't fail the run. It's counted in the info line.
- **A failure that can't be judged** (YAML that doesn't parse, a folder that can't be read, a document without a
  readable kind or name) is a warning, so `--strict` still stops on it. Its hint says the unscoped
  `strata validate` reports it as an error.
- **A failed solution-wide document** (a `Configuration` that doesn't validate) always fails the run.
- **A selected deployment that failed to load** is in the scope, with nothing reached from it, so the run fails
  with its own load error, not "unknown deployment". When its file doesn't parse, there is no name to match, so the
  name is unknown: the usage error then names the files the loader couldn't read a name from, since one may define
  it.

Load findings are matched by file like every other finding: a file that holds a document in the scope keeps all
its findings, so a broken document beside a needed one in the same file still fails the run.

The short-circuit applies to what the scope keeps: the load findings are narrowed first, and the run stops before
the five passes when an error is left. `ScopeOutcome.checked` records whether the passes ran, so
`validate --deployment` can say when they were skipped.

### Findings from the five passes

The five passes run over the whole index, unchanged. That keeps lookups that aren't declared references working:
`_single_configuration()`, names built from `${param:}`, and checks that compare deployments with each other. Then
the findings are filtered (`ValidationScope.holds()`):

- **Kept:** a finding whose `source` is a file that holds a document in the scope. Every check sets
  `source=str(entry.source)`, and the loader writes `path (document N)` for a file's second and later documents;
  `source_file()` drops that suffix before matching. Matching by file, not by document, is conservative: a finding
  on another document in the same file is kept too.
- **Kept:** a finding with no `source`. Only three codes have none, all about a whole workspace or ring:
  `promotion_ring_order_not_bijective`, `promotion_mixed_waveless` and `version_ring_drift`.
- **Kept:** a finding with a `related` file in the scope. A check that compares two documents reports on one of
  them; `Diagnostic.related` lists the others. Two checks set it: `dns_zone_declared_twice` (one zone in two DNS
  documents) and `duplicate_document`. The rest compare documents one scope always holds together: networks in one
  workspace, version documents one deployment lists, an audit sink and its workspace's sources, attribute configs.
- **Judged by its subject:** a finding computed for another document (below).
- **Counted:** every other error and warning.
- **Dropped:** every other information finding. It never fails a run, and most are about documents no deployment
  in the scope uses (`document_unreferenced`, `artifact_unused`), so counting them would put an `outside_scope`
  notice on nearly every scoped build.

`related` and `subject` aren't rendered: the message already names the other file or says `(for name)`.

### A finding computed for another document

Some findings are written against one document but computed for another. A base that several spokes extend can
pick a value by parameter:

```yaml
# the ring base every ring deployment extends
spec:
  partial: true
  environments:
    - "ring-profile-${param:ring.profile}-env"   # the older platform defines standard; the newer one adds premium
```

When spoke B sets `ring.profile: premium` on the older platform, B's resolved chain names an environment that
doesn't exist. The finding is filed on the base, the document holding the token, and says `(for ring-b)`. The base
is in spoke A's scope too, so the file rule alone would fail A with B's error.

`Diagnostic.subject` is the file of the document a finding was computed for, when that is not the document in
`source`. A finding with a subject is judged by that file alone: kept when it is in the scope, counted otherwise,
and the `outside_scope` line names the subject's file (B's leaf), not the base. It is set wherever a finding about
one document is filed on another:

- `deployment_resolution.py`: the `per_leaf` problems and findings of a deployment chain's `${param:}`
  substitution;
- `document_chains.py`: a `meta.name_rule` that can't be filled, and an environment's or tenant's spec
  substitution problems;
- `semantic_checks.py`: the value-token check, which judges every document a deployment reaches (a module, a
  workspace, a DNS zone) against that deployment's environments, artifacts and tenant (`undeclared_value_token`,
  `unavailable_deployment_token`, `unavailable_artifact_token`), and `undeclared_script_value`, which judges the
  workspace's `script.values` the same way.

`Diagnostics.extend(..., subject=...)` sets it on findings that have none, as `source` is set. A finding that is
the same for every leaf (`per_leaf` false: a name a base writes without a parameter) has no subject: it is a problem
in the base itself, so every scope that uses the base keeps it.

### The info line

A scoped run that left anything out reports one info finding, code `outside_scope`:

> 14 findings in 3 files outside the scope of deployment `spoke-a` were not reported, including 2 files that
> failed to load: `deploy/hubs/zone-1/spoke-b/deployment.yaml`, ... Run `strata validate` to see them.

It names up to five files, then "and N more", so nothing is skipped silently. It's an info, not a warning: a team
running `--strict` doesn't want a broken sibling to stop a build.

### Commands

- **Every command that takes a deployment is scoped to it**, with no flag: `build run`; `deploy run`, `setup`,
  `check`, `plan`, `apply`, `destroy`, `verify`, `images`, `output`, `report` and `steps`; `values list`, `get`,
  `resolve`, `set`, `rotate` and `status`; `policy list`, `check` and `findings`. They open the solution through
  `commands/solution_open.py`'s `open_valid(run, path, deployment)`.
- **`integration check` and `integration list`**, whose deployment is optional, are scoped when one is given and
  validate the whole solution when not.
- **`audit status` and `audit changes` are not scoped.** Their DEPLOYMENT names audit records, which outlive a
  deployment's document: `audit status gone-deployment` must still work.
- **`strata validate --deployment NAME`**, repeatable, is scoped; the header shows `scope`. It skips the
  unused-artifact lint, which judges every deployment's images. Without it, `validate` checks everything.
- **Commands that never name a deployment** (`graph`, `promote`, `version`, `render`) validate everything.

`require_valid(deployments=[name])` and `resolve(deployments=[...])` take the scope; without `deployments` both
check everything. A scoped `resolve()`:

1. resolves the deployments through `extends` and builds the scope;
2. narrows the load findings already in `diagnostics` (`ScopeFilter.split()`), in place;
3. stops there when an error is left;
4. otherwise runs the five passes over the whole index and narrows their findings the same way;
5. adds the `outside_scope` finding (`outside_scope_finding()`), and keeps a `ScopeOutcome` (the scope, the number
   of findings left out, their files, which of those held a failed document, and whether the passes ran) on
   `SolutionContext.scope_outcome`.

A command that passes reports none of its validation findings, only its own. So `ScopeOutcome.notices()` (the
`outside_scope` summary and any finding downgraded to a warning) is handed to `CommandRun.carry()`, which reports
it ahead of the command's own findings, on its own when the command reports nothing, and beside the error when the
command fails for another reason. A carried warning never explains a failure: it is about another document, so a
run that failed without a finding of its own still gets `unexplained_failure`. A clean scoped run has no notices.

A command that validation refuses reports the findings, as `validate` does, with the header and a FAILED footer,
relative to the solution root (`ValidationError.root`), on the console and in JSON. A `ValidationError` without
findings keeps its message.

### Provenance

A build records what it was validated against (`ScopeOutcome.record()`). `resolved.yaml` has, in both of its
writes:

```yaml
validation:
  scope: [spoke-a]         # the deployments
  outside_scope: 3         # errors and warnings not reported
  failed_outside_scope:    # files of documents that failed to load and weren't needed; left out when none
    - deploy/hubs/zone-1/spoke-b/environment.yaml
```

The key is left out when the build's validation was not scoped. A clean scoped build records `scope` and
`outside_scope: 0`.

The audit manifest's `validation` (`ManifestValidationModel`, same shape) is **the deploy's own check**, not a copy
of the build's. The commit record must be the build's, since the deploy runs the build's files; but the validation
that matters for a deploy is the one that ran before it changed anything, and the deploy validates again, scoped,
on its own solution checkout. So an audit can tell "deployed with two broken siblings" from "deployed clean". The
checkout isn't touched, so the commit record stays clean.

### Worked example

```text
deploy/hubs/zone-1/
  hub.yaml            # Deployment hub-zone-1
  spoke-a/            # on the current platform
  spoke-b/            # still on the previous one: sku 'premium', and a field the current schema rejects
```

| Command                                              | Result                                          |
| ---------------------------------------------------- | ----------------------------------------------- |
| `build run spoke-a`                                  | passes; one info line names spoke-b's two files |
| `build run spoke-b`                                  | fails with spoke-b's own load error             |
| `validate --deployment spoke-a`                      | passes, same info line                          |
| `validate --deployment spoke-a --deployment spoke-b` | fails                                           |
| `validate`                                           | fails                                           |

### Out of scope

- **Selecting by folder or layer** (`--scope deploy/hubs/zone-1` or `--layers hub=zone-1`). Names are enough for
  `build` and `deploy`, which take one deployment. A hub pipeline that validates every spoke under it repeats
  `--deployment`. Add a selector when a pipeline needs one.
- **An opt-out for `build` and `deploy`.** A pipeline that wants the whole solution valid runs `strata validate`
  first. Add a flag only if someone asks.
- **Loading less.** Every file is still read, and every listed remote must still be checked out. Loading only the
  checkouts that are present is a separate change ([remote-commit-provenance.md](remote-commit-provenance.md),
  "Not covered").

## Related Decisions

- [ADR-0022](../decisions/0022-strata-build-run.md) — `build run` renders and never executes; it starts from a valid
  solution.
- [unreferenced-documents.md](unreferenced-documents.md) — `reached_documents()`, the walk the scope reuses.
- [remote-commit-provenance.md](remote-commit-provenance.md) — the commit record a deleted folder makes dirty.
- [validate-command.md](validate-command.md) — what `validate` checks, scoped and not.

## History

- **Filter findings rather than load less.** Loading only the scope's folders, or validating only reached
  documents at load time, were weighed and dropped: loading everything keeps lookups that aren't declared
  references working (`_single_configuration()`, names built from `${param:}`, checks comparing deployments), and
  no check had to change.
- **The audits behind the filter.** A run of the whole test suite recorded every finding's code and source: 121
  codes, every finding naming a YAML file except the three promotion and ring codes, which are about a whole
  workspace and are kept. Of the checks that compare documents, only `dns_zone_declared_twice` and
  `duplicate_document` can compare documents in different spokes, so only they set `related`.
- **Load-error sources keep `path (document N)`.** Moving the number into `location` would have changed every load
  error's output for nothing; `source_file()` strips it for matching.
- **Information findings outside the scope are dropped, not counted.** Counting them turned every scoped build's
  output into an `outside_scope` notice, from unreferenced sibling documents.
- **`policy` and `integration` are scoped; `audit` is not**, since its DEPLOYMENT names records that outlive the
  document.
- **The audit manifest records the deploy's own scoped check**, not a copy of the build's: that check is what ran
  before the deploy changed anything.
- **A refused command shows its findings.** A `build` or `deploy` that failed validation used to report only
  "Validation failed". It mattered more once users must tell a needed failure from a sibling's.
- **`subject`, after a shared base blocked every spoke.** The file rule kept a finding computed for spoke B but
  filed on a base spoke A also extends. Resolving only the scope's chains would have hidden B's problem entirely, so
  the info line would no longer say something elsewhere is broken; matching by deployment name would have been
  finer than every other rule, which matches by file, and wouldn't cover environment and tenant chains. A second
  audit (every finding quoting a deployment, environment or tenant held in another file) found the value-token and
  `script.values` checks doing the same with shared modules and workspaces.
- **A code review of the first version** found: an unparseable selected deployment reported as a bare "Unknown
  deployment"; `except LookupError` catching a `KeyError` from a bug; notices lost when a command failed for another
  reason, and counted as the explanation of a failure; a scoped `validate` claiming to have checked when a needed
  load failure skipped the passes. A probe broke a sibling deployment seven ways (missing workspace, `extends`,
  tenant, version or environment, no workspace, extending itself) and ran the scoped commands over it; none crashed.
