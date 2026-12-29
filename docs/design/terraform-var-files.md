# Terraform Variables Files (`var_files`) — Design

- Status: current
- Last updated: 2026-12-29

## Overview

A Terraform or OpenTofu execution step can list `.tfvars` files that strata passes to Terraform as `-var-file`, in
the order listed. The files come from the step's asset slots, so a workspace that serves many deployments gets each
deployment's own files: the slot holds whichever asset the deployment binds, and the asset's path can hold `{name}`
placeholders filled per deployment.

It exists for teams that keep a folder of `.tfvars` files per deployment in a central config repository, and a
pipeline that passes them with explicit `-var-file` flags. Terraform loads a variables file on its own only from the
root module and only as `terraform.tfvars` or `*.auto.tfvars`, and Terraform code can't parse HCL, so without
`var_files` those files couldn't be used as they are. The guide is
[per-deployment-files.md](../how-to/per-deployment-files.md); the reference is the "Terraform variables files"
section of [workspace.md](../config/workspace.md#terraform-variables-files).

## Current Design

### The field

```yaml
execution:
  - name: stack
    provisioner: stack
    resources: [platform]
    assets: [platform, deployment_files]
    var_files:                                # passed in this order; later files win
      - platform/shared.tfvars
      - deployment_files/deployment.tfvars
      - deployment_files/switches.tfvars
```

- **D1. It lives on the execution step**, `spec.execution[].var_files`. Not on the provisioner: one provisioner can
  serve several steps, and which files a step needs is part of what that step runs. Not on the asset slot: the order
  of the files is a fact about the Terraform call, not about where the files come from.
- **D2. Each entry is `<slot>/<path inside the asset>`.** The slot is one the same step selects in its `assets`, so
  files come only from assets and a workspace can't pass an arbitrary file from the machine running strata. The path
  is relative: no `..`, `.` or empty segment, no absolute path, no backslash, no wildcard (`*`, `?`, `[`, `]`), since
  a glob has no clear order and order is the point of the list. An entry appears once. Several slots may feed one
  list, in any order.
- **D3. Terraform and OpenTofu only**, the two tools strata gives `TF_VAR_` values and a `strata.auto.tfvars.json`.
- **D11. `.tfvars.json` too.** Terraform reads a file ending in `.json` as JSON; strata's checks do the same, and
  parse any other file as HCL (`utils/hcl.py`).

The model's field validator (`_var_file_entry_problem()` in `models/provisioning_model.py`) checks D2's shape and
reports every bad entry at once. `_check_var_files()` in `controllers/semantic_checks.py` checks the tool and the slot,
so those findings carry a code.

### Which Terraform commands get the files

**D4.**

| strata command                         | Terraform command                    | Gets the files |
| -------------------------------------- | ------------------------------------ | -------------- |
| `deploy plan`, `deploy run --dry-run`  | `plan -out <step>.tfplan`            | yes            |
| `deploy run`                           | `plan -out <step>.tfplan`            | yes            |
| `deploy run`, `deploy apply`           | `apply <step>.tfplan`                | no             |
| `deploy destroy` (preview)             | `plan -destroy`                      | yes            |
| `deploy destroy --force`               | `destroy`                            | yes            |
| any                                    | `init`, `validate`, `output`, `show` | no             |

Terraform refuses variables on `apply <plan file>`, and the saved plan already holds them: `deploy apply` in a
pipeline applies the plan `deploy plan` made, with the files that plan saw. `destroy` needs them, or a module with
required variables can't be destroyed.

`TerraformIntegration.plan()`, `plan_destroy()`, `deploy()` and `destroy()` take `var_files: Sequence[str]` and give
one `-var-file` per entry; `OpenTofuIntegration` inherits them. `deploy_controller.py` passes the argument only when
the step has files, so no other tool sees it.

**D5. Paths are relative to the step's root.** strata runs Terraform in `build/<deployment>/<source_path>/`, so the
entry `deployment_files/deployment.tfvars` becomes `-var-file ../assets/deployment_files/deployment.tfvars`, the same
relative form `local.strata_assets` uses. Nothing in the plan or the logs depends on where the build folder is.
`var_file_paths()` in `controllers/var_files.py` makes the list.

### Precedence

**D6. Precedence is Terraform's.** Lowest first:

| Priority    | Source                                        | What strata puts there                                                              |
| ----------- | --------------------------------------------- | ----------------------------------------------------------------------------------- |
| 1 (lowest)  | `TF_VAR_<name>` environment variables         | each resolved environment variable, secret and feature as `TF_VAR_<key>`, and `TF_VAR_strata_secrets` |
| 2           | `terraform.tfvars`, `terraform.tfvars.json`   | nothing                                                                             |
| 3           | `*.auto.tfvars`, `*.auto.tfvars.json`         | `strata.auto.tfvars.json`: the `strata` variable                                    |
| 4 (highest) | `-var-file` and `-var`, in command-line order | the `var_files`, in the order listed                                                |

Every variables file beats what strata delivers. strata adds nothing to change that, and reports the overlaps instead.
A file that sets `strata` or `strata_secrets` would replace strata's whole payload or its secrets, so it is refused.
Two files that set the same key are not reported: a later file overriding an earlier one is how a team layers them.

When strata's value must win, the fix is to remove the key from the file, in the same change that adds it to strata.
A small override file listed last also works, as a stopgap for one deployment.

### Checks

**D7.**

| Code                               | Severity | Raised when                                                                                                     | `validate`                                       | `build run` | `deploy *`          |
| ---------------------------------- | -------- | --------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ | ----------- | ------------------- |
| (schema)                           | error    | an entry breaks D2's shape or appears twice                                                                     | yes                                              | yes         | yes                 |
| `var_files_unsupported_tool`       | error    | the step's provisioner isn't Terraform or OpenTofu                                                              | yes                                              | yes         | yes                 |
| `var_files_slot_not_selected`      | error    | an entry's slot isn't in the step's `assets`                                                                    | yes                                              | yes         | yes                 |
| `var_file_missing`                 | error    | the file isn't in the copied asset                                                                              | when the asset path has no placeholders and is on disk | yes   | yes, before `init`  |
| `var_file_unreadable`              | error    | the file isn't valid HCL or JSON, or isn't a map of variables                                                   | same                                             | yes         | no                  |
| `var_file_sets_strata`             | error    | the file sets `strata` or `strata_secrets`                                                                      | same                                             | yes         | no                  |
| `var_file_overrides_strata_value`  | warning  | the file sets a variable the root module declares and the deployment's environments also give (`TF_VAR_<key>`) | no: needs a deployment                           | yes         | no                  |

- `check_var_files()` in `controllers/var_files.py` holds the file checks, shared by the three commands.
- **`validate`** (`_check_var_files_on_disk()` in `controllers/source_path_checks.py`) checks every asset the slot
  can hold: the workspace's default and each deployment's rebinding. An asset path with placeholders, or a repository
  not on disk, is skipped. Its findings are errors once the workspace is built and warnings before, as the other
  source path checks are.
- **`build run`** checks after `integration.prepare()`, once the assets are copied. The overlap compares three sets:
  the file's top-level keys, the root module's declared variables (`read_declared_variables()`), and the keys of the
  deployment's environments (`environment_key_origins()`, the last environment that gives a key named). Keys the HCL
  parser adds itself (`__comments__`) are skipped.
- **`deploy *`** re-checks only that the files are there: the build may be old or copied, and Terraform's own error
  for a missing file doesn't name the slot. `deploy apply` skips it, since the saved plan holds the variables. A step
  whose integration isn't Terraform-family stops with `var_files_unsupported_tool` before any command.

**D8. Messages** name the step, the entry and the fix:

```text
error    Step 'stack': var_files entry 'deployment_files/deployment.tfvars' is not in asset slot 'deployment_files'
         (looked in build/acme-001/assets/deployment_files, copied from asset 'central1-files'). Check the file name,
         and that the asset's folder holds it. [var_file_missing]
warning  Step 'stack': deployment_files/deployment.tfvars sets 'location', which environment 'prd' also gives.
         Terraform uses the file's value; remove 'location' from the file to use strata's.
         [var_file_overrides_strata_value]
```

### Where the files show

**D9.**

- `strata deploy steps` lists a step's `var_files`: in the JSON output, and under the step with `--verbose`.
- The audit manifest's stage record has `var_files`, the entries as the workspace lists them, in order
  (`StageLog.record_var_files()`). The commit each file came from is recorded under its asset's remote in
  `resolved.yaml`.
- The `--follow` log of a plan shows the full Terraform command.

### Out of scope

**D10.** Optional entries (a file only some deployments have), globs, var files for other tools, copying the files
into the root as `*.auto.tfvars` (see ADR-0072), and a reserved entry such as `strata:values` that would write
strata's own values as a var file at a chosen place in the list, so strata's values could win over a file. That last
one is worth building only if teams keep files and strata values side by side for long; secrets would then need a
file outside the build tree, as an Ansible step's secrets already have.

## Related Decisions

- [ADR-0072](../decisions/0072-terraform-var-files-on-the-execution-step.md) — `var_files` on the execution step,
  passed as `-var-file`, rather than copying the files into the root module.
- [ADR-0035](../decisions/0035-unified-terraform-projection.md) — the `strata.auto.tfvars.json` and
  `TF_VAR_strata_secrets` delivery the precedence table starts from.

## History

- Built for central config repositories that hold a folder of `.tfvars` files per deployment, split over several
  repositories by a division the DevOps architect chooses. One such repository was examined: the folders hold
  values only, the code is shared and pinned, and each deployment's pipeline passes the files with `-var-file`.
- The first precedence table missed that strata also delivers `TF_VAR_<key>` for every resolved environment value,
  which every `-var-file` beats. That is why the overlap warning exists.
- The slot check was planned in the model validator; it moved to `semantic_checks.py` because a model error carries
  no diagnostic code.
- Checked with real Terraform: `strata deploy plan` for two deployments in two central config repositories planned
  each one's own value from its own `.tfvars` file.
