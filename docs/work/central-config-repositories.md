# Per-deployment files in central config repositories — Work

- Status: in-progress — `var_files` released in 2.22.0 ([terraform-var-files.md](../design/terraform-var-files.md));
  Helm values per deployment and the move to parameter sets still open
- Last updated: 2026-12-30

## Overview

Some organisations keep the settings of every deployment in central config repositories, a folder per deployment
(for example `customername/projectname/sequence`). The DevOps architect splits the deployments over several such
repositories by a logical division of their own choosing: a region, a business unit, a platform. The strata solution
(the config repository) and the environment repository stay where they are. The question is how a deployment finds
and uses its own folder in its own central config repository, without a workspace written per folder.

This doc collected the possible answers. The layout works today with assets and `var_files` (see the how-to
below). What stays open is a Helm values file per deployment, and whether to move the values into parameter sets.

## What a deployment's folder holds

One such repository was examined. Its deployment folders hold only values, no Terraform code:

| File or folder           | What it is                                                                      | Who owns it               |
| ------------------------ | ------------------------------------------------------------------------------- | ------------------------- |
| `deployment.tfvars`      | the deployment's own Terraform variables                                        | the deployment's team     |
| `switches.tfvars`        | `enable_*` switches: which parts of the stack Terraform creates                 | the deployment's team     |
| `shared.tfvars`          | network and shared-service settings that tie the deployment to the platform     | the central platform team |
| a chart values folder    | one values file per Helm chart                                                  | the deployment's team     |
| a manifests folder       | Kubernetes manifests the deployment needs beside its charts                     | the deployment's team     |
| a pipeline variables file | service connection, state backend, the deployment's identifiers, location     | the deployment's team     |

The file names here are placeholders for the doc; the real ones differ.

The code is elsewhere: one shared repository holds the Terraform modules and a pipeline template, and each
deployment's pipeline pins a version of it. Each deployment also has its own pipelines in the central config
repository, nearly identical, that pass the folder's paths to that template.

So the code is the same for every deployment and only the values differ. That answers the first question this doc
started with, and it changes which options fit.

## Current Design / Progress

What strata does today, mapped to that layout:

- **The shared code repository is a remote**, pinned to a version. A provisioner's `source_path` points into it.
  One workspace is enough, because the code doesn't vary per deployment.
- **Each central config repository can be a remote too**, in path mode when the pipeline checks it out.
- **An asset can point at a deployment's folder.** An asset's `source_path` takes `{name}` tokens filled from the
  deployment's `spec.properties` at build time, such as `customers/{customer}/{sequence}`, and the properties can
  come from a parameter set. A deployment chooses its central config repository by rebinding the asset slot to that
  repository's asset document. The files land in `build_path/assets/<slot>/`, and Terraform reads them through
  `local.strata_assets`.
- **strata passes the `.tfvars` files to Terraform** with `var_files` on the execution step, in the order listed
  ([terraform-var-files.md](../design/terraform-var-files.md),
  [ADR-0072](../decisions/0072-terraform-var-files-on-the-execution-step.md)).
- **A provisioner's `source_path` is fixed**, and a workspace has no `extends` and no `params`. With the code shared,
  that's no longer a problem.

What works today is written up as a guide:
[How To: Give Each Deployment Its Own Files from a Central Repository](../how-to/per-deployment-files.md).
It was checked end to end on 2026-12-29: two central config repositories, one parameter set per deployment choosing
its repository, and Terraform reading each deployment's own files.

## Mapping each file to strata

| File                    | Where it goes in strata                                                                                 | Works today          |
| ----------------------- | ------------------------------------------------------------------------------------------------------- | -------------------- |
| `deployment.tfvars`     | an asset slot, passed as `-var-file`; or its values in a parameter set                                  | yes                  |
| `switches.tfvars`       | the same; or environment `features`, which already reach Terraform in `strata.auto.tfvars.json`         | yes                  |
| `shared.tfvars`         | an asset slot the central platform team owns; or a parameter set of theirs and provider documents       | yes                  |
| chart values            | a Helm module's `configuration`, per deployment through a parameter set; a values file from an asset is not possible yet | no as a file; yes as values |
| manifests               | a script step that selects the slot and applies `../assets/<slot>/...` with `kubectl apply`             | yes, as a script step |
| pipeline variables      | the deployment and its parameter set: backend key from `${deployment:name}`, service connection as a provider or integration, identifiers and location as values | yes |
| follow-up calls         | a script step after Terraform, or a post-deploy check                                                   | yes, as a script step |
| the pipelines per folder | one pipeline running `strata deploy run <deployment>`                                                  | yes                  |

