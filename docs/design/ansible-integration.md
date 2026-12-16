# Ansible Integration — Design

- Status: current
- Last updated: 2026-12-16

## Overview

`tool: ansible` runs a team's Ansible playbook as a deployment step. Strata never writes or changes a playbook: the
team's engineers write the playbooks, roles and templates in their own repository, and strata runs them as they are.
Around the run, strata supplies the inventory, the values (the platform model and the declared `vars`) and the
credentials.

`AnsibleIntegration` (`src/strata/integrations/ansible.py`) is an `InfraIntegration` built like the script
integration ([script-provisioner.md](script-provisioner.md)): one class and a `_KNOWN` entry, no orchestrator change,
as [ADR-0022](../decisions/0022-strata-build-run.md) expects. The reference for the fields is the "Ansible
provisioner" section of [workspace.md](../config/workspace.md#ansible-provisioner); the guide, one case at a time, is
[ansible-provisioner.md](../how-to/ansible-provisioner.md).

## Current Design

### Who it works for

Nothing in the integration is specific to one team: there is no default user, address or provider.

| Case                          | Example                                                                                  | `target` / inventory                            | Connection                                                      |
| ----------------------------- | ---------------------------------------------------------------------------------------- | ----------------------------------------------- | --------------------------------------------------------------- |
| **A cluster**                 | Configure AKS through `kubernetes.core`                                                  | `kube`: `localhost`                             | `local`; the collection uses the deployment's `kube_context`    |
| **A cloud API**               | Azure resources through `azure.azcollection`, DNS, buckets                               | `local`: `localhost`                            | `local`; credentials from the pipeline's own sign-in            |
| **Linux machines**            | Haven's Hearth and Forge, a VM beside a cluster                                          | `hosts`: one host per target resource           | SSH, key from a secret or none                                  |
| **Private machines**          | VMs with no public address                                                               | `hosts`, private addresses                      | SSH through a jump host, or a pipeline agent inside the network |
| **Windows machines**          | A Windows VM                                                                             | `hosts`                                         | WinRM or SSH, set through host variables                        |
| **Many or changing machines** | A scale set, hosts found by tag                                                          | `inventory: FILE`, an inventory plugin          | Whatever the plugin's hosts need                                |
| **The agent itself**          | The pipeline's own self-hosted agent                                                     | `local`                                         | `local`; a play that restarts the agent ends the job running it |

### Principles

1. **Declared values only.** Apart from the platform model, the provisioner names each value the playbook gets,
   secrets included; nothing else reaches it, and nothing goes through the environment or argv. This is
   [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md)'s rule for tools strata
   cannot introspect.
2. **The same split as Terraform.** The build writes the platform model; the deploy writes the declared `vars`.
3. **The inventory follows the step's targets**, unless the team brings its own.
4. **The playbook source is copied as-is.** Strata's template engine never touches it.
5. **Resolved values are text.** Ansible never templates a secret or an output.
6. **Host keys are always checked**, and the team's configuration cannot turn that off.
7. **Secrets stay out of the log.** Strata masks the secrets it resolved in every streamed line, and passes `--diff`
   only when `check` asks for it.

### The `ansible:` block

Required when `tool` is `ansible`, rejected for other tools; it holds only what the integration reads:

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
        hearth:
          address: ${output:infrastructure.hearth_public_ip}
          vars:
            ansible_user: root
        # agents:                          # a map or list output expands into one host per entry
        #   addresses: ${output:bootstrap.agent_private_ip_addresses}
        #   vars: { ansible_user: adoagent, ansible_become: true }
      ssh:
        private_key: ${secret:HETZNER_PRIVATE_KEY}
        known_hosts: ${output:infrastructure.hearth_host_key}   # optional, see "Host keys"
      vars:                                # the only values the playbook receives
        haven_timezone: Europe/Brussels
        borg_passphrase: ${secret:BORG_PASSPHRASE}
      tags: [config]                       # optional --tags
      check: true                          # optional: run --check --diff for a plan preview
      destroy_playbook: hearth-teardown.yml  # optional; without it, destroy is refused

execution:
  - name: hearth_config
    provisioner: hearth_config
    topologies: [hearth]                   # inventory: host `hearth` in group `hearth`
    depends_on: [infrastructure]
