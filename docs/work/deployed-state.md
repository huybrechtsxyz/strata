# Deployed State — Work

- Status: in-progress — Phases 1-4 shipped in 2.15.0; open: `promotion.md`'s close-out (after PR #367)
- Last updated: 2026-12-01

## Overview

Strata knows what each deployment is *pinned* to, but not what it last *ran*. `promote status` shows the pins of
each ring; `promote apply` names the deployments a promotion moved (`redeploy:`). Nothing says whether those
deploys happened. A pipeline that fails for one customer, is cancelled, or deploys only part of a matrix leaves
pins and reality apart, and with 300 customers in four rings no one can check that by hand. The question this doc
answers: **which deployments are not running the pins they are pinned to, and on which keys?**

This is the first of three steps towards knowing what is live: deployed versus pinned (this doc), then drift
against the tools themselves (`terraform plan`, `helm diff`; issues #209, #161), then rollback (#121), which needs
both. It also closes the oldest open item in `promotion.md` (work doc): "the version column is prospective, not
actual".

Part 1 is what exists, part 2 the design, part 3 a worked example, part 4 the plan.

## Part 1 — What exists

### The pins a build applies

`build run` composes the deployment's version documents (`VersionMatrix`, version-composition.md V8) and writes two
records next to the build output:

- `version.yaml` (`write_effective_version()`): the pins the build applied, only on targets the deployment uses, as
  an ordinary `kind: version` document. `--pin` is reflected.
- `resolved.yaml`: `version` (the document names), `pinned_by` (`spec.version` or `--pin`) and `pin_sources`
  (`category/target` -> owning document).

`deploy run` reads the build's `version.yaml` to compare a Helm build's pins with its own (`build_version_mismatch`).
So at the end of every deploy, the exact pins that ran are on disk.

### The audit record of a deploy

`audit_run.finalize_and_distribute_deploy_audit()` writes `_manifest.json` (`DeploymentManifestModel`) for every
deploy and destroy (not for a dry run), into `.strata/audit/...` and to every configured sink; `deploy run`,
`deploy apply` and `deploy destroy` all finish through it. It records who, when, the action, the outcome
(`success`/`partial`/`failed`), the solution commit, the stages, and a bill of materials: `artifacts.repositories`,
`images` and `charts`, re-derived with the deployment's pins applied (`_collect_artifacts_bom()`). It keeps a copy
of `resolved.yaml` when it holds no environment values. It does **not** record the pins as pin keys: an image is
listed by service name and full reference, an asset's `location` as a repository, so mapping the BOM back to
`assets/contoso-api` is not direct.

Nor does it record a restricted run: steps that `--stage` or `--scope` leave out are not in `stages` at all, so a
manifest of a run of one stage looks like a manifest of a deployment with one stage.

### Reading deploys back

- **The git audit sink** ([audit-commands.md](../design/audit-commands.md)): `strata audit status [DEPLOYMENT]`
  syncs a read checkout of the sink's branch (`sync_read_checkout()`), parses every `_manifest.json` under its
  `path` (`_iter_manifests()`) and keeps the latest per deployment (`list_latest_per_deployment()`). `audit changes`
  lists a range. Exactly one enabled `git` sink must be configured, else exit 2 before any I/O. The read uses the
  sink remote's `integration` through a named deployment, else ambient git credentials.
- **The workspace's `output_store`** ([deployment-documentation.md](../design/deployment-documentation.md)): after
  a successful deploy, `_record_last_deploy()` puts a small summary under `strata/deployment-audit/<deployment>`
  for `strata deploy report`. Not used here (see Rejected).

**The real consumer** (2026-12-01) configures a git audit sink, a dedicated audit repository that its pipelines
push to, and no output store. The repository was created on 2026-12-01 and holds no record yet.

### What is missing

- No record of the pins a deploy ran, keyed the way pins are (`category/target`), and no record of a restricted run.
- No comparison of the latest record with the pins the deployment has now.
- `promote status`'s version column is the pin, with no way to tell how many of the ring's deployments run it.

## Part 2 — The design

### D1 — "Deployed" means the pins of the last complete, successful deploy

Per deployment, the deployed state is the set of pins its last successful deploy applied by running every step:
`category/target` -> value. Not what the tools report (that is drift, a later step), and not targets without a pin:
a module whose declared image changed with no pin involved is not seen. Pins are what promotion moves, so pins are
what this compares.

These records do not change the deployed state; they are shown next to it (D6):

- a **partial or failed** deploy: some stages may have applied the new pins, so neither the old nor the new set is
  known to be running;
- a **restricted** deploy (`--stage`/`--scope`), even when it succeeds: only some steps ran.

A dry run writes no manifest at all.

### D2 — The manifest records its pins

`finalize_and_distribute_deploy_audit()` reads the build's `version.yaml` and `resolved.yaml` (`version`,
`pinned_by`, `pin_sources`) and adds to the manifest:

