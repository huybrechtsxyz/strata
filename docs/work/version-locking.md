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
- **Data Hub API build projects** (draft, 9 December 2026). It splits the QA and BA plan into three projects:
  - **P1, the MVP** (milestones 1–5 and 6a, plus a link to the deploys): a pipeline cuts a build branch, runs every
    automated test, and the QA lead signs off. The pipeline then writes a build record and a release tag, and
    pushes the signed-off images to a `prd` feed (the ProGet team's staged feeds, ADR-0036, accepted but not built).
    Customer rings pin the release tag. The page says the deploy and its audit record stay unchanged; P1 changes
    only what reaches them. P1 ends when the Quality Office accepts the build and deploy records after a dry run
    audit.
  - **P2** (milestones 7, 6b, 11 and 10): upgrade tests over the previous build, the SCI build and the pak pinned
    next to the API image, a downgrade guard, a hotfix path of 2–3 days, more customers, and PPS.
  - **P3** (milestones 8 and 9): performance, security and bug-limit gates before sign-off.
  - Avery Dennison is the first customer. Cloetta's rings already deploy the Data Hub API today, from CI builds.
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

The pipeline that built and signed off a release writes `releases/datahub/datahub-1-4-2.yaml` (see "Where the files
live"). Its pins are the parts the app version lists:

```yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: datahub-1-4-2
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
  `strata version new datahub-1-4-2 --pin artifacts/datahub-api=3.7.0@sha256:... --lock` would do it, or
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
    - name: datahub-1-4-2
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
# deploy/…/qas/version.yaml - the ring's identity, no product pins
kind: version
meta: { name: datahub-qas }
spec:
  promotion: { ring: qas, order: 2 }
---
# deployments/base-datahub-qas.yaml - every qas deployment of the product extends it
kind: deployment
spec:
  version: [datahub-qas, datahub-1-4-2]     # the ring, then the release it runs
```

- **A deployment's ring is unchanged.** It is still the first tagged document the deployment lists
  ([version-composition.md](../design/version-composition.md), V9). The release document carries no `promotion`:
  one release passes through every ring.
- **Promoting means changing the reference.** Moving qas to 1.4.3 changes `datahub-1-4-2` to `datahub-1-4-3` in the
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

- ~~**The audit record does not keep it.**~~ Done (#390): the record keeps a copy beside the manifest, referenced by
  hash in `version_file` ([audit-trail.md](../design/audit-trail.md), "The audit files").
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
    strata.releases: "datahub-1-4-2@sha256:3b61..., datahub-qas"
spec:
  pins:
    artifacts:
      datahub-api: 3.7.0@sha256:9f2c...        # from datahub-1-4-2
      datahub-sci: 5.2.1@sha256:07ab...        # from datahub-1-4-2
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
  sandbox. It sits on the Configuration for the same reason `spec.audit` does: whoever edits a deployment cannot
  turn it off ([audit-trail.md](../design/audit-trail.md), "Configuration").
- **The manifest** records, per version document, its name, digest and whether it was locked. `pins`, `versions`
  and `commit_sha` are already in the manifest. With the digest added, the audit trail proves which file ran.
- **The record per environment** that the DataHub page asks for (which app version runs per app major, with its
  history) is the audit trail and `strata deploy status`, once each app major has its own deployment. "Never lower
  than before" becomes a downgrade check: the release about to run is compared with the newest successful record of
  that deployment.

## Where the files live

In the solution the deploys read (env-int for the integration team):

```text
env-int/
  strata.yaml
  releases/                              # written by build pipelines only, never edited
    datahub/
      datahub-20260930-8.yaml
      datahub-20261014-3.yaml
  deploy/…/c0144p01/
    dev/version.yaml                     # ring identity (spec.promotion), plus the customer's own pins
    qas/version.yaml
    val/version.yaml
  deployments/…/
    base-c0144p01-dev.yaml               # spec.version: [c0144p01-dev, {name: datahub-…, sha256: …}]
    base-c0144p01-qas.yaml
    base-c0144p01-val.yaml
```

- **strata needs no folder rule.** Documents are found anywhere in the solution and indexed by `kind` and
  `meta.name` ([ADR-0015](../decisions/0015-solution-manifest-and-document-discovery.md), decision 6). `releases/`
  is for people and for branch policy. Names must be unique across the solution, so a release name starts with its
  product.
- **A path policy protects the folder.** On Azure DevOps, a branch policy with a path filter on `releases/` can
  require the build service's pull request and a QA reviewer. A change to an existing release fails `strata validate`
  anyway, because the deployments that reference it hold its digest.
- **Rings keep their documents where they are today.** They lose their product pins and keep their `promotion` tag
  and any customer-specific pins.
- **The reference sits in each ring's base deployment.** Version lists add up through `extends`, base first
  ([version.md](../config/version.md), "Several documents per deployment"), so every deployment of the ring
  inherits it. Each wave of a ring gets its own base (`base-prd-canary`, `base-prd-general`).

## The commands

A pipeline writes the release, works out its digest and points a deployment at it. People use the same commands. This
section designs them for design B. Today there are `version new NAME [--from VERSION]` (a skeleton in
`versions/NAME.yaml`) and `version set NAME CATEGORY TARGET [VALUE]` (one pin, comments kept).

**Rules for all of them:**

- **No prompt, no git.** They write files in the checkout and stop. The pipeline commits and opens the pull request.
- **Safe to run twice.** A second run with the same input changes nothing and exits 0, so a retried pipeline stage
  never fails on its own earlier work. Different input under the same name fails, with exit code 2.
- **`--output json`** returns what the next step needs: the name, the path and the digest.
- **One digest.** Every command computes it the same way ("2. Lock": `meta.name` and each pin's `version`, RFC 8785
  JSON). The file's bytes, comments and line endings never change it, so a Windows agent with `autocrlf` gets the
  same digest as a Linux one.

| Command | What it does | New |
| --- | --- | --- |
| `version new NAME --pin … [--dir DIR]` | Writes a complete document in one call | `--pin`, `--from-file`, `--dir`, `--description`, the retry rule, `sha256` in the output |
| `version set NAME …` | Edits pins in a document | Refuses a document a deployment references by digest; `--pin` takes several pins |
| `version digest NAME` | Prints the digest | Built (#391); `--quiet` prints the value alone |
| `version use NAME --in DEPLOYMENT` | Points a deployment at the document by name and digest | The command |
| `promote apply WORKSPACE RING` | Moves a release from the previous ring to RING | A reference mode |
| `validate` | Checks every digest reference | The finding `version_digest_mismatch` |

### `version new`: write a complete document

```text
strata version new NAME
    [--dir DIR]                          folder under the solution root; default versions/
    [--pin CATEGORY/TARGET=VALUE]...     one per pin, repeatable
    [--from-file FILE]                   pins as YAML or JSON: {CATEGORY: {TARGET: VALUE}}
    [--from VERSION]                     as today: another document's pin keys
    [--description TEXT]
    [--output json]
```

- **Pins.** `--pin` and `--from-file` can be combined. A pin given twice with different values is an error, never a
  silent choice. Each value is checked as `version set` checks it today (`TAG@sha256:...` for an artifact, for
  example). Whether a target exists in the solution is left to `validate`, as for any version document.
- **The retry rule.** Without pins, `version new` makes a skeleton and fails when the name exists, as today. With
  pins:

  | The name | Result | Exit |
  | --- | --- | --- |
  | does not exist | the document is written | 0 |
  | exists, same digest | nothing written, `"created": false` | 0 |
  | exists, other digest | nothing written, `version_exists_different`, both digests shown | 2 |

- **Output.**

  ```json
  {"name": "datahub-20260930-8", "path": "releases/datahub/datahub-20260930-8.yaml",
   "sha256": "3b61…c0", "created": true}
  ```

- **`--from-file`** lets the build record feed the pins without one argument per image. The file holds pins only;
  the build record's other fields (tests, bugs, sign-off) stay out of the version document.
- **Not `version create`.** `new` already makes a document, and one command with a retry rule is easier to learn
  than two that nearly overlap.

### `version set`: edit pins, never a referenced release

Unchanged for ring documents and anything else nobody references by digest. Two changes:

- **`--pin CATEGORY/TARGET=VALUE`, repeatable**, sets several pins in one call, beside today's positional form.
- **A document that a deployment references by digest is refused** (`version_referenced_by_digest`, exit 2), with
  the deployments listed. The edit would break every one of them at the next `validate`. A hotfix is a new release
  (`version new`), not an edit. There is no `--force`: someone who really means it edits the file, and `validate`
  then shows every deployment that breaks.

### `version digest`: print the digest

```text
$ strata version digest datahub-20260930-8
3b61…c0
```

It reads the document as it is now. The build record states this value, and so do the deployments and the manifest.
With `--output json` it also prints the name and the path.

### `version use`: point a deployment at a document

```text
strata version use NAME --in DEPLOYMENT [--output json]
```

- It writes `{name: NAME, sha256: DIGEST}` into the deployment's `spec.version`, with the digest computed now.
  Comments and the order of the other entries are kept, as `version set` keeps them.
- **Which entry it replaces:** the one whose pins overlap NAME's pins. One owner per pin already forbids two such
  documents in one deployment, so the rule finds the previous release without being told its name. With no overlap,
  it appends. With overlaps in more than one entry, it fails (exit 2) and names them.
- Run again with the same name and digest, it changes nothing.
- `promote apply` by reference (open question 7) uses the same rule: it copies the `(name, sha256)` pair from one
  ring's base deployment to the next.
- Writing to a deployment found through `extends`: `--in` names the base deployment (`base-c0144p01-dev`), as in
  the worked example. strata does not follow `extends` to choose a file for you.

### `validate`: check every reference

- For each `{name, sha256}` entry, it computes the named document's digest. A mismatch is the error
  `version_digest_mismatch`, with both values, the document's path and the deployment. A plain name with no digest
  stays valid.
- Where the Configuration requires a digest for a ring (open question 6), a plain name in that ring's deployments is
  an error too.
- `deploy run` repeats the same check before it changes anything.
- **No `version verify`.** The request asked for one; `validate` covers it, and a second command doing the same
  check would drift from it. `validate --deployment X` gives the narrow form.

### `promote apply`: move a release from ring to ring

No new command promotes a release. `version use` could do the edit, but it writes whatever release it is given:
nothing checks that the name typed is the one the previous ring ran. `promote apply WORKSPACE RING [--wave W]`
([promotion.md](../design/promotion.md)) already knows the ring order, so it gets a reference mode:

- **The source** is the previous ring's base deployment, found by `spec.promotion.order` as today, with today's wave
  rules (`--wave` names the target wave; a sibling wave is never the source).
- **The copy** is the `(name, sha256)` pair as the source states it, not recomputed. qas then provably runs what dev
  ran: the same name and the same digest.
- **The target** is each deployment in the target ring that states a release reference itself rather than
  inheriting it through `extends`, normally the ring's base deployment. The entry is replaced by the `version use`
  rule (the entry whose pins overlap).
- **Its output** lists the deployments to redeploy, as today. A pipeline can run `deploy status --check` first, as
  the promotion design already suggests.
- **The mode follows the source.** A ring whose base deployment holds a release reference is promoted by
  reference; a ring of plain version documents is promoted by copying values, as today. Both work side by side.

One command for each job:

| Job | Command |
| --- | --- |
| Create a release | `version new` |
| Put it in its first ring | `version use` |
| Move it from ring to ring | `promote apply` |
| Roll back | `version use` with the earlier release, and the downgrade override (open question 16) |

### The worked example, in commands

```text
# step 4, the approved stage
strata version new datahub-20260930-8 --dir releases/datahub --from-file pins.json --output json
strata version use datahub-20260930-8 --in base-c0144p01-dev
# step 5, the pull request's pipeline
strata validate
# step 7, promotion
strata promote apply c0144p01 qas
```

## End to end: from build to deploy

A worked example on today's setup: Cloetta's project `c0144p01`, the DataHub images built as
`env_sbx11006400201_20260930.8`, platform tag `v0.4.0`. Deployment and release names and all digests are invented.
Each step says whether strata can do it today.

| # | Step | Who | Where | strata |
| --- | --- | --- | --- | --- |
| 1 | Build the images | Product CI | Product repo, ProGet test feed | Not involved |
| 2 | Try it in the sandbox | Platform team | env-int, sandbox ring | Today |
| 3 | Test and sign off | Squad, QA lead | Build branch, pipeline approval | Not involved |
| 4 | Write the release | Build pipeline | Pull request on env-int | New: `version new --pin`, digest output |
| 5 | Review and merge | QA reviewer, platform team | env-int pull request | Today (`validate`), new: digest check |
| 6 | Deploy dev | Deploy pipeline | Spoke | Today, new: digest check, deployed `version.yaml` |
| 7 | Promote to qas, then val | Platform team | env-int pull request | New: `promote apply` by reference |
| 8 | Audit | Quality Office | Audit repository | Today (records), new: `version.yaml`, `releases` |
| 9 | Roll back | Platform team | env-int pull request | Today (the edit), new: downgrade rule |
| 10 | Hotfix | Squad, QA lead | Hotfix path | Same as 4–7 |

### 1. Build the images

A merge in the DataHub repository builds three images and pushes them to the ProGet test feed as
`env_sbx11006400201_20260930.8`. The push prints each image's digest, and the pipeline keeps them as variables. This
is the only point where tag and digest are known together for certain.

### 2. Try it in the sandbox (optional)

Unapproved builds run only in the sandbox. Its ring document stays editable, as all ring documents are today, or a
run uses `--pin`. The Configuration does not require a digest for the sandbox ring, so nothing below applies there.

### 3. Test and sign off

The build branch runs the tests the QA plan sets (milestones 1 and 3). The QA lead signs off through an approval
on the pipeline stage that follows. Nothing reaches step 4 without that approval.

### 4. Write the release

The approved stage checks out env-int on a new branch and runs:

```text
$ strata version new datahub-20260930-8 --dir releases/datahub \
    --pin artifacts/datahub-api=env_sbx11006400201_20260930.8@sha256:9f2c… \
    --pin artifacts/datahub-staging-api=env_sbx11006400201_20260930.8@sha256:41d7… \
    --pin artifacts/datahub-admin-app=env_sbx11006400201_20260930.8@sha256:07ab… \
    --output json
{"name": "datahub-20260930-8", "path": "releases/datahub/datahub-20260930-8.yaml", "sha256": "3b61…c0"}
```

```yaml
# releases/datahub/datahub-20260930-8.yaml
apiVersion: strata.huybrechts.xyz/v2
kind: version
meta:
  name: datahub-20260930-8
spec:
  description: DataHub API build env_sbx11006400201_20260930.8, signed off 2026-10-01
  pins:
    artifacts:
      datahub-api:         env_sbx11006400201_20260930.8@sha256:9f2c…
      datahub-staging-api: env_sbx11006400201_20260930.8@sha256:41d7…
      datahub-admin-app:   env_sbx11006400201_20260930.8@sha256:07ab…
```

The same stage then:

- moves the first ring to the release in `base-c0144p01-dev.yaml`
  (`{name: datahub-20260930-8, sha256: 3b61…c0}`) with `strata version use datahub-20260930-8 --in
  base-c0144p01-dev`, so a signed-off build enters dev without a second pull request;
- writes the build record where the QA plan keeps it: the tests, the open bugs, who signed off, and the release's
  name and digest;
- opens one pull request on env-int: "Release datahub-20260930-8 (signed off by …), into c0144p01 dev".

Run again with the same pins, `version new` changes nothing and prints the same digest. With different pins under the
same name it fails, so a retry is safe and a mistake is loud.

### 5. Review and merge

The pull request's pipeline runs `strata validate`. Under design B it recomputes the digest of every release a
deployment references and fails on a mismatch, so an edited release cannot merge. The reviewer sees one new file and
one changed line. With the `releases/` path policy, the QA lead or a deputy approves.

### 6. Deploy dev

The deploy pipeline runs as it does today:

```text
$ strata build run datahub-c0144p01-dev
$ strata deploy run datahub-c0144p01-dev
  ✔ datahub-20260930-8  sha256:3b61…c0 matches
  … image import, apply, verify checks …
  audit: zone01/c0144-001/c0144p01/dev/datahub-c0144p01-dev/20261002-091512/
```

The import copies each image by digest, so a tag moved in the test feed afterwards cannot change what runs. The
audit record gains `version.yaml` (step 4 of "The flow") and the manifest gains:

```json
"artifacts": { "version": { "path": "version.yaml", "sha256": "c4e0…" } },
"releases":  [ { "name": "datahub-20260930-8", "sha256": "3b61…c0", "matches": true } ]
```

### 7. Promote to qas, then val

When dev is accepted:

```text
$ strata promote apply c0144p01 qas
  base-c0144p01-qas: datahub-20260816-2 → datahub-20260930-8 (sha256:3b61…c0)
  redeploy: datahub-c0144p01-qas
```

It copies the reference (name and digest) from the dev base to the qas base; no pin value is copied. The platform
team opens the pull request, it merges, and the deploy pipeline deploys qas as in step 6. val follows the same way.
`strata promote status c0144p01` shows one row per ring with the release it runs, and with `--deployed` whether the
ring's deployments run it yet.

A ring with waves (a future prd across customers) has a base per wave. `promote apply … --wave canary` moves canary;
general follows when canary is accepted.

### 8. Audit

The Quality Office starts from the audit repository, without strata:

```text
audit/…/c0144p01/qas/datahub-c0144p01-qas/
  README.md                    deployed: datahub-20260930-8, verified, by …, pipeline run …
  20261009-140301/
    _manifest.json             releases: datahub-20260930-8 sha256:3b61…c0, matches: true
    version.yaml               everything that ran, one file
    resolved.yaml, sbom.json, _metrics.json
```

The chain they check:

```text
build record (QA lead's sign-off)  ── names ──►  datahub-20260930-8  sha256:3b61…c0
base-c0144p01-qas (git, reviewed)  ── pins ───►  datahub-20260930-8  sha256:3b61…c0
_manifest.json                     ── seals ──►  version.yaml sha256:c4e0…, releases[].matches: true
version.yaml                       ── says ───►  exactly what ran in c0144p01 qas
```

For a period, `strata audit changes --since 2026-10-01` lists every deploy with the release it ran.

### 9. Roll back

A rollback is the same one-line edit, back: `base-c0144p01-qas` names `datahub-20260816-2` and its digest again. The
old release file never changed, so its digest still matches. The downgrade check (DataHub's "never lower") has to
let a deliberate rollback through, for example with a flag the manifest records, so the record shows that it was
intended.

### 10. Hotfix

The QA plan's hotfix path (milestone 6) produces a new build and a new sign-off, so it is a new release
(`datahub-20260930-8-01`) through steps 4 to 7. Whether a hotfix may go into a later ring directly, skipping dev, is
the hotfix flow's decision. strata only needs the reference edited in that ring's base.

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
| One version file per deploy | `builds/<deployment>/version.yaml`: the applied pins, read into the manifest's `pins`, and kept in the audit record by hash (`version_file`, #390) | Unpinned targets missing; no comparison with the release |
| Lock | Rejected: "No lock file" (V15), because consistency inside a deployment was already guaranteed | Design A reopens V15. Design B does not: a digest on a reference is not a lock file |
| Reference with a digest | `spec.version` entries are names only | Design B: an entry may be `{name, sha256}` |

## Points to settle

- **Per-pin `status` in a release.** `held` and `unverified` describe a ring that holds back a value. A locked
  release has no reason to hold anything back, so its pins are `current`. The fields stay valid but mean less.
- **Release names.** A name allows only lowercase letters, digits, `-` and `_` (`^[a-z][a-z0-9_-]*$`), so a
  release is `datahub-20260930-8` or `datahub-1-4-2`, never with a dot. The app version as written (`1.4.2`) goes in
  `spec.release` (see "Order"). Each release is a new file, so
  `releases/` grows by one file per signed-off build. Old releases can move to an archive folder or be deleted,
  because every audit record keeps its own `version.yaml`. A release no deployment references could be a warning,
  as `promotion_orphan_ring` is for rings.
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
5. The commands: proposed in "The commands" (`version new` with pins and a retry rule, `version set` refusing a
   referenced release, `version digest`, `version use`, the check in `validate`, no `version verify`). To agree:
   the replace rule of `version use`, and whether `version set` may have a `--force`.
6. The digest check at validate and deploy time, and where the requirement lives (the Configuration, per ring).
7. `promote apply` by reference: proposed in "The commands" (copy the `(name, sha256)` pair as the source ring
   states it, into each target deployment that states its own reference). To agree: how the base deployment is
   found when a ring has several, and how `promote status` shows a release per slot.
8. The downgrade check against the audit trail.
9. The manifest additions, together with the run record in [audit-extensions.md](audit-extensions.md).
10. ~~The deployed `version.yaml` in the audit record.~~ **Done** (#390): every deploy and destroy record keeps the
    build's `version.yaml` beside the manifest, referenced by hash in `version_file`, and a git sink pushes it. The
    name stays `version.yaml`: a copy of a build file keeps the build's name, and only files the run writes start
    with `_` ([audit-trail.md](../design/audit-trail.md), "The audit files"). Still open: confirm with the audit team
    that this is the file they mean, list unpinned targets so the file says "everything", and how a redeploy takes it
    as input.
11. Migration: today's ring documents stay valid. A product moves when its first release document is written and
    its base deployments list it.
12. How a release reaches the solution. Recommended first: a pull request from the build pipeline on env-int. It works
    with today's strata and keeps a reviewer, but the build pipeline needs write access to env-int. Alternatives: a
    direct commit to a protected `releases/` folder (no review; the sign-off is the review), or a registry (design C;
    no write across repositories, but strata would need to fetch version documents).
13. Does the release pull request also move the first ring (dev), as in step 4 of "End to end", or is that a separate
    promotion?
14. The `releases/` path policy: who must approve a new release file, and does a check refuse a change to an
    existing one before `strata validate` does?
15. Retention: are old release files archived, deleted after their last reference, or kept?
16. Rollback against the downgrade check: what the deliberate override is called, and how the manifest records it.
17. Hotfixes: may a hotfix release go straight into a later ring, and does `promote apply` support that, or is it a
    hand edit of the reference?

18. Two gates for "signed off": the release document and its digest (this doc), and the `prd` feed that holds
    only signed-off images (the projects page). Does qas and above need both, and should `validate` refuse an
    image outside the `prd` feed? The feed works without strata; the release also covers the paks and the SCI
    build that P2 pins.
19. P2's pins: the SCI build and the pak sit next to the API image in one release. Confirm the pin category for
    each (`artifacts`, `assets`) and that the downgrade guard is the same check as question 8.
20. Scope of P1: the projects page keeps the deploy and the audit record unchanged. The deployed `version.yaml`
    in the audit record (question 10) is a small strata change that P1's dry run audit can use, now built (#390);
    confirm P1 counts on it.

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
- 2026-12-09: Added where the files live (a `releases/<product>/` folder, ring documents in place, the reference
  in each ring's base deployment) and the end-to-end flow from build to deploy, worked on `c0144p01`. Added open
  questions 12–17: how a release reaches the solution, the first ring, the path policy, retention, rollback and
  hotfixes.
- 2026-12-10: Added the Data Hub API build projects page (P1 MVP, P2 extensions, P3 gates) to the sources, and open
  questions 18–20: the `prd` feed beside the release digest, P2's SCI and pak pins, and the audit file in P1.
- 2026-12-10: Question 10 done in part: the audit record keeps the build's `version.yaml` (#390). Unpinned targets,
  the audit team's confirmation and redeploys stay open.
- 2026-12-10: Added "The commands": `version new` with pins, `--from-file`, `--dir` and a retry rule; `version set`
  refusing a document referenced by digest; `version digest`; `version use`, which replaces the entry whose pins
  overlap; and the digest check in `validate` instead of a `version verify`.
- 2026-12-10: Added `promote apply` by reference to "The commands": no new promotion command; `promote apply` copies
  the release reference from ring to ring, and `version use` covers the first ring and a rollback.
- 2026-12-11: Release names use dashes (`datahub-20260930-8`): a document name allows no dot. `version digest` is
  built.
- 2026-12-11: `version digest` merged (#391).
