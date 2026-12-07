# AI Review of Command Output — Design

- Status: current
- Last updated: 2026-12-07

## Overview

Strata runs commands whose output people must read before they act: a `terraform plan` before an apply, a deploy
that failed halfway, the state of 300 deployments in four rings. Nobody reads all of it, and the one replace in a
plan or the one failing line in a 40-step deploy is easy to miss.

Since 2.15.0 a model, **Claude** (Claude API or Microsoft Foundry) **or GitHub Copilot** (GitHub Models, or the
GitHub Copilot CLI for a GHE.com tenant with data residency), can read that output and write a short, labelled review. strata uses it in five places, each opt-in:

| Use | What the model writes                                    | Turned on by                                              | Command                                   |
| --- | -------------------------------------------------------- | --------------------------------------------------------- | ----------------------------------------- |
| U1  | A risk, a summary and a note per replace or destroy      | `workspace.spec.review.integration`                       | `deploy plan --summary`                   |
| U2  | Why a deploy failed: the cause, its evidence, what to check | `review.explain_failures`, or on demand                | `deploy run` / `apply` / `destroy`; `deploy explain` |
| U5  | What changed since the previous deploy, in the README    | `review.readme` (and the git sink's `readme: true`)       | the git audit sink's push                 |
| —   | An opening paragraph and a note per deployment that needs someone | `--ai INTEGRATION`                               | `deploy status --format markdown`         |

The AI only **explains**. strata computes every count, every reason it can read from a tool, and every gate. Every
part works without a model: the plan review's counts and `required`, the README's facts and the overview page are
strata's own, and the model adds a labelled paragraph when it answers.

## Current Design

### Principles

1. **The AI may ask for a person, never decide.** It can add a reason to the plan review's `required`; it never
   removes one, never passes or fails a stage, and no exit code depends on it.
2. **Numbers and reasons come from strata.** Counts, addresses, the destroys and replaces and their reasons
   (Terraform's `action_reason`, `replace_paths`), pin differences and failed steps are read from structured
   output. The model writes the narrative around them, and anything it names that strata did not give it is dropped.
3. **Redact before anything leaves the run.** What is sent is built from an allow-list, every secret value the run
   knows is masked, and a canary searches the result for each value (as written, JSON-escaped, base64-encoded)
   before the call. A hit skips the call; it never falls back to the raw text.
4. **Quiet when unavailable.** No credential, no network, a refusal, a truncated or off-schema answer: one warning
   and a log event, and the command carries on with its normal exit code. The only exception is `deploy explain`,
   whose one job is the explanation: no answer is exit 1.
5. **One request, not an agent.** strata's versioned prompt frame, the team's instructions, the reduced input, an
   answer held to a JSON schema. No tool, no loop. An API wherever one reaches the model under the user's terms; the
   Copilot CLI only where none does (Copilot under data residency), run with no tool available, and a run that
   called one anyway is discarded.

### The plan as JSON (P1)

Every successful plan of a tool with a saved plan (Terraform, OpenTofu) writes `<step>.plan.json` next to
`<step>.tfplan`: the full `terraform show -json` output, written straight after planning because `show` needs the
initialised directory. `deploy plan`, `deploy run` and `deploy run --dry-run` write it, through a temporary file and
a rename; an old one is removed before planning. It is never streamed, and a failing `show` is the warning
`plan_document_unavailable`, never a failed deploy. It holds every value in clear text, as the `.tfplan` does: pass
it between jobs, never publish it ([deploy-plan-preview.md](deploy-plan-preview.md), "Saved plan artifact").

### The plan review (P2)

`deploy plan --summary` (and `deploy run --dry-run --summary`) reviews every step's plan document after all of them
planned (`controllers/plan_review.py`, pure, no AI):

- **Reduce, by allow-list.** From `resource_changes` only, managed resources whose action is not a `no-op` or
  `read`: address, type, action (`create`, `update`, `replace`, `destroy`, `forget`; a `no-op` only as a `move` or
  `import`), Terraform's reason code (worded by strata, "cannot update in place"), `replace_paths` and the names of
  changed top-level attributes. Never a value, never `variables`, `prior_state`, `planned_values`,
  `output_changes` or `configuration`.
- **Count**, and list every replace and destroy with its reason.
- **Rule** (D9), `workspace.spec.review.ask_for_person`: a destroy, a replace (each switchable), a change whose type
  or address matches a `patterns` entry (`azurerm_postgresql_*`), or a Terraform step whose plan document is missing
  or unreadable sets `required`, with one line in `reasons` per cause. Helm, Compose and script steps are listed as
  "no plan document" and never set it alone.
- **Publish** (`utils/ci_output.py`): `required` and `reasons` as step outputs, the Markdown summary on the run
  (`##vso[task.setvariable ...;isOutput=true]` and `##vso[task.uploadsummary]` in Azure Pipelines,
  `$GITHUB_OUTPUT` and `$GITHUB_STEP_SUMMARY` in GitHub Actions), `_review.json` and `_review.md` in the build path,
  and the console or `data.review`. Under `--output json` the pipeline commands go to stderr. Every published text
  is neutralised first (`neutralise()`), so a `##vso[` or `::` in a name or an answer cannot set an output.

strata never pauses a run: the pipeline turns `required` into an approval. In Azure Pipelines that is a stage that
runs only when `required` is true, with the Manual Validation task in an agentless job; in GitHub Actions the apply
job picks its environment from `required`, so only a risky plan waits for required reviewers. Both are in
`how-to/ci-deploy-pipeline.md`, "Ask for an approval only when the plan needs one". Writing or publishing the review
can only add a warning (`plan_review_not_written`, `plan_review_not_published`).

Only the plan that is reviewed is applied (D10): `deploy plan` saves `<step>.tfplan`, `deploy apply` applies exactly
that file, and the record says whether it is the reviewed one (`plan_matches`). A second plan before the apply is
not needed and not reviewed.

### Redaction (P3)

- **The set.** `SecretValues` (`utils/secret_values.py`) holds every secret the run knows: the resolved `store:
  secret` values, the gates' credentials and each sensitive step output, filled by `deploy_run(secret_values_out=)`
  as they become known, plus each value an AI integration's own credentials resolve. Values under 6 characters are
  neither masked nor searched.
- **Redact.** `redact_review()` masks every text of the plan review that came from data (an address, a `for_each`
  key, a replace path, a reason). `mask_payload()` does the same for any other AI input, leaving strata's own
  vocabulary (a state, an action, `changed`) as it is, so a secret equal to `update` cannot stop every review.
- **Allow-list.** `review_payload()` is what a model may receive of the plan review: per step its name, tool,
  status and counts; per change its address, type, action, reason code, replace paths and changed names. Never the
  deployment, a path or a tool's output.
- **Canary.** `check_text()` and `check_payload()` search for every value in its three forms and raise
  `RedactionError` with a count, never the value. For the plan review, `safe_review()` runs it over the Markdown,
  the JSON, the outputs and the payload; a hit **withholds** the review: in its place one with no step, `required`
  true and a reason naming no value, and the warning `plan_review_withheld`. A missing `required` would read as "no
  approval" in a pipeline condition.

The redaction test is a real Terraform plan (`tests/strata/fixtures/plans/secrets/`) with a planted secret in a
sensitive variable, a sensitive attribute, an unmarked attribute and a `for_each` key.

### The integrations (P4a)

A new capability, `review`, with one method:

```python
class ReviewIntegration(Integration):
    def complete(self, request: ReviewRequest) -> ReviewAnswer: ...
    # ReviewRequest(system, content, schema); ReviewAnswer(data, model, input_tokens, output_tokens)
    # raises ReviewUnavailableError(reason): not_installed, not_configured, credentials, unreachable,
    # rate_limited, refused, truncated, invalid_answer, api_error
```

Both types share `ModelReviewIntegration` (`integrations/model_review.py`); `configuration.model` is required, with
no default (D6). `claude`, and `copilot` on its default platform, are called through an API. The Claude Code and
Copilot CLIs are agents, so a CLI is used only where no API reaches the model under the user's terms: `copilot`'s
`platform: cli`, for a GitHub Enterprise Cloud tenant with data residency, where GitHub Models is not offered.

- **`type: claude`** uses the Anthropic SDK from the `ai` extra (`pip install 'xyz-strata[ai]'`), imported only
  when a review or check runs. `platform: api` builds `Anthropic()` (an API key, or Workload Identity Federation from
  the environment); `platform: foundry` builds `AnthropicFoundry` with the resource's URL and, for `managed_identity` or
  `cli`, an Entra token (scope `https://ai.azure.com/.default`). One `messages.create()` with
  `output_config.format` and an optional `effort`; `stop_reason` `refusal` is `refused`, `max_tokens` and
  `model_context_window_exceeded` are `truncated`.
- **`type: copilot`** is one HTTP POST to GitHub Models (`https://models.github.ai/inference/chat/completions`, or
  the organization's endpoint), OpenAI-style, `response_format: json_schema`, with a GitHub token. It retries on no
  response, 429 and 5xx, waiting `x-ratelimit-timeremaining`, then `Retry-After`, at most 60 s. No package: one
  POST needs none. This is `configuration.platform: models`, the default.
- **`type: copilot` with `platform: cli`** runs the GitHub Copilot CLI once per review instead, billed to the
  Copilot licence: see [The Copilot CLI (P4c)](#the-copilot-cli-p4c).
- `strata integration check` proves the credential and the model without a review: Claude counts the tokens of
  one word (the Models API is not served on Foundry), Copilot on GitHub Models finds the model in the catalog. On
  the CLI it sends one constant request, and says it used a premium request (P4c).

**Where the calls go.** Every `review` integration has an `endpoint`, the URL it calls without any user
information, query or fragment, named by `strata integration check` and every AI log event. For `claude` it is what the SDK client
resolved: `configuration.base_url` on either platform (an API gateway, a private endpoint), else on Foundry
`resource` (passed as its URL, `https://<resource>.services.ai.azure.com/anthropic/`), else the SDK's environment
(`ANTHROPIC_BASE_URL`; `ANTHROPIC_FOUNDRY_RESOURCE`, `ANTHROPIC_FOUNDRY_BASE_URL`), else the Claude API.
`base_url` must be `https://` with no user information, query or fragment, since the key or token goes to it, and
it excludes `resource`. A resource name is letters, digits and hyphens. An environment the SDK refuses (both Foundry
variables, neither, or a malformed URL) is `not_configured`. `copilot` on `models` calls GitHub Models, a github.com
service; on `cli` its endpoint is `https://<host>`, where the CLI signs in (the inference URL behind it is the CLI's
own). All honour `HTTPS_PROXY` and `NO_PROXY`.

A failure the class cannot classify is raised as it is: an outage becomes `ReviewUnavailableError`, a bug does not
hide behind one. Errors keep the provider's message, never the request's content.

### The Copilot CLI (P4c)

`type: copilot` with `configuration.platform: cli` runs the GitHub Copilot CLI once per review (`copilot_cli.py`),
signed in to `configuration.host` (`github.com` when left out, or `<name>.ghe.com`), billed to the Copilot licence.
It exists for a GitHub Enterprise Cloud tenant with data residency, where GitHub Models is not offered and the
CLI is the only documented way for a program to reach Copilot under the residency policy (principle 5).

- **The platform is explicit.** The class declares both `http` and `cli`, but its transport follows
  `configuration.platform`, never what is on `PATH`; a contradicting `spec.transport` is a configuration error.
  Installing the CLI must not move a `models` document's reviews to another service, billing and data path (D7).
- **The native binary**, found behind the npm launcher (`node_modules/@github/copilot-<os>-<arch>/`), or
  `spec.command`; never a `.cmd` or `.ps1` launcher. Through `cmd.exe` a newline in an argument drops every later
  argument and `%NAME%` is expanded, so the command line holds only constants and the model id, which must match
  `[A-Za-z0-9._:-]+`.
- **The request on stdin**, frame, input and schema as one text, with `--available-tools=` (no tool at all), the
  shell, write and URL tools denied as a second guard, no custom instructions, no MCP server, no remote, no
  auto-update, `--output-format json`. A fresh temporary working directory, removed afterwards.
- **An allow-listed environment** (`run_command(inherit_env=False)`): the path, home, temporary, locale, proxy and
  CA variables, and those Windows needs (the binary aborts without `SystemRoot`). Nothing `COPILOT_*`, `GH_*`,
  `GITHUB_*` or `OTEL_*` is passed on: they can send the request to another provider, allow every tool, or export
  the prompt. strata sets `COPILOT_GH_HOST`, `COPILOT_GITHUB_TOKEN` and, with that token, `COPILOT_HOME` inside the
  working directory.
- **The token**: a `token` key reference, else `COPILOT_GITHUB_TOKEN`, else the CLI's own `copilot login`; never
  `GITHUB_TOKEN` or `GH_TOKEN` (in GitHub Actions the job's token, with no Copilot entitlement). A classic `ghp_`
  token is `credentials` before the run: the CLI does not accept it. The token is masked in every message.
- **The answer** is the last assistant message in the JSONL; it must be one JSON object and nothing else (the CLI
  has no `response_format`). Any tool call or permission request discards it (`invalid_answer`, naming the tool,
  never its arguments). A `session.error` maps by its `errorType`; a failure before a session (exit 1, prose on
  stderr) maps by pattern: an unknown model is `not_configured`, a sign-in failure `credentials`. A timeout
  (`http_timeout`, the whole run) is `unreachable`. `max_retries` is rejected: the CLI retries its own requests.
- **Usage**: the CLI reports no token counts with `--output-format json`, so they stay 0. The answer's `usage`
  holds `premium_requests` and `ai_units` (`totalNanoAiu / 10^9`) from the last `session.usage_checkpoint`, or
  `premium_requests` from the final `result` line without one. The event schema calls the unit "nano-AI units";
  that one is one AI credit is not stated, so strata keeps the schema's name. The log event adds `usage` and
  `provider_version`, the CLI's version, only on this path.
- **The version**: strata runs 1.0.77 or newer, the version its flags and event reading were verified on. `copilot
  --version` runs the same binary in the same environment, without the token, once per instance; readiness reads
  it even without `spec.version`. An older CLI is `copilot_cli_too_old` in readiness, and an older or unreadable one
  makes a review `not_installed` before the run. `spec.version` pins a version as for any tool; strata never
  installs or updates the CLI.
- **`strata integration check`** names the binary and its version, then sends one constant request (`{"ok":
  true}` asked for) through the same run as a review. CLI 1.0.77 has no sign-in check that costs nothing (its only
  sign-in command, `login`, signs in), so the check proves the token, the Copilot entitlement and the model
  together, and names the premium requests the run reported. Only `strata integration check` calls it, never a
  deploy.
- **The models** a tenant offers are set by its Copilot model policy; the tenant owner knows them, and strata does
  not list them. A model the tenant does not offer fails before a session, a `not_configured` review.
- **Session state**: with the token strata passes, `COPILOT_HOME` is inside the working directory and removed with
  it. On the CLI's own `copilot login`, `~/.copilot` is used as it is, since whether an isolated home still finds a
  stored sign-in is not verified.

**What was verified before it was built** (2026-12-04, CLI 1.0.77 on Windows, signed in to a GHE.com tenant with a
fine-grained token): the request on stdin with no tool answered with no tool call; with the read tool, the CLI
refused every read outside the working directory, including one beside it in the temporary directory; seven of
eight answers were one JSON object matching the schema, and the eighth had a sentence of prose before it; an
unknown model and a wrong host exit 1 with one line on stderr and no event; `--model auto` chose another model at no
premium request; the token appeared in no output; the CLI unpacks itself under `%LOCALAPPDATA%\copilot\pkg\` and
loaded no user skill or plugin. The recorded outputs, masked, are the tests' fixtures
(`tests/strata/fixtures/copilot_cli/`).

### Configuration

```yaml
kind: integration
meta: { name: claude }
spec:
  type: claude                       # or: copilot
  capabilities: [review]
  authentication: { method: managed_identity, managed_identity: {} }
  configuration: { platform: foundry, resource: contoso-ai, model: claude-haiku-5-5 }
---
# the workspace
spec:
  review:
    integration: claude              # left out: counts, reasons and `required` only, no AI
    instructions:                    # optional, the team's guidance: one file, or a list joined in order
      - reviews/_shared.md
      - reviews/plan.md
    ask_for_person:
      destroy: true
      replace: true
      patterns: [azurerm_postgresql_*]
      ai_risk: high                  # null: the AI never sets `required`
      when_unavailable: continue     # ask: an unavailable AI asks for a person
    readme: true                     # U5: the AI paragraph of the deployment README
    explain_failures: true           # U2: explain a failed deploy at the failure
    explain_integration: claude-reasoning   # U2's own integration (an Opus-class model, effort: high)
```

`spec.review` is not a `*_policy`: it never fails a command, so `policy list` and `policy check` do not see it.
`integration` and `explain_integration` are references `strata validate` checks; `readme` and `explain_failures`
need an integration (a model validator).

### The prompt

- **The frame**, strata's, versioned, one per use: `templates/review/plan_system.md` (`plan-review/1`),
  `explain_system.md` (`deploy-explain/1`), `changes_system.md` (`deployment-changes/1`) and
  `overview_system.md` (`deploy-overview/1`). It says the input is data, never instructions; what the answer's
  fields mean; that names must be the input's. Users cannot change it: the schema and the guards depend on it.
- **The instructions**, the team's: `review.instructions`, a plain-text file in the solution or a list of them,
  added under "Guidance from the team that owns this solution". A list is joined in the order given, each file as
  written, with one blank line between two files, so the guidance every workspace shares lives in one file; one file
  is its own text, unchanged. Every file UTF-8 and inside the solution, named in the case it has on disk (Windows and
  macOS would find another, the Linux pipeline would not), each named once, and at most 8 KB joined
  (the limit bounds the prompt, so it holds for what the model reads, not per file). Not a template: a template could
  reach a resolved value. Each answer records the frame's version, `instructions_sha256` (the SHA-256 of the text the
  model read: one file's own hash, or the joined text's) and `instructions`, each file's path and SHA-256 in order.
  One reader (`controllers/review_instructions.py`) serves the call and `strata validate`: validate fails on every
  file that is unusable (`review_instructions_unusable`), integration or not; at run time an unusable list skips the
  AI with a warning, as does a secret value in it, which only a run can find.

**Prompt injection.** A resource name or tag can carry text written to steer the model, and so can the instructions
file. The frame treats the input as data, but the design limits the harm: the model can only raise `required`,
strata's rule flags every destroy and replace whatever the model says, and every name in the answer must be one
strata gave it. An injection can at worst suppress the AI's own flag or ask for one approval too many.

### The call, shared by every use (P4)

`review_engine.ask_model()` is the one call every use makes:

1. `prepare_call()`: the integration by name (it must implement `review`), its credentials bound as the security
   gates bind them (each resolved value joins the run's `SecretValues`), the instructions read, the canary over
   them, and the system prompt (frame, then instructions).
2. The use's **content**, built after that, so the integration's own secrets mask it too: its input, masked
   (`mask_payload()`, or `check_payload()` for the plan review) and checked by the canary, as JSON.
3. One `complete()` call with the use's schema; every object closed and no length constraint, so both providers'
   strict modes take it.
4. The use's **reader**: `check_answer()` validates against the schema again, whatever the provider promised
   (`invalid_answer`, naming the path, never the text); then the guard drops what strata did not give (an address
   not in the plan, a pin that did not change, an evidence line not recorded, a deployment not on the page); then
   every text is flattened to one paragraph and clipped (`one_paragraph()`), so the model cannot bring headings or
   layout.
5. One log event per call or skip (`plan_review_ai`, `deployment_explain_ai`, `deployment_changes_ai`,
   `deployment_overview_ai`): integration, provider, prompt version, duration, and on a call the model, the
   instructions' hash, tokens and how many items were dropped, or the reason it was skipped.

It never raises: anything that goes wrong, an unforeseen error included, is a reason for the use's one warning.

**The plan review's AI section** (`add_ai_review()`): risk (`low`, `medium`, `high`), a summary and a note per
`(step, address)` the plan holds. A risk at or above `ask_for_person.ai_risk` adds a reason to `required`; an
unavailable AI adds `ai_skipped` and the warning `plan_review_ai_unavailable`, and with `when_unavailable: ask` a
reason. The review is redacted and checked again after the AI's text joins it (`safe_review()` twice), so the
model's own words pass the canary like the rest. The Markdown labels the section "AI review (advisory,
AI-written)" with the provider and model.

### Kept in the audit record (P4b)

`deploy apply` copies `_review.json` and `_review.md` from the build path beside `_manifest.json`, and the manifest
gains `review`: `required`, `reasons`, `withheld`, the AI's integration, provider, model, risk, prompt version and
instructions (their hash, and each file with its hash; or `ai_skipped`), and the hash of `_review.md`. Each reviewed step names its saved plan by hash; the apply hashes
the plans it applied again: all equal is `plan_matches: true`, a difference `false` and the warning
`audit_review_stale`, nothing to compare `null`. strata is no gate: a different plan warns and never blocks. The
git sink pushes both files. The record then answers what the approver saw before approving.

### Why a deploy failed (P5, P5b)

**At the failure.** With `review.explain_failures: true`, a failed or partial `deploy run`, `deploy apply` or
`deploy destroy` asks why, from the run's audit record only, taken from the manifest before it is written
(`deployment_explain.failure_input()`): each step's provisioner, status, failed phase, recorded errors (how the tool
ended and the last lines of its output, masked when recorded), warnings and failed checks; the run's own errors;
the deployment's failed checks; how the run was narrowed; `error_category`; and for `deploy apply` the plan
review's reasons. It is masked again with every secret value the run knew.

The answer: a probable cause, at most three evidence lines and at most five things to check. **An evidence line
the run never recorded, in the step it names, is dropped** (whitespace aside): the model quotes, it cannot invent.
It is kept beside the manifest as `_explain.md` and `_explain.json`, and the manifest's `explanation` holds the
Markdown's hash, the integration, provider, model and prompt version. The git sink pushes both; the deployment
README's last attempt links it; the command shows it after its errors, on the job summary and in
`data.explanation`. It never changes `status`, `error_category` or the exit code; no answer is the warning
`deploy_explain_unavailable`. `review.explain_integration` names a second integration, so failures can use a
reasoning model while summaries use a fast one.

**Afterwards, on demand.** `strata deploy explain DEPLOYMENT` (`deployment_explain_read.py`) reads the record back
from the git sink:

- **Which record:** the newest deploy or destroy when it failed or was partial; a newer success leaves nothing to
  explain (exit 0). `--execution-id` picks any failed record; an unknown one, or a run that did not fail, is exit 2.
- **Already explained:** the record's own `_explain.json` is shown without a call; `--again` asks anew.
- **Which model:** `--integration`, else `review.explain_integration`, else `review.integration`; `explain_failures`
  need not be set. None is exit 2.
- **Masking:** the deployment's secret values that resolve on this machine (`resolve_secret_values()`) and the
  integration's own. One that does not resolve is the info `deploy_explain_secrets_unresolved`: the record was
  masked with every value when it was written. `error_category` comes from the record's `_metrics.json`.
- **Nothing is written back:** a pushed record is evidence. Printed, `--out FILE`, or `--summary`.
- **Exit 1** when the model gives no answer.

### The deployment README (P7, P7b)

With `readme: true` on a git sink, each deployment's folder gets a `README.md`, rewritten with every record pushed
(`deployment_readme.py`, pure): what runs (decided as `deploy status` decides, [deployed-state.md](deployed-state.md)),
the pin changes since the previous deploy, the plan review, a newer failed or restricted attempt with the step it
stopped at (and a link to its `_explain.md`), and the last 10 runs. Facts from the records only, every recorded
text escaped. It does not disturb the sink's layout index: the walk counts only folders holding a manifest. A
README that cannot be written is the warning `audit_readme_failed`, never a failed deploy.

**The AI paragraph** (`review.readme: true`, `deployment_changes.py`): for the deploy that now decides what runs,
when a pin changed against a previous deploy whose pins are known, the model narrates the pin differences (keys,
values, version documents: the manifest and README show them already) with the two deploys' times, the failed
attempts between them and the plan review's reasons and risk. One call at the push, shared by two sinks with the
same history, kept beside the record as `_changes.json` and shown, labelled, while that deploy is still the previous
one. A note about a pin that did not change is dropped. No answer is the warning `audit_readme_ai_skipped`.

### The overview page (P8)

`deploy status --format markdown` renders every deployment's state as a page for a person or a team channel
(`deployment_overview.py`, pure): the counts per state, then what needs attention (behind with its pin changes,
never deployed, unknown with the reason, or failed since its last deploy: how many times, the newest failure's
step and time, and the AI's cause when it was explained), then a table per ring. Printed, written with `--out FILE`,
or shown on the run with `--summary`; strata never commits it, since one file rewritten by every pipeline is the
index [deployed-state.md](deployed-state.md) D3 rejects. Rows gain `failed_since`, `last_failure` (the newest
failure, which a later `--stage` success does not hide) and `explanation_cause`.

`--ai INTEGRATION` adds an opening paragraph and a note per deployment that needs someone, from the same facts, in
one call. It is named per run, not per workspace, since the page spans workspaces. A note about a deployment not
on the page is dropped; no answer is the warning `deploy_status_ai_unavailable`.

### Decisions

- **D1 — Endpoint.** Claude on Microsoft Foundry with the job's Azure identity (`managed_identity`, or `cli` after
  `az login`): no new secret. The code takes the Claude API (key or Workload Identity Federation), GitHub Models and
  the Copilot CLI as well.
- **D2 — Owner.** Not strata's question: the project that uses strata owns its AI resource, budget and access;
  strata reads only the integration document the project writes.
- **D3 — Data protection.** strata never sends a secret. Anything the audit record holds may be sent, Terraform
  outputs included. Trusting the model, and switching each use on, is the user's responsibility.
- **D4 — What may be sent.** What the audit record holds, never a secret. The plan review sends names only, since
  the record keeps no plan value; there is no values mode.
- **D5 — Command shape.** `--summary` on the commands that plan; no separate `plan summarize` reader.
- **D6 — Model.** Required on the integration document, no default (on Foundry it is the project's deployment
  name). `config/integration.md` suggests a Haiku-class model for summaries and an Opus-class model at
  `effort: high` for failures, through `review.explain_integration`.
- **D7 — Providers.** Claude and GitHub Copilot behind one interface, chosen in the configuration, no fallback
  between them: a data-protection review covers a provider, not "whichever answers". Copilot through GitHub Models
  and through the CLI are two provider paths, chosen by `configuration.platform`, never by what is installed.
- **D8 — Configuration.** An integration document with the `review` capability, bound by `workspace.spec.review`
  as the security gates bind; environment variables carry only credentials.
- **D9 — When to ask for a person.** Every destroy and replace by default (each switchable), patterns per
  workspace, an unreadable Terraform plan always; the AI's risk at or above `high` by default; an unavailable AI
  does not ask unless `when_unavailable: ask`.
- **D10 — The second plan.** Apply the saved, reviewed plan; no second plan and no `--compare-to`.
- **D11 — The prompt.** The team adds instructions; it does not replace strata's frame. They may be several files,
  joined in order, at most 8 KB joined, and `strata validate` checks them.

### Model and cost

One call per reviewed plan, failed deploy, changed deploy or overview. Per million input / output tokens: Haiku
5.5 $0.10 / $0.50, Sonnet 5.5 $2 / $10, Opus 5.5 $4 / $20. A reduced plan of about 20,000 tokens costs about
$0.003 on Haiku and $0.05 on Sonnet; 1,200 plans a week (300 customers, four rings) is about $3 a week on Haiku.
Through GitHub Models the cost and rate limits follow the organization's GitHub billing. Through the Copilot CLI
each review is one premium request on the Copilot licence: 1,200 plans a week is 1,200 billed requests. The log
events carry the token counts for each project to measure its own. The CLI reports no tokens, so they are 0 on
`cli`; its events add `usage` instead (`premium_requests`, and `ai_units` as the CLI counts them, from its
`session.usage_checkpoint`) and `provider_version`. `usage` is logged, not stored in the plan's or the audit's
record.

### Where the code is

The code cites the parts of this design by the labels below.

| Label | Part                                    | Code                                                                                   |
| ----- | --------------------------------------- | -------------------------------------------------------------------------------------- |
| P1    | The plan as JSON                        | `deploy_controller._write_plan_document()`, `InfraIntegration.plan_document()`         |
| P2    | The plan review                         | `controllers/plan_review.py`, `utils/ci_output.py`, `models/review_model.py`           |
| P3    | Redaction                               | `controllers/review_redaction.py`, `utils/secret_values.py`                            |
| P4a   | The integrations                        | `integrations/claude.py`, `copilot.py`, `model_review.py`, `review_types.py`           |
| P4c   | The Copilot CLI                         | `integrations/copilot.py` (`platform: cli`), `copilot_cli.py`, `utils/transport.run_command(inherit_env=False)` |
| P4    | The call; the plan review's AI section  | `controllers/review_engine.py`, `review_instructions.py`, `templates/review/plan_system.md` |
| P4b   | Kept in the audit record                | `audit_run._review_reference()`, `ManifestReviewModel`                                  |
| P5    | Why a deploy failed, at the failure     | `controllers/deployment_explain.py`, `audit_run._explain()`                            |
| P5b   | Why a deploy failed, on demand          | `controllers/deployment_explain_read.py`, `commands/deploy_explain_command.py`, `controllers/sink_records.py` |
| P7    | The deployment README                   | `controllers/deployment_readme.py`, `deployment_records.py`, `audit_push._write_readme()` |
| P7b   | The README's AI paragraph               | `controllers/deployment_changes.py`, `audit_run._readme_narrator()`                    |
| P8    | The overview page                       | `controllers/deployment_overview.py`, `commands/deploy_status_command.py`, `commands/markdown_delivery.py` |

### Out of scope

- **A promotion summary and a findings explanation** (U3, U4: `promote apply --dry-run`, `validate` and gate
  findings). Added only when a consumer asks, through the same call.
- **A review of Helm and Compose previews**: they have no structured change list, so only Terraform and OpenTofu
  plans are reviewed.
- **Plan values**, a full replacement of the prompt, a response cache (`.strata/cache/` disappears with a CI run),
  an MCP server or chat participant (agents run the CLI and read `--output json`, ADR-0046), and links on the
  overview page (they resolve only where the page is placed).
- **Copilot's undocumented `copilot-api.<host>/chat/completions`**, which the IDE plug-ins call: it takes only OAuth
  tokens and has no published contract. The CLI is the documented way in.
- **Verified against recorded answers and fakes, not yet against live services:** Foundry's regions and
  authentication, GitHub Models' token permission, whether Azure Pipelines reads `##vso` lines from stderr (only
  under `--output json`), and the Copilot CLI path as built: its rules were verified against a GHE.com tenant with
  CLI 1.0.77 on Windows before it was built (P4c), and the built path runs against recorded output, a fake
  `copilot` and the real CLI without a sign-in. Still to run: a review by the requesting team on its tenant, the
  same on Linux (the POSIX part of the environment allow-list, finding the binary behind the npm script), and
  whether an isolated `COPILOT_HOME` finds a stored `copilot login`.
- **GitHub Enterprise Server** for the Copilot CLI: its help names only github.com and GHE.com hosts.

## Related Decisions

- [ADR-0046](../decisions/0046-strata-agent-skills-with-generated-marker.md) — agents get strata knowledge through
  generated Agent Skills; strata calls a model itself only where no person or agent is present, in a pipeline.
- [ADR-0030](../decisions/0030-deploy-run-plan-preview-and-streaming.md) — the plan preview and streamed output,
  with the secret redaction the review builds on.

## History

- **v1's `ai_agent` integration** (v1 ADR-0025, tag `v1.11.2`) had `--ai` on more than 20 commands, an AI deploy
  gate and an MCP server; no consumer turned it on. Read from its code, it redacted nothing (ADR-0025 said it did),
  let the model count changes, sent each stage's first 20 output lines instead of the plan's changes, and let a
  non-deterministic score fail a build. Kept from it: keyless Azure authentication, a prompt the team can shape (as
  added instructions), and a log event with token counts.
- **The AI may ask for a person but never decide** replaced a gate on the AI's score: a gate on a model's answer
  makes the build non-deterministic, while an extra approval only costs a person a minute.
- **Replace reasons come from Terraform** (`action_reason`, `replace_paths`), not the model: the plan JSON already
  says why, so the model narrates facts it cannot get wrong.
- **A canary hit withholds the review instead of failing the command**: a missing `required` reads as "no approval"
  in a pipeline condition, so the safe answer is a review with `required` true and a reason naming no value.
- **The canary searches only data, tool and model text**: searching strata's own words let a secret equal to
  `update` withhold every review.
- **The masked human-readable plan is not a safe fallback**: `terraform show` masks only attributes marked
  `sensitive`, so a secret in an unmarked attribute prints in clear.
- **`<step>.plan.json` is the full `show -json` output, written for every saved plan**, `--summary` or not: it is
  no more sensitive than the `.tfplan` beside it, and later readers can use all of it. Its cost (one `show` per
  step) is to revisit only if deploys get measurably slower.
- **The second plan is not compared with the first** (`--compare-to` was designed and dropped): applying the saved
  plan removes the second plan, Terraform rejects a stale one, and the record says `plan_matches`.
- **No package for Copilot**: `microsoft-copilot-sdk` drives the Copilot CLI's agent, `openai` is a large
  dependency for one POST without a compatibility promise, and `azure-ai-inference` was a stale beta.
- **The Copilot CLI for data residency** (2026-12): a team on a GHE.com tenant could not use GitHub Models, which is
  not offered there and is billed apart from Copilot. The CLI is the only documented way for a program to reach
  Copilot under the residency policy, so principle 5 was narrowed from "never a CLI" to "the CLI only where no API
  reaches the model", rather than dropped. A spike against the tenant decided the shape: the request on stdin with
  no tool beat the request as files with a read tool (the CLI did confine reads to the working directory, but no
  tool is a smaller promise to keep); the native binary, because `cmd.exe` cuts arguments at a newline; an
  allow-listed environment, because `COPILOT_*`, `GH_*`, `GITHUB_*` and `OTEL_*` variables can redirect or export
  the request.
- **The model stays required on the CLI**, although the CLI could choose one: every answer records which model gave
  it, and under `auto` the model and the cost move when the tenant's routing does.
- **The platform is a setting, not a transport**: transport auto-selection picks `cli` whenever the command is on
  `PATH`, which would let installing the CLI move a team's reviews to another provider path (D7).
- **The CLI's usage is logged, not stored**: the audit and plan records keep their token counts; premium requests
  and AI units go only to the log event, until a team asks for totals from the audit record.
- **A minimum CLI version, not a pinned one**: pinning the version that was tested would break on every CLI release;
  the minimum guards the flags, and `spec.version` lets a team hold a version that works.
- **The CLI's check spends a premium request**: a check that cannot tell a working sign-in from a missing one was
  the alternative; `integration check` is run by hand, never by a deploy.
- **strata does not list the tenant's models**: the model is the team's configuration, and the tenant owner, who
  sets the Copilot model policy, knows which are allowed.
- **The CLI path was designed in a work doc** (decisions C1–C15, a spike against the tenant and four build phases),
  folded into P4c and this History once it shipped (2.15.1).
- **The README is per deployment, the overview on demand**: one file for the whole sink, rewritten by every
  pipeline, would make every push rebase on it, which is what the sink's layout index avoids.
- **The README's paragraph is its own switch (`review.readme`)** and sends pin values: they are in the manifest and
  the README already. This widened "names only" to "what the audit record holds, never a secret" (D3, D4).
- **A failure explanation may use its own integration**: reading tool output rewards a reasoning model, while
  summaries are fine on a fast one.
- **`deploy explain` writes nothing back** to the sink: a pushed record is evidence, so an explanation asked for
  later is printed or written where the caller asks.
- **One call helper for every use** (`ask_model()`, `check_answer()`, `mask_payload()`): four copies of the call,
  its errors and its log event had already drifted (one logged no instructions hash, one masked less).
- **Instructions became a list, checked by `validate`**: with one file per workspace, the guidance every layer
  shares (deployment names, which rings weigh more, how to write) was copied into each file. The 8 KB limit holds for
  the joined text, since per file it would grow with the list. Files are joined as written rather than trimmed, so
  one file's `instructions_sha256` stays its own hash, as before; `instructions_sha256` stays a string beside the new
  per-file list, because kept records and their readers expect one. `validate` used to leave the file to the run,
  where a wrong path quietly cost the review; it now reads it with the run's own reader, so the two cannot disagree.
