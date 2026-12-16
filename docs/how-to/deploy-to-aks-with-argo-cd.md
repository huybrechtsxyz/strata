# How To: Deploy to AKS with Argo CD

This guide sets up a solution where strata leads every deploy and Argo CD deploys the Helm charts: Terraform for
Azure, a GitOps file per deployment that an ApplicationSet turns into Argo CD Applications, and Ansible for the rest.
The design, and why it is built this way, is in [argocd-on-aks.md](../design/argocd-on-aks.md).

> Strata's side is built and tested. The Argo CD side follows Argo CD's documentation but has not yet run end to end
> on a cluster; the points to check on the first one are listed in the design's
> [Remaining Work](../design/argocd-on-aks.md#remaining-work--open-questions). Pin the Argo CD and `argocd-apps`
> chart versions you test with.

What you end up with:

- one Argo CD per cluster, installed by the cluster's own deployment;
- a GitOps repository whose `apps/` folder mirrors the solution's `deploy/` folder, one file per deployment;
- one `strata deploy run` per application deployment that applies Terraform, pushes the file, waits until Argo CD
  has deployed it, then runs Ansible;
- promotion between rings with `strata promote apply`, as for any other pin.

## 1. The GitOps repository

Create an empty repository, `gitops-config`, that only the pipeline's identity can push to: every file in it is
written by `strata deploy run`, and a hand edit is overwritten by the next deploy.

Declare it as a remote in `strata.yaml`. With the pipeline checking it out next to the solution, a `path` remote
lets strata commit in that checkout and push with the pipeline's credentials:

```yaml
kind: solution
spec:
  remotes:
    - name: gitops-config
      type: git
      url: https://dev.azure.com/acme/platform/_git/gitops-config
      path: repos/gitops-config     # where the pipeline checks it out
```

See [Writing to a path remote](../config/solution.md) for the alternative, a `reference` remote strata clones itself.

## 2. The folders

Application deployments live under `deploy/hubs/`, one folder level per layer, and the GitOps files mirror them under
`apps/hubs/`. Declare the layout once, as a path convention in the `configuration` document:

```yaml
kind: configuration
spec:
  paths:
    - name: hub-path
      scope: "deploy/hubs/**"
      pattern: "deploy/hubs/{hub}/{spoke}/{project}/{ring}"
      resolves: layers
      segments:
        - name: hub
          pattern: "^[a-z][a-z0-9-]*$"
        - name: spoke
          pattern: "^[a-z][a-z0-9-]*$"
        - name: project
          pattern: "^[a-z][a-z0-9-]*$"
        - name: ring
          pattern: "^(dev|qas|prd)$"
    - name: platform-path
      scope: "deploy/platform/**"
      pattern: "deploy/platform/{hub}/{ring}"
      resolves: layers
      segments:
        - name: hub
          pattern: "^[a-z][a-z0-9-]*$"
        - name: ring
          pattern: "^(dev|qas|prd)$"
```

A deployment at `deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml` then has the layers `hub: zone-eu`,
`spoke: contoso-001`, `project: contosop01` and `ring: prd`, which `strata graph nodes` shows and the
`${deployment:layers.SEGMENT}` tokens read.

Which layers make a cluster decides each ApplicationSet's file pattern. This guide uses one cluster per hub and ring:
`aks-zone-eu-prd` reads `apps/hubs/zone-eu/*/*/prd/*.yaml`.

## 3. The cluster: a platform deployment

Each cluster is a deployment of a platform workspace: Terraform creates the cluster, and two Helm steps install Argo
CD and the cluster's ApplicationSet. Installing Argo CD with a `helm` step, not Terraform, makes its chart a module
whose version the ring's version document pins.

The modules (the chart versions are examples; pin the ones you test):

```yaml
kind: module
meta:
  name: argo-cd
spec:
  type: helm
  release_name: argocd
  source:
    chart_repository: https://argoproj.github.io/argo-helm
    chart_name: argo-cd
    chart_version: 7.7.0
  configuration:
    configs:
      params:
        server.insecure: true     # TLS ends at the ingress
---
kind: module
meta:
  name: strata-appset
spec:
  type: helm
  release_name: strata-appset
  kubernetes_namespace: argocd    # next to Argo CD, from a step of its own
  source:
    chart_repository: https://argoproj.github.io/argo-helm
    chart_name: argocd-apps
    chart_version: 2.0.2
  configuration:
    applicationsets:
      strata-apps:
        namespace: argocd
        goTemplate: true
        goTemplateOptions: ["missingkey=error"]
        generators:
          - git:
              repoURL: https://dev.azure.com/acme/platform/_git/gitops-config
              revision: main
              files:
                - path: "apps/hubs/${deployment:layers.hub}/*/*/${deployment:layers.ring}/*.yaml"
        template:
          metadata:
            name: "{{ .deployment }}-{{ .name }}"
            labels:
              strata/deployment: "{{ .deployment }}"
              strata/tenant: "{{ .tenant }}"
              strata/ring: "{{ .ring }}"
          spec:
            project: "{{ .tenant }}"
            source:
              repoURL: "{{ .chart.repo }}"
              chart: "{{ .chart.name }}"
              targetRevision: "{{ .chart.version }}"
            destination:
              name: in-cluster
              namespace: "{{ .namespace }}"
            syncPolicy:
              automated: {prune: true, selfHeal: true}
              syncOptions: ["CreateNamespace=true"]
        templatePatch: |
          spec:
            source:
              helm:
                valuesObject: {{ toJson .values }}
```

The `{{ .x }}` expressions are Argo CD's Go templates: they reach the ApplicationSet unchanged, since strata resolves
only `${...}` tokens in a module's `configuration`. `${deployment:layers.hub}` and `${deployment:layers.ring}` are
strata's, so one module serves every cluster: the platform deployment `deploy/platform/zone-eu/prd/cluster.yaml` has
the layers of `platform-path`. The label `strata/deployment` is what the wait in step 7
looks for. The AppProject for each tenant goes in the same chart's `projects`.

The workspace and a cluster's deployment:

```yaml
kind: namespace
meta:
  name: argocd
spec:
  modules:
    - {name: argocd, module: argo-cd}
---
kind: namespace
meta:
  name: argocd-apps
spec:
  modules:
    - {name: strata-appset, module: strata-appset}
---
kind: workspace
meta:
  name: aks-platform
spec:
  providers: [azure]
  namespaces: [argocd, argocd-apps]
  provisioners:
    - name: cluster
      tool: terraform
      source: {source_path: terraform/aks}
    - name: helm
      tool: helm
      source: {source_path: terraform/aks}
  execution:
    - name: cluster
      provisioner: cluster
      scope: cluster
      resources: [aks]
    - name: argocd
      provisioner: helm
      depends_on: [cluster]
      namespaces: [argocd]
    - name: appset             # after Argo CD: it needs the ApplicationSet CRD
      provisioner: helm
      depends_on: [argocd]
      namespaces: [argocd-apps]
  # resources (aks) and the azure provider are left out here
---
# deploy/platform/zone-eu/prd/cluster.yaml
kind: deployment
meta:
  name: aks-zone-eu-prd
spec:
  workspace: aks-platform
  environments: [prd]
  version: platform-prd
  kube_context: aks-zone-eu-prd
```

**The first deploy takes two runs.** `deploy run` checks that the deployment's `kube_context` is in the kubeconfig
before any step it runs, and a new cluster is not there yet:

```console
$ strata deploy run aks-zone-eu-prd --scope cluster --force
$ az aks get-credentials --resource-group rg-aks-zone-eu-prd --name aks-zone-eu-prd --context aks-zone-eu-prd
$ strata deploy run aks-zone-eu-prd --force
```

Keep all three in the platform pipeline: once the cluster exists, the first run changes nothing.

## 4. The application workspace

One workspace serves every application deployment of every customer and ring. Its GitOps step writes one file per
deployment, at the place that mirrors the deployment's own:

```yaml
kind: workspace
meta:
  name: aks-apps
spec:
  providers: [azure]
  namespaces: [api]
  provisioners:
    - name: infra
      tool: terraform
      source: {source_path: terraform/app}
    - name: apps
      tool: argocd
      gitops:
        remote: gitops-config
        branch: main
        output_file: apps/hubs/${deployment:layers.hub}/${deployment:layers.spoke}/${deployment:layers.project}/${deployment:layers.ring}/${deployment:file}
      output:
        template: templates/argo-apps.yaml.j2
    - name: config
      tool: ansible
      source: {source_path: ansible}
      ansible:
        playbook: site.yml
        hosts:
          vm: {address: "${output:infra.vm_private_ip}", vars: {ansible_user: azureuser, ansible_become: true}}
        ssh: {private_key: "${secret:VM_SSH_KEY}"}
  execution:
    - {name: infra, provisioner: infra, scope: infra, resources: [keyvault]}
    - {name: apps, provisioner: apps, depends_on: [infra], namespaces: [api]}
    - {name: config, provisioner: config, depends_on: [apps], resources: [vm]}
  # resources (keyvault, vm) are left out here
```

- `infra` creates what the workload needs in Azure (Key Vault, managed identities) and outputs their names and IDs.
- `apps` renders the GitOps file and pushes it. Its outputs are `commit_sha` and `remote_path`.
- `config` runs after Argo CD has deployed (step 7), for what needs the application running.

The application's charts are ordinary Helm modules in the `api` namespace, with `chart_repository`, `chart_name`
and `chart_version`; the GitOps file names them, and Argo CD pulls them.

## 5. The GitOps file

`templates/argo-apps.yaml.j2` writes one entry per module, the shape the ApplicationSet reads:

```jinja
{% for name, module in graph.modules.items() %}
- deployment: {{ deployment.name }}
  tenant: {{ deployment.get('tenant', '') }}
  ring: {{ deployment.layers.ring }}
  name: {{ module.spec.release_name or name }}
  namespace: {{ module.spec.kubernetes_namespace or name }}
  chart:
    repo: {{ module.spec.source.chart_repository }}
    name: {{ module.spec.source.chart_name }}
    version: {{ module.spec.source.chart_version }}
  values:
    image:
      tag: {{ variables.api_image_tag }}
    keyVault: {{ outputs.infra.key_vault_name }}
    workloadIdentity:
      clientId: {{ outputs.infra.api_identity_client_id }}
{% endfor %}
```

What the template reads ([Output template](../config/workspace.md#output-template)):

- `graph.modules`, with the deployment's version pins applied: `chart_version` is the pinned one, so a promotion
  changes the file.
- `deployment`: `name`, `tenant`, `kube_context`, `docker_context`, `file` and `layers`. A key the deployment does not
  set is absent and fails the render; `deployment.get('tenant', '')` allows one.
- `outputs.STEP.KEY` for the steps this one depends on (here `infra`); sensitive outputs are left out.
- `variables`, `flags`, `properties`, `custom`, but not `secrets`: the file is pushed to a repository, so
  `strata validate` rejects a GitOps template that reads them (`gitops_template_reads_secrets`). The application
  reads its secrets from Key Vault, through the Secrets Store CSI driver or the External Secrets Operator, which the
  chart configures from `keyVault`.

## 6. The application deployments

Each deployment is a file under `deploy/hubs/`, its folder giving its layers:

```yaml
# deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml
kind: deployment
meta:
  name: contosop01-api-prd
spec:
  workspace: aks-apps
  tenant: contoso
  environments: [prd]
  version: prd
  kube_context: aks-zone-eu-prd
```

`strata validate` resolves every deployment's `output_file` and reports:

| Finding | Cause |
| --- | --- |
| `unavailable_deployment_token` | A layer the deployment's folder does not give, or a deployment outside every convention |
| `gitops_output_file_shared` | Two deployments write the same file: `${deployment:file}` is the file's name only, so `…/qas/api.yaml` and `…/prd/api.yaml` need the ring in the path, as here |
| `gitops_output_file_token_unsupported` | A token other than `${deployment:KEY}` in `output_file` |
| `gitops_template_reads_secrets` | The template reads `secrets` |

## 7. Wait for Argo CD

A push is not a deploy: Argo CD deploys on its next poll or webhook. Add the wait check to the `apps` stage, so
`config` starts only once every Application carries the pushed chart and values and is synced and healthy:
[How To: Wait for Argo CD After a GitOps Push](wait-for-argo-cd.md).

## 8. Deploy

```console
$ strata validate
$ strata build run contosop01-api-prd
$ strata deploy run contosop01-api-prd --force
  deployed step 'infra' via TerraformIntegration
  deployed step 'apps' via ArgoCDIntegration
  verify step 'apps': check 'argo-cd-deployed' pass after 9 attempt(s): 1 Application(s) synced and healthy for deployment 'contosop01-api-prd'
  deployed step 'config' via AnsibleIntegration
```

The GitOps repository now holds `apps/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml`, and the cluster
`aks-zone-eu-prd` runs the Application `contosop01-api-prd-api`. The deploy's audit record names the GitOps commit.

## 9. Promote

Rings are version documents ([version.md](../config/version.md)); the GitOps repository is output only.

```console
$ strata promote status aks-apps
$ strata promote apply aks-apps qas --dry-run
$ strata promote apply aks-apps qas
```

Open a pull request with the changed version documents: its review is the approval. After the merge, the pipeline runs
`deploy run` for each deployment `promote apply` named. Each rewrites its file under `apps/…/qas/` with the new chart
versions, and the qas cluster's Argo CD deploys it. `--key` moves one customer at a time, `--changed-only` only what
changed.

Do not install Argo CD Image Updater: it would change versions outside the pins. A rollback is a promotion backwards;
a `git revert` in the GitOps repository is an emergency brake that the next deploy undoes.

## 10. Destroy

```console
$ strata deploy destroy contosop01-api-prd --force
```

Strata removes the deployment's file, and the ApplicationSet deletes its Applications. Whether the workload goes with
them depends on the ApplicationSet's `preserveResourcesOnDeletion` and the Applications' finalizers. The wait guide's
destroy check waits until no Application of the deployment is left.
