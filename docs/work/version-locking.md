# Version Locking — Work

- Status: draft
- Last updated: 2026-12-09

## Overview

The idea, **as a proposal, not a decision**: a build produces a version document, the document is locked so anyone
can prove it never changed, and promotion, waves and deploys use that document as it is. The version document becomes
the release itself: written once by the pipeline that built it, never edited, and referenced by every ring that runs
it. None of the three source pages states this flow outright. It is the reading that makes them fit together, and
alternatives are welcome.

Today strata's version documents work the other way round. There is one per ring, a person edits it, and
`promote apply` copies values from one ring's document into the next. Nothing but code review notices a changed pin.

This doc maps the idea onto what strata has, proposes a shape that fits the current schema, and lists what is open.
Nothing is built. The finished version design is in [version-composition.md](../design/version-composition.md) and
[promotion.md](../design/promotion.md); the format is in [version.md](../config/version.md).

### Where it comes from

Three pages from the integration team, all dated December 2026:

- **Service-Based QA and BA Plan.** Every signed-off build ends in a *build record*: the version of each layer, the
  test results and the open bugs. The Quality Office audits that record. Milestone 2 writes it by hand, milestone 3
  has the pipeline write it, and milestone 10 installs each signed-off build with the same procedure the customer
  install uses.
- **DataHub API Versioning.**
  - An *app version* (`1.4.2`, semver) names one version of every part: the C# image, SCI, the product SCI pak, the
    Terraform, the config, the base definition and the configurator.
  - A framework build carries one app version per app major. Environments run app versions, not builds.
  - Each environment keeps a history of which app version runs per app major, and that history never goes down.
  - A rollout moves every environment from 1.4.2 to 1.4.3, wave by wave.
- **Versions in INT deploys**, and its feature request **"version documents: create, edit, lock, verify"**:
  - each build cycle becomes one version document;
  - a content digest locks it;
  - strata checks it before every deploy and records the digest in the audit record.

"Build" here means the product's CI build, the one that produces images and paks, not `strata build run`. The
version document is what that build hands to the deploys.

## The flow

```text
 product CI build ──► sign-off ──► version document ──► lock ──► rings reference it ──► deploy ──► audit record
 (images, paks)       (QA lead)    (written by the      (digest)  (dev → qas → prd,       (verifies   (digest, so the
                                    pipeline, once)                waves inside a ring)    the lock)   record proves which
                                                                                                       file ran)
```

### 1. Produce: the pipeline writes the document

The pipeline that built and signed off a release writes `versions/releases/datahub-1.4.2.yaml`. Its pins are the
parts the app version lists:

```yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: datahub-1.4.2
spec:
  pins:
    artifacts:
      datahub-api: 3.7.0@sha256:9f2c...
      datahub-sci: 5.2.1@sha256:07ab...
    remotes:
      iac: v2.3.0
    assets:
      datahub-product-pak: 1.9.0
```

This needs very little new: pins already accept `TAG@sha256:...`
([version.md](../config/version.md)). What is missing:

- **A command the pipeline can run with no manual step.** `version new` only creates a skeleton today, and
  `version set` edits one pin at a time. Something like
  `strata version new datahub-1.4.2 --pin artifacts/datahub-api=3.7.0@sha256:... --lock` would do it, or
  `--from-file` with the build record as input.
- **A safe retry.** When the file exists with the same content, the command succeeds and changes nothing. With
  different content it fails.
- **Where digests come from.** The pipeline already knows each image's digest when it pushes it, so it can pass it
  in. strata cannot look a digest up in a registry today.

The build record keeps what is not a pin (test results, open bugs, the sign-off) and refers to the version document
by name and digest. The record and the document together are the evidence.

### 2. Lock: prove the document never changed

**The digest.** Whatever design is chosen, it hashes the same content:

- `meta.name` and each pin's `version`, serialized in a fixed form (JSON, RFC 8785) after the `foo: 1.2` shorthand
  is expanded. Comments, formatting and key order never change it.
- Not each pin's `status`, `reason`, `available` or `reviewed`, and not `spec.description`. These explain a pin
  rather than choose it.

The question is where the digest is kept. Three designs:

**A. In the document (the request).** strata writes a `lock:` block (digest, canonicalization, when, which strata)
into the file, and checks it against the file's content.

- The weakness: a digest inside the file only proves the file matches itself. Someone who edits a pin and
  recomputes the digest passes the check. The request adds `verify --against-git REF` to catch that, which reads the
  old digest from git history.