- `pins: {"assets/contoso-api": {"value": "v1.5.0", "document": "ring-qas"}, ...}`; left out when the build had no
  version;
- `versions` (the document names) and `pinned_by` (`spec.version` or `--pin`): D4 compares against these, not
  against whatever the deployment lists now;
- `restricted: {stages: [...], scopes: [...]}` when `--stage` or `--scope` narrowed the run; left out otherwise.

Read from the build output rather than re-derived from the solution: the deploy may run from a later commit than
the build, and the record must say what the build applied.

**Size is no concern in git.** A typical customer deployment holds about 23 pins (about 2.7 KB as values; measured
with generated pin sets, see Measurements), and a manifest is a file, with no per-value limit. Only the deployment's own
pins are recorded, so 300 customers in a ring document do not make any manifest larger.

### D3 — Read from the git audit sink

`deploy status` reads what `audit status` reads, with the same entry points: `resolve_readable_sink()` (zero sinks
or more than one: exit 2, before any I/O) and `sync_read_checkout()`. Then, per deployment, it keeps:

- the latest manifest that is `action: deploy`, `status: success` and not `restricted`: the deployed state (D1);
- the latest manifest of any kind, when it is newer: the last attempt (D6);
- the latest `action: destroy` with `status: success`, when it is newer than the deployed state: `destroyed` (D5).

The read checkout is the sink's branch on the server (audit-commands.md, "A sink on a path remote"): a record a
pipeline wrote but has not pushed yet is not seen. A missing sink branch is no records, with the existing
`audit_read_branch_missing` note, so every deployment is `never`.

