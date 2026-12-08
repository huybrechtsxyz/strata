# Argo CD on AKS — Design

- Status: current (strata side built; the Argo CD side not yet run on a cluster)
- Last updated: 2026-12-08

## Overview

The team runs its workloads on AKS, with Argo CD deploying the Helm charts through ApplicationSets. This doc is how
strata and Argo CD meet there. The guide is [deploy-to-aks-with-argo-cd.md](../how-to/deploy-to-aks-with-argo-cd.md).

Strata deploys to Argo CD the GitOps way ([gitops-integration.md](gitops-integration.md)): a `tool: argocd`
provisioner renders one file from `output.template` and pushes it to a git remote, and the Argo CD resources that
watch that repository are created once, outside the per-deployment deploy. The pipeline never calls Argo CD's API.
That shape fits ApplicationSets: one ApplicationSet per cluster turns every file strata pushes into Applications, so
a new tenant, project or ring needs no new Argo CD resource.

What the GitOps step lacked was scale: it was built for one file per workspace, and a workspace here serves every
deployment of every customer and ring. Four changes made it fit, each a section below: tokens in `output_file`
(D4), the deployment (D5) and step outputs (D6) in the template, pinned modules in the template (D2), and no
secrets in a GitOps file. Waiting for Argo CD is a verify check, not a strata feature (D1).

## Argo CD in short

Argo CD is a Kubernetes controller that keeps a cluster in the state a git repository describes. Nobody runs
`helm upgrade` or `kubectl apply` against the cluster: a change is a commit, and Argo CD applies it. It runs inside
the cluster it deploys to (here, one per cluster: AK2).

```mermaid
flowchart LR
    subgraph outside["Outside the cluster"]
        strata["strata deploy run<br/>(pipeline)"]
        gitops[("GitOps repo<br/>apps/…/api.yaml")]
        acr[("ACR<br/>Helm charts")]
    end
    subgraph aks["AKS cluster, namespace argocd"]
        appset["ApplicationSet controller"]
        repo["Repo server"]
        ctrl["Application controller"]
        api["API server + UI"]
        apps(["Applications"])
    end
    workload["Workloads<br/>(Deployments, Services, …)"]

    strata -- "commits and pushes the file" --> gitops
    appset -- "reads the files (git file generator)" --> gitops
    appset -- "creates, updates, deletes" --> apps
    ctrl -- "watches" --> apps
    ctrl -- "asks for the desired manifests" --> repo
    repo -- "clones" --> gitops
    repo -- "pulls the chart, runs helm template" --> acr
    ctrl -- "compares with the live state, syncs" --> workload
    api -- "shows status, lets people sync" --> apps
```

| Part | What it does |
| --- | --- |
| **Application** | A Kubernetes resource saying "this chart, at this version, with these values, goes to this namespace". One per deployed thing; its status says whether the cluster matches (Synced or OutOfSync) and whether the workload works (Healthy, Progressing, Degraded). |
| **ApplicationSet** | A template that makes Applications. A *generator* supplies the parameters: here the git file generator, one set per entry in each file matching a path pattern. A new file gives new Applications; a removed file deletes them. |
| **AppProject** | A boundary around Applications: which repositories, clusters and namespaces they may use. Here one per tenant. |
| **ApplicationSet controller** | Runs the ApplicationSets: reads the generators and keeps the Applications in line with them. |
| **Repo server** | Clones the git repositories and pulls the Helm charts, and renders the manifests (`helm template`). It holds no cluster access. |
| **Application controller** | Compares each Application's rendered manifests with what runs in the cluster, applies the difference (a *sync*), and reports sync and health. With *self-heal* it undoes hand changes in the cluster; with *prune* it deletes what is no longer in git. |
| **API server and UI** | The web UI, CLI and API: status, history, diffs, and a manual sync for an Application that does not sync by itself. Access through SSO and Argo CD's own RBAC. |

What changes for a team used to strata's `helm` steps:

- **When things happen.** Argo CD notices a commit on its next poll (every three minutes by default) or at once when
  the git server sends a webhook. A push is not a deploy: the deploy happens after it, which is why D1 waits.
