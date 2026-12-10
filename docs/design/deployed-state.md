# Deployed State — Design

- Status: current
- Last updated: 2026-12-01

## Overview

Strata knows what each deployment is *pinned* to, and since 2.15.0 also what it last *ran*. `promote status` shows
the pins of each ring and `promote apply` names the deployments a promotion moved (`redeploy:`), but nothing said
whether those deploys happened. A pipeline that fails for one customer, is cancelled, or deploys only part of a
matrix leaves pins and reality apart, and with 300 customers in four rings no one can check that by hand. This
design answers: **which deployments are not running the pins they are pinned to, and on which keys?**

It adds three things, shipped in 2.15.0:

- the audit manifest of every deploy records the pins it ran, keyed as pins are (D2);
- `strata deploy status` compares each deployment's last complete, successful deploy with its pins now, read from
  the git audit sink (D3–D6), with `--check` as a pipeline gate;
- `promote status --deployed` counts per pin how many deployments run it (D7).

It is the first of three steps towards knowing what is live: deployed versus pinned (this design), then drift
against the tools themselves (`terraform plan`, `helm diff`; issues #209, #161), then rollback (#121), which needs
both.

## Current Design

### What it builds on

- **The pins a build applies.** `build run` composes the deployment's version documents (`VersionMatrix`,
  [version-composition.md](version-composition.md) V8) and writes `version.yaml` (the pins the build applied, only
  on targets the deployment uses, `--pin` reflected) and `resolved.yaml` (`version`, the document names;
  `pinned_by`, `spec.version` or `--pin`; `pin_sources`, `category/target` -> owning document) next to the build
  output.
- **The audit record of a deploy.** `audit_run.finalize_and_distribute_deploy_audit()` writes `_manifest.json`
  (`DeploymentManifestModel`) for every deploy and destroy (not a dry run), locally and to every configured sink;
  `deploy run`, `deploy apply` and `deploy destroy` all finish through it ([audit-trail.md](audit-trail.md)). Before
  2.15.0 it listed what ran only as a bill of materials (images by service name and reference, assets as
  repositories), which does not map back to pin keys, and steps left out by `--stage`/`--scope` were simply absent,
  so a run of one stage looked like a deployment with one stage.
- **Reading the git audit sink** ([audit-commands.md](audit-commands.md)): `resolve_readable_sink()` (exactly one
  enabled `git` sink, else exit 2 before any I/O) and a read checkout of the sink's branch, with the sink remote's
  `integration` through a named deployment, else ambient git credentials.

### D1 — "Deployed" means the pins of the last complete, successful deploy

Per deployment, the deployed state is the set of pins its last successful deploy applied by running every step:
`category/target` -> value. Not what the tools report (that is drift), and not targets without a pin: a module whose
declared image changed with no pin involved is not seen. Pins are what promotion moves, so pins are what this
compares.

These records do not change the deployed state; they are shown next to it (D6):

- a **partial or failed** deploy: some stages may have applied the new pins, so neither the old nor the new set is
  known to be running;
- a **restricted** deploy (`--stage`/`--scope`), even when it succeeds: only some steps ran.

A dry run writes no manifest at all.

### D2 — The manifest records its pins

`finalize_and_distribute_deploy_audit()` reads the build's `version.yaml` (through `VersionModel`) and
`resolved.yaml`, and adds to the manifest:

| Field        | Value                                                                                                       |
| ------------ | ----------------------------------------------------------------------------------------------------------- |
| `pins`       | `{"assets/contoso-api": {"value": "v1.5.0", "document": "ring-qas"}, ...}`: the pins the build applied        |
| `versions`   | the version documents the build composed                                                                    |
| `pinned_by`  | `spec.version` or `--pin`                                                                                   |
| `restricted` | `{stages: [...], scopes: [...]}` when `--stage` or `--scope` narrowed the run; left out otherwise           |
| `version_file` | `{path, sha256}`: the build's `version.yaml`, kept beside the manifest ([audit-trail.md](audit-trail.md)) |

`pins` is left out when the build has no `version.yaml` (no version, or a build from before 2.8), and is `{}` when the
build had a version none of whose pins the deployment uses, so D4 can tell "unknown" from "nothing pinned". An
unreadable `version.yaml` keeps the record without `pins`, with the warning `audit_pins_unreadable`: the deploy has
already happened, so the record is not refused. A destroy records the pins of the build it read; D3 decides from
`action` what they mean.

The pins are read from the build output, not re-derived from the solution: the deploy may run from a later commit
than the build, and the record must say what the build applied.

