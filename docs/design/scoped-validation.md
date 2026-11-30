# Scoped validation — Work

- Status: in-progress — phases 1-5 built, for 2.13.0; open: an opt-out flag, a folder selector (see "Remaining
  Work")
- Last updated: 2026-11-30

## Overview

Every command that acts on configuration starts with `require_valid()`, which validates the whole solution. That
fails one team's layout. Their hub and spoke folders move to a new platform version at different times. Until
every spoke has moved, the solution always holds a spoke that doesn't validate against the platform the others use,
for example one that names a SKU the newer platform dropped (`unknown_reference`) or sets a field the older schema
rejects. A build of spoke A then fails because of spoke B, a document spoke A never uses.

Their workaround is to delete the other spokes' folders from the checkout before building. It works, but the
checkout is then dirty, so `resolved.yaml` records `dirty: true` for every build. It also hides from the record which
documents were left out.

This doc designs the fix: **load every document as today, but only fail on what the selected deployment needs.**
A document is needed when the deployment reaches it. Findings on other documents are counted and named in one info
line, not reported one by one, and a load error in a document nobody in the scope needs doesn't fail the command.

It's a work doc because nothing is built yet. Its plan is under "Implementation Plan".

## Current Design / Progress

### What happens today

`open_solution()` loads every file under the solution root and every `spec.discovery.remotes` checkout
(`SolutionController.load()`). Each document is validated against its kind's schema in `_index_document()`. One
that fails becomes a finding and never enters the index.

`SolutionContext.resolve()` then runs five passes over the whole index: reference existence, `extends` chains,
semantic checks, version pins, and promotions. If any document failed at load, it returns at once: a missing
document would otherwise show up as a screenful of derived `unknown_reference` findings, and the load error is the
one to fix.

`require_valid()` raises when anything is an error. `build run`, every `deploy` subcommand, the `values` commands,
`audit`, `integration` and `policy` all start with it.

### The rule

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
an `UnknownDeploymentError` (its own type, so a `KeyError` from a bug in the walk isn't taken for a mistyped name).

A finding fails a scoped run only when it is about a document in the scope. Otherwise it's counted and summarised
in one info line. An unscoped run, such as `strata validate` without `--deployment`, behaves exactly as today.

### Load errors

Loading stays the same: every file is read and every document is validated against its schema. The one change is
that a document which fails is remembered, not just reported. `SolutionController.failed` holds a `FailedDocument`
(file, kind, name, reason) for each:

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

A duplicate is needed when its name is, whichever copy the index kept. The index keeps the copy the walk meets
first, which may be a sibling's. A scoped run can't know which one a reference meant, so it fails.

In a scoped run:

- **A failed document the scope needs** fails the run with its own load error. The scope "needs" it when a
  reference in the scope names it (kind and name). This replaces the `unknown_reference` that would otherwise be
  reported against the referring document: the user sees "`sku/premium` failed schema validation" with the real
  error, not "unknown sku `premium`".
- **A failed document nothing in the scope names** doesn't fail the run. It's counted in the info line.
- **A failure that can't be judged** (YAML that doesn't parse, a folder that can't be read, a document without a
  readable kind or name) is a warning in a scoped run, so `--strict` still stops on it. Its hint says the
  unscoped `strata validate` reports it as an error.
- **A failed solution-wide document** (a `Configuration` that doesn't validate) always fails the run.
- **A selected deployment that failed to load** is in the scope, with nothing reached from it, so the run fails
  with its own load error, not "unknown deployment". When its file doesn't parse, the loader has no name to
  match, so the name is unknown: the usage error then names the files it couldn't read a name from, since one
  may define it.

Load findings are matched by file like every other finding. A file that holds a document in the scope keeps all
its findings, so a broken document beside a needed one in the same file still fails the run.

The short-circuit stays, but only for what the scope keeps: the load findings are narrowed first, and the run stops
before the five passes when an error is left. That is the same rule as today, applied to the scope.

### Findings from the five passes

The five passes run over the whole index, unchanged. That keeps lookups that aren't declared references working:
`_single_configuration()`, names built from `${param:}`, and checks that compare deployments with each other. Then
the findings are filtered:

- **Kept:** a finding whose `source` is a file that holds a document in the scope. Every check sets
  `source=str(entry.source)`, and the loader `path (document N)` for a file's second and later documents;
  `source_file()` drops that suffix before matching. Matching by file, not by document, is conservative: a finding
  on another document in the same file is kept too.
- **Kept:** a finding with no `source`. Only three codes have none, all about a whole workspace or ring:
  `promotion_ring_order_not_bijective`, `promotion_mixed_waveless` and `version_ring_drift`. They stay.
- **Kept:** a finding with a `related` file in the scope (below).
- **Counted:** every other error and warning.
- **Dropped:** every other information finding. It never fails a run, and most are about documents no deployment
  in the scope uses (`document_unreferenced`, `artifact_unused`), so counting them would put an `outside_scope`
  notice on nearly every scoped build.

`ValidationScope.holds()` is the rule.

A check that compares two documents reports on one of them. When one is in the scope and the other isn't, the
finding must still be kept. `Diagnostic.related` lists the other files; it isn't rendered, since the message names
them. Of the checks that compare documents, two needed it: `dns_zone_declared_twice` (one zone in two DNS
documents) and `duplicate_document`. The rest compare documents one scope always holds together: networks in one
workspace, version documents one deployment lists, an audit sink and its workspace's sources, attribute configs
(solution-wide).

The audit behind these lists ran the whole test suite with `resolve()` recording every finding's code and source:
121 codes, every finding naming a YAML file except the three above.

### A finding computed for another document

Found by the team after 2.13.0 was merged: a base shared by several spokes picks a value by parameter, and one
spoke's value only exists on a newer platform.

```yaml
# the ring base every ring deployment extends
spec:
  partial: true
  environments:
    - "ring-profile-${param:ring.profile}-env"   # platform v1.0.0 defines standard and disposable; v1.1.0 adds premium
```

Spoke B sets `ring.profile: premium` and spoke A sets `standard`, both on v1.0.0. B's resolved chain names an
environment that doesn't exist, which is correct. But the finding is filed on the **base**, the document holding
the token, with B named only in the text (`... (for ring-b)`). The base is in A's scope, so A's build fails with B's
error, and the `outside_scope` line can't count it.

The file rule judges a finding by the document that holds the text. A finding computed **for** one document from
another document's text needs a second file: the one it was computed for. `Diagnostic.subject` holds it:

- **`subject`**: the file of the document the finding was computed for, when that is not the document in
  `source`. A scoped run judges such a finding by `subject` alone: kept when that file is in the scope, counted
  otherwise, and the `outside_scope` line names the subject's file (B's leaf), not the base. Not rendered, like
  `related`: the message already says `(for name)`.
- **Set** wherever a finding about one document is filed on another:
  - `deployment_resolution.py`: the `per_leaf` problems and findings of a deployment chain's `${param:}`
    substitution (the team's case);
  - `document_chains.py`: a `meta.name_rule` that can't be filled, and an environment's or tenant's spec
    substitution problems;
  - `semantic_checks.py`, found by the audit below: the value-token check judges every document a deployment
    reaches (a module, a workspace, a DNS zone) against that deployment's environments, artifacts and tenant
    (`undeclared_value_token`, `unavailable_deployment_token`, `unavailable_artifact_token` and the rest of that
    loop), and `undeclared_script_value` judges the workspace's `script.values` the same way. A `${var:}` in a
    shared module that only spoke B's environment doesn't declare was the same gap.
- **Not set** on a finding that is the same for every leaf (`per_leaf` false: a name a base writes literally). That
  is a problem in the base itself, so every scope that uses the base keeps it, which is right.

Two alternatives were weighed and dropped. Resolving only the scope's chains in a scoped run would hide B's problem
completely, so the `outside_scope` count would no longer say something elsewhere is broken. Matching by the
deployment's name instead of its file would be finer than every other rule here, which matches by file.

The audit ran the whole test suite with `resolve()` recording every finding without a `subject` whose message
quotes a deployment, environment or tenant held in another file than the finding's own. Before the fix it found the
four token and script-value codes above. After it, what is left is either filed on the deployment's own file
(`tenant_geography_mismatch`, `name_rule_mismatch`, `environment_not_listable`, `tenant_not_selectable`,
`undeclared_value_token` in the deployment itself, `unknown_reference` on a leaf), a base's literal error
(`unknown_reference` with no `${param:}`), or about version documents, not a deployment (`version_document_unlisted`,
`version_pin_unused`, `promotion_orphan_ring`, `promotion_slot_duplicate`: an environment named `prd` matched the
ring name).

### The info line

A scoped run that dropped anything ends with one info finding, code `outside_scope`:

> 14 findings in 3 files outside the scope of deployment `spoke-a` were not reported, including 2 files that
> failed to load: `deploy/hubs/zone-1/spoke-b/deployment.yaml`, ... Run `strata validate` to see them.

It names the files (up to a limit), so nothing is skipped silently. It's an info, not a warning: the team runs
`--strict`, and a broken sibling is exactly what they want not to stop a build.

### Commands

- **Every command that takes a deployment is scoped to it**, with no new flag: `build run`; `deploy run`, `setup`,
  `check`, `plan`, `apply`, `destroy`, `verify`, `images`, `output`, `report` and `steps`; `values list`, `get`,
  `resolve`, `set`, `rotate` and `status`; `policy list`, `check` and `findings`. They open the solution through
  `commands/solution_open.py`'s `open_valid(run, path, deployment)`.
- **`integration check` and `integration list`**, whose deployment is optional, are scoped when one is given and
  validate the whole solution when not.
- **`audit status` and `audit changes` are not scoped.** Their DEPLOYMENT names audit records, which outlive a
  deployment's document: `audit status gone-deployment` must still work.
- **`strata validate`** gets `--deployment NAME`, which can be repeated; the header shows `scope`. Without it,
  validation is unscoped, so a CI job that runs a full `validate` still catches every broken document. A scoped
  `validate` skips the unused-artifact lint, which judges every deployment's images.
- **Commands that never name a deployment** (`graph`, `promote`, `version`, `render`) are unchanged.

A command that passes reports none of its validation findings, only its own. A scoped run would then leave things
out silently, so `ScopeOutcome.notices()` (the `outside_scope` summary and any finding downgraded to a warning) is
handed to `CommandRun.carry()`, which reports it ahead of the command's own findings, on its own when the command
reports nothing, and beside the error when the command fails for another reason. A carried warning never explains
a failure: it is about another document, so a run that failed without a finding of its own still gets
`unexplained_failure`. A clean scoped run has no notices, so its output is unchanged.

`require_valid()` takes the scope: `require_valid(deployments=[name])`. `resolve()` takes it too. A name that is
neither a deployment nor one that failed to load is a `UsageError` ("Unknown deployment: x."). Without
`deployments`, both behave exactly as before.

A scoped `resolve()`:

1. resolves the deployments through `extends` (as the unscoped run does, only earlier) and builds the scope;
2. narrows the load findings already in `diagnostics` (`ScopeFilter.split()`), in place;
3. stops there when an error is left;
4. otherwise runs the five passes over the whole index and narrows their findings the same way;
5. adds the `outside_scope` finding (`outside_scope_finding()`), and keeps a `ScopeOutcome` (the scope, the number
   of findings left out, their files, and which of those held a failed document) on `SolutionContext.scope_outcome`
   for the build record.

### Provenance

A build records what it was validated against (`ScopeOutcome.record()`). `resolved.yaml` gains, in both of its
writes:

```yaml
validation:
  scope: [spoke-a]         # the deployments
  outside_scope: 3         # errors and warnings not reported
  failed_outside_scope:    # files of documents that failed to load and weren't needed; left out when none
    - deploy/hubs/zone-1/spoke-b/environment.yaml
```

The whole key is left out when the build's validation was not scoped (a `build_run()` called with an unscoped
context). A clean scoped build records `scope` and `outside_scope: 0`.

The audit manifest's `validation` (`ManifestValidationModel`, same shape) is **the deploy's own check**, not a
copy of the build's, unlike the commit record. The commit record must be the build's: the deploy runs the build's
files. The validation that matters for a deploy is the one that ran before it changed anything, and the deploy
validates again, scoped, on its own solution checkout. So an audit can tell "deployed with two broken siblings"
from "deployed clean". The checkout isn't touched, so the commit record stays clean.

### Worked example

```text
deploy/hubs/zone-1/
  hub.yaml            # Deployment hub-zone-1
  spoke-a/            # on the current platform
  spoke-b/            # still on the previous one: sku 'premium', and a field the current schema rejects
```

| Command                                        | Today                         | Scoped                                                |
| ---------------------------------------------- | ----------------------------- | ----------------------------------------------------- |
| `build run spoke-a`                            | fails on spoke-b's documents  | passes; one info line names spoke-b's two files       |
| `build run spoke-b`                            | fails                         | fails with spoke-b's own load error                   |
| `validate --deployment spoke-a`                | -                             | passes, same info line                                |
| `validate --deployment spoke-a --deployment spoke-b` | -                       | fails                                                 |
| `validate`                                     | fails                         | fails, unchanged                                      |

The second and fourth rows are the team's acceptance test.

### Not covered

- **Selecting by folder or layer** (`--scope deploy/hubs/zone-1` or `--layers hub=zone-1`). Names are enough for
  `build` and `deploy`, which take one deployment. For a hub pipeline that validates every spoke under it, a folder
  selector would expand to the deployments under that folder. Add it when a pipeline needs it.
- **Loading less.** Every file is still read, and every listed remote must still be checked out. Loading only the
  checkouts that are present is a separate change (`remote-commit-provenance.md`, "Not covered").

## Implementation Plan

### Phase 1 — ✅ DONE (2026-11-29) — the scope and the failed-document record

- `controllers/validation_scope.py`: `ValidationScope` (`needs()`, `needs_failure()`, `holds()`),
  `validation_scope()`, `SOLUTION_WIDE_KINDS`, `source_file()`.
- `document_reachability.py`: `reached_documents()` split into `reference_edges()` (with `as_written` for
  environment and tenant bases) and `walk_references()` from given roots. `document_unreferenced` is unchanged.
- `SolutionController.failed`: a `FailedDocument` per document or file the loader reported instead of indexing.
- `Diagnostic.related`, set by `dns_zone_declared_twice` and `duplicate_document`.
- Load-error sources keep `path (document N)`; `source_file()` strips it. Moving the number into `location` would
  have changed every load error's output for nothing.
- The audits (implicit lookups, findings without a source, checks comparing documents) are in "The rule" and
  "Findings from the five passes".
- Tests: `tests/strata/controllers/test_validation_scope.py` (two spokes under a hub; a deployment and an
  environment that extend partial bases; a name nothing indexes; a solution-wide document in a sibling's folder;
  every failure reason).

### Phase 2 — ✅ DONE (2026-11-29) — scoped `resolve()`

- `resolve(deployments=...)` and `require_valid(deployments=...)` (`solution_context.py`), as "Commands" describes.
- `ScopeFilter`, `ScopeOutcome` and `outside_scope_finding()` in `validation_scope.py`.
- `validation_scope()` takes the loader's failures, so a selected deployment that failed to load is in the scope.
- An unscoped call is unchanged: the existing suite passes untouched.
- Tests (`test_validation_scope.py`): a clean scoped run; the team's case (a sibling's `unknown_reference`), passing
  for spoke-a, failing for spoke-b and for both; a sibling's schema failure, needed and not; a selected deployment
  that failed to load; an unknown kind; an unparseable file (a warning); a duplicate of a needed name and of one not
  needed; a broken `Configuration` in a sibling's folder; an unknown deployment; the summary's five-file limit.

