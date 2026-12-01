# Selective Promotion — Design

- Status: current
- Last updated: 2026-12-01

## Overview

A customer must be able to move through the rings on its own cadence, not only ride the ring's. With one tagged
version document per ring holding a pin per customer (`assets/contoso-api`), the customer is already the pin key, so
the model needs no customer dimension. What was missing was a way to promote *some* keys: `promote apply` copied every
key a ring has in common with the ring before it, and rewrote each one as reviewed today. One customer moved only by
hand-editing its pin in the next ring's document.

Selective promotion adds four things on top of the promotion model of
[version-composition.md](version-composition.md) (V9–V12), shipped in 2.14.0:

- `--key PATTERN` on `promote apply` and `promote status` narrows them to the matching pin keys;
- `--dry-run` on `apply` shows what would change and writes nothing;
- `--changed-only` on `apply` leaves a pin already at the preceding ring's value alone;
- `apply` names the deployments a promotion moved, so a pipeline redeploys only those.

Promotion stays a mechanical copy-forward: nothing gates it, and strata still runs one deployment per command.

## Current Design

### The model it builds on

- A `Version` document tagged with `spec.promotion` (`ring`, `order`, optional `wave`) is a **slot**. A deployment's
  ring is the first tagged document it lists (V9). Shared documents stay untagged.
- A workspace's rollout is read from its deployable deployments (V10). Every row has an **owner** (the document that
  holds the pin) and is **shared** when deployments of another workspace list that owner too.
- Pins are addressed as `category/target` (`pin_key()`: `assets/contoso-api`, `remotes/iac`). The categories are
  `PIN_CATEGORIES`: `images`, `charts`, `remotes`, `artifacts`, `assets`.
- `apply_promotion()` picks the target wave and its source (the closest lower `order`), takes the values all source
  deployments run in common, and decides per `(key, owner)`: write it, or skip it as `shared` (without `--shared`),
  `own document`, `source own documents` or `not pinned` (V11). A written pin becomes
  `{version, status: current, reviewed: today}`: `reason` is dropped, `available` kept. Files are written with
  `ruamel.yaml`, so comments, order and quoting of untouched pins survive.

### K1, K10 — One selector, `--key PATTERN`

A pattern is matched case-sensitively with `fnmatch.fnmatchcase` (`*`, `?`, `[...]`) against `category/target`, the
spelling `promote status` prints, so a row can be pasted into the flag. `assets/contoso-api` is one customer,
`assets/c10*` a cohort, `remotes/*` the platform's remotes. The flag is repeatable and the patterns are a union. A
pattern whose category part (before the first `/`) has no wildcard must be in `PIN_CATEGORIES`: `asset/contoso-api`
is an error naming the valid categories, not a silent no-match.

`select_keys(patterns, keys) -> KeySelection` in `controllers/promotion_controller.py` owns the grammar, the
category check and the error text; `apply_promotion()` and `promote status` both use it. It returns what each
pattern matched, so `apply` can tell "matches nothing in the source" from "matches nothing the target pins".

The flag is `--key`, not `--pin`: `--pin NAME` on `build run`, `deploy run`, `deploy images`, `policy` and
`integration` names version *documents* that replace a deployment's list (V7), so on `promote` it would read as
"promote using these documents". `--key` matches the word the code already uses for `category/target`.

### K2, K3, K4 — What a selection does in `apply`

- **Without `--key` nothing changes**: every key is decided as before.
- **A selection narrows; it never widens.** It is applied to the target wave's keys before the per-`(key, owner)`
  decisions, which then run unchanged on what is left. `--shared`, the own-document rule and every skip apply to a
  selected key exactly as without `--key`, and a key is never created.
- **Pattern errors are collected and nothing is written** (`UsageError`, exit 2), all reported in one run:
  - an unknown category;
  - a pattern matching no key the source wave runs (`matches nothing in ring 'dev'`);
  - a pattern matching source keys, none of which the target pins (`promote never creates a key; add it with
    'strata version set'`).

  A glob that matches some keys the target lacks still runs: it promotes the rest and lists those as `not pinned`,
  since a ring may lag a newly onboarded customer.
