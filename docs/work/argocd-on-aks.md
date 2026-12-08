# Argo CD on AKS — Work

- Status: draft (design agreed in outline; nothing built)
- Last updated: 2026-12-08

## Overview

The team is moving its workloads to AKS, with Argo CD deploying the Helm charts through ApplicationSets. This doc
designs how strata and Argo CD meet there, and plans the changes strata needs.

Strata already deploys to Argo CD the GitOps way ([gitops-integration.md](../design/gitops-integration.md)): a
`tool: argocd` provisioner renders one file from `output.template` and pushes it to a git remote, and the Argo CD
resources that watch that repository are created once, outside the deploy. The pipeline never calls the cluster or
Argo CD's API. That shape fits ApplicationSets: one ApplicationSet per cluster turns every file strata pushes into
Argo CD Applications, so a new tenant, project or ring needs no new Argo CD resource.

What does not fit yet is scale: the GitOps step was built for one file per workspace, and a workspace here serves
every deployment of every customer and ring. It is a work doc because four changes to strata are still to build, and
the Argo CD side has not been tried on a cluster.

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

## Decided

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

## Design

### D1. One deploy run

A deployment's workspace orders three steps with `depends_on`, and the `apps` stage waits for Argo CD:

| Step | Tool | Does | Hands on |
| --- | --- | --- | --- |
| `infra` | `terraform` | AKS, ACR, Key Vault, managed identities, DNS | its outputs: Key Vault name, identity client IDs, ingress IP |
| `apps` | `argocd` | renders the deployment's file and pushes it; its verify check waits until Argo CD deployed it | the commit SHA and file path (the step's existing outputs) |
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

**Why the wait is a verify check.** A push returns as soon as git has the commit; Argo CD syncs on its next poll or
webhook. Ansible often needs the application running (a migration, a registration), so `config` must not start
before the sync. A stage's verify block ([post-deploy-verification.md](../design/post-deploy-verification.md))
runs right after its own step and stops the later ones when it fails, which is what the wait needs, with the
retries, timeout, `enforcement`, `--no-verify`, `deploy verify` and destroy checks already built. The first
draft made the wait a `script` step, on the mistaken reading that verification runs only after every step
(Phase 4).

### D2. The GitOps file

One file per deployment, holding a list with one entry per Helm module. The template reads the workspace graph
(its modules as the deployment's version pins them), values and properties, and, after D5 and D6, the deployment
and the outputs of the steps it depends on. A module's fields are under `spec`, and `graph.modules` is keyed by
module name:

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

The file holds names and IDs, never secret values: an application reads its secrets from Key Vault through the
Secrets Store CSI driver or the External Secrets Operator, which the chart configures from `keyVault`.

`chart_version` is the pinned one: `deploy run` applies its version's `charts` and `images` pins to `graph.modules`
before it renders the template (`_template_graph()`, the overlay the build gives a Helm module), so a promotion
(D8) changes the file. Without it the file kept the module document's own version. A module from a git remote
(`remote` rather than `chart_repository`) needs the repository URL from elsewhere, such as `properties`.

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

Not yet checked against a running Argo CD: a generator file holding a list (one parameter set per entry), and
`templatePatch` carrying the values object. Both need a recent Argo CD; Phase 5 settles the version.

### D4. Tokens in `gitops.output_file` (built, Phase 1)

`output_file` was taken literally, so every deployment sharing a workspace wrote the same file. It takes:

| Token | Value |
| --- | --- |
| `${deployment:name}`, `${deployment:tenant}` | as in a Terraform backend (`docs/config/workspace.md`) |
| `${deployment:file}` | the deployment's file name (`api.yaml`) |
| `${deployment:layers.SEGMENT}` | the value of `SEGMENT` in the path convention the deployment follows: the `layers` that `graph nodes` gives (`semantic_checks.document_layers()`) |

They resolve when `build run` prepares the GitOps step, where the deployment is known, and the result is checked
again as a relative path. `strata validate` reports a segment the deployment's convention does not give, and a
layer token on a deployment that matches no convention, as `unavailable_deployment_token`: a file written to the
wrong place would deploy to the wrong cluster. Another kind of token in `output_file` is
`gitops_output_file_token_unsupported`.

Built as keys of the existing kind rather than a new `${layer:}` kind: one builder
(`semantic_checks.deployment_tokens()`) feeds `validate`, `build run` and `deploy run`, so the new keys also work
everywhere `${deployment:KEY}` already did (a Terraform backend key per ring, for example).

### D5. The deployment in the template (built, Phase 2)

The `output.template` context gains `deployment`: `name`, `tenant`, `kube_context`, `docker_context`, `file`
(each absent when unset, so reading one fails the render) and `layers` (segment to value), read from the same
entries as the `${deployment:KEY}`
tokens (`deployment_template_values()`). It held `graph`, `variables`, `flags`, `secrets`, `properties`, `custom` and `provisioner`
(`InfraIntegration.render_output_template()`), none of which says which deployment is rendered.

### D6. Step outputs in the template (built, Phase 2)

The context gains `outputs`: `{step: {key: value}}` for the steps this step depends on, the same steps
`${output:STEP.KEY}` may name (`deploy-command.md`, "Cross-step output context"). The template renders at
`deploy run` time, after those steps ran, so the values exist. Without it, a Terraform name or ID reaches the chart
only by hand.

Sensitive outputs are left out: the rendered file is pushed to a repository. A template reading one fails to render,
naming it. `build run` checks `outputs.STEP` against the step's upstream steps (`upstream_of()`, the walk
`${output:}` uses); the keys under it are known only once the step ran, so they are checked at render.