The `enable_*` switches are the earlier question about running only part of a workspace: here, Terraform decides
inside one root module, so strata doesn't need to skip steps. It only has to pass the switches.

## Passing `.tfvars` files to Terraform: released in 2.22.0

Built as `var_files` on the execution step (Form A), and moved to
[terraform-var-files.md](../design/terraform-var-files.md). Copying the files into the root module as `*.auto.tfvars`
(Form B) was not chosen; [ADR-0072](../decisions/0072-terraform-var-files-on-the-execution-step.md) says why.

## Helm values and manifests

Checked on 2026-12-30 against the code.

- **A Helm step takes its values only from the module's `configuration`.** `prepare_namespace()` writes them to
  `strata-values.yaml`, and `deploy` runs `helm upgrade -f strata-values.yaml [-f -]`, the second document holding
  the secrets on stdin. A local chart's own `values.yaml` stays as the chart's defaults. Nothing passes another values
  file, and a Helm step's `assets` only copies the files. So a deployment's chart values reach Helm as values today:
  the module's `configuration` with `${param:}` or `${var:}` tokens, filled from the deployment's parameter set or
  environment. A values file kept in the central folder can't be used as it is.
- **A values file per deployment would mirror `var_files`:** a `values_files` list of `<slot>/<path>` on the Helm
  module or step, passed as `-f` after `strata-values.yaml` (so the file wins, as a `.tfvars` file does) or before
  it (so strata wins). Which order, and whether it sits on the module (one chart) or the step (many modules), are
  the questions to settle first. Not designed yet.
- **Manifests work today through a script step.** A script step that selects the slot runs in its own folder in the
  build, finds the files at `../assets/<slot>/` (also listed in `strata.auto.json` under `strata.assets`), and runs
  `kubectl apply -f`. It needs `kubectl` and the cluster's context on the agent; strata doesn't set the context for
  a script step as it does for Helm.

## Options

### 1. Tokens in a provisioner's `source_path`

Let `source.source_path` take tokens, resolved per deployment at build time, so each deployment runs its own folder
as code.

- **For this layout: not needed.** The folders hold no code. This would only matter if a team kept a Terraform root
  per deployment.
- **The cost if it were needed:** the lock policy, Checkov, the SBOM, the Terraform projection and `validate` all
  read the provisioner's folder, and each would have to read it per deployment.

### 2. A `strata.yaml` in the deployment's folder, run from there

Make each customer folder a strata solution, and point the pipeline at it.

- **The shared documents.** Bases, providers, environments and policies live in the config repository. A solution
  in the central repository would need to read them, and a document remote works the other way round: the solution
  reads the central repository,
  and a checkout with its own `strata.yaml` is refused (`document_remote_has_manifest`). This needs a new way to
  import another solution's documents.
- **The cost.** One solution becomes many, and `validate`, `graph`, `promote status` and `deploy list` see one
  folder at a time.
- **For this layout:** possible, but the central config repository already works as a document remote for the
  deployments themselves (`discovery.remotes`), which gives the same ownership without splitting the solution.

### 3. Assets, plus `.tfvars` files passed to Terraform

Keep the folders as they are. One asset per central config repository points at the deployment's folder, and strata
passes its `.tfvars` files to Terraform.

```yaml
kind: asset
meta:
  name: central1-files
spec:
  remote: central1
  source_path: "customers/{customer}/{sequence}"
---
# workspace: the shared code, one slot for the customer folder
spec:
  provisioners:
    - name: stack
      tool: terraform
      source: { remote: shared-code, source_path: stack }
  assets:
    - slot: customer
      asset: central1-files
  execution:
    - name: stack
      provisioner: stack
      assets: [customer]
---
# deployment: values from its parameter set; another central config repository rebinds the slot
spec:
  properties:
    customer: ${param:project.customer}
    sequence: ${param:project.sequence}
  assets:
    - slot: customer
      asset: central2-files
```

- **Passing the `.tfvars` files:** built, as `var_files` on the step.
- **Helm values and manifests:** the same asset slot holds them. A script step applies the manifests from it; a
  Helm step can't take a values file from it yet (see "Helm values and manifests" below).
- **What it keeps:** the central config repository stays its owners', with the same files, and moving a deployment to
  strata changes no file in it. The audit record names the central config repository's commit.
- **For this layout: the closest fit**, and it works today.

### 4. Move the values into parameter sets

The strata model: the shared code reads everything from the `strata` variable, and the per-deployment values live in
parameter sets in the config repository (or in the central config repository, read as a document remote).