**Credentials** as `audit status`: the sink remote's `integration` through a named `DEPLOYMENT`; without one,
ambient git credentials (a pipeline's own). A failed fetch is `AuditReadError` (exit 1) and says how to use the
integration.

**The layout is the index.** `audit status` parses every manifest, and history only grows: 300 deployments deployed
weekly is about 15,000 manifests a year. `deploy status` does not need to. Every record is written to
(`resolve_audit_relative_path()`):

```text
<sink path>/<segments... or workspace>/<deployment>/<yyyymmdd-hhmmss>/_manifest.json
```

The prefix depends on the solution's `layers` and is never rebuilt (audit-commands.md, "Enumeration"), but both
branches of `_resolve_base_path()` end in `<deployment>/<timestamp>`, and the timestamp (UTC, from `started_at`)
sorts as text in time order. So:

1. Walk the tree under the sink's `path` listing folders only: every folder holding a `_manifest.json` is a record;
   its name is the timestamp and its parent's name the deployment. No JSON is read.
2. Per deployment the comparison concerns (after the command's filters), sort its records newest first and parse
   them in that order until the first complete, successful deploy (D1). Everything newer is the last attempt (D6)
   or a destroy (D5). Usually one parse per deployment, two after a failed run.
3. Trust the folder name only as a hint: a folder holding a manifest whose name is not a timestamp, or a parsed
   manifest whose `deployment` differs from its folder's, means the layout cannot be used. The read then parses
   every manifest, as `audit status` does, with one info finding (`deploy_status_full_read`), and if that happens
   part-way, every row is decided again from the full read: a row decided earlier trusted a layout that does not
   hold. A record written in a layout this does not expect is therefore still found, at the old cost.

Nothing new is written to the sink, so nothing has to be kept consistent with the manifests, and it works on records
written before this feature.

**A shallow read checkout.** The larger cost is the clone: `ensure_synced_checkout()` runs a full `git clone` and
`git fetch origin` (`git_checkout.py`), and in CI the read checkout under `.strata/audit-read/` is gone after every
run, so each `deploy status` in a pipeline fetches the sink's whole history. The read needs only the tip of the
sink's branch: the read checkout clones and fetches that branch alone, at depth 1. The push side keeps its full
checkout (it commits and rebases). This also speeds up `audit status`; `audit changes` reads only the tip tree as
well, so it is not affected.

Phase 4's scale test measured both (Measurements): with the index, 300 deployments and 15,000 records take about
two seconds, of which the folder walk is one; the full read takes minutes. Q2's pointer file is not needed.

### D4 — `strata deploy status`

```text
strata deploy status [DEPLOYMENT] [--workspace W] [--ring R] [--key PATTERN]... [--check]
```

One row per deployable deployment (filters as `deploy list`), comparing the recorded pins with **the pins its next
deploy would run**, limited to the targets the deployment uses (`pinnable_targets()`, the set `version.yaml` holds):

- `pinned_by: --pin`: the recorded `versions`, composed as they are now. The pipeline passes the same `--pin`
  again, and the deployment may not list those documents at all: comparing with its `spec.version` would show every
  pin as changed or removed, and the pipeline docs tell users to deploy with `--pin`.
- `pinned_by: spec.version`, or no version at all: what the deployment lists now. Its next deploy uses that list,
  so a document added to or dropped from it since is a difference too.

| State       | When                                                         |
| ----------- | ------------------------------------------------------------ |
| `current`   | every pin equals the recorded value                          |
| `behind`    | a pin differs, is new since the deploy, or was removed since |
| `never`     | no complete, successful deploy in the sink                   |
| `destroyed` | a successful destroy is newer than the last deploy (D5)      |
| `unknown`   | no pins to compare, with the reason shown                    |

`unknown` has three reasons:

- the deploy was recorded by a strata older than 2.15.0 (its manifest's `version`), which recorded no pins. A 2.15
  manifest without `pins` and without `versions` is a deploy without a version: nothing was pinned, and it is
  compared as `{}`;
- the manifest has `versions` but no `pins`: the build's `version.yaml` was missing or unreadable;
- a document a `--pin` deploy was given no longer exists.

For `behind`, the differing keys print as `~ key deployed -> pinned`, `+ key pinned` (new pin) or
`- key deployed` (pin removed: the target falls back to its declared value). A `+` key may already run that value
(the target's own declared one); it is still `behind`, since what ran is not recorded as a pin.

`--key` narrows the comparison to matching keys, with `select_keys()` (selective-promotion.md K10), and narrows the
**rows** to deployments that use a matching target. A deployment the key does not concern is neither a trivial
`current` nor a `never` that fails the gate.

Always exit 0 without `--check`; with it, exit 3 when any row (after `--key`) is `behind` or `never`, for a pipeline
gate.

JSON: `deployments: [{deployment, workspace, ring, state, reason, deployed_at, deployed_by, execution_id,
differences, last_attempt}]` and `behind: [names]`, the list a pipeline redeploys, as `promote apply` gives
`deployments`.

`deploy status`, not a flag on `deploy list` (which lists definitions and reads nothing remote) or on
`audit status` (which shows the latest record's outcome, whatever it was, not pins). See Q3.

### D5 — A destroy is in the record already

A `deploy destroy` writes a manifest with `action: destroy`. A successful one newer than the last deploy makes the
state `destroyed`; a failed one is a last attempt (D6). Nothing new to record.

### D6 — The last attempt

When the latest manifest is not the deployed state (a failed, partial or restricted run, or a failed destroy),
`deploy status` shows it next to the state:

```text
qas-contoso  behind  2026-11-28T09:12:40Z  svc-pipeline  (last attempt failed at apply_apps, 2026-11-30T14:02:11Z)
qas-contoso  behind  2026-11-28T09:12:40Z  svc-pipeline  (last run restricted to --stage apply_apps, 2026-11-30T14:02:11Z)
```

A later complete, successful deploy is newer, so a failure that was fixed never shows. Without it, "behind" could
not tell "not deployed yet" from "the deploy failed". The failed step comes from `failed_step()`, as in
`audit status`.

### D7 — `promote status` shows how many deployments run each pin

A `deployed` column on each row: of the deployments in that slot that use the target, how many run the row's
value, `3/3` or `2/3`. Every deployment that does not run it counts in the total and is named, with what it runs
instead (`2/3 (qas-contoso: v1.3.0)`, or `not pinned`) or, when nothing was recorded to compare, its state
(`never`, `unknown`, `destroyed`). "Runs" is per key: a `behind` deployment runs this row's value when its deploy
recorded it. Computed from one `deploy status` read for the whole table. Opt-in with `--deployed`, since it fetches
the sink: without it `promote status` stays offline and as fast as today.

"Uses the target" matters: the promotion view lists every pin of a slot's own document against every deployment of
the slot (V10), so `assets/contoso-api` in `ring-qas` lists all qas deployments though only `qas-contoso` binds it.
That slot list stays out of the JSON for the same reason: it would read as "who runs this".

### Rejected

- **The workspace's `output_store`** as the source. It was the first choice: one `get()` per deployment, no history
  to parse. But the real consumer has no output store, and it has a git sink; the store would also have needed a
  second record per deployment for the last attempt, a destroy marker, a size limit per value (App Configuration
  10,000 bytes, Key Vault 25,000) and an overflow to a blob for large pin sets. All of that comes free with the
  manifests. If a solution with an output store and no sink appears, this can be added as a second source.
- **Mapping the manifest's BOM back to pin keys**: images by service name and reference, assets as repositories,
  artifacts as images. Lossy and indirect when the build already wrote the keys.
- **The local `.strata/audit/` folder**: in CI it disappears with the run (audit-commands.md rejected local reads).
- **Asking the tools** (`terraform show`, `helm get values`): that is drift, and costs a tool run and credentials
  per deployment.
- **Gating promotion on it inside strata**: `promote apply` stays a copy-forward (selective-promotion.md K8). A
  pipeline gates with `deploy status --ring qas --key ... --check` before promoting to prd.

## Part 3 — Worked example

The `shop` workspace from selective-promotion.md: rings dev, qas and prd, one asset pin per customer
(`assets/contoso-api`, `assets/fabrikam-api`, `assets/northwind-api`) and the platform's `remotes/iac`; one
deployment per customer per ring. The solution has one git audit sink.

### Step 1 — Promote Contoso to qas

```text
$ strata promote apply shop qas --key 'assets/contoso-api'
  versions/ring-qas.yaml
    ~  assets/contoso-api  v1.4.0 -> v1.5.0
  redeploy: qas-contoso
```

The pipeline builds and deploys `qas-contoso`. The deploy fails in its `apply_apps` stage; its manifest (`status:
partial`) is pushed to the sink like every other.

### Step 2 — What does qas run?

```text
$ strata deploy status --workspace shop --ring qas
  DEPLOYMENT     STATE    DEPLOYED AT           BY
  qas-contoso    behind   2026-11-28T09:12:40Z  svc-pipeline   (last attempt failed at apply_apps, 2026-11-30T14:02:11Z)
                 ~  assets/contoso-api  v1.4.0 -> v1.5.0
  qas-fabrikam   current  2026-11-28T09:14:02Z  svc-pipeline
  qas-northwind  current  2026-11-28T09:15:31Z  svc-pipeline
```

`qas-contoso` still runs v1.4.0, from its deploy of 2026-11-28. The failed attempt is shown, not counted (D1).

### Step 3 — A pipeline gate

```text
$ strata deploy status --workspace shop --ring qas --key 'assets/contoso-api' --check -o json
  "behind": ["qas-contoso"]          exit 3
```

The prd promotion job runs this first and stops: Contoso is not running v1.5.0 in qas yet. After the fix and a
successful deploy, the same command exits 0, and `promote apply shop prd --key 'assets/contoso-api'` follows.

### Step 4 — The ring at a glance

```text
$ strata promote status shop --ring qas --deployed
  ring  order  target                version  status   owner     deployed
  qas   2      assets/contoso-api    v1.5.0   current  ring-qas  0/1
  qas   2      assets/fabrikam-api   v1.5.0   held     ring-qas  1/1
  qas   2      assets/northwind-api  v1.3.0   current  ring-qas  1/1
  qas   2      remotes/iac           v2.1.0   current  ring-qas  3/3
```

Each customer's key is used by one deployment; `remotes/iac` by all three.

### Step 5 — A pin removed

`ring-qas` drops `remotes/iac` (the remote falls back to its own `reference`). Every qas deployment is now
`behind` with `- remotes/iac v2.1.0`, until each is redeployed.

## Part 4 — Implementation plan

Each phase ends with the check script clean.

**Rollout.** Every deployment reads `unknown` until it is deployed once after Phase 1, and existing manifests cannot
backfill it (they hold no pin keys). The plan was to release Phase 1 on its own, well before Phase 2, so records
build up meanwhile. As built, Phases 1-3 were ready the same day and ship together in 2.15.0; what matters is
unchanged: the real consumer's sink is new, so its first records will carry pins if 2.15.0 is released before its
pipelines start pushing.

### Phase 1 — ✅ DONE — Record the pins (D1, D2) (2.15.0)

- [x] `DeploymentManifestModel`: `pins` (`dict[str, ManifestPinModel{value, document}] | None`), `versions`,
  `pinned_by` and `restricted`, filled by `finalize_and_distribute_deploy_audit()` from the build's `version.yaml`
  and `resolved.yaml`, and from the run's `--stage`/`--scope`.
- [x] `docs/design/audit-trail.md`'s manifest table gains the four fields.
- **Tests:**
  - the manifest holds exactly `version.yaml`'s pins, with `versions` and `pinned_by`, for both `spec.version` and
    `--pin`; a build without a version records no `pins`;
  - a `--stage` and a `--scope` run record `restricted`; a full run does not;
  - `deploy apply` and `deploy destroy` write the fields too (a destroy with the pins of the build it read);
  - a manifest written before this phase still parses (`audit status`, `audit changes`).
- **Shipped as:** `ManifestPinModel` and `ManifestRestrictedModel` in `models/audit_manifest_model.py`, and the four
  fields on `DeploymentManifestModel`. `audit_run._built_pins()` reads them from the build: `version.yaml` through
  `VersionModel` (each pin's `version`), its owner from `resolved.yaml`'s `pin_sources`, and `versions`/`pinned_by`
  from `resolved.yaml`. `finalize_and_distribute_deploy_audit()` takes `selected_stages`/`selected_scopes`;
  `deploy run`, `apply` and `destroy` pass `--stage`/`--scope`. `docs/design/audit-trail.md`, CHANGELOG, 2.15.0.
  - `pins` is `None` without a `version.yaml` (no version, or a build from before 2.8) and `{}` when the build had a
    version none of whose pins the deployment uses: D4 can then tell "unknown" from "nothing pinned".
  - An unreadable `version.yaml` keeps the record without `pins`, with a warning (`audit_pins_unreadable`): the
    deploy has already happened, so the record is not refused.
  - A destroy records its build's pins too; D3 decides from `action` what they mean.
  - Tests: ten in `test_audit_run.py` (the pins and their documents for `spec.version` and `--pin`, no version, the
    build's values not the solution's at deploy, the empty set, an unreadable file, three `restricted` cases, a
    destroy, an older manifest); in `test_commands_deploy.py`, `restricted` from `deploy run`, `apply` and `destroy`,
    and none for a full run.

### Phase 2 — ✅ DONE — `strata deploy status` (D3, D4, D5, D6) (2.15.0)

- [x] `controllers/deployed_state.py`: the folder walk and newest-first read of D3, keeping per deployment the
  deployed state, the last attempt and a newer destroy; compose the documents of D4, limited to the targets each
  deployment uses, and compare.
- [x] `ensure_synced_checkout()` gains a shallow mode (one branch, depth 1), used by the read checkout only.
- [x] The command with `--workspace`, `--ring`, `--key`, `--check`, console and JSON.
- **Tests:**
  - each state, and `unknown` with each reason;
  - `~`/`+`/`-` differences; a `--pin` deploy of a document the deployment does not list is `current` when that
    document is unchanged;
  - a partial, a failed and a restricted run after a success: the success is the state, the run the last attempt;
    a later success hides it;
  - a successful destroy after a deploy is `destroyed`; a failed destroy is a last attempt;
  - `--key` narrows both the keys and the rows; `--check` exits 3 on `behind` and `never` only, after `--key`;
  - no sink and two sinks exit 2 before any git command; a missing sink branch makes every row `never`;
  - the walk parses only until the deployed state is found (count the parses); a manifest whose `deployment`
    differs from its folder, and a folder that is not a timestamp, fall back to a full read of that deployment;
  - the read checkout is shallow (one branch, depth 1) and still syncs to a newer tip; the push checkout is not.
- **Shipped as:** `controllers/deployed_state.py` (`deployed_state()`, `DeployedState`, `DeployedStateRow`,
  `PinDifference`, `LastAttempt`, the `_Records` index) and `commands/deploy_status_command.py`, registered under
  `deploy`. `audit_read.py` gained `readable_sink()` and `read_sink_checkout()` (the old private `_read_checkout()`),
  used by all three readers; `git_checkout.ensure_synced_checkout(shallow=True)` and `_sync_shallow()`.
  `audit-commands.md`, the agent skill's command table (`templates/agent/strata/SKILL.md`, which a drift guard
  requires for every visible command), CHANGELOG. Released with Phase 1 in 2.15.0, not on its own.
  - Settled while building, now in D3 and D4: a `spec.version` deploy is compared with what the deployment lists
    now, not with its recorded documents (its next deploy uses the list); only a `--pin` deploy is compared with its
    recorded documents. A record from before 2.15 is told from a 2.15 deploy without a version by the manifest's
    strata `version`. A layout that cannot be trusted switches the whole read to a full parse, and rows decided
    before the switch are decided again (a test caught the first version deciding them from the bad layout).
  - The shallow checkout is `git init`, `origin`, `git ls-remote` (a missing branch is not an error), then
    `git fetch --depth 1` of the branch only. A real round trip uses a `file://` URL: git ignores `--depth` for a
    plain local path.
  - `--check` turns each `behind` or `never` row into an error finding (`deployment_behind`, `deployment_never`),
    so the run fails with exit 3 and says why, as `version update --check` does.
  - Rows are the deployable deployments `deploy list` gives (`--workspace`, `--ring`); validation is scoped to
    `DEPLOYMENT` when one is named.
  - Tests: 34 in `test_deployed_state.py` (each state and reason, the documents compared for `spec.version`,
    `--pin` and no version, attempts, restricted runs, destroys, filters, `--key` on rows and keys, the errors
    before any read, the parse count, both fallbacks, an unreadable record, and the command's console, JSON and
    `--check`); five in `test_git_checkout.py` (the shallow commands, an existing checkout, a missing branch, an
    `ls-remote` failure, and a real round trip with depth 1); one in `test_audit_read.py` (the read is shallow).

### Phase 3 — ✅ DONE — `promote status --deployed` (D7) (2.15.0)

- [x] The `deployed` column, counting per row the deployments that use the target and run the value, naming those
  that are `unknown` or `never`.
- **Tests:** counts with a deployment behind, one never deployed, one destroyed and one `unknown`; without
  `--deployed` the sink is not fetched.
- **Shipped as:** `count_deployed()` and `DeployedCount` in `controllers/deployed_state.py`; `DeployedStateRow`
  gains `deployed` (the recorded pins) and `used` (the keys the deployment uses), so one `deployed_state()` call
  serves every row. `PromotionStatusRow.deployments`, from the view's pin. `promote status --deployed` in
  `commands/promote_command.py`: the console column, and `deployed` (`running`, `total`, `others`) on each JSON row
  plus `"deployed": true` at the top. The agent skill's `promote status` row, CHANGELOG.
  - The deployments not running the value are named with what they run, not only their state: `v1.3.0` says more
    than `behind`, and the state is in `deploy status`. D7 updated.
  - `deployments` stays out of the JSON rows: the view lists every deployment of the slot for a slot document's
    pin, used or not. An existing test that compares whole JSON rows caught it.
  - Tests: seven in `test_deployed_state.py` (`count_deployed()` with every kind of other, and with none; the
    column on the worked example; destroyed and unknown named; the JSON; no read and no column without the flag;
    exit 2 without a sink).

### Phase 4 — ✅ DONE except `promotion.md` — Docs, scale, close-out (2.15.0)

- [x] `docs/config/version.md`, the deploy command docs, `audit-commands.md` (a second reader of the sink) and
  `ci-deploy-pipeline.md` (the gate in step 3).
- [x] `test_scale_per_customer.py` (slow): 300 deployments with 50 manifests each in a sink checkout; assert the
  parses stay near one per deployment and the matrix is built once; record the time of the walk, and decide on Q2
  from it.
- [x] CHANGELOG and version (2.15.0, with Phases 1-3).
- [ ] `promotion.md`'s "version column" item closed. Waits for PR #367, which rewrites the same paragraph (it moved
  version-lifecycle.md to the archive): closing it here would conflict. After #367 merges: mark the item done with a
  link to this doc, and add a changelog line.
- **Shipped as:**
  - `docs/config/version.md`: a "What runs where" bullet after "One customer at a time": the recorded pins,
    `deploy status` and `promote status --deployed`.
  - `docs/how-to/ci-deploy-pipeline.md`: "check that the last ring runs what it is pinned to" before promoting,
    with `deploy status --check`, next to "deploy only what moved"; exit code 3 names it.
  - `docs/design/deploy-command.md`: v1's `deploy status` was a *live* infrastructure view, surveyed there as a gap.
    The table now says the name is taken for deployed versus pinned, and that the live view belongs with drift. That
    reopens Q3.
  - `audit-commands.md` was updated in Phases 2 and 3 (the shallow read, the third reader).
  - `test_deploy_status_over_a_long_history_parses_about_one_record_per_deployment` (slow): 300 deployments, 50
    records each, 300 parsed, every deployment walked once, all `current`; the time is printed, not asserted.
  - Q2 decided from the measurements: no pointer file. Measurements has the table.

## Related Decisions

- [version-composition.md](../design/version-composition.md) — V8 (`version.yaml`, `pin_sources`), the matrix.
- [selective-promotion.md](../design/selective-promotion.md) — K8 (no gating), K10 (`select_keys()`), K11 (the
  redeploy list this checks).
- [audit-trail.md](../design/audit-trail.md) and [audit-commands.md](../design/audit-commands.md) — the manifest and
  reading it from the git sink.
- [promotion.md](promotion.md) — the "version column is prospective" item this closes.

## Remaining Work / Open Questions

- **Q1 — Where does the real consumer keep its records?** Answered 2026-12-01: a git audit sink, no output store.
  D3 reads the sink; the output-store design moved to Rejected.
- **Q2 — A pointer file per deployment, if the walk is too slow?** **Decided 2026-12-01: not built.** Measured
  (see Measurements): listing 15,000 record folders takes about 0.9 s and opens no file, so the walk grows by
  roughly a second per 15,000 records, a few seconds after five years of weekly deploys at 300 deployments. The
  cost that matters is opening a freshly written file (about 19 ms each on the build machine), and the layout index
  already avoids it. Revisit only if a real sink's walk passes ten seconds. The design stays on record: the push
  would also write `_latest/<deployment>.json` (the paths of the deployed state, the last attempt and the last
  destroy) in the same commit; one file per deployment, so parallel deploys of different deployments never
  conflict, but two deploys of the same one would, and it adds a write-side duty and a file that can disagree with
  the manifests. Rejected outright: **one shared index file**, which every pipeline would rewrite (the push's rebase
  works today only because each deploy writes its own folder), and **an external registry** (a table or database),
  one more system to secure and keep in step.
- **Q3 — The command's name. Decided (2026-12-01): `deploy status`.** It compares what is with what should be, as
  `promote status` and `git status` do, and a `--check` gate fits a status. The alternatives lost: `deploy state`
  reads as `terraform state`, the one thing the command never touches; `deploy list --deployed` puts a remote read
  and a gating exit code on a command that lists definitions; `deploy behind` or `deploy current` names one outcome,
  not the view. The cost is the neighbour `audit status`, which shows the latest record's outcome; each command's
  help names the other. v1's `deploy status` showed *live* infrastructure (resource and output counts, last apply,
  backend reachability). That view does not need the name back: it returns with drift detection, under
  `deploy drift` (v1's name for it too), and `deploy verify` already checks what is deployed now. `deploy status`
  does not grow a live mode.
- **Q4 — Targets without a pin.** A deployment whose module's declared image changed, with no pin, is not seen by
  D1. Comparing the solution commit (`commit_sha` in the manifest) would flag every deployment on every commit.
  Leave it to drift detection, the next step.
- **`audit status` and `audit changes` parse every manifest** (found in Phase 4). On 15,000 records that took
  minutes on the build machine, where `deploy status` takes two seconds. `audit status` wants the newest record per
  deployment, exactly what the layout index gives; `audit changes` with `--since` could skip timestamp folders
  outside the range by name. Outside this doc's scope: a follow-up for audit-commands.md.

## Measurements

- **The size of a pin set**, measured on 2026-12-01 for the output-store design (now rejected), with generated pin
  sets on the heavy side (every image a whole reference with a 64-character digest, a third `held` with a two-line
  `reason`): a typical customer deployment is 23 pins, 4.3 KB as `version.yaml` and 2.7 KB as values only; about
  140 bytes per image pin; about 74 pins fit App Configuration's 10,000 bytes and 179 Key Vault's 25,000. haven's
  real prd `version.yaml` is 2.3 KB. Reasons are not stored, and a deployment's pins do not grow with the number of
  customers. Kept because the store may return as a second source.
- **The cost of reading a long history**, measured on 2026-12-01 (`test_scale_per_customer.py` and a scratch run
  with its generator): 300 qas deployments with 50 records each, 15,000 manifests, the example solution with 600
  deployments in two rings. Best of three, on the Windows build machine:

  | Step                                                     | Time   |
  | -------------------------------------------------------- | ------ |
  | Listing the 15,000 record folders (`os.walk`)            | 0.87 s |
  | The layout index (`_Records`: list and group)            | 1.05 s |
  | `deploy status --ring qas`, indexed: 300 parsed          | 2.12 s |
  | The same with the full-read fallback: 15,000 parsed      | 286 s  |

  Opening a freshly written file costs about 19 ms there, so a full read of the history takes minutes while the
  index takes two seconds. Inside the test, where the newest records were written moments before, the indexed run
  takes about 7 s. `audit status` and `audit changes` still parse every manifest (`_iter_manifests()`), so on a sink
  of this size they take minutes; they could reuse the index (see Remaining Work).

## Changelog

- 2026-12-01: Created. Found that the read-back mostly exists (`audit status` over the git sink, the last-deploy
  summary in the `output_store` behind `deploy report`) and that neither records pins as pin keys; the gap is
  recording them (D2) and comparing (D4).
- 2026-12-01: D3 and Q1 say how a missing store is reported.
- 2026-12-01: **Review.** Compare against the documents the deploy used (`versions`, `pinned_by`), so a `--pin`
  deploy is not `behind` on every pin. A `--stage`/`--scope` run does not count as deployed. A failed attempt shows
  only while newer than the last success. `--key` narrows the rows too. Phase 1 ships in its own release first.
- 2026-12-01: Measured the size of pin sets against App Configuration and Key Vault; designed an overflow to a blob
  through a named Integration.
- 2026-12-01: **Q1 answered: the real consumer uses a git audit sink and no output store.** D3 now reads the sink
  with `audit status`'s functions. That removes the output-store summary, the attempt key, the destroy marker, the
  size limits, the blob overflow (old Phase 5) and Q5: the manifests already hold every deploy, attempt and
  destroy, and a file has no size limit. Added `restricted` to the manifest (a narrowed run is not visible in
  `stages`), the cost of parsing a growing history (D3, Q2), and the size measurements under Measurements.
- 2026-12-01: **The layout is the index** (D3). Records sit at `<prefix>/<deployment>/<timestamp>/`, so the read
  lists folders, then parses each deployment's records newest first until its deployed state: about one parse per
  deployment instead of every manifest, nothing new written. The read checkout becomes shallow (one branch, depth 1):
  today it is a full clone, repeated in every CI run. Q2 is now the per-deployment pointer file, only if the walk is
  still too slow; a shared index file and an external registry rejected.
- 2026-12-01: **Shipped Phase 1** (2.15.0): the manifest records `pins`, `versions`, `pinned_by` and `restricted`.
  Settled one detail: `pins` is `{}`, not left out, when the build had a version the deployment uses no pin of.
- 2026-12-01: **Shipped Phase 2** (2.15.0): `strata deploy status` and the shallow read checkout. D4 refined: only a
  `--pin` deploy is compared with its recorded documents; any other with what the deployment lists now. `unknown`
  now has three reasons (an old record, told apart by the manifest's strata version; a missing `version.yaml`; a
  `--pin` document gone). D3's fallback is a full read for the whole run, re-deciding rows decided before it.
- 2026-12-01: **Shipped Phase 3** (2.15.0): `promote status --deployed`. D7 refined: a deployment not running the
  value is named with what it runs (`qas-contoso: v1.3.0`), its state only when nothing was recorded. Phases 1-3
  ship together in 2.15.0, not as two releases; the 2.16.0 references were folded back.
- 2026-12-01: **Shipped Phase 4** (2.15.0), except closing `promotion.md`'s item, which waits for PR #367. User docs
  in version.md ("What runs where") and ci-deploy-pipeline.md (the gate). The scale test measured the index: two
  seconds for 300 deployments and 15,000 records, minutes for the full read, so **Q2 is decided: no pointer file**.
  Found that v1's `deploy status` meant a live view (Q3 reopened) and that `audit status`/`changes` do the full
  read (a follow-up). A guard test caught `2.15.0` written as a threshold while it is the current version; it is
  `Version("2.15")`.
- 2026-12-01: **Q3 decided: the name stays `deploy status`.** v1's live view returns with drift detection as
  `deploy drift`; `deploy status` gets no live mode.