- The digest has to leave out its own block, and strata writes into a file people also edit. That makes `lock`
  and `relock` rules necessary.

**B. On the reference (recommended).** The document stays plain YAML. Whoever *uses* it pins its digest, the same
way strata already pins an image as `TAG@sha256:...`:

```yaml
# deployments/base-datahub-qas.yaml
spec:
  version:
    - datahub-qas
    - name: datahub-1.4.2
      sha256: 3b61...c0        # the release as it was signed off
```

- **Tampering fails by construction.** An edited release no longer matches the digest every deployment holds.
  Recomputing it means editing every reference, and those edits are reviewed in the deployments, where a reviewer
  sees that the release changed.
- **The chain is one value.** The build record (the sign-off evidence) states the digest, the deployments reference
  it, and the manifest records it. An auditor compares one value at three points.
- **Promotion copies the pair** `(name, sha256)` from ring to ring, so qas provably runs what dev ran.
- **No new block, no relock rule, no git reading.** Fewer moving parts than A.
- **Cost:** a deployment's `spec.version` entry becomes an object with a digest. Tooling writes it (the pipeline,
  `promote apply`), so people rarely type it.
- **V15 ("no lock file")** still holds: nothing here is a lock file. It is a digest on a reference.

**C. Immutable storage.** The release document is published as an artifact in a registry (an OCI artifact in
ProGet, for example) and fetched by digest, so the storage itself cannot change it. This is the strongest option,
and also the largest: strata would fetch version documents the way it fetches assets. Worth revisiting if releases
must be shared outside one repository.

B gives what the request asks for (a deploy that refuses a changed release, and an audit record that proves which
file ran), with less machinery than A. The request's `version verify` remains useful as a CI check that every
reference matches its file.

### 3. Use: rings point at releases, promotion moves the pointer

This is the change from today. The ring stops holding values and starts naming a release. The current schema can
already say it:

```yaml
# versions/rings/datahub-qas.yaml - the ring's identity, no product pins
kind: version
meta: { name: datahub-qas }
spec:
  promotion: { ring: qas, order: 2 }
---
# deployments/base-datahub-qas.yaml - every qas deployment of the product extends it
kind: deployment
spec:
  version: [datahub-qas, datahub-1.4.2]     # the ring, then the release it runs
```

- **A deployment's ring is unchanged.** It is still the first tagged document the deployment lists
  ([version-composition.md](../design/version-composition.md), V9). The release document carries no `promotion`:
  one release passes through every ring.
- **Promoting means changing the reference.** Moving qas to 1.4.3 changes `datahub-1.4.2` to `datahub-1.4.3` in the
  qas base deployment, with its digest under design B. No pin value is copied, so the document that ran in dev is
  the same file, with the same digest, that runs in qas. `promote apply` would gain a mode that rewrites that reference instead of copying values.
- **Waves need nothing new.** `(ring, order, wave)` slots stay as they are, and each wave's base deployment names
  its release. Canary gets 1.4.3 before general does.
- **Customer documents stay.** A customer's own document listed next to the release still owns its own pins, as it
  does today.
- **`promote status`** shows per slot which release it runs, instead of a column of values per key.

### 4. Record: one version file per deploy

The audit team asks for one file per deploy that proves what is deployed. The release document (step 1) is what
was signed off; this file is what ran. They are two separate documents, and comparing them is the proof.

**What exists.** `build run` already writes `builds/<deployment>/version.yaml`, an ordinary `kind: version` document
holding the pins the build applied (`write_effective_version()`), and the deploy reads it into the manifest's `pins`.
It falls short of the audit team's ask in two ways:

- **The audit record does not keep it.** It stays in the build directory, which CI throws away. `resolved.yaml` and
  `sbom.json` had the same gap and are now copied beside the manifest ([audit-trail.md](../design/audit-trail.md),
  "The audit files").