**Size is no concern in git.** A typical customer deployment holds about 23 pins, 2.7 KB as values (see Cost), and a
manifest is a file with no per-value limit. Only the deployment's own pins are recorded, so 300 customers in one ring
document do not make any manifest larger.

### D3 — Read from the git audit sink, with the layout as the index

`deploy status` resolves the sink as `audit status` does (`readable_sink()`, `read_sink_checkout()` in
`audit_read.py`). Per deployment, among its deploy and destroy records (a record of any other action says nothing
about what runs), it keeps:

- the latest manifest that is `action: deploy`, `status: success` and not `restricted`: the deployed state (D1);
- the latest manifest of any kind, when it is newer: the last attempt (D6);
- the latest successful `action: destroy`, when it is newer than the deployed state: `destroyed` (D5).

The read checkout is the sink's branch on the server: a record a pipeline wrote but has not pushed yet is not seen. A
missing sink branch is no records (the `audit_read_branch_missing` note), so every deployment is `never`. A failed
fetch is `AuditReadError` (exit 1) and says how to use the integration.

**The layout is the index.** History only grows: 300 deployments deployed weekly is about 15,000 manifests a year,
and parsing all of them takes minutes (see Cost). Every record is written to (`resolve_audit_relative_path()`):

```text
<sink path>/<segments... or workspace>/<deployment>/<yyyymmdd-hhmmss>/_manifest.json
```

The prefix depends on the solution's `layers` and is never rebuilt (audit-commands.md, "Enumeration"), but both
branches of `_resolve_base_path()` end in `<deployment>/<timestamp>`, and the timestamp (UTC, from `started_at`)
sorts as text in time order. So:

1. Walk the tree under the sink's `path` listing folders only: every folder holding a `_manifest.json` is a record;
   its name is the timestamp and its parent's name the deployment. No JSON is read.
2. Per deployment the command concerns, sort its records newest first and parse them in that order until the first
   complete, successful deploy (D1). Everything newer is the last attempt (D6) or a destroy (D5). Usually one parse
   per deployment, two after a failed run.
3. Trust a folder name only as a hint. A folder holding a manifest whose name is not a timestamp, or a manifest
   whose `deployment` differs from its folder's, means the layout cannot be used. The read then parses every
   manifest, as `audit status` does, with the info finding `deploy_status_full_read`. If that happens part-way,
   every row is decided again from the full read: a row decided earlier trusted a layout that does not hold.

Nothing new is written to the sink, so nothing has to be kept consistent with the manifests, and the read works on
records written before 2.15.0.

**A shallow read checkout.** In CI the read checkout under `.strata/audit-read/` is gone after every run, so a full
clone fetched the sink's whole history each time. The read needs only the tip of the sink's branch:
`ensure_synced_checkout(shallow=True)` runs `git init`, sets `origin`, asks `git ls-remote` for the branch (a missing
branch is not an error), then `git fetch --depth 1` of that branch only and `git reset --hard` to it. The push side
keeps its full checkout (it commits and rebases). `audit status` and `audit changes` share the shallow read.

### D4 — `strata deploy status`

```text
strata deploy status [DEPLOYMENT] [--workspace W] [--ring R] [--key PATTERN]... [--check]
```

One row per deployable deployment (the filters of `deploy list`), comparing the recorded pins with **the pins its
next deploy would run**, limited to the targets the deployment uses (`pinnable_targets()`, the set `version.yaml`
holds):

- `pinned_by: --pin`: the recorded `versions`, composed as they are now. The pipeline passes the same `--pin` again,
  and the deployment may not list those documents at all: comparing with its `spec.version` would show every pin as
  changed or removed.
- `pinned_by: spec.version`, or no version at all: what the deployment lists now. Its next deploy uses that list, so
  a document added to or dropped from it since is a difference too.

| State       | When                                                         |
| ----------- | ------------------------------------------------------------ |
| `current`   | every pin equals the recorded value                          |
| `behind`    | a pin differs, is new since the deploy, or was removed since |
| `never`     | no complete, successful deploy in the sink                   |
| `destroyed` | a successful destroy is newer than the last deploy (D5)      |
| `unknown`   | no pins to compare, with the reason shown                    |

`unknown` has four reasons:

- the deploy was recorded by a strata older than 2.15, told apart by the manifest's `version`; such a manifest holds
  no pins. A 2.15 manifest with neither `pins` nor `versions` is a deploy without a version and is compared as `{}`;
