# Per-deployment files in central config repositories — Work

- Status: in-progress — Form A (`var_files`) designed; phases 1 to 4 of 5 built: the feature works and shows
- Last updated: 2026-12-29

## Overview

Some organisations keep the settings of every deployment in central config repositories, a folder per deployment
(for example `customername/projectname/sequence`). The DevOps architect splits the deployments over several such
repositories by a logical division of their own choosing: a region, a business unit, a platform. The strata solution
(the config repository) and the environment repository stay where they are. The question is how a deployment finds
and uses its own folder in its own central config repository, without a workspace written per folder.

This doc collected the possible answers. Most of the layout works today with assets (see the how-to below). The
missing piece, passing `.tfvars` files to Terraform, is designed in "Design: `var_files`", with an implementation
plan.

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
- **strata can't give Terraform a `.tfvars` file.** `terraform plan` takes a `var_file` argument in
  `integrations/terraform.py`, but nothing passes one. strata writes its own `strata.auto.tfvars.json` and nothing
  else, and Terraform has no function that parses an HCL `.tfvars` file from code. So the `.tfvars` files can't be
  used as they are.
- **A provisioner's `source_path` is fixed**, and a workspace has no `extends` and no `params`. With the code shared,
  that's no longer a problem.

What works today, for settings kept as JSON or YAML, is written up as a guide:
[How To: Give Each Deployment Its Own Files from a Central Repository](../how-to/per-deployment-files.md).
It was checked end to end on 2026-12-29: two central config repositories, one parameter set per deployment choosing
its repository, and Terraform reading each deployment's own files.

## Mapping each file to strata

| File                    | Where it goes in strata                                                                                 | Works today          |
| ----------------------- | ------------------------------------------------------------------------------------------------------- | -------------------- |
| `deployment.tfvars`     | an asset slot, passed as `-var-file`; or its values in a parameter set                                  | no; yes as values    |
| `switches.tfvars`       | the same; or environment `features`, which already reach Terraform in `strata.auto.tfvars.json`         | no; yes as features  |
| `shared.tfvars`         | an asset slot the central platform team owns; or a parameter set of theirs and provider documents       | no; yes as values    |
| chart values            | a Helm module's values per deployment: to check what a Helm step can take from an asset                 | to check             |
| manifests               | a Helm or script step that applies them from an asset slot                                              | to check             |
| pipeline variables      | the deployment and its parameter set: backend key from `${deployment:name}`, service connection as a provider or integration, identifiers and location as values | yes |
| follow-up calls         | a script step after Terraform, or a post-deploy check                                                   | yes, as a script step |
| the pipelines per folder | one pipeline running `strata deploy run <deployment>`                                                  | yes                  |

The `enable_*` switches are the earlier question about running only part of a workspace: here, Terraform decides
inside one root module, so strata doesn't need to skip steps. It only has to pass the switches.

## The missing piece: passing `.tfvars` files to Terraform

Everything in a deployment's folder reaches the build today (see the how-to above). The `.tfvars` files are the one
part Terraform can't use:

- An asset always lands in `build/<deployment>/assets/<slot>/`, never in the Terraform root
  (`build/<deployment>/<source_path>/`). An asset has no `target_path`, and a slot is a plain name.
- Terraform loads a variables file by itself only from the root, and only as `terraform.tfvars` or `*.auto.tfvars`. The
  central files are called `deployment.tfvars`, `switches.tfvars` and so on, and renaming them would break the pipelines
  that use them now.
- strata never passes `-var-file`. `TerraformIntegration.plan()` and `destroy()` in `integrations/terraform.py` take
  one `var_file`, but no caller sets it. Terraform code can't read the files either: it has no function that parses
  HCL.

Two forms would close the gap. Form A is the recommendation.

### Form A (recommended): `var_files` on the execution step

The step lists the files to pass, each as `<slot>/<path inside the asset>`. strata passes them in that order as
`-var-file` to every Terraform command that takes variables.

**What a team writes.** Starting from the how-to's setup (an asset per central config repository, a `deployment_files`
slot, customer and sequence from a parameter set), the only addition is `var_files`:

```yaml
kind: workspace
meta:
  name: stack
spec:
  provisioners:
    - name: stack
      tool: terraform
      source: { remote: shared-code, source_path: stack }
  assets:
    - slot: deployment_files
      asset: central1-files
  execution:
    - name: stack
      provisioner: stack
      resources: [platform]
      assets: [deployment_files]
      var_files:                                  # new: passed in this order, later files win
        - deployment_files/shared.tfvars          # the central platform team's settings
        - deployment_files/deployment.tfvars             # the deployment's own values
        - deployment_files/switches.tfvars       # which parts of the stack are on
```