- **Only selected keys are reported.** An unselected key is neither written nor listed, and a source key outside the
  selection is not a `not pinned` skip: promoting one customer must not print 249 lines about the others. The console
  says `1 of 251 keys selected`; JSON echoes the patterns in `selection`.
- **A written key is treated as new** (`status: current`, `reviewed: today`). Unselected pins keep their value,
  status, comments, order and quoting, so the diff is exactly the selected keys.

### K5 — `--dry-run` and the output

`--dry-run` runs everything, the pattern errors included, and writes nothing. It is useful for a whole-ring promotion
too.

Output is grouped by owning file, with and without `--dry-run`, since one promotion can write into a ring document
and, with `--shared`, a shared one:

```text
'qas' <- 'ring-dev' (dry run, nothing written, 1 of 5 keys selected)
versions/ring-qas.yaml
  ~  assets/contoso-api  v1.4.0 -> v1.5.0
would redeploy: qas-contoso
```

- `~` a changed value; `=` an unchanged one still rewritten (only without `--changed-only`); `-` a skip and why.
- When nothing is written, the header names the target document's file, and `(nothing written)` precedes the
  reasons.
- JSON only gains fields: `written` entries gain `previous` and `changed`; the top level gains `selection` (the
  patterns, or `null`), `dry_run`, `changed_only` and `deployments`; `skipped` gains the reason `unchanged`. `written`
  keeps its 4-tuple in `ApplyResult`, so existing callers are unchanged.

### K6 — `--changed-only`

A key whose target value already equals the source value is not written, so it keeps its `status`, `reviewed` and
`reason`: a `held` pin that did not move stays held. The check runs after the selection and the other skips, so a
shared or own-document key is still reported as such. Unchanged keys are counted on one line (`3 unchanged, left as
they are`, naming them when there are at most five) and listed in JSON `skipped` with reason `unchanged`. Zero
changed keys is a reported outcome, exit 0.

It is opt-in. The default stays "every key", because a whole-ring promotion's point is that the ring now matches its
predecessor and has been reviewed.

### K7, K8 — Waves, and no gating

The selection applies inside the wave `--wave` picks, and the source ring and wave are chosen as before:
`promote apply shop prd --wave canary --key 'assets/fabrikam-api'` moves an early customer in a split ring. Nothing
checks a customer's key against the platform keys it is promoted without; skew is the caller's choice.

### K9 — `promote status --key PATTERN`

Same grammar and matcher, repeatable, combining with `--ring` and with no WORKSPACE. The `← behind` marker is
computed on the whole view and rows are filtered afterwards, so a filter never changes what a row means. The empty
row of a tagged document with no pins never matches a key. A filter that matches nothing prints
`(no row matches --key '…' --ring …)` and exits 0, `--ring` alone included; an unknown category is a usage error,
checked before the solution is opened. JSON echoes `keys` next to `rings`.

### K11 — `apply` names the deployments to redeploy

Strata runs one deployment per command, and running several stays the pipeline's job. What a pipeline cannot work
out is *which* deployments a promotion moved: `deploy list --workspace shop --ring qas` returns every qas customer.
`apply` knows. It builds the `VersionMatrix` once (every deployable deployment's composed pins, the document each pin
comes from, and the targets it uses) and passes it to `build_promotion_view()`.

`ApplyResult.deployments` is every deployment, in any workspace or ring, that takes a key whose value the run changes
(`~`) **from the document written** and **uses its target** (`DeploymentPins.targets`, from `pinnable_targets()`):

- "From the document written", not "in the target wave": a document `--shared` writes is listed by other workspaces,
  and a shared document can be listed by several rings; those deployments move too.
- "Uses its target": the view lists every pin of a slot's own document against every deployment in the slot, so
  `assets/contoso-api` in `ring-qas` is a row of every qas deployment, but only `qas-contoso` binds that asset.