- **It holds only what was pinned.** A target that runs at its own declared value (an artifact's `image_tag`, a
  remote's `reference`) is not in it, so the file cannot say "this is everything".

**Proposal: the deployed version, `version.yaml` in every record.**

```yaml
# audit/<segments>/datahub-qas/20261209-104122/version.yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: datahub-qas@20261209-104122
  annotations:                       # provenance, never read as input
    strata.deployment: datahub-qas
    strata.execution_id: 7f3c...
    strata.releases: "datahub-1.4.2@sha256:3b61..., datahub-qas"
spec:
  pins:
    artifacts:
      datahub-api: 3.7.0@sha256:9f2c...        # from datahub-1.4.2
      datahub-sci: 5.2.1@sha256:07ab...        # from datahub-1.4.2
      token-proxy: 1.2.0                       # declared, no pin
    remotes:
      iac: v2.3.0                              # commit in the manifest's repositories
```

- **Complete.** Every target the deployment materialises is listed, pinned or not, with its effective value and a
  digest where one is known. Unpinned targets are marked as declared.
- **One format.** It is a `kind: version` document, the same format as a release. Diffing the release against the
  deployed file shows nothing when the deploy ran exactly the signed-off release. strata makes that comparison at
  deploy time and records the result in the manifest per release (`matches: true`).
- **Sealed by the manifest.** The manifest references it by path and SHA-256, as it does `resolved.yaml` and the
  SBOM, and every git sink pushes it beside the manifest. The manifest stays the seal over the run; `version.yaml`
  is the one file an auditor reads.
- **Reusable.** Because it is an ordinary version document, a redeploy or rollback can run exactly what ran before
  (`--pin` taking a file, or a copy placed in the solution).
- **"What is deployed now"** is the newest successful record's `version.yaml` per deployment, which is what
  `strata deploy status` already reads.

**What it does not cover:**

- **The tools** (strata, Terraform, Helm versions) and **the commits** stay in the manifest (`providers`,
  `artifacts.repositories`). They describe how the deploy ran, not what was deployed.
- **The SBOM** lists components inside the images; this file lists the versions strata chose.
- **Images a chart renders without declaring them.** strata does not pin them, so they are not listed. They are in
  the SBOM when the build reads the chart ([effective-images.md](../design/effective-images.md)).

### 5. Deploy: verify the digests

- **Before any step,** the deploy recomputes the digest of every document whose reference carries one, and stops
  on a mismatch. Validation already catches the mismatch, so `strata validate` fails a pull request that edits a
  release. A setting on the Configuration requires a digest per ring, for example in qas and prd but not in the
  sandbox. It
  sits on the Configuration for the same reason `spec.audit` does: whoever edits a deployment cannot turn it off
  ([audit-trail.md](../design/audit-trail.md), "Configuration").
- **The manifest** records, per version document, its name, digest and whether it was locked. `pins`, `versions`
  and `commit_sha` are already in the manifest. With the digest added, the audit trail proves which file ran.
- **The record per environment** that the DataHub page asks for (which app version runs per app major, with its
  history) is the audit trail and `strata deploy status`, once each app major has its own deployment. "Never lower
  than before" becomes a downgrade check: the release about to run is compared with the newest successful record of
  that deployment.

## How the DataHub model maps onto strata

| DataHub model | strata |
| --- | --- |
| App version `1.4.2`: one version of every part | A release version document, locked |
| Framework build carrying one app version per major | A pipeline run that writes one release document per major |
| App major on an environment | A deployment per app major, naming that major's release |
| Slot (`v1`, `v3`) | A deployment or a stage per slot: open on the DataHub side (their question 2) |
| Rollout 1.4.2 → 1.4.3, wave by wave | Changing the release reference, ring by ring and wave by wave |
| Environment record with history, never lower | The deployed `version.yaml` per record, `deploy status`, and a new downgrade check |
| Build record as audit evidence | The build record (the team's) + the release document + the deployed `version.yaml` (strata's) |

## What strata has today

| Needed | Today | Gap |
| --- | --- | --- |
| Write a document from a pipeline | `version new NAME [--from VERSION]` (skeleton), `version set NAME CATEGORY TARGET VALUE` (one pin, keeps comments) | A single non-interactive command with pins, a safe retry and a lock |
| Pin with a digest | `TAG@sha256:...` for `artifacts`, a full reference with a digest for `images`; `image_tag_policy.require_digest` ([image-tag-policy.md](../design/image-tag-policy.md)) | None |
| A ring's identity | `spec.promotion` (`ring`, `order`, `wave`) on a version document; a deployment's ring is the first tagged document it lists | None: the ring document keeps it, the release has none |
| Several documents per deployment | `spec.version` takes a list, with one owner per pin ([version-composition.md](../design/version-composition.md), V3/V5) | None |
| Promote | `promote apply` copies values into the next ring's documents and resets `status`/`reviewed` | A mode that moves a reference instead |
| Check before deploy | `build_version_mismatch`: only Helm builds, only `charts` and `artifacts`, by value | A lock check on every deploy |
| Audit | Manifest `pins`, `versions`, `pinned_by`, `commit_sha` | Per-document digest and lock state |
| One version file per deploy | `builds/<deployment>/version.yaml`: the applied pins, read into the manifest's `pins` | Not kept in the audit record; unpinned targets missing; no comparison with the release |
| Lock | Rejected: "No lock file" (V15), because consistency inside a deployment was already guaranteed | Design A reopens V15. Design B does not: a digest on a reference is not a lock file |
| Reference with a digest | `spec.version` entries are names only | Design B: an entry may be `{name, sha256}` |

## Points to settle

- **Per-pin `status` in a release.** `held` and `unverified` describe a ring that holds back a value. A locked
  release has no reason to hold anything back, so its pins are `current`. The fields stay valid but mean less.
- **Release names.** `datahub-1.4.2` puts the app version in `meta.name`. Each release is a new file, so the
  `versions/` folder grows. Is an archive folder needed for retired releases, or does git history cover it?
- **Order.** The downgrade check needs to order releases. Semver from the name is fragile. An explicit field on the
  release (`spec.release: 1.4.2`) is clearer, and it must not reuse `spec.promotion.order`, which orders rings.
- **Locked documents and the shorthand.** The digest is taken after the `foo: 1.2` shorthand is expanded, so writing
  `{version: 1.2}` instead gives the same digest. A new default field in a later strata version must not change it,
  so the hash covers the named fields only.
- **`--against-git`** (design A only) reads history (`git show REF:path`). The request says the commands never run
  git; reading is not committing, and strata already runs git to fetch remotes.
- **Is the flow itself right?** The alternative is to keep editable ring documents and require only that each pin
  value comes from some signed-off release (each pin's provenance checked against the build records). That allows
  mixing parts from different releases, which the DataHub model forbids for one app major ("what runs must be what
  its app version lists"). For DataHub, releases as whole documents fit better. Infrastructure-only workspaces can
  keep editable ring documents, and both work side by side.
- **A customer's own document** next to a release can override nothing the release pins, because one owner per pin
  is already enforced. A customer that needs a different part version needs its own release.

## Remaining Work / Open Questions

1. Agree the flow: releases as pipeline-written documents that are never edited, with rings as references. It
   changes what `promote apply` writes, so it needs an ADR.
2. Where the digest lives: in the document (A), on the reference (B, recommended) or in immutable storage (C).
3. Where the reference lives: the ring's base deployment (works today) or something new.
4. The release fields: is `spec.release` (the semver) needed, and what does the build record hold beside it?
5. The command: grow `version new` (`--pin`, `--from-file`, a safe retry, printing the digest) or add
   `version create`. Plus `version digest NAME` and `version verify`.
6. The digest check at validate and deploy time, and where the requirement lives (the Configuration, per ring).
7. `promote apply` by reference, and how `promote status` shows a release per slot.
8. The downgrade check against the audit trail.
9. The manifest additions, together with the run record in [audit-extensions.md](audit-extensions.md).
10. The deployed `version.yaml`: confirm with the audit team that this is the file they mean. Then settle the name
    of the copy (`version.yaml` like the build's, or `_version.yaml` like strata's own files), whether unpinned
    targets are listed, and how a redeploy takes it as input. This part needs none of the release decisions, so it
    can be built first.
11. Migration: today's ring documents stay valid. A product moves when its first release document is written and
    its base deployments list it.

## Changelog

- 2026-12-09: Created from the integration team's request (create, edit, lock, verify).
- 2026-12-09: Rewritten around the intended flow from the QA and BA plan and the DataHub versioning model: the
  pipeline produces a release document, the lock proves it unchanged, and rings reference it. The ring-versus-cycle
  question is answered (releases referenced by rings), and the doc proposes a shape that fits the current schema.
- 2026-12-09: The flow is marked as a proposal. Added three places for the digest: in the document (the
  request), on the reference (recommended) or in immutable storage. Added the alternative of editable rings with a
  provenance check on each pin.
- 2026-12-09: Added the deployed version file the audit team asks for: the build's `version.yaml`, made complete,
  kept in every audit record, sealed by the manifest and compared with the release. It can be built before the
  release decisions.