**What strata runs.** The step's root is `build/<deployment>/stack/`, so each path is written relative to it:

```text
terraform plan -var-file ../assets/deployment_files/shared.tfvars \
               -var-file ../assets/deployment_files/deployment.tfvars \
               -var-file ../assets/deployment_files/switches.tfvars \
               -out stack.tfplan
terraform apply stack.tfplan                      # unchanged: a saved plan already holds the variables
```

| Command                                    | Gets the files                                                  |
| ------------------------------------------ | --------------------------------------------------------------- |
| `deploy plan`, `deploy run --dry-run`      | yes, on `terraform plan`                                        |
| `deploy run`, `deploy apply`               | yes, on `terraform plan`; the apply uses the saved plan         |
| `deploy destroy` (preview and `--force`)   | yes, on `terraform plan -destroy` and `terraform destroy`       |
| `terraform init`, `validate`, `output`, `show` | no: they don't take variables                               |

Terraform refuses a variables file on `apply <plan file>`, which is how `deploy run` applies, so the plan is where
the files must go. `destroy` needs them too: without its variables, a module with required variables can't be
destroyed.

**Precedence.** strata hands Terraform values in two ways, and a `-var-file` beats both. Terraform's order, lowest
first:

| Priority    | Source                                          | What strata puts there                                                                                     |
| ----------- | ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| 1 (lowest)  | `TF_VAR_<name>` environment variables           | every resolved environment variable and secret as `TF_VAR_<key>` (read only when the root module declares it), and `TF_VAR_strata_secrets` |
| 2           | `terraform.tfvars`, `terraform.tfvars.json`     | nothing                                                                                                    |
| 3           | `*.auto.tfvars`, `*.auto.tfvars.json`           | `strata.auto.tfvars.json`: the `strata` variable                                                           |
| 4 (highest) | `-var-file` and `-var`, in command-line order   | the `var_files`, in the order listed                                                                       |

- **No overlap, no question.** The central files set the shared code's own variables (`network`, `enable_cluster`), and
  strata sets `strata`. Each variable has one source.
- **An overlap is silent in Terraform.** A key moved into a strata environment but left in `deployment.tfvars` loses:
  `TF_VAR_location` is ignored and the plan keeps the file's value. The same holds for a secret delivered as
  `TF_VAR_<key>`. strata warns about it (see the rules).
- **A file that sets `strata` or `strata_secrets`** would replace strata's whole payload or its secrets. strata
  refuses it.

**The rules.**

- `var_files` is allowed only on a step whose provisioner's tool is `terraform` or `opentofu`
  (`var_files_unsupported_tool`).
- Each entry starts with a slot the step selects in its own `assets` (`var_files_slot_not_selected`). A slot is
  the only source, so a step can't pass an arbitrary file from the machine running strata.
- The rest is a relative path inside the asset, without `..` and without wildcards. Order matters, so a glob,
  which has no clear order, isn't allowed.
- `build run` checks each file exists after the asset is copied (`var_file_missing`), naming the file, the slot and
  the asset folder it looked in. `validate` can't, when the asset's path has placeholders.
- After the copy, `build run` reads each file's top-level keys (it is HCL; strata already parses HCL with
  `python-hcl2`, in `utils/hcl.py`) and checks them against what strata delivers:
  - A file that sets `strata` or `strata_secrets` is an error (`var_file_sets_strata`).
  - A file that sets a variable strata also delivers as `TF_VAR_<key>` (a variable or secret of the deployment's
    environments that the root module declares) is a warning (`var_file_overrides_strata_value`). It names the file, the
    key and the environment that declares it, and says the file's value is the one Terraform uses: "Step 'stack':
    deployment.tfvars sets 'location', which environment 'prd' also gives. Terraform uses the file's value; remove
    'location' from deployment.tfvars to use strata's."
  - A file that isn't valid HCL is an error (`var_file_unreadable`), rather than leaving Terraform to fail later.
- `validate` runs the file checks too (missing, unreadable, sets `strata`) when the asset's path has no
  placeholders and the repository is on disk. With placeholders, it can't know the folder, and `build run` is the
  first check. The overlap warning needs a deployment, so it is a `build run` check only (D7 below).