- An `=` key only refreshes its status and moves nobody; a skipped key moves nobody.

Console: `redeploy: qas-contoso` (`would redeploy:` with `--dry-run`). JSON: `deployments`. The pipeline flow
([CI pipeline](../how-to/ci-deploy-pipeline.md)):

```text
strata promote apply shop qas --key 'assets/contoso-api' -o json   -> "deployments": ["qas-contoso"]
commit the version file
matrix over deployments: strata build run D, then strata deploy run D
```

### Worked example

Workspace `shop`, three rings with one tagged document each, a platform remote and one asset pin per customer; a
shared, untagged `core` document listed by `shop` and by `billing`. One deployment per customer per ring:
`qas-contoso` lists `[ring-qas, core]`.

| key                    | `ring-dev` (order 1)   | `ring-qas` (order 2) | `ring-prd` (order 3) |
| ---------------------- | ---------------------- | -------------------- | -------------------- |
| `remotes/iac`          | v2.2.0                 | v2.1.0               | v2.1.0               |
| `assets/contoso-api`   | v1.5.0                 | v1.4.0               | v1.4.0               |
| `assets/fabrikam-api`  | v1.5.0                 | v1.5.0, **held**     | v1.4.0               |
| `assets/northwind-api` | v1.3.0                 | v1.3.0               | v1.3.0               |
| `remotes/platform`     | `core`: v3.0.0, shared | same                 | same                 |

1. `promote status shop --key 'assets/contoso-api'` shows three rows, Contoso in each ring, instead of fifteen.
2. `promote apply shop qas --key 'assets/contoso-api' --dry-run` shows one `~` line and `would redeploy:
   qas-contoso`; no file changes.
3. Without `--dry-run` the diff of `ring-qas.yaml` is one entry:

   ```diff
        assets:
   -      contoso-api: v1.4.0
   +      contoso-api:
   +        version: v1.5.0
   +        status: current
   +        reviewed: 2026-11-30
          fabrikam-api:
   ```

   Fabrikam's `held` entry, Northwind and `remotes/iac` are byte-identical. The pipeline deploys `qas-contoso` only.
4. `--key 'asset/contoso-api' --key 'assets/wingtip-api'` fails with both errors in one run, exit 2.
5. The platform moves: `promote apply shop qas --changed-only` writes `remotes/iac`, leaves the three customer pins
   alone (Fabrikam stays held), skips `remotes/platform` as shared, and names all three qas deployments, since each
   runs `remotes/iac`. Without `--changed-only` the customers are rewritten as `=` and Fabrikam loses its hold; the
   redeploy list is the same.
6. `promote apply shop prd --key 'assets/contoso-api'` takes Contoso on to prd. No other customer's pin in any ring
   document was touched.

The example is the fixture of `tests/strata/controllers/test_selective_promotion.py`.

### Cost

The selection itself is a set filter; the cost is building the matrix, which walks each deployment once. Promoting
one customer of 300 in two rings changes one line and walks no deployment twice
(`test_scale_per_customer.py`, slow, counted in `documents_reached_by_deployment()` as version-composition.md's cost
tests do, not timed). A scratch run with 250 customers in three rings took 1.55s for the apply, nearly all of it the
matrix.

### Where the code is

| Module                                         | What                                                                                   |
| ---------------------------------------------- | -------------------------------------------------------------------------------------- |
| `controllers/promotion_controller.py`          | `select_keys()`, `KeySelection`, `check_key_patterns()`, `filter_status_rows()`, `apply_promotion(..., keys=, dry_run=, changed_only=)`, `_moved_deployments()` |
| `commands/promote_command.py`                  | `apply --key/--dry-run/--changed-only`, `status --key`, the grouped console output     |
| `tests/.../test_selective_promotion.py`        | the worked example as tests, controller and CLI                                        |
| `tests/.../test_scale_per_customer.py`         | one customer of 300, walk count                                                        |

