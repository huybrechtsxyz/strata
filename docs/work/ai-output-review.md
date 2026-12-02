# AI Review of Command Output — Work

- Status: draft
- Last updated: 2026-12-02

## Overview

Strata runs commands whose output people have to read before they act on it: a `terraform plan` before an apply,
a Helm or Compose preview, a deploy that failed halfway, the list of deployments a promotion will move. With 300
customers in four rings, that output is long and nobody reads all of it. Destroys and replaces in a plan, or the
one failing step in a 40-step deploy log, are what matter, and they are easy to miss.

This doc is about letting Claude read that output and write a short review: what changes, what is risky, why
something is replaced, why a deploy failed. The AI only **explains**. It never decides whether a stage passes,
never approves an apply, and the build never fails because the AI call failed. Strata computes every number, every
reason it can read from the tools, and every gate itself.

v1 had this, much broader: an `ai_agent` integration with `--ai` on more than 20 commands, an AI deploy gate and
an MCP server. No consumer turned it on, and v2 ported none of it. Part 1 covers what v1 built and what this design
takes from it.

Part 1 is what exists, part 2 the design, part 3 the decisions needed before building, part 4 the plan.

## Part 1 — What exists

### Output worth reviewing

- **Plans.** `strata deploy plan DEPLOYMENT` runs `init` → `validate` → `plan` and saves `<step>.tfplan` for
  `deploy apply` ([deploy-pipeline-stage-commands.md](../design/deploy-pipeline-stage-commands.md));
  `deploy run --dry-run` does the same work and stops
  ([deploy-plan-preview.md](../design/deploy-plan-preview.md)). Helm and Compose print their preview. Nothing
  writes the plan as JSON yet: v1's offline reader (`terraform show -json <plan>`, v1's `deploy plan`) was not
  ported, and its name now belongs to the stage command.
- **Deploy logs.** `deploy run --follow` streams tool output, tool-prefixed; `--follow ndjson` streams it as events.
- **The deploy's audit record.** `_manifest.json` ([audit-trail.md](../design/audit-trail.md)) records the outcome
  per step, the failed step, and since 2.15 the pins the deploy ran. It is pushed to the git audit sink, and a later
  job reads it back with the same code `deploy status` uses ([deployed-state.md](../design/deployed-state.md)).
- **Promotions.** `promote apply --dry-run --changed-only` lists the deployments a promotion would move
  ([selective-promotion.md](../design/selective-promotion.md)); `deploy status` lists those not yet running their
  pins.
- **Findings.** `validate` and `security-gates` produce findings with their source document
  ([scoped-validation.md](../design/scoped-validation.md), [security-gates.md](../design/security-gates.md)).

### Counting and reasons are already strata's job

The audit metrics once had a `resource_changes` field and dropped it: only Terraform's plan gives that count, and
Helm, Compose and scripts have none (audit-trail.md, History). So a count of create / update / delete / replace,
taken from the plan JSON's `resource_changes`, is something strata can do without AI, for Terraform steps only.

The plan JSON also says **why**: each resource change carries `action_reason` (for example, replaced because the
attribute cannot be updated in place, or because a `replace_triggered_by` fired) and `change.replace_paths` (the
attributes that force the replace). The address, the action and the reason all come from Terraform; none of it
needs a model.

### Redaction today

