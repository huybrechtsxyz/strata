# How To: Run an Ansible Playbook as a Pipeline Step (`tool: ansible`)

An `ansible` provisioner runs your team's own playbook as an ordinary step of a workspace. Strata never writes or
changes the playbook: it builds the inventory from the step's targets, passes the values you declare, supplies the
SSH key, and runs `ansible-playbook`. This guide covers the four cases most teams meet:

1. [Configure a Kubernetes cluster through its API](#1-configure-a-cluster-through-its-api) (AKS with `kubernetes.core`).
2. [Configure Linux machines over SSH](#2-configure-linux-machines-over-ssh).
3. [Configure machines whose number comes from a Terraform map](#3-machines-from-a-map-output) (private VMs, a
   non-root user with `become`).
4. [Use your own inventory](#4-use-your-own-inventory) (an inventory plugin, Windows hosts).

The fields are in [workspace.md](../config/workspace.md#ansible-provisioner); the decisions are
[ADR-0070](../decisions/0070-ansible-runs-the-teams-playbook-with-declared-values.md) and
[ADR-0071](../decisions/0071-ansible-cluster-target-and-untemplated-values.md); the design is
[ansible-integration.md](../design/ansible-integration.md).

Ansible runs on a Linux control node: a Linux pipeline agent, a container, or WSL. `strata integration check`
reports it unavailable on Windows.

## Before you start

Pin the version you test with in an `integration` document, as for any tool:

```yaml
kind: integration
meta:
  name: ansible
spec:
  type: ansible
  capabilities: [infrastructure]
  version: ">= 2.16"
```

Keep the playbooks, roles, templates, `ansible.cfg` and `requirements.yml` together in one directory of your
repository; that directory is the provisioner's `source.source_path`, and `build run` copies it unchanged.

## 1. Configure a cluster through its API

A playbook that works through an API needs no hosts and no SSH: it runs against `localhost`. For the deployment's
Kubernetes cluster, use `target: kube`.

```yaml
provisioners:
  - name: aks_config
    tool: ansible
    source: {source_path: ansible/aks}
    ansible:
      playbook: aks-config.yml
      target: kube
      requirements: requirements.yml        # kubernetes.core
      vars:
        ingress_ip: ${output:infrastructure.ingress_ip}
        namespaces: [apps, monitoring]
execution:
  - {name: aks_config, provisioner: aks_config, topologies: [platform], depends_on: [infrastructure]}
```

The deployment's `kube_context` reaches `kubernetes.core` as `K8S_AUTH_CONTEXT`, the same cluster its Helm steps
use. `deploy run` stops before any step when that context is not in the kubeconfig, and `strata validate` and
`deploy run` refuse a deployment that names no `kube_context`: the step never acts on whichever cluster happens to be
current on the agent.

A playbook that only calls a cloud API (`azure.azcollection`) uses `target: local` instead. It gets no
`K8S_AUTH_CONTEXT` and needs no kubeconfig, so it runs on any agent signed in to the cloud.

The playbook reads its values as ordinary variables:

```yaml
- hosts: localhost
  tasks:
    - name: Namespaces
      kubernetes.core.k8s:
        api_version: v1
        kind: Namespace
        name: "{{ item }}"
      loop: "{{ namespaces }}"
```

Azure resources work the same with `azure.azcollection`; it signs in with the pipeline's own identity (`az login`, a
federated credential), not through strata.

## 2. Configure Linux machines over SSH

Each resource the step targets becomes a host. Give each one its address, usually a Terraform output:

```yaml
provisioners:
  - name: hearth_config
    tool: ansible
    source: {source_path: deploy/ansible-hearth}
    ansible:
      playbook: hearth-config.yml
      hosts:
        hearth:
          address: ${output:infrastructure.hearth_public_ip}
          vars: {ansible_user: root}
      ssh:
        private_key: ${secret:HETZNER_PRIVATE_KEY}
        known_hosts: ${output:infrastructure.known_hosts}
      vars:
        borg_passphrase: ${secret:BORG_PASSPHRASE}
        haven_timezone: Europe/Brussels
execution:
  - {name: hearth_config, provisioner: hearth_config, topologies: [hearth], depends_on: [infrastructure]}
```

- The inventory holds host `hearth` in group `hearth` (the topology). A play with `hosts: hearth` reaches it.
- The playbook receives `borg_passphrase` and `haven_timezone`, and nothing else from strata except the `strata`
  platform model. Every secret a playbook needs is listed in `vars`; `strata deploy report` lists them.
- `known_hosts` lines (`address keytype key`) make host-key checking strict. Have Terraform generate the host key
  (`tls_private_key`), hand it to the machine through cloud-init's `ssh_keys`, and output the public line. Without
  `known_hosts`, a new host's key is accepted once and a changed key fails.

Run it:

```console
$ strata deploy run haven-prd --stage hearth_config --dry-run
  would run: ansible-playbook ./hearth-config.yml -i <run>/inventory.yml -e @<run>/strata.yml -e @<run>/vars.yml --private-key <run>/id_key
$ strata deploy run haven-prd --stage hearth_config
```

A step run on its own reads `${output:infrastructure...}` from the workspace's `output_store`: configure one, and
run the infrastructure step once, so the addresses are recorded.

A private host needs a control node that can reach it: run the step from an agent inside its network, or set a jump
host in the host's `vars` (`ansible_ssh_common_args: -o ProxyJump=bastion@203.0.113.5`). A cloud firewall that
must be opened for the run is opened by the pipeline around `strata deploy run`.

## 3. Machines from a map output

When Terraform creates machines with `for_each`, it outputs their addresses as a map. `addresses` expands it:

```text
output "agent_private_ips" {
  value = { for key, vm in azurerm_linux_virtual_machine.agent : key => vm.private_ip_address }
}
```

```yaml
    ansible:
      playbook: agents.yml
      hosts:
        agents:
          addresses: ${output:bootstrap.agent_private_ips}
          vars: {ansible_user: adoagent, ansible_become: true}
      ssh:
        private_key: ${secret:adoagent-ssh-private-key}
```

With `{"build": "10.0.1.4", "release": "10.0.1.5"}` the inventory holds hosts `agents_build` and `agents_release`,
in group `agents` and in each topology group. A list output gives `agents_0`, `agents_1`.

If the machine to configure is the agent the pipeline itself runs on, use `target: local` instead of SSH, and keep
restarts of the agent out of the play: they end the job running it.

## 4. Use your own inventory

An inventory plugin finds hosts strata does not know, by tag for example. Point `inventory` at its configuration:

```yaml
    ansible:
      playbook: patch.yml
      inventory: azure_rm.yml
      requirements: requirements.yml        # azure.azcollection
```

`hosts` is then not used. Windows machines are reached through host variables, with `hosts` or in your inventory:

```yaml
      hosts:
        win_vm:
          address: ${output:infrastructure.win_vm_ip}
          vars:
            ansible_connection: winrm
            ansible_winrm_transport: ntlm
            ansible_user: deploy
            ansible_password: ${secret:WIN_DEPLOY_PASSWORD}
```

## Outputs, previews and destroy

- **Outputs.** The playbook writes a JSON object to the file named by `STRATA_OUTPUT_FILE` (run on the control node,
  `delegate_to: localhost`); later steps read `${output:<step>.<key>}`. Keys listed in `_sensitive` are masked and
  never recorded: write a secret that must be kept to your secret store instead.
- **Previews.** `--dry-run` prints `would run: ...` after resolving every value and address. With `check: true` it
  runs `--check --diff` instead; only set it when your tasks are safe in check mode (`command` and `shell` tasks are
  not). Mark tasks that handle secrets `no_log` and templates that contain them `diff: false`.
- **Destroy.** Set `destroy_playbook`; without it `deploy destroy` refuses the step. It runs with
  `STRATA_PHASE=destroy`.