- the manifest has `versions` but no `pins`: the build's `version.yaml` was missing or unreadable;
- a document a `--pin` deploy was given no longer exists;
- a document the deployment lists does not exist. `deploy status` refuses an invalid solution first, but
  `promote status --deployed` does not, and composition skips a missing document: without this reason every pin it
  held would show as removed.

For `behind`, the differing keys print as `~ key deployed -> pinned`, `+ key pinned` (new pin) or `- key deployed`
(pin removed: the target falls back to its declared value). A `+` key may already run that value (the target's own
declared one); it is still `behind`, since what ran was not recorded as a pin.

`--key` narrows the comparison to matching keys, with `select_keys()` ([selective-promotion.md](selective-promotion.md)
K10), and narrows the **rows** to deployments that use a matching target: a deployment the key does not concern is
neither a trivial `current` nor a `never` that fails the gate.

Without `--check` the command exits 0. With it, each `behind` or `never` row (after `--key`) becomes an error
finding, `deployment_behind` or `deployment_never`, and the run exits 3, as `version update --check` does. A
`--check` that selects no deployment (a `DEPLOYMENT` that is not deployable, filters or `--key` matching nothing)
also exits 3 (`deploy_status_nothing_checked`): a gate that verified nothing must not pass.

JSON: `deployments: [{deployment, workspace, ring, state, reason, deployed_at, deployed_by, execution_id,
differences, failed_since, last_failure, explanation_cause, last_attempt}]` and `behind: [names]`, the list a
pipeline redeploys, as `promote apply` gives `deployments`. `failed_since` counts the deploys or destroys newer than
the deciding record that did not succeed, and `last_failure` is the newest of them: the last attempt, or an older
record when a `--stage` or `--scope` run succeeded after it. `explanation_cause` is the AI's cause of that failure
when its record kept an explanation (`_explain.json`, see audit-trail.md, "Why a run failed").

**The name.** `deploy status` compares what is with what should be, as `promote status` and `git status` do, and a
`--check` gate fits a status. It is not a flag on `deploy list`, which lists definitions and reads nothing remote,
and not part of `audit status`, which shows the latest record's outcome whatever it was; each command's help names
the other. `deploy state` would read as `terraform state`, the one thing the command never touches. v1 had a
`deploy status` that showed live infrastructure (resource and output counts, last apply serial, backend
reachability); that view returns with drift detection as `deploy drift`, not as a live mode of this command
([deploy-command.md](deploy-command.md)).

### D5 — A destroy is in the record already

A `deploy destroy` writes a manifest with `action: destroy`. A successful one newer than the last deploy makes the
state `destroyed`; a failed one is a last attempt (D6). Nothing new is recorded for it.

### D6 — The last attempt

When the latest manifest is not the deployed state (a failed, partial or restricted run, or a failed destroy),
`deploy status` shows it next to the state:

```text
qas-contoso  behind  2026-11-28T09:12:40Z  svc-pipeline  (last attempt failed at apply_apps, 2026-11-30T14:02:11Z)
qas-contoso  behind  2026-11-28T09:12:40Z  svc-pipeline  (last run restricted to --stage apply_apps, 2026-11-30T14:02:11Z)
qas-contoso  behind  2026-11-28T09:12:40Z  svc-pipeline  (last deploy failed at apply_apps, restricted to --stage apply_apps, 2026-11-30T14:02:11Z)
```

A later complete, successful deploy is newer, so a failure that was fixed never shows. Without it, `behind` could
not tell "not deployed yet" from "the deploy failed". The failed step comes from `failed_step()`, as in
`audit status`.

### D8 — The overview page: `--format markdown`

```text
strata deploy status [filters] --format markdown [--out FILE] [--summary] [--ai INTEGRATION] [--check]
```

The same rows, as a page for a person or a team channel
([deployment_overview.py](../../src/strata/controllers/deployment_overview.py)): a header with the sink, the time
and the count per state; **Needs attention**, each deployment that is `behind` (with its differences), `never`,
`unknown` (with the reason) or has failed since its last deploy (how many times, the last step, the AI's cause when
the failure was explained); then **All deployments**, a table per ring when the version documents have rings. Text
from records is escaped. The filters and `--check` work as without it, so one step can publish the page and gate.

- **strata never commits it.** It prints the page, writes it to `--out`, or with `--summary` shows it on the
  pipeline run (written to `.strata/deploy-status.md` without `--out`). One file rewritten by every pipeline is the
  shared index D3 rejects; a scheduled pipeline commits or posts the page where it wants it.
