# Promotion — Design

- Status: current
- Last updated: 2026-12-04

## Overview

Promotion answers "where is version X right now, in every ring?" and moves a ring's pins forward to the ones the ring
before it runs. There is no promotion document. A `Version` document is tagged with the ring it represents
(`spec.promotion`: `ring`, `order`, optional `wave`), and strata computes a workspace's rollout from those tags and
the deployments that list the documents. Three commands read it: `promote status` shows it, `promote apply` copies a
ring's values forward, and `promote view` exports it.

Promotion is visibility and a mechanical copy-forward, not enforcement. Nothing stops a ring or a wave from being
promoted or deployed before the one before it has finished (see "Out of scope").

The user guide is [`version`](../config/version.md). This doc covers the tags, the checks, the view and the three
commands. How a deployment's documents compose, which deployments make up a slot, and which pins `apply` writes or
skips are in [version-composition.md](version-composition.md) (V9–V12). Promoting some pins only (`--key`,
`--dry-run`, `--changed-only`) is in [selective-promotion.md](selective-promotion.md). What a ring actually runs, as
opposed to what it is pinned to, is in [deployed-state.md](deployed-state.md).

## Current Design

### The tags: `spec.promotion` on a `Version` document

```yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: api-prd-canary
spec:
  promotion:
    ring: prd       # which ring this document represents
    order: 3        # its position in the rollout (dev=1, qas=2, prd=3)
    wave: canary    # optional: tells apart documents sharing one (ring, order)
  pins:
    images:
      api: "acme/api:1.1.0"
```

`VersionPromotionModel` groups the three fields, all optional. A product with no rings omits `spec.promotion`, and
`Deployment.spec.version` stays a plain reference to one or more documents. A document checks two rules by itself:

- `wave` without `ring` is rejected: a wave of which ring?
- `ring` without `order` is rejected. `order` is what sorts the rings, and it is never inferred from a name or file
  order.

A deployment's ring is the first tagged document it lists. Shared documents stay untagged (V9).

### The checks across a workspace

`strata validate` (`validate_promotions()`) checks every workspace in a rollout:

| Finding                               | Level   | When                                                                                       |
| ------------------------------------- | ------- | ------------------------------------------------------------------------------------------ |
| `promotion_ring_order_not_bijective`  | error   | One `order` maps to two ring names, or one ring to two orders (`prd`/`prod` at order 3).    |
| `promotion_slot_duplicate`            | error   | Two documents claim the same `(ring, order, wave)`.                                         |
| `promotion_mixed_waveless`            | error   | A `(ring, order)` slot holds a document without a wave beside documents with one.           |
| `promotion_orphan_ring`               | warning | A tagged document no deployment lists: a typo in a deployment, or a ring set up ahead of use. |

Deliberately not checked: gaps in `order` (room for a future ring), the same wave name in different rings (`canary`
in `dev` and `prd`), and untagged documents beside tagged ones.

### `PromotionView`: computed, never written

`build_promotion_view()` groups a workspace's slots by `(ring, order, wave)`, sorted by `order`, with the pins each
slot's deployments run, each pin's owning document, and whether it is shared (V10). It is the shape `kind: promotion`
would have held, moved from a persisted, user-authored document to a pure function computed on every call, so there
is nothing to keep in sync and nothing to go stale. The checks, `status`, `apply` and `view` all use the same
builder.

### `strata promote status [WORKSPACE]`

Read-only, and always exits 0: `strata validate` decides pass or fail, and `status` shows its findings next to the
table. It resolves `extends` chains, so a deployment that gets `spec.version` through `extends` is counted, but it
does not require the rest of the solution to validate. Without a workspace, it shows every workspace in a rollout;
`--ring` narrows it.

- **One row per pin** of each slot, with its value, `status`, owner and whether it is shared. A tagged document with
  no pins still gets a row, so the ring stays visible.