```

A literal in `vars` keeps its YAML type; a value that is or contains a token is a string. `properties`, the generic
block v1 left and nothing ever read, is deprecated: it validates with `ansible_properties_deprecated`, and
`deploy run` refuses a deployment with a step whose provisioner sets only `properties` (`ansible_block_missing`)
before any step runs. Init, config and deploy playbooks are separate provisioners and steps, selected with `--stage`.

### Targets and the inventory

| `target`          | Inventory                                                         | Not allowed                       | Gets                                                       |
| ----------------- | ----------------------------------------------------------------- | --------------------------------- | ---------------------------------------------------------- |
| `hosts` (default) | Generated from the step's targets and `hosts`, or `inventory: FILE` | —                                 | SSH key, host-key checking                                 |
| `local`           | `localhost`                                                       | `hosts`, `inventory`, `ssh`       | Nothing more; cloud credentials from the pipeline sign-in  |
| `kube`            | `localhost`                                                       | `hosts`, `inventory`, `ssh`       | The deployment's `kube_context` as `K8S_AUTH_CONTEXT`      |

**Generated inventory.** Each resource the step reaches through `topologies`, `resources` or `namespaces` is a host
in a group named after its topology. `hosts` adds what strata does not know: each resource's `address` and its
connection variables (`ansible_connection: winrm`, a jump host through `ansible_ssh_common_args`). `addresses` takes
a map or list output and expands it: a map entry is host `<resource>_<key>`, a list entry `<resource>_<index>`, each
also in a group named after the resource so a playbook can target them as a whole. Two hosts with one name, or a host
and a group with one name, fail the step before it runs. `strata validate` reports a targeted resource with no
`hosts` entry (`ansible_host_missing`), an entry for no known resource (`ansible_host_unknown`), an entry the step
does not target (`ansible_host_unused`) and a `target: hosts` step that reaches no host
(`ansible_step_without_hosts`).

**`inventory: FILE`** uses the source's own inventory file or plugin instead; never together with `hosts`.

**`target: kube`** reaches the cluster the way Helm does. `deploy run` checks the context is in the kubeconfig before
any step runs, and a deployment that names no `kube_context` is an error in both `strata validate` and `deploy run`
(`ansible_kube_context_unset`): the step must never act on whichever cluster is current on the agent. Helm's missing
context stays a warning. `target: local` gets no context and no check, so a playbook that only calls a cloud API runs
on an agent without the cluster's kubeconfig.

### Values

| File                       | Written                                      | Holds                                                                                                    |
| -------------------------- | -------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `strata.auto.json`         | At build, beside the copied source           | `{"strata": payload}` from `build_strata_payload()`, the payload Terraform gets; secrets as sentinels only |
| `<run>/strata.yml`         | At each run, a private copy of the above     | The same payload, every string tagged `!unsafe`                                                          |
| `<run>/vars.yml`           | At each run                                  | The declared `vars`, resolved; every resolved string tagged `!unsafe`                                    |

Both run files are passed as `-e @file`, the payload first so a declared `vars` entry wins on a name both have.
`strata.auto.json` stays beside the playbook as the readable record of what was passed. Because every resolved value
is `!unsafe`, a `{{` in a secret or an output is never templated, so it cannot break the play or run a lookup on the
control node; Jinja the team writes in `vars` still works.

The deploy report lists the secrets an Ansible step receives, and the output pre-flight checks the outputs it
references; both count only the hosts the step targets. The effective-images report counts every variable in the
payload as delivered.

### Phases

| Integration method | Runs                                                                                                                            |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------- |
| `default_output()` | Build: `strata.auto.json`, no secrets                                                                                           |
| `init()`           | `ansible-galaxy install -r requirements.yml`, collections and roles, into `.strata-ansible/` in the source; `ANSIBLE_COLLECTIONS_PATH` and `ANSIBLE_ROLES_PATH` put the cache first |
| `validate()`       | `ansible-playbook --syntax-check -i localhost,` with the payload; needs no resolved output and contacts no host                 |
| `plan()`           | `would run: ansible-playbook ...`, after checking every value resolves and every target has an address; with `check: true` and a preview asked for, `--check --diff` (only as safe as the modules) |
| `deploy()`         | `ansible-playbook PLAYBOOK -i INVENTORY -e @strata.yml -e @vars.yml [--private-key] [--tags]`, with `STRATA_PHASE` and `STRATA_OUTPUT_FILE` set |
| `output()`         | What the playbook wrote to `STRATA_OUTPUT_FILE`, `_sensitive` marker included, read like a script's                            |
| `destroy()`        | `destroy_playbook`; without it, `supports_destroy` is false and `deploy destroy` refuses the step                              |

Every run writes its inventory, run files, private key and `known_hosts` to one private temporary directory (each
file mode 0600) and removes it afterwards. The key is a file rather than v1's `ssh-agent`: a file works on every
control node and CI runner without an agent process to start and stop. Output is streamed through the line callback;
on failure the message names the hosts the play recap reports unreachable or failed, and a timeout says so. Each step
follows [ADR-0032](../decisions/0032-deploy-time-step-timeout-overrides.md)'s per-step timeouts.

`ANSIBLE_CONFIG` points at the source's `ansible.cfg` when there is one (Ansible ignores one in a world-writable
working directory).

### Outputs from an earlier step

A host address such as `${output:infrastructure.hearth_public_ip}` resolves from the infrastructure step when it ran
in the same invocation, otherwise from the workspace's `output_store`. Without one the reference cannot resolve and
the step fails before contacting anything. A playbook's own outputs feed later steps like a script's; a `_sensitive`
output stays out of the log and is never recorded, so a secret that has to be kept, such as a backup repokey, is
written to a secret store by the playbook or a later step.

### Host keys

For `target: hosts`, strata puts its host-key options first in `ANSIBLE_SSH_ARGS`, followed by the team's own
`ssh_args` from `ansible.cfg` (or Ansible's default). ssh keeps the first value of each `-o` option, so neither
`host_key_checking = False` in `ansible.cfg` nor a host's `ansible_ssh_common_args` can undo them:

- **With `ssh.known_hosts`:** `StrictHostKeyChecking=yes` against a `known_hosts` file in the run directory. Terraform
  cannot read a key cloud-init generates; instead it generates the host key (`tls_private_key`), passes it in through
  cloud-init's `ssh_keys`, and outputs the public half.
- **Without:** `StrictHostKeyChecking=accept-new` against the agent's `~/.ssh/known_hosts` and
  `/etc/ssh/ssh_known_hosts`, pinned so a host's `UserKnownHostsFile=/dev/null` cannot make every key new. A changed
  key on a known host still fails.

`ANSIBLE_HOST_KEY_CHECKING` and `ANSIBLE_PARAMIKO_HOST_KEY_CHECKING` are set too, for the paramiko connection. The
variables that would replace these settings (`ansible_ssh_args`, `ansible_host_key_checking`,
`ansible_ssh_host_key_checking`, `ansible_paramiko_host_key_checking`) are rejected in `hosts` and `vars`.

### Control node

`ansible-playbook` does not run on Windows: `is_available()` is false there and `strata integration check` says so.
Strata deploys Ansible steps from Linux or WSL; a team whose pipeline runs on Windows agents runs its Ansible steps in
a Linux job. The control node must reach the hosts: a private machine needs a jump host or a pipeline agent inside the
network. Strata does not choose the agent or open networks; it reports an unreachable host from the play recap. The
`ansible-core` version is checked through the provisioner's Integration document, like any other tool.

### Supply chain

The `ansible` SBOM collector lists the collections and roles in each provisioner's `requirements` file
(`pkg:ansible/<namespace>/<name>@<version>`, roles with `?type=role`, URL sources as `pkg:generic`). Checkov's
`ansible` framework scans the provisioner's source.

### Out of scope

- **Opening a cloud firewall for the runner.** A pair of script steps cannot guarantee the close on failure, so it
  stays in the pipeline: open the rule, run `strata deploy run`, close it in an `always()` step.
- **Ansible Vault.** Secrets come from strata's stores; a playbook that also uses Vault manages its own password.
- **Docker Compose over SSH.** Delivering a compose step's rendered files and secrets to an Ansible step is not
  supported; a plain-compose target for the compose integration is the better route, and needs its own design.
- **A whole group of values at once** (`vars_from: { prefix: SSO_ }`). Not supported; revisit if a team's lists grow.
- **Credentials for API targets from the Integration document.** The pipeline's own sign-in supplies them; revisit
  once a team needs two subscriptions or clusters in one run.
- **A Windows control node** through an Ansible execution-environment container. Revisit if a team cannot add a Linux
  job.
- **Connections without SSH**, such as Azure run commands. Not documented; revisit if a team needs it.
- **Play-recap counts in `_metrics.json`.** Not recorded; revisit if a dashboard needs them.

## Related Decisions

- [ADR-0070](../decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md): the contract: the team's
  playbook unchanged, the `ansible:` block, declared values, the inventory from the step's targets.
- [ADR-0071](../decisions/0071-ansible-cluster-target-and-untemplated-values.md): `target: kube`, resolved values as
  `!unsafe` text, host-key options in `ANSIBLE_SSH_ARGS`.
- [ADR-0002](../decisions/0002-requirement-interface-injection-grant-lessons-from-v1.md): Ansible values are
  declared, not introspected.
- [ADR-0011](../decisions/0011-topology-and-provisioning-decoupling.md): Ansible is a provisioner, not a module type.
- [ADR-0020](../decisions/0020-v1-consumer-feature-priority.md): the in-strata Ansible provisioner was Tier 2, not
  proven used.
- [ADR-0021](../decisions/0021-integration-layer.md): Ansible under the `infrastructure` capability.
- [ADR-0022](../decisions/0022-strata-build-run.md): a new tool is an integration class and a `_KNOWN` entry.
- [ADR-0023](../decisions/0023-build-output-rendering.md): the sketched contract, whose "all resolved values" this
  design replaces with declared `vars`.
- [ADR-0032](../decisions/0032-deploy-time-step-timeout-overrides.md): per-step timeouts.
- [ADR-0035](../decisions/0035-unified-terraform-projection.md): the `strata` payload.

## History

- **v1 had an Ansible integration nobody used.** Haven ran `ansible-playbook` from GitHub workflows in every version
  and rebuilt in bash what strata gives a step: host lookup, secrets through shell heredocs into YAML, ordering,
  logging. v1's own bugs are the checklist this design was reviewed against: every secret in the environment,
  `k=v` extra vars split on spaces, strata's Jinja rendering the playbook tree, a Galaxy step that crashed on any
  `requirements.yml`, no streaming, no outputs, a bare IP list for an inventory, host-key checking off.
- **An `ansible:` block, not `properties`.** Every other tool-specific block is a named, typed field (`backend`,
  `gitops`, `script`); `properties` was v1's generic placeholder that nothing ever read, so deprecating it changes no
  behaviour.
- **Files, not the environment or `k=v`.** They keep types, need no quoting, and are the only way a secret reaches the
  playbook. JSON files were the first design; they became YAML when values had to carry `!unsafe`, which JSON cannot
  express ([ADR-0071](../decisions/0071-ansible-cluster-target-and-untemplated-values.md)). The playbook gets a
  private copy of the payload for the same reason.
- **Host-key options in `ANSIBLE_SSH_ARGS`, not the environment alone.** The environment beats `ansible.cfg`, but a
  host's `ansible_ssh_common_args` still replaced the options, and a pinned `UserKnownHostsFile=/dev/null` made
  `accept-new` accept anything. First-value-wins on the ssh command line closes both.
- **`target: kube` rather than `kube_context` for every local step, or a flag.** Binding every `target: local` step
  made an Azure-only playbook fail on an agent without the cluster's kubeconfig, a `--stage` run on its own, or an
  agent whose `K8S_AUTH_CONTEXT` named another cluster. A flag (`ansible.kube_context: true`) would have needed a rule
  against `target: hosts`; a third target value allows no invalid combination. Guessing from `requirements` was
  rejected: validate cannot read a remote source, and collections can come from the agent.
- **`--check` is opt-in.** It is unreliable with `command` and `shell` tasks, so a provisioner turns it on only when
  its playbook is safe to check.
- **A key file over `ssh-agent`.** It needs no agent process on the control node, and it is removed with the run
  directory.
- **Several hosts, one playbook.** Duplication between similar hosts' playbooks is fixed with roles in the team's
  repository; strata only needs hosts and groups in the generated inventory, which it has.
- **Outputs and secrets count only targeted hosts.** A step failed its output pre-flight over a host it did not
  target, and the deploy report listed that host's secrets.
- **The review found two hosts with one name silently overwriting each other** (resource `web_0` beside `web`'s
  first address); host and group names are now checked for clashes before the run.
