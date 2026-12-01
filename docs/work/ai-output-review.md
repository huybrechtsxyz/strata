# AI Review of Command Output — Work

- Status: draft
- Last updated: 2026-12-01

## Overview

Strata runs commands whose output people have to read before they act on it: a `terraform plan` before an apply,
a Helm or Compose preview, a deploy that failed halfway, the list of deployments a promotion will move. With 300
customers in four rings, that output is long and nobody reads all of it. Destroys and replaces in a plan, or the
one failing step in a 40-step deploy log, are what matter, and they are easy to miss.

This doc is about letting Claude read that output and write a short review: what changes, what is risky, why
something is replaced, why a deploy failed. The AI only **explains**. It never decides whether a stage passes,
never approves an apply, and the build never fails because the AI call failed. Strata computes every number and
every gate itself.

v1 had this, much broader: an `ai_agent` integration with `--ai` on more than 20 commands, an AI deploy gate and
an MCP server. No consumer turned it on, and v2 ported none of it. Part 1 covers what v1 built and what this design
takes from it.

Part 1 is what exists, part 2 the design, part 3 the decisions needed before building, part 4 the plan.

## Part 1 — What exists

### Output worth reviewing

- **Plans.** `deploy run --dry-run` runs `init` → `validate` → `plan` and stops
  ([deploy-plan-preview.md](../design/deploy-plan-preview.md)). Terraform writes `<step>.tfplan`; Helm and Compose
  print their preview. The offline reader `strata deploy plan` (`terraform show -json <plan>`) is listed there as
  "Not Built Here", and the artifact naming was chosen so it needs no rename.
- **Deploy logs.** `deploy run --follow` streams tool output, tool-prefixed; `--follow ndjson` streams it as events.
  The deploy's `_manifest.json` ([audit-trail.md](../design/audit-trail.md)) records the outcome per step.
- **Promotions.** `promote apply --dry-run --changed-only` lists the deployments a promotion would move
  ([selective-promotion.md](../design/selective-promotion.md)).
- **Findings.** `validate` and `security-gates` produce findings with their source document
  ([scoped-validation.md](../design/scoped-validation.md), [security-gates.md](../design/security-gates.md)).

### Counting is already strata's job

The audit metrics once had a `resource_changes` field and dropped it: only Terraform's plan gives that count, and
Helm, Compose and scripts have none (audit-trail.md, History). So a count of create / update / delete / replace,
taken from the plan JSON's `resource_changes`, is something strata can do without AI, for Terraform steps only.

### Redaction today

- `deploy_run()`'s `_redact()` replaces every resolved `store: secret` value (6 characters or more) in streamed
  lines with `***` (deploy-plan-preview.md, "Secret redaction for streamed output"). It does not catch base64 forms or values split
  across lines.
- `strata/logging/redaction.py` redacts log fields by **key name** (`password`, `token`, `secret`, …).

Neither covers plan JSON: `terraform show -json` writes sensitive values in clear text and only flags them in
`before_sensitive` / `after_sensitive`. The human-readable `terraform show` masks them as `(sensitive value)`.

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
- **Dropped on purpose, with a door left open.** `values list --ai` was "dropped, not deferred … revisit only
  alongside a general such concept" ([values-secrets-command.md](../design/values-secrets-command.md));
  `ai_review` is parked as "needs an `ai_agent` integration" in [policy-engine-architecture.md](policy-engine-architecture.md).
  This doc is that general concept.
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
same idea as Foundry with Entra ID), prompt overrides, the content-hash cache and the audit event with token counts.

### What is missing

No v2 command produces a review of any of the output above, and there is no `strata deploy plan` to read a saved
plan back.

## Part 2 — Design

### Principles