### D7. Each cluster is a deployment

A platform workspace, deployed once per cluster: Terraform creates the AKS cluster, installs Argo CD into it with
Helm, and applies the cluster's ApplicationSet with its folder pattern. Argo CD's version is then pinned and promoted
like any other.

### D8. Promotion

Rings are version documents (`spec.promotion`), as today ([promotion.md](../design/promotion.md)):

1. `strata promote status aks-apps` shows each pin per ring; `--deployed` adds what runs.
2. `strata promote apply aks-apps qas` copies dev's pins into the qas document (`--key`, `--changed-only` for one
   customer or only what changed) and names the deployments to redeploy.
3. The change is a pull request in the solution repository; its review is the approval.
4. After the merge the pipeline runs `deploy run` for each named deployment. Each rewrites its file under
   `apps/…/qas/`, the qas cluster's Argo CD syncs it, and the `apps` stage's verify check waits for it.

Rules that follow:

- **The version documents are the one source of truth.** The GitOps repository is written by the pipeline's identity
  only; a hand edit is overwritten by the next deploy.
- **No Argo CD Image Updater**: it would change versions outside strata's pins.
- **A rollback is a promotion backwards.** A `git revert` in the GitOps repository is an emergency brake; the next
  deploy brings it back in line with the pins.

### D9. Strata ↔ Argo CD

| Strata | Argo CD |
| --- | --- |
| Deployment | One file; one Application per module, named after the deployment |
| Module (Helm) | Application: chart, version, `release_name`, values |
| Layers | The file's folder; which layers make a cluster picks the ApplicationSet's pattern |
| Ring | A folder read by that ring's clusters |
| Tenant | AppProject |
| Secrets | Never in the file: Key Vault through the CSI driver or External Secrets |
| `deploy destroy` | Strata removes the file; the ApplicationSet deletes the Application |
| Audit trail | The deploy manifest records the GitOps commit |

## Implementation plan

### Phase 1. Tokens in `output_file` (CLI) — done

- Resolve D4's tokens when the GitOps sidecar is written; the `validate` findings for an unknown segment and a
  deployment with no convention.
- **Tests:** each token, a deployment through `extends`, the two findings, two deployments of one workspace writing
  two files.
- **Docs:** `docs/config/workspace.md` (GitOps), `docs/config/solution.md`, `gitops-integration.md`, CHANGELOG.

### Phase 2. `deployment` and `outputs` in the template context (CLI) — done

- D5 and D6 in `render_output_template()`; `validate_template_references()` learns both names, and `outputs` only
  for steps the step depends on.
- **Tests:** a template reading each; an output of a step not depended on is rejected at build time.
- **Docs:** as Phase 1.

### Phase 3. No secrets in a GitOps file (CLI) — done

- A `validate` error when an `argocd` or `flux` step's template reads `secrets`: the file lands in git.
- **Tests and docs:** the finding, CHANGELOG.

### Phase 4. Wait for Argo CD — done

Built as a verify check on the `apps` stage, not a `script` step (D1): `examples/argocd/checks/argocd_synced.py`
and [wait-for-argo-cd.md](../how-to/wait-for-argo-cd.md). No CLI change.

- **Not `status.sync.revision`.** The plan compared it with the pushed commit, but an Application whose chart
  comes from a Helm repository reports the chart version there, and right after the push it is still Synced and
  Healthy at the old chart. The check reads the pushed file at `${output:apps.commit_sha}` (`git show` in a
  checkout of the GitOps repository) and requires each entry's Application to carry its chart and values, to be
  `Synced` against that source with no operation running, and `Healthy`; an Application no entry names must be
  gone. A destroy check waits until none of the deployment's Applications is left.
