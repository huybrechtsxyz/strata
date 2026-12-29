# Terraform variables files are listed on the execution step and passed as `-var-file`

- Status: accepted
- Date: 2026-12-29
- Related: [ADR-0035](0035-unified-terraform-projection.md) (how strata delivers its own values to Terraform),
  [terraform-var-files.md](../design/terraform-var-files.md) (design)

## Context and Problem Statement

Some organisations keep each deployment's settings in central config repositories, a folder per deployment, split
over several repositories by a division the DevOps architect chooses. The folders hold values only: `.tfvars` files,
Helm values, manifests. The Terraform code is shared and pinned, and each deployment's pipeline passes the folder's
`.tfvars` files to it with explicit `-var-file` flags, in a set order.

Assets already bring a deployment's own folder into its build: an asset's path takes `{name}` placeholders filled
per deployment, and a deployment rebinds the slot to its own repository's asset. But the `.tfvars` files couldn't
be used. An asset lands in `build/<deployment>/assets/<slot>/`, not in the root module; Terraform loads a variables
file on its own only from the root and only as `terraform.tfvars` or `*.auto.tfvars`; Terraform code can't parse
HCL; and strata never passed `-var-file`. How should strata give Terraform those files?

## Considered Options

- **A. `var_files` on the execution step.** The step lists `<slot>/<path>` entries; strata passes each as
  `-var-file`, in that order.
- **B. Copy into the root as `*.auto.tfvars`.** The step marks files in a slot to copy into the root module, renamed
  with prefixes (`10-shared.auto.tfvars`) so Terraform's alphabetical loading keeps their order.
- **Convert the files to parameter sets.** No `.tfvars`: the values move into strata and reach Terraform in the
  `strata` variable.
- **Let the pipeline do it.** The pipeline copies the files and passes the flags around strata.

## Decision Outcome

Option A.

- **The list is on the execution step**, not on the provisioner (one provisioner can serve several steps) and not on
  the slot (the order is a fact about the Terraform call, not about where the files come from).
- **Each entry is `<slot>/<relative path>`**, and the slot must be one the step selects. Files come only from assets,
  so a workspace can't pass an arbitrary file from the machine running strata. No wildcards: a glob has no clear
  order.
- **Terraform and OpenTofu steps only.**
- **The files go to every Terraform command that takes variables except applying a saved plan:** `plan`,
  `plan -destroy` and `destroy`. Terraform refuses variables on `apply <plan file>`, and the plan already holds them.
- **Paths are relative to the step's root**, as `local.strata_assets` writes them.
- **Terraform's precedence stands.** A variables file beats both `TF_VAR_<key>` and `strata.auto.tfvars.json`.
  strata doesn't change that; it refuses a file that sets `strata` or `strata_secrets`, and warns when a file sets a
  variable the deployment's environments also give.

Option B was not chosen: the order would live in prefixes strata invents, the build would write into the
provisioner's code folder that Checkov and the lock policy read, and the audit record would have to explain a rename.
Option A matches what the existing pipelines do. Parameter sets stay the long-term fit and need the shared code to
read `var.strata`; option A lets a team move without changing a file in the central repositories, then convert one
key at a time. The pipeline route leaves strata unable to check or record which files ran.

### Consequences

- Good, because a deployment's central folder works as it is: the same files, in the same order the old pipeline
  passed them.
- Good, because `validate`, `build run` and `deploy` check the files are there, and say which slot and asset folder
  they looked in, before Terraform runs.
- Good, because `deploy steps` and the audit manifest list the files each step passed.
- Bad, because a file always wins over strata's value for the same variable. The warning names it, but strata
  cannot make its own value win short of the key leaving the file.
- Bad, because a developer running `terraform plan` by hand in the build folder needs the same flags.