### Phase 3 — ✅ DONE (2026-11-29) — commands

- `open_valid()` (`commands/solution_open.py`) at all 21 `require_valid()` calls in commands that take a
  deployment, as "Commands" lists.
- `CommandRun.carry()`; `ScopeOutcome.notices()` and `ScopeOutcome.unjudged`.
- `validate --deployment NAME` (repeatable). An unknown name is a usage error (exit 2).
- Tests: the team's acceptance test as CLI tests in `test_validation_scope.py` (a broken spoke-b: `validate` fails,
  `validate --deployment spoke-a` passes with only `outside_scope`, adding `--deployment spoke-b` fails;
  `build run` and `deploy steps` pass for spoke-a with the notice and fail for spoke-b; `--strict` fails on an
  unparseable sibling; an unknown name exits 2; a clean scoped build has no notice), and `carry()` in
  `test_commands_run.py`.
- Found and fixed after phase 4: a `build` or `deploy` that failed validation reported only "Validation failed",
  without the findings, on the console and in JSON (`CommandRun._fail()` rendered the error's message). That was
  already so for an unscoped run; it mattered more once the user must tell a needed failure from a sibling's.
  `_fail()` now reports a `ValidationError`'s findings with the header and a FAILED footer, relative to the solution
  root (`ValidationError.root`, set by `require_valid()`); one without findings keeps its message. Tests in
  `test_commands_run.py` and `test_validation_scope.py`.

### Phase 4 — ✅ DONE (2026-11-29) — provenance and docs

- `ScopeOutcome.record()`; `write_resolved_manifest(validation=...)` in both writes of `build_run()`;
  `DeploymentManifestModel.validation` (`ManifestValidationModel`) from the deploy's context in `audit_run.py`.
- User docs: `solution.md` gains "Checking one deployment" (after "Documents in other repositories", which now
  points to it); `configuration.md`'s "Which commits were deployed" describes `validation`.
- Design docs: `validate-command.md` gains `--deployment` and "Scoped to deployments";
  `remote-commit-provenance.md`'s "Not covered" says a broken zone no longer blocks another's build.
- CHANGELOG and `VERSION.txt`: 2.13.0, a minor version, since it changes what `build run` and `deploy` fail on.
- Tests: the build's record with a broken sibling and clean (`test_validation_scope.py`); the manifest's record,
  scoped and unscoped (`test_audit_run.py`).

### Phase 5 — ✅ DONE (2026-11-30) — findings computed for another document

- `Diagnostic.subject` (not in `to_dict()`); `Diagnostics.add(..., subject=...)` and `extend(..., subject=...)`,
  which sets it on findings that have none, as `source` is set.
- Set at the three places that write `(for {name})`: `resolve_deployments()` for `per_leaf` problems,
  `check_name_rules()` and the environment and tenant spec substitution in `document_chains.py`. Set by the
  value-token check on every reached document other than the deployment itself, and by `_check_script_values()`.
- `ValidationScope.holds()`: a finding with a `subject` is held when the subject's file is in the scope.
  `ScopeFilter.split()` counts and names it by that file.
- Tests in `test_validation_scope.py`: the team's case (a partial base picking an environment by parameter, two
  leaves, one value missing) through `require_valid()` and the CLI (`build run ring-a` passes with `outside_scope`
  naming ring-b's file, `validate --deployment ring-a --strict` passes, `build run ring-b` fails with the unknown
  environment, a full `validate` fails); a base's literal error still fails every scope; an environment chain; a
  shared module's `${var:}`; `holds()` and `extend()`. Run against the 2.13.0 rule, every test but the literal-error
  one fails.
