# Ansible reaches the cluster only with `target: kube`, and gets resolved values as text

- Status: accepted
- Date: 2026-12-16
- Related: [ADR-0070](0070-ansible-runs-the-teams-playbook-with-declared-values.md) (the contract this changes),
  `ansible-integration.md` (work doc, open question 12 and the P5 review)

## Context and Problem Statement

[ADR-0070](0070-ansible-runs-the-teams-playbook-with-declared-values.md) set the Ansible contract. Building and
reviewing it showed three parts that do not hold:

- **Every `target: local` step got the deployment's `kube_context`**, and `deploy run` required it in the
  kubeconfig. A playbook that only calls a cloud API (`azure.azcollection`) then failed on an agent without the
  cluster's kubeconfig: a `--stage` run on its own, a run with no Helm step, or an agent whose `K8S_AUTH_CONTEXT`
  names another cluster.
- **Values went to Ansible as two JSON files.** Ansible renders any string holding `{{` or `{%`, so a `{{` in a
  secret broke the play, and one in an upstream output could run a lookup (`lookup('pipe', ...)`) on the control
  node.
- **Host-key checking was set through the environment.** A host's `ansible_ssh_common_args` outranks the
  environment, so a jump host's options replaced strata's and dropped the check.

## Considered Options

For the cluster:

- **Keep binding every local step**, with a missing context as a warning instead of an error.
- **A flag**, `ansible.kube_context: true`, valid only with `target: local`.
- **A third target**, `target: kube`.
- **Guess from `requirements`**: bind when it lists `kubernetes.core`.

For the values: JSON with Ansible's `__ansible_unsafe` encoding, or YAML with the documented `!unsafe` tag.

## Decision Outcome

- **`target: kube` reaches the deployment's cluster; `target: local` does not.** A third target says what the step
  works on, as `hosts` and `local` do, and allows no invalid combination, where a flag would need a rule against
  `target: hosts`. `kube` runs like `local` (localhost, no `hosts`, `inventory` or `ssh`), sets `K8S_AUTH_CONTEXT`
  to the deployment's `kube_context`, and has `deploy run` check the context before any step. A deployment that
  names no `kube_context` cannot run a `kube` step: an error in `strata validate` and `deploy run`
  (`ansible_kube_context_unset`), where Helm's is a warning, because the step must never act on whichever cluster
  is current. A warning would let a cluster playbook run against the wrong cluster; guessing from `requirements`
  cannot work in validate, which cannot read a remote source, and collections can come from the agent.
- **Resolved values reach Ansible as text.** The inventory, the declared `vars` and the `strata` payload are YAML
  files in the run's private directory. Every string in the payload, and every string that held a value token, is
  tagged `!unsafe`; a literal the team writes in `vars` keeps its Jinja. The playbook gets the payload from that
  private copy; `strata.auto.json` stays beside the playbook, the readable record of what was passed. The order is
  unchanged: the payload first, then the declared `vars`.
- **Host-key options go first in `ANSIBLE_SSH_ARGS`**, ahead of the team's own `ssh_args`. ssh keeps the first
  value of an option, so neither `ansible.cfg` nor a host's `ansible_ssh_common_args` turns checking off. Without
  `ssh.known_hosts` the known-hosts files are pinned as well. The variables that would replace `ssh_args` or turn
  checking off (`ansible_ssh_args` and the `host_key_checking` variables) are rejected in `vars` and host `vars`.

### Consequences

- Good, because a playbook that only calls a cloud API runs on any agent signed in to the cloud, and a cluster
  playbook says so in one word and cannot reach a cluster the deployment does not name.
- Good, because no secret or output can change what a playbook does: it is a value, never a template.
- Good, because host-key checking holds whatever the team's configuration or a host's variables say.
- Bad, because a `kubernetes.core` playbook written with `target: local` gets no context and acts on the agent's
  current one; the docs say to use `kube`, strata cannot tell.
- Bad, because a team that relied on Jinja inside a value token's result (a string that mixes a token with `{{`)
  gets the text, not the rendering.
