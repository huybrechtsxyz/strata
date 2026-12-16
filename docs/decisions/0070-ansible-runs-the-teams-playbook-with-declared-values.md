# Ansible runs the team's playbook with declared values, through an `ansible:` block

- Status: accepted — which target gets `kube_context`, the two JSON files and how host keys are enforced were later changed, see [ADR-0071](0071-ansible-cluster-target-and-untemplated-values.md)
- Date: 2026-12-15
- Related: [ADR-0002](0002-requirement-interface-injection-grant-lessons-from-v1.md) (declared, not introspected),
  [ADR-0011](0011-topology-and-provisioning-decoupling.md) (Ansible is a provisioner),
  [ADR-0020](0020-v1-consumer-feature-priority.md) (Ansible was Tier 2),
  [ADR-0022](0022-strata-build-run.md) (a new tool is an integration class),
  [ADR-0023](0023-build-output-rendering.md) (the sketched contract this replaces),
  [ADR-0035](0035-unified-terraform-projection.md) (the `strata` payload),
  [script-provisioner.md](../design/script-provisioner.md) (the integration this one follows),
  [ansible-integration.md](../design/ansible-integration.md) (design)

## Context and Problem Statement

`tool: ansible` is a known provisioner type, with a typed `properties` block (`playbook`, `inventory`,
`ssh_private_key_secret`, `extra_vars: dict[str, str]`), but no integration runs it. Teams that use Ansible run
`ansible-playbook` from their pipelines around strata: haven's workflows look up host addresses that Terraform
already outputs, write secrets into vars files through shell heredocs, and keep hand-made lists of the keys each
playbook needs. Ansible is wanted beyond haven too: configuring a Kubernetes cluster such as AKS through its API,
and machines where Ansible fits better than Terraform or Helm.

Strata v1 ran Ansible, and nobody used it. Its typed `properties` were never read; every resolved value, secrets
included, went into the process environment; extra vars were `k=v` strings; strata's Jinja ran over the playbooks
at build time; the inventory was a bare list of addresses from one output; output was not streamed and a playbook
could return nothing.

How should strata run Ansible, so that a team's existing playbooks work unchanged and no value or secret reaches
them that they did not ask for?

## Considered Options

- **Port v1**: `properties` and `configuration`, every resolved value in the environment, `k=v` extra vars, a
  build step that writes `strata_*.yml` files.
- **Stay outside strata**: teams run `ansible-playbook` themselves and get values with `strata values get`, as
  [ADR-0020](0020-v1-consumer-feature-priority.md) ranked Tier 1.
- **A new contract**: an `ansible:` block like `script:`, values the provisioner declares, an inventory built
  from the step's targets.

## Decision Outcome

Chosen: **a new contract**, because it keeps what v1 got right (provisioner steps, hosts from Terraform outputs, no
secret in the build), removes what made v1 unsafe or unused, and gives pipelines one `strata deploy run` instead of
the scaffolding each one repeats today.

- **Strata runs the team's playbook and never writes or changes it.** The source is copied as it is; strata's
  template engine never renders it. Strata supplies the inventory, the values and the credentials, and runs the
  team's `ansible.cfg` and `requirements.yml`.
- **An `ansible:` block**, required when `tool` is `ansible` and rejected for other known tools, as `script:` is
  for `script`. It holds only what the integration reads: `playbook`, `target`, `hosts` or `inventory`, `ssh`,
  `vars`, `requirements`, `tags`, `check`, `destroy_playbook`. `properties` is deprecated: it keeps validating with
  a warning for one minor release, then is removed. Nothing has ever read it, so no behaviour changes.
- **Declared values only.** Apart from the platform model below, the playbook receives exactly the `vars` the
  provisioner lists, secrets included, and nothing reaches it through the environment. A literal keeps its YAML
  type; a value that is or contains a token is a string.
- **Two JSON files, the same split as Terraform.** At build time, `strata.auto.json` holds the `strata` payload
  Terraform's `strata.auto.tfvars.json` carries ([ADR-0035](0035-unified-terraform-projection.md)), with no
  secrets; a secret-backed field stays empty. At deploy time, the declared `vars` go into a file in a private
  temporary directory, mode 0600, removed after the run. Both are passed as `-e @file`, the payload first, so a
  declared value wins.
- **The inventory follows the step's targets.** With `target: hosts` (the default), each resource the step reaches
  is a host, in a group named after its topology; `hosts` gives each resource its address and connection
  variables. An address that resolves to a map output expands into one host per entry, named
  `<resource>_<key>` (a list: `<resource>_<index>`), each in a group named after the resource as well as the
  topology group. With `target: local` the inventory is `localhost` alone, for playbooks that reach their targets
  through an API, and the deployment's `kube_context` reaches `kubernetes.core` as `K8S_AUTH_CONTEXT`.
  `inventory: FILE` uses the team's own file or inventory plugin instead. Exactly one of the three.
- **Host keys are checked.** With `ssh.known_hosts` strictly, otherwise `accept-new`; never off. Strata sets this
  through the environment, which overrides the team's `ansible.cfg`.
- **No plan by default.** `plan()` shows what would run; `--check --diff` runs only when the provisioner sets
  `check: true` and a preview is asked for, because check mode is only as safe as the playbook's modules.
- **A playbook can return outputs** through `STRATA_OUTPUT_FILE`, as a script does.
- **Linux control nodes only.** `ansible-playbook` does not run on Windows; the integration is unavailable there
  and says so.

### Consequences

- Good, because a team's playbooks run unchanged, and the scaffolding pipelines repeat today (host lookup, secrets
  into vars files, logging) moves into one step that is planned, logged and audited like the others.
- Good, because a playbook can no longer receive a secret it did not ask for, and no secret passes through a
  shell, an argument list or the build tree.
- Good, because one model reaches Terraform and Ansible alike: a playbook reads the same `strata` payload a root
  module does.
- Bad, because a playbook that needs many secrets lists each one in `vars`. That list is the point of the
  contract, but it is longer than v1's "everything".
- Bad, because a step run on its own reads host addresses from the workspace's `output_store`, which a team has to
  configure first; without one, the step fails before contacting a host.
- Bad, because teams whose pipelines run strata on Windows agents need a Linux job for their Ansible steps.
- Bad, because `properties` is removed after a minor release of warnings; a configuration that sets it must move
  to `ansible:`.