- CHANGELOG under 2.13.0, which isn't tagged yet (2.12.0 isn't either; GitHub's latest release is 2.11.0).

## Related Decisions

- [ADR-0022](../decisions/0022-strata-build-run.md) — `build run` renders and never executes; it starts from a valid
  solution.
- [unreferenced-documents.md](../design/unreferenced-documents.md) — `reached_documents()`, the walk the scope
  reuses.
- [remote-commit-provenance.md](../design/remote-commit-provenance.md) — the commit record a deleted folder makes
  dirty, and "Not covered" on partial loading.
- [validate-command.md](../design/validate-command.md) — what `validate` checks today.

## Remaining Work / Open Questions

- **An opt-out for `build` and `deploy`.** A pipeline that wants today's behaviour runs `strata validate` first.
  Add `--validate-all` only if someone asks.
- **A folder or layer selector** (`validate --scope deploy/hubs/zone-1`), for a hub pipeline that checks every
  spoke under it. See "Not covered".
- **Release.** 2.13.0 (R2–R4 shipped in 2.12.0, #358). Once released and the open items are settled or dropped,
  move this doc to `docs/design/`.

## Changelog

- 2026-11-30: Phase 5 built, after the team tested 2.13.0: a base shared by several spokes and picking a value by
  `${param:}` failed every spoke when one spoke's value didn't exist. `Diagnostic.subject` judges a finding by the
  document it was computed for. The audit found the value-token and script-value checks did the same with shared
  modules and workspaces.

- 2026-11-30: Code review fixes. An unparseable selected deployment names the unread files instead of a bare
  "Unknown deployment"; only `UnknownDeploymentError` becomes a usage error; carried notices survive a command that
  fails for another reason and never explain a failure; a scoped `validate` says when a needed load failure skipped
  the cross-document checks (`ScopeOutcome.checked`); the summary counts files that failed to load, not documents;
  `entry_of()` shared with `document_reachability.py`. A probe broke a sibling deployment seven ways (missing
  workspace, `extends`, tenant, version or environment, no workspace, extending itself) and ran the scoped
  commands over it: none crashed. Not covered by the probe: promotion rings and version documents.

- 2026-11-29: A command refused by validation reports the findings, not only "Validation failed".

- 2026-11-29: Phase 4 built. The audit manifest records the deploy's own scoped check rather than copying the
  build's, since that check is what ran before the deploy changed anything.

- 2026-11-29: Phase 3 built. `policy` and `integration` are scoped too (the draft left them unscoped); `audit` is
  not, since its DEPLOYMENT names records. A passing command reports the scope's notices through
  `CommandRun.carry()`. Information findings outside the scope are dropped, not counted: an unreferenced sibling
  document turned every scoped build's output into an `outside_scope` notice.

- 2026-11-29: Phase 2 built. A failure that can't be judged covers a document without a readable kind or name too;
  a selected deployment that failed to load is in the scope.

- 2026-11-29: Phase 1 built. Settled the solution-wide kinds, the findings without a source (three, kept), and the
  two checks that needed `related`; load-error sources keep their `(document N)` suffix.

- 2026-11-29: Created. Chosen over loading only the scope's folders and over validating only reached documents at
  load time: loading everything keeps implicit lookups working, and every check stays unchanged.
