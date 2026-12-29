# How To: Give Each Deployment Its Own Files from a Central Repository

Some teams keep the settings of every deployment in one central repository, a folder per deployment:

```text
platform-central/
  customers/
    acme/
      001/
        settings.json
        values.yaml
      002/
        ...
```

The code that uses those files is the same for every deployment. This guide brings each deployment's own folder into
its build, so one workspace serves them all and the central repository stays as it is. It ends with several central
repositories, each holding one part of the deployments, split by whatever division the team chose (a region, a
business unit, a platform).

The building block is an [`asset`](../config/asset.md): a set of files strata copies into the build. Its path can
hold `{name}` placeholders, filled per deployment.

## 1. Declare the central repository

Name it once, in `strata.yaml`. Path mode is the usual choice in a pipeline: the pipeline checks the repository out
beside the solution, and strata reads it there.

```yaml
spec:
  remotes:
    - name: central1
      type: git
      url: https://git.example.com/platform/central1.git
      path: ../central1          # where the pipeline (or you) checked it out
```

To have strata clone it instead, give `reference: <tag or branch>` in place of `path`. See
[solution.md](../config/solution.md#a-repository-your-pipeline-checked-out).

## 2. Point an asset at the deployment's folder

```yaml
apiVersion: strata.huybrechts.xyz/v2
kind: asset
meta:
  name: central1-files
spec:
  remote: central1
  source_path: "customers/{customer}/{sequence}"
```

`build run` fills `{customer}` and `{sequence}` from the deployment's `spec.properties` (merged from the workspace,
the environments and the deployment, the deployment winning). Each must be a string or a number.

## 3. Give the workspace a slot for it

The workspace declares a slot with a default asset, and the step that needs the files selects the slot:

```yaml
kind: workspace
meta:
  name: stack
spec:
  provisioners:
    - name: stack
      tool: terraform
      source: { remote: shared-iac, source_path: stack }   # the shared code
  assets:
    - slot: deployment_files
      asset: central1-files
  execution:
    - name: stack
      provisioner: stack
      resources: [platform]
      assets: [deployment_files]
```

The files land in `build/<deployment>/assets/deployment_files/`, whichever asset fills the slot.

## 4. Tell each deployment which folder is its own

Put the values that pick the folder in a [parameter set](../config/parameterset.md), one per deployment, and let a
shared base turn them into properties:

```yaml
kind: parameterset
meta:
  name: acme-001
spec:
  values:
    customer: acme
    sequence: "001"
---
kind: deployment
meta:
  name: customer-base
spec:
  partial: true
  workspace: stack
  environments: [prd]
  properties:
    customer: ${param:project.customer}
    sequence: ${param:project.sequence}
---
kind: deployment
meta:
  name: acme-001
  params: { project: acme-001 }
spec:
  extends: customer-base
```

Quote a sequence with leading zeros. YAML reads `sequence: 001` as the number 1, and the build then looks for
`customers/acme/1`.

Writing the properties straight into each deployment works too; the parameter set keeps every deployment's values
in one place, next to the others it may need (a subscription, a region).

## 5. One central repository per division

When each division has its own repository, declare each one as a remote and give each one an asset:

```yaml
kind: asset
meta:
  name: central2-files
spec:
  remote: central2
  source_path: "customers/{customer}/{sequence}"
```

Then let the parameter set choose the repository, and the base bind the slot to that repository's asset:

```yaml
kind: parameterset
meta:
  name: acme-002
spec:
  values:
    customer: acme
    sequence: "002"
    repository: central2
---
kind: deployment
meta:
  name: customer-base
spec:
  partial: true
  workspace: stack
  environments: [prd]
  properties:
    customer: ${param:project.customer}
    sequence: ${param:project.sequence}
  assets:
    - slot: deployment_files
      asset: ${param:project.repository}-files
```

A pipeline that builds one deployment only needs that deployment's central repository checked out. A central
repository that is missing fails the build of a deployment that uses it, naming the remote and the folder it looked
in.

## 6. Read the files from Terraform

strata generates `local.strata_assets` in the root module. Each slot has `dir` and `files`, with paths relative to
the root module:

```hcl
locals {
  deployment = local.strata_assets.deployment_files
  settings   = jsondecode(file(local.deployment.files["settings.json"]))
  values     = yamldecode(file(local.deployment.files["values.yaml"]))
}

resource "azurerm_linux_virtual_machine" "app" {
  size = local.settings.vm_size
  # ...
}
```

`fileset(local.deployment.dir, "**/*.yaml")` lists a whole folder. The same code reads every deployment's
files; only the folder strata copied in differs. See [asset.md](../config/asset.md#from-terraform).

## 7. Pass `.tfvars` files to Terraform

When the folder holds `.tfvars` files, as the current pipeline passes them with `-var-file`, list them on the step
in the same order:

```yaml
  execution:
    - name: stack
      provisioner: stack
      resources: [platform]
      assets: [deployment_files]
      var_files:                                   # later files win
        - deployment_files/shared.tfvars
        - deployment_files/deployment.tfvars
        - deployment_files/switches.tfvars
```

strata passes them to `terraform plan`, `plan -destroy` and `destroy` as
`-var-file ../assets/deployment_files/shared.tfvars` and so on. Nothing in the central repository changes.

A variables file wins over every value strata gives Terraform. If a file sets a variable the deployment's
environment also gives, `build run` warns and names both; remove the key from the file to use strata's. A file that
sets `strata` itself is an error. See [workspace.md](../config/workspace.md#terraform-variables-files).

## 8. Check it

```bash
strata validate
strata build run acme-001
```

`build run` reports which asset filled the slot:

```text
  > materialised asset 'central1-files' into slot 'deployment_files' at .../build/acme-001/assets/deployment_files
```

With `var_files`, it also checks each listed file is in the folder, can be read, and doesn't set `strata`. A missing
file names the slot and the asset it looked in. `strata deploy plan acme-001` then shows the plan; compare it with
one from the current pipeline for the same deployment.

- **A missing folder fails the build**, not `validate`. `validate` can't fill the placeholders, so it checks only an
  asset path without them. The error names the path it looked for:

  ```text
  error: Asset slot 'deployment_files': Asset 'central2-files': path 'customers/acme/009' does not exist under '.../central2'.
  ```

- **The build records which commit it took.** `build/<deployment>/resolved.yaml` lists the central repository under
  `remotes`, with its commit and whether it had uncommitted changes, and the deploy's audit record copies it.

## Limits

- **A variables file always wins.** Terraform ranks `-var-file` above everything strata delivers, so a key in a
  `.tfvars` file overrides the same variable from an environment. `build run` warns about each one.
- **The files are data, not code.** Checkov, the SBOM and the provisioner lock policy scan the provisioner's code,
  not an asset. Terraform code belongs in the shared code repository, not in a deployment's folder.
- **Only the steps that select the slot get the files.** A slot no step selects isn't copied.

## Related

- [asset.md](../config/asset.md): the asset reference.
- [workspace.md](../config/workspace.md#asset-slots): asset slots.
- [How To: Write one deployment base for many spokes](parameterised-deployment-bases.md): parameter sets in depth.
- [How To: Run strata in a CI pipeline](ci-deploy-pipeline.md): checking out the repositories a build needs.