- **`← behind`** marks a pin whose value trails a sibling wave's value for the same pin in the same `(ring, order)`,
  not across orders. It is only computed when two or more waves pin the target and every value parses as a version:
  an `images` pin by its tag, and only when the siblings name the same image; an `artifacts` pin of `tag@digest` by
  its tag. A git ref or a commit is never ordered.
- **`--deployed`** adds how many of the deployments using each pin run its value
  ([deployed-state.md](deployed-state.md)). **`--key PATTERN`** narrows the rows to matching pins
  ([selective-promotion.md](selective-promotion.md), K9).

The `version` column is the pin: what the next deploy of that ring uses, which is what the ring is pinned to. What
runs there is `--deployed` and `strata deploy status`.

### `strata promote apply WORKSPACE RING [--wave W]`

Copies the preceding ring's values into the target ring's documents: a transcription of a value already proven at a
lower order, not a judgment call.

- **The source** is the closest lower `order`. When that ring is split into waves, the wave with the target's name is
  the source; a ring with one document is the source whatever the target's wave is. A sibling wave is never the
  source: waves carry no order, so nothing says `canary` comes before `general`.
- **The target wave** must be named with `--wave` when the target ring has more than one; the error lists them.
- **Every common pin key** is copied, not only the ones that differ, so it is clear what was promoted. Each written pin
  becomes `{version, status: current, reviewed: today}`: a hold or `unverified` status was the source ring's
  rationale and does not carry over. `--changed-only` leaves pins already at the source's value alone.
- **Which owner gets written, and the skips** (`shared`, `own document`, `source own documents`, `not pinned`), are
  V11. Every skip is listed.
- **It refuses to run** while the workspace has a promotion error from the table above: it writes files, so it never
  guesses which document an ambiguous slot means.
- **The write** uses `ruamel.yaml`, so comments, order and quoting of untouched pins survive, and each written file is
  re-parsed through `VersionModel` before `apply` returns.
- **It names the deployments to redeploy**: those that run a pin whose value changed (K11).

### `strata promote view WORKSPACE [--output-path PATH]`

Exports the whole `PromotionView` for a tool to read: YAML by default, the standard JSON envelope with `-o json`, or
written to `--output-path`. The flag is not `--output`, because `-o/--output` already chooses console or JSON on every
command. A separate command from `status`: the table is for a person and can change freely, the export is meant to
stay stable.

It is a point-in-time export someone asks for, not part of the audit trail: `deploy run` never writes it and the
audit manifest never references it. The file is named `promotion-view.yaml`, not `promotions.yaml`, so it is not
mistaken for a source document, and it is never committed to the solution. If a pipeline needs a history of it, it
archives the output with its own artifacts.

### `resolved.yaml`'s `promotion` section

A build whose deployment resolved to a tagged document writes `promotion: {workspace, ring, order, wave?, version}`
in `resolved.yaml` ([build-time-value-categories.md](build-time-value-categories.md)), and the audit manifest
already hashes that file. It answers "did this deployment land where I meant it to?", which is a different question
from the checks above: those find contradictions between documents. `workspace` is the deployment's own, and `wave`
is left out when the document has none. Absent for a deployment with no tagged document.

### Where the code is

| Module                                  | What                                                                                                   |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `models/version_model.py`               | `VersionPromotionModel` and its two rules                                                              |
| `controllers/promotion_controller.py`   | `build_promotion_view()`, `validate_promotions()`, `build_status_rows()`, `apply_promotion()`, `rollout_workspaces()` |
| `controllers/solution_context.py`       | runs `validate_promotions()` in `strata validate`                                                       |
| `controllers/build_controller.py`       | `_dump_promotion()`: `resolved.yaml`'s `promotion` section                                              |
| `commands/promote_command.py`           | `promote status`, `apply`, `view`                                                                       |

### Out of scope

- **Enforcing the order between rings and waves.** No field, not even an opt-in one, makes `general` wait for
  `canary` or `prd` wait for `qas`. Real gating first needs a definition of "a wave succeeded" and of who checks it,
  and when. Revisit when a real rollout needs the gate; until then a pipeline can use `strata deploy status --check`
  before promoting. Tracked as a GitHub issue.