- **No Helm releases.** Argo CD renders the chart and applies the manifests itself, so `helm list` shows nothing and
  `helm rollback` does not apply; history and rollback are Argo CD's (and, here, strata's pins: D8).
- **Drift is corrected.** A `kubectl edit` in the cluster is reverted by self-heal. A fix goes through the solution
  repository, like any other change.

## Decisions

- **AK1. Strata leads every deploy.** One `strata deploy run` per deployment applies Terraform for Azure, pushes the
  deployment's GitOps file for Argo CD to deploy the Helm charts, waits for the sync, then runs Ansible for
  everything else (VMs, databases, on-premises systems). Decided 2026-12-08 with the team.
- **AK2. One Argo CD per cluster.** Every Application's destination is `in-cluster`; clusters differ only in the
  folder their ApplicationSet reads. Decided 2026-12-08.
- **AK3. The GitOps repository mirrors `deploy/` under `apps/`.** A deployment at
  `deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml` renders to
  `apps/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml`. Decided 2026-12-08.
- **AK4. Promotion stays in the solution repository.** Version pins move with `promote apply` through a pull request,
  and the redeploy writes the ring's files. The GitOps repository is output only. Proposed 2026-12-08, following AK1.

## Current Design

### D1. One deploy run

A deployment's workspace orders three steps with `depends_on`, and the `apps` stage waits for Argo CD:

| Step | Tool | Does | Hands on |
| --- | --- | --- | --- |
| `infra` | `terraform` | Azure resources the workload needs: Key Vault, managed identities, DNS | its outputs: Key Vault name, identity client IDs |
| `apps` | `argocd` | renders the deployment's file and pushes it; its verify check waits until Argo CD deployed it | the commit SHA and file path (the step's outputs) |
| `config` | `ansible` | everything outside Azure and Kubernetes | nothing |

```yaml
# workspace: aks-apps
spec:
  provisioners:
    - name: infra
      tool: terraform
    - name: apps
      tool: argocd
      gitops:
        remote: gitops-config
        output_file: apps/hubs/${deployment:layers.hub}/${deployment:layers.spoke}/${deployment:layers.project}/${deployment:layers.ring}/${deployment:file}
      output:
        template: templates/argo-apps.yaml.j2
    - name: config
      tool: ansible
  execution:
    - {name: infra, provisioner: infra, scope: infra}
    - {name: apps, provisioner: apps, depends_on: [infra]}
    - {name: config, provisioner: config, depends_on: [apps]}
```

**The wait is a verify check.** A push returns as soon as git has the commit; Argo CD syncs on its next poll or
webhook. Ansible often needs the application running (a migration, a registration), so `config` must not start
before the sync. A stage's verify block ([post-deploy-verification.md](post-deploy-verification.md)) runs right after
its own step and stops the later ones when it fails, with retries, a timeout, `enforcement`, `--no-verify`,
`deploy verify` and destroy checks already built. [wait-for-argo-cd.md](../how-to/wait-for-argo-cd.md) gives the
check (`examples/argocd/checks/argocd_synced.py`).

It does not compare `status.sync.revision` with the pushed commit: an Application whose chart comes from a Helm
repository reports the chart version there, and right after the push it is still Synced and Healthy at the old
chart, until the ApplicationSet regenerates it. The check reads the pushed file at `${output:apps.commit_sha}` and
requires each entry's Application to carry the entry's chart and values, to be `Synced` by a comparison made against
that source (`status.sync.comparedTo`, values included) with no operation running, and to be `Healthy`; an
Application no entry names must be gone. It finds the Applications by the label `strata/deployment` (D3), with the
pipeline's read access; strata gets none.

### D2. The GitOps file

One file per deployment, holding a list with one entry per Helm module. The template reads the workspace graph, the
values and properties, the deployment (D5) and the outputs of the steps it depends on (D6). A module's fields are
under `spec`, and `graph.modules` is keyed by module name:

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

**The modules are pinned.** `deploy run` applies its version's `charts` and `images` pins (or `--pin`'s) to
`graph.modules` before it renders the template (`_template_graph()` in `deploy_controller.py`, the overlay the build
gives a Helm module), so `chart_version` is the pinned one and a promotion (D8) changes the file. A module from a git
remote (`remote` rather than `chart_repository`) needs the repository URL from elsewhere, such as `properties`.

