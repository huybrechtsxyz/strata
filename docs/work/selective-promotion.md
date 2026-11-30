# Selective Promotion — Work

- Status: in-progress — all four phases shipped (2.14.0); only closing the Q7 issue is open
- Last updated: 2026-11-30

## Overview

A customer must be able to move through the rings on its own cadence, not only ride the ring's. With one tagged
version document per ring holding a pin per customer (`assets/contoso-api`), the customer is already the pin key,
so the model needs no customer dimension. What is missing is a way to promote *some* keys: `promote apply` copies
every key a ring has in common with the ring before it.

[promotion.md](promotion.md) designed this on 2026-10-20 as its Phases 7–10. Release 2.7 (#347, ADR-0065) then
rebuilt the promotion view and `promote apply` on the deployments' composed pins
([version-composition.md](../design/version-composition.md) V9–V12), and gave `--pin` a different meaning on the
commands that run a deployment. This doc replaces those four phases. It restates them against the code as it is
now: part 1 is what exists, part 2 the design on top of it, part 3 a worked example, part 4 the plan.

## Part 1 — What exists

### The model

- A `Version` document tagged with `spec.promotion` (`ring`, `order`, optional `wave`) is a **slot**. A deployment's
  ring is the first tagged document it lists (V9). Shared documents stay untagged.
- A workspace's rollout is read from its deployable deployments (V10): each tagged document they list is a slot,
  and a slot's rows are the pins its deployments run. All pins of the slot's own document are rows; a pin another
  listed document owns is a row where the deployment uses its target. Every row has an **owner** (the document that
  holds the pin) and is **shared** when deployments of another workspace list that owner too.
- Pins are addressed as `category/target` (`pin_key()`: `assets/contoso-api`, `remotes/iac`). The categories are
  `PIN_CATEGORIES`: `images`, `charts`, `remotes`, `artifacts`, `assets`.

### `strata promote status [WORKSPACE] [--ring RING]...`

One row per pin, per wave, per ring, with the owner (`(shared)` when shared) and a `← behind` marker. The marker
compares sibling waves of one `(ring, order)` per target, only when every value parses as a version (an `images`
pin by its tag). Without WORKSPACE every workspace in a rollout is shown, with a workspace column. `--ring` filters
the rows. Always exits 0; promotion inconsistencies are shown, `strata validate` fails on them. JSON: `workspace`,
`rings`, `rows`.

### `strata promote apply WORKSPACE RING [--wave W] [--shared]`

`apply_promotion()` in `controllers/promotion_controller.py`:

1. Builds the workspace's view and refuses (`UsageError`) when it has a promotion error.
2. Picks the target wave (`--wave` required when RING is split) and the source: the closest lower `order`, its only
   wave or the same-named one.
3. Source values: what the source wave's deployments run, leaving out rows of a customer's own document (one only
   some of the wave's deployments list).
4. Walks the target wave's pins, one decision per `(key, owner)`:
   - not run by the source: nothing (or skipped `source own documents` when only own documents run it there);
   - owner is shared and no `--shared`: skipped `shared`;
   - owner is a customer's own document: skipped `own document`;
   - the source deployments disagree on the value: collected, and the run stops with a `UsageError` naming them;
   - otherwise written.
5. Source keys the target does not pin: skipped `not pinned` (a key is never created).
6. Writes each owner's file with `ruamel.yaml` (comments, order and quoting of untouched pins survive). A written pin
   always becomes `{version, status: current, reviewed: today}`: `reason` is dropped, `available` kept. The file is
   re-validated through `VersionModel`.

`ApplyResult` carries `copied` `(category, target, value)`, `written` `(…, owner)` and `skipped`
`(key, owner, reason)`. Console prints `+ category.target = value (status: current)` per write and one `-` line per
skip with its reason. JSON adds those three lists to `workspace`, `ring`, `order`, `wave`, `source_version`,
`target_version` and `path`. Exit 0 also when nothing is copied.

### `strata promote view WORKSPACE [--output-path PATH]`

The structured `PromotionView` as YAML or JSON. Not touched by this design.

### What is missing

Measured on 2026-10-20 with 250 customer keys in three ring documents, and unchanged by 2.7 (step 4 still writes
every common key):

- `promote apply qas` copies all 251 common keys (250 customers and a platform pin) and rewrites every one with
  `reviewed: today`, including the 240 whose value did not change. `--wave` is the only selector.
- `promote status` prints 753 rows; `--ring` narrows by ring, nothing narrows by pin.
- There is no preview: `apply` writes straight away.

So today one customer moves only by hand-editing its pin in the next ring's document.

## Part 2 — The design

What promotion.md settled as S1–S10 holds, with four changes forced by 2.7: the flag name, writes into several
owning files, the skips `apply` already reports, and `status --ring`, which already exists.

### K1 — One selector, `--key PATTERN`, repeatable

A pattern is matched case-sensitively with `fnmatch.fnmatchcase` (`*`, `?`, `[...]`) against `category/target`,
the spelling `promote status` prints, so a row can be pasted into the flag. `assets/contoso-api` is one customer,
`assets/c10*` a cohort, `remotes/*` the platform's remotes. A pattern whose category part (before the first `/`)
has no wildcard must be in `PIN_CATEGORIES`: `asset/contoso-api` is an error naming the valid categories, not a
silent no-match.

**Not `--pin`.** In 2.7 `--pin NAME` on `build run`, `deploy run`, `deploy images`, `policy` and `integration`
names version *documents* that replace a deployment's list (V7). The same flag on `promote` meaning a pin-key
pattern would read as "promote using these documents". `--key` matches the words the code and docs already use
for `category/target` (`pin_key()`, "the matrix key of a pin").

Glob, not regex (harder to quote on every shell, no extra reach) and not a `--tenant` shorthand (that needs
deployment-to-asset resolution, which is not a pin concept).

### K2 — Without `--key`, nothing changes

Every key is decided as in part 1, step 4. A regression test pins this.

### K3 — A selection narrows; it never widens

The selection is applied to the target wave's keys before step 4; everything else in step 4 runs unchanged on what
is left. So `--shared`, the own-document rule and every existing skip apply to a selected key exactly as without
`--key`, and a key is still never created.

- **Errors, all collected, nothing written** (`UsageError`, exit 2):
  - a pattern with an unknown category;
  - a pattern that matches no key the source wave runs ("matches nothing in ring 'dev'");
  - a pattern that matches source keys, none of which the target pins (adds "promote never creates a key; add it
    with `strata version set`").
- **A selected key skipped by step 4** (`shared`, `own document`, `source own documents`) is listed, exit 0, as
  every skip is today (V11).
- **The disagreement check covers selected keys only.** Two source deployments disagreeing on a key nobody selected
  does not block a promotion of another key. (Today it already covers only keys that would be written.)
- **Only selected keys are reported.** A source key outside the selection is not a `not pinned` skip, and an
  unselected key is not listed at all: promoting one customer must not print 249 lines about the others. The
  console says `1 of 251 keys selected`; JSON echoes the patterns in `selection`.

### K4 — A written key is treated as new

Unchanged from part 1, step 6: `status: current`, `reviewed: today`, `reason` dropped, `available` kept. Unselected
pins keep their value, status, comments, order and quoting, so the diff is exactly the selected keys.

### K5 — `--dry-run`

Runs everything, including the errors in K3, and writes nothing. It reports each key the run would write, with the
target's current value and the value it would take, and the deployments K11 names. Useful for a whole-ring
promotion too.

Output is **grouped by owning file**, with and without `--dry-run`: since 2.7 one promotion can write into a ring
document and, with `--shared`, a shared one.

### K6 — `--changed-only`

A key whose target value already equals the source value is not written, so it keeps its `status`, `reviewed` and
`reason` (a `held` pin that did not move stays `held`). Opt-in: the default stays "every key", because a whole-ring
promotion's point is that the ring now matches its predecessor and has been reviewed. Composes with `--key` and
`--dry-run`. Zero changed keys is a reported outcome, exit 0.

Without the flag an unchanged key is still written and shown as `=`; with it, it is counted on one line (`248
unchanged, left as they are`, naming the keys when there are at most five) and listed in JSON `skipped` with reason
`unchanged`, owner included. When nothing changes at all the console says `every key already has the preceding
ring's value — nothing written`, not "no common pin keys". The check runs after the selection and the other skips,
so a shared or own-document key is still reported as such; an unchanged key moves no deployment either way (K11).

### K7 — Waves and the source ring as today

The selection applies inside the wave `--wave` picks; the source ring and wave are chosen as in part 1, step 2. An
early customer in a split ring is `promote apply shop prd --wave canary --key assets/fabrikam-api`.

### K8 — Skew is the caller's choice

Nothing checks a customer's key against the platform keys it is promoted without. Promotion stays a mechanical
copy-forward with no gating.

### K9 — `promote status --key PATTERN`

Same grammar and matcher, repeatable, combines with `--ring` and with no WORKSPACE. The `← behind` marker is
computed on the whole view and rows are filtered afterwards, so a filter never changes what a row means. The empty
row of a tagged document with no pins never matches a key. A filter that matches nothing prints a note and exits 0
(status shows, it does not fail); an unknown category is a usage error, exit 2. JSON echoes `keys` next to `rings`.

### K10 — One matcher

`select_keys(patterns, keys) -> KeySelection` in `promotion_controller.py` owns the grammar, the category check and
the error text; `apply_promotion()` and `promote status` both call it. It returns the matched keys per pattern, so
`apply` can tell "matches nothing in the source" from "matches nothing the target pins".

### K11 — `apply` names the deployments to redeploy

Strata runs one deployment per command, and running several stays the CI's job (see Rejected). What the CI cannot
work out is *which* deployments a promotion moved: `deploy list --workspace shop --ring qas` returns every qas
customer, and `--tenant` only works when tenant names happen to match pin keys. `apply` already knows: the version
matrix has every deployable deployment's composed pins, with the document each pin comes from, and the targets it
uses (`DeploymentPins.targets`, from `pinnable_targets()`).

- `ApplyResult.deployments`: every deployment, in any workspace or ring, that takes a key whose value the run
  changes (`~`) **from the document written** and **uses its target**.
  - "From the document written", not "in the target wave": a document `--shared` writes is listed by other
    workspaces, and a shared document can be listed by several rings, and all of those deployments move too.
  - "Uses its target": the view lists every pin of a slot's own document against every deployment in the slot
    (V10), so `assets/contoso-api` in `ring-qas` is a row of all three qas deployments, but only `qas-contoso` binds
    that asset. A pin no deployment uses moves nobody.
- A key rewritten at the same value (`=`) only refreshes its status and does not count; a skipped key does not
  count.
- Reported with `--dry-run` too, so a pipeline can plan its matrix before anything is written.
- Console: one line, `redeploy: qas-contoso` (`would redeploy:` with `--dry-run`). JSON: `deployments`.
- Zero changed keys gives an empty list.

The CI flow it supports:

```text
strata promote apply shop qas --key 'assets/contoso-api' -o json   -> "deployments": ["qas-contoso"]
commit the version file
matrix over deployments: strata build run D, then strata deploy run D
```

### Output

Console, `apply`:

```text
~  assets/contoso-api   v1.4.0 -> v1.5.0
=  remotes/iac          v2.1.0                 (unchanged, rewritten)
-  remotes/platform (core) not promoted: is shared by other workspaces; use --shared
```

`~` a changed value, `=` an unchanged one that is still written (only without `--changed-only`), `-` a skip, as
today. Keys print as `category/target` (today `category.target`), the spelling `--key` takes.

JSON, additive: `written` entries gain `previous` and `changed`; the top level gains `selection` (the patterns, or
`null`), `dry_run`, `changed_only` and `deployments` (K11); `skipped` gains the reason `unchanged`. `copied` stays as
it is.

### Rejected

- **A wave per customer** (one version document per customer per ring): brings back the duplicated platform pins and
  the `(ring, order, wave)` slot clashes.
- **A customer's own version document as the selector.** Since 2.7 a customer can list its own document, and
  `apply` never writes one (`own document`). One such document across a customer's rings pins the same value in
  every ring, so it cannot move through them; one per ring is the rejected wave per customer.
- **`--exclude`**: "everything but the customers" is `--key 'remotes/*' --key 'images/*' --key 'charts/*'`; an
  exclude flag adds precedence rules for no case that needs them yet.
- **Regex patterns**: harder to quote on every shell for no extra reach.
- **Running several deployments from strata** (`deploy run --all`, or `promote apply --deploy`): ordering,
  parallelism, approvals between rings, retries, rerunning one failed customer and per-deployment logs are what a
  pipeline does; one process running many deploys would leave a half-done run on the first failure, and would be
  gating by another name. Strata names the deployments (K11, `deploy list -o json`); the CI runs them
  ([ci-deploy-pipeline.md](../how-to/ci-deploy-pipeline.md)).

## Part 3 — Worked example, step by step

### Starting point

Workspace `shop`, three rings, one tagged document each, holding a platform remote and one asset pin per customer.
A shared, untagged `core` document is listed by `shop` and by another workspace, `billing`.

| key                    | `ring-dev` (order 1) | `ring-qas` (order 2) | `ring-prd` (order 3) |
| ---------------------- | -------------------- | -------------------- | -------------------- |
| `remotes/iac`          | v2.2.0               | v2.1.0               | v2.1.0               |
| `assets/contoso-api`   | v1.5.0               | v1.4.0               | v1.4.0               |
| `assets/fabrikam-api`  | v1.5.0               | v1.5.0, **held**     | v1.4.0               |
| `assets/northwind-api` | v1.3.0               | v1.3.0               | v1.3.0               |
| `remotes/platform`     | `core`: v3.0.0, shared | same               | same                 |

Nine deployments, one per customer per ring: `qas-contoso` lists `[ring-qas, core]`, and so on.

```yaml
# versions/ring-qas.yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: ring-qas
spec:
  promotion: { ring: qas, order: 2 }
  pins:
    remotes:
      iac: v2.1.0
    assets:
      contoso-api: v1.4.0
      fabrikam-api:
        version: v1.5.0
        status: held
        reason: hold until the March maintenance window
      northwind-api: v1.3.0
```

### Step 1 — Where is Contoso? (K9)

```text
$ strata promote status shop --key 'assets/contoso-api'
  ring  order  wave  target              version  status   owner
  dev   1      -     assets/contoso-api  v1.5.0   current  ring-dev
  qas   2      -     assets/contoso-api  v1.4.0   current  ring-qas
  prd   3      -     assets/contoso-api  v1.4.0   current  ring-prd
```

Three rows instead of fifteen (five keys in three rings). Today only `--ring` filters.

### Step 2 — Preview moving Contoso to qas (K1, K3, K5, K11)

```text
$ strata promote apply shop qas --key 'assets/contoso-api' --dry-run
  'qas' <- 'ring-dev' (dry run, nothing written, 1 of 5 keys selected)
  versions/ring-qas.yaml
    ~  assets/contoso-api  v1.4.0 -> v1.5.0
  would redeploy: qas-contoso
```

The source is the closest lower order, dev. Of qas's five keys only the selected one is reported; `remotes/platform`
is not selected, so it is not a skip either. No file changes.

### Step 3 — Do it (K4)

```text
$ strata promote apply shop qas --key 'assets/contoso-api'
  'qas' <- 'ring-dev' (1 of 5 keys selected)
  versions/ring-qas.yaml
    ~  assets/contoso-api  v1.4.0 -> v1.5.0
  redeploy: qas-contoso
```

The diff of `ring-qas.yaml` is one entry:

```diff
     assets:
-      contoso-api: v1.4.0
+      contoso-api:
+        version: v1.5.0
+        status: current
+        reviewed: 2026-11-30
       fabrikam-api:
```

Fabrikam's `held` entry, Northwind and `remotes/iac` are byte-identical. Today, without `--key`, the same command
rewrites all four keys and clears Fabrikam's hold. The CI then builds and deploys `qas-contoso` only.

### Step 4 — Check

```text
$ strata promote status shop --key 'assets/contoso-api'
  ring  order  wave  target              version  status   owner
  dev   1      -     assets/contoso-api  v1.5.0   current  ring-dev
  qas   2      -     assets/contoso-api  v1.5.0   current  ring-qas
  prd   3      -     assets/contoso-api  v1.4.0   current  ring-prd
```

Contoso is now a ring ahead of Fabrikam and Northwind in qas, which is intended (K8: nothing gates it).

### Step 5 — Mistakes are collected, nothing is written (K1, K3)

```text
$ strata promote apply shop qas --key 'asset/contoso-api' --key 'assets/wingtip-api'
  Error: --key 'asset/contoso-api': unknown category 'asset' (images, charts, remotes, artifacts, assets).
         --key 'assets/wingtip-api': matches nothing in ring 'dev'.
```

Exit 2, both errors in one run.

### Step 6 — A customer only dev has (K3)

Wingtip is onboarded in dev only: `ring-dev` gains `wingtip-api: v1.0.0`.

```text
$ strata promote apply shop qas --key 'assets/wingtip-api'
  Error: --key 'assets/wingtip-api' matches keys ring 'qas' does not pin (assets/wingtip-api) — promote never
         creates a key; add it with 'strata version set'.
```

A glob such as `--key 'assets/*'` still runs: it promotes the others and lists Wingtip as `not pinned`, since a
ring may lag a newly onboarded customer.

### Step 7 — A whole-ring promotion that leaves unchanged pins alone (K6, K11)

The platform moves: dev's `remotes/iac` v2.2.0 goes to qas.

```text
$ strata promote apply shop qas --changed-only
  'qas' <- 'ring-dev'
  versions/ring-qas.yaml
    ~  remotes/iac  v2.1.0 -> v2.2.0
  3 unchanged, left as they are (assets/contoso-api, assets/fabrikam-api, assets/northwind-api)
  -  remotes/platform (core) not promoted: is shared by other workspaces; use --shared
  redeploy: qas-contoso, qas-fabrikam, qas-northwind
```

```diff
     remotes:
-      iac: v2.1.0
+      iac:
+        version: v2.2.0
+        status: current
+        reviewed: 2026-11-30
```

Every qas deployment runs `remotes/iac`, so all three are redeployed. Without `--changed-only` (today's behaviour,
still the default):

```text
  ~  remotes/iac           v2.1.0 -> v2.2.0
  =  assets/contoso-api    v1.5.0   (unchanged, rewritten)
  =  assets/fabrikam-api   v1.5.0   (unchanged, rewritten)
  =  assets/northwind-api  v1.3.0   (unchanged, rewritten)
  -  remotes/platform (core) not promoted: is shared by other workspaces; use --shared
  redeploy: qas-contoso, qas-fabrikam, qas-northwind
```

Here Fabrikam loses `held` and its reason, and every key gets `reviewed: 2026-11-30` although one value changed.
The redeploy list is the same: an `=` key moves nobody.

### Step 8 — Contoso continues to prd

```text
$ strata promote apply shop prd --key 'assets/contoso-api'
  'prd' <- 'ring-qas' (1 of 5 keys selected)
  versions/ring-prd.yaml
    ~  assets/contoso-api  v1.4.0 -> v1.5.0
  redeploy: prd-contoso
```

Contoso went dev → qas → prd on its own cadence, and no other customer's pin in any ring document was touched.

## Part 4 — Implementation plan

Each phase ends with the check script clean.

### Phase 1 — ✅ DONE — `select_keys()`, `--key` and `--dry-run` on `promote apply`

- [x] `select_keys(patterns, keys)` and `KeySelection` in `promotion_controller.py` (K1, K10).
- [x] `apply_promotion(..., keys=None, dry_run=False)`: the selection narrows the target keys before step 4; the K3
  errors are collected and raised before anything is written; `dry_run` skips the writes only.
- [x] `ApplyResult`: `previous` and `changed` per written key, `selection`, `dry_run`, `deployments` (K11).
- [x] `promote apply --key PATTERN` (repeatable) and `--dry-run`; console `~`/`=`/`-` with `category/target`,
  grouped by owning file; JSON additive.
- **Tests (controller):** exact, glob and several patterns select the union; no `--key` writes what it wrote before
  (regression); each K3 error, and several reported together with the file unchanged; a glob with some keys the
  target lacks promotes the rest; a selected shared key is skipped without `--shared` and written with it; a
  selected own-document key is skipped; unselected pins byte-identical after the write; `--dry-run` leaves every
  file unchanged; `--wave` with `--key` on a split ring; `deployments` names only those running a changed key (one
  customer's key: that customer's deployment; a ring document's platform key: all of them; an `=` or skipped key:
  none), and is the same with `--dry-run`; a scalar pin with an end-of-line comment rewritten as a map.
- **Tests (CLI):** the flags reach the controller; JSON carries the new fields; exit 2 on a pattern error.
- **Shipped as:** `select_keys()`/`KeySelection`, `apply_promotion(..., keys=, dry_run=)` and the new `ApplyResult`
  fields (`previous`, `selection`, `selected`, `total`, `dry_run`, `deployments`, `paths`, `changed()`) in
  `controllers/promotion_controller.py`; `--key`/`--dry-run` in `commands/promote_command.py`. `written` keeps its
  4-tuple, so existing callers and tests are unchanged. Tests: `tests/strata/controllers/test_selective_promotion.py`
  (the part 3 fixture, controller and CLI), one own-document case in `test_version_composition.py`, and one console
  assertion updated in `test_commands_promote.py` (`images.api = …` became `~  images/api  … -> …`).
  - K11 needed the matrix, not only the view: every pin of a slot's own document is a row of every deployment in the
    slot, so "runs it" alone named all three qas customers. `apply_promotion()` now builds the `VersionMatrix` once
    and passes it to `build_promotion_view()`.
  - The end-of-line comment survives: `contoso-api: v1.4.0  # note` becomes `contoso-api:         # note` with the
    map below it.
  - Dropped from the test list: "a source disagreement on an unselected key does not block". It cannot happen: a key
    counts on the source side only when its owner is listed by every deployment of the wave (not an own document),
    so it has one value. The disagreement check stays as a guard.
  - Scratch run, 250 customers in three ring documents: `--key assets/c1042-api` selected 1 of 252 keys, changed one
    entry, named `qas-c1042`; the apply took 1.55s (750 deployments resolved and walked), on top of opening the
    solution.

### Phase 2 — ✅ DONE — `--changed-only`

- [x] `apply_promotion(..., changed_only=False)`: an unchanged key is not written and is skipped `unchanged`.
- [x] Console count line; `=` lines only without the flag.
- **Tests:** an unchanged `held` pin keeps status, reason and `reviewed`; a changed one is rewritten; composes with
  `--key` and `--dry-run`; zero changed keys exits 0.
- **Shipped as:** `apply_promotion(..., changed_only=)` and `ApplyResult.changed_only` in
  `controllers/promotion_controller.py`; `--changed-only` in `commands/promote_command.py`, with JSON `changed_only`
  and the count line (`_UNCHANGED_LISTED = 5` names at most). Six tests in `test_selective_promotion.py`: the held
  pin left byte for byte with the changed keys written and every deployment named (platform key), composition with
  `--key` and `--dry-run`, nothing changed (no file touched, no deployment), the default still rewriting a held pin,
  and the console and JSON.

### Phase 3 — ✅ DONE — `promote status --key`

- [x] `--key PATTERN` (repeatable) through `select_keys()`, applied after `build_status_rows()` (K9); JSON `keys`.
- **Tests:** one customer across rings; `← behind` unchanged by a filter; with `--ring` and without WORKSPACE; a
  filter matching nothing prints a note and exits 0; an unknown category exits 2.
- **Shipped as:** `check_key_patterns()` and `filter_status_rows()` beside `select_keys()` in
  `controllers/promotion_controller.py`; `promote status --key` in `commands/promote_command.py`. The category check
  runs before the solution is opened, so a typo fails at once. Six tests in `test_selective_promotion.py`; the
  `behind` one asserts the filtered JSON rows are exactly the matching unfiltered rows, on a split prd ring whose
  general wave trails canary. The placeholder row is tested on `filter_status_rows()` directly: in the worked
  example every prd deployment also runs `core`, so no ring there is ever empty.
  - A filter matching nothing prints `(no row matches --key '…' --ring …)`. That includes `--ring` alone, which
    used to print "no tagged version documents for this workspace" — wrong when the workspace has them in other
    rings. With no filter, an empty table keeps the old text.

### Phase 4 — ✅ DONE except the issue — docs, scale, close-out

- [x] `docs/config/version.md` (promote section) and the `promote status`/`apply` help text, with the part 3
  examples; `docs/how-to/share-version-pins-across-workspaces.md` if it shows `apply` output;
  `docs/how-to/ci-deploy-pipeline.md` gains the K11 flow (promote, commit, matrix over `deployments`).
- [x] `test_scale_per_customer.py`: three ring documents, promote one customer of 300, assert only that pin
  changed. Not a wall-clock budget: Phase 1's scratch run took 1.55s for 750 deployments, all in walking the
  deployments once (the matrix). Guard the cost the way version-composition.md does, by counting walks.
- [x] CHANGELOG entry.
- [x] promotion.md: replace "Selective promotion" and Phases 7–10 with a pointer here.
- [ ] Close the GitHub issue that replaced remotes-at-scale.md's Q7.
- **Shipped as:** 2.14.0 (`VERSION.txt`, CHANGELOG with an Added and a Changed section: the console format of
  `apply` and the "no row matches" note are the visible changes; JSON only gains fields).
  - `version.md`: a "One customer at a time" bullet under the promote bullet. `share-version-pins-across-workspaces.md`
    showed no `apply` output, so nothing there needed fixing; it gains a short "Moving one customer through the
    rings" section. `ci-deploy-pipeline.md`: deploy only what moved, next to the existing `deploy list` matrix note.
  - Scale test: two rings (qas, prd), not three; promoting needs one source and one target, and each ring adds 300
    deployments to open. `test_promoting_one_customer_of_hundreds_changes_one_entry_and_walks_each_deployment_once`
    (slow): one line of `ring-prd.yaml` changes, `selected`/`total` is 1/300, one deployment named, and no
    deployment walked twice (counted in `documents_reached_by_deployment()`, as `test_version_composition.py`
    does). About 25s, nearly all in opening 600 generated deployments.

## Related Decisions

- [ADR-0063](../decisions/0063-a-deployment-lists-several-version-documents.md) — a deployment lists several
  version documents; every pin has one owning document, the one `apply` writes into.
- [ADR-0065](../decisions/0065-remove-version-spec-workspace-in-2-7.md) — rollouts are read from the deployments.
- [ADR-0019](../decisions/0019-version-pinning.md) — pins with `status`, `reason` and `reviewed`.
- [version-composition.md](../design/version-composition.md) — V7 (`--pin`), V9–V12 (rings and promotion).
- [promotion.md](promotion.md) — the promotion model, and the October design this replaces.

## Remaining Work / Open Questions

- Which GitHub issue holds remotes-at-scale.md's Q7 (to link here and close). The last open item: once it is
  closed, this doc moves to `docs/design/` (parts 3 and 4 collapse into the design and a `## History`).

## Changelog

- 2026-11-30: Created from promotion.md's Phases 7–10, restated against 2.7: `--pin` renamed `--key` (V7 took
  `--pin`), the dry-run grouped by owning file, selection fitted to the skips `apply` already reports,
  `status --ring` recorded as shipped, and a customer's own document considered and rejected as the selector.
- 2026-11-30: Added K11 (`apply` names the deployments that run a changed key) and rejected running several
  deployments from strata. Part 3 rewritten as a step-by-step walk-through with the file diffs; output grouped by
  owning file in both modes, not only `--dry-run`.
- 2026-11-30: **Shipped Phase 1** (`--key`, `--dry-run`, K11). K11 refined: a deployment counts only when it uses the
  changed key's target, since the view lists a slot document's pins against every deployment in the slot. The
  `apply` header reads `'qas' <- 'ring-dev' (dry run, nothing written, 1 of 5 keys selected)`; part 3 updated.
  Phase 4's timing assertion replaced by a walk count.
- 2026-11-30: **Shipped Phase 2** (`--changed-only`). Settled two output details K6 left open: the count line names
  the keys only up to five, and a run where nothing changes says so instead of "no common pin keys".
- 2026-11-30: **Shipped Phase 3** (`promote status --key`). An empty result under any filter, `--ring` included,
  now says no row matches the filter.
- 2026-11-30: **Shipped Phase 4** (docs, scale test, CHANGELOG, 2.14.0, promotion.md pointers). The scale test uses
  two rings instead of three. Only the Q7 issue is open.
- 2026-11-30: **Code review.** Fixed: K11 named only the target wave's deployments, so `--shared` writing a document
  other workspaces or rings list left those out of `redeploy`; it now names every deployment that takes the changed
  pin from the written document and uses its target (`_moved_deployments()`, test with `billing` and the prd ring).
  A dry run prints `would redeploy:`. "every key already has the preceding ring's value" was wrong when other keys
  were skipped for another reason; it is now `(nothing written)`, with the reasons below it. With nothing written, the
  header names the target document's file again. `ApplyResult.changed()` takes the written entry instead of scanning
  `written`, and `_choose_keys()` returns the source selection too, so patterns are matched against the source once.
  Not changed: two rows of one owner cannot differ in value (one document, one value per key), and two deployments
  cannot share a name (a duplicate is a load error).