- The audit record lists the files passed, in order, with the asset and commit they came from.

**When strata's value must win.** The warning says how to fix an overlap; there are four ways, the first the one to
use:

1. **Remove the key from the file**, in the same change that adds it to strata. One source per variable, and the
   warning goes away. This is how a migration from the files to strata goes, one key at a time.
2. **An override file last in `var_files`.** Put a small file in another asset (or the same folder) and list it last:
   it wins over the files before it. It works today once `var_files` exists, but the value lives in a file again,
   not in strata, and the warning still fires for the first file. Useful as a stopgap, for one deployment.
3. **strata's values as a var file, at a chosen place in the list.** A reserved entry, such as `strata:values`,
   tells strata to write the step's resolved non-secret values to a JSON var file and pass it at that position.
   Listed last, strata wins:

   ```yaml
   var_files:
     - deployment_files/shared.tfvars
     - deployment_files/deployment.tfvars
     - strata:values                   # strata's own variables, after the files
   ```

   Secrets can't follow without being written to disk. They could go in a file outside the build tree that only
   the deploying user can read, removed after the run, as an Ansible step's secrets already are; or they stay as
   `TF_VAR_<key>` and keep losing to a file. Not part of Form A; only worth building if teams keep files and strata
   values side by side for long.
4. **`-var key=value` from strata.** Beats a file listed before it, but puts the value on the command line, where
   any process listing shows it. strata never does this for a secret, and there's no reason to start for plain
   values.

**Following it end to end** (once built):

1. Keep the central config repository as it is. Declare it as a remote in `strata.yaml`.
2. Write one asset per central config repository, `source_path: "customers/{customer}/{sequence}"`.
3. In the workspace: point the provisioner at the shared code, declare the slot, select it on the step, and list
   the `.tfvars` files in `var_files`, in the order the current pipeline passes them.
4. Write one parameter set per deployment (customer, sequence as a quoted string, repository) and one deployment that
   names it and extends the shared base.
5. Run `strata build run <deployment>`: it copies the folder and checks every listed file is there.
6. Run `strata deploy plan <deployment>`, then compare the plan with one from the current pipeline for the same
   deployment. They should match.

### Form B: copy the files into the root as `*.auto.tfvars`

The step marks a slot to be copied into the Terraform root, and strata renames each `.tfvars` file so Terraform
loads it by itself:

```yaml
execution:
  - name: stack
    provisioner: stack
    assets:
      - slot: deployment_files
        into_root: [shared.tfvars, deployment.tfvars, switches.tfvars]
```

strata would write `10-shared.auto.tfvars`, `20-deployment.auto.tfvars` and `30-switches.auto.tfvars` into
`build/<deployment>/stack/`. Terraform loads `*.auto.tfvars` files in alphabetical order, so the order has to live
in made-up prefixes.

- **For:** no change to how strata calls Terraform, and a developer running `terraform plan` by hand in the build
  folder gets the same variables.
- **Against:** the order depends on file names; the build writes files into the provisioner's code folder, which
  Checkov and the lock policy also read; and the audit record has to explain a rename.

### Why Form A

| Question                                 | Form A: `var_files`             | Form B: copy into the root          |
| ---------------------------------------- | ------------------------------- | ----------------------------------- |
| Order                                    | as written                      | prefixes strata invents             |
| Matches the current pipeline             | yes: its explicit `-var-file`s  | no                                  |
| Changes the build folder                 | no                              | yes, files in the code folder       |
| Plumbing that exists                     | `var_file` in `terraform.py`    | none                                |
| A hand-run `terraform plan` in the build | needs the flags                 | works as is                         |

## Design: `var_files` (Form A)

Form A is chosen. This section is the design to build from; "Implementation plan" below orders the work.

### Decisions

**D1. The field lives on the execution step.** `spec.execution[].var_files`, a list. Not on the provisioner: one
provisioner can serve several steps, and which files a step needs is part of what that step runs. Not on the asset
slot: the order of the files is a fact about the Terraform call, not about where files come from.

**D2. Each entry is `<slot>/<path inside the asset>`.**

- The first segment is a slot the same step selects in its `assets`. Files come only from assets, so a workspace
  can't pass an arbitrary file from the machine that runs strata.
- The rest is a relative path inside the asset's copied folder: no `..`, no absolute path, no wildcard, no empty
  segment. A glob has no clear order, and order is the point of the list.
- An entry may appear only once.
- Several slots may feed one list, in any order (`platform/shared.tfvars`, then `deployment_files/deployment.tfvars`).