**No secrets.** The file is committed and pushed, so a value in it outlives any rotation in the repository's history.
`strata validate` rejects a GitOps step whose template references `secrets` at all
(`gitops_template_reads_secrets`), and `outputs` leaves sensitive step outputs out. An application reads its secrets
from Key Vault through the Secrets Store CSI driver or the External Secrets Operator, which the chart configures from
`keyVault`.

### D3. The ApplicationSet, one per cluster

Installed by the cluster's own deployment (D7). Its git file generator reads the cluster's folder; each list entry
becomes one Application.

```yaml
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: strata-apps
  namespace: argocd
spec:
  goTemplate: true
  goTemplateOptions: ["missingkey=error"]
  generators:
    - git:
        repoURL: https://dev.azure.com/acme/platform/_git/gitops-config
        revision: main
        files:
          - path: "apps/hubs/zone-eu/*/*/prd/*.yaml"
  template:
    metadata:
      name: '{{ .deployment }}-{{ .name }}'
      labels:
        strata/deployment: '{{ .deployment }}'
        strata/tenant: '{{ .tenant }}'
        strata/ring: '{{ .ring }}'
    spec:
      project: '{{ .tenant }}'
      source:
        repoURL: '{{ .chart.repo }}'
        chart: '{{ .chart.name }}'
        targetRevision: '{{ .chart.version }}'
      destination:
        name: in-cluster
        namespace: '{{ .namespace }}'
      syncPolicy:
        automated: {prune: true, selfHeal: true}
        syncOptions: ["CreateNamespace=true"]
  templatePatch: |
    spec:
      source:
        helm:
          valuesObject: {{ toJson .values }}
```

`strata/deployment` is what the wait check (D1) selects by. The name template must match the check's
`--name-template` (default `{deployment}-{name}`).

### D4. Tokens in `gitops.output_file`

`output_file` takes `${deployment:KEY}` tokens ([deployment-tokens.md](deployment-tokens.md)), so each deployment
of a shared workspace writes its own file:

| Token | Value |
| --- | --- |
| `${deployment:name}`, `${deployment:tenant}` | as in a Terraform backend |
| `${deployment:file}` | the name of the deployment's file (`api.yaml`), without its folder |
| `${deployment:layers.SEGMENT}` | the value of `SEGMENT` in the path convention the deployment follows: the `layers` that `graph nodes` gives (`semantic_checks.document_layers()`) |

`build run` resolves them when it prepares the GitOps step and checks the result again as a relative path, so the
sidecar carries the deployment's own file. `strata validate`:

- judges them as anywhere else: a segment the deployment's convention does not give, or a layer token on a
  deployment that matches no convention, is `unavailable_deployment_token`. A file written to the wrong place would
  deploy to the wrong cluster;
- rejects another kind of token in `output_file` (`gitops_output_file_token_unsupported`): nothing else is known when
  the build prepares the step;
- resolves `output_file` for every deployment of the workspace and reports two deployments (or steps) that write the
  same file of one remote (`gitops_output_file_shared`): each push would replace the other's file, and a destroy of
  one would remove it. `${deployment:file}` alone does not make a path unique: `ring0/app.yaml` and `ring1/app.yaml`
  share it;
- warns when a resolved path lies inside a `source_path` the build reads from that remote
  (`gitops_output_overlaps_source`).

They are keys of the existing kind rather than a new `${layer:}` kind: one builder
(`semantic_checks.deployment_tokens()`) feeds `validate`, `build run` and `deploy run`, so the new keys also work
everywhere `${deployment:KEY}` already did (a Terraform backend key per ring, for example).

### D5. The deployment in the template

The `output.template` context has `deployment`: `name`, `tenant`, `kube_context`, `docker_context`, `file` and
`layers` (segment to value), read from the same entries as the `${deployment:KEY}` tokens
(`deployment_template_values()`). A key the deployment does not set is absent, not `None`: under `StrictUndefined`
reading it fails the render as the token fails to resolve, rather than pushing the text `None`. A template that
allows one reads `deployment.get('tenant', '')` or tests `'tenant' in deployment`.