### Out of scope

- **A wave per customer** (one version document per customer per ring): brings back the duplicated platform pins and
  the `(ring, order, wave)` slot clashes.
- **A customer's own version document as the selector.** `apply` never writes one (`own document`). One such
  document across a customer's rings pins the same value in every ring, so it cannot move through them; one per ring
  is the wave per customer above.
- **`--exclude`**: "everything but the customers" is `--key 'remotes/*' --key 'images/*' --key 'charts/*'`; an
  exclude flag adds precedence rules for no case that needs them yet.
- **Regex patterns**: harder to quote on every shell for no extra reach. **A `--tenant` shorthand**: it needs
  deployment-to-asset resolution, which is not a pin concept.
- **Running several deployments from strata** (`deploy run --all`, `promote apply --deploy`): ordering,
  parallelism, approvals between rings, retries and per-deployment logs are what a pipeline does; one process running
  many deploys would leave a half-done run on the first failure, and would be gating by another name.

## Related Decisions

- [version-composition.md](version-composition.md) — V7 (`--pin`), V9–V12 (rings and promotion), `VersionMatrix`.
- [ADR-0063](../decisions/0063-a-deployment-lists-several-version-documents.md) — a deployment lists several
  version documents; every pin has one owning document, the one `apply` writes into.
- [ADR-0065](../decisions/0065-remove-version-spec-workspace-in-2-7.md) — rollouts are read from the deployments.
- [ADR-0019](../decisions/0019-version-pinning.md) — pins with `status`, `reason` and `reviewed`.

## History

- **Why per-customer promotion.** Raised as Q7 of the per-customer repositories work (`remotes-at-scale.md`, work
  doc, removed in 2.7): does each customer promote on its own, or ride the platform's rollout? Investigated on
  2026-10-20 with 250 customers pinned in three ring documents: `promote apply qas` copied all 251 common keys and
  rewrote every one with `reviewed: today`, 240 of them unchanged, and `promote status` printed 753 rows. Decided:
  customers promote on their own cadence, with no customer dimension in the model. Designed then as Phases 7–10 of
  the promotion work doc (`promotion.md`, decisions S1–S10), with a `--pin` glob; not built while no solution used
  rings. Q7 never became a GitHub issue: it was decided before the open items were moved.
- **Restated against 2.7 (2026-11-30).** 2.7 rebuilt the promotion view and `apply` on the deployments' composed
  pins and gave `--pin` to the commands that run a deployment, so the flag became `--key`, output was grouped by
  owning file, the selection was fitted to the skips `apply` already reported, and a customer's own document was
  considered and rejected as the selector. K11 was added after asking whether strata should run several deployments:
  no, but it should say which.
- **K11 needed the matrix, not only the view.** The first version named every deployment of the target wave running
  a changed key, which for one customer's pin was every customer. It now requires the deployment to use the target.
- **The end-of-line comment survives**: `contoso-api: v1.4.0  # note` keeps `# note` on the key's line, with the
  new map below it.
- **A dropped test.** "A source disagreement on an unselected key does not block" cannot happen: a key counts on the
  source side only when its owner is listed by every deployment of the wave, so it has one value. The disagreement
  check stays as a guard.
- **`promote status --ring` matching nothing** used to print "no tagged version documents for this workspace", which
  was wrong when the workspace has them in other rings; every empty filtered result now says no row matches.
- **The scale test uses two rings, not three.** Promoting needs one source and one target, and each ring adds 300
  deployments to open (about 25s). A wall-clock budget was replaced by a walk count.
- **A code review** found: the redeploy list missed deployments of a `--shared` document in other workspaces and
  rings; "every key already has the preceding ring's value" printed when keys were skipped for other reasons; a dry
  run printed `redeploy:`; the target file was not named when nothing was written; `ApplyResult.changed()` scanned
  `written` for each entry; patterns were matched against the source twice. All fixed. Not changed: two rows of one
  owner cannot differ in value, and two deployments cannot share a name (a load error).
