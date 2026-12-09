# Audit Extensions — Work

- Status: draft
- Last updated: 2026-12-09

## Overview

Teams that deploy with strata want more in their audit trail than strata records today: facts about the whole
pipeline run (stages, jobs, approval waits), extra metrics from the pipeline, and extra files (test reports, scan
results). This doc collects the options and the open questions before anything is built. The audit trail itself is
finished and described in [audit-trail.md](../design/audit-trail.md); this is only about extending it.

Two threads started on 2026-12-09: one in this repository, one in a consuming IaC repository (`cfg-int-deployment`).
They looked at the problem at different levels, and both are kept here.

## Constraints from the current design

Any extension keeps the rules the audit trail already follows ([audit-trail.md](../design/audit-trail.md),
"History"):

- **Nothing free-form.** The open `metadata` field was removed and replaced by the typed `pipeline` block. Nothing
  goes in the record unless something reads it.
- **Files by reference.** Files beside the manifest (`resolved.yaml`, `sbom.json`, `_review.md`, `_explain.md`) are
  referenced by path and SHA-256, never embedded.
- **No secrets, no step outputs.** `resolved.yaml` is not kept at all when it may hold a value, rather than redacted.
- **Written once.** The manifest and metrics are written at the end of the run and never changed. The audit
  repository is append-only: a wrong record stays, and a later one supersedes it.
- **Bounded metrics.** `label_safe` lists the dimensions safe to use as metric labels, and a left-out measure means
  "not measured", never zero.
- **A strata record folder holds what strata wrote.** `<segments>/<deployment>/<yyyymmdd-hhmmss>/` is one strata
  command. An extra file there looks like part of it, and the git sink refuses to push from a checkout that holds a
  commit strata did not make ([git_push.py](../../src/strata/integrations/git_push.py)).

## Current Design / Progress

Nothing is built. Two levels have been looked at.

### Level 1: a record for the pipeline run (owned by the consumer, now)

Proposed in the IaC repository. A pipeline run executes several strata commands; questions such as how long an
approval waited, which jobs ran, or how the run ended are about the run, and strata cannot see them.

- `python -m tools audit-run` in the IaC repository reads the run's timeline (stages, jobs, approval waits,
  results), finds the strata manifests whose `pipeline.run_id` is this run, and writes
  `audit/<zone>/<spoke>/runs/<run_id>/_run.json` that links their `execution_id`s.
- A closing pipeline stage with `condition: always()` runs it in its own job, with its own checkout of the audit
  repository, and makes one commit per run. When a strata push landed first, it pulls, rebases and retries.
- The audit repository's README names `runs/` as a second record type: who writes it, its fields, and that it is
  append-only too.
- A dashboard counts runs from `_run.json` and opens the strata records for detail.

This needs no strata change: every manifest already records `pipeline.run_id`. Begin/end commands were rejected:
the CI timeline already has that information, and a begin/end pair breaks when a stage never runs.

### Level 2: extra evidence inside a strata record (later, when needed)

Proposed in this repository. Evidence about one strata command, hashed by its manifest:

```yaml
spec:
  audit:
    attachments:
      - name: e2e-report
        path: reports/junit.xml
        required: false      # true: missing evidence fails the deploy
    measures:
      - name: e2e_failed
        unit: count          # count | seconds | bytes | number
```

- Sources: a `--attach name=path` flag for files from earlier jobs, and a drop folder (`STRATA_AUDIT_ATTACH`,
  `STRATA_AUDIT_MEASURES`, like GitHub's `$GITHUB_OUTPUT`) for script steps and verify checks during the run.
- Manifest: `attachments: [{name, path, sha256, size, media_type, source}]`; `source` says the pipeline stated it,
  strata did not measure it, as with `approved_by`.
- Metrics: declared measures under a prefix (`x.e2e_failed`), sent in `deployment.measured`. Custom dimensions only
  with a declared list of values, so `label_safe` holds.
- Each attachment is searched for the run's secret values and refused on a match (`audit_attachment_secret`), with
  a size limit per file and per run.

Parked: a real case for evidence per strata command has not been named yet. Level 1 covers what has been asked.

## What strata would add

### A. Fixes found on the way

1. **The `environment` dimension is empty for multi-environment deployments.** `_single_environment()`
   ([audit_run.py](../../src/strata/controllers/audit_run.py)) returns an environment only when the deployment
   lists exactly one. Options: take the environment that matches the `layers` segment, or record a list (which is
   not a label-safe dimension).
2. **Empty scopes.** Reported by the IaC repository ("skip or mark empty scopes"); not yet reproduced. Needs the
   example from run 272322 to tell whether it is `restricted.scopes` or something else.

### B. A `run` record kind (later)

The IaC repository asks for `strata audit record <file> --kind run`, so strata does the commit, push and retry, and
`audit status`/`changes` can read the record back. Proposed refinement: strata owns the record's schema instead of
pushing any file.

- `audit status` and `changes` can only read back a record whose shape they know.
- strata pushes nothing it has not read: the file is validated and searched for secret values before the push.
- strata places it, from the same `layers` segments it uses for its own records, so both layouts stay aligned.

## Remaining Work / Open Questions

1. What goes in `_run.json`: the fields, and which of them come from the CI timeline (Azure DevOps first; GitHub
   Actions?).
2. Where it lives: `<segments>/runs/<run_id>/` as proposed, or beside the deployments? A run can touch several
   deployments, so it does not belong under one.
3. Should strata own the schema from the start (a model in strata, used by the IaC tool), so a later
   `audit record --kind run` reads existing records without a migration?
4. Should `deploy status` and the deployment README ignore `runs/`, or link to the run that produced a record?
5. The environment dimension fix (A1): match the layer segment or record a list?
6. Empty scopes (A2): reproduce from run 272322.
7. Level 2: which concrete files and metrics have been asked for? Should missing evidence ever fail a deploy? Should
   custom measures reach integration sinks (OTel, Sentinel) or only the git record?

8. Version locking ([version-locking.md](version-locking.md)) asks for more in the manifest: per version document
   its digest, lock state, lifecycle status and commit. Settle it together with the run record's fields.

## Changelog

- 2026-12-09: Created from two threads: extending strata's own record (attachments, measures) and the IaC
  repository's pipeline run record (`_run.json`). Level 1 first; level 2 parked until a case is named.