**D3. Terraform and OpenTofu only.** A step whose provisioner's tool isn't `terraform` or `opentofu` can't set it.
These are the two tools strata gives `TF_VAR_` values and a `strata.auto.tfvars.json`
(`Integration.ENV_VAR_PREFIX`).

**D4. Which commands get the files.**

| strata command                         | Terraform command                  | Gets the files |
| -------------------------------------- | ---------------------------------- | -------------- |
| `deploy plan`, `deploy run --dry-run`  | `plan -out <step>.tfplan`          | yes            |
| `deploy run`                           | `plan -out <step>.tfplan`          | yes            |
| `deploy run`, `deploy apply`           | `apply <step>.tfplan`              | no             |
| `deploy destroy` (preview)             | `plan -destroy`                    | yes            |
| `deploy destroy --force`               | `destroy`                          | yes            |
| any                                    | `init`, `validate`, `output`, `show` | no           |

Terraform refuses variables on `apply <plan file>`, and the saved plan already holds them. `deploy apply` in a
pipeline applies the plan `deploy plan` made, with the files that plan saw.

**D5. Paths are passed relative to the step's root.** strata runs Terraform in the step's root
(`build/<deployment>/<source_path>/`), so an entry `deployment_files/deployment.tfvars` becomes
`-var-file ../assets/deployment_files/deployment.tfvars`, the same relative form `local.strata_assets` uses. Nothing in
the plan or the logs depends on where the build folder is.

**D6. Precedence is Terraform's.** strata delivers values at priority 1 (`TF_VAR_<key>`) and 3
(`strata.auto.tfvars.json`); every `-var-file` is at priority 4, later files winning (table in "Precedence" above).
strata adds nothing to change that. It reports the overlaps instead (D7).

**D7. Checks, where each runs.**

| Code                               | Severity | Raised when                                                                                                   | `validate`                          | `build run` | `deploy *` |
| ---------------------------------- | -------- | ------------------------------------------------------------------------------------------------------------- | ----------------------------------- | ----------- | ---------- |
| (schema)                           | error    | an entry isn't `<slot>/<relative path>`, has `..`, a wildcard, or appears twice                              | yes                                 | yes         | yes        |
| `var_files_unsupported_tool`       | error    | the step's provisioner isn't Terraform or OpenTofu                                                            | yes                                 | yes         | yes        |
| `var_files_slot_not_selected`      | error    | an entry's slot isn't in the step's `assets`                                                                  | yes                                 | yes         | yes        |
| `var_file_missing`                 | error    | the file isn't in the copied asset                                                                            | when the asset path is plain and on disk | yes    | yes, before `plan` |
| `var_file_unreadable`              | error    | the file isn't valid HCL                                                                                      | same                                | yes         | no         |
| `var_file_sets_strata`             | error    | the file sets `strata` or `strata_secrets`                                                                    | same                                | yes         | no         |
| `var_file_overrides_strata_value`  | warning  | the file sets a variable the root module declares and the deployment's environments also give (`TF_VAR_<key>`) | no: needs the deployment          | yes         | no         |

- `deploy *` re-checks only that the files exist: the build may be old or copied, and Terraform's own error for a
  missing var file doesn't name the slot.
- The overlap warning compares three sets: the file's top-level keys (parsed with `utils/hcl.py`), the root module's
  declared variables (`read_declared_variables()` in `utils/terraform_outputs.py`, the reader the secrets record
  already uses), and the keys of the deployment's merged environments (`merge_environment_models()`: variables,
  secrets and features). A key in all three is reported once per file, naming the environment that gives it.
