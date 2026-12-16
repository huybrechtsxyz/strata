# Ansible Integration - Work

- Status: in-progress
- Last updated: 2026-12-16

## Overview

`tool: ansible` is a known provisioner type in v2, with a typed `properties` block, but no integration runs it: a
step that uses it fails with "a v1 integration type not yet ported to v2". The first real consumer is haven
(`huybrechtsxyz/haven`), whose two Hetzner hosts are set up and, for Hearth, deployed by about 5,100 lines of
playbooks that GitHub workflows run around strata, never through it.

This doc looks at what strata v1 built, what haven actually did with Ansible in v0 to v2, and proposes a design for
v2. Haven is the first consumer, not the shape of the design: the integration has to serve any team, for
configuring a Kubernetes cluster such as AKS through its API as much as for setting up Linux or Windows machines
(see [Who it has to work for](#who-it-has-to-work-for)). Nothing is built yet.

Strata never writes or changes playbooks. The team's engineers write the playbooks, roles and templates in their
own repository; strata runs them as they are and supplies what the run needs around them: the inventory, the
values (the platform model and the declared `vars`) and the credentials.

## What v1 did

Strata v1 (last tag `v1.11.2`) had an `AnsibleIntegration` (a wrapper around `ansible-playbook` and
`ansible-galaxy`), an `AnsibleDeployer` (the deploy steps) and an `AnsibleBuilder` (the build output). Code paths
below are in the `v1.11.2` tree.

| Step                 | What v1 ran                                                                                                                       |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| build                | Copied the playbook source into the build tree, then wrote `strata_*.yml` variable files (workspace, resources, DNS, networks...) |
| setup                | `ansible-galaxy collection install -r requirements.yml`                                                                           |
| check                | `ansible-playbook PLAYBOOK --syntax-check`                                                                                        |
| plan                 | `ansible-playbook PLAYBOOK --check --diff -i INV --private-key KEY -e @strata_*.yml -e k=v ...`                                   |
| apply                | The same, without `--check --diff`                                                                                                |
| destroy              | A playbook named `destroy.yml` by convention, only with `--force`                                                                 |
| output               | Nothing: `{}`                                                                                                                     |

Values reached the playbook three ways: the build-time `strata_*.yml` files, literal `extra_vars` passed as `k=v`,
and every resolved variable, secret, feature and output put into the process environment, read with
`lookup('env', ...)`. The SSH key came from a secret, loaded into a short-lived `ssh-agent` or, as a fallback, a
temporary file. With a `topology:` stage the inventory was an inline host list (`IP,`) read from one Terraform
output (`ip_output_key`, default `server_ip`).

### Good

- **It followed the provisioner shape.** Setup, check, plan, apply and destroy mapped onto the same steps as
  Terraform, so deploy stages could mix tools.
- **The inventory could come from Terraform's outputs.** With a topology, a stale inventory file was never used.
- **No secret was written to disk by the build.** DNS records sourced from a secret were written as names only and
  read from the environment at run time.
- **The SSH key never needed a file** when `ssh-agent` was available, and the temporary file fallback was mode 0600
  and removed afterwards.
- **Git reference pinning** (v1.9.3) applied to the playbook source like any other.

### Bad

- **Nobody used it.** Haven ran `ansible-playbook` from workflows in every version; [ADR-0020](../decisions/0020-v1-consumer-feature-priority.md)
  ranked it Tier 2 for that reason. An earlier haven attempt (`hearth_ansible`, strata v0.0.6) was dropped.
- **The typed `properties` block was never read.** The deployer read the free-form `configuration` map only; the
  docs used `configuration` too. v2 carried the unused typed model over.
- **Every secret went into the environment.** A playbook received all resolved values whatever it needed (v1
  ADR-0084 R1, deferred).
- **Extra vars as `k=v` strings.** Everything was converted with `str()`, and Ansible's `key=value` parser splits
  on spaces and quotes.
- **Strata's Jinja ran over the playbooks.** The build rendered every text file of the copied playbook tree with
  strata's template context, the same engine Ansible uses. `{% %}` blocks, filters and `*.j2` templates were
  evaluated at build time. Helm got an exclusion for this; Ansible never did.
- **The Galaxy step crashed.** `setup()` called `.get()` on a `CommandResult`; tests mocked a dict, so any repo
  with a `requirements.yml` failed with an `AttributeError` in a real run. Only collections were installed, never
  roles.
- **No output was streamed.** The deployer never passed the line callback on, so verbose mode dropped Ansible's
  output and NDJSON had no log lines. The docs described log files that were never written.
- **No outputs.** A playbook could not feed a later stage.
- **The inventory was a bare IP list.** No groups, no host vars, no user, one output key.
- **A dry run could not reach it.** Outputs were collected only after an apply, so `--dry-run` over a Terraform
  stage then an Ansible stage failed with "run the infrastructure stage first".
- **No host-key handling, no recap parsing, no timeout check.** Failures were the return code and stderr only.

## What haven did

Haven's playbooks, then and now (`deploy/ansible-hearth/`, `deploy/ansible-forge/`), split each host into
**init** (packages, Docker or k3s, the `haven` user, SSH hardening, Borg key), **config** (drift: upgrades,
fail2ban, Borg backup script and cron, SMB mounts, Authentik blueprint) and, for Hearth, **deploy** (copy the
compose file strata built, write `.env`, `docker compose up`). Archived playbooks also created S3 buckets and DNS
records at INWX.

Each workflow repeats the same scaffolding around one playbook:

1. Look up the server IP from the Hetzner API by name, although Terraform already outputs it
   (`hearth_public_ip`, `forge_public_ip`).
2. Write the SSH key to a file, open a temporary firewall rule for the runner, close it in an `always()` step.
3. Get secrets with `strata values get ... --output json` and write them into a vars file with a shell heredoc.
4. Run `ansible-playbook -i "IP," -e @vars.yml`.

### Good

- **The init / config / deploy split** is clear, and init and config are mostly idempotent (guards before
  installing k3s or initialising Borg).
- **Secret hygiene in the playbooks:** `no_log` on secret tasks, `.env` at 0600, temporary vars files removed.
- **Hearth's deploy derives its secret list from the build.** It reads the `${secret:KEY}` tokens left in the
  compose file strata rendered, asserts each one was supplied and writes `.env`; there is no list to keep in step.
- **The firewall rule is always closed.**

### Bad

- **Strata was bypassed**, so everything strata gives a step was rebuilt in bash: host lookup, secrets, ordering,
  logging, audit. A second copy of the root SSH key lives in GitHub Secrets because the workflows bypass Infisical.
- **Secrets through shell heredocs into YAML.** A quote or newline in a secret breaks the file or injects YAML.
- **Placeholder inventories** (`HEARTH_IP`) and four copies of `ansible.cfg`; nothing generates them.
- **Hand-kept lists.** `deploy-hearth-config.yml` lists the 14 keys the config playbook needs.
- **Secrets in logs.** The Borg repokey is printed with `debug` on every config run, to be copied from the log
  into Vaultwarden by hand.
- **Not idempotent where it matters most.** `changed_when: true` on `compose up`, `fuser -k 80/443` and fixed
  restarts on every deploy, and "one-time, remove this task" kubectl deletions that still run.
- **No host-key checking** (`host_key_checking=false`).
- **No check in CI**: no syntax check or lint of the playbooks.
- **Post-deploy work for Forge** (Authentik registration, Nextcloud `occ`, Kavita settings) is about 330 lines of
  workflow bash, because there is no step to put it in.

These playbook bugs are haven's, not strata's, and are listed under [Haven follow-ups](#haven-follow-ups).

## Proposed design

A `tool: ansible` provisioner whose `AnsibleIntegration` is an `InfraIntegration`, built like the script
integration ([script-provisioner.md](../design/script-provisioner.md)): no orchestrator change, one class and a
`_KNOWN` entry, as [ADR-0022](../decisions/0022-strata-build-run.md) expects. The design keeps what worked in v1
(provisioner steps, hosts from Terraform outputs, no secret in the build) and fixes what did not.

### Who it has to work for

Haven's case (two Linux hosts with public addresses, SSH as root) is one of several. The design covers these
cases, and nothing in it is specific to haven: no default user, no default address, no provider:

| Case                          | Example                                                                  | Inventory                                        | Connection                                                  |
| ----------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------ | ----------------------------------------------------------- |
| **API targets**               | Configure AKS (`kubernetes.core`), Azure resources (`azure.azcollection`), DNS, buckets | `localhost` only                                 | `local`; the collection talks to the API                    |
| **Linux machines**            | Haven's Hearth and Forge, a VM a team needs beside its cluster           | One host per target resource                     | SSH, key from a secret or none                              |
| **Private machines**          | VMs with no public address                                               | One host per target resource, private addresses  | SSH through a jump host, or a pipeline agent inside the network |
| **Windows machines**          | A Windows VM                                                             | One host per target resource                     | WinRM or SSH, set through host variables                    |
| **Many or changing machines** | A scale set, hosts found by tag                                          | An inventory plugin file (`azure_rm.yml`)        | Whatever the plugin's hosts need                            |

The first case needs no hosts at all and is the most likely use outside haven, so P1 builds it alongside SSH.

A check against an Azure estate found no Ansible today and one kind of VM: the
pipeline's own self-hosted agent, private address only, signed in as a non-root user, set up by Terraform through
Azure run commands rather than SSH. It adds four needs any team can have:

- **A variable number of hosts.** The machines come from a Terraform `for_each`, and their addresses from one
  map output (`agent_private_ip_addresses`). A `hosts` entry has to accept a map or list output and expand it
  into one host per entry.
- **A non-root user with `become`.** No default user; `ansible_user` and `ansible_become` are host variables like
  any other.
- **Configuring the machine strata runs on.** When the target is the pipeline agent itself, `target: local` fits,
  and a play that restarts the agent ends the job running it.
- **Reach depends on where the step runs.** The layer that creates a private VM may run on a pool outside its
  network. Strata does not choose the agent; a team runs the Ansible step from a job that can reach the hosts.

### Principles

1. **Declared values only.** Apart from the platform model (principle 2), the provisioner names each value the
   playbook gets, secrets included; nothing else reaches it. This is
   [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md)'s rule for tools
   strata cannot introspect, and it closes v1's "every secret in the environment".
2. **Two JSON files, the same split as Terraform.** Never `k=v`, never the environment:
   - **At build time, the platform model.** `strata.auto.json` in the build tree holds `{"strata": payload}`,
     the payload Terraform's `strata.auto.tfvars.json` carries, from the same `build_strata_payload()`
     ([ADR-0035](../decisions/0035-unified-terraform-projection.md)): workspace, resources, namespaces,
     variables, flags. No secrets; a secret-backed field stays empty, because Ansible has no equivalent of
     Terraform's `var.strata_secrets` lookups. Playbooks read `strata.resources.hearth...`, one model across
     tools, as v1's `strata_*.yml` files gave.
   - **At deploy time, the declared `vars`.** Written in a private temporary directory, mode 0600, removed
     afterwards, the only way a secret reaches the playbook.

   Both are passed as `-e @file`, the payload first so a declared `vars` entry wins on a name both have. JSON keeps
   types and needs no quoting.
3. **The inventory follows the step's targets.** Every v2 step already names its targets (`topologies`,
   `resources`, `namespaces`). With `target: hosts`, each resource the step reaches is a host, in a group named
   after its topology, and the provisioner's `hosts` map adds what strata does not know: each resource's address
   and connection variables (`ansible_connection: winrm`, a jump host), which take tokens such as
   `${output:infrastructure.hearth_public_ip}`. With `target: local` the inventory is `localhost` alone and the
   playbook reaches its targets through their APIs; `target: kube` is the same, against the deployment's cluster.
   `inventory: FILE` uses the source's own file or inventory plugin instead; never more than one of these.
4. **The playbook source is copied as-is.** Strata's template engine never touches it.
5. **Output is streamed** through the line callback, like every other integration, and the play recap is read for
   the step summary.
6. **A playbook can return outputs** through `STRATA_OUTPUT_FILE`, like a script. A secret marked `_sensitive`
   stays out of the log and can feed a later step in the same run, but strata never records a sensitive output,
   so a secret that has to be kept, such as the Borg repokey, must be written to a secret store by the playbook
   or a later step.
7. **Secrets stay out of the log.** Strata masks the secrets it resolved in every streamed line, but not a secret
   created on the host (the Borg repokey) or a file a task prints. Strata never passes `--diff` unless `check`
   asks for it, and a playbook must set `no_log` on tasks that handle such secrets and `diff: false` on templates
   that contain them (`.env`).

### Schema sketch

An `ansible:` block, required when `tool` is `ansible`, replaces the unused `properties` block (see open
question 1):

```yaml
provisioners:
  - name: hearth_config
    tool: ansible
    source:
      source_path: deploy/ansible-hearth
    ansible:
      playbook: hearth-config.yml
      requirements: requirements.yml      # optional; collections and roles
      target: hosts                        # hosts (default) | local | kube; or `inventory: FILE`
      hosts:                               # per target resource
        hearth:                            # the resource name, reached through the step's targets
          address: ${output:infrastructure.hearth_public_ip}
          vars:
            ansible_user: root
        # agents:                          # a map or list output expands into one host per entry
        #   addresses: ${output:bootstrap.agent_private_ip_addresses}   # hosts agents_build, agents_...
        #   vars: { ansible_user: adoagent, ansible_become: true }
      ssh:
        private_key: ${secret:HETZNER_PRIVATE_KEY}
        known_hosts: ${output:infrastructure.hearth_host_key}   # optional, see "Host keys"
      vars:                                # the only values the playbook receives
        haven_timezone: Europe/Brussels
        borg_passphrase: ${secret:BORG_PASSPHRASE}
        authentik_secret_key: ${secret:AUTHENTIK_SECRET_KEY}
      tags: [config]                       # optional --tags
      check: true                          # optional: run --check --diff for a plan preview
      destroy_playbook: hearth-teardown.yml  # optional; without it, destroy is refused

execution:
  - name: hearth_config
    provisioner: hearth_config
    topologies: [hearth]                   # inventory: host `hearth` in group `hearth`
    depends_on: [infrastructure]
```

A step target with no `hosts` entry is an error: strata cannot connect to a resource it has no address for.

An API target, configuring an AKS cluster, needs no hosts, key or host keys:

```yaml
provisioners:
  - name: aks_config
    tool: ansible
    source:
      source_path: ansible/aks
    ansible:
      playbook: aks-config.yml
      target: kube                         # localhost, against the deployment's kube_context
      requirements: requirements.yml       # kubernetes.core
      vars:
        cluster_name: ${output:infrastructure.aks_name}
        ingress_ip: ${output:infrastructure.ingress_ip}

execution:
  - name: aks_config
    provisioner: aks_config
    topologies: [platform]
    depends_on: [infrastructure]
```

With `target: kube` the cluster is reached the way Helm reaches it: the deployment's `kube_context`, which
`kubernetes.core` reads from `K8S_AUTH_CONTEXT` (as Helm reads `HELM_KUBECONTEXT`). `deploy run` checks the
context is in the kubeconfig before any step runs, and a deployment that names none is an error in `strata validate`
and `deploy run` (`ansible_kube_context_unset`): the step must never act on whichever cluster is current on the
agent. `target: local` gets no context and no check, so a playbook that only calls a cloud API runs on an agent
without the cluster's kubeconfig (open question 12). Cloud credentials for `azure.azcollection` and similar come
from the environment the pipeline already signs in with (`az login`, a federated identity), never from strata's
vars file.
Init, config and deploy stay separate playbooks, so they are separate provisioners and steps, selected with
`--stage` as today.

### Steps

| Integration method | Runs                                                                                                                          |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| `default_output()` | Build: `strata.auto.json` = `{"strata": build_strata_payload(graph)}`, no secrets, beside the copied source                  |
| `init()`           | `ansible-galaxy install -r requirements.yml`, collections and roles, when `requirements` is set; `ANSIBLE_ROLES_PATH` and `ANSIBLE_COLLECTIONS_PATH` point at a cache |
| `validate()`       | `ansible-playbook --syntax-check -i localhost,`; needs no resolved output and contacts no host                                |
| `plan()`           | "would run: ..." by default; with `check: true` and a preview asked for, `--check --diff` (only as safe as the modules)      |
| `deploy()`         | `ansible-playbook PLAYBOOK -i INVENTORY -e @strata.auto.json -e @VARS [--tags]` with `STRATA_PHASE` and `STRATA_OUTPUT_FILE` set                  |
| `output()`         | What the playbook wrote to `STRATA_OUTPUT_FILE`, `_sensitive` marker included, read like the script's                       |
| `destroy()`        | `destroy_playbook` when set; otherwise `supports_destroy` is false and `deploy destroy` refuses the step                      |

The inventory, vars file and private key are written together in one temporary directory per run, removed in a
`finally`. The key is a file (mode 0600) rather than v1's `ssh-agent`: a file works on every control node and in
every CI runner without an agent process to start and stop, and it is gone when the directory is.

`ANSIBLE_CONFIG` points at the source's `ansible.cfg` when there is one. Strata overrides only host-key checking,
through environment variables, which take precedence over the file: haven's `ansible.cfg` sets
`host_key_checking=false`, which would otherwise cancel the next section.

Each step follows [ADR-0032](../decisions/0032-deploy-time-step-timeout-overrides.md)'s per-step timeouts, like
every other integration: an init playbook that upgrades packages needs more than the default.

### Outputs from an earlier step

A host address such as `${output:infrastructure.hearth_public_ip}` resolves from the infrastructure step when it
ran in the same invocation. A step run on its own (`--stage hearth_config`) reads it from the workspace's
`output_store`, which records every non-sensitive output of the last apply. Without an output store the
reference cannot resolve and the step fails before contacting anything; this is v1's "run the infrastructure
stage first", now with a fix. Haven configures no output store today, so P1 needs one.

### Host keys

v1 and haven both turned host-key checking off. Proposed: `ssh.known_hosts` takes the host's public key, written
to a `known_hosts` file in the temporary directory with `StrictHostKeyChecking=yes`. Terraform cannot read a key
cloud-init generates; instead it generates the host key (`tls_private_key`), passes it in through cloud-init's
`ssh_keys`, and outputs the public half. Without it, `accept-new`, so a changed key on a known host still fails. Off is never
the default.

### Control node

`ansible-playbook` does not run on Windows. `is_available()` is false there, and `strata integration check`
says so; strata deploys Ansible steps from Linux or WSL only. Haven's workflows already run on Linux; a team whose
pipeline runs on Windows agents needs a Linux job for its Ansible steps (open question 8).

The control node must reach the hosts: a private machine needs either a jump host (`ansible_ssh_common_args` in
its host variables) or a pipeline agent inside the network. Strata does not open networks; it reports an
unreachable host from the play recap.

The `ansible-core` version is checked through the provisioner's Integration document, like any other tool, so
each team pins the version it tested.

### What stays outside strata

- **Opening the cloud firewall for the runner.** Haven's temporary Hetzner rule is specific to its CI; a script step
  before the Ansible step could open it, but nothing would close it on failure (open question 4). Until that is
  answered the workflow opens the rule, runs `strata deploy run`, and closes it in an `always()` step.
- **Ansible Vault.** Secrets come from strata's stores; a playbook that also uses Vault manages its own password.

## Phases

| Phase | Scope                                                                                                                                                                      |
| ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| P1    | `AnsibleIntegration`: the `ansible:` schema, `target: hosts` and `target: local` (`target: kube` since question 12), inventory from step targets (one address, or a map or list output through `addresses`), `strata.auto.json` payload and JSON vars file, SSH key, streaming, recap summary, timeouts, `validate`/`plan`/`deploy`. Haven's `hearth-config` runs through `strata deploy run`; haven first needs an `output_store`, and its workflow opens and closes the firewall around the call |
| P2    | `requirements` install with a cache, `STRATA_OUTPUT_FILE` outputs, `destroy_playbook`, host keys, `inventory: FILE` with inventory plugins, Windows hosts (WinRM host variables, documented and tested) |
| P3    | Audit and supply chain: ansible-core and collection versions in the SBOM (the deferred `ansible` collector), recap counts in `_metrics.json`, Checkov's `ansible` framework on the source |
| P3b   | Docs for other teams: a how-to per case in [Who it has to work for](#who-it-has-to-work-for), each with a tested example under `tests/` |
| P4    | Hearth deploy through strata: deliver the compose step's rendered files and the secrets they reference to an Ansible step (open question 5)                               |
| P5    | Code review of the whole integration against this doc, before it graduates to `docs/design/`: secret handling (vars file, key, temporary directory, logs, `--diff` and host-created secrets never printed), the generated inventory, host keys, streaming and error paths, and the v1 bugs listed above, each checked as not repeated; each case in [Who it has to work for](#who-it-has-to-work-for) checked to have no haven-specific default |

### Progress

P1, P2, P3, P3b and P5 are built on `feat/ansible`; P4 waits on open question 5.

- **P3:** the `ansible` SBOM collector lists the collections and roles in each provisioner's `requirements` file
  (`pkg:ansible/<namespace>/<name>@<version>`, roles with `?type=role`, URL sources as `pkg:generic`). Checkov's
  `ansible` framework already scans Ansible provisioner sources. Recap counts in `_metrics.json` are not built.
- **P5:** the code review found nine issues; eight were fixed at once:
  - a provisioner with only `properties` crashed `deploy run`; it is now the step error `ansible_block_missing`;
  - a host's `ansible_ssh_common_args` replaced strata's host-key options. They now go first in `ANSIBLE_SSH_ARGS`,
    ahead of the team's own `ssh_args`, and `ansible_ssh_args` and the `host_key_checking` variables are rejected;
  - Ansible templated resolved values, so a `{{` in a secret broke the play and one in an output could run a lookup
    on the control node. The run's files are now YAML with every resolved value tagged `!unsafe`;
  - two hosts with one name (resource `web_0` beside `web`'s first address) silently overwrote each other; a host
    and a group with one name are refused too;
  - the effective-images report counted artifact variables an Ansible step receives through `strata` as
    undelivered;
  - the known_hosts path was not quoted;
  - the syntax check ran without the `strata` payload;
  - line endings of the edited files.

  The ninth, every `target: local` step bound to the deployment's `kube_context`, became question 12, now decided:
  `target: kube`.
- **Changes to ADR-0070,** recorded in
  [ADR-0071](../decisions/0071-ansible-cluster-target-and-untemplated-values.md):
  - Forced by the `!unsafe` fix: the run's files are YAML, not JSON, and the playbook gets the payload as a private
    copy (`<run>/strata.yml`), not `strata.auto.json` itself, which stays beside the playbook as the readable
    record of what was passed. The same `strata` payload, then the declared `vars`.
  - Question 12: a third target, `kube`, and the deployment's `kube_context` reaches only it, not every
    `target: local` step.
  - Host-key options in `ANSIBLE_SSH_ARGS` instead of the environment alone, with the known-hosts files pinned.

## Related Decisions

- [ADR-0071](../decisions/0071-ansible-cluster-target-and-untemplated-values.md): `target: kube`, resolved values
  as `!unsafe` text, host-key options in `ANSIBLE_SSH_ARGS`.
- [ADR-0070](../decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md): the contract this doc
  designs: the team's playbook unchanged, the `ansible:` block, declared values, two JSON files, the inventory
  from the step's targets.

- [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md): `${var:}` tokens over
  Jinja; Ansible values are declared, not introspected.
- [ADR-0011](../decisions/0011-topology-and-provisioning-decoupling.md): one `ProvisionerType` enum including
  ansible; Ansible is a provisioner, not a module type.
- [ADR-0020](../decisions/0020-v1-consumer-feature-priority.md): the in-strata Ansible provisioner was Tier 2, not
  proven used; `values get` into extra-vars files was Tier 1.
- [ADR-0021](../decisions/0021-integration-layer.md): Ansible is in the "import later" list under the
  `infrastructure` capability.
- [ADR-0022](../decisions/0022-strata-build-run.md): adding Ansible needs only an integration class and a `_KNOWN`
  entry.
- [ADR-0032](../decisions/0032-deploy-time-step-timeout-overrides.md): per-step timeout overrides, which Ansible
  steps follow.
- [script-provisioner.md](../design/script-provisioner.md): the integration this one is modelled on
  (`STRATA_PHASE`, `STRATA_OUTPUT_FILE`, `plan_args`, `destroy_args`).
- [ADR-0035](../decisions/0035-unified-terraform-projection.md): the `strata` payload, which Ansible's
  `strata.auto.json` reuses.
- [ADR-0023](../decisions/0023-build-output-rendering.md): the sketched `AnsibleIntegration` contract
  (`extra-vars.json` from `extra_vars` and resolved values); this design replaces "all resolved values" with
  declared `vars`.

## Remaining Work / Open Questions

1. ~~**`ansible:` block or the existing `properties`?**~~ Decided: an `ansible:` block. Every other tool-specific
   provisioner block is a named, typed field (`backend` for terraform and opentofu, `gitops` for argocd and flux,
   `script` for script); `properties` is the only generic name, and v1's placeholder that nothing has ever read.
   `ansible:` follows `script:`, the newest block: required for its tool, rejected for other known tools, holding
   only what the integration reads. `properties` stays for one minor release with a deprecation warning, then is
   removed; since nothing reads it, no behaviour changes.
2. ~~**Do `vars` keep their types?**~~ Decided: a literal keeps its YAML type (number, boolean, list, map) in the
   JSON vars file; a value that is or contains a token is a string, since tokens resolve to strings. v1's
   `extra_vars` was string-only.
3. **A whole group of values at once?** Haven's config playbook needs 14 secrets. Listing each is the point of
   principle 1, but a `vars_from: { prefix: SSO_ }` could be added later if lists grow.
4. **Firewall open and close around a step.** A pair of script steps cannot guarantee the close. Is a step-level
   "always run after" hook worth designing, or does this stay in the workflow? P1 keeps it in the workflow.
5. **Hearth deploy (P4).** Strata's compose deployer targets Swarm; Hearth runs plain `docker compose` over SSH.
   Either the Ansible step receives another step's build output and referenced secrets, or the compose
   integration gets an SSH/plain-compose target and Ansible is not needed for Hearth at all. The second is
   probably cleaner; needs its own look.
6. ~~**Plan by default?**~~ Decided: off. `plan()` prints "would run: ..." unless the provisioner sets
   `check: true` and a preview is asked for; then it runs `--check --diff`. `--check` is unreliable with
   `command`/`shell` tasks, which haven uses a lot, so a provisioner opts in only when its playbook is safe to
   check.
7. **Several hosts, one playbook.** Init for Hearth and Forge is about 80% the same. Roles in haven would fix the
   duplication; strata only needs hosts and groups in the generated inventory, which the sketch already has.

8. **Windows pipeline agents.** A team whose pipeline runs strata on Windows cannot run Ansible steps there. Is a
   Linux job for those steps enough, or should strata run `ansible-playbook` in a container (an Ansible
   execution environment image) when the control node is Windows? A container would also pin the collections
   with the image.
9. **Credentials for API targets.** P1 relies on the pipeline's own sign-in (`az login`, `KUBECONFIG`). Should
   the Integration document's authentication supply them, as it does for other tools, once a team needs two
   subscriptions or clusters in one run?
10. ~~**Hosts named in a map output.**~~ Decided: a map entry is host `<resource>_<key>`, a list entry
    `<resource>_<index>`; each joins a group named after the resource as well as the topology group, so a playbook
    can target the resource's hosts as a whole.
11. **A connection without SSH.** Azure estates that avoid SSH configure VMs through run commands. An Ansible
    connection plugin for that exists outside the core collections; is it worth a documented case, or is SSH
    from an agent inside the network enough?

12. ~~**`kube_context` for every local step?**~~ Decided: `target: kube`. Binding every `target: local` step to
    the deployment's `kube_context` made a playbook that only calls Azure fail on an agent without the cluster's
    kubeconfig: a `--stage` run on its own, a run with no Helm step, or an agent whose `K8S_AUTH_CONTEXT` names
    another cluster. A third `target` value says what the step works on, as `hosts` and `local` do, and allows no
    invalid combination, where an `ansible.kube_context: true` flag would have needed a rule against
    `target: hosts`. `kube` runs like `local` (localhost, no `hosts`, `inventory` or `ssh`) and adds
    `K8S_AUTH_CONTEXT`, the kubeconfig check, and an error when the deployment names no context; Helm's missing
    context stays a warning. Guessing from `requirements` (does it list `kubernetes.core`?) was rejected: validate
    cannot read a remote source, and collections can come from the agent.

## Haven follow-ups

Bugs in haven's playbooks and workflows, independent of strata. They can be fixed now:

- The Borg repokey is printed to CI logs on every config run (`hearth-config.yml`, the `debug` tasks after the
  repokey export).
- The backup cron is installed for `root` but checked with `crontab -u haven`, so the check never finds it.
- Secrets go into YAML through unquoted shell heredocs; use `jq` or `strata values get --output json` written
  straight to the file.
- "One-time" kubectl deletions in `forge-config.yml` still run on every config run.
- `.github/CONTRIBUTING.md` and the changelog point at the old `deploy/ansible-{init,config,deploy}` paths, and
  `docs/guides/index.md` says `deploy-infra.yml` provisions S3, which it no longer does.

## Changelog

- 2026-12-16: Open question 12 decided: `target: kube` binds the deployment's `kube_context`; `target: local` no
  longer does. ADR-0071 records it with the `!unsafe` files and the host-key options. The review of this change:
  outputs and secrets counted only for the hosts a step targets, the `properties` check moved before any step,
  known-hosts files pinned, paramiko's host-key variable rejected.
- 2026-12-15: P1, P2, P3, P3b built, and P5's code review done with eight of nine findings fixed (see Progress).
  Resolved values reach Ansible tagged `!unsafe`; host-key options moved to `ANSIBLE_SSH_ARGS`. Open question 12.
- 2026-12-15: ADR-0070 records the contract. Open question 10 decided (host names and groups from a map
  output). Status in-progress: P1 can start.
- 2026-12-15: Overview says outright that strata runs the team's playbooks and never writes them.
- 2026-12-15: Principle 2: the same split as Terraform, the build-time `strata` payload (ADR-0035) in
  `strata.auto.json` plus the deploy-time file of declared `vars`.
- 2026-12-15: Checked against two teams' playbooks: hosts from a map or list output (`addresses`), non-root user
  with `become`, configuring the agent itself, reach depends on the agent; open questions 10 and 11.
- 2026-12-15: Made general for any team: the cases it must serve (API targets such as AKS, Linux, private and
  Windows machines, inventory plugins), `target: hosts | local`, `kube_context` reuse, an AKS example, the
  control node's reach, P1 to P5 updated, open questions 8 and 9.
- 2026-12-15: Open questions 2 (literals keep their type, tokens are strings) and 6 (`--check` off by default)
  decided.
- 2026-12-15: Review fixes. Inventory from the step's targets, `hosts` keyed by resource; outputs from an earlier
  step need an `output_store`; sensitive outputs are not recorded, so kept secrets go to a secret store; new
  principle 7 (no secret in the log, `--diff` off); `ansible.cfg` host-key override; host key generated by
  Terraform; Galaxy cache through environment variables; syntax check with `-i localhost,`; why a key file over
  `ssh-agent`; timeouts; P1 prerequisites; ADR-0032 and the script provisioner in Related Decisions.
- 2026-12-15: Open question 1 decided (`ansible:` block, `properties` deprecated). Added P5, a code review of the
  whole integration.
- 2026-12-14: Created. Review of strata v1's Ansible support and haven's playbooks; first design proposal.