- **`--ai INTEGRATION`** adds an opening paragraph and a note per deployment that needs someone, written by a
  `review` integration from the same facts, labelled with provider and model. The overview spans workspaces, so the
  run names the integration rather than a workspace's `review` setting; its credential keys resolve for
  `DEPLOYMENT`, else the first deployment on the page. One call; a note about a deployment not on the page is
  dropped; no answer is the warning `deploy_status_ai_unavailable`, and the page is printed without it. Its prompt
  frame is `templates/review/overview_system.md`, `deploy-overview/1`.
- **No links.** A link to a deployment's README resolves only where the page is placed (the sink's root, not a job
  summary); a `--link-base` option is added when someone asks.

`--out`, `--summary` and `--ai` without `--format markdown` are a usage error. A page that cannot be written to
`--out` is an error (`deploy_status_not_written`) and the command fails.

### D7 — `promote status --deployed`

A `deployed` column on each row: of the deployments in that slot that use the target, how many run the row's value,
`3/3` or `2/3`. Every deployment that does not run it counts in the total and is named with what it runs instead
(`2/3 (qas-contoso: v1.3.0)`, or `not pinned`) or, when nothing was recorded to compare, with its state (`never`,
`unknown`, `destroyed`). "Runs" is per key: a `behind` deployment runs this row's value when its deploy recorded it.
One `deployed_state()` read serves the whole table (`count_deployed()`). Opt-in with `--deployed`, since it fetches
the sink: without it `promote status` stays offline.

"Uses the target" matters: the promotion view lists every pin of a slot's own document against every deployment of
the slot (version-composition.md V10), so `assets/contoso-api` in `ring-qas` lists all qas deployments though only
`qas-contoso` binds it. That slot list stays out of the JSON for the same reason: it would read as "who runs this".
JSON rows gain `deployed` (`running`, `total`, `others`), and the top level `"deployed": true`.

### Worked example

The `shop` workspace from [selective-promotion.md](selective-promotion.md): rings dev, qas and prd, one asset pin
per customer (`assets/contoso-api`, `assets/fabrikam-api`, `assets/northwind-api`) and the platform's `remotes/iac`;
one deployment per customer per ring. The solution has one git audit sink.

**Promote Contoso to qas.**

```text
$ strata promote apply shop qas --key 'assets/contoso-api'
  versions/ring-qas.yaml
    ~  assets/contoso-api  v1.4.0 -> v1.5.0
  redeploy: qas-contoso
```

The pipeline builds and deploys `qas-contoso`. The deploy fails in its `apply_apps` stage; its manifest (`status:
partial`) is pushed to the sink like every other.

**What does qas run?**

```text
$ strata deploy status --workspace shop --ring qas
  DEPLOYMENT     STATE    DEPLOYED AT           BY
  qas-contoso    behind   2026-11-28T09:12:40Z  svc-pipeline   (last attempt failed at apply_apps, 2026-11-30T14:02:11Z)
                 ~  assets/contoso-api  v1.4.0 -> v1.5.0
  qas-fabrikam   current  2026-11-28T09:14:02Z  svc-pipeline
  qas-northwind  current  2026-11-28T09:15:31Z  svc-pipeline
```

`qas-contoso` still runs v1.4.0, from its deploy of 2026-11-28. The failed attempt is shown, not counted (D1).

**A pipeline gate.**

```text
$ strata deploy status --workspace shop --ring qas --key 'assets/contoso-api' --check -o json
  "behind": ["qas-contoso"]          exit 3
```

The prd promotion job runs this first and stops: Contoso is not running v1.5.0 in qas yet. After the fix and a
successful deploy, the same command exits 0, and `promote apply shop prd --key 'assets/contoso-api'` follows.

**The ring at a glance.**

```text
$ strata promote status shop --ring qas --deployed
  ring  order  target                version  status   owner     deployed
  qas   2      assets/contoso-api    v1.5.0   current  ring-qas  0/1
  qas   2      assets/fabrikam-api   v1.5.0   held     ring-qas  1/1
  qas   2      assets/northwind-api  v1.3.0   current  ring-qas  1/1
  qas   2      remotes/iac           v2.1.0   current  ring-qas  3/3
```

Each customer's key is used by one deployment; `remotes/iac` by all three.

**A pin removed.** `ring-qas` drops `remotes/iac` (the remote falls back to its own `reference`). Every qas
deployment is now `behind` with `- remotes/iac v2.1.0`, until each is redeployed.

