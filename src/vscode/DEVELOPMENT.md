# Development Guide — Strata VS Code Extension

How to set up, build, debug, and extend this extension. For what it does and how to use it, see
[README.md](README.md). For history, see [CHANGELOG.md](CHANGELOG.md).

---

## Prerequisites

- **Node.js** 18+ and **npm** 9+ (`node --version`, `npm --version`).
- **VS Code** 1.90 or later.
- The **strata CLI** runnable somehow — this repository's own `uv`-managed checkout works (see
  [Get Started](../../.github/CONTRIBUTING.md#get-started)): `uv sync --group dev`. The extension
  auto-detects a workspace `.venv`/`venv` (e.g. the `.venv/Scripts/strata.exe` that `uv sync`
  produces) when `strata.cliPath` is left at its default — no manual configuration needed in that
  case; set `strata.cliPath` explicitly only to override (e.g. `"uv run strata"`).

## Setup

```powershell
cd src/vscode
npm install
```

## Building

```powershell
npm run compile   # tsc -p ./ — one-shot build into out/
npm run watch      # tsc -watch -p ./ — recompiles on every save
```

Both are plain `tsc`; there is no bundler step (no esbuild/webpack) — `out/` mirrors `src/`
file-for-file.

## Running & Debugging

Press **F5** from the repository root. This uses the root
[`.vscode/launch.json`](../../.vscode/launch.json) ("Run VS Code Extension") configuration, whose
`preLaunchTask` is the `watch` task in [`.vscode/tasks.json`](../../.vscode/tasks.json) — so
editing a `.ts` file, saving, and re-running the Extension Development Host window
(`Ctrl+R`/`Cmd+R` inside it) picks up the change without restarting the debug session.

Logs from `console.log(...)` land in the outer window's **Debug Console**. Breakpoints set in a
`.ts` file work directly — `outFiles` in `launch.json` maps back to source via the `.js.map` files
`tsc`'s `sourceMap` option produces.

## Testing

**Unit tests** cover the code that does not import `vscode` (today `providers/graphTree.ts`, the Graph
view's tree): `npm run compile && npm run test:unit` runs `src/test/*.test.ts` with Node's own test
runner (`node:test`, no extra dependency) over the compiled `out/`. CI runs them in its extension job.
Keep logic worth testing in such a module, and the provider a thin layer over it.

**Integration tests** (`npm test`, through `@vscode/test-cli`) are not wired up: there is no
`.vscode-test.mjs` config, so `npm test` fails. Check what the unit tests cannot reach by hand in the
Extension Development Host (see Running & Debugging), against the CLI in this checkout and, for a change
to a CLI call, against the last released CLI.

## Project Structure

```text
src/vscode/
├── src/
│   ├── extension.ts                  # Entry point (activate/deactivate); wires everything below
│   ├── strataClient.ts               # CLI wrapper — spawns `strata`, parses its JSON envelope
│   ├── fieldLocation.ts              # Dotted field-path -> editor Range heuristic
│   ├── test/                         # Unit tests for code without `vscode` (`npm run test:unit`)
│   └── providers/
│       ├── deploymentSelector.ts     # `strata deploy list` -> status bar picker; scopes the two views below
│       ├── diagnosticsProvider.ts    # `strata validate` -> Problems panel
│       ├── graphTree.ts              # The Graph view's tree: Show, Group by, templates (no vscode import)
│       ├── graphViewProvider.ts      # `strata graph edges` + `unreferenced` + `deploy list` -> "Graph" tree view
│       ├── integrationsViewProvider.ts # `strata integration list`/`check` -> "Integrations" tree view
│       ├── policiesViewProvider.ts   # `strata policy list`/`check`/`findings` -> "Policies" tree view
│       └── statusBarProvider.ts      # `strata version` -> status bar item
├── resources/
│   ├── icon.svg                      # Activity Bar container icon
│   ├── icon.png                      # Marketplace / Extensions view icon
│   └── walkthrough/                  # "Get started with Strata" walkthrough step pages
├── package.json                      # Extension manifest + npm scripts/dependencies
├── package-lock.json
├── tsconfig.json
├── .vscodeignore                     # Files excluded from a packaged .vsix
├── README.md
├── CHANGELOG.md
└── DEVELOPMENT.md                    # This file
```

(`out/` and `node_modules/` are build output — gitignored at the repository root.)

## Common Tasks

### Adding a new command

1. Declare it in `package.json` under `contributes.commands`:

   ```json
   {
     "command": "strata.myNewCommand",
     "title": "Strata: My New Command"
   }
   ```

2. Register the handler in `extension.ts`, inside `activate()`:

   ```typescript
   context.subscriptions.push(
     vscode.commands.registerCommand('strata.myNewCommand', async () => {
       // ...
     }),
   );
   ```

If it needs to call the CLI, add a method to `StrataClient` (`strataClient.ts`) rather than
spawning `strata` directly from the command handler — every other provider goes through that one
wrapper so the JSON envelope is parsed and CLI-not-found errors are reported consistently.

### Adding a new tree view

1. Declare the view under `contributes.views` in `package.json` (reuse the existing `strata`
   `viewsContainers` entry, or add a new container if it doesn't belong under "Graph").
2. Implement `vscode.TreeDataProvider<T>` in `src/providers/`, following `graphViewProvider.ts`'s
   shape: a `refresh()` method that calls `StrataClient`, stores the result, and fires
   `onDidChangeTreeData`; `getChildren()`/`getTreeItem()` read only from that stored state — never
   call the CLI from inside them, since VS Code can invoke both at any time.
3. In `extension.ts`, construct the provider, call `.setClient(client)`, and register it:

   ```typescript
   context.subscriptions.push(myView, vscode.window.registerTreeDataProvider('myViewId', myView));
   ```

## Publishing

The extension publishes to the existing Marketplace listing
[`huybrechts-xyz.xyz-strata`](https://marketplace.visualstudio.com/items?itemName=huybrechts-xyz.xyz-strata)
(1.x was v1; 2.0.0 onwards is this extension). CI does it:

- `ci-build.yml` stamps `package.json`'s version from `VERSION.txt` with the pre-release suffix
  dropped (`2.0.0-Alpha27` packages as `2.0.0`; the Marketplace has no semver pre-releases), then
  packages the `.vsix`.
- `ci-release.yml` publishes it only for a plain `vX.Y.Z` tag. Alpha/beta/rc tags never reach the
  Marketplace.

The README is the Marketplace page, so write it for users, not contributors. Use absolute
`https://github.com/huybrechtsxyz/strata/...` links: relative links outside `src/vscode` break on
the Marketplace (v1's published page links to a 404 `CONTRIBUTING.md` for exactly this reason).
Images must be PNG over `https`; `vsce` rejects SVG.

To build a local package and check what ships:

```powershell
cd src/vscode
npx @vscode/vsce ls          # files that would be packaged
npx @vscode/vsce package     # writes xyz-strata-<version>.vsix
```

Then, in VS Code: **Extensions** view > **...** menu > **Install from VSIX...**.