- Two `var_files` that set the same key are not reported: a later file overriding an earlier one is how a team
  layers them (platform settings, then the deployment's own).

**D8. Messages.** Each names the step, the entry as written, and the fix:

```text
error    Step 'stack': var_files entry 'deployment_files/deployment.tfvars' is not in asset slot 'deployment_files'
         (looked in build/acme-001/assets/deployment_files, copied from asset 'central1-files'). [var_file_missing]
error    Step 'stack': var_files entry 'customer/deployment.tfvars' names slot 'customer', which this step does not
         select. Add it to the step's assets. [var_files_slot_not_selected]
warning  Step 'stack': deployment_files/deployment.tfvars sets 'location', which environment 'prd' also gives.
         Terraform uses the file's value; remove 'location' from the file to use strata's.
         [var_file_overrides_strata_value]
```

**D9. Visible where a step is shown.**

- `strata deploy steps` lists a step's `var_files` (text and JSON).
- The audit manifest's stage record gets `var_files`: the entries as written, in order. The commit each came from is
  already recorded under the asset's remote.
- The `--follow` log of a plan shows the full Terraform command, as it does today.

**D10. Out of scope.** `strata:values` (strata's own values as a var file), optional entries, globs, Form B,
and var files for other tools.

**D11. `.tfvars.json` too.** Terraform reads a var file ending in `.json` as JSON. strata does the same for its
checks: an entry ending in `.json` is parsed with `json`, any other with `utils/hcl.py`.

### Implementation plan

Five phases, each one a commit that passes the full suite. Phases 1 to 3 make the feature work; 4 and 5 finish it.

**Phase 1: the field and `validate`** (done 2026-12-29)

- `models/provisioning_model.py`: `var_files: list[str] | None` on `ProvisioningStepModel`, with a description and
  a `schema_rules` line. A field validator for D2's shape (`_var_file_entry_problem()`): a slot segment that is a
  valid `PlatformName`, a relative path with `/`, no `..`, `.` or empty segment, no wildcard (`*`, `?`, `[`, `]`), no
  duplicate. Every bad entry is reported at once.
- `controllers/semantic_checks.py`: `_check_var_files(workspace)`, registered beside `_check_ansible_provisioners()`:
  `var_files_unsupported_tool` for a step whose provisioner's tool is neither `terraform` nor `opentofu`, and
  `var_files_slot_not_selected` for an entry whose slot the step's `assets` doesn't list. The slot check was planned
  in the model validator; it moved here because a model error carries no diagnostic code, and D7 gives it one.
- Tests: `tests/strata/models/test_models_var_files.py` (each shape rule, order kept, two dots in a name allowed);
  `tests/strata/controllers/test_semantic_checks_var_files.py` (Terraform and OpenTofu clean, Helm, Ansible and
  script refused, the slot rule and its location).
- Checked through the CLI: `strata validate` passes a valid list, reports a wildcard as a schema error and an
  unselected slot as `var_files_slot_not_selected`.

**Phase 2: the build checks** (done 2026-12-29)

- New `controllers/var_files.py`, the rules build and deploy share:
  - `var_file_paths(step, build_path, step_root) -> list[VarFile]`: each entry placed under
    `build_path/assets/<slot>/` and written relative to the step root (D5), in order.
  - `environment_key_origins(environments)`: each variable, secret and feature key and the last environment that
    gives it, as `merge_environment_models()` merges them.
  - `var_file_keys(path)`: the variables a file sets. JSON for a `.json` name, HCL otherwise (D11). The HCL parser
    adds keys of its own (`__comments__` for a file with a comment), which are skipped.
  - `check_var_files(step_name, files, *, assets, declared_variables, environment_keys, contents=True)`:
    `var_file_missing`, `var_file_unreadable`, `var_file_sets_strata`, and `var_file_overrides_strata_value` when
    both `declared_variables` and `environment_keys` are given. `contents=False` checks only that the files are
    there, for deploy.
- `controllers/build_controller.py`: in the step loop, after `integration.prepare()`, for a step with `var_files`.
  The declared variables come from `read_declared_variables(source_path)`, the asset names from
  `graph.resolved_assets`. Errors fail the build; the build goes on to report the rest.
- Tests: `tests/strata/controllers/test_var_files.py`: paths and their order, a nested root, origins, JSON and HCL
  keys, comments, empty and invalid files, each code, the overlap for a variable and a secret, none for an undeclared
  key or two layered files, `contents=False`, and three `build run` cases end to end.
- Checked through the CLI on the scratch solution: a clean file, an overlap with environment `prd` (and none for a
  key the root module doesn't declare), a file that sets `strata`, broken HCL, and a missing file.

**Phase 3: pass the files to Terraform** (done 2026-12-29)

- `integrations/terraform.py`: `plan()`, `plan_destroy()`, `deploy()` and `destroy()` take `var_files: Sequence[str]`
  instead of the unused `var_file: str | None`, one `-var-file` per entry, in order. `deploy()` with a plan file
  still passes no variables. `OpenTofuIntegration` inherits it.
- `controllers/deploy_controller.py`: before `init`, a step with `var_files` gets its list from `var_file_paths()`,
  relative to the step's root, and `check_var_files(contents=False)` stops the step (`var_file_missing`) if a file
  is gone. A step whose integration isn't Terraform-family stops with `var_files_unsupported_tool`, since `deploy`
  doesn't run `validate`. The list goes to `plan_or_warn()` and to `_destroy_step()`, which passes it to
  `plan_destroy()` and `destroy()`. It is passed only when there are files, so no other tool sees the argument.
  Applying a saved plan (`deploy apply`) skips the check: the plan already holds the variables.
- Tests: `tests/strata/integrations/test_integrations_terraform.py` (order on `plan`, `plan_destroy`, `destroy`;
  none on a saved-plan apply) and `tests/strata/controllers/test_deploy_var_files.py` (Terraform and OpenTofu,
  `deploy run`, `--dry-run`, `deploy apply` with the saved plan and the file gone, the destroy preview and
  `--force`, the paths reaching the files from the step root, a deployment that rebinds the slot, a missing file
  stopping the step before any command).
- Checked with real Terraform on the scratch solution: `strata deploy plan` for two deployments in two central
  config repositories planned `vm_size = "z1"` and `vm_size = "z2"`, each from its own `.tfvars` file.

**Phase 4: `validate` on disk, and visibility** (done 2026-12-29)

- `controllers/source_path_checks.py`: `_check_var_files_on_disk()` runs `check_var_files()` (contents, no overlap
  check) on each entry of each step, for every asset its slot can hold: the workspace's default and each
  deployment's rebinding. An asset whose `source_path` has placeholders, or whose repository folder isn't on disk,
  is skipped, as the other source path checks do. Findings sit at `spec.execution.N.var_files.M`: errors once the
  workspace is built, warnings before.
- `controllers/deployment_steps.py`: `var_files` on each `StepRow`; `deploy steps --output json` lists it, and the
  text output prints it under the step with `--verbose`.
- `models/audit_manifest_model.py`: `var_files` on `ManifestStageModel`, the entries as the workspace lists them.
  `deploy run` records them through `StageLog.record_var_files()` when the step runs; a step without them leaves
  the field out. `docs/design/audit-trail.md` lists the field.
- Tests: `tests/strata/controllers/test_source_path_checks_var_files.py` (clean, missing, sets `strata`,
  unreadable, placeholders skipped, a rebinding checked, an unbuilt workspace only warned),
  `test_deployment_steps.py` (the key set) and `test_deploy_var_files.py` (`deploy steps`, the manifest stage).

**Phase 5: docs and the release note**

- `docs/config/workspace.md`: the field, its rules and the precedence table.
- `docs/config/asset.md`: a short "Passing `.tfvars` files" section pointing to it.
- `docs/how-to/per-deployment-files.md`: replace the `.tfvars` limit with a step that uses `var_files`.
- A new ADR (next free number) recording D1 to D6 and why Form B was not chosen.
- `.github/CHANGELOG.md`: an "Added" entry under Unreleased.
- This work doc: move the design to `docs/design/terraform-var-files.md` and keep only what stays open here.

**Trying it on a real central config repository** (after phase 3): pick one deployment, list its three `.tfvars` files
in the order the current pipeline passes them, run `strata deploy plan`, and compare the plan with one from the current
pipeline for the same deployment. Any difference is either a missing file, a wrong order, or a value strata also gives
(the overlap warning names it).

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

- **What's missing:** passing the `.tfvars` files to Terraform. See "The missing piece" above: `var_files` on
  the step (Form A).
- **Helm values and manifests:** the same asset slot holds them. Whether a Helm step can take a values file from an
  asset, and how manifests get applied, needs checking.
- **What it keeps:** the central config repository stays its owners', with the same files, and moving a deployment to
  strata changes no file in it. The audit record names the central config repository's commit.
- **For this layout: the closest fit**, with one small feature to build.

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
| 3. Assets and var files      | small: `var_files`            | none                    | yes                        | partly (files exist)  |
| 4. Parameter sets            | none                          | values move or convert  | yes, as their own set      | fully                 |
| 5. Pipeline copy             | none                          | none                    | yes                        | no                    |

Options 3 and 4 can follow each other: start with 3, so nothing in the central config repositories moves, and convert
values to parameter sets one file at a time.

## Remaining Work / Open Questions

- `var_files`: whether an entry may be optional (a file only some deployments have). Left out of the first
  version (D10); add it if a real central config repository needs it.
- `strata:values`: build it only if files and strata values must live side by side for long. Decide then where
  secrets go.
- What a Helm step can take from an asset: a values file per chart? And how the manifests folder gets applied.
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