### Cost

Measured on 2026-12-01 on the Windows build machine, with `test_scale_per_customer.py` and a scratch run of its
generator: 300 qas deployments with 50 records each, 15,000 manifests, in the example solution with 600 deployments
in two rings. Best of three:

| Step                                                     | Time   |
| -------------------------------------------------------- | ------ |
| Listing the 15,000 record folders (`os.walk`)            | 0.87 s |
| The layout index (`SinkRecords`: list and group)        | 1.05 s |
| `deploy status --ring qas`, indexed: 300 parsed          | 2.12 s |
| The same with the full-read fallback: 15,000 parsed      | 286 s  |

Opening a freshly written file costs about 19 ms there, so a full read of the history takes minutes while the index
takes two seconds. The walk grows by roughly a second per 15,000 records: a few seconds after five years of weekly
deploys at 300 deployments. The slow test asserts the parse count (300, each deployment walked once), not the time.

**The size of a pin set**, measured with generated pin sets on the heavy side (every image a whole reference with a
64-character digest, a third `held` with a two-line `reason`): a typical customer deployment is 23 pins, 4.3 KB as
`version.yaml` and 2.7 KB as values only, about 140 bytes per image pin. A real prd `version.yaml` is 2.3 KB.

### Where the code is

| Module                                          | What                                                                                       |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `models/audit_manifest_model.py`                | `ManifestPinModel`, `ManifestRestrictedModel`; `pins`, `versions`, `pinned_by`, `restricted` |
| `controllers/audit_run.py`                      | `_built_pins()`; `finalize_and_distribute_deploy_audit(..., selected_stages, selected_scopes)` |
| `controllers/audit_read.py`                     | `readable_sink()`, `read_sink_checkout()`, shared by the three readers                     |
| `controllers/git_checkout.py`                   | `ensure_synced_checkout(shallow=True)`, `_sync_shallow()`                                  |
| `controllers/deployed_state.py`                 | `deployed_state()`, `DeployedStateRow`, `PinDifference`, `LastAttempt`, `count_deployed()`; the layout index is `sink_records.SinkRecords` |
| `commands/deploy_status_command.py`             | `strata deploy status`, console and JSON, `--check`, `--format markdown` (D8)              |
| `controllers/deployment_overview.py`            | `render_overview()`, `narrate_overview()`: the page and its AI paragraph (D8)              |
| `commands/promote_command.py`                   | `promote status --deployed`                                                                |
| `tests/.../test_deployed_state.py`              | each state and reason, attempts, destroys, `--key`, the parse count, both fallbacks, D7    |
| `tests/.../test_scale_per_customer.py`          | 300 deployments x 50 records, parse count                                                   |

### Out of scope

- **The workspace's `output_store` as the source.** It was the first choice: one `get()` per deployment, no history
  to parse. But the consumer this was built for has a git audit sink and no output store, and the store would also
  have needed a second record for the last attempt, a destroy marker, a size limit per value (App Configuration
  10,000 bytes, about 74 pins; Key Vault 25,000, about 179) and an overflow to a blob for large pin sets. The
  manifests give all of that for free. If a solution with an output store and no sink appears, it can be added as a
  second source.
- **Mapping the manifest's bill of materials back to pin keys**: lossy and indirect when the build already wrote the
  keys.
- **The local `.strata/audit/` folder**: in CI it disappears with the run (audit-commands.md rejected local reads).
- **A pointer file per deployment** (`_latest/<deployment>.json`, written by the push in the same commit). Decided
  against from the measurements: the walk opens no file, and the index already avoids the cost that matters.
  Revisit only if a real sink's walk passes ten seconds. It would add a write-side duty and a file that can disagree
  with the manifests, and two deploys of the same deployment would conflict on it. **One shared index file**, which
  every pipeline would rewrite, and **an external registry** (a table or database) were rejected outright.
- **Asking the tools** (`terraform show`, `helm get values`): that is drift, and costs a tool run and credentials per
  deployment.
- **Targets without a pin.** A deployment whose module's declared image changed, with no pin, is not seen.
  Comparing the solution commit (`commit_sha` in the manifest) would flag every deployment on every commit. Left to
  drift detection.
- **Gating promotion inside strata**: `promote apply` stays a copy-forward (selective-promotion.md K8). A pipeline
  gates with `deploy status --ring qas --key ... --check` before promoting to prd
  ([ci-deploy-pipeline.md](../how-to/ci-deploy-pipeline.md)).

### Remaining work