### D6. Step outputs in the template

The context has `outputs`: `{step: {key: value}}` for the steps this step depends on, directly or not, the same steps
`${output:STEP.KEY}` may name ([deploy-command.md](deploy-command.md), "Cross-step output context"). The template
renders at `deploy run` time, after those steps ran, so the values exist, and a Terraform name or ID reaches the
chart without a hand copy.

Sensitive outputs are left out: the file is pushed to a repository. A template reading one fails to render, naming
it. `build run` checks `outputs.STEP` against the step's upstream steps (`upstream_of()`, the walk `${output:}`
uses); the keys under it are known only once the step ran, so they are checked at render.

### D7. Each cluster is a deployment

A platform workspace, deployed once per cluster:

| Step | Tool | Does |
| --- | --- | --- |
| `cluster` | `terraform` | the AKS cluster, its node pools, the workload identity federation |
| `argocd` | `helm` | Argo CD from the `argo-cd` chart |
| `appset` | `helm` | the cluster's ApplicationSet (D3) and AppProjects, from the `argocd-apps` chart |

Argo CD is installed by strata's own `helm` step, not by Terraform: its chart is then a module like any other, its
version pinned in the ring's version document and moved by `promote apply`, and `deploy run` waits for the release
as Helm does.

**The first deploy takes two runs.** `deploy run` checks the deployment's `kube_context` against the kubeconfig
before any step, for the steps it runs, and a new cluster is not in it yet. The pipeline runs
`deploy run --scope cluster`, then `az aks get-credentials --context <kube_context>`, then `deploy run` for every
step; once the cluster exists the first run changes nothing. A script step cannot write the context in between:
the check runs before it.

### D8. Promotion

Rings are version documents (`spec.promotion`), as today ([promotion.md](promotion.md)):

1. `strata promote status aks-apps` shows each pin per ring.
2. `strata promote apply aks-apps qas` copies dev's pins into the qas document (`--key`, `--changed-only` for one
   customer or only what changed) and names the deployments to redeploy.
3. The change is a pull request in the solution repository; its review is the approval.
4. After the merge the pipeline runs `deploy run` for each named deployment. Each rewrites its file under
   `apps/…/qas/` with the new pins (D2), the qas cluster's Argo CD syncs it, and the `apps` stage's verify check
   waits for it.

Rules that follow:

- **The version documents are the one source of truth.** The GitOps repository is written by the pipeline's identity
  only; a hand edit is overwritten by the next deploy.
- **No Argo CD Image Updater**: it would change versions outside strata's pins.
- **A rollback is a promotion backwards.** A `git revert` in the GitOps repository is an emergency brake; the next
  deploy brings it back in line with the pins.

### D9. Strata ↔ Argo CD

| Strata | Argo CD |
| --- | --- |
| Deployment | One file; one Application per module, named after the deployment and labelled with it |
| Module (Helm) | Application: chart, version, `release_name`, values |
| Layers | The file's folder; which layers make a cluster picks the ApplicationSet's pattern |
| Ring | A folder read by that ring's clusters |
| Tenant | AppProject |
| Secrets | Never in the file: Key Vault through the CSI driver or External Secrets |
| `deploy destroy` | Strata removes the file; the ApplicationSet deletes the Applications; a destroy check waits until they are gone |
| Audit trail | The deploy manifest records the GitOps commit |

### Findings

| Finding | Cause |
| --- | --- |
| `unavailable_deployment_token` | A `${deployment:KEY}` the deployment does not give: no tenant, no context, a segment its folder does not give, no file |
| `gitops_output_file_token_unsupported` | A token other than `${deployment:KEY}` in `output_file` |
| `gitops_output_file_shared` | Two deployments (or steps) write the same file of one remote |
| `gitops_output_overlaps_source` (warning) | A resolved `output_file` inside a `source_path` the build reads from that remote |
| `gitops_template_reads_secrets` | A GitOps step's template references `secrets` |

`build run` also rejects a template reading `outputs.STEP` for a step its step does not depend on, and an
`output_file` that resolves outside the repository.

