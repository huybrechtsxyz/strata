# How To: Wait for Argo CD After a GitOps Push

A GitOps step (`tool: argocd`) succeeds once its file is pushed. Argo CD deploys it later: the ApplicationSet reads the
new commit, regenerates the Applications, and each one syncs its chart. A `deploy run` that stops at the push reports
success for a release that may never come up, and the next step (Ansible, say) runs against a cluster that is not
there yet.

This guide adds a verify check to the GitOps step's stage that waits until Argo CD has deployed what the step pushed,
and fails the run when it does not. It builds on [How To: Check That a Deployed App Actually Works](verify-a-deploy.md)
and the GitOps step in [gitops-integration.md](../design/gitops-integration.md). For the whole setup, Argo CD and
its ApplicationSet included, see [How To: Deploy to AKS with Argo CD](deploy-to-aks-with-argo-cd.md) and the design
[argocd-on-aks.md](../design/argocd-on-aks.md).

## What the check looks at

Argo CD's `status.sync.revision` cannot answer this. An Application whose chart comes from a Helm repository reports
the chart's version there, not the GitOps commit, and right after the push it is still `Synced` and `Healthy` at the
old chart: the ApplicationSet has not regenerated it yet.

So the check reads the file the step pushed, at the commit it pushed, and for each entry requires an Application that:

1. carries the entry's chart (`repo`, `name`, `version`) and `values`, so the ApplicationSet has applied the commit;
2. is `Synced` by a comparison made against that source, values included (`status.sync.comparedTo`): a `Synced`
   left from before the push says nothing about the new values. No sync operation may still be running;
3. is `Healthy`.

An Application labelled with the deployment that no entry names any more must be gone. After a `deploy destroy` it
passes once no Application of the deployment is left.

## 1. Label the Applications with their deployment

The check finds a deployment's Applications by the label `strata/deployment`. Add it to the ApplicationSet's
template; the GitOps file's entries carry `deployment`:

```yaml
  template:
    metadata:
      name: '{{ .deployment }}-{{ .name }}'
      labels:
        strata/deployment: '{{ .deployment }}'
        strata/tenant: '{{ .tenant }}'
        strata/ring: '{{ .ring }}'
```

## 2. Copy the check into the solution

Copy [`examples/argocd/checks/argocd_synced.py`](../../examples/argocd/checks/argocd_synced.py) to
`checks/argocd_synced.py` in the solution. It needs Python 3.10 or later, `git`, `kubectl`, and PyYAML to read a YAML
file; the Python that runs strata has PyYAML.

The pipeline's identity needs read access to Applications in the cluster's Argo CD namespace, for example:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: strata-read-applications
  namespace: argocd
rules:
  - apiGroups: [argoproj.io]
    resources: [applications]
    verbs: [get, list]
```

Strata itself gets no cluster access: the check runs with the pipeline's `kubectl` credentials, as any verify check
does.

## 3. Add the check to the GitOps step's stage

With the GitOps step named `apps` and the pipeline's checkout of the GitOps repository at `repos/gitops-config`:

```yaml
kind: deployment
spec:
  stages:
    - step: apps
      verify:
        initial_delay: 30        # Argo CD polls git every 3 minutes unless a webhook tells it sooner
        period: 15
        failure_threshold: 40    # about 10 minutes
        checks:
          - name: argo-cd-deployed
            exit_codes: monitoring
            run:
              - python
              - checks/argocd_synced.py
              - --deployment
              - ${deployment:name}
              - --context
              - ${deployment:kube_context}
              - --commit
              - ${output:apps.commit_sha}
              - --file
              - ${output:apps.remote_path}
              - --repo
              - repos/gitops-config
          - name: argo-cd-removed
            when: [destroy]
            exit_codes: monitoring
            run: [python, checks/argocd_synced.py, --deployment, "${deployment:name}", --context, "${deployment:kube_context}"]
```

- `${output:apps.commit_sha}` and `${output:apps.remote_path}` are the GitOps step's outputs: the commit it pushed
  and the file, as `output_file` resolved for this deployment.
- `--repo` is any checkout of the GitOps repository; the check fetches when the commit is not in it yet. On a `path`
  remote it is the remote's `path`.
- `--context` needs `spec.kube_context` on the deployment; leave the two arguments out to use `kubectl`'s current
  context.
- `--namespace` (default `argocd`) and `--name-template` (default `{deployment}-{name}`, as the ApplicationSet names
  them) follow your Argo CD install.
- `exit_codes: monitoring`: 0 passes, 2 means not there yet and is retried, 3 means the check cannot tell (`kubectl`
  or `git` failed) and follows `on_unknown`.

Run `strata validate`: it reports the script missing (`verify_script_missing`) and a token the deployment cannot
give.

## 4. Deploy

```console
$ strata deploy run api-prd --force
  deployed step 'apps' via ArgoCDIntegration
  verify step 'apps': waiting 30s before the first check
  verify step 'apps': check 'argo-cd-deployed' attempt 1 fail: 0/2 Applications deployed; api-prd-api: targetRevision is '1.9.0', not '2.0.0' yet; ...
  verify step 'apps': check 'argo-cd-deployed' attempt 9 fail: 1/2 Applications deployed; api-prd-worker: it is Progressing
  verify step 'apps': check 'argo-cd-deployed' pass after 11 attempt(s): 2 Application(s) synced and healthy for deployment 'api-prd'
  deployed step 'config' via AnsibleIntegration
```

The steps after `apps` run only once Argo CD has deployed it. When the attempts run out the run stops with
`verify_check_failed`, exits 3, and its audit record is `partial`: the file was pushed, and the record says Argo CD
did not deploy it. Nothing is rolled back; Argo CD keeps trying.

## 5. Production with manual sync

When Argo CD does not sync production by itself, nobody syncs during the run and the check would time out. Either
let it report without failing:

```yaml
      verify:
        enforcement: warn
```

or deploy production with `--no-verify` and run `strata deploy verify api-prd` after the sync. `deploy verify` reads
the step's outputs from the workspace's `output_store`, so the workspace needs one.

## 6. After a destroy

`deploy destroy` removes the deployment's file; the ApplicationSet then deletes its Applications. The
`argo-cd-removed` check (`when: [destroy]`) waits until none is left. It reads no `${output:}`, so it needs no
`output_store`: a destroy check's outputs come from the store, read before the first step is destroyed. Whether the workload goes with them depends on the
ApplicationSet (`preserveResourcesOnDeletion`) and the Applications' finalizers, not on strata.