- **`audit status` and `audit changes` still parse every manifest** (`_iter_manifests()`): minutes on a sink of
  15,000 records, where `deploy status` takes two seconds. `audit status` wants the newest record per deployment,
  exactly what the layout index gives; `audit changes --since` could skip timestamp folders outside the range by
  name. A follow-up for [audit-commands.md](audit-commands.md).
- **Drift** (#209, #161), then **rollback** (#121).

## Related Decisions

- [version-composition.md](version-composition.md) — V8 (`version.yaml`, `pin_sources`), V10 (the slot's
  deployments), the matrix.
- [selective-promotion.md](selective-promotion.md) — K8 (no gating), K10 (`select_keys()`), K11 (the redeploy list
  this checks).
- [audit-trail.md](audit-trail.md) and [audit-commands.md](audit-commands.md) — the manifest and reading it from the
  git sink.
- [deploy-command.md](deploy-command.md) — v1's subcommands, `deploy drift`.
- [version.md](../config/version.md), "What runs where" — the user-facing summary.

## History

- **Why.** Raised on 2026-12-01 as the biggest gap after selective promotion (2.14.0): `promote status`'s version
  column says what a ring is pinned to, not what runs there, the oldest open item of the promotion work doc
  (now [promotion.md](promotion.md)). Worked out in `deployed-state.md` (work doc, removed on promotion to this design).
- **The output store first, then the sink.** The first design read a per-deployment summary from the workspace's
  `output_store`, with pin sets measured against App Configuration and Key Vault and a blob overflow designed for
  large ones. Asked where the real consumer keeps its records: a git audit sink, created that day, and no output
  store. The design moved to the sink, and the attempt key, destroy marker, size limits and overflow fell away,
  since the manifests already hold every deploy, attempt and destroy. `restricted` was added then: a narrowed run
  was not visible in `stages`.
- **A review** before building: compare a `--pin` deploy against the documents it used, so it is not `behind` on
  every pin; a `--stage`/`--scope` run does not count as deployed; a failed attempt shows only while newer than the
  last success; `--key` narrows the rows too.
- **How to find the latest deploys** without parsing everything: the folder layout was chosen as the index over a
  pointer file, a shared index file and an external registry, and the read checkout became shallow (it had been a
  full clone, repeated in every CI run).
- **Settled while building.** Only a `--pin` deploy is compared with its recorded documents; a `spec.version` deploy
  with what the deployment lists now, since its next deploy uses that list. A record from before 2.15 is told from a
  2.15 deploy without a version by the manifest's strata version. A test caught the first version of the fallback
  deciding rows from a layout it had just found untrustworthy; the whole read now switches, and decided rows are
  decided again. `git fetch --depth` is ignored for a plain local path, so the round-trip test uses a `file://`
  URL. In D7, deployments not running a value are named with what they run (`v1.3.0` says more than `behind`), and
  the slot's deployment list stays out of the JSON (an existing test comparing whole rows caught it).
- **A code review** (2026-12-02) found: a record of another action (`build`, which the model allows) could decide
  the state; a deployment listing a missing document showed every pin as removed under `promote status --deployed`;
  a failed restricted run showed only its restriction; `--check` passed when it selected nothing; after a fallback
  to the full read, records read through the index were parsed again and an unreadable one warned twice; the full
  read repeated `audit status`'s parse policy instead of sharing it (now `read_manifest()`); `_pinned_now()` repeated
  `deployment_version()`; `promote status --deployed` read every deployment when `--key` narrowed the rows, and the
  sink when no row remained; `git remote`'s failure was hidden. All fixed. Not changed: the extra `ls-remote` round
  trip (dropping it means parsing git's localized error text to tell a missing branch from a failure), and
  `extra="forbid"` making strata 2.14 reject 2.15 manifests, which every release that added a manifest field has
  done; a policy for all records, not this design's.
- **The threshold is `Version("2.15")`**, not the full release number: a guard test forbids the current version
  string in the source, and 2.15.0 was the current version.
- **Phases shipped together.** The plan released the manifest fields first, so records would build up before the
  reader existed; all phases were ready the same day and ship in 2.15.0. What matters is unchanged: deployments read
  `unknown` until deployed once with 2.15, so the release should precede the consumer's first pushes to its sink.
- **The name** stayed `deploy status` (D4) after finding that v1 used it for a live view.
- **The promotion work doc's "version column is prospective" item** was closed on 2026-12-02, after this design was
  promoted: the column keeps showing the pin, and `--deployed` shows what runs next to it.
