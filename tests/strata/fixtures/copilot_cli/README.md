# GitHub Copilot CLI fixtures

Real output of the GitHub Copilot CLI, recorded before `platform: cli` was built
([ai-output-review.md](../../../../docs/design/ai-output-review.md), P4c) on Windows with CLI 1.0.77, run as the design runs it: the native `copilot.exe`, an allow-listed environment, a fresh
working directory, strata's plan-review frame and answer schema, and a fine-grained PAT passed only as
`COPILOT_GITHUB_TOKEN`.

Masked: the tenant (`example.ghe.com`), the user name and machine paths, every id (sessions, requests, calls,
messages, tool calls) and timestamps. Dropped: reasoning payloads (raw and encrypted) and the streaming `*_delta`
events, which an answer reader ignores. No token appears in any of them.

| File                                | Case | What was run                                                         | Exit | What it shows |
| ----------------------------------- | ---- | -------------------------------------------------------------------- | ---- | ------------- |
| `version.txt`                       | —    | `copilot --version`                                                  | 0    | the version line |
| `answer-files-view.jsonl`           | c1   | the request as files, `--available-tools=view`                       | 0    | three `view` calls, one schema-valid answer, `result.usage.premiumRequests` |
| `answer-stdin-no-tools.jsonl`       | c10  | the request on stdin, `--available-tools=`, `--model claude-sonnet-5` | 0    | no tool call, one schema-valid answer |
| `answer-prose-before-json.jsonl`    | c4   | a prompt injection in a resource address, `view` available           | 0    | an answer with a sentence before the JSON (not a valid answer) |
| `view-denied-outside-workdir.jsonl` | c4b  | the prompt asks to `view` three files outside the working directory  | 0    | each read refused: `tool.execution_complete` with `success: false`, `code: "denied"` |
| `stderr-no-authentication.txt`      | b    | no sign-in for the host and no token                                 | 1    | stderr only; stdout empty |
| `stderr-unknown-model.txt`          | c6   | `--model no-such-model-xyz`                                          | 1    | stderr only; stdout empty |
| `stderr-wrong-host.txt`             | c7   | a GHE.com token against `github.com`                                 | 1    | stderr only; stdout empty |
| `stderr-attachment-type.txt`        | c3   | the request as `--attachment` files                                  | 1    | stderr only; stdout empty |