- `deploy_run()`'s `_redact()` replaces every resolved `store: secret` value (6 characters or more,
  `_MIN_REDACT_LENGTH`) in streamed lines with `***` (deploy-plan-preview.md, "Secret redaction for streamed
  output"). It does not catch base64 forms or values split across lines.
- `strata/logging/redaction.py` redacts log fields by **key name** (`password`, `token`, `secret`, …).

Neither covers plan JSON. `terraform show -json` writes values in clear text: sensitive ones are only flagged in
`before_sensitive` / `after_sensitive`, and the document also holds `variables` (every input value), `prior_state`,
`planned_values`, `output_changes` and `configuration`. The human-readable `terraform show` masks only attributes
marked `sensitive` as `(sensitive value)`: a secret in an unmarked attribute (a connection string in an app
setting) prints in clear there too.

### Optional dependencies

`pyproject.toml` already has optional extras (`otel`, `azure-monitor`). An `ai` extra fits the same pattern: a
plain `pip install strata` does not pull in the SDK.

### v1's AI agent integration

v1 ADR-0025 ("AI agent integration for build and deploy workflows", completed 2026-07-27; read it at tag
`v1.11.2`, `git show v1.11.2:docs/decisions/0025-ai-agent-integration-for-build-and-deploy.md`) built:

- **An integration, `type: ai_agent`**, in the configuration YAML (`src/strata/integrations/ai/`). Providers:
  `anthropic`, `openai` / `azure_openai`, `ollama`, plus `vscode_lm` in the VS Code extension. Authentication by
  `env_var`, `secret_store` (Key Vault, Bitwarden, Vault, Infisical) or `azure_cli` (a token from
  `az account get-access-token`, no stored key). Providers called the REST APIs with `requests`, not the SDKs.
- **`--ai` on more than 20 commands**: `build plan`, `build sbom`, `build run --audit`, `deploy run` (failure
  diagnosis and post-deploy summary), `deploy drift`, `deploy health`, `deploy history`, `service deploy`,
  `validate`, `policy check`, `audit changes`, `cost history`, `log list`, `env doctor`, `guide`, `tools install`,
  `promote status`, `values list`. Each had its own method on `AiAgentIntegration` and its own prompt class in
  `data/prompts/`.
- **Gating**: `--strict-ai-review [THRESHOLD]` failed `build plan` / `deploy run` when the AI's risk score reached
  the threshold, an `ai_review` policy type did the same through the policy engine, and an interactive run asked
  for confirmation at `high`.
- **Prompt overrides**: a `.strata/prompts/<name>.md` replaced the built-in system prompt; `--ai-prompt <name>`
  picked one per run.
- **A response cache** in `.strata/cache/ai/`, keyed on prompt version + input hash + model, 24 h TTL, not used for
  failure diagnosis or health probes.
- **An audit event per call** (`ai_agent.<hook>`) with provider, model, token counts, duration and cache hit.
- **Next to it, not part of it**: an MCP server (`strata mcp serve`, `mcp` extra, 13 tools) and a VS Code chat
  participant with `/review`, `/diagnose` and `/sbom`.

What happened to it in v2:

- **Not used.** No consumer configuration declares an `ai_agent` integration; ADR-0022 (v2) lists `--ai` among the
  `build run` features with no confirmed consumer. The MCP server and chat participant had none either.
- **Dropped on purpose, with a door left open.** `values list --ai` was dropped
  ([values-secrets-command.md](../design/values-secrets-command.md)); `ai_review` is parked as "needs an
  `ai_agent` integration" in [policy-engine-architecture.md](policy-engine-architecture.md). This doc is the
  general concept both wait for.
- **The MCP server and chat participant stay out.** Decided 2026-10-24 in
  [gap_fit_v1_vscode.md](gap_fit_v1_vscode.md): the agents people use (Claude Code, Copilot agent mode) run the CLI
  and read `--output json`; v2 gives them strata knowledge through generated Agent Skills instead (ADR-0046). This
  doc is about the other case: **a pipeline with no person and no agent**, where only strata can make the call.

What v1 got wrong, read from its code:

1. **Nothing was redacted.** ADR-0025 §10 says the prompt builder replaces secret values with `[REDACTED]`; the
   code does not. `diagnose_failure()` sent the raw error output, and nothing in `integrations/ai/` or
   `data/prompts/` redacts.
2. **The AI did the counting.** The plan prompt asked the model for `creates`, `updates`, `replaces`, `deletes`.
   Those numbers can be wrong, and nothing checked them.
3. **It did not see the plan.** `build_user_prompt()` sent each stage's `ok`, `error` and first 20 output
   `messages`, not `resource_changes`; a replace on line 21 was invisible.
4. **The AI could fail a build.** `--strict-ai-review` and `ai_review` turned a non-deterministic score into a gate.
5. **Too wide.** 20+ entry points, each with a method and a prompt to maintain, and no consumer to show which ones
   were worth it.

What this design keeps: the integration-style configuration with keyless Azure authentication (`azure_cli` is the
same idea as Foundry with Entra ID), prompt overrides, and the audit event with token counts. Not the response
cache: in CI, `.strata/cache/` disappears with the run, so it would only ever help a local run.

### What is missing

No v2 command produces a review of any of the output above, and nothing writes a plan as JSON to read back.

## Part 2 — Design

### Principles

1. **Advisory only.** The review is text for a person. No exit code, gate or policy depends on it. (v1's
   `--strict-ai-review` and `ai_review` policy are not brought back; a gate on destroys can be a normal policy on
   strata's own counts.)
2. **Numbers and reasons come from strata.** Counts, resource addresses, the list of destroys and replaces, and the
   reason for each replace (`action_reason`, `replace_paths`) are read from the structured output. The AI writes
   the narrative around them, so none of them can be wrong.
3. **Redact before anything leaves the pipeline.** No unredacted plan, log or value is sent. What is sent is built
   from an **allow-list**, never by deleting from the whole document. Redaction failing is an error that skips the
   AI call, never a fallback to sending the raw text. Tests prove it on real plans (v1 documented redaction and
   never built it).
4. **Quiet when unavailable.** No credential, no network, a failed call, a refusal (`stop_reason: "refusal"`) or a
   truncated answer (`max_tokens`): one warning, the command carries on with its normal exit code.
5. **One call, not an agent.** A fixed system prompt, the reduced input, structured output. No tools, no loop.

### Use cases, in order

| #   | Use case                | Input                                                   | Output                                                        |
| --- | ----------------------- | ------------------------------------------------------- | ------------------------------------------------------------- |
| U1  | Plan summary            | Terraform plan JSON (reduced), Helm/Compose preview     | Risk level, destroys, replaces with strata's reason, summary  |
| U2  | Deploy failure triage   | The manifest's failed step, its redacted log tail       | Probable cause, the line that shows it, what to check         |
| U3  | Promotion summary       | `promote apply --dry-run` output                        | Which customers and pins move, anything unusual               |
| U4  | Findings explanation    | `validate` / gate findings                              | Plain-language explanation and the likely fix                 |

U1 is the first and the one this doc designs in detail. U2–U4 reuse the same core and only add an input reducer
and a prompt. A use case is added only when a consumer asks for it, not to cover the command list the way v1 did.
U2 starts from the deploy's manifest: `failed_step` says which step to read, and a later pipeline job reads the
manifest from the git audit sink as `deploy status` does.

### Shape

```text
strata deploy plan DEPLOYMENT --summary            # U1: plan, then summarize (one option, see D5)
strata plan summarize <step.plan.json>             # U1: summarize a plan written earlier (the other option)
strata deploy explain DEPLOYMENT [--execution-id]  # U2, later
```

The shape is open (D5). Either way, one core module, `strata/ai/`:

1. **Write the plan as JSON.** `deploy plan` (and `deploy run --dry-run`) write `<step>.plan.json` next to
   `<step>.tfplan`, straight after planning: `terraform show -json` needs the initialised directory and its
   providers, which exist then and are gone in a later job.
2. **Reduce, by allow-list.** From `resource_changes` only, keep each change whose actions are not `no-op` /
   `read`: `address`, `type`, `actions`, `action_reason`, `change.replace_paths`, and the names of the changed
   attributes. Nothing else of the document is read: not `variables`, `prior_state`, `planned_values`,
   `output_changes` or `configuration`. Whether changed **values** are sent too is D4; by default they are not.
3. **Count.** Create / update / delete / replace from the reduced changes, plus the list of addresses deleted or
   replaced, each replace with its `action_reason` and `replace_paths`. This part runs without the SDK and is
   published on its own (P2).
4. **Redact.** Always, even when only names are sent: every resolved secret value (the set `_redact()` uses), every
   value flagged in `before_sensitive` / `after_sensitive`, and every key that `is_sensitive()` matches. The masked
   human-readable plan is **not** a safe fallback: it masks only attributes marked `sensitive`, so it goes through
   the same secret-value redaction.
5. **Call.** One Messages API call with a fixed system prompt and the answer constrained by a JSON schema
   (structured outputs: `output_config.format`, or the SDK's `client.messages.parse()`; the older `output_format`
   is deprecated): `risk` (`low`/`medium`/`high`), `summary`, and a sentence per destroy or replace. The addresses
   and reasons in the answer are strata's, not the model's.
6. **Publish.** Markdown with the counts table first, then the AI section, labelled as AI-written. Targets: the
   pipeline's job summary (`##vso[task.uploadsummary]` in Azure Pipelines, `$GITHUB_STEP_SUMMARY` in GitHub
   Actions; `ci_run.py` already tells them apart), a PR comment, or stdout / `--output json`.

The counts table is always produced; the AI section is added when the call succeeds.

Taken from v1: the system prompt can be overridden by a file in the solution (v1's `.strata/prompts/<name>.md`),
and every call writes an audit event with model, token counts, duration and whether it was skipped and why.

**The redaction test.** A real plan whose resources hold a known `store: secret` value, in a `sensitive` attribute
and in an unmarked one, and in `variables`: assert the value appears nowhere in the request strata would send.

### Credential and endpoint

The SDK, not the Claude Code CLI: the CLI needs Node, is built for agent work, and needs the same credential.
A claude.ai / Claude Enterprise seat does not cover a pipeline. Three options, preferred first:

| Option                       | In the pipeline                                                          | Notes                                                                                   |
| ---------------------------- | ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------- |
| Claude on Microsoft Foundry  | Nothing new: Entra ID through the Azure service connection the job uses  | Python client `AnthropicFoundry`; billed through the Microsoft Marketplace at the standard API prices; needs a Foundry deployment. Regions to check (D1). |
| Workload Identity Federation | No stored secret: the pipeline's OIDC token is exchanged for an Anthropic token | Generally available. The SDK uses it on its own when `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID` and `ANTHROPIC_IDENTITY_TOKEN_FILE` (or `ANTHROPIC_IDENTITY_TOKEN`) are set; needs a federation rule in the Anthropic organization |
| API key                      | `ANTHROPIC_API_KEY` from a secret store the pipeline already reads       | Simplest; one more long-lived secret to rotate                                          |

Strata picks the client from the environment and skips the call when nothing is configured. The order matters:
the SDK lets `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`) win over the federation variables, and Foundry needs
its own client class, so strata states which one it used in the audit event.

Self-hosted agents need outbound access to the chosen endpoint (`api.anthropic.com` or the Foundry endpoint).

### Model and cost

One call per plan (or per failed deploy). The model is configurable. Prices per million input / output tokens:
Claude Haiku 5.5 $0.10 / $0.50, Claude Sonnet 5.5 $2 / $10, Claude Opus 5.5 $4 / $20. A reduced plan of about
20,000 tokens with a short answer costs roughly $0.003 on Haiku and $0.05 on Sonnet. At 300 customers in four rings
planned weekly, about 1,200 plans, that is about $3 a week on Haiku and $60 on Sonnet. A small model is likely
enough for summaries; triage (U2) may be worth a larger one. Measure on real plans before choosing (D6).

Token use is logged with the run (the `*_tokens` keys are already exempt from redaction in `redaction.py`).

## Part 3 — Decisions before building

- **D1 — Endpoint.** Foundry (Azure-native, no new secret) or the Anthropic API directly (WIF or key)? For Foundry,
  check which regions offer the models wanted.
- **D2 — Owner.** Who owns the API organization or Foundry deployment, its budget and its credential?
- **D3 — Data protection.** Infrastructure metadata goes to an external processor. A consumer's data-protection
  review must confirm it is covered before this runs on customer environments; until then, internal deployments
  only. Part of it: the retention terms (whether zero data retention is required, which models and features allow
  it, and Foundry's own data terms).
- **D4 — What may be sent.** Attribute names only (the default), or changed values too, after redaction? Are
  resource names and tags themselves sensitive for some consumers?
- **D5 — Command shape.** `deploy plan --summary` (and on `deploy run --dry-run`), a separate `plan summarize`
  that reads a written plan, or both? A new top-level `plan` group sits awkwardly next to `build plan` and
  `deploy plan`.
- **D6 — Model.** Default model per use case, from a measurement on real plans.
- **D7 — Provider scope.** One provider (Claude, through Foundry or the API) or v1's provider list (OpenAI,
  Ollama for air-gapped use)? One is less to maintain; v1's breadth was never used.
- **D8 — Configuration.** A v1-style `type: ai_agent` integration in the configuration document, or environment
  variables only?

## Part 4 — Plan

| Phase | What                                                                                                        | Needs                 |
| ----- | ----------------------------------------------------------------------------------------------------------- | --------------------- |
| P1    | `deploy plan` and `deploy run --dry-run` write `<step>.plan.json` next to `<step>.tfplan`                     | —                     |
| P2    | Reduce + count + reasons (`action_reason`, `replace_paths`), published as a job summary, **no AI**           | P1                    |
| P3    | Redaction of the reduced plan, with the redaction test on real plans                                         | P1                    |
| P4    | `ai` extra, `strata/ai/` core, U1 plan summary behind a config switch, off by default                        | P2, P3, D1–D5, D7, D8 |
| P5    | U2 deploy failure triage, from the manifest's failed step                                                     | P4                    |
| P6    | U3 / U4 if P4–P5 prove useful                                                                                 | P5                    |

P1–P3 are useful without any AI and need none of the decisions; they can start now.

## Remaining Work / Open Questions

- All of part 3.
- Helm and Compose previews have no structured change list: is a text-only review useful there, or is U1
  Terraform-only at first?
- Where the review is kept: job summary only, or also next to the plan artifact and in the audit record?
- How to measure whether reviews help (feedback on PR comments, or none).

## Changelog

- 2026-12-01: Created from the first notes on summarising plans with Claude in the pipeline.
- 2026-12-01: Added v1's AI agent integration (v1 ADR-0025, tag `v1.11.2`): what it built, that no consumer used
  it, what it got wrong, and what this design keeps. Added D7 and D8.
- 2026-12-02: **Review.** Removed one consumer's internal details (D2, D3, network access). `strata deploy plan`
  exists (the pipeline stage command), so P1 writes the plan as JSON at plan time instead of adding a reader.
  Replace reasons come from the plan (`action_reason`, `replace_paths`), not the model. The reduction is an
  allow-list, names only by default, with secret-value redaction always and a test proving it; the masked
  human-readable plan is not a safe fallback. Dropped the response cache (useless in CI). U2 starts from the
  manifest's failed step (2.15). Job summaries for GitHub Actions too. Refusals and truncated answers count as
  unavailable. Facts checked for the endpoint table (the Foundry client, WIF's variables and precedence),
  structured outputs, prices and a cost estimate, and the retention question in D3.