- **Promotion records.** The git history of the version documents is the record.
- **Digest requirements.** A pin has no digest field to require.
- **A rollout across workspaces.** Each workspace's rollout is computed on its own; a shared document is promoted only
  with `--shared` (V11).

## Related Decisions

- [ADR-0019](../decisions/0019-version-pinning.md) — version documents and pins with `status`, `reason` and
  `reviewed`; named rings as the follow-up this design delivers.
- [ADR-0063](../decisions/0063-a-deployment-lists-several-version-documents.md) — a deployment lists several version
  documents, and every pin has one owning document.
- [ADR-0064](../decisions/0064-deprecate-version-spec-workspace.md) and
  [ADR-0065](../decisions/0065-remove-version-spec-workspace-in-2-7.md) — `Version.spec.workspace` removed; rollouts
  are read from the deployments.
- [version-composition.md](version-composition.md) — V9–V12, rings and promotion on composed pins.
- [selective-promotion.md](selective-promotion.md) — `--key`, `--dry-run`, `--changed-only`, the deployments to
  redeploy.
- [deployed-state.md](deployed-state.md) — what runs, next to what is pinned.

## History

- **v1's model was not ported.** v1 had seven concepts for one idea: two wave systems (integer waves inside a ring and
  named waves on a strategy), `progression` and `strategy` as two kinds, a `type` repeating the pin category, an
  opt-in `gates.require_progression_order`, a `scope: tenant` axis, `versions_path` with `@repo/` paths, and a
  promotion-record model and service. A census found no real use of any of it and one real `kind: version`
  document, so v2 started from the smallest thing that answers "where is version X?".
- **No `kind: promotion`.** An earlier draft had a promotion document listing the rings, each with its own version
  reference, and a `Deployment.spec.promotion` excluding `spec.version`. Once documents could be grouped by workspace,
  its only remaining job was the `status` table, which tagging the existing version documents gives too, with one
  reference mechanism instead of two. It gave up seeing a whole pipeline in one file (`promote status` computes it)
  and declaring a ring before any document for it exists (not worth a second source of truth).
- **The tags are nested** under `spec.promotion` rather than three loose fields on `spec`, as other optional groups
  are (`DeploymentLayersModel`, `DeploymentLockingModel`).
- **`Version.spec.workspace` came and went.** It was added as the anchor that grouped documents into a rollout and
  validated against the deployments listing them. 2.7 removed it (ADR-0065): a deployment lists several documents,
  shared ones serve several workspaces, and the rollout is read from the deployments (V9, V10).
- **`apply` promotes from the preceding order, never a sibling wave.** An early worked example assumed `general`
  would take `canary`'s value, while the settled mechanics said "preceding order". With no order between waves the
  sibling reading cannot be implemented without guessing, so it is the preceding order everywhere.
- **`apply` copies every common key and resets `status` and `reviewed`.** Copying only differing keys hides what was
  promoted, and keeping the source's hold would show a fresh promotion as an old, unreviewed one. At scale (250
  customer pins) that rewrote every pin as reviewed today, which `--changed-only` and `--key` later answered.
- **`apply` re-parses what it wrote.** A code review found it wrote the `ruamel.yaml` edit without re-validating it,
  unlike `version set`; it now does both.
- **`← behind` compares sibling waves only**, and only values that parse as versions; image pins are compared by tag
  (before, a whole reference never parsed, so no image pin was ever marked).
- **The "version" column shows the pin, not what runs.** Staggered rollout is exactly when they differ. Solved by
  recording each deploy's pins in the audit manifest and adding `promote status --deployed` and `deploy status`
  (deployed-state.md), not by changing the column.
- **The export is a command, not an audit artifact.** First planned as a snapshot in `deploy run`'s audit trail, then
  moved behind `promote view`: building or deploying one deployment should not write facts about every other
  tenant's.
