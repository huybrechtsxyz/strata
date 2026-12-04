# Copilot Review Through the Copilot CLI — Work

- Status: draft
- Last updated: 2026-12-04

## Overview

The `copilot` review integration (2.15.0) calls GitHub Models at `https://models.github.ai`, a host fixed in code.
A team on GitHub Enterprise Cloud with data residency (`<name>.ghe.com`) has asked to use its Copilot licence for
reviews instead, and today it cannot:

- **GitHub Models is not available on GHE.com** ([feature overview for data residency][residency]), and a token
  issued by `<name>.ghe.com` is not accepted at `models.github.ai`.
- **GitHub Models is billed apart from Copilot** ([GitHub Models billing][models-billing]): paid usage is off by
  default and enabled per enterprise, so Copilot seats bring no Models budget.
- **The workaround defeats the purpose**: a separate github.com organization with Models billing is a second account
  and billing, and the plan text leaves the enterprise's residency region.

Copilot itself honours data residency: the "Restrict Copilot to data residency compliant models" policy keeps
inference in the enterprise's region ([Copilot with data residency][copilot-residency]). The only documented way
for a program to reach it is the **GitHub Copilot CLI** (`@github/copilot`), which signs in to a GHE.com host and
bills premium requests to the Copilot licence.

This doc designs a second `copilot` platform, `cli`, that asks the Copilot CLI for one review. It is not built. The
request reports the CLI working headless against a GHE.com tenant from another tool (CLI 1.0.77, 2026-08), and the
details below that come from that run are marked **(observed)**; the rest is to confirm in Phase 0.

The current design is [ai-output-review.md](../design/ai-output-review.md); this changes its P4a ("The
integrations"), principle 5 and D7.

## Current Design / Progress

Decisions C1–C14. None is built.

### C1 — A platform, chosen explicitly

```yaml
kind: integration
meta: { name: copilot-ghe }
spec:
  type: copilot
  capabilities: [review]
  authentication:
    method: token
    token: { token: copilot-token }   # a key reference, handed to the CLI as COPILOT_GITHUB_TOKEN
  configuration:
    platform: cli                     # models (default: today's behaviour) | cli
    host: contoso.ghe.com             # cli only; github.com when left out
    model: claude-sonnet-4.6          # required, as on every review integration (C5)
```

`configuration.platform` (`models` | `cli`, default `models`) chooses, as `claude`'s `api` | `foundry` does. It is
**not** left to `spec.transport`: a class that declares two transports picks `cli` by itself whenever the executable
is on `PATH` (`Integration.transport`, ADR-0021 D1), so a developer who installs the Copilot CLI would silently move
their reviews to another service, billing and data path. D7 rules that out: a data-protection review covers one
provider path, with no fallback. `TRANSPORTS` becomes `{"http", "cli"}` and the platform decides; a `spec.transport`
that contradicts the platform is a configuration error.

Keys per platform, each rejected on the other: `organization` is `models` only; `host` is `cli` only.
`authentication.token.username` stays rejected on both.

### C2 — Principle 5 restated: one request, the CLI only where no API reaches the model

Principle 5 reads "One call, not an agent. No tools, no loop", and P4a "called through an API, never a CLI: the
Claude Code and Copilot CLIs are agents". The CLI is an agent runtime, so this design keeps the principle's intent
and narrows the letter:

- **An API wherever one reaches the model under the user's terms.** `claude` keeps its SDK (the Claude API and
  Foundry both have one), and `copilot` keeps GitHub Models as its default.
- **The CLI only for Copilot under data residency**, where no published API exists. The undocumented
  `copilot-api.<host>/chat/completions` that the IDE plug-ins call is not used: it takes only OAuth tokens and has
  no published contract.
- **One request, no tools but reading it.** The CLI is run as a single prompt with every tool denied except reading
  the request's files in its own working directory (C6, C7). If the CLI can take the prompt on stdin, the read tool
  is denied too and nothing is left (Q1).

The principle becomes: "One request, not an agent: strata's frame, the team's instructions, the reduced input, an
answer held to a JSON schema. No tool but reading that request, no loop."

### C3 — The host

