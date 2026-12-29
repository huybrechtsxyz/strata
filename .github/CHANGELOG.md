# strata - Changelog

Concise, user-facing summary of each release. Design rationale lives in the ADRs under [docs/decisions/](../docs/decisions/); the current shape of each feature lives in [docs/design/](../docs/design/).

This project adheres to [Keep a Changelog](https://keepachangelog.com/) and follows [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

## [2.22.0] - 2026-12-29

### Added

- **A Terraform or OpenTofu step can pass `.tfvars` files to Terraform.** List them on the execution step as
  `var_files`, each `<slot>/<path inside the asset>`, and strata passes them as `-var-file`, in that order, to
  `plan`, `plan -destroy` and `destroy`. The files come from the step's asset slots, so a deployment that rebinds a
  slot gets its own folder's files: a central config repository with a folder of `.tfvars` per deployment works as
  it is. `validate`, `build run` and `deploy` check each file is there; `build run` also refuses a file that sets
  `strata` and warns when a file overrides a value the deployment's environments give, since a variables file always
  wins. `deploy steps` and the audit manifest list each step's files. See
  [docs/config/workspace.md](../docs/config/workspace.md#terraform-variables-files) and
  [ADR-0072](../docs/decisions/0072-terraform-var-files-on-the-execution-step.md).

## [2.21.1] - 2026-12-28

### Changed

- **strata starts in less than half the time.** Every command, `strata --version` included, spent about 5 s
  starting on a Windows machine, before reading a single document. `jsonschema` and the CycloneDX validator are now
  imported only by the commands that use them, and the version is read from strata's own package metadata instead
  of searching every installed package. Measured on the same machine: `strata --version` takes 2.3 s instead of 5.2 s.
- **Each command loads only its own code.** `strata --version` no longer imports any command, and a command imports
  only its own module, not every other command's controllers. `strata --version` takes 0.4 s instead of 2.3 s;
  other commands start about 0.5 s sooner. `strata --help` still loads every command, to show each description.

## [2.21.0] - 2026-12-28

### Added

- **`strata dns import ZONE_FILE`** reads a zone file (a `dig AXFR` capture, or a DNS host's export) and prints it as
  a `kind: dns` document, validated, to review and commit. Names become relative to the zone, a split `TXT` record is
  joined, host names lose their trailing dot, and the SOA, the zone's own `NS` records and types `kind: dns` does not
  model are left out with a note. See [docs/config/dns.md](../docs/config/dns.md#importing-an-existing-zone).
  strata now depends on `dnspython`.
- **`strata dns diff DEPLOYMENT --against ZONE_FILE`** compares the zones a deployment declares with a zone file
  record by record: declared but missing, in the file but not declared, and a different TTL or priority. Values are
  resolved from the documents alone; a record that needs a store, a secret or a step's output is listed as not
  compared. `--exit-code` exits 3 on any difference, to fail a scheduled pipeline on drift. See
  [docs/config/dns.md](../docs/config/dns.md#comparing-with-the-zone-that-is-served).
- **`strata dns export DEPLOYMENT [ZONE]...`** writes the zones a deployment declares as zone files (`$ORIGIN`,
  `$TTL`, full names, no SOA), for a DNS host's import screen, a backup or a review. One zone to stdout, several with
  `--output-dir`. A record whose value needs a store, a secret or a step's output, or is not a valid record, stops the
  export. See [docs/config/dns.md](../docs/config/dns.md#writing-zone-files).
- **How to bring an existing DNS zone into strata and check it for drift**
  ([docs/how-to/dns-zone-files.md](../docs/how-to/dns-zone-files.md)): capture the zone, import it, review the
  document, claim it from a workspace, compare it with what is served, run that comparison nightly in GitHub Actions,
  and export it again. The design of the three commands is
  [docs/design/dns-zone-files.md](../docs/design/dns-zone-files.md).

### Fixed

- **`kind: dns`: an `MX` or `SRV` record with priority `0`** was rejected. `0` is valid and common (Microsoft 365's
  `MX` uses it); `priority` now takes `0` to `65535`.
- **`kind: dns`: names written another way escaped the record checks.** A `CNAME` `www` next to an `A` record
  `www.example.com.`, or the same record on `@` and on `example.com`, passed `strata validate`. Record names are now
  compared as DNS compares them: case ignored, and `@`, the zone's domain and a full name, with or without the
  trailing dot, mean the same as the short form. Zone names are compared the same way, within a document and for
  `dns_zone_declared_twice`.

## [2.20.0] - 2026-12-24

### Added

- **The VS Code extension works inside the YAML editor.** With this CLI, references are links (Ctrl+click, F12,
  Shift+F12 for every place naming a document), problems sit on the field they are about, value tokens show their
  value per deployment on hover and complete as you type, the light bulb offers the fixes `strata validate` gives, and
  F2 renames a document with every reference to it. All of it comes from the CLI answers below. See the extension's
  changelog.
- **`strata graph edges --spans` and `strata graph nodes --spans`** say where each reference sits in its file: a
  `span` per edge (1-based lines and columns, columns in UTF-16 units, as editors count them) covering the value,
  token or pin key that names the target, and a `name_span` per document for its `meta.name`. `null` where the file
  does not name the target, such as a field inherited through `extends`. The VS Code extension uses them to link
  references.
- **`strata validate --spans`** places each finding in its file: `span` covers the field's value, a section's key, or
  for a missing field the key of its nearest parent, in the right document of a file of several. Findings now name
  that document too, as `document` (`kind/name`), wherever the check knows it.
- **`strata values tokens [DEPLOYMENT]...`** lists what each value token can name, per deployment, from the documents
  alone: `${var:}`, `${secret:}` and `${feature:}` keys with their value or store reference, `${deployment:}`
  built-ins, `${artifact:NAME.FIELD}` as each deployment pins it, and the steps `${output:}` can name. No store is
  contacted and no secret is shown. `--spans` places each declaration. The VS Code extension uses it for hover and
  completion.
- **`strata validate` findings carry `fixes`** in JSON when one change obviously settles them: the name a "did you
  mean" suggests for an unknown reference, remote or remote integration; removing a stale or unused pin, a version
  listed twice, or a parameter value nothing reads. With `--spans`, each fix gives the text edits that make it. The
  VS Code extension offers them as quick fixes.
- **`strata graph rename KIND/NAME NEW_NAME [--write]`** renames a document and every reference to it: its
  `meta.name`, fields naming it, the name inside `${value:}` and `${artifact:}` tokens, and version pin keys (not an
  `images` pin, which names a service). Without `--write` it lists the edits. It refuses, writing nothing, when a
  reference is not written in a file, and lists the other places the old name is written instead of changing them.
  The VS Code extension uses it for F2.

### Fixed

- **`strata deploy run` and `strata deploy apply` no longer apply a Terraform or OpenTofu plan with no changes.**
  Terraform Cloud refuses one ("Saved plan has no changes"), so a deployment against it failed on every run that had
  nothing to change. The step now says "no changes in the plan, apply skipped" and still collects its outputs for
  the steps after it. The saved plan's JSON document (`<step>.plan.json`) decides: without one, or when it cannot
  tell, the plan is applied as before.
- **VS Code: findings in the second and later documents of a file** were filed on a file named
  `path (document N)`, so the editor never showed them. They now show on the file, on the field they are about.

## [2.19.0] - 2026-12-16

### Added

- **Ansible provisioner (`tool: ansible`).** Runs the team's own playbook, unchanged, as a step: strata supplies the
  inventory, the values and the credentials (ADR-0070). The inventory follows the step's targets, one host per
  resource in a group per topology, addressed through `ansible.hosts` (a single address, or a map or list output
  expanded into one host per entry); `target: local` runs against `localhost` for playbooks that work through an
  API; `target: kube` does the same against the deployment's cluster, through its `kube_context` (required);
  `inventory` uses the team's own inventory file or plugin. The playbook gets the `strata` payload Terraform gets
  (`strata.auto.json`, no secrets) and exactly the `vars` the provisioner declares, written to a private file. A resolved value reaches Ansible
  tagged `!unsafe`, as text, never as a template. SSH keys and `known_hosts` come from secrets or outputs; host keys
  are always checked, whatever the team's `ansible.cfg` or host variables say. `requirements` installs collections
  and roles into a cache, and the SBOM lists them (the new `ansible` collector); `STRATA_OUTPUT_FILE` returns
  outputs; `destroy_playbook` makes the step destroyable; `check` makes a preview run `--check --diff`.
  `strata validate` reports a targeted resource with no address. Linux control nodes only.

- **`strata version digest NAME`** prints the digest of a version document: the SHA-256 of its name and pin values
  in canonical JSON. Comments, formatting and a pin's notes (`status`, `reason`, `available`, `reviewed`) do not
  change it. `--quiet` prints the digest alone for a pipeline to capture; `--output json` adds the name and path.
  A build record can state it, so the evidence names exactly which version document a build used.
- **The audit record keeps the build's version file.** Every deploy and destroy record now holds a copy of the
  build's `version.yaml` (every pin the build applied) beside `_manifest.json`, and the manifest references it by
  hash in the new `version_file` field, so one file says what the deploy ran. A git sink pushes it with the
  manifest. A build without a version keeps none. A file that cannot be read is left out with the warning
  `audit_version_unreadable`.

### Deprecated

- **An Ansible provisioner's `properties`.** Nothing has ever read it; use `ansible` instead. It still validates, with
  the warning `ansible_properties_deprecated`, and will be removed in a later release. A provisioner that sets only
  `properties` fails `deploy run` before any step runs.

## [2.18.1] - 2026-12-09

### Changed

- **The VS Code Graph view goes to the document a reference names.** A resolved reference has two buttons: one
  opens the document it names, on its `meta.name` line, the other selects it in the tree. No CLI change; see the
  extension's changelog.

## [2.18.0] - 2026-12-08

### Added

- **`${deployment:file}` and `${deployment:layers.SEGMENT}`.** The name of the deployment's file, and the value
  its folder gives a segment of the `spec.paths` convention it follows. They work wherever `${deployment:KEY}`
  does.
- **A GitOps step's `output_file` takes `${deployment:KEY}` tokens**, resolved by `build run`, so each deployment
  of a shared workspace writes its own file: `apps/${deployment:layers.ring}/${deployment:file}` mirrors
  `deploy/` in the GitOps repository. Another kind of token there is an error
  (`gitops_output_file_token_unsupported`).
- **Wait for Argo CD after a GitOps push**: a verify check (`examples/argocd/checks/argocd_synced.py`) and the
  how-to `docs/how-to/wait-for-argo-cd.md`. The GitOps step's stage waits until every Application carries the
  pushed chart and values and is synced and healthy, so the steps after it start on a deployed release.
- **How to deploy to AKS with Argo CD** (`docs/how-to/deploy-to-aks-with-argo-cd.md`): a platform workspace that
  installs Argo CD and an ApplicationSet with `helm` steps, app workspaces whose GitOps step writes one file per
  deployment, promotion and destroy. The design is `docs/design/argocd-on-aks.md`.
- **An `output.template` reads `deployment` and `outputs`.** `deployment` is the deployment being run (`name`,
  `tenant`, `kube_context`, `docker_context`, `file`, `layers`); `outputs` the outputs of the steps it depends on,
  `{{ outputs.STEP.KEY }}`, without the sensitive ones. `build run` rejects a step it does not depend on.

### Changed

- **An `output.template` reads `graph.modules` as the version pins them.** `deploy run` applies the
  deployment's `charts` and `images` pins (or `--pin`'s) before it renders, as the build does for a Helm module;
  a template used to see each module's own `chart_version`, so a promotion did not change a GitOps file.
- **Two deployments may not write the same GitOps file.** `strata validate` resolves each deployment's
  `output_file` and reports `gitops_output_file_shared` when two of them (or two steps) write the same file of one
  remote: each push replaced the other's file. A literal `output_file` in a workspace that several deployments use
  now fails validate; give it a `${deployment:KEY}` token. `gitops_output_overlaps_source` compares the resolved
  path too.
- **A GitOps step's template may not read `secrets`.** `strata validate` reports
  `gitops_template_reads_secrets`: the rendered file is pushed to a repository and would keep the value in its
  history. Have the workload read the secret from the cluster and put only its name in the file.

## [2.17.0] - 2026-12-08

### Added

- **`strata graph nodes` says what a view groups a document by.** Each row gains `tenant` (a deployment's resolved
  tenant, a tenant's own name, else `null`; a value still templated is `null`), `tenants` (the tenants of the
  deployments that reach it), `partial`, `layers` (`{"follows", "segments"}`: the `spec.paths` convention the path
  checks hold it to, and the values its folder gives that convention's segments), `labels`, `tags` and
  `unreferenced` (the reason `graph unreferenced` gives). `data.conventions` lists each convention's segments, with
  their descriptions. The fields are added: a script reading `graph nodes` today is unaffected, and the console is
  unchanged.
- **`strata graph nodes --edges`** adds `data.edges`, the rows `graph edges` gives, so a view needs one run instead
  of three; the console prints the edges after the nodes.

### Changed

- **The VS Code Graph view is a tree of deployments.** With this CLI it groups the deployments by the layers of the
  path conventions by default (by tenant when the solution declares none; or by folder or kind, or flat), with the
  templates they extend in a group of their own, each listing the deployments that use it; **Show** switches to
  every document. **Find** reveals any document by name, path or tenant, and **Filter** keeps the ones matching the
  words typed. It puts what several tenants use under Shared, and refreshes with one `graph nodes --edges` call.
  See the extension's changelog.

## [2.16.0] - 2026-12-07

### Added

- **`strata graph edges` draws every reference a document makes, and says how it was found.** Besides the fields that always name a document (`via: reference`), it now draws a `store: artifact` variable to its artifact (`store`), an `${artifact:}` or `${value:}` token to the document it reads (`token`), and a version pin to the module, artifact or asset it pins (`pin`; an `images` pin through the module that runs the service, `remotes` left out). JSON edges carry `via`; the console tags such an edge `[store]`, `[token]` or `[pin]` and leaves a `reference` edge unmarked. `strata validate` and `graph unreferenced` are unchanged: a pin does not make what it names deployed. How to use the graph before a change: [find-what-uses-a-document.md](../docs/how-to/find-what-uses-a-document.md).
- **`strata graph edges` answers questions.** `--to KIND[/NAME]` keeps the edges pointing at a document or kind ("what uses this artifact?"), `--from KIND[/NAME]` those leaving it, `--depth N` follows them N levels (forward from `--from`, backward from `--to`), and `--via` keeps only edges found one way (repeatable); `--via` applies before the walk. JSON edges gain `depth` when `--from` or `--to` is given. An unknown kind exits 2; a document nothing matches is the information `graph_query_unmatched`.
- **`strata graph reach DEPLOYMENT`: everything one deployment deploys.** The walk `strata validate` judges `document_unreferenced` by, for one deployment (partial ones too): its resolved chain, the references of what it reaches and their `${value:}` tokens, not pins. JSON `data.reached[]` rows carry `kind`, `name`, `path`, `source_path` and `resolved` (`false`: a name nothing indexes).
- **`strata graph nodes`: every document with its edge counts.** One row per document, including one with no edge: `kind`, `name`, `path`, `source_path`, `in` (edges pointing at it) and `out` (edges it declares, resolved or not), counted over every edge `graph edges` shows, whatever its `via`. A reference that does not resolve is not a node; it stays an edge with `resolved: false`.
- **`strata values` names the environment each value is declared in.** `values list` rows (live and `--declared-only`) and `values get` carry `source`: the environment whose declaration the deployment uses (the last one in merge order, a tenant's environments before the deployment's own), or, for a key it inherits through `extends`, the base that declares it, with its file relative to the solution root: always the file to edit. Always in `--output json` (`source` on each row; `data.sources` beside `data.results` for `values get`); on the console, `--show-source` adds the file, for `values get` in `--format table` only, so `raw`, `env` and `export` stay values only.

- **`strata validate` checks every `source_path` a build copies.** A provisioner's and a module's `source.source_path`, and an asset's `spec.source_path`, must be there: in the solution, a `type: local` remote's `url`, or a remote or asset checkout already on disk (`source_path_missing`). A `script` provisioner's `script.file` must be in its source (`provisioner_script_missing`). A path in another case than on disk, or one that links out of its repository, counts as missing. An error for a document a deployment builds; a warning for one none does (unreached, or a module every namespace disables). Validate never clones: a checkout not there yet, a remote or asset a `version` pins, a git submodule not checked out, a chart, and an asset path with a `{name}` token or a wildcard are left to the build. A wrong path used to stop `build run` only once it had started.
- **`review.instructions` takes a list of files.** Name the guidance every workspace shares once, then each
  workspace's own: `instructions: [reviews/_shared.md, reviews/ring.md]`. The files are joined in the order given,
  one blank line between two, and the 8 KB limit holds for the joined text. One file (a plain string) works as
  before, with the same `instructions_sha256`. The review, the manifest, `_explain.json` and `_changes.json` gain
  `instructions`, each file's path and SHA-256 in order; `instructions_sha256` is the hash of the text the model read.
- **`strata validate` checks `review.instructions`.** Every listed file must be inside the solution, readable and
  UTF-8 text, and the joined text at most 8 KB; otherwise the error `review_instructions_unusable`, at the file's
  place in the list. A wrong path used to pass validation and skip the AI review at deploy time.

### Changed

**Breaking, in a minor release ([ADR-0069](../docs/decisions/0069-strata-graph-becomes-a-command-group.md)):** change a script that runs `strata graph PATH` or `strata graph --unreferenced` before upgrading, upgrade the VS Code extension with the CLI, and run `strata sln update` in each solution to refresh its agent skill.

- **`strata graph` is a command group (breaking; [ADR-0069](../docs/decisions/0069-strata-graph-becomes-a-command-group.md)).** `strata graph PATH` is now `strata graph edges --path PATH`, and `strata graph --unreferenced` is now `strata graph unreferenced [--path PATH]`; output and exit codes are otherwise unchanged. The old forms (`graph PATH`, `graph -o json`, `graph --unreferenced` and bare `strata graph`) exit 2 with a message naming the command to run instead; `strata graph --help` lists the subcommands. JSON rows gain `path`, the file relative to the solution root, beside the absolute `source_path`; on `graph unreferenced`, `path` was absolute and is now relative (`source_path` holds the absolute one). The envelope's `command` is `graph edges` or `graph unreferenced`. The VS Code extension asks `graph edges`, and falls back to `strata graph` for an older CLI. Refresh a solution's agent skill (`.claude/skills/strata/SKILL.md`) with `strata sln update`; a copy without strata's marker is the team's to edit.

### Fixed

- **`strata validate` refuses a file named in another case than on disk.** Windows and macOS find `Reviews/Plan.md` for `reviews/plan.md`; the Linux pipeline and git do not, so the check passed on a laptop and the deploy failed. A verify check's script and `ca_file`, the `spec.documentation.template` and every `review.instructions` file now fail as missing (`verify_script_missing`, `verify_ca_file_unusable`, `documentation_template_missing`, `review_instructions_unusable`), and the message names the file as it is on disk. On Linux nothing changes: such a path was already missing there. At deploy time, `review.instructions` in the wrong case skips the AI review with a warning, as validate's error says it would.
- **`strata graph` draws an environment's or tenant's `extends`.** Resolution indexes these documents without `extends`, so the edge to their base was missing, and the Graph view did not show it. The same edge feeds reachability: a full (not `partial`) environment that only a reached environment extends is no longer reported as `document_unreferenced` by `strata validate` or listed by `strata graph unreferenced`.

## [2.15.1] - 2026-12-04

### Added

- **AI review through the GitHub Copilot CLI, for GHE.com tenants with data residency.** `type: copilot` takes `configuration.platform: cli` (the default stays `models`, GitHub Models) and `configuration.host` (`contoso.ghe.com`; `github.com` when left out). GitHub Models is not offered on GHE.com and is billed apart from Copilot; through the CLI each review is one premium request on the Copilot licence, and the inference stays in the tenant's region under its data-residency policy. Each review is one run of the CLI's native binary (behind the npm launcher, or `spec.command`) in a fresh temporary directory, with the request on stdin, no tool available and only an allow-list of the environment: nothing `COPILOT_*`, `GH_*`, `GITHUB_*` or `OTEL_*` reaches it. A run that called a tool is discarded, and the answer must be one JSON object. The token is a `token` key reference, else `COPILOT_GITHUB_TOKEN`, else the CLI's own `copilot login`, never `GITHUB_TOKEN` or `GH_TOKEN`; it must be a fine-grained token with the Copilot Requests permission or an OAuth token (a classic `ghp_` token is refused). The model is still required. The platform is never chosen by what is on PATH, and a `spec.transport` that contradicts it is an error. strata runs CLI 1.0.77 or newer (an older one is `copilot_cli_too_old`), and each review's log event adds `usage` (premium requests and AI units) and `provider_version`. `strata integration check` names the binary and its version and proves the sign-in, the entitlement and the model with one constant request, which uses one premium request: the CLI has no free check. See [integration.md](../docs/config/integration.md).
- **`configuration.base_url` on a `type: claude` integration**: send the review calls through an API gateway, a private endpoint or a regional proxy, on the Claude API or on Microsoft Foundry (where it replaces `resource`). It must be an `https://` URL without user information, a query or a fragment, since the key or Entra token goes to it, and it wins over the SDK's `ANTHROPIC_BASE_URL` and `ANTHROPIC_FOUNDRY_*` variables. `strata integration check` names the URL it reached, and every AI log event carries it as `endpoint`. See [integration.md](../docs/config/integration.md).

### Fixed

- **A `claude` integration on Foundry no longer fails when `ANTHROPIC_FOUNDRY_BASE_URL` is set beside `configuration.resource`.** The SDK refused the pair with a `ValueError`: a review reported "an unexpected ValueError" and `strata integration check` crashed. strata now passes the resource as its URL, which wins over the variable; an environment the SDK still refuses (both Foundry variables, or neither) is a `not_configured` review with the SDK's message. A resource name must be letters, digits and hyphens.

## [2.15.0] - 2026-12-03

### Added

- **A README per deployment in the git audit sink.** With `readme: true` on a git sink, each deployment's folder gets a `README.md`, rewritten with every record pushed and shown by the repository host when the folder is opened: what runs (decided as `strata deploy status` decides), with its version documents, pins, run, commit and verification; the pin changes since the previous deploy; its plan review; a newer failed or restricted attempt with the step it stopped at; and the last 10 runs, each linked to its record. Facts from the records only, committed with the record; a README that cannot be written is the warning `audit_readme_failed`, never a failed deploy. Off by default.
- **An AI paragraph on what changed, in the deployment README.** With `review.readme: true` on the workspace (and its `review.integration`), a deploy that changes a pin adds one labelled, AI-written paragraph under the README's pin changes, with a sentence for each pin that deserves one. The model reads the changed pins with their values, when the two deploys ran, the failed attempts between them and the plan review's reasons and risk, after every secret value the run knows is masked and checked. One call per successful deploy that changes a pin, at the push; the answer is kept beside the record as `_changes.json`, with its provider, model and prompt version, and every later README shows it. No answer is the warning `audit_readme_ai_skipped`, and the README is written without it. Off by default.
- **An AI explanation of a failed deploy.** With `review.explain_failures: true` on the workspace, a failed or partial `deploy run`, `deploy apply` or `deploy destroy` adds an AI-written section after its errors and to the job summary: the probable cause, at most three recorded error lines that show it, and what to check first. It reads the run's audit record only (each step's errors with the end of the tool's output, warnings, failed checks, the run's errors, `error_category`, the plan review's reasons), masked with the run's secret values and checked before the call; an evidence line the run never recorded is dropped. Kept beside the manifest as `_explain.md` and `_explain.json` (the manifest's `explanation` holds its hash and model), pushed with the record and linked from the deployment README's last attempt. `review.explain_integration` names a second integration for it, so failures can use a reasoning model while summaries use a fast one. Never changes the exit code; no answer is the warning `deploy_explain_unavailable`. Off by default.
- **`deploy status --format markdown`: an overview page of every deployment.** The counts per state, then what needs attention (behind with its pin changes, never deployed, unknown with the reason, or failed since its last deploy: how many times, the last step, and the AI's cause when the failure was explained), then every deployment in a table per ring. Printed, written with `--out FILE`, or shown on the pipeline run with `--summary`; strata never commits it. `--ai INTEGRATION` adds an AI-written opening paragraph and a note per deployment that needs someone, from the same facts (one call; no answer is the warning `deploy_status_ai_unavailable`). The filters and `--check` work as before. `--output json` rows gain `failed_since`, `last_failure` (the newest of those failures, which a later `--stage` run that succeeded does not hide) and `explanation_cause`, and `data.markdown` holds the page.
- **`strata deploy explain DEPLOYMENT`: the explanation of a failed deploy, afterwards.** Reads the newest deploy or destroy of the deployment back from the git audit sink and, when it failed or was partial, asks the same question as `review.explain_failures` from the same record (with `error_category` from its `_metrics.json`), masked with the deployment's secret values that resolve on this machine (one that does not is an info: the record was masked when it was written); when it succeeded there is nothing to explain. `--execution-id ID` picks an earlier failed run. A record already explained shows its own `_explain.json` without a call; `--again` asks anew. The integration is `--integration NAME`, else the workspace's `review.explain_integration`, else `review.integration`; `explain_failures` need not be set. Nothing is written back to the sink: printed, written with `--out FILE`, or shown on the pipeline run with `--summary`; `--output json` holds `record`, `stored`, `explanation` and `markdown`. Exit 1 when the model gives no answer, 2 for an unknown execution id, a run that did not fail, or no integration to ask.
- **`strata deploy status`: which deployments do not run the pins they are pinned to.** It reads the solution's git audit sink, like `strata audit status`, and compares each deployment's last complete, successful deploy with the pins it has now: `current`, `behind` (each differing pin as `~ key deployed -> pinned`, `+` added since, `-` removed since), `never`, `destroyed`, or `unknown` with the reason (a deploy recorded before 2.15.0, which recorded no pins). A deploy that took its version documents from `--pin` is compared with those documents as they are now; any other with what the deployment lists now. A failed, partial or `--stage`/`--scope` run never counts as deployed: it is shown next to the state as the last attempt. `--workspace`, `--ring` and `--key PATTERN` select; `--key` also limits the rows to the deployments that use a matching pin. `--check` exits 3 when a deployment is behind or was never deployed, or when nothing matches, a gate before promoting to the next ring; JSON lists them in `behind`. Records are found through the sink's folder layout, newest first per deployment, so a run parses about one record per deployment however long the history. See [audit-commands.md](../docs/design/audit-commands.md).
- **`promote status --deployed`** adds a `deployed` column: of the deployments that use each pin, how many run the pinned value, `3/3` or `2/3 (qas-contoso: v1.3.0)`, naming each one that runs another value, was never deployed, is unknown or destroyed. The version column says what a ring is pinned to; this says what runs there. It reads the audit sink as `deploy status` does; without the flag nothing is read. JSON rows gain `deployed` (`running`, `total`, `others`).
- **The audit manifest records the pins the deploy ran.** `_manifest.json` gains `pins`, the pins the build applied keyed as pins are (`{"assets/contoso-api": {"value": "v1.5.0", "document": "ring-qas"}}`), `versions` (the version documents it composed) and `pinned_by` (`spec.version` or `--pin`), read from the build's `version.yaml` and `resolved.yaml`. A build without a version records none. Until now a manifest listed what ran only by service and image reference, so it could not be compared with a version document; `deploy status` and `promote status --deployed` read these. A deployment's state is `unknown` until it is deployed once with this release. See [audit-trail.md](../docs/design/audit-trail.md), "The audit files".
- **A run narrowed by `--stage` or `--scope` says so in its manifest** (`restricted`), on `deploy run`, `deploy apply` and `deploy destroy`. The steps left out were not in the manifest at all, so a narrowed run looked like a complete one.

- **Every saved Terraform or OpenTofu plan gets `<step>.plan.json` beside `<step>.tfplan`**: the plan as the tool's own JSON (`terraform show -json`), written by `deploy plan`, `deploy run` and `deploy run --dry-run` while the step's directory is still initialised. It is the input of the plan review below. It holds every value in clear text, as the `.tfplan` does: it is never streamed, and the CI how-to says not to publish it. A failing `show` is a warning (`plan_document_unavailable`), never a failed deploy; planning again removes the old document first, and `deploy apply` and `deploy destroy` leave it alone. See [deploy-plan-preview.md](../docs/design/deploy-plan-preview.md).
- **`deploy plan --summary`: a plan review, and an approval only when the plan needs one.** After planning, strata reads every step's `<step>.plan.json` and counts what it creates, updates, replaces and destroys, with Terraform's own reason for each replace and destroy ("cannot update in place: sku_name"). It sets two step outputs for the pipeline, `required` and `reasons`: `required` is true for a destroy, a replace, a change to a resource the new `workspace.spec.review.ask_for_person.patterns` watches (`azurerm_postgresql_*`), or a Terraform step whose plan it could not read; `destroy` and `replace` can be switched off. The summary goes to the Azure Pipelines or GitHub Actions run, to the console (or `data.review` under `--output json`), and to `_review.json` and `_review.md` in the build directory. It holds names and counts only, never a value, and needs no AI. A name built from a secret (a `for_each` key) is masked with the run's own secret values, and everything published is checked for each of them, as written, JSON-escaped and base64-encoded; a review that still holds one is withheld, and `required` is set to true with the reason "not reviewed" (`plan_review_withheld`). A pipeline command in a name or in the AI's answer (`##vso[`, `##[`, `::` at a line's start) is broken before anything is printed, so it can never set `required` itself. It never changes the exit code; the CI how-to shows the conditional approval stage for both systems. `deploy run --dry-run --summary` does the same. See [ci-deploy-pipeline.md](../docs/how-to/ci-deploy-pipeline.md#ask-for-an-approval-only-when-the-plan-needs-one).
- **Two `review` integrations: `type: claude` and `type: copilot`.** A new capability, `review`: one call to a model for an advisory review of a command's output, with the answer held to a JSON schema. `claude` reaches Claude through the Claude API or Microsoft Foundry (Entra ID through `managed_identity` or `cli`, or an API key) and needs the new `ai` extra (`pip install 'xyz-strata[ai]'`); `copilot` reaches GitHub Copilot's models through GitHub Models with a GitHub token, and needs nothing extra. Both take `configuration.model`, and `strata integration check` proves the credentials and the model without writing anything. `workspace.spec.review.integration` uses one for the plan review's AI section (below). See [integration.md](../docs/config/integration.md).
- **The plan review is kept in the deploy's audit record.** `deploy apply`, which applies the reviewed plan, copies `_review.md` and `_review.json` from the build path beside `_manifest.json`, and the manifest gains `review`: `required`, `reasons`, `withheld`, the AI's integration, provider, model, risk and prompt version (or `ai_skipped`), and the hash of `_review.md`. The git audit sink pushes both files. The review names each step's saved plan by hash, and the apply compares it with the plan it applied: `plan_matches: false` and a warning (`audit_review_stale`) when they differ. An unreadable review is a warning (`audit_review_unreadable`) and is left out. A deploy without a review records none. See [audit-trail.md](../docs/design/audit-trail.md), "The audit files".
- **The plan review's AI section.** With `workspace.spec.review.integration` naming a `review` integration (Claude on Microsoft Foundry or the Claude API, or GitHub Copilot), `deploy plan --summary` adds an advisory, AI-written section: a risk (`low`, `medium`, `high`), a short summary and a note per replace or destroy. One call, never an agent, with strata's versioned prompt plus your team's `review.instructions` (a plain-text file, at most 8 KB, hashed into the review). The model reads names only, after every secret value the run knows is masked and searched for; its answer is checked against strata's schema, a note about an address the plan does not hold is dropped, and the answer is masked and checked again before it is published. Its risk at or above `ask_for_person.ai_risk` (default `high`) adds a reason to `required`; it never removes one, so a destroy or replace asks for a person whatever the model says. An AI that gives no review is a warning (`plan_review_ai_unavailable`) and a line in the summary; `when_unavailable: ask` sets `required` then. Each call logs a `plan_review_ai` event with the model, prompt version, tokens and duration. See [ci-deploy-pipeline.md](../docs/how-to/ci-deploy-pipeline.md#ask-for-an-approval-only-when-the-plan-needs-one).

### Changed

- **`audit status`, `audit changes` and `deploy status` fetch only the tip of the audit sink's branch** (one commit, depth 1) instead of cloning its whole history, which in CI happened on every run.

## [2.14.0] - 2026-11-30

### Added

- **Promote one customer at a time: `--key PATTERN` on `promote apply` and `promote status`.** With a pin per customer in each ring document, `promote apply` copied every common pin, so a customer could only move ahead of the others by hand-editing its pin. `--key` (repeatable) narrows both commands to the pins whose `category/target` matches a glob, the spelling `promote status` prints: `assets/contoso-api` is one customer, `assets/c10*` a cohort, `remotes/*` the platform's remotes. Every other pin is left exactly as it is. A pattern with an unknown category, one that matches nothing in the preceding ring, or one that matches only pins the ring does not have exits 2, all reported together, and nothing is written. Shared and customer-own documents are still skipped as before. `promote status --key` hides rows only: `← behind` is worked out over the whole ring first. See [version.md](../docs/config/version.md), "One customer at a time".
- **`promote apply --dry-run`** shows what would change, with each pin's current and new value grouped by file, and writes nothing.
- **`promote apply --changed-only`** leaves a pin already at the preceding ring's value as it is, its `status`, `reason` and `reviewed` included, so a `held` pin that did not move stays held. Without it every common pin is rewritten as promoted today, as before.
- **`promote apply` names the deployments to redeploy**: `redeploy:` on the console (`would redeploy:` with `--dry-run`) and `deployments` in JSON: every deployment that runs a pin whose value changed, from the document written, so with `--shared` also other workspaces' and rings' deployments of the shared document (a pin rewritten at the same value moves nobody). A pipeline can deploy just those; see [ci-deploy-pipeline.md](../docs/how-to/ci-deploy-pipeline.md).

### Changed

- **`promote apply` console output**: a pin is printed as `~  images/api  1.0.0 -> 1.2.0` under the file it is written to (before: `+  images.api = 1.2.0`), and `=` marks a pin rewritten at the value it already had. The JSON output only gains fields: `written[]` has `previous` and `changed`, and the result has `selection`, `dry_run`, `changed_only` and `deployments`.
- **`promote status` with a filter that matches nothing** says so (`no row matches --ring qas`), instead of "no tagged version documents for this workspace".

## [2.13.0] - 2026-11-30

### Changed

- **A command that acts on one deployment checks only what that deployment needs.** `build run`, every `deploy` subcommand, the `values` and `policy` commands, and `integration check`/`list` given a deployment no longer fail because another deployment is invalid, such as a spoke still on an older platform version. What a deployment needs is everything it reaches (its bases, workspace, tenant, environments, version documents, parameter sets, and what those name, `${value:}` tokens included) plus the solution-wide documents (configuration, provider and topology configs, integrations, attribute configs). Errors and warnings in other documents are counted in one `outside_scope` info line that names the files; information findings about them are left out. A problem that one deployment's values cause in a document others share is about that deployment, not the shared document: a base that picks an environment by `${param:}`, where one spoke's value only exists on a newer platform, no longer fails the other spokes that extend the base, and neither does a `${var:}` in a shared module or workspace that only another deployment's environment does not declare; the `outside_scope` line names the deployment's file. A document the deployment needs that fails to load fails the run with its own error, and a name it uses that is defined twice fails it too. A file strata cannot judge (YAML that does not parse) is a warning. `audit status` and `audit changes` still check the whole solution. **A build that failed only because of another deployment now passes**: keep a full `strata validate` in the pipeline that merges changes. See [solution.md](../docs/config/solution.md), "Checking one deployment".
- **A command refused by validation says why.** `build run`, `deploy`, `values` and the other commands that validate first used to report only "Validation failed", on the console and in JSON, so finding the cause took a separate `strata validate`. They now report the findings, with their files relative to the solution root, as `validate` does.

### Added

- **`strata validate --deployment NAME`**, repeatable, checks only what those deployments need, as a build does. An unknown name exits with code 2. Without it, `validate` checks every document, as before.
- **`resolved.yaml` and the audit manifest record what validation covered**: `validation` with `scope` (the deployments), `outside_scope` (errors and warnings not reported) and `failed_outside_scope` (files of documents that failed to load outside the scope). The manifest records the deploy's own check. Both are left out when the whole solution was validated. See [configuration.md](../docs/config/configuration.md), "Which commits were deployed".

## [2.12.0] - 2026-11-27

### Added

- **`resolved.yaml` records the tag or branch a `path` remote and the solution are checked out at.** A remote's `ref` was always `null` in path mode; it is now the tag HEAD is exactly on (the highest version when there are several), else the branch, else `null` for a checkout at a bare commit. The solution's record gains `ref` too. The audit manifest carries both: the solution's as `commit_ref` beside `commit_sha`, each remote's as its repository's `ref`, so "which version ran" is answered from the audit trail alone. The checkout needs its tags: in Azure DevOps, set `fetchTags: true` on the `checkout` step.
- **A `path` remote can say which versions the solution accepts: `requires: ">=1.4.0 <2.0.0"`.** A pipeline names the platform's tag and each repository's tag separately, so they can drift apart. `validate`, and so `build run` and `deploy`, now fail with `remote_requires_unmet` when the checkout is on a version tag outside the range, or on a tag that is not a version. On a branch or a bare commit (a sandbox following `dev`) the range is not checked and an info finding says so (`remote_requires_unchecked`), so `validate --strict` still passes. A commit passes when any of its release tags is in the range; a `v` prefix and prerelease tags are fine, and a build-number tag such as `20241001` is not a release. If git cannot read the tags (for example "dubious ownership" in a CI container), a warning says so. See [solution.md](../docs/config/solution.md), "A repository your pipeline checked out".
- **Version ranges accept clauses separated by a space**, as in npm: `>=1.4.0 <2.0.0` means `>=1.4.0, <2.0.0`. This applies to `requires` and to an integration's `version`.
- **`layers_follows_unmatched`: a deployment's `layers.follows` must name a convention its file is under.** A file outside that convention's `scope`, or one another convention's pattern matches instead, used to pass silently, because no check held it to the convention it declares. Reported with that convention's `enforcement` (an error under `deny`).

### Changed

- **Path conventions judge documents in a `spec.discovery.remotes` checkout, relative to that checkout**, as `discovery.exclude` already does. A leaf at `repos/<checkout>/deploy/hubs/...` is judged as `deploy/hubs/...`, so conventions written for the solution's layout hold wherever the pipeline checks the data out. Before, these documents were never judged, so a misplaced leaf (`path_convention_layers_drift`, `path_convention_mismatch`) passed. **A solution with document remotes may see new findings**: a convention's `enforcement: warn` keeps them warnings while you fix them.

## [2.11.0] - 2026-11-26

### Added

- **How-to: [Declare subnets by size and create them where they belong](../docs/how-to/declare-subnets.md).** Core subnets in the shared network document, workload subnets in each workspace, reading both in Terraform, choosing addresses with or without an IPAM, and growing the address space. The design is in [docs/design/subnet-addressing.md](../docs/design/subnet-addressing.md), and [ADR-0007](../docs/decisions/0007-network-model-design-decisions.md) decision 7 records it.
- **Network: a subnet can give a size instead of an address.** A subnet now takes `prefix_length` (for example `25` for a /25) instead of `cidr`, when your provisioner code or an IPAM chooses the address at deploy; strata passes the size on and never computes the address. Give exactly one of the two. When the address space is literal, strata rejects a size that cannot fit any range; without one, a size larger than the `ipam.prefix_length` block.
- **Network: `ipam` says which IPAM allocates a network's addresses** (`type`, and optionally `pool`, `prefix_length`, `configuration`). Strata does not call the IPAM; it passes these settings on to your provisioner code. A network gives `address_space`, `ipam`, or both, and may now have no subnets of its own.
- **Workspace: `subnets` adds subnets to a network the workspace uses**, each with a `name` and a `prefix_length` (and `virtual_network` when the network document declares several networks), without changing the shared network document. A resource can be placed on such a subnet. Validation catches a network that isn't in `networks`, an unknown `virtual_network` (`unregistered_virtual_network`), a name the network document already uses in any of its networks (`subnet_name_taken`), and a size that cannot fit a literal range or the IPAM block (`subnet_does_not_fit`).
- **Terraform/OpenTofu: `strata.networks` carries the new network fields.** Every network gets `ipam` (`type`, `pool`, `prefix_length`, `configuration`; `type` is null when the network names no IPAM — never a bare null, which Terraform cannot convert beside another network's object). Every subnet now always has `cidr`, `prefix_length` and `declared_by` (null when unused): `declared_by` is `network` for the network document's own subnets and `workspace` for the workspace's `subnets`, which are merged into their network so each Terraform can create only its own.
- **Network: capacity check.** Validation rejects subnets that together need more addresses than the network's literal address space holds (or, without one, the `ipam.prefix_length` block), for the network document's own subnets and again with a workspace's `subnets` added (`subnet_capacity_exceeded`). It is a "certainly will not fit" check: the provisioner code or IPAM still decides at deploy whether a free block is left.
- **Reference Terraform module for sized subnets without an IPAM: [examples/terraform/azure-subnets](../examples/terraform/azure-subnets/main.tf).** Copy it into the network deployment and each workload: it reads the existing Azure vnet, keeps every existing subnet's address, gives each new subnet the first free block of its size (largest first, ranges in order), never moves a live subnet (`ignore_changes`), and fails clearly when the network is full. IPv4, up to 10 new subnets per network per apply, Terraform 1.6+ and azurerm 4+.
- **`${value:}` on a sized subnet's `cidr` says why it has no address** (`value_reference_no_address`): the address is chosen at deploy, so reference the subnet in your provisioner code instead.

## [2.10.1] - 2026-11-25

### Added

- **How-to: [Catch secrets declared as variables](../docs/how-to/catch-secrets-declared-as-variables.md).** A
  starting list of `disallowed_variable_keys` patterns grouped by kind, the patterns to avoid (such as a bare
  `*KEY*`), and how to roll the check out from `warn` to `deny`. The example solution in `config/` now uses the
  same list.

### Fixed

- **`strata audit status` and `strata audit changes` read a sink on a remote with a `path`.** Since a git audit
  sink could write into the pipeline's checkout, deploys wrote records there, but both commands refused the sink
  ("remote has a 'path'"). They now clone the remote's `url` at the sink's `branch`, as for a remote with a
  `reference`, and never read the pipeline's checkout. See
  [Audit files in a repository your pipeline checked out](../docs/config/configuration.md#audit-files-in-a-repository-your-pipeline-checked-out).
- **`strata audit status` and `changes` on a remote with `fetch: external`.** They waited for a read checkout
  under `.strata/audit-read/` that nothing creates, and failed. The read now always fetches its own checkout.
- **A sink branch that does not exist yet showed another branch's records.** The read fell back to the
  remote's default branch. It now returns no records and reports `audit_read_branch_missing`.
- **Reading an audit sink uses the remote's `integration`.** Name a deployment (`strata audit status
  <deployment>`) and its environments resolve the integration's token or SSH key, as a deploy does for the
  push. Without one, the read uses your own git credentials, and a failure says how to use the integration.

## [2.10.0] - 2026-11-24

### Added

- **Keys a variable may not use: `spec.security.disallowed_variable_keys`.** A secret declared as a variable by
  mistake was written in clear to `strata.auto.tfvars.json` and Terraform state, and nothing noticed. The
  Configuration document can now list key `patterns` (globs, case ignored, for example `"*PASSWORD*"`) and
  `exceptions`; `strata validate` reports every variable or feature key that matches, whatever its store
  (`variable_key_looks_secret`), as a warning or, with `enforcement: deny`, an error. An exception that matches
  no key is reported as information. Off unless configured; strata ships no pattern list. See
  [Keys a variable may not use](../docs/config/configuration.md#keys-a-variable-may-not-use).

### Changed

- **A git audit sink keeps the SBOM.** The audit manifest recorded `sbom.json` only by hash, and the file stayed in
  the build directory, which CI throws away, so the hash could not be checked later. A deploy or destroy now copies
  the very file it hashed next to `_manifest.json` in `.strata/audit/`, and every git sink pushes it with the
  manifest. No setting; a build without an SBOM pushes none. Integration sinks are unchanged: they send events,
  not files. See [the audit trail](../docs/design/audit-trail.md#the-git-sink).
- **A git audit sink keeps `resolved.yaml` too, and the file no longer holds values from the environment.** A
  variable or feature with `store: environment` is now listed in `resolved.yaml` without its value: the value came
  from the build's environment, where a pipeline's secrets also sit. Terraform still gets it through
  `strata.auto.tfvars.json`. The deploy copies `resolved.yaml` next to the manifest and every git sink pushes it.
  A build folder from an older strata that still holds such values is not copied; the run warns
  `audit_resolved_not_kept` and the manifest still references the file by hash.

## [2.9.0] - 2026-11-23

### Added

- **Post-deploy verification: `stages[].verify`.** Checks run right after a step is applied, by `deploy run` and
  `deploy apply`, and fail the run when the deployed workload does not work: a web app that never starts because
  of missing configuration no longer ends in `success`.
  - A check runs a command (`run`, an argument list, tokens resolved) and reads its exit code: 0 passes and anything
    else fails (`exit_codes: binary`), or the Nagios/Icinga plugin codes (`exit_codes: monitoring`).
  - It waits like a Kubernetes probe: `initial_delay`, `period`, `timeout`, `success_threshold`,
    `failure_threshold`; by default about five minutes for the workload to come up. A check whose answer keeps
    flipping fails after `failure_threshold + success_threshold - 1` attempts instead of running forever.
  - A failure fails the stage with `enforcement: deny` (default) or warns with `warn`; a check that cannot answer
    follows `on_unknown`. New findings `verify_check_failed`, `verify_check_unknown`, `verify_check_warning`.
  - The audit manifest records a `verify` phase and each check's answer in `stages[].checks`. `--no-verify` skips
    the checks for one run; `timeouts.verify` bounds the phase. See
    [Verifying a deploy](../docs/config/deployment.md#verifying-a-deploy).
  - `strata validate` checks a verify check's tokens: `${output:STEP.KEY}` must name the stage's own step or one
    it depends on (`verify_output_unavailable` otherwise), and undeclared or malformed tokens are reported as in
    any other field.
  - **`spec.verify`**: checks for the deployment as a whole, run once after every step succeeded; skipped with a
    note when `--stage`/`--scope` selects only some steps. Its checks may read any step's outputs. The manifest
    records their answers in a top-level `checks`, and `verified`: whether every check that ran passed, left out
    when none ran.
  - **`strata deploy verify DEPLOYMENT`**: runs the checks against what is deployed now and changes nothing. It
    takes `--stage`/`--scope`, skips the initial delays, reads `${output:}` from the workspace's `output_store`,
    and exits 3 when a check fails. `--output json` lists every answer.
  - `verify.checks` merge by `name` through `extends`, and `enabled: false` on a check turns one off: a base can
    declare the checks every deployment shares. A child writes only what it changes (`{name: web, enabled: false}`
    or `{name: web, timeout: 60}`), and `strata validate` does not judge a disabled check's tokens or files. `deploy plan`, `--dry-run` and `--smoke-test` name the checks a
    real run would run. Decisions: [ADR-0066](../docs/decisions/0066-post-deploy-verification-is-a-deploy-phase.md)
    and [ADR-0067](../docs/decisions/0067-verify-checks-use-the-gates-semantics.md).
  - **Checks after a destroy**: `when: [destroy]` (or `[apply, destroy]`) on a check runs it after `deploy destroy
    --force` destroyed its step (`STRATA_ACTION=destroy`), to confirm what was removed is gone; a failure makes the
    destroy `partial`. Their `${output:}` comes from the output store, read before anything is destroyed; a record
    that is missing or stale makes the check unknown, and never stops the destroy before it starts.
    `deploy destroy` takes `--no-verify`; `deploy verify` runs only the `apply` checks.
  - **Built-in `http` and `tcp` checks**: `type: http` (`url`, `method`, `headers`, `expect_status`) passes on the
    expected status, or on an `application/health+json` body's `status` (`pass`, `warn`, `fail`); `type: tcp`
    (`host`, `port`) passes when the connection opens. `expect: down` turns either around, for a destroy check.
    An `http` check takes `method: POST` with a `body`, `ca_file` to trust a private CA or a self-signed
    certificate, or `insecure: true` to skip the certificate check; an untrusted certificate fails with a message
    saying so.
  - **`type: helm`** runs a chart's own tests (`helm test`, `release`, `namespace`, `tests`) once after the step,
    against the deployment's `kube_context`. Every `script` and `helm` check gets the deployment's contexts:
    `HELM_KUBECONTEXT` and `STRATA_KUBE_CONTEXT`, `DOCKER_CONTEXT` and `STRATA_DOCKER_CONTEXT`. The how-to shows a
    script check that waits for Flux or Argo CD to apply the pushed commit.
  - **`${deployment:kube_context}` and `${deployment:docker_context}`**: the deployment's contexts as tokens, so a
    check's `run` can pass them to `kubectl` or `docker` (`run` is never passed through a shell). Like
    `${deployment:tenant}`, one the deployment does not set is an error.
  - `strata validate` reports a check file of the solution that is missing: the script a `script` check runs
    (`verify_script_missing`: `run[0]`, or the script `pwsh -File`, `python`, `bash` and the like run), and an
    `http` check's `ca_file` that does not exist or holds no certificate (`verify_ca_file_unusable`). Before, the
    check could not answer, and the run stopped after the step was applied. Absolute paths and bare commands are
    left to the machine that deploys.
  - The design is in [post-deploy-verification.md](../docs/design/post-deploy-verification.md).
  - **Recorded beyond the manifest**: the metrics count the checks (`checks_total`, `checks_failed`) and name the
    result in a new label-safe dimension, `verification` (`verified`, `verification_failed`, `not_verified`); the
    events carry it as `labels.verification`, and the handover document says it. A run that failed only because of
    its checks has the new `error_category: verification`.

### Changed

- A Compose step now waits for its services to converge (`docker stack deploy --detach=false`), as its destroy
  already waited for removal: a stack whose services never start fails the step when `timeouts.apply` runs out,
  instead of succeeding as soon as it was submitted.

### Removed

**Breaking, in a minor release ([ADR-0068](../docs/decisions/0068-remove-health-checks-in-2-9.md)):** change these
before upgrading.

- **`stages[].health_checks`**, which was accepted but never ran. A deployment that still declares it fails to load;
  the message writes the `verify.checks` entries (`type: http` or `type: tcp`) that replace its probes, so they run.

### Fixed

- Through `extends`, a child deployment no longer resets what its base set with defaults it never wrote. A child
  that set one field of `locking` (`wait_timeout`) turned the base's `locking.enabled: true` back to `false` and its
  `strategy` back to `delegate`; a child that tuned a stage (its `timeouts`) re-enabled a stage the base had turned
  off (`enabled: false`) and reset its `on_failure`. Each document of a chain is now merged as written, for
  deployments, environments and tenants alike. Neither field was acted on yet, so no deploy ran differently.
- On Windows, pulling a registry chart could fail now and then with "could not be stored ... Access is denied": a
  virus scanner reading the archive just pulled kept the cache's staging directory from being renamed into place.
  The rename is now retried for about 3 seconds while a file in it is held open. `build run --clean` and the
  clearing of an asset slot before a build copies into it wait the same way, since they remove files an earlier
  build may have written seconds before.
- A hint on a finding from `strata validate` (such as `base_unused`, `document_unreferenced` or the
  `version_*` findings) could be lost when the finding was attributed to its file; it is now always shown.
- An audit sink or GitOps step on a path remote no longer refuses its own commit when the actor has a space in it
  (`audit_sink_push_failed`: "…was not made by strata"). In Azure Pipelines that is the usual case:
  `BUILD_REQUESTEDFOR` is the requester's display name, so nothing reached the sink, and `required: true` failed
  the run. A commit an earlier version left unpushed is pushed by the next run. The author email is now a valid
  address built from the actor (`First.Last@strata-audit.local`, not `First Last@strata-audit.local`); the author
  name is unchanged. The workaround of overriding `BUILD_REQUESTEDFOR` in the pipeline can be dropped.

## [2.8.0] - 2026-11-20

The audit record names the commits that were built, not the checkouts as they are at deploy time. An audit sink can
commit to the repository a pipeline checked out, and a solution can read documents from other repositories. The
audit manifest records each step's outcome, the CI run and why a run failed, and a run that failed after changing
something is `partial`.

Check before upgrading:

- An integration audit sink now sends `event.outcome: failure` (was `failed`), as ECS requires. Update a SIEM rule
  that matches `failed`.
- Strata pushes only its own commits from a pipeline's checkout. A pipeline that checks out a feature branch or a pull
  request's merge and writes audit files or a GitOps file to another branch now fails that push; check out the target
  branch instead.
- A GitOps step finds its checkout under the deploying solution's folder, not the build's. A pipeline that builds and
  deploys in different folders now works.

### Added

- **`build run` records which commits it took its files from** in `resolved.yaml`.
  - `solution: {commit, dirty}` is the solution repository.
  - `remotes: {name: {url, ref, commit, dirty}}` covers every git remote the build copied files from: `path`
    remotes, `fetch: external` checkouts and strata's own clones. An asset's `spec.location` is listed as
    `asset:<name>`.
  - `dirty` is `true` when the files taken had uncommitted changes. Only the copied paths are checked, and
    files git ignores do not count.
- New warning `remote_checkout_dirty` at build time, with a hint. `audit_remote_commit_unavailable` (a remote's
  commit could not be read) is now reported by the build too.
- **`spec.audit.require_remote_commits`** (Configuration, default `false`). With it on, `deploy run`, `plan` and
  `apply` stop before anything changes when the build's record has a gap:
  - `audit_remote_commit_unavailable`: no commit, for example a plain copy or a solution outside git;
  - `remote_checkout_dirty`: uncommitted changes, or changes that could not be checked;
  - `build_remote_provenance_missing`: a build made by an older strata.

  A build still only warns, so building an uncommitted edit keeps working. See
  [Which commits were deployed](../docs/config/configuration.md#which-commits-were-deployed).
- The audit manifest has `commit_dirty`, and each `artifacts.repositories` entry has `dirty`. Both are optional,
  so older manifests still load.
- **A git audit sink can write to a `path` remote**, the checkout a pipeline already made. Strata:
  - writes there and never clones, resets or switches branch;
  - commits only the files it wrote, so other changes in the checkout stay as they were;
  - pushes with the checkout's own credentials (`HEAD:<branch>`, so a detached checkout works);
  - when the branch moved, rebases and retries.

  The new `git.action` stops earlier: `commit`, or `none` (write only), for a pipeline that pushes itself. Both
  need a `path` remote (`audit_sink_action_needs_path_remote`). See
  [Audit files in a repository your pipeline checked out](../docs/config/configuration.md#audit-files-in-a-repository-your-pipeline-checked-out).
- `strata validate` warns when an audit sink writes inside a `source_path` the build takes from the same remote
  (`audit_sink_overlaps_source`).
- **A GitOps step (`argocd`, `flux`) can write to a `path` remote** the same way, with the new `gitops.branch` (the
  branch pushed to) and `gitops.action` (`push`, `commit` or `none`). Deploy, plan and destroy all work in the
  pipeline's checkout. `deploy run` reports `gitops_not_pushed` (information) after `commit` or `none`. New
  `validate` findings: `gitops_branch_required`, `gitops_branch_needs_path_remote`,
  `gitops_action_needs_path_remote`, and the warning `gitops_output_overlaps_source`. See
  [A repository your pipeline checked out](../docs/config/solution.md#a-repository-your-pipeline-checked-out).
- **Documents in other repositories: `spec.discovery.remotes`.** It lists `path` remotes whose checkouts are
  scanned for documents beside the solution root, for example one repository per hub zone.
  - Their documents join the solution's one namespace, so `validate` and the cross-zone views see every zone.
  - Paths inside documents stay relative to the solution root, and `exclude` applies inside each root.
  - `build run` records each checkout's commit.
  - Every listed remote must be checked out. New errors: `document_remote_missing`,
    `document_remote_has_manifest` and `document_remote_overlaps`.

  See [Documents in other repositories](../docs/config/solution.md#documents-in-other-repositories).
- The audit manifest now records:
  - `pipeline`: the Azure Pipelines or GitHub Actions run that deployed, with a link to it. Left out outside CI.
  - `file`: the deployment document's path.
  - `warnings` and `messages`: the run's warnings and info findings. Until now only `errors` were kept.
  - `stages`: one per provisioning step, with its status (`success`, `failed`, or `skipped` and why), its timing,
    each phase it ran (`setup`, `check`, `plan`, `apply`, `destroy`) and the findings that name it. See
    [Stages](../docs/design/audit-trail.md#stages).
- **A deploy that fails after a step succeeded is recorded as `partial`**, not `failed`: something changed before it
  stopped. The metrics' `stages_total` and `stages_failed` now count real steps; `outcome` there, and in the sent
  event, stays `success` or `failed`.
- The audit metrics (`_metrics.json`) now fill `tenant` and `commit_sha`, and count the policy checks the manifest
  records in `policy_checks_total` and `policy_checks_failed` (left out when no policy was judged).
- The audit metrics say why a failed run failed in `error_category`: `policy` (a denying policy), `auth`, `timeout`
  or `state_lock`, recognised from strata's own error codes and markers, and `unknown` otherwise. See [Why a run failed](../docs/design/audit-trail.md#why-a-run-failed).
- `strata audit status` and `audit changes` name the step a failed or partial run stopped at, for example
  `partial (apply_apps)`, and as `failed_step` in JSON output.

### Changed

- **The audit manifest copies the build's record.**
  - `commit_sha` and `artifacts.repositories` describe what was built, even when the deploy runs in a later job or
    the checkout moved.
  - The deploy no longer reads a checkout, and no longer repeats the build's warning.
  - A remote the workspace names but the build copied nothing from, such as a chart-based module's remote, is
    listed without a commit.
  - A build made before this release is read at deploy time, as before.
- `artifacts.repositories` in the audit manifest is sorted by name.
- Pushing from a pipeline's checkout (an audit sink or a GitOps step on a `path` remote):
  - pushes only commits strata made. A checkout of a feature branch or a pull request's merge is refused instead of
    pushed to the target branch;
  - pushes a commit an earlier run left unpushed, also when there is nothing new to commit;
  - retries only when the branch moved, not when a protected branch or a hook refuses the push;
  - a GitOps destroy fails when `git ls-files` fails, instead of deleting the file without committing.
- A GitOps step (`argocd`, `flux`) finds its checkout or clone under the deploying solution's folder, not the
  folder the build ran in. A build output carried to a deploy in another folder, such as a separate stage on a
  self-hosted agent, no longer looks for a `path` remote's checkout in the build's folder.
- An audit git sink's `branch` may not start with `-`, the same rule as `gitops.branch`.
- `extends` merges a stage's `health_checks` by `name` when both deployments set the stage, instead of the child's
  list replacing the base's, and appends `configurations` base-first like `environments`. Both fields are accepted
  but not used yet, so no deploy changes.
- The exported workspace schema accepts one name for a resource's `depends_on`, as strata already did, so an editor
  no longer flags `depends_on: other`.
- The `checkov_policy`, `release_gate_policy` and `image_gate_policy` "cannot evaluate" findings carry a hint, as
  `cve_policy`'s already did: fix the cause, or what changing `on_missing_data` trades off.
- `strata integration check NAME` says when an undeclared NAME is a v1 integration type not ported yet (such as
  `ansible`), as a declared document of that type already did, instead of only "not a known integration type".
- **The audit event's `event.outcome` is `failure`, not `failed`**, for a failed or partial run, as ECS requires. A
  SIEM rule that matches `failed` must match `failure` instead.
- `strata validate` no longer reports `path_remote_not_pushable`: an audit sink or a GitOps step may now push to a
  `path` remote.

### Removed

- Seven audit manifest fields nothing ever filled. Older manifests still load: `force` was written as `false`, and is
  dropped when a manifest is read.
  - `commit_author` and `commit_message`: the deployed commit is often not the one that made the change, so they
    would have named the wrong author; `git show <commit_sha>` gives both for the commit that was built;
  - `force` (`deploy run --force` has no effect), `pull_request`, `outputs`, `signatures`, and `metadata`, replaced
    by `pipeline`.
- The audit metrics' `resource_changes` and `sections` (cost, CVE, drift), never filled: only Terraform could count
  resource changes, and nothing measured the sections.
- A stage's `outputs`, `outputs_artifact` and `topology`, also never filled. Output values stay in the workspace's
  `output_store`; a step can target several topologies.

## [2.7.0] - 2026-11-14

Several products in one ring can share pins without copying them: a deployment lists several version documents.

### Added

- **`Deployment.spec.version` takes a list of version documents** whose pins apply together, for example a shared
  `prd-core` and a product's own `prd-datahub`. Through `extends` the lists append, base first. Each pin has one
  owning document per deployment: two listed documents pinning the same target is an error
  (`version_pin_conflict`), even with equal values. A single name works as before.
- `strata validate` checks each deployment's documents together: `version_ring_conflict` (documents tagged for
  different rings), `version_document_unused` (a listed document whose pins the deployment uses none of, while
  other deployments do), `version_listed_twice`, `version_ring_drift` (a shared document's pin at two values in
  one ring), and the information findings `version_pin_unused` and `version_ring_none`.
- **`--pin` is repeatable** on `build run`, `deploy run`/`plan`/`setup`/`check`/`apply`/`destroy`, `deploy images`,
  `policy` and `integration`, and what it names replaces the deployment's whole list for the run. Leaving out a
  document that pins something the deployment uses is a warning (`version_pin_dropped`).
- `build run` writes `version.yaml`, an ordinary version document with the pins the build used, and
  `resolved.yaml` gains `pinned_by` and `pin_sources` (the document each pin came from); its `version` is a list
  when the deployment lists several documents. Pin logging, `deploy images` and the SBOM name the document each
  pin came from.
- `strata version show NAME`: a version document's pins and the deployments that list it.
- `strata promote status` has an `owner` column (`shared` when deployments of another workspace list the
  document), and `promote apply --shared` also promotes pins of a shared document. Without a workspace,
  `promote status --ring prd` shows what the whole ring runs, every workspace in one table.
- An untagged version document no deployment lists is information (`version_document_unlisted`).
- **`strata validate` reports documents no deployment reaches**, as information (`document_unreferenced`, with a
  hint): a workspace, provider, resource, DNS zone, network, firewall, namespace, module, tenant, environment or
  asset that no deployable deployment reaches through any reference or `${value:}` token. Usually a leftover or a
  misspelled name elsewhere. Partial bases, kinds bound by type and kinds with their own check are left out.
- A `partial: true` deployment, environment or tenant that nothing `extends` is information (`base_unused`).
- `strata graph --unreferenced` lists every cleanup candidate, one line per document with the reason and the file:
  documents no deployment reaches, partial bases nothing extends, version documents no deployment lists, and
  artifacts no document names.
- `strata deploy list` rows have `versions`; `--version` matches any listed document.
- **Findings can say what to do**: a `hint` shown under the finding on the console, as `diagnostics[].hint` in
  JSON, and in the VS Code problem. Every new version finding has one, as does `cve_policy_missing_data`, and
  `docs/config/version.md` lists each version code with what to do.

### Changed

- `promote status` and `promote apply` read a workspace's rollout from its deployments: the tagged document a
  deployment lists gives its ring, and its rows are the pins the deployment runs. `promote apply` writes each pin
  into the document that owns it, skips a shared document unless `--shared` is given, never writes a customer's
  own document, and lists what it skipped.
- `deploy run` compares a Helm build's chart and artifact pins with the build's `version.yaml` by value, so a
  version document edited after the build is caught even when its name is the same (`build_version_mismatch`).
- `strata version update NAME` offers only the targets the deployments listing NAME use, and none another of
  their documents already pins.
- `strata validate` works out what each deployment uses once per run, scanning each shared document once: about a
  quarter faster on a solution with 300 deployments.

### Removed

**Breaking, in a minor release (ADR-0065):** delete these before upgrading.

- **`Version.spec.workspace`.** A version document names no workspace: the deployments that list it decide where
  it applies, so one document can be shared by deployments of several workspaces. A document that still declares
  it fails to load, with a message saying to delete the `workspace:` line. `version_workspace_mismatch` is gone
  with it.
- **`strata version new --workspace`.**
- **`version` in `strata deploy list` rows** (`data.deployments[].version`): read `versions`, the list.

### Fixed

- **One version document can be shared by deployments of several workspaces.** The first deployment referencing a
  document no longer fixes its workspace, so the second no longer fails with `version_workspace_mismatch`.

## [2.6.3] - 2026-11-13

`validate --strict` passes again on solutions that stage an artifact before its first deployment.

### Fixed

- **`artifact_unused` no longer fails `validate --strict` for an artifact staged before its first deployment.**
  Since 2.6.0 it warned on every artifact no deployment uses, including one a document already names: a
  `store: artifact` variable in an environment no deployment lists yet, a `${artifact:}` token, a module service or
  a version document's `pins.artifacts`. Such an artifact is now information, and the message names the references.
  An artifact nothing names at all, a leftover or a typo, is still a warning.
- `strata version update` offers a pin for a staged artifact, so its version can be prepared before the first
  deployment. It still leaves out an artifact nothing references.

## [2.6.2] - 2026-11-13

`validate --strict` passes again on solutions whose artifacts name a registry a consumer prefixes.

### Fixed

- **`artifact_registry_mismatch` no longer fails `validate --strict`.** It is information now, not a warning. Since
  2.6.0 it warned on every artifact whose `image_name` has no host while `spec.registry` names one, which is right
  where a consumer adds its own registry: a Terraform root that imports the image into a per-deployment registry
  through a `store: artifact` variable, or a chart with its own `image.registry`. Where `image_name` is pulled as
  written (a Compose service), the information still says to write the full reference.
- The reference `artifact_registry_mismatch` suggests keeps `spec.registry`'s path: `cdn-feeds.example.com/int-docker`
  with `src/api` gives `cdn-feeds.example.com/int-docker/src/api`, not `cdn-feeds.example.com/src/api`, which a
  ProGet feed, a Harbor project or an ACR namespace does not resolve.

## [2.6.1] - 2026-11-13

The container image builds again; for 2.6.0 the build failed.

### Changed

- **The container image runs Python 3.14** (was 3.13), the newest version CI tests strata on. Its tools are updated:
  uv 0.13.8, the Docker CLI 29.9.2, Trivy 0.76.2 and Checkov 3.4.3.
- **Faster `build run` and `deploy run`** (already in 2.6.0, missing from its notes). strata reads the installed
  plugins (integrations and SBOM collectors) once per command instead of on every lookup, each read having scanned
  every installed Python package. A plugin installed while a command runs is picked up by the next one. A Terraform
  file read more than once in a command (for the SBOM, then for the declared outputs and variables) is parsed once.
  `sln init` and `sln update` render each kind's schema once.

### Fixed

- **The container image build failed** (`"/uv.lock": not found`). The build copied `uv.lock`, which is not
  committed, and synced `--locked`. It now resolves `pyproject.toml` as CI's test job does, with a pinned uv, until
  a lock resolved against public PyPI is committed.

## [2.6.0] - 2026-11-13

Deployment documentation: `strata deploy output`, `strata deploy report` and `spec.documentation`, built on a
per-step output store ([docs/design/deployment-documentation.md](../docs/design/deployment-documentation.md)).

Also: parameter sets, so one deployment, environment or tenant base serves many instances
([docs/design/parameter-sets.md](../docs/design/parameter-sets.md)), with `strata render` to see where each value
comes from; OpenTofu as a provisioner tool; a full container image; `strata deploy steps`; and Helm charts rendered by
default, so the image policies judge the images they run.

### Added

- **Parameter sets: one deployment base for many spokes.** A new kind, `parameterset`, holds one instance's plain
  values. A deployment names sets per role in `meta.params` (`params: { hub: hub-hub01, spoke: spoke-acme-001 }`),
  and any document of its `extends` chain reads them with `${param:<role>.<key>}`, in any field of its spec,
  reference fields included (`tenant`, `environments`). Values are filled in when the solution loads, and each
  deployment is then validated as if written out in full (ADR-0061).
  - Sets named along the chain merge per role, base first: a base's sets are defaults, the leaf's override them.
  - `meta.name_rule` (`spoke-${param:spoke.name}`) checks each deployment's name against its values
    (`name_rule_mismatch`).
  - A problem is reported on the field you wrote, with the values that made it and the deployment it was resolved
    for (`param_missing`, `param_not_scalar`, `unknown_reference`). A value nothing reads is information
    (`param_unused`), so `validate --strict` still passes.
  - Deployments only for now; environments and tenants follow.
  - The exported deployment schema (`.strata/schemas/deployment.json`, from `strata sln init`/`update`) accepts a
    `${param:}` token in every spec field but `extends` and `partial`, so the YAML editor no longer underlines
    `tenant: ${param:spoke.tenant}`. Run `strata sln update` to refresh the schemas.
  - `docs/how-to/parameterised-deployment-bases.md` walks through a full example.

- **`extends`, `partial` and parameter sets on environments and tenants.** An environment or tenant can build on a
  `partial: true` base with `spec.extends`, name parameter sets in `meta.params`, read them with `${param:}`, and
  require a name with `meta.name_rule`, as a deployment can. Both are merged when the solution loads, so every reader
  (value assembly, `strata values`, tenant defaults, `${value:}`, attributeconfig) sees the merged document.
  - Environments merge `properties` and `custom` per leaf key; a `variables`, `secrets` or `features` entry with the
    same `key` replaces the base's whole entry. Tenants replace `geographies` (never join them), append
    `environments` after the base's, and merge `properties`, `custom` and `configuration` per leaf key.
  - A base is never used: listing a partial environment is `environment_not_listable`, naming a partial tenant is
    `tenant_not_selectable`, and reading either with `${value:}` is `value_reference_to_base`.
  - A tenant's `display_name` is now required only when the tenant is neither `partial` nor built with `extends`.
  - The exported environment and tenant schemas accept `${param:}` tokens; run `strata sln update` to refresh them.
  - `docs/how-to/environment-and-tenant-bases.md` walks through a full example.

- **attributeconfig checks parameter sets.** `kind: parameterset, block: values, view: document` checks the shape of
  each set; `block: params, view: effective` checks the values a deployment, environment or tenant receives once its
  sets are merged, with one top-level key per role (`required: [spoke, hub]`). A selector path now walks into a map,
  so `meta.labels.role: spoke` selects sets by label.

- **`strata render KIND NAME`: where each value comes from.** Shows a deployment, environment or tenant as strata
  uses it (its `extends` chain merged, its parameter sets filled in, a deployment's tenant defaults folded in), one
  line per field, with the document that wrote each value and, for a value filled in from a parameter set, the text
  as written and the role, key and parameter set it read. `-o json` gives the same as data. Secret values are always
  masked. Runs nothing and needs no valid solution, like `deploy list`.

- **The strata agent skill covers parameter sets**: the `${param:}` token, bases for environments and tenants,
  `meta.name_rule`, the attributeconfig views and the pitfalls. Run `strata sln update` to refresh
  `.claude/skills/strata/SKILL.md`.

- **A full container image, `ghcr.io/huybrechtsxyz/strata:<version>-full`** (and `latest-full`): strata with
  OpenTofu, Helm 4, the Docker CLI with Compose, Trivy and Checkov, for a pipeline that runs Helm or Compose steps or the CVE and
  Checkov policies. The image you pull today is the slim variant: `strata:<version>` and `latest` are unchanged, and
  are also tagged `-slim` and `latest-slim`. Neither variant has Terraform, whose licence is not settled for a public
  image; extend either one with your own (`docs/design/cli-image.md`).
- **OpenTofu: `tool: opentofu`** runs a root module with `tofu` (OpenTofu 1.6 or later), with everything a
  `tool: terraform` step has: the `backend`, the `strata` payload and `TF_VAR_` values, saved plans, destroy,
  outputs, the lock policy, the SBOM and the Checkov policy. Bind a `type: opentofu` integration to pin its version.
  - The lock policy and the SBOM read a short provider source as `registry.opentofu.org` when `tofu init` locked it
    so, and the lock policy says `tofu init`.
  - `strata validate` errors when a Terraform or OpenTofu provisioner binds an integration of the other type
    (`provisioner_integration_type_mismatch`), or when a `terraform` integration's `spec.command` runs `tofu` or
    the reverse (`integration_command_other_tool`). Running `tofu` through `type: terraform` worked by accident,
    with Terraform's version check and registry; switch it to `tool: opentofu` and `type: opentofu`.
  - `docs/config/workspace.md` has the migration steps from Terraform.
- **`strata deploy steps DEPLOYMENT`** lists the execution steps `deploy run` would run, in its order, for a
  pipeline to plan its jobs. It runs nothing and needs no build or credentials.
  - Each step has its `scope`, `order`, `level` (steps on one level do not depend on each other), `depends_on`,
    the tool it needs, `capabilities` (`saved_plan`: `deploy apply` can take it; `destroy`; `container`), its
    declared and effective targets (topologies expanded) and its stage `timeouts`.
  - `data.scopes[]` gives each scope the scopes it waits for; scopes that depend on each other are marked
    `orderable: false`, with a `scope_cycle` warning.
  - `--stage` and `--scope` select as on `deploy run`. An empty selection exits 0; values that matched no step
    are in `data.unmatched`.
  - `--destroy` lists teardown order. `--check-tools` checks each listed step's tool on this machine (on `PATH`,
    required version) and exits 3 when one is not ready.

- **The SBOM, the image gate and the audit manifest say which images strata does not deliver.** A Helm module's
  declared service image is still listed and scanned, but the chart decides which image runs.
  - `sbom.json` gives it `strata:image-delivered: false` and `strata:image-delivery: helm module: the chart
    decides`.
  - `image_gate_policy` names it `... (declared only)`.
  - The deploy audit manifest records it with `delivered: false`.
  - `strata:used-by` now lists every use of an image found by more than one collector, not only the first
    collector's.
- **`spec.sbom.render_charts`** (workspace, default `true`, see "Changed"). `build run` renders every Helm chart with
  `helm template`, offline and with strata's values, and lists every image it deploys in `sbom.json`, sidecars and
  init containers included (`strata:found-in: rendered-chart`). Each records the container in its use
  (`strata:used-by: chart:<namespace>/<reference>/<container>`) and the reference as the chart writes it
  (`strata:image`), which keeps a tag the purl drops for a digest-pinned image.
  - A registry chart is rendered from the archive the build pinned in `.strata/helm/`, only while its digest
    still matches.
  - A declared Helm image the module's rendered chart does not run gets an `info` line
    (`sbom_declared_image_not_rendered`) and the reason `helm module: not in the rendered chart`.
  - A chart that cannot be rendered gets an `info` line (`sbom_chart_not_rendered`): no `helm`, a dependency
    not vendored under `charts/`, or a registry chart that is not pinned or whose cached archive changed.
  - Those images reach `cve_policy`, `image_gate_policy` and `image_tag_policy`, so a `deny` gate can fail on an
    image it never saw before.
- **`image_tag_policy` judges the images rendered charts run**, read from the build's
  `sbom.json` by `build run`, `deploy run` and `policy check`. `strata deploy images` reads no build and is
  unchanged.
  - A new origin, `chart`. A workspace that lists `origins` gets these images only once it adds `chart`.
  - Each is named `REFERENCE/CONTAINER` (`whoami/shipper`), the name an `allow` entry uses.
  - `require_pin` does not apply to them, and the fix points at the chart's values.
  - A declared Helm image the chart also runs is judged once, as delivered. A Helm module whose chart rendered an
    image is no longer reported as `image_unknown_to_strata`.
  - An info line (`image_tag_policy_rendered_images`) names the `sbom.json` and when it was written, so
    `policy check` and `deploy run` say which build they judged. An `sbom.json` that cannot be read is a warning
    (`image_tag_policy_sbom_unreadable`), and the declared images are still judged.
- **`strata deploy images` says which images strata delivers.** Strata delivers an image when it writes it into
  what runs:
  - a Compose service;
  - an artifact a step receives through a variable, or one an `${artifact:}` token delivers. In a Helm module only
    a token in the chart's own keys (the module's or a service's `configuration`) delivers it; a token in a
    service's `environment` sets an environment variable, so it is a use, not delivery
    (`no (helm module: no ${artifact:} token in the chart's values)`), as `artifact_not_delivered` judges it.

  A Helm module's service image is only declared, because the chart decides which image runs.
  - The console gets a `DELIVERED` column whenever an image is not delivered, for example
    `no (helm module: the chart decides)`.
  - JSON gets `data.images[].delivered` and `.delivery`.
  - A Helm module that declares no service `image` or `artifact` is listed under "Known only to Helm"
    (`data.unknown_image_modules[]`), with its chart and version.
- **`image_tag_policy.on_unknown_image`** (`skip` | `warn` | `block`, default `warn`), for a Helm module whose
  images strata does not know (`image_unknown_to_strata`). It is independent of `enforcement`. `allow` does not
  exempt a module; declare its images to have them judged.
  - A workspace with an `image_tag_policy` and such a module now gets a warning on `build run` and `deploy run`.
  - The module is reported when `origins` covers `module-service` or `chart` (or is omitted): a chart-only policy
    hears about a chart whose images it could not judge.
  - A declared Helm image is still judged, and its finding says "declared only, the chart decides which image
    runs".
- `${artifact:NAME.FIELD}`, a token for an artifact's `image_name`, `image_tag` or `image_ref`, with the
  deployment's version pin applied. It works in every field a `${var:}` token resolves in at deploy (a Terraform
  payload or backend, Helm values, a Compose file, a script's arguments), so an artifact no longer needs a
  `store: artifact` variable declared only to pass one field along. `${artifact:NAME.image_tag}` on an artifact with
  no tag and no pin is an error (`unavailable_artifact_token`), never an empty tag; an unknown artifact or field is
  `unknown_artifact_token`. `strata validate` judges both per deployment. A `store: artifact` variable still gives
  Terraform the value as a variable. An artifact used through the token is an image the deployment runs:
  `strata deploy images` lists it with `via: token:KIND/NAME`, and the SBOM, the image gates and `image_tag_policy`
  judge it.
- `strata validate` warns `artifact_not_delivered` for a Helm module service that names an `artifact` while no
  `${artifact:NAME.FIELD}` token for it appears in the module's or a service's `configuration`. Strata writes no
  image into a chart's values, so such an artifact (and its version pin) changes `deploy images` and the SBOM but not
  what runs. Deliver it in the chart's own keys, for example
  `configuration: {image: {repository: "${artifact:NAME.image_name}", tag: "${artifact:NAME.image_tag}"}}`.
- `strata validate` warns `artifact_registry_mismatch` when an artifact's `registry` names another registry than
  its `image_name` is pulled from (an `image_name` with no host is Docker Hub). `registry` is documentation: strata
  never adds it to the image reference, so the runtime pulls `image_name` as written. Put the host in `image_name`.
- `strata deploy images` reports an artifact's `integration`, by name: an `INTEGRATION` column when any image
  has one, and `data.images[].integration` in JSON, so a pipeline that copies the images knows which
  credentials each one needs. Nothing is resolved from it, so no credential appears.
- `strata validate` warns `artifact_unused` for an artifact no deployment uses: no `store: artifact` variable a
  step receives, no module service `artifact` and no `${artifact:}` token in a document a deployment reaches.
  `strata version update` no longer offers a pin for such an artifact, and says which it left out.
- An artifact's `image_tag` and an `artifacts` pin can be a tag, a digest or both: `1.4.2@sha256:<hex>` gives
  `name:1.4.2@sha256:<hex>`. Two more fields read the parts, `image_tag_name` and `image_digest`, as a
  `${artifact:}` token or a `store: artifact` variable's `field`. `strata deploy images` gains a `DIGEST` column and
  `data.images[].image_digest`. `image_tag_policy` gains `require_digest` (`image_without_digest`).

- `strata deploy output DEPLOYMENT [STEP | STEP.KEY]`, the `terraform output` equivalent. It reads the outputs each
  step recorded in the workspace's `output_store`, so it needs no Terraform state or provider credentials, only
  access to the store. A sensitive output shows as `<sensitive>`: strata never stores its value, so `--format raw`
  on it fails (exit 2) and shows its description instead. `--format raw` prints one bare value on stdout, with the
  run's report on stderr, for `$(...)` in a script. With `-o json`, each output carries its description. Exit 2 for
  an unknown step or key, 3 when the workspace has no `output_store`. A report record from a different deploy than
  the values (`report: mismatch`) is not applied to them.
- `deploy run` also records a report record per step, `strata/deployment-report/<deployment>/<step>`: the names of
  its sensitive outputs and each output's `description`, read from the root module's `output` blocks (`*.tf` and
  `*.tf.json`). Never a value.
  Above the backend's size limit, descriptions are shortened, then left out (`report_store_record` warning). A failed
  write is a warning. Destroy marks it destroyed. `strata build run` sizes it from the rendered `.tf` files and warns
  early (`report_record_size`); when the output store cannot be resolved where the build runs, it skips the estimate
  with a warning (`report_estimate_skipped`) and the build goes on.
- `strata deploy report DEPLOYMENT [--step NAME]...`, the handover document: each step's outputs, the secrets each
  step used with where to find them, and the deployment's images. No secret value is ever read or shown: every secret
  and every sensitive output is `********`. A secret is listed by location: the vault URL and name for
  `azure-keyvault`, address, project, environment and name for `infisical`, the environment variable for
  `environment` and `github`. A `constant` secret is shown as held in source, with a warning
  (`secret_held_in_source`). Only secrets a step used are listed: `${secret:}` tokens in its input, the Terraform
  variables its root module declares (strata passes every value as `TF_VAR_<key>`, Terraform reads only declared
  ones), `script.values`, and the secrets an `output.template` reads. A script without `script.values`, or a
  template that reads `secrets` dynamically, counts as using every secret. `-o json` carries the same data.
- `strata deploy report --format markdown` renders the handover document as Markdown, `--template FILE` replaces
  it with a Jinja2 template (sandboxed; it receives the `--output json` data, in which nothing holds a secret value),
  and `--output-path FILE` writes it to a file. On stdout, the document is the only output; the run's report goes to
  stderr. The document opens with the last successful deploy: who ran it, when, the commit and the audit record.
  `deploy run` keeps that summary in the output store (`strata/deployment-audit/<deployment>`), so the report
  never needs the git audit sink.
- `spec.documentation` on a deployment: after each successful `deploy run`, the handover document is written as
  `_handover.md` next to the audit manifest and pushed with it by every enabled git audit sink. `strata validate`
  rejects it without an `output_store`, without an enabled git audit sink, or with a missing or invalid template. A
  render failure, any error a template raises included, is a warning, never a failed deploy. Under `deploy run
  --pin`, the document lists the pinned version's images.
- `deploy run` now records the secrets each step used in the report record, for Helm and Compose steps too.
  `build run` includes them in its size estimate, for every step type.
- `strata validate` warns about a secret that sets `version` (`secret_version_ignored`): no store reads it yet, so
  the latest version is always used.
- `strata validate` rejects an `azure-keyvault` secret whose `value` is a URL (`keyvault_secret_value_is_url`). The
  value is the secret's name in the vault the integration points at. A resource that needs the secret's address,
  such as App Gateway's `key_vault_secret_id`, takes it as a variable.

### Changed

- **`--stage` and `--scope` are repeatable** on `deploy setup`, `check`, `plan`, `apply`, `run` and `destroy`.
  A step is kept when it matches any value of an option, and both options when both are given
  (`--scope infra --scope network`). One value of each works as before.
- **`build run` renders Helm charts by default** (`sbom.render_charts` defaults to `true`). `sbom.json` lists
  the images every Helm chart runs, and `cve_policy`, `image_gate_policy` and `image_tag_policy` check them, so a
  pipeline with a Helm module and a `deny` gate can fail on a sidecar or init container nobody scanned before.
  Run `strata build run` and `strata policy check` before upgrading the pipeline, and fix or `allow` what they
  report. To keep the declared images only, set `sbom: {render_charts: false}` on the workspace. Without `helm`
  on the build agent each chart is an `info` line and is skipped.
- **`build run` judges `image_tag_policy` at the end**, after `sbom.json` is written, next to the other build
  policies, so it can judge the images rendered charts run. A `deny` (and `on_unknown_image: block`) now fails the
  build after the sources are cloned and the charts rendered, with the output on disk. With `--clean`, the previous
  build is gone by then. A denied build now records its result in `policy_results.json`. To fail fast, run
  `strata deploy images` or `strata policy check` before `build run`. `--dry-run` still judges the declared images.
- An artifact's `image_tag` must be a tag, a digest or `tag@digest`; another shape fails when the document loads.
  An `artifacts` pin of another shape is an error in `strata validate` (`artifact_tag_invalid`), and
  `strata version set` refuses to write one. Before this, `1.4.2@sha256:...` gave `name@1.4.2@sha256:...`, which
  no runtime pulls.
- An `images` pin must be a whole image reference with a tag, a digest or both (`postgres:16-alpine`); another
  value is an error in `strata validate` (`image_pin_invalid`), and `strata version set` refuses to write one. A pin
  replaces the service's whole image, so `db: 16-alpine` ran the image `16-alpine` from Docker Hub, and
  `db: postgres` floated on `latest`. Two warnings join it: `image_pin_renamed` when the pin names another image
  than the service runs (`postgres` and `docker.io/library/postgres` are the same image), and `pin_not_applicable`
  when the service declares no `image`, so the pin changed nothing. `--available` is not checked.
- In `strata deploy images -o json`, `data.images[].image_tag` is now only the tag part. A digest is in
  `image_digest`, so a digest-only image has `image_tag: null` where it had the digest. The same split
  applies to a module service's literal `name:tag@sha256:...`. An image with a digest is never floating in the SBOM,
  and `image_tag_policy`'s `reject_tags` and `tag_pattern` judge the tag part of `tag@digest`.

- An artifact reached only through a `store: artifact` variable is listed by `deploy images`, and judged by the
  SBOM, the image gates and `image_tag_policy`, only when the deployment can receive that variable: a `${var:KEY}`
  token in a document it reaches, or an execution step that gets every variable (Terraform, a script without
  `script.values`, an `output.template` that reads it, or a tool strata does not know). A variable declared for
  a Helm- or Compose-only workspace that nothing reads no longer makes the policy fail on an image that never runs.
- `strata validate` rejects `${value:artifact.NAME.spec.image_name}`, as it already rejected `spec.image_tag`
  (`value_reference_pinnable_field`). Such an image was never pinned and never listed by `deploy images`, the SBOM
  or `image_tag_policy`. Replace it with `${artifact:NAME.image_name}`, which the message names. The artifact's
  free-form fields (`spec.configuration.*`, `spec.properties.*`, `spec.registry`, ...) stay readable through
  `${value:}`.

- The output store keeps one key per step, `strata/step-outputs/<deployment>/<step>`, instead of one key for the
  whole deployment (ADR-0057). On `azure-appconfig`, which allows 10 KB per key, the limit now applies to one step
  instead of all steps together. Existing records keep working without a redeploy: a step without a key of its own
  is read from the old `strata/deployment-outputs/<deployment>` key, and while that key exists each deploy updates
  it too, so an older strata version reading it never gets an outdated value. A later release removes both.
- `deploy run` warns when a step's recorded outputs pass 8,000 bytes on a backend with a size limit
  (`output_store_record`), and when they pass the limit it names the step, its size and the limit instead of
  passing on the backend's own error. The step's deploy still succeeds, as before. No value is recorded then, and
  the step's earlier values are no longer read either: its key holds an "omitted" marker and it is removed from the
  old key, so a later step reading one of its outputs fails with that reason instead of getting a value from an
  earlier deploy. `deploy output` shows it as "too large for the output store".
- `strata values get --format raw|env|export` writes the run's header, findings and footer to stderr, so stdout
  holds only the values and `$(strata values get app KEY --format raw)` captures just the value. `--format table`
  and `--output json` are unchanged.
- The audit manifest records `commit_sha`, the commit that was deployed (`STRATA_COMMIT_SHA`, `GITHUB_SHA`,
  `BUILD_SOURCEVERSION`, else `git rev-parse HEAD`). The field existed but was never filled. `strata audit status`
  and `strata audit changes` include it in their JSON output.

### Fixed

- **`deploy run` refuses a version the Helm build was not made with** (`build_version_mismatch`). A Helm module's
  pins are applied by `build run`, so `deploy run --pin prd-1.5` on a build made with `prd-1.4` installed the
  charts at 1.4 while the run and its audit record named 1.5. The deploy now stops before any step, naming both
  versions and the rebuild command. Build and deploy with the same `--pin`. A destroy, a build without Helm modules
  and a build made before this release are not checked. `resolved.yaml` gains a `version` key.
- **The container image** (`ghcr.io/huybrechtsxyz/strata`) now has `git` and `ssh`, which strata calls itself:
  a `build run` with a remote no longer fails in it, and `ssh_key` auth works. git trusts a checkout mounted with
  `docker run -v`, so the audit record and the image gate get the commit SHA instead of silently none. The user has a
  home directory. The image is built with a pinned `uv`.
  Provisioner tools stay out of it; see the new full variant under "Added".
- **An `sbom.json` that cannot be read no longer crashes a run.**
  - The image gate (`deploy run`, `policy findings`) follows `on_missing_data` when the file is locked or has no
    read permission, instead of stopping on a raw `OSError`.
  - The deploy audit record warns `audit_sbom_unreadable` instead of crashing after the deploy has run. A corrupt
    file is still referenced and hashed, without a component count; one that cannot be read is left out.
  - An SBOM with no components (CycloneDX then leaves out the `components` key) is an empty SBOM, not a broken
    one: the image gate says there are no images instead of reporting missing data.
- **A version pin is logged once, where it is applied** (`version pin applied`). `build run` logged each image and
  chart pin a second time while writing the SBOM, and `deploy run` again while writing the audit record; both only
  re-read what the build applied. `deploy run` logs an `${artifact:}` pin only for an artifact a token of that
  deployment names, and `strata validate` logs none.
- Schema descriptions (`strata schema`) and docstrings cite each doc where it is now. 139 citations of 13 docs
  pointed to a path the doc had moved from; a test now fails on any such citation.
- `strata promote status` marks an `images` pin `← behind` by its tag. An image pin is a whole reference
  (`acme/api:1.2.0`), which never parsed as a version, so no image pin was ever marked behind. Siblings that pin
  different images are not compared, and an `artifacts` pin of `tag@digest` compares its tag.
- A registry chart pull on Windows no longer fails with a bare `PermissionError` when another process (a virus
  scanner reading the new archive) briefly holds a file in its staging directory. Removing that directory is best
  effort, so the pull's own result stands, such as `helm_chart_digest_changed`. A failure to store the entry is
  reported as `helm_chart_pull_failed`. A later pull removes a `.pull-*` directory left in `.strata/helm/` once it
  is more than an hour old.

- A Compose step deployed twice from one build (`deploy run --dry-run` then `deploy run`, or a retry) deployed its
  stack with every secret empty: the first run rewrote the built `docker-compose.yml` with its tokens resolved, so
  the second found no `${secret:}` token to deliver, and Docker substituted an empty string with only a warning.
  Every `${var:}` and `${output:}` value was also the first run's. `deploy run` now writes the resolved document to
  `docker-compose.deploy.yml` next to it and deploys that, leaving the built file as `build run` wrote it. Like
  before, the file holds no secret value: a secret is `${KEY}`, its value in the `docker stack` process environment.

## [2.5.0] - 2026-11-09

### Added

- strata runs on Python 3.12 and 3.14 as well as 3.13 (`requires-python = ">=3.12"`). No behaviour changes: the
  full test suite passes on all three, and CI now tests every pull request on each of them. Type checking and linting
  target 3.12, the oldest, so code that needs a newer Python fails the checks instead of a 3.12 install.

## [2.4.0] - 2026-11-08

### Added

- The deploy commands print the version and path of each tool whose version they read (`helm 4.3.1
  (/usr/bin/helm)`), and `deploy run`, `apply` and `destroy` record them in the deployment manifest's
  `artifacts.providers` (`tool_version`, `tool_path`, one entry per provisioner). `strata integration check` shows the
  path, and `check`/`list --output json` carry `tool_path` and a new `warnings` list.
- `build run` places a local Helm chart's dependencies in the built chart's `charts/`: the version in a committed
  `Chart.lock`, else the declared version (a range resolved at each build), pulled through the `.strata/helm/` cache;
  a `file://` dependency is copied from beside the source chart. Before, a chart that did not commit its dependencies
  failed at `helm upgrade`. Strata never writes a `Chart.lock`. A dependency whose repository URL matches a declared
  helm or oci remote uses that remote's credentials. `meta.yaml` and the SBOM record each dependency's exact version and
  digest. A dependency the machine cannot pull (no `helm`, credentials that need `--resolve`, `--offline`) is a
  `helm_chart_dependency_not_pinned` warning, and the deploy refuses that chart before any step. New build errors:
  `helm_chart_dependency_lock_out_of_sync`, `helm_chart_dependency_missing`, `helm_chart_dependency_wrong_version`,
  `helm_chart_dependency_repository_name`, `helm_chart_dependency_outside_source`.
- `strata validate` checks the release name and Kubernetes namespace of every enabled Helm module reference, defaults
  included, and fails on what Helm or Kubernetes would reject: `helm_release_name_invalid` (lowercase letters,
  digits, `-` and `.`, at most 53 characters), `helm_kubernetes_namespace_invalid` (lowercase letters, digits and
  `-`, at most 63 characters) and `helm_release_conflict` (two references in one workspace installing the same release
  into the same Kubernetes namespace). The defaults are the module reference name and the strata namespace name, which
  may contain `_`: such a configuration now fails `validate`, `build run` and `deploy` instead of the `helm upgrade`.
  Set `spec.release_name` / `spec.kubernetes_namespace` on the module, or rename the reference or namespace.
- `spec.kube_context` on a deployment names the context in the caller's kubeconfig that its Helm steps deploy to.
  Every `helm` call (deploy, dry-run, uninstall, destroy preview) then uses that context whichever is active, and the
  deploy stops before its first step when the kubeconfig has no such context (`helm_kube_context_missing`) or the
  environment sets `HELM_KUBEAPISERVER` or another `HELM_KUBECONTEXT` (`helm_kube_context_conflict`). Without the field
  nothing changes at deploy; `strata validate` warns (`helm_kube_context_unset`) for a deployment with a Helm step.
- `spec.docker_context` does the same for Compose steps: every `docker` call (`stack deploy`, the `stack config`
  dry-run, `stack rm`, `stack services`) runs with `DOCKER_CONTEXT` set to it, and the deploy stops before its first
  step when Docker has no such context (`compose_docker_context_missing`) or the environment sets `DOCKER_HOST`, which
  would override it, or another `DOCKER_CONTEXT` (`compose_docker_context_conflict`). `strata validate` warns
  (`compose_docker_context_unset`) for a deployment with a Compose step and no `docker_context`. A `${...}` token in
  either field is a schema error.
- `checkov_policy.config_file` names a Checkov config file (e.g. `.checkov.yaml`) relative to the root of the
  repository each scanned provisioner or Helm module comes from. `build run` copies it into the build path
  (`checkov-config/`) and passes it as `--config-file`; `strata policy check` and `policy findings` use that copy. A
  repository without the file is reported through `on_missing_data`. Flags strata sets itself (`skip_checks`,
  `include_checks`, `framework`, ...) win over the same keys in the file.

- `build run` pins every registry Helm chart: it pulls the chart into `.strata/helm/` (in an isolated Helm
  configuration, with the remote integration's credentials) and records the exact version, the archive's SHA-256 and
  its subcharts in the module's `meta.yaml`. An exact `chart_version` already cached needs no network and no `helm`.
  Registry charts now get the configuration key check at build and `helm lint` in the check phase, and the SBOM
  records their exact version, `SHA-256` hash, `appVersion` and subcharts. When the build cannot pull (no `helm`, a
  credential that needs `--resolve`, or the new `build run --offline`), the chart is left unpinned with a
  `helm_chart_not_pinned` warning and the build still succeeds (ADR-0054).

### Changed

- **Breaking:** strata passes Helm 4's flags by default: `helm upgrade --wait=watcher --rollback-on-failure` and
  `--dry-run=client` instead of `--wait --atomic` and `--dry-run`, so Helm 4 no longer prints deprecation warnings.
  Helm 3 is deprecated and needs a declaration: a `helm` integration whose `spec.version` allows no Helm 4 keeps the
  old flags (and gets a `helm_3_deprecated` warning). A deploy command whose steps include a Helm step, and any
  command that checks a declared `helm` integration, now reads `helm version` first; Helm 3 without the declaration
  stops there with `helm_3_not_declared`, before any step (a warning under `deploy destroy`, which runs only
  `helm uninstall`). To stay on Helm 3, add:

  ```yaml
  apiVersion: strata.huybrechts.xyz/v2
  kind: integration
  meta:
    name: helm
  spec:
    type: helm
    capabilities: [container]
    version: "<4"
  ```

  With Helm 4 the wait uses kstatus (`watcher`), so the deploy identity needs the `watch` verb on the chart's
  resources ([ADR-0055](../docs/decisions/0055-helm-4-by-default-helm-3-only-when-declared.md)).
- The Helm configuration key check no longer warns about a key named after a chart dependency (or its `alias`) or
  `global`: Helm passes those to subcharts.
- `deploy run`, `plan` and `apply` install a registry Helm chart from the archive the build pinned, not from the
  registry: before the first step they take it from `.strata/helm/` or pull exactly that version again, and stop on an
  unpinned chart (`helm_chart_not_pinned`) or a different archive (`helm_chart_digest_changed`). A build made before
  this release has no pin, so rebuild before deploying. A CI build job needs `helm` (strata's image does not ship it)
  and the registry credentials for its registry charts to be pinned.
- Helm and Compose steps honour a stage's `timeouts.plan` and `timeouts.apply` (and `STRATA_TIMEOUT_<STEP>_PLAN` /
  `_APPLY`); before, only `check` and `destroy` reached them. For Helm the timeout is per release: an `apply` timeout
  of N seconds sets Helm's `--timeout` to N/2, leaving the other half for the rollback. Without an override
  nothing changes (600 s and `--timeout 5m`).

### Fixed

- Helm: a local chart keeps its own default values. `build run` used to write the module's values over the chart's
  `values.yaml`, so every default the module did not repeat was lost, and a template reading one failed with `nil
  pointer evaluating interface {}`. The module's values are now `strata-values.yaml` beside `meta.yaml`, given to Helm
  with `-f` on top of the chart's defaults, as for a registry chart. A module that relied on the chart's defaults being
  dropped now gets them.
- Helm: a registry chart module with no `services` and no `configuration` can deploy. No values file was written, and
  `helm upgrade` failed on the missing `-f` file. `strata-values.yaml` is now always written (`{}` when empty).
- Run `strata build run` again before deploying: a build from an earlier version has no `strata-values.yaml`, and
  `deploy` reports that for each Helm module instead of deploying without values.

### Security

- Helm: a module's secret values reach `helm upgrade` on stdin (`-f -`) instead of as `--set-string path=value`
  arguments, where any user of the machine could read them in the process list. A secret inside a list now arrives
  as a list item; `--set-string` read the index as a map key.
- Helm: `deploy plan` and `deploy run --dry-run` no longer stream the rendered manifest, whose Secret `data` is base64
  and was not redacted. Each release is reported as one `Kind/name` line per resource, hooks marked, and is shown
  without `--follow` too.

## [2.3.3] - 2026-11-06

### Added

- `provisioner_lock_policy` on a workspace: `build run` fails (`deny`) or warns (`warn`) when a Terraform or
  OpenTofu provisioner has no `.terraform.lock.hcl`, or one that does not lock every provider it declares. It has
  `rings` and an `allow` list with a reason and an optional expiry, runs in `strata policy check`, and is recorded in
  `policy_results.json`. Opt-in: without it nothing fails.
- Without the policy, `build run` prints an `info` line (`sbom_provider_unlocked`) for each Terraform root whose
  providers end up in the SBOM without a version, or not at all (used without `required_providers` and no lock
  file). `info` never fails a command, not even `validate --strict`.

### Changed

- Image purls in `sbom.json` follow the purl specification: the registry is the `repository_url` qualifier instead of
  part of the name (`pkg:docker/goauthentik/server@2026.5.2?repository_url=ghcr.io`, was
  `pkg:docker/ghcr.io/goauthentik/server@2026.5.2`), and every spelling of a Docker Hub image gives one purl
  (`postgres`, `library/postgres` and `docker.io/library/postgres` are all `pkg:docker/postgres`). Every image purl
  changes once, so Dependency-Track and similar tools see new components. The image gate reads both shapes.
  An image written with `docker.io/...` now reaches the image gate as its short Docker Hub path (`postgres`, not
  `docker.io/library/postgres`): rename such a key in an `image_findings` integration's
  `configuration.images.names`, and check `name_strategy: full`.
- `sbom.json` names what it describes: `metadata.component` is the deployment (with its workspace, `kind:
  version` and the commit being built, `strata:commit`), `metadata.tools` is strata and its version, and the
  deployment depends on every component. The commit comes from the same variables as the release gate
  (`STRATA_COMMIT_SHA`, then the CI's own), else `git rev-parse HEAD`.
- A component's `bom-ref` is its purl instead of a random value, so two builds of one deployment can be diffed.
  A component found by two collectors (an image declared by the module and named in the rendered compose file) is
  listed once.
- An image and a chart in `sbom.json` say where they are used, in a `strata:used-by` property:
  `service:MODULE/SERVICE` and `variable:KEY` for an image, `module:NAME` for a chart. An image used by several
  services lists all of them; before, only the first service name was kept.
- An image or chart whose version a `kind: version` pin chose has `strata:pinned-by: <version document>` in
  `sbom.json`.
- An image referenced by digest (`...@sha256:...`) also lists the digest as a CycloneDX hash
  (`"hashes": [{"alg": "SHA-256", "content": "..."}]`), so tools that match on hashes find it. Only the digest
  already in the solution is used; a tag is not looked up in the registry.
- A Helm chart taken from a `type: helm` remote is recorded with the remote's URL as `repository_url`, and is not
  listed a second time from its materialised `Chart.yaml`.
- A Terraform provider in `sbom.json` has the version locked in its root module's `.terraform.lock.hcl`
  (`pkg:terraform/hashicorp/azurerm@4.12.0`) instead of its `required_providers` constraint (`@~>4.0`), which
  scanners cannot match. Without a lock file the provider has no version. The constraint is kept in the
  `strata:version-constraint` property. A provider used without a `required_providers` entry is now listed from the
  lock file, and a provider from a registry other than `registry.terraform.io` carries it as `repository_url`.
  The lock file is the nearest one in the folder or a parent, so a child module's providers take the root's
  locked version. `.terraform/` folders (what `terraform init` downloaded during a `deploy run` in the same build
  path) are no longer read as source.
- A Terraform registry module in `sbom.json` has a version only when its `version` pins exactly one (`5.0.0` or
  `= 5.0.0`); a range such as `~> 5.0` was written into the purl and is now the `strata:version-constraint`
  property. Two modules from one source at different exact versions are now both listed (before, only the first
  one was).

### Fixed

- An image referenced by digest only (`postgres@sha256:...`) is no longer marked `strata:tag-stability: floating`
  in `sbom.json`, nor reported as a floating-tag warning by `build run`: a digest is the most precise reference.

## [2.3.2] - 2026-11-05

### Removed

- The `path_remote_outside_solution` warning from 2.3.1. It fired for every `path` outside the solution, so
  `strata validate --strict` failed for the sibling layout (`path: ../iac`) that 2.3.1 was made for. Writing `path`
  already states that the checkout was placed by someone else, so a path outside the solution is no longer reported.
  A `path` that does not exist still fails `build run`.

## [2.3.1] - 2026-11-05

### Changed

- The `path` of a `git` remote is now resolved from the solution root (the folder holding `strata.yaml`) and may use
  `..` or be absolute. Before, it had to stay inside the solution. A pipeline that checks repositories out beside
  each other, which is what an Azure DevOps job with several `checkout:` steps does, can now use `path: ../iac` and
  keep one value for CI and a workstation. `strata validate` warns (`path_remote_outside_solution`) when the path
  leaves the solution, so a changed `path` that makes a build read another folder is visible in review.

## [2.3.0] - 2026-11-05

### Added

- A `script` provisioner can set `plan_args` and `destroy_args`. `plan_args` run the script when a preview is
  requested (`deploy run --dry-run`, `deploy plan`); a real `deploy run` never runs them, so the script is not executed
  twice. `destroy_args` make the step destroyable: `deploy destroy --force` runs the script with them, and
  `deploy destroy --dry-run` prints `would run: ...` without executing it. Without `destroy_args` a destroy still
  refuses the step. strata cannot check that a script is free of side effects when run with `plan_args`.
- Every script run sets `STRATA_PHASE` (`plan`, `apply` or `destroy`), so one script can tell which phase it is in.
- A `script` provisioner can set `values`, a list of keys, to limit what the script receives in `STRATA_VALUES`: only
  those keys plus `deployment:name` and `deployment:tenant`. Unset, the script still receives every resolved value. A
  listed key that does not resolve fails the step, and `strata validate` reports a key no environment declares
  (`undeclared_script_value`). Arguments are not limited by it.
- A `script` step can produce outputs: it writes a JSON object to the file named by the environment variable
  `STRATA_OUTPUT_FILE`, and later steps use the keys as `${output:<step>.<key>}`. The `_sensitive` key lists the keys
  that are secret; those are never recorded in the `output_store`. A file that is not valid is ignored with a warning;
  the step does not fail.
- A `git` remote in `strata.yaml` can name a `path` instead of a `reference`: the folder where a pipeline already
  checked the repository out, inside the solution. strata reads it there and never clones it, so the ref is stated
  only in the pipeline and the pipeline no longer has to link its checkout to `.strata/remotes/<name>/<reference>`.
  `path` implies `fetch: external`. The deploy's audit manifest records the checkout's commit, and warns when it
  cannot (not a git checkout, or `git` failed). A `path` remote cannot
  take an `integration`, be pinned by a `version` document, or be pushed to by a GitOps provisioner or audit sink
  (`strata validate` reports the last as `path_remote_not_pushable`).
- `strata deploy destroy --smoke-test`: the zero-contact mode of `deploy run --smoke-test` for a teardown. It reports
  "would destroy step X" per step, last first, without calling any tool or reading the output store. Values must still
  resolve. It reports a step that cannot be destroyed, a filter that selects no step and an `${output:}` reference
  that nothing could serve. `deploy destroy` now needs exactly one of `--force`, `--dry-run` or `--smoke-test`.

### Changed

- A `script` step's `${output:}` references (its arguments, and `<step>.<key>` entries of `values`) are now checked
  before the step runs, like a Terraform step's, and a preview says why one is missing: a preview applies no step, so
  an upstream output exists only if an earlier real run recorded it in the workspace's `output_store`.
- When a step's outputs cannot be collected after a successful deploy, the run now warns with the reason. Before, a
  Terraform or GitOps step whose output command failed said nothing, and a later `${output:}` failed with no
  explanation.
- A failed `init`, `validate`, `plan`, `deploy` or `destroy` now says how the command ended (`exit code N`, or `timed
  out and was killed`) and shows the last 10 lines of its stdout and stderr, with resolved secrets redacted. Before, only
  stderr was shown, so a script that printed its error to stdout gave an empty message, and a timeout looked like any
  other failure.
- `deploy apply` now refuses a `script` or ArgoCD/Flux step before running anything, and says to use `deploy run`.
  These tools write no saved plan, so it used to fail with "run 'deploy plan' first", advice that could not work.

### Fixed

- A sensitive output (a Terraform output marked `sensitive`, or a key a script lists in `_sensitive`) is now masked in
  the streamed output and error messages of the steps that run after it, like a secret is.
- `deploy run --dry-run` and `deploy plan` now show what a `script` step would run (`would run: ...`, secrets
  redacted). The preview was computed and then dropped.
- `build run` now fails when a `script` provisioner's `file` is not in its materialised source. It used to pass, and
  `deploy run` failed later with a raw `[Errno 2]`.

## [2.2.0] - 2026-11-04

### Added

- `strata deploy destroy DEPLOYMENT`: tears down what `deploy run` created (Terraform, Helm, Compose and GitOps
  steps), last step first. It needs exactly one of `--force` (destroy, no prompt) or `--dry-run` (preview, changes
  nothing). Image tag policy and security gates are skipped, so a `deny` never blocks a teardown. A `script` step
  cannot be destroyed and stops a `--force` run before anything is removed. A step that uses `${output:}` needs the
  workspace's `output_store`. See [docs/design/deploy-destroy.md](../docs/design/deploy-destroy.md) and
  [docs/how-to/ci-deploy-pipeline.md](../docs/how-to/ci-deploy-pipeline.md).
- A destroy preview for every tool that can show one: `terraform plan -destroy` (never saves a plan file), the
  resources of a Helm release (never Secret data), a Compose stack's running services, and whether a GitOps file is
  in the config repo.
- `strata audit status` and `strata audit changes` show an `action` (`deploy` or `destroy`) in the table and the JSON.
  A real destroy is audited like a deploy and sends `deployment.destroyed` to audit sinks, so a sink that filters
  `events` must list it.
- Integrations gain `SUPPORTS_DESTROY`, `plan_destroy()` and `destroy_namespace()`, all with defaults.

### Changed

- `docker stack rm` now runs with `--detach=false`, so a Compose destroy returns once the stack's tasks have stopped.
- A rendered `output.template` now ends exactly as its template does. It used to lose one final newline, so a file
  pushed to a GitOps repo had no newline at end of file.

### Fixed

- `strata build run` crashed with a raw `FileNotFoundError` for any ArgoCD or Flux provisioner (one with no `source`),
  because the step's build directory was never created before its GitOps sidecar was written.

## [2.1.0] - 2026-11-03

### Added

- `${deployment:name}` and `${deployment:tenant}` value tokens: the name and tenant of the deployment being run, so a
  workspace's Terraform backend can build every deployment's state key from one rule
  (`key: ${deployment:name}.tfstate`) instead of a per-deployment variable. `${deployment:tenant}` on a deployment
  without a tenant is an error, reported by `strata validate` and by `deploy run`.

## [2.0.0] - 2026-11-02

v2 is a ground-up rebuild of strata, not an upgrade of v1: documents use `apiVersion: strata.huybrechts.xyz/v2` and the CLI surface is new. Every feature was built from what v1 and real consumer pipelines actually do. See [docs/decisions/README.md](../docs/decisions/README.md) for the ADR index.

### Document model

- Twenty document kinds, each with an exported JSON Schema (`.strata/schemas/`) that editors and AI agents can read: `solution`, `configuration`, `provider`, `providerconfig`, `attributeconfig`, `topologyconfig`, `resource`, `network`, `firewall`, `dns`, `module`, `namespace`, `workspace`, `version`, `integration`, `tenant`, `deployment`, `environment`, `artifact` and `asset`.
- Documents reference each other by `(kind, name)`, never by file path. `strata.yaml` marks the solution root and documents are discovered from there.
- A deployment composes a workspace, an environment and a tenant, supports `extends` chains, and can rebind provider and asset slots per deployment.
- `attributeconfig` enforces a JSON Schema fragment against matching documents, or against a deployment's merged values.
- `${var:}`, `${secret:}` and `${feature:}` tokens resolve against the environment.

### Commands

- `strata validate`: schema checks plus cross-document checks (unresolved variables, missing modules, dangling pins, topology references).
- `strata build run`: renders a deployment's provisioners into Terraform, Compose or Helm output on disk. It executes nothing.
- `strata deploy run`: executes plan, apply, or an upgrade against the build output with fully resolved values; `deploy setup | check | plan | apply` run the phases on their own. `--dry-run` runs a real plan preview, `--smoke-test` checks wiring without contacting anything, and `--follow` streams the tool's output with secrets redacted (also as NDJSON).
- `strata deploy list` and `strata deploy images`: list deployments and the images each one runs.
- `strata version new | set | update`: pins for artifacts, remotes, images, charts and assets; `update` lists the candidates.
- `strata promote status | apply | view`: ring, order and wave rollout across versions.
- `strata policy list | check | findings` and `strata integration list | check`.
- `strata values`, `strata graph`, `strata path`, `strata audit` and `strata sln init | update`.
- Structured JSON output and stable exit codes on every command, so pipelines and agents can drive it.

### Guard rails

- Security gates: `release_gate_policy` and `image_gate_policy` on the workspace, checked by `strata deploy run` before any step, backed by any `release_gate` / `image_findings` integration (Aikido Security first). See [docs/how-to/security-gates.md](../docs/how-to/security-gates.md).
- `cve_policy` judges the build's `sbom.json` and `checkov_policy` judges the rendered sources, both through `strata policy check`. A failed Checkov check without a severity counts at any `severity_gate`.
- `image_tag_policy`: opt-in rules on the tag of every image a deployment runs (no tag, floating tag such as `latest`, tag pattern, required pin, per-ring rules, an allow list with expiry). It is judged offline by `build run`, `deploy run`, `deploy images` and `policy check`.
- Integration readiness: every command first checks each enabled integration (tool on PATH, `spec.version`); a `required: true` integration that is not ready stops the run. `git`, `trivy`, `grype` and `checkov` are declarable integration types.

### Integrations

- Terraform, Compose and Helm provisioners; private Helm and OCI chart registries through a `remote` integration.
- Artifacts (a pinnable container image reference) and assets (templated input files, optionally from git) flow into the rendered output.
- A VS Code extension, published on the Marketplace listing `huybrechts-xyz.xyz-strata`, with views for the document graph, integrations and policies.

### Known limits

- Helm modules do not receive the declared service image in the chart values, so `image_tag_policy` judges the declared image of a Helm module but cannot see an image that only the chart knows.
- Deployment stage `gates` are not available yet.

[Unreleased]: https://github.com/huybrechtsxyz/strata/compare/v2.22.0...HEAD
[2.22.0]: https://github.com/huybrechtsxyz/strata/compare/v2.21.1...v2.22.0
[2.21.1]: https://github.com/huybrechtsxyz/strata/compare/v2.21.0...v2.21.1
[2.21.0]: https://github.com/huybrechtsxyz/strata/compare/v2.20.0...v2.21.0
[2.20.0]: https://github.com/huybrechtsxyz/strata/compare/v2.19.0...v2.20.0
[2.19.0]: https://github.com/huybrechtsxyz/strata/compare/v2.18.1...v2.19.0
[2.18.1]: https://github.com/huybrechtsxyz/strata/compare/v2.18.0...v2.18.1
[2.18.0]: https://github.com/huybrechtsxyz/strata/compare/v2.17.0...v2.18.0
[2.17.0]: https://github.com/huybrechtsxyz/strata/compare/v2.16.0...v2.17.0
[2.16.0]: https://github.com/huybrechtsxyz/strata/compare/v2.15.1...v2.16.0
[2.15.1]: https://github.com/huybrechtsxyz/strata/compare/v2.15.0...v2.15.1
[2.15.0]: https://github.com/huybrechtsxyz/strata/compare/v2.14.0...v2.15.0
[2.14.0]: https://github.com/huybrechtsxyz/strata/compare/v2.13.0...v2.14.0
[2.13.0]: https://github.com/huybrechtsxyz/strata/compare/v2.11.0...v2.13.0
[2.11.0]: https://github.com/huybrechtsxyz/strata/compare/v2.10.1...v2.11.0
[2.10.1]: https://github.com/huybrechtsxyz/strata/compare/v2.10.0...v2.10.1
[2.10.0]: https://github.com/huybrechtsxyz/strata/compare/v2.9.0...v2.10.0
[2.9.0]: https://github.com/huybrechtsxyz/strata/compare/v2.8.0...v2.9.0
[2.8.0]: https://github.com/huybrechtsxyz/strata/compare/v2.7.0...v2.8.0
[2.7.0]: https://github.com/huybrechtsxyz/strata/compare/v2.6.3...v2.7.0
[2.6.3]: https://github.com/huybrechtsxyz/strata/compare/v2.6.2...v2.6.3
[2.6.2]: https://github.com/huybrechtsxyz/strata/compare/v2.6.1...v2.6.2
[2.6.1]: https://github.com/huybrechtsxyz/strata/compare/v2.6.0...v2.6.1
[2.6.0]: https://github.com/huybrechtsxyz/strata/compare/v2.5.0...v2.6.0
[2.5.0]: https://github.com/huybrechtsxyz/strata/compare/v2.4.0...v2.5.0
[2.4.0]: https://github.com/huybrechtsxyz/strata/compare/v2.3.3...v2.4.0
[2.3.3]: https://github.com/huybrechtsxyz/strata/compare/v2.3.2...v2.3.3
[2.3.2]: https://github.com/huybrechtsxyz/strata/compare/v2.3.1...v2.3.2
[2.3.1]: https://github.com/huybrechtsxyz/strata/compare/v2.3.0...v2.3.1
[2.3.0]: https://github.com/huybrechtsxyz/strata/compare/v2.2.0...v2.3.0
[2.2.0]: https://github.com/huybrechtsxyz/strata/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/huybrechtsxyz/strata/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/huybrechtsxyz/strata/releases/tag/v2.0.0
