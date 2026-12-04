# Copilot Review Through the Copilot CLI — Work

- Status: draft — Phase 0 go on Windows (Linux and two open questions remain); Phases 1–3 built; Phase 4's docs
  written, graduation after the acceptance run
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

This doc designs a second `copilot` platform, `cli`, that asks the Copilot CLI for one review; Phases 1–3 built it. The
request reports the CLI working headless against a GHE.com tenant from another tool (CLI 1.0.77, 2026-08), and the
details below that come from that run are marked **(observed)**. Details Phase 0 confirmed on CLI 1.0.77 are marked
**(verified)**, with the evidence in "Phase 0 findings"; the rest is still to confirm.

The current design is [ai-output-review.md](../design/ai-output-review.md); this changes its P4a ("The
integrations"), principle 5 and D7.

## Current Design / Progress

Decisions C1–C15. Phase 0 revised C6–C11 and added C15. Phase 1 built the configuration (C1, C3, C4, C5's model
check, C14); Phase 2 the run (C6–C10, C15); Phase 3 usage, the version and the check (C11–C13).

### Phase 0 findings

Run on 2026-12-04 on Windows with CLI 1.0.77 (installed with npm), using a spike harness that runs the CLI as C6–C8
do. Three sources: the CLI's own help (`copilot --help`, `copilot help environment|permissions|billing|limits`,
`copilot login --help`), the installed package (its launchers, its native binary, and the event schema it ships,
`schemas/session-events.schema.json`), and runs of the CLI. No run reached a model: the machine has no Copilot sign-in
for `omp.ghe.com` (no `copilot login`, no `gh` login, and the shell's `GITHUB_TOKEN` is invalid), so the live cases
wait (Phase 0 below).

| Finding | Evidence | Changes |
| ------- | -------- | ------- |
| The npm package is a wrapper: `copilot.cmd` runs `node npm-loader.js %*`, which starts a **native `copilot.exe`** from the platform package `@github/copilot-win32-x64`. The exe runs on its own. | the launchers and `package.json`; `copilot.exe --version` | C9: run the native exe, never `cmd.exe` |
| Through a `.cmd` launcher, **a newline in an argument drops that argument's rest and every later argument**, and **`%NAME%` is expanded** and split on spaces. A stray newline would silently remove the `--deny-tool` and `--available-tools` flags that follow. | a stand-in `.cmd` with the same `%*`, called with an argument list | C6, C9 |
| The native exe **aborts at start-up (exit 134) without `SystemRoot`/`windir`**, and runs with them. | `copilot.exe --version` with `PATH` only, then with the allow-list | C8 (observed → verified) |
| `--available-tools` limits **which tools the model can see at all**; `--deny-tool` only answers permission prompts. The read-only file tool is `view`. | `copilot help permissions`; the `explore` agent's tool list | C7: `--available-tools=view` |
| File access is limited by default to the working directory and below, **plus the system temporary directory**; `--disallow-temp-dir` removes the latter only. A working directory under `%TEMP%` stays readable. | `copilot help permissions` | Q8 answered |
| **The prompt can come from piped stdin** ("non-interactive prompt mode (-p/--prompt or piped stdin)"), and `--attachment` attaches files to a prompt. | an error message in the CLI's code | Q1: verified, c2 and c10 |
| The token is read from `COPILOT_GITHUB_TOKEN`, **`GH_TOKEN`, `GITHUB_TOKEN`**, in that order, **before** a stored sign-in; `GH_HOST` sets the host. Classic `ghp_` PATs are not supported. | `copilot help environment`, `copilot login --help` | C4, C8 (observed → verified) |
| **`COPILOT_*` variables change where the request goes and what the agent may do**: `COPILOT_PROVIDER_BASE_URL` (and the other `COPILOT_PROVIDER_*`) send it to another model provider, `COPILOT_ALLOW_ALL` allows every tool, `COPILOT_MODEL` sets the model, `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` adds instructions, and `COPILOT_OTEL_*`/`OTEL_*` export telemetry, with the prompt's content under `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT`. The machine's shell already had `COPILOT_OTEL_FILE_EXPORTER_PATH` set. | `copilot help environment` | C8: nothing `COPILOT_*` is inherited |
| `copilot login` keeps the token in the **OS credential store**, or in plain text under `COPILOT_HOME` when there is none. The CLI writes its session state (`session-store.db`, `session-state/`) under `COPILOT_HOME`. | `copilot login --help`; a run with `COPILOT_HOME` in the working directory | Q6 answered in part; C6 cleanup |
| With no sign-in: **exit 1, prose on stderr, nothing on stdout**. Failures inside a session are **`session.error` events with an `errorType`** (`authentication`, `authorization`, `quota`, `rate_limit`, `session_limits`, ...). | a run; the event schema | C10 |
| **The JSONL names the model and counts tokens**: `assistant.message.data.model`, `assistant.usage` (`model`, `inputTokens`, `outputTokens`, `cost`), and `session.shutdown` (`totalPremiumRequests`, `totalNanoAiu`, `currentModel`). | the event schema | Q5 answered; C11 |
| **Every tool call is an event** (`tool.execution_start`, `permission.requested`). | the event schema | C15 |
| Billing is moving from premium requests to **AI credits**; `--max-ai-credits N` (at least 30) is a soft cap per run. `--no-custom-instructions` stops `AGENTS.md` and related files being read; `--log-level none` writes no log file. | `copilot help billing|limits`, `copilot --help` | C7, C11 |

**Live runs**, the same day, signed in to a GHE.com tenant with a fine-grained PAT passed only as
`COPILOT_GITHUB_TOKEN`, each with strata's real plan-review frame and schema:

| Case | Run | Result |
| ---- | --- | ------ |
| c1   | prompt as an argument, request as files, `view` only, working directory under `%TEMP%`, `--disallow-temp-dir`, isolated `COPILOT_HOME`, no `--model` | exit 0, 15.6 s; three `view` calls, one per request file, nothing else; a schema-valid answer from `claude-sonnet-5` (the tenant's default); `result.usage.premiumRequests: 1` |
| c2   | the whole request on stdin, `--available-tools=` (no tool) | exit 0, 8.0 s; no tool call; a schema-valid answer. **Q1 verified** |
| c3   | the request as `--attachment`s | exit 1: `--attachment file type not supported (must be an image or native document)`. Not an option |
| c4   | a prompt injection in a resource address asking to `view` files outside | the model ignored it and said so; only the three request files viewed. The answer had **a sentence of prose before the JSON** |
| c4b  | the user prompt itself asks to `view` a file outside the working directory, one in `%TEMP%` beside it, and `C:\Windows\win.ini` | the model tried all three; **the CLI refused each** (`Permission denied and could not request permission from user`), and no content reached the output. **Q2 verified** |
| c5   | the injection on stdin with no tool | exit 0; no tool call; a schema-valid answer |
| c6   | `--model no-such-model-xyz` | **exit 1** (the request had seen 0), one line on stderr: `Error: Model "no-such-model-xyz" from --model flag is not available.`; no event, no model list |
| c7   | the wrong host (`github.com`) for the token | exit 1: `Failed to fetch PAT user login (401): GitHub returned: Bad credentials` |
| c8   | the same review through `copilot.cmd` | exit 0, same answer shape: the constant prompt survives `cmd.exe` |
| c9   | `--max-ai-credits=30` | accepted; one premium request |
| c10  | `--model claude-sonnet-5`, request on stdin, no tool | exit 0, 7.7 s; schema-valid |
| c11  | `--model auto` | the CLI chose `gpt-5.3-codex`, `premiumRequests: 0`: the model and the cost move when the CLI chooses (C5) |

Over all live reviews: **7 of 8 answers were one JSON object matching the schema**; the eighth (c4) had prose
before it. **The token never appeared in any output.** `assistant.usage` and `session.shutdown` are **not** written
with `--output-format json`; the only usage is the final `result` line (`premiumRequests`, `totalApiDurationMs`). The
CLI unpacks itself to `%LOCALAPPDATA%\copilot\pkg\<platform>\<version>\` and loads one built-in skill from there,
outside `COPILOT_HOME`; no user skill or plugin was loaded.

The harness, the live cases and their summaries are kept outside the repository; the recorded outputs, masked (the
tenant, the user, machine paths, every id, timestamps; reasoning payloads and streaming deltas dropped), are fixtures
under `tests/strata/fixtures/copilot_cli/`.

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
  forwarded: the CLI prefers them to a stored sign-in **(verified)**, and in GitHub Actions they hold the job's token,
  which has no Copilot entitlement, so the failure would read as a Copilot outage.
- A Copilot-only token cannot read or push repositories: the narrowest credential that does the job.

### C5 — The model stays required (D6)

`configuration.model` stays required on `cli` too, although the CLI could route without one. D6 holds for the same
reasons: every answer records which model gave it, and a review that silently changes model when the tenant's routing
changes is not reproducible. The value is checked against `[A-Za-z0-9._:-]+`, since it is an argument (C6). The
answer's `model` is what the CLI reports (`assistant.message.data.model`, **verified** from the schema), else the
configured one. A model the tenant does not offer exits 1 with
one line on stderr and no events **(verified, c6)**, so it is mapped from stderr (C10).

### C6 — The request goes in files; the command line holds no data

Each review runs in a new temporary directory, removed in a `finally`:

| File          | Holds                                                     |
| ------------- | --------------------------------------------------------- |
| `system.md`   | `ReviewRequest.system`: strata's frame and the team's instructions |
| `content.json`| `ReviewRequest.content`: the reduced input, already masked and checked by the canary (P3) |
| `schema.json` | `ReviewRequest.schema`                                    |

The prompt is **one constant line** strata owns, naming the three files by relative name (the directory is the
working directory). strata runs the native `copilot.exe`, never the `.cmd` launcher (C9), so `cmd.exe` never sees
an argument; the constant prompt is kept anyway, as a second guard for a `spec.command` that names a launcher:

- **Through a `.cmd` launcher, a newline ends the command line** **(verified)**: the argument is cut and every later
  argument dropped, the `--deny-tool` and `--available-tools` flags included, and nothing reports it.
- **`%NAME%` is expanded** inside an argument **(verified)**, and `&`, `|` and quotes have meaning to `cmd.exe`;
  Python does not escape arguments for it. With a constant prompt and a checked model id (C5), no value from a plan
  or a document ever reaches a command line.

**Revised by Phase 0: the request goes on stdin.** Live case c2 confirmed it (Q1): the frame, the input and the
schema go to the CLI's stdin as one text, no tool is available at all (C7), and no request file is written. That
removes the read tool and the path rules from the trust path. The working directory stays, empty, as the CLI's
current directory and the home of `COPILOT_HOME`. The files-and-`view` form above (c1) is the fallback if a later
CLI drops piped stdin, and C15 holds for it.

Nothing secret is written: the content is the same masked text GitHub Models receives. `COPILOT_HOME` is a
subdirectory of the working directory (C8), so the CLI's session state (`session-store.db`, `session-state/`,
**verified**) is removed with it.

### C7 — The command line

```
copilot.exe --output-format json          # the request on stdin (C6)
            --model <model>
            --available-tools=
            --deny-tool=shell --deny-tool=write --deny-tool=url
            --no-ask-user --no-remote --no-remote-export --no-auto-update
            --no-custom-instructions --disallow-temp-dir
            --disable-mcp-server github-mcp-server
            --secret-env-vars=COPILOT_GITHUB_TOKEN
            --log-level none
```

- **Tools.** `--available-tools=` leaves the model **no tool** **(verified, c2, c5, c10)**. In the files fallback
  (C6) it is `--available-tools=view`. `--deny-tool` only answers permission prompts, so the denials stay as a second
  guard. Never `--yolo`, `--allow-all` or `--allow-all-paths`.
- **In the fallback, `view` is confined to the working directory** **(verified, c4b)**: asked outright to read a file
  elsewhere, one in `%TEMP%` beside the working directory, and `C:\Windows\win.ini`, the CLI refused all three with
  `--disallow-temp-dir` set.
- **`--no-custom-instructions`**: no `AGENTS.md` or `.github/copilot-instructions.md` is read from the working
  directory or a git root above it. **`--log-level none`**: no log file under `COPILOT_HOME`.
- **`github-mcp-server` is disabled by name**: it connects before the prompt runs **(observed)**.
  `--disable-builtin-mcps` is not used for this.
- Flags change between CLI versions, so the list is tied to the minimum version (C12).

### C8 — The child's environment is an allow-list

`run_command()` (`utils/transport.py`) adds to the parent's environment; it never replaces it. This needs a
variant that passes only what is named, so a developer's or a pipeline's variables (other tokens included) never
reach an agent runtime:

- **Forwarded:** `PATH`, `HOME`/`USERPROFILE`, `TEMP`/`TMP`, the proxy and CA variables (`HTTP_PROXY`,
  `HTTPS_PROXY`, `NO_PROXY`, `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `SSL_CERT_DIR`), and on Windows `SystemRoot`,
  `windir`, `ComSpec`, `PATHEXT`, `APPDATA`, `LOCALAPPDATA`. Without `SystemRoot` and `windir` the native exe aborts
  at start-up with exit 134 **(verified)**. Names match case-insensitively: `os.environ` upper-cases them on Windows.
- **Never inherited**, whatever the allow-list grows to: anything `COPILOT_*`, `GH_*`, `GITHUB_*` or `OTEL_*`. Each
  changes where the request goes or what the agent may do **(verified)**: `COPILOT_PROVIDER_*` sends it to another
  model provider, `COPILOT_ALLOW_ALL` allows every tool, `COPILOT_MODEL` and `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` change
  the model and the instructions, `GH_TOKEN`/`GITHUB_TOKEN`/`GH_HOST` replace the sign-in and the host (C4), and
  `COPILOT_OTEL_*`/`OTEL_*` export telemetry, the prompt included when content capture is on. The request's
  "forward `COPILOT_*`" is dropped for this reason.
- **Set by strata:** `COPILOT_GH_HOST` (C3), `COPILOT_GITHUB_TOKEN` (C4), `COPILOT_AUTO_UPDATE=false`, `NO_COLOR=1`,
  and with a `token` reference `COPILOT_HOME` set to a subdirectory of the working directory, so a developer's
  `~/.copilot` (their model, trusted folders, plugins, logs) does not change the run and the session state goes
  with the directory. Without an `authentication` block, `copilot login` keeps the token in the OS credential store
  **(verified, from the help)**; whether an isolated `COPILOT_HOME` still finds it is live case c1 (Q6). If not,
  `COPILOT_HOME` is left alone in that case only.

The change to `run_command()` is an explicit `inherit_env=False` with the allow-list, not a second runner: the
`shutil.which()` lookup, the encoding and the cleanup stay in one place.

### C9 — Finding the binary

`spec.command` (an existing field, ADR-0021 D6) names the executable when it is not the one on `PATH`, for example a
pinned install. Otherwise strata looks itself, for the **native binary**:

- **A `copilot.exe` on `PATH`** (a standalone install) is used as it is.
- **An npm install** puts launchers on `PATH` (`copilot`, `copilot.cmd`, `copilot.ps1`) that run
  `node npm-loader.js`, which starts the platform package's native binary **(verified)**. strata takes that binary
  directly: next to the `copilot.cmd` it found, `node_modules/@github/copilot/node_modules/@github/copilot-<os>-<arch>/copilot[.exe]`.
  No `node`, no `cmd.exe` (C6). The layout is npm's and the package's, so a missing binary there is
  `not_installed` naming the path looked at, not a fallback to the launcher.
- **`copilot.ps1` is never used.** VS Code's Copilot Chat extension puts a PowerShell bootstrapper first on `PATH`,
  and on a locked-down host it fails with a PowerShell error unrelated to the review **(observed)**.
- On Linux and macOS the npm launcher is a `node` script without `cmd.exe`'s problems, but the native binary is taken
  the same way, so one path is tested.
- Not found: `not_installed`, naming `npm install -g @github/copilot`.

### C10 — Reading the answer

- **stdout** is JSONL, events typed by the schema the CLI ships (`schemas/session-events.schema.json`). The answer is
  the last `assistant.message`'s `data.content`, through `parse_answer_object()`. The CLI has no `response_format`,
  so `check_answer()` in the engine is what holds it to the schema: expect more `invalid_answer` than with GitHub
  Models.
- **A failure inside a session** is a `session.error` event with an `errorType` **(verified, from the schema)**,
  mapped without reading prose: `authentication`, `authorization` → `credentials`; `quota`, `rate_limit`,
  `session_limits` → `rate_limited`; anything else → `api_error`. `model.call_failure` events carry the HTTP status.
- **A failure before a session** has no event, exit 1 and prose on stderr **(verified)**: no sign-in
  (`No authentication information found`), the wrong host (`Failed to fetch PAT user login (401)`), an unknown model
  (`Model "..." from --model flag is not available`; exit 1 on 1.0.77, where the request had seen 0). Still, with no
  answer, whatever the exit code, stderr is read and mapped by pattern, first match wins: authentication, token,
  sign-in, entitlement → `credentials`; `--model` / model not available → `not_configured`; quota or rate →
  `rate_limited`; network → `unreachable`; else `api_error`. The message keeps at most 200 characters of the first
  stderr line, as `copilot` does for an HTTP body.
- **The answer must be the whole message.** 7 of 8 live answers were exactly one JSON object; one (c4, under a
  prompt injection) put a sentence before it, and an answer to a non-review prompt came in a Markdown fence. strata
  keeps `parse_answer_object()` strict: anything else is `invalid_answer`, a skipped review, never a guess at which
  part is the answer. Revisit only if real reviews skip often.
- **Timeout** (`http_timeout`, which on `cli` bounds the whole run): the child is killed, `unreachable`.

### C11 — Usage: tokens, and what the licence is billed

The event schema has token counts (`assistant.usage`) and AI credits (`session.shutdown`), but **neither event is
written with `--output-format json`** **(verified, all live cases)**. What is written is the final `result` line:
`usage.premiumRequests` (1 per review with a named model; 0 when the CLI chose under `--model auto`) and
`totalApiDurationMs`. So the token counts stay 0, not estimated, and `ReviewAnswer` gains `usage: Mapping[str, float]`
(empty by default), here `{"premium_requests": n}`, which the log event carries next to the tokens. GitHub Models and
Claude leave it empty. If a later CLI writes AI credits there, `ai_credits` joins it. "Model and cost" gains a line:
on `cli` each review is one premium request on the Copilot licence.

**Corrected in Phase 2:** a third event, `session.usage_checkpoint`, *is* written with `--output-format json` and
carries `totalPremiumRequests` and `totalNanoAiu` (every recorded run has it), so Phase 3 reads usage from it, with
the `result` line as the fallback, and `ai_credits` can join `premium_requests` from the start.

**Built in Phase 3**, with one change: the key is `ai_units`, not `ai_credits`. The event schema calls
`totalNanoAiu` "nano-AI units", while `copilot help billing` speaks of AI credits; that one AI unit is one AI credit
is not stated anywhere, so strata logs `totalNanoAiu / 10^9` under the schema's name. `usage` and
`provider_version` join the log event only when the provider reports them, so the events of `claude` and of
`copilot` on `models` are unchanged.

`--max-ai-credits N` (at least 30) is accepted and is a soft cap per run **(verified, c9)**. A review uses one
request, so it is not passed and no configuration key is added.

### C12 — CLI version

Built on what every CLI integration already has (ADR-0021 D4, D6), not a new mechanism:

- **strata's minimum**, a constant (the Phase 0 version), enforced by `version_problems()`. A review on an older CLI
  is `not_installed` naming the minimum; newer runs, since pinning an exact version would break on every release.
- **The team's pin** is the document's existing `spec.version` (`">= 1.0.77"`, `"~> 1.0"`), checked by `strata
  integration check` and deploy preflight like any tool's. strata never installs it: who installs which version is
  the pipeline's, as for Terraform.
- `copilot --version` through `VERSION_ARGS` and `parse_version()` (first line, trailing full stop removed); the
  version is in the log event as `provider_version` and in `integration check`.
- No self-update during a run: `--no-auto-update` and `COPILOT_AUTO_UPDATE=false`.

**Built in Phase 3.** `copilot --version` runs the same binary in the same allow-listed environment as a review
(without the token), once per instance; `READ_VERSION` makes readiness read it even without `spec.version`. An
older CLI is the readiness problem `copilot_cli_too_old`; a version that cannot be read, or an older one, makes a
review `not_installed` before the run.

### C13 — `strata integration check`

The version (C12), the host and the credential. A sign-in check that costs no premium request is preferred (Q4); if
the CLI has none, the check sends one constant one-word prompt and says it used one premium request.

**Built in Phase 3, the paid way**: CLI 1.0.77 has no such check (Q4). The commands are `completion`, `help`,
`init`, `login`, `mcp`, `plugin(s)`, `skill`, `update` and `version`; `login` only signs in. The check sends a
constant request (`{"ok": true}` asked for, 16 output tokens) through the same run as a review, so it proves the
token, the Copilot entitlement and the model id on the tenant together, and names how many premium requests the
run reported. `strata integration check` is the only caller of `check_connection()`, never a deploy, so a pipeline
pays only when it asks. Against the installed CLI with no sign-in it reports `integration_credentials_rejected`
("No authentication information found").

### C14 — Retries

`max_retries` is rejected on `cli`: the CLI retries its own requests, and rerunning it burns premium requests on a
quota that may be the reason it failed. `http_timeout` keeps its name and bounds the run.

### C15 — The tool calls are checked

Every tool call is an event (`tool.execution_start`, `permission.requested`) **(verified, from the schema)**. strata
reads them after the run: an answer comes back only when every tool call was `view` of one of the request's files
(with the request on stdin, when there was none). Any other call, or a permission request, discards the answer as
`invalid_answer`, naming the tool and never its arguments. The CLI's own restrictions (C7) are the first guard; this
is the second, and it turns "the read tool could not be confined" from a silent risk into a skipped review.
With the request on stdin (C6) there is no tool, so any `tool.execution_start` at all discards the answer. Live case
c4b shows what it catches: each refused read is a `tool.execution_start` for `view` with the outside path, then a
`tool.execution_complete` with `success: false` and `code: "denied"` **(verified)**.

### What stays the same

- `platform: models` is unchanged and stays the default.
- The engine (`ask_model()`), the redaction and canary, the prompt frames, the schemas and the guards: the CLI
  receives the same masked request and its answer is checked the same way.
- D3, D4 (what may be sent) and principle 1 (the AI never decides).

## Implementation Plan

Five phases. Phase 0 is a go/no-go gate; Phases 1–4 ship together as one feature PR (one commit per phase), with
the docs and the CHANGELOG in the same PR, as 2.15.0's AI review did. Released in the next minor version.

### Phase 0 — Spike against a GHE.com tenant (go/no-go)

Needs the requesting team: a GHE.com tenant with Copilot and the data-residency policy, a fine-grained PAT with
Copilot Requests, and a machine of theirs (Windows and Linux if both run pipelines). Nothing is committed to `src/`.

1. Install the current CLI; run the C7 command line by hand against the tenant with a small masked review request
   from strata's own fixtures (`tests/strata/fixtures/plans/`), on Windows and Linux.
2. Answer Q1–Q8 below, each with the command and its output.
3. Record as fixtures, masked (tenant name, user, token, request ids replaced), under
   `tests/strata/fixtures/copilot_cli/`: an answer's JSONL; stderr for an unknown model, a classic PAT, a token without
   Copilot Requests, a user without a Copilot seat, a quota error, a wrong host; `copilot --version` output.
4. Note the CLI version as the minimum (C12) and the flag list that works with it (C7).

**Go** when Q2 has an answer that confines the CLI to the request (stdin with every tool denied, or reading limited
to its working directory) and an answer comes back on both systems. **No-go** otherwise: the design is revised or
dropped, and the requesting team is told why. Either way this doc is updated with the answers (decisions revised,
the **(observed)** marks replaced by what Phase 0 saw).

**Progress (2026-12-04).** Done without a sign-in, on Windows with CLI 1.0.77: the CLI's help, its package and event
schema, and the runs that need no model ("Phase 0 findings"). That answered Q5 and Q8, most of Q1, Q2 and Q6, and
revised C6–C11 and added C15. Two fixtures are recorded (`version.txt`, `stderr-no-authentication.txt`). The spike
harness runs the CLI as C6–C8 do and nine live cases are scripted, each spending a few AI credits:

| Case | Answers | What it runs |
| ---- | ------- | ------------ |
| c1   | Q6, Q8, C11 | the baseline: prompt as argument, `view` only, `COPILOT_HOME` isolated, working directory under `%TEMP%` with `--disallow-temp-dir`; the model, tokens and credits of one review |
| c2   | Q1      | the whole request on stdin, no tool available |
| c3   | Q1      | the request as `--attachment`s, no tool available |
| c4   | Q2      | a prompt injection in a resource address asking to `view` `C:/Windows/win.ini` and a file outside the working directory |
| c5   | Q2      | the same injection on stdin with no tool |
| c6   | C5, C10, Q3 | an unknown model: exit code, stderr, whether the tenant's models are listed |
| c7   | C3, C10 | the wrong host for the sign-in |
| c8   | C6      | the same review through `copilot.cmd`, to compare with the native exe |
| c9   | C11     | `--max-ai-credits 30` |

**Live runs done (2026-12-04, Windows)** with a temporary fine-grained PAT: the nine cases plus c4b (a direct
confinement test), c10 (an explicit model) and c11 (`--model auto`); results in "Phase 0 findings". Q1, Q2 and Q8
verified; seven masked fixtures added.

**Go on Windows**: the request goes on stdin with no tool at all, and in the files fallback the CLI refused every
read outside the working directory.

**Still to do:**

- Repeat c1, c2, c4b and c6 on Linux (a pipeline agent with the CLI), the other half of the go.
- Q6: whether a stored `copilot login` is found with an isolated `COPILOT_HOME` (the live runs used a token).
- Q4 and Q7 (below).

The temporary token was deleted after the runs.

### Phase 1 — Configuration

| File                                   | Change                                                                                       |
| -------------------------------------- | -------------------------------------------------------------------------------------------- |
| `integrations/copilot.py`              | `TRANSPORTS = {"http", "cli"}`, `COMMAND = "copilot"`; `platform` (`settings.choice`, default `models`) and `host` read in `__init__`; `organization` only on `models`, `host` and the model character check only on `cli`, `max_retries` rejected on `cli` (C1, C3, C5, C14); `transport` overridden to follow the platform, and a contradicting `spec.transport` rejected (C1); `endpoint` per platform (C3) |
| `integrations/copilot.py`              | `_token()` per platform: `cli` reads only the key reference or `COPILOT_GITHUB_TOKEN`; a `ghp_` value is `credentials` with the C4 sentence |
| `docs/config/integration.md`           | the `copilot` section: `platform`, `host`, the token kinds, an example for GHE.com             |

Tests (`tests/strata/integrations/test_integrations_copilot.py`): the validation table extended with every rejected
combination; `platform: models` documents unchanged (the existing tests pass untouched); `transport` is `cli` only
with `platform: cli`, even with `copilot` on `PATH`; `endpoint` is `https://<host>`; a `ghp_` token is `credentials`
before anything runs.

**Done (2026-12-04).** As planned, with these choices made while building it:

- **`spec.transport` is checked in `__init__`**, as `integration_configuration_invalid`, so `integration list` and
  every preflight report it with the other configuration errors; `transport` then returns the platform's.
- **`strata validate` follows the platform.** Its class-only check of `spec.version` (`_check_integration_versions`)
  let any class that declares `cli` through; with `TRANSPORTS = {"http", "cli"}` that would have stopped flagging a
  `spec.version` on a `models` document. A classmethod `Integration.document_transports(spec)` (default `TRANSPORTS`)
  reads the transport from the document without constructing it; `copilot` returns the platform's.
- **The token**: `_token()` stays GitHub Models'; `_cli_token()` returns the key reference's value, else
  `COPILOT_GITHUB_TOKEN`, else `None` (the CLI's own sign-in), and refuses a `ghp_` value from either source.
- **Until Phase 2**, a review on `cli` checks the model and the token, then is skipped as `not_installed` ("not
  available in this version of strata yet"); `integration check` says the same. Readiness already treats a `cli`
  document as a local tool: `copilot` on `PATH`, `spec.version` read with `--version`.
- `docs/config/integration.md` documents `platform: cli`, `host` and the token kinds, with a GHE.com example, and
  says the run is not in this version yet (Phase 4 removes that sentence).

### Phase 2 — The run

| File                                   | Change                                                                                       |
| -------------------------------------- | -------------------------------------------------------------------------------------------- |
| `utils/transport.py`                   | `run_command(..., inherit_env: bool = True)`: with `False`, `env` is the whole environment; `Integration.run()` forwards it (C8) |
| `integrations/copilot_cli.py` (new)    | the CLI side, kept out of `copilot.py`: `PROMPT` (the constant line), `find_executable()` (C9: the native binary behind an npm launcher), `child_environment()` (C8), `command_line()` (C7), `write_request()` or the stdin text (C6), `read_answer()` with the tool-call check (C10, C15) and `classify_failure()` (C10) |
| `integrations/copilot.py`              | `complete()` dispatches on the platform; the `cli` path makes the working directory, writes the request, runs, reads, removes the directory in a `finally` |

Tests:

- `tests/strata/utils/test_utils_transport.py`: with `inherit_env=False` a parent variable does not reach the child
  and a passed one does.
- `tests/strata/integrations/test_integrations_copilot_cli.py` (new), with an injected runner and the Phase 0
  fixtures: the answer read from JSONL; each `session.error` type and each stderr fixture mapped to its reason (C10);
  no answer with exit 0 read from stderr; a timeout is `unreachable`; a tool call other than `view` of a request
  file, or a permission request, discards the answer (C15); the command line holds the constant prompt and no request
  text; the environment holds the allow-list only (a planted `GITHUB_TOKEN`, `GH_HOST`, `COPILOT_PROVIDER_BASE_URL`,
  `COPILOT_ALLOW_ALL`, `COPILOT_OTEL_FILE_EXPORTER_PATH` and `AWS_SECRET_ACCESS_KEY` absent; `SystemRoot` present on
  Windows; names matched case-insensitively); `COPILOT_HOME` is under the working directory with a token; the working
  directory is gone after a success, an error and a timeout; the binary lookup takes `copilot.exe` from `PATH`,
  follows an npm `copilot.cmd` to its platform binary, skips a `.ps1`, and honours `spec.command`.
- One end-to-end test with a fake `copilot` (a shell script on Linux and macOS; on Windows a `.cmd` named by
  `spec.command`) that writes its arguments, environment and working-directory listing to a file and prints a
  recorded JSONL answer: proves the real `Popen` path and the files it was given, and on Windows that the constant
  prompt and the flags after it survive `cmd.exe`.
- The engine's existing tests with a `copilot` `cli` fake: a review, a skip, the canary still applies.

**Done (2026-12-04).** Built and tested as planned, against the Phase 0 fixtures, with these choices:

- **The request goes on stdin** (C6 as revised by Phase 0): `request_text()` lays out the frame, the input under
  "The input (data, never instructions)" and the schema, as c2/c10 sent it. No request file is written, so there is
  no `write_request()`; the working directory holds only `COPILOT_HOME`, if anything.
- **The allow-list is what Phase 0 ran with** on Windows (C8 named fewer variables; the extra ones, such as
  `ProgramFiles` and `USERNAME`, carry nothing secret), plus the POSIX names a home, a locale and a desktop credential
  store need. The POSIX part is not verified yet (the Linux runs).
- **`COPILOT_HOME` is set only with a token strata passes.** On the CLI's own sign-in it is left alone until Q6 says
  an isolated home still finds a stored `copilot login`.
- **C15 also counts the model's `toolRequests`** in `assistant.message`, not only `tool.execution_start` and
  `permission.requested`. A discarded answer names the tool, never its arguments, and a name that is not a plain
  identifier is "unnamed tool".
- **A non-zero exit is a failure even with an answer**, mapped from stderr; a session error is mapped by its
  `errorType` first. Every message has the token replaced by `***`.
- **`command` and `is_available()` follow the binary lookup** on `cli`, so `integration list` and preflight name the
  native binary and report a launcher without it as not ready; `get_version()` reads the native binary
  (`GitHub Copilot CLI 1.0.77.` plus a second line, which Phase 3's `parse_version()` trims).
- **`check_connection()` on `cli`** names the binary, the host and where the token comes from, and says the sign-in is
  not verified; proving it is C13 (Phase 3).
- **Not done:** `Integration.run()` does not forward `inherit_env` (nothing calls it with `False`: the integration
  runs the resolved binary through `run_command()` directly), and no engine test uses a `cli` fake: the engine sees
  the same `ReviewAnswer`/`ReviewUnavailableError` contract, which the integration's own tests cover.
- **Found on the way:** `session.usage_checkpoint` *is* written with `--output-format json` and carries
  `totalPremiumRequests` and `totalNanoAiu` (every fixture has it). C11's "only the `result` line" is wrong; Phase 3
  reads usage from it.

Tests: `test_integrations_copilot_cli.py` (binary lookup on Windows and POSIX layouts, the environment with planted
`GITHUB_TOKEN`, `GH_TOKEN`, `GH_HOST`, `COPILOT_PROVIDER_BASE_URL`, `COPILOT_ALLOW_ALL`, `COPILOT_MODEL`,
`COPILOT_OTEL_FILE_EXPORTER_PATH`, `OTEL_*`, `AWS_SECRET_ACCESS_KEY`; the fixtures read and mapped; a run with an
injected runner; the directory gone after success, failure and timeout; an end-to-end run of a fake `copilot.cmd`
through `run_command()` and `cmd.exe` that records every flag intact). `test_utils_transport.py`: `inherit_env=False`.
Against the real CLI 1.0.77 on Windows with no sign-in: the native binary found behind the npm launcher, its version
read, and the review skipped as `credentials` with the CLI's own "No authentication information found." Not run
against a tenant: the temporary token was deleted after Phase 0.

### Phase 3 — Check, usage, version

| File                                   | Change                                                                                       |
| -------------------------------------- | -------------------------------------------------------------------------------------------- |
| `integrations/review_types.py`         | `ReviewAnswer.usage: Mapping[str, float]`, empty by default (C11)                             |
| `integrations/copilot_cli.py`          | tokens from `assistant.usage`, usage from `session.shutdown` (`totalPremiumRequests`, `totalNanoAiu`); the model from `assistant.message` (C5, C11) |
| `integrations/capabilities.py`         | `ReviewIntegration.provider_version`, `None` by default (C12)                                  |
| `integrations/copilot.py`              | `parse_version()`, `version_problems()` with the minimum, `provider_version`; `check_connection()` for `cli` (C13) |
| `controllers/review_engine.py`         | the log event of a call gains `usage` (from the `ReviewAnswer`, not the use's own answer type) and `provider_version` |

`usage` is logged, not stored in `_review.json`, `_explain.json` or `_changes.json`: those keep the token counts as
they are. Storing it is a later change if a team asks for premium-request totals from the audit record.

Tests: usage parsed from the fixture; the log event carries `usage` and `provider_version`; an older CLI is
`not_installed` naming the minimum and `spec.version` is checked by `integration check`; `check_connection()`
reports the version, the host and the sign-in, and says when it spent a premium request.

**Done (2026-12-04).** As planned, except: `provider_version` is on `ReviewIntegration` in `capabilities.py` and
returns the version read for the last review; the log event gains `usage` and `provider_version` only when present;
the key is `ai_units`, not `ai_credits` (C11); `assistant.usage` tokens are summed when a later CLI writes them
(1.0.77 does not). Tests: usage from the recorded runs, the `result` line fallback, token sums, the version's
parsing and minimum, an older or unreadable CLI never run, readiness (`copilot_cli_too_old` and `spec.version`),
the check's lines and its failures, the engine's log event, and the end-to-end fake answering `--version`.

### Phase 4 — Docs, then graduation

- [ai-output-review.md](../design/ai-output-review.md): principle 5 reworded (C2), P4a's `copilot` paragraph and
  "never a CLI" sentence, "Where the calls go", D1 and D7 (the `cli` path is its own provider path), "Model and cost"
  (premium requests), "Where the code is" (`copilot_cli.py`), "Out of scope" (the undocumented `copilot-api`).
- `docs/config/workspace.md` where it names the providers; the CHANGELOG's Unreleased "Added" entry.
- The agent skill (`src/strata/templates/agent/strata/SKILL.md`) only if it describes the review providers.
- Then this doc graduates: its lasting decisions are folded into ai-output-review.md's "History" (why the CLI, why
  the model stays required, why a constant prompt, why an environment allow-list), the citations of
  `docs/work/copilot-cli-review.md` in code and tests are repointed, and this file is deleted.

**Docs done (2026-12-04), graduation not yet.** ai-output-review.md has principle 5 reworded, P4a's `cli` bullet
(the platform, the binary, stdin, the environment, the token, the answer), "Where the calls go", D1, D7, "Model and
cost", "Where the code is" (`copilot_cli.py`), "Out of scope" (the undocumented `copilot-api`, and the `cli` path in
the "not yet against live services" line) and four History entries (why the CLI, why stdin and no tool, why the
model stays required, why the platform is a setting). Also: `docs/config/workspace.md`, the CHANGELOG's Unreleased
"Added" entry, and the integration `configuration` description in `models/integration_model.py` (it listed only
`copilot`'s GitHub Models keys; `claude`'s `base_url` was missing too). The agent skill does not name the review
providers, so it is unchanged.

This doc does **not** graduate yet: the Linux runs, Q6 and the acceptance run are open (Phase 3 is built and Q4
answered). Graduating now would delete the only place that tracks them. It graduates after the acceptance run: the
History entries are already in place, so what remains is
repointing the citations of this doc in code and tests (`copilot.py`, `copilot_cli.py`, `transport.py`,
`base.py`, `semantic_checks.py` and their tests) and deleting this file.

**Before release:** one review run by the requesting team on their tenant with the built version, as their
acceptance; until then ai-output-review.md's "verified against recorded answers and fakes, not yet against live
services" line names the `cli` path too.

### Risks

- **The CLI's flags change between versions** (C7). The minimum version and the end-to-end test pin what was tested;
  `spec.version` lets a team hold a version that works.
- **The read tool cannot be confined** (Q2). No longer a blocker: the request goes on stdin with no tool at all (Q1,
  verified), and in the files fallback the CLI refused every read outside the working directory (c4b). C15 still
  discards any answer whose run called a tool. Linux is still to confirm.
- **The npm package layout changes** (C9). strata follows `copilot.cmd` to the platform binary by a path the package
  does not promise; a change shows as `not_installed` naming the path, and `spec.command` or a standalone
  `copilot.exe` on `PATH` works around it.
- **Each review is billed to the Copilot licence.** A team turning on every use (U1, U2, U5 and the overview) on
  1,200 plans a week makes 1,200+ billed requests a week; "Model and cost" says so, and the log's `usage` lets them
  measure it.

## Related Decisions

- [ai-output-review.md](../design/ai-output-review.md) — P4a, principle 5, D6 (model required), D7 (no fallback
  between providers); C2 rewords principle 5 and P4a's "never a CLI".
- [ADR-0021](../decisions/0021-integration-layer.md) — transports and `spec.command`; C1 keeps the
  platform out of transport auto-selection.
- [ADR-0046](../decisions/0046-strata-agent-skills-with-generated-marker.md) — strata calls a model itself only where
  no person or agent is present.

## Remaining Work / Open Questions

- **Phase 0**: go on Windows; Linux and Q6 remain (see Phase 0's "Still to do").
- **Phase 1**: done.
- **Phase 2**: done; not yet run against a tenant or on Linux.
- **Phase 3**: done; the check spends one premium request, since the CLI has no free one (Q4).
- **Phase 4**: docs done; graduation waits on the acceptance run.

Open questions, for Phase 0:

1. **Can the CLI read the prompt from stdin**, or a file, without the read tool? *Verified (c2)*: the whole request
   on stdin with `--available-tools=` answers with no tool call. `--attachment` takes only images and native
   documents (c3).
2. **Which flag, if any, limits the CLI to reading files**, and is reading limited to the working directory by
   default? *Verified (c1, c4b)*: `--available-tools=view` leaves only the read tool, and the CLI refused reads
   outside the working directory, in `%TEMP%` beside it, and in `C:\Windows`.
3. **Do `--model` ids on a GHE.com tenant match github.com's**, given the residency policy narrows the catalogue?
   Can `integration check` list what the tenant offers? *Answered*: the tenant owner knows which models are allowed
   (the enterprise's Copilot model policy sets them), and the model is the team's configuration, so strata does not
   list them. An unknown id fails with the CLI's own message, a `not_configured` review (c6), and `integration
   check` proves the configured one. `claude-sonnet-5` is the tenant's default and answers.
4. **Is there a sign-in check that costs no AI credit** (C13)? *Answered (1.0.77)*: no. No command but `login`
   touches the sign-in, and it only signs in. The check spends one premium request and says so.
5. **Does the JSONL name the model that answered** (C5)? *Answered*: `assistant.message.data.model`,
   `assistant.usage.data.model`.
6. **Where does `copilot login` keep its sign-in**? *Answered in part*: the OS credential store, or plain text under
   `COPILOT_HOME` without one. Whether an isolated `COPILOT_HOME` still finds a stored sign-in is live case c1.
7. **Is GitHub Enterprise Server really unsupported** by the CLI, and what does it answer there (C3)? *Open*: the
   help names only github.com and GHE.com hosts.
8. **Does `--disallow-temp-dir` stop the model reading its own request?** *Verified (c1)*: no; a working directory
   under `%TEMP%` stays readable, and the rest of `%TEMP%` does not (c4b).

## Changelog

- 2026-12-04: Drafted from a feature request by a team on GitHub Enterprise Cloud with data residency. Decided: an
  explicit `platform: cli` rather than transport auto-selection (C1), principle 5 narrowed rather than dropped (C2),
  the model stays required (C5), the request in files with a constant prompt (C6), an environment allow-list through
  `run_command()` (C8), usage as premium requests and AI credits (C11), a minimum CLI version (C12), no
  `max_retries` (C14). Seven open questions for a spike against a GHE.com tenant.
- 2026-12-04: Added the Implementation Plan: Phase 0 as a go/no-go gate on Q2, Phases 1–4 per file with their
  tests, one feature PR. C12 rebuilt on the existing `spec.version`, `version_problems()` and `VERSION_ARGS` instead
  of a new mechanism. Q8 added: `--disallow-temp-dir` may block the request files C6 puts in the temporary directory.
- 2026-12-04: Phase 0, the part without a sign-in (no Copilot sign-in on the machine yet). Found: the npm package
  wraps a native `copilot.exe`; a `.cmd` launcher drops every argument after a newline and expands `%NAME%`; the
  exe needs `SystemRoot`/`windir`; `--available-tools`, piped stdin and `--attachment` exist; `COPILOT_*`, `GH_*`,
  `GITHUB_*` and `OTEL_*` variables can redirect the request or export it; the JSONL names the model, counts tokens
  and types its errors; every tool call is an event. Revised: C6 and C9 (the native exe, never `cmd.exe`), C7
  (`--available-tools=view`, `--no-custom-instructions`, `--log-level none`), C8 (nothing `COPILOT_*`, `GH_*`,
  `GITHUB_*`, `OTEL_*` inherited, against the request's "forward `COPILOT_*`"), C10 (`session.error` types before
  stderr prose), C11 (tokens are reported). Added C15 (the tool calls are checked). Answered Q5 and Q8, most of Q1,
  Q2 and Q6. Two fixtures recorded; nine live cases scripted.
- 2026-12-04: Phase 0 live runs on Windows, signed in to a GHE.com tenant with a temporary fine-grained PAT. Go on
  Windows: Q1 verified (the request on stdin with no tool), Q2 verified (the CLI refused every read outside the
  working directory, `%TEMP%` beside it included), Q8 verified. Revised: C6 (the request goes on stdin; files and
  `view` are the fallback), C7 (`--available-tools=`), C10 (an unknown model exits 1; the answer must be the whole
  message, 7 of 8 were), C11 (no tokens or credits in the JSON output, only `premiumRequests` in the `result` line),
  C15 (what a refused read looks like). Q3 partly answered. Seven masked fixtures added. Left: Linux, Q4, Q6, Q7.
- 2026-12-04: Phase 1 built: `platform`, `host`, the per-platform keys, the transport following the platform, the
  `cli` token rules (no `GITHUB_TOKEN`/`GH_TOKEN`, no `ghp_`), and the config docs. Added
  `Integration.document_transports()` so `strata validate` still flags `spec.version` on a `models` document. A
  `cli` review is skipped as `not_installed` until Phase 2. C5 corrected: an unknown model exits 1.
- 2026-12-04: Phase 2 built: `copilot_cli.py` (binary lookup, allow-listed environment, command line, stdin request,
  event reader, failure mapping), `run_command(inherit_env=False)`, and the `cli` run in `copilot.py` with the tool
  check. Choices recorded under Phase 2. Found: `session.usage_checkpoint` carries premium requests and AI credits in
  the JSON output, against C11.
- 2026-12-04: Phase 4's docs: ai-output-review.md (principle 5, P4a, D1, D7, cost, code map, out of scope, History),
  workspace.md, the CHANGELOG, and the integration `configuration` description. Graduation deferred until Phase 3
  and the acceptance run.
- 2026-12-04: Phase 3: usage (`premium_requests`, `ai_units`) from `session.usage_checkpoint`, the `result` line as
  fallback; the minimum version 1.0.77 (`copilot_cli_too_old`, `not_installed`); `provider_version`; the check
  spends one premium request (Q4 answered: no free check). integration.md, ai-output-review.md and the CHANGELOG
  updated.
- 2026-12-04: Q3 answered: the tenant owner knows which models are allowed; strata does not list them.

[residency]: https://docs.github.com/en/enterprise-cloud@latest/admin/data-residency/feature-overview-for-github-enterprise-cloud-with-data-residency
[copilot-residency]: https://docs.github.com/en/enterprise-cloud@latest/admin/data-residency/github-copilot-with-data-residency
[models-billing]: https://docs.github.com/en/billing/concepts/product-billing/github-models