`configuration.host`: a host name only (`contoso.ghe.com`), no scheme, port, path or user information; letters,
digits, hyphens and dots. Left out, `github.com`. It reaches the CLI as `COPILOT_GH_HOST`, which GHE.com needs: the CLI
defaults to `github.com`, where a GHE.com token returns `401 Bad credentials` **(observed)**. GitHub Enterprise Server
is not a Copilot CLI target; strata cannot tell a GHES host from its name, so the docs say so and the CLI's own error
is reported.

`endpoint` (the URL every AI log event and `integration check` name) is `https://<host>`: where the CLI signs in.
The inference URL behind it is the CLI's own and not reported.

### C4 — Credentials

- **A `token` key reference** goes into the child's environment as `COPILOT_GITHUB_TOKEN`, with
  `--secret-env-vars=COPILOT_GITHUB_TOKEN` so the CLI keeps it out of its own output. It must be a fine-grained PAT
  with the **Copilot Requests** permission or an OAuth token (`copilot login`, the `gh` app). **A classic PAT
  (`ghp_`) is rejected by the CLI (observed)**, so strata checks the prefix before the run and reports
  `credentials` with that sentence, instead of the CLI's 401. The resolved value joins the run's `SecretValues` like
  every review credential.
- **Without an `authentication` block**, the CLI's own sign-in (`copilot login --host https://<host>`), for a
  developer machine; `COPILOT_GITHUB_TOKEN` from the environment if set. `GITHUB_TOKEN` and `GH_TOKEN` are **not**
  forwarded: in GitHub Actions they hold the job's token, which has no Copilot entitlement, and the failure would
  read as a Copilot outage.
- A Copilot-only token cannot read or push repositories: the narrowest credential that does the job.

### C5 — The model stays required (D6)

`configuration.model` stays required on `cli` too, although the CLI could route without one. D6 holds for the same
reasons: every answer records which model gave it, and a review that silently changes model when the tenant's routing
changes is not reproducible. The value is checked against `[A-Za-z0-9._:-]+`, since it is an argument (C6). The
answer's `model` is what the CLI reports, else the configured one (Q5). A model the tenant does not offer exits 0 with
one line on stderr and no events **(observed)**, so it is mapped from stderr (C10).

### C6 — The request goes in files; the command line holds no data

Each review runs in a new temporary directory, removed in a `finally`:

| File          | Holds                                                     |
| ------------- | --------------------------------------------------------- |
| `system.md`   | `ReviewRequest.system`: strata's frame and the team's instructions |
| `content.json`| `ReviewRequest.content`: the reduced input, already masked and checked by the canary (P3) |
| `schema.json` | `ReviewRequest.schema`                                    |

The prompt is **one constant line** strata owns, naming the three files by relative name (the directory is the
working directory). Two reasons:

- **Windows cuts arguments at the first newline.** The CLI is `copilot.cmd`, so every argument passes through
  `cmd.exe`; a multi-line prompt arrives as its first line, and nothing reports it **(observed)**.
- **No data on a `cmd.exe` command line.** `cmd.exe` gives meaning to `&`, `|`, `%` and quotes, and Python does not
  escape arguments for it. With a constant prompt and a checked model id (C5), no value from a plan or a document
  ever reaches it.

Nothing secret is written: the content is the same masked text GitHub Models receives, and the CLI's session files
land in the same directory (C8).

### C7 — The command line

```
copilot --prompt "<constant line>" --output-format json
        --model <model>
        --no-ask-user --no-remote --no-remote-export --no-auto-update
        --disallow-temp-dir
        --disable-mcp-server github-mcp-server
        --secret-env-vars=COPILOT_GITHUB_TOKEN
        --deny-tool=shell --deny-tool=url
```

- **Tools.** Deny `shell` and `url`; allow only reading files, restricted to the working directory, if the CLI can
  (Q2). Denials win over allows. Never `--yolo` or `--allow-all`: they also turn on `--allow-all-paths`.
- **`github-mcp-server` is disabled by name**: it connects before the prompt runs **(observed)**.
  `--disable-builtin-mcps` is not used for this.
- Flags change between CLI versions, so the list is tied to the minimum version (C12).

### C8 — The child's environment is an allow-list