## Remaining Work / Open Questions

**Not yet run on a cluster.** Strata's side is built and tested; the Argo CD side is designed from Argo CD's
documentation. A test cluster has to confirm:

- a generator file holding a list (one parameter set per entry), and `templatePatch` carrying the values object
  (D3); both need a recent Argo CD;
- that `valuesObject` reads back as the ApplicationSet wrote it, and how `comparedTo` behaves, in the version
  chosen: the wait check compares both. If the values do not read back, the check compares the chart alone;
- the `argocd-apps` chart's values layout for ApplicationSets in the version chosen, and that the Go template
  expressions pass through Helm and strata untouched (D7);
- promotion and destroy end to end, through dev, qas and prd.

Questions for the team:

- **Which layers make a cluster?** Hub and ring (as sketched: `aks-zone-eu-prd` reads
  `apps/hubs/zone-eu/*/*/prd/*.yaml`), a hub with rings as namespaces, or a cluster per spoke. It sets each
  ApplicationSet's pattern and how many Argo CDs there are.
- **Does Argo CD sync production by itself?** Automatic everywhere with the pipeline's approval as the gate (as
  sketched), or manual sync in prd, where the wait check reports (`enforcement: warn`) or runs later
  (`deploy verify`).
- **What `deploy destroy` removes:** cascade the Application's deletion to the workload, or keep it
  (`preserveResourcesOnDeletion`) and clean up by hand.
- **The Argo CD version** the platform workspace installs.

Later: AppProjects rendered from tenant documents, so a new tenant needs no manual step; an opt-out of
`gitops_template_reads_secrets` for a team that encrypts the file (SOPS, Sealed Secrets).

## Not this way

- **Promote inside the GitOps repository** (a branch or folder per ring, copied forward by pull request): versions
  would live in two places, the pins and the files, and drift. Strata's promotion already holds the order, the waves
  and the audit.
- **Strata writes the Applications**: strata would own resources Argo CD manages and self-heals, which
  [gitops-integration.md](gitops-integration.md) rejected.
- **Argo CD runs strata** (a config management plugin): every sync pays strata's start-up, the cluster needs the
  solution's secrets and remotes, and strata's checks and gates run where nobody reads their findings.
- **A `synced` script step** to wait: a stage's verify check does the same with retries, enforcement and destroy
  checks built in (D1).
- **A built-in wait reading Argo CD's API**: it would give strata cluster credentials, which the GitOps design
  avoided on purpose. The verify check runs with the pipeline's.
- **Terraform installs Argo CD** (`helm_release`): its version would be a Terraform variable outside the version
  documents, so `promote apply` would not move it (D7).

## Related Decisions

- [gitops-integration.md](gitops-integration.md) — the GitOps step this builds on: render, push, no cluster access.
- [deployment-tokens.md](deployment-tokens.md) — `${deployment:KEY}`, `file` and `layers.SEGMENT` (D4).
- [promotion.md](promotion.md) and [selective-promotion.md](selective-promotion.md) — rings, `promote apply`,
  `--key`.
- [deploy-command.md](deploy-command.md) — `${output:STEP.KEY}` between steps.
- [path-conventions.md](path-conventions.md) — the layers D4's `${deployment:layers.SEGMENT}` reads.
- [post-deploy-verification.md](post-deploy-verification.md) — stage checks, which D1's wait is.

## History

- 2026-12-08: Designed with the team (AK1–AK4) and built: `${deployment:file}` and `${deployment:layers.SEGMENT}` in
  `output_file` (D4); `deployment` and `outputs` in the template (D5, D6); `gitops_template_reads_secrets`; the
  template's modules pinned (D2), found while checking the design against the code, without which a promotion would
  not have changed the GitOps file; the wait as a verify check comparing the Applications with the pushed file (D1),
  since `status.sync.revision` holds the chart version; review fixes (the whole compared-to source, an unset
  `deployment` key absent rather than `None`, `gitops_output_file_shared`, the overlap warning on the resolved path).
  D7 installs Argo CD with strata's `helm` step rather than Terraform, so its version is pinned and promoted.
  Graduated from a work doc before the cluster trial, which stays under Remaining Work.