- **What it gives.** No `.tfvars` and no pipeline variables: one parameter set and one deployment per customer.
  Backend key, service connection, repository and switches all come from strata. `validate` checks them before any run.
- **The cost.** The shared Terraform has to read `var.strata` instead of its own variables, or a thin root maps one
  to the other. The `.tfvars` files are converted once. The central platform team's own file has to stay theirs: a
  parameter set they own, in their repository, read as a document remote.
- **For this layout: the long-term fit**, if the shared code's owners agree to the change.

### 5. The pipeline does it

The pipeline copies the deployment's folder to a fixed path before strata runs.

- **The cost.** strata doesn't know which folder ran, `validate` can't check it, and the logic stays in every
  pipeline. It also still can't pass the `.tfvars` files.
- **For this layout:** a stopgap at most.

## Comparison

| Option                       | Builds in strata              | Central config repository changes | Platform file stays theirs | Checked by `validate` |
| ---------------------------- | ----------------------------- | ----------------------- | -------------------------- | --------------------- |
| 1. Tokens in `source_path`   | wide, and not needed here     | none                    | yes                        | after the work        |
| 2. Solution per folder       | a document import             | a `strata.yaml` each    | yes                        | per folder            |
| 3. Assets and var files      | built: `var_files`            | none                    | yes                        | partly (files exist)  |
| 4. Parameter sets            | none                          | values move or convert  | yes, as their own set      | fully                 |
| 5. Pipeline copy             | none                          | none                    | yes                        | no                    |

Options 3 and 4 can follow each other: start with 3, so nothing in the central config repositories moves, and convert
values to parameter sets one file at a time.

## Remaining Work / Open Questions

- Try `var_files` on a real central config repository: pick one deployment, list its `.tfvars` files in the order
  the current pipeline passes them, run `strata deploy plan`, and compare with the current pipeline's plan. Any
  difference is a missing file, a wrong order, or a value strata also gives (the overlap warning names it).
- `var_files`: whether an entry may be optional (a file only some deployments have). Left out of the first
  version; add it if a real central config repository needs it.
- `strata:values` (strata's own values as a var file, at a chosen place in the list): build it only if files and strata values must live side by side for long. Decide then where
  secrets go.
- A Helm values file per deployment, from an asset (see "Helm values and manifests"): build it only if the values
  can't move into the module's `configuration` through a parameter set.
- Option 4: would the shared code's owners read `var.strata`, or is a thin root module needed per central config
  repository?
- Who owns the per-deployment values after a move: the deployment's team in the central config repository, or the
  config repository?
- The sequence: is each sequence its own deployment with its own state? The example suggests yes (its own backend).

## Changelog

- 2026-12-29: Created from a conversation about central config repositories with per-deployment folders. Five options.
- 2026-12-29: One central config repository examined: the folders hold values only, the code is shared and pinned.
  Added the file mapping, found that strata can't pass a `.tfvars` file, and reworked options 1 and 3 around it.
- 2026-12-29: Linked the how-to that covers what works today.
- 2026-12-29: Added "The missing piece": `var_files` on the step (recommended) or copying into the root, with an
  example to follow and a build checklist.
- 2026-12-29: Precedence corrected: strata also delivers `TF_VAR_<key>`, which every `-var-file` beats. Added the
  overlap warning, the `strata` error, and the four ways to let strata's value win.
- 2026-12-29: Form A chosen. Replaced "Building Form A" with the full design (D1 to D11) and a five-phase
  implementation plan.
- 2026-12-29: Made anonymous: central config repositories split by a division the DevOps architect chooses, no
  names of real repositories, teams, tools or files. Answered the checkout question: a build needs only its own
  central config repository (checked in the how-to's test).
- 2026-12-29: Phase 1 built: the field, its shape rules, and the tool and slot checks in `validate`. The slot
  check moved from the model to `_check_var_files()` so it keeps its code.
- 2026-12-29: Phase 2 built: `controllers/var_files.py` and the checks in `build run`.
- 2026-12-29: Phase 3 built: `deploy` passes the files to Terraform. Checked with real Terraform.
- 2026-12-29: Phase 4 built: `validate` checks the files on disk; `deploy steps` and the audit manifest's stages
  list them.
- 2026-12-29: Phase 5: the design moved to `docs/design/terraform-var-files.md`, with ADR-0072, the workspace,
  asset and how-to docs, and a CHANGELOG entry. This doc keeps the options and what stays open.
- 2026-12-30: `var_files` released in 2.22.0. Checked Helm and manifests: a Helm step takes values only from the
  module's `configuration`, so a values file from an asset is still open; manifests work through a script step.