1. **Advisory only.** The review is text for a person. No exit code, gate or policy depends on it. (v1's
   `--strict-ai-review` and `ai_review` policy are not brought back; a gate on destroys can be a normal policy on
   strata's own counts.)
2. **Numbers come from strata.** Counts, resource addresses and the list of destroys and replaces are computed
   from the structured output. The AI writes the narrative around them, so the numbers cannot be wrong.
3. **Redact before anything leaves the agent.** No unredacted plan JSON, log or value is sent. Redaction failing
   is an error that skips the AI call, never a fallback to sending the raw text. Tests prove it on real plans
   (v1 documented redaction and never built it).
4. **Quiet when unavailable.** No credential, no network, or a failed call: one warning, the command carries on
   with its normal exit code.
5. **One call, not an agent.** A fixed system prompt, the reduced input, structured output. No tools, no loop.

### Use cases, in order

| #   | Use case                | Input                                          | Output                                                        |
| --- | ----------------------- | ---------------------------------------------- | ------------------------------------------------------------- |
| U1  | Plan summary            | Terraform plan JSON, Helm/Compose preview      | Risk level, destroys, replaces with the reason, short summary |
| U2  | Deploy failure triage   | The failing step's redacted log tail, manifest | Probable cause, the line that shows it, what to check         |
| U3  | Promotion summary       | `promote apply --dry-run` output               | Which customers and pins move, anything unusual               |
| U4  | Findings explanation    | `validate` / gate findings                     | Plain-language explanation and the likely fix                 |

U1 is the first and the one this doc designs in detail. U2–U4 reuse the same core and only add an input reducer
and a prompt. A use case is added only when a consumer asks for it, not to cover the command list the way v1 did.

### Shape

```text
strata plan summarize <plan.json | step.tfplan> [--format md|json] [--publish summary|pr-comment]
strata deploy explain <deployment> [--execution-id ...]          # U2, later
```

The name (`plan summarize` vs. a `--summarize` flag on `deploy run --dry-run`) is open (part 3). Both share one
core module, `strata/ai/`:

1. **Reduce.** Keep only resource changes whose actions are not `no-op` / `read`. Keep address, type, actions and
   the changed attribute names; drop unchanged attributes.
2. **Count.** Create / update / delete / replace from `resource_changes`, plus the list of addresses that are
   deleted or replaced. This part runs without the SDK and can be published on its own.
3. **Redact.** Replace every value flagged in `before_sensitive` / `after_sensitive`, every resolved secret value
   (the same set `_redact()` uses), and every key that `is_sensitive()` matches. Fallback if this proves fragile:
   send the human-readable plan, which Terraform already masks.
4. **Call.** One Messages API call with a fixed system prompt and a JSON schema for the answer:
   `risk` (`low`/`medium`/`high`), `destroys[]`, `replaces[]` (address + reason), `summary`.
5. **Publish.** Markdown with the counts table first, then the AI section, labelled as AI-written. Targets:
   `##vso[task.uploadsummary]` in Azure Pipelines, a PR comment, or stdout / `--output json`.

The counts table is always produced; the AI section is added when the call succeeds.

Taken from v1: the system prompt can be overridden by a file in the solution (v1's `.strata/prompts/<name>.md`),
responses are cached on prompt version + reduced-input hash + model, and every call writes an audit event with
model, token counts, duration and cache hit.

### Credential and endpoint

The SDK, not the Claude Code CLI: the CLI needs Node, is built for agent work, and needs the same credential.
A claude.ai / Claude Enterprise seat does not cover a pipeline. Three options, preferred first:

| Option                     | In the pipeline                                                        | Notes                                                             |
| -------------------------- | ---------------------------------------------------------------------- | ----------------------------------------------------------------- |
| Claude on Microsoft Foundry | Nothing new: Entra ID through the Azure service connection the job uses | Billed to an Azure subscription; EU region; needs a Foundry deployment |
| Workload Identity Federation | No stored secret: the ADO OIDC token is exchanged for an Anthropic token | Needs a federation rule in the Anthropic org                      |
| API key                    | `ANTHROPIC_API_KEY` in a Key Vault-linked variable group               | Simplest; one more long-lived secret to rotate                    |

Strata detects which one is configured from the environment and skips the call when none is.

The agents need outbound access to the chosen endpoint (`api.anthropic.com` or the Foundry endpoint); self-hosted
agents behind the hub firewall need an allow rule.

### Model and cost

One call per plan (or per failed deploy). The model is configurable; a small model is likely enough for
summaries and a larger one may be worth it for failure triage. Token use is logged with the run (the `*_tokens`
keys are already exempt from redaction in `redaction.py`).

## Part 3 — Decisions before building

- **D1 — Endpoint.** Foundry (Azure-native, no new secret, EU region) or the Anthropic API directly (WIF or key)?
- **D2 — Owner.** Who owns the API org or Foundry deployment and its budget? Like `AZDO_ORG_TOKEN`, probably the
  Platform DevOps tooling team.
- **D3 — Data protection.** Customer infrastructure metadata goes to an external processor. Legal / data
  protection must confirm it is covered before this runs on customer spokes (same kind of question as the Auth0
  consent rule). Until then: internal deployments only.
- **D4 — What may be sent.** Redacted plan JSON, or only the masked human-readable plan? Are resource names and
  tags themselves sensitive for some customers?
- **D5 — Command shape.** A separate `plan summarize`, a `--summarize` flag on `deploy run --dry-run`, or both?
- **D6 — Model.** Default model per use case.
- **D7 — Provider scope.** One provider (Claude, through Foundry or the API) or v1's provider list (OpenAI,
  Ollama for air-gapped use)? One is less to maintain; v1's breadth was never used.
- **D8 — Configuration.** A v1-style `type: ai_agent` integration in the configuration document, or environment
  variables only?

## Part 4 — Plan

| Phase | What                                                                                         | Needs      |
| ----- | -------------------------------------------------------------------------------------------- | ---------- |
| P1    | `strata deploy plan`: read a saved `.tfplan` back as JSON (the reader deploy-plan-preview.md left open) | —          |
| P2    | Reduce + count + publish as a pipeline summary, **no AI**                                     | P1         |
| P3    | Redaction of plan JSON, with tests on real plans holding sensitive values                     | P1         |
| P4    | `ai` extra, `strata/ai/` core, U1 plan summary behind a config switch, off by default         | P2, P3, D1–D4, D7, D8 |
| P5    | U2 deploy failure triage                                                                     | P4         |
| P6    | U3 / U4 if P4–P5 prove useful                                                                | P5         |

P1–P3 are useful without any AI and need none of the decisions; they can start now.

## Remaining Work / Open Questions

- All of part 3.
- Helm and Compose previews have no structured change list: is a text-only review useful there, or is U1
  Terraform-only at first?
- Where the review is kept: pipeline summary only, or also next to the plan artifact and in the audit record?
- How to measure whether reviews help (feedback on PR comments, or none).

## Changelog

- 2026-12-01: Created from the first notes on summarising plans with Claude in the pipeline.
- 2026-12-01: Added v1's AI agent integration (v1 ADR-0025, tag `v1.11.2`): what it built, that no consumer used
  it, what it got wrong, and what this design keeps. Added D7 and D8.