`run_command()` (`utils/transport.py`) adds to the parent's environment; it never replaces it. This needs a
variant that passes only what is named, so a developer's or a pipeline's variables (other tokens included) never
reach an agent runtime:

- **Forwarded:** `PATH`, `HOME`/`USERPROFILE`, `TEMP`/`TMP`, the proxy and CA variables (`HTTP_PROXY`,
  `HTTPS_PROXY`, `NO_PROXY`, `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `SSL_CERT_DIR`), and on Windows `SystemRoot`,
  `windir`, `ComSpec`, `PATHEXT`. Without `SystemRoot` and `windir` Node aborts at start-up, unable to seed its
  random number generator **(observed)**. Names match case-insensitively: `os.environ` upper-cases them on Windows.
- **Set by strata:** `COPILOT_GH_HOST` (C3), `COPILOT_GITHUB_TOKEN` (C4), `COPILOT_AUTO_UPDATE=false`, and with a
  `token` reference `COPILOT_HOME` set to the temporary directory, so a developer's `~/.copilot` (their model, trusted
  folders, plugins) does not change the run. Without an `authentication` block `COPILOT_HOME` is left alone if the
  CLI keeps its sign-in there (Q6).

The change to `run_command()` is an explicit `inherit_env=False` with the allow-list, not a second runner: the
`shutil.which()` lookup, the encoding and the cleanup stay in one place.

### C9 — Finding the binary

`spec.command` (an existing field, ADR-0021 D6) names the executable when it is not the one on `PATH`, for example a
pinned install. Otherwise strata looks itself:

- `shutil.which("copilot")` applies `PATHEXT`, which is how `run_command()` finds `copilot.cmd` today.
- **`copilot.ps1` is never used.** VS Code's Copilot Chat extension puts a PowerShell bootstrapper first on `PATH`,
  and on a locked-down host it fails with a PowerShell error unrelated to the review **(observed)**. On Windows the
  lookup takes the first `copilot.exe` or `copilot.cmd` on `PATH`, skipping a directory whose only match is a `.ps1`.
- Not found: `not_installed`, naming `npm install -g @github/copilot`.

### C10 — Reading the answer

- **stdout** is JSONL: `assistant.message` events and a final `result` line. The answer is the last
  `assistant.message`'s `content`, through `parse_answer_object()`. The CLI has no `response_format`, so
  `check_answer()` in the engine is what holds it to the schema: expect more `invalid_answer` than with GitHub
  Models.
- **No answer**, whatever the exit code: stderr is read, since an unknown model exits 0 with one line there
  **(observed)**, and authentication failures, a rejected token type and a missing Copilot entitlement arrive as prose
  even with `--output-format json` **(observed)**. Mapped by pattern, first match wins: sign-in, token, entitlement →
  `credentials`; model → `not_configured`; quota or rate → `rate_limited`; host or network → `unreachable`; else
  `api_error`. The message keeps at most 200 characters of the first stderr line, as `copilot` does for an HTTP body.
- **Timeout** (`http_timeout`, which on `cli` bounds the whole run): the child is killed, `unreachable`.

### C11 — Usage is not tokens

The CLI meters AI credits (`totalNanoAiu`) and premium requests (`session.usage_checkpoint`), not tokens or money.
`ReviewAnswer` gains `usage: Mapping[str, float]` (empty by default), here `{"premium_requests": n, "ai_credits":
n}`, and the log event carries it next to the token counts, which stay 0 rather than estimated. GitHub Models and
Claude leave it empty. "Model and cost" gains a line: on `cli` each review is premium requests on the Copilot
licence.

### C12 — CLI version

strata states a minimum tested version (a constant, the Phase 0 version) and runs with `--no-auto-update` and
`COPILOT_AUTO_UPDATE=false`. Older: `not_installed` naming the minimum. Newer: run, since pinning an exact version
would break on every CLI release. `copilot --version` (first line, trailing full stop removed) is in the log event as
`provider_version` and in `integration check`. Who installs which version is the pipeline's, as for Terraform.

### C13 — `strata integration check`

The version (C12), the host and the credential. A sign-in check that costs no premium request is preferred (Q4); if
the CLI has none, the check sends one constant one-word prompt and says it used one premium request.

### C14 — Retries

`max_retries` is rejected on `cli`: the CLI retries its own requests, and rerunning it burns premium requests on a
quota that may be the reason it failed. `http_timeout` keeps its name and bounds the run.

### What stays the same

- `platform: models` is unchanged and stays the default.
- The engine (`ask_model()`), the redaction and canary, the prompt frames, the schemas and the guards: the CLI
  receives the same masked request and its answer is checked the same way.
- D3, D4 (what may be sent) and principle 1 (the AI never decides).

## Related Decisions

- [ai-output-review.md](../design/ai-output-review.md) — P4a, principle 5, D6 (model required), D7 (no fallback
  between providers); C2 rewords principle 5 and P4a's "never a CLI".
- [ADR-0021](../decisions/0021-integration-layer.md) — transports and `spec.command`; C1 keeps the
  platform out of transport auto-selection.
- [ADR-0046](../decisions/0046-strata-agent-skills-with-generated-marker.md) — strata calls a model itself only where
  no person or agent is present.

## Remaining Work / Open Questions

**Phase 0 — spike against a GHE.com tenant** (needs the requesting team's tenant and a fine-grained PAT). Answer Q1–Q7
with the current CLI, record its version as the minimum (C12), and keep masked JSONL and stderr samples as test
fixtures: an answer, an unknown model, a classic PAT, no entitlement, a quota error. The design is revised with the
answers before anything is built.

**Phase 1 — configuration.** `platform`, `host`, the per-platform key checks, the model and host character checks,
the classic-PAT check (C1, C3–C5, C14); `config/integration.md`.

**Phase 2 — the run.** `run_command(inherit_env=False)` with the allow-list (C8), the binary lookup (C9), the
temporary directory and constant prompt (C6), the command line (C7), JSONL and stderr reading (C10). Tests with the
recorded fixtures and an injected runner, plus one with a fake `copilot.cmd` on `PATH` proving the argument list,
the environment and the one-line prompt on Windows.

**Phase 3 — check, usage, version.** `integration check` (C13), `ReviewAnswer.usage` and the log event (C11),
`provider_version` (C12).

**Phase 4 — docs and graduation.** ai-output-review.md (P4a, principle 5, D7, "Model and cost", "Where the code
is"), the CHANGELOG, the agent skill; this doc's decisions move into ai-output-review.md and this doc is removed.

Open questions, for Phase 0:

1. **Can the CLI read the prompt from stdin**, or a file, without the read tool? Then every tool is denied (C2).
2. **Which flag, if any, limits the CLI to reading files**, and is reading limited to the working directory by
   default? `--disallow-temp-dir` suggests a path policy; with `COPILOT_HOME` empty there are no trusted folders, and
   with `--no-ask-user` it must refuse, not prompt, outside the working directory.
3. **Do `--model` ids on a GHE.com tenant match github.com's**, given the residency policy narrows the catalogue?
   Can `integration check` list what the tenant offers?
4. **Is there a sign-in check that costs no premium request** (C13)?
5. **Does the JSONL name the model that answered** (C5)?
6. **Where does `copilot login` keep its sign-in**: under `COPILOT_HOME`, or in the OS credential store? This
   decides whether `COPILOT_HOME` can be isolated without an `authentication` block (C8).
7. **Is GitHub Enterprise Server really unsupported** by the CLI, and what does it answer there (C3)?

## Changelog

- 2026-12-04: Drafted from a feature request by a team on GitHub Enterprise Cloud with data residency. Decided: an
  explicit `platform: cli` rather than transport auto-selection (C1), principle 5 narrowed rather than dropped (C2),
  the model stays required (C5), the request in files with a constant prompt (C6), an environment allow-list through
  `run_command()` (C8), usage as premium requests and AI credits (C11), a minimum CLI version (C12), no
  `max_retries` (C14). Seven open questions for a spike against a GHE.com tenant.

[residency]: https://docs.github.com/en/enterprise-cloud@latest/admin/data-residency/feature-overview-for-github-enterprise-cloud-with-data-residency
[copilot-residency]: https://docs.github.com/en/enterprise-cloud@latest/admin/data-residency/github-copilot-with-data-residency
[models-billing]: https://docs.github.com/en/billing/concepts/product-billing/github-models