- Finds Applications by the label `strata/deployment`, which D3's template now sets. Read access to
  Applications is the pipeline's; strata gets none.
- Production with manual sync: `enforcement: warn`, or `--no-verify` and `deploy verify` after the sync.
- To check on a cluster (Phase 5): that `valuesObject` reads back as the ApplicationSet wrote it, and
  `comparedTo` in the Argo CD version chosen.

### Phase 5. Try it on a test cluster, then a how-to

- The platform workspace (D7) and one application deployment, through dev, qas and prd, on a test AKS cluster: the
  ApplicationSet features D3 relies on, the Argo CD version, promotion, destroy.
- `docs/how-to/deploy-to-aks-with-argo-cd.md`. Then graduate this doc into `gitops-integration.md`.

## Remaining Work / Open Questions

- **Which layers make a cluster?** Hub and ring (as sketched: `aks-zone-eu-prd` reads
  `apps/hubs/zone-eu/*/*/prd/*.yaml`), a hub with rings as namespaces, or a cluster per spoke. It sets each
  ApplicationSet's pattern and how many Argo CDs there are.
- **Does Argo CD sync production by itself?** Automatic everywhere with the pipeline's approval as the gate (as
  sketched), or manual sync in prd, where the wait check reports (`enforcement: warn`) or runs later
  (`deploy verify`).
- **What `deploy destroy` removes:** cascade the Application's deletion to the workload, or keep it
  (`preserveResourcesOnDeletion`) and clean up by hand.
- **The Argo CD version** the platform workspace installs (D3).
- **A built-in wait step** reading Argo CD's API: it would give strata cluster credentials, which the GitOps design
  avoided on purpose.
- **AppProjects from tenants**: render one per tenant document into the GitOps repository, so a new tenant needs no
  manual step. Later.

## Not this way

- **Promote inside the GitOps repository** (a branch or folder per ring, copied forward by pull request): versions
  would live in two places, the pins and the files, and drift. Strata's promotion already holds the order, the waves
  and the audit.
- **Strata writes the Applications**: strata would own resources Argo CD manages and self-heals, which
  `gitops-integration.md` rejected.
- **Argo CD runs strata** (a config management plugin): every sync pays strata's start-up, the cluster needs the
  solution's secrets and remotes, and strata's checks and gates run where nobody reads their findings.

## Related Decisions

- [gitops-integration.md](../design/gitops-integration.md) — the GitOps step this builds on: render, push, no
  cluster access.
- [promotion.md](../design/promotion.md) and [selective-promotion.md](../design/selective-promotion.md) — rings,
  `promote apply`, `--key`.
- [deploy-command.md](../design/deploy-command.md) — `${output:STEP.KEY}` between steps.
- [path-conventions.md](../design/path-conventions.md) — the layers D4's `${deployment:layers.SEGMENT}` reads.
- [post-deploy-verification.md](../design/post-deploy-verification.md) — why a GitOps health check is not built in.

## Changelog

- 2026-12-08: Created. Decided with the team: strata leads (Terraform, Argo CD, Ansible), one Argo CD per cluster,
  `apps/` mirrors `deploy/`. Designed promotion, the infra-to-Helm handoff, and the four changes strata needs.
- 2026-12-08: Phase 1 built: `${deployment:file}` and `${deployment:layers.SEGMENT}`, resolved in `output_file`
  by `build run` and judged by `validate`.
- 2026-12-08: Phase 2 built: `deployment` and `outputs` in the `output.template` context; sensitive outputs left
  out.
- 2026-12-08: Found while checking the design against the code: `graph.modules` in the template held the module
  documents as written, so D8's promotion would not have changed the GitOps file. Fixed: the template reads them
  as the version pins them. D2's example corrected (fields under `spec`).
- 2026-12-08: Review fixes: the wait check compares the whole compared-to source, values included; an unset
  `deployment` key is absent from the template, not `None`; `gitops_output_file_shared` for two deployments
  writing one file; the overlap warning on the resolved path.
- 2026-12-08: Phase 4 built as a verify check rather than a `synced` step; it compares the Applications with the
  pushed file, since `status.sync.revision` holds the chart version. D3's template gains `strata/deployment`.
- 2026-12-08: Phase 3 built: `gitops_template_reads_secrets`, an error for any reference to `secrets` in a GitOps
  step's template.
