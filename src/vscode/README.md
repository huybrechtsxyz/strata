<!-- markdownlint-disable MD033 MD041 -->
<div align="center">

<img src="https://raw.githubusercontent.com/huybrechtsxyz/strata/main/src/vscode/resources/icon.png" width="112" alt="Strata">

# Strata for VS Code

**Your environments are data, not copy-pasted folders.<br>Catch a broken one while you type, not
after you deploy.**

[Get started](#get-started) · [Features](#features) · [Commands](#commands) ·
[Settings](#settings) · [Troubleshooting](#troubleshooting)

</div>

---

## Why Strata

You already have Terraform. The problem is the eight environment folders, `dev`, `staging`, `prd`,
`prd-eu`, `dr` and the rest, that are 90% identical. A change lands in one, gets forgotten in three
others, and you find out when production drifts.

[Strata](https://github.com/huybrechtsxyz/strata) is a YAML layer over **Terraform**, **Helm** and
**Docker Compose** that treats environments as data. You describe providers, workspaces, modules
and environments once; a deployment combines them, and one command validates the whole solution
before anything is rendered or applied.

This extension brings those checks into the editor, so you see a mistake while you are editing.

## Features

### Validate the whole solution on every save

Save any YAML file and the extension runs `strata validate` across the **entire** solution, since
a rename in one document can break references in five others. Schema errors, references to
documents that don't exist, variables nothing provides and dangling version pins appear in the
**Problems** panel, on the field that caused them, in the right document of a file that holds several. A missing
field is underlined on its parent.

Where one change obviously settles a problem, the light bulb (**Ctrl+.**) offers it, with strata 2.20 or later: the
name strata suggests for a reference to one that doesn't exist, or removing a stale pin, a version listed twice, or a
parameter value nothing reads. Strata decides the fix and the extension applies it as an ordinary edit, so
**Ctrl+Z** undoes it. A file changed since the last validation offers no fix until you save it.

### See how your documents connect

The **Graph** view lists your deployments grouped by the layers of your path conventions
(`hub` › `spoke` › `ring`, with strata 2.17; by tenant without them), each expanding to the references it
makes: its workspace, environments, tenant and versions. **Group by** switches to tenants, folders,
kinds or a flat list, and **Show** switches between deployments (the default), deployments without
templates, and every document. The templates the deployments extend sit in their own group, each
listing the deployments that use it. References that don't resolve are flagged, and a click takes
you straight to the field. The buttons on a reference take you to the document it names instead:
**Go to Referenced Document** opens it, **Reveal Referenced Document in Graph** selects it in the view. A reference found in a `store: artifact` variable, a token or a
version pin is tagged `store`, `token` or `pin`. The **Unreferenced** group at the top lists the
documents nothing uses, with the reason: a cleanup list. To get to one document, **Find** lists
every document by name, path and tenant and reveals the one you pick; **Filter** keeps the
documents that match the words you type, with their groups. Use the view to answer *"what breaks if
I rename this?"* before you rename it.

### Follow a reference from the editor

With strata 2.20 or later, every reference in a solution file is a link: the workspace a deployment names,
an environment's base, a `${value:...}` or `${artifact:...}` token, a version pin. **Ctrl+click** it, or
press **F12**, to open the document it names at its `meta.name`; **Alt+F12** peeks at it without leaving
the file. **Shift+F12** lists every place that names a document: on a reference, the document it names;
anywhere else in a document, that document. The links follow the file as saved: a file with unsaved
changes shows none until you save it, and a save reloads the Graph view to match.

**F2** on a document's `meta.name`, or on a reference to it, renames the document and every reference to it in
the solution, tokens and version pins included, as one edit (**Shift+Enter** previews it; **Ctrl+Z** undoes it).
Strata refuses, and says why, when it would miss a reference; renaming a deployment asks first, since its name is
its identity at deploy time. Other places the old name is written, such as a comment, are named afterwards, not
changed, and files are not moved. Save your YAML files before renaming.

Turn on `strata.referenceCodeLens` to see, above each document's `meta.name`, how many places name it
(click to list them inline) and **Reveal in Graph**.

### See what a token resolves to

With strata 2.20 or later, hover a value token, `${var:REGION}`, `${artifact:api.image_tag}`,
`${deployment:tenant}`, to see its value in each deployment: deployments that agree share a row, the one
picked in the status bar comes first, and each row links to the line that declares it. A deployment that
cannot resolve the token is named. Secrets show their store and what it is asked for, never a value.
Typing `${` offers the token kinds, and `${var:` (or `secret`, `feature`, `deployment`, `artifact`,
`output`) what each can name. The values are read from the solution as saved, and reloaded after a save.

### Integrations and policies at a glance

Pick a deployment from the status bar (**Strata: Select Deployment**) and two more views follow
it. **Integrations** shows every integration the deployment needs, whether its tool is installed
at the right version, and what uses it; the plug button runs its connection check. **Policies**
shows each policy's phase, enforcement and last recorded result; the play button checks it now,
and the list button shows its CVE, Checkov or image findings right in the tree.

### Autocomplete for every document kind

**Strata: Update Solution Files** exports a JSON Schema for each document kind. Together with the
[YAML extension](https://marketplace.visualstudio.com/items?itemName=redhat.vscode-yaml), you get
completion, hover documentation and inline errors for every `spec` field as you type.

### An AI agent that already knows strata

The same command gives your repository an agent skill that **Claude Code** and **GitHub Copilot**
load automatically: the commands, the merge rules, the known pitfalls, and the rule to never deploy
or change secrets unless asked. A second skill holds your team's own lessons, and strata never
overwrites it.

### The real CLI, never a re-implementation

Every check is the `strata` CLI you deploy with, so the editor and your pipeline never disagree.
The status bar shows which CLI version is answering, and the extension finds it in your project's
`.venv` without any configuration.

## Get started

1. **Install the CLI** (version 2 or later):

   ```sh
   pipx install xyz-strata        # or: uv tool install xyz-strata
   ```

   A project-local install in `.venv`/`venv` (for example from `uv sync`) is found automatically.

2. **Open a folder that contains `strata.yaml`.** No solution yet? Create one:

   ```sh
   strata sln init my-platform
   ```

3. **Save a YAML file.** Findings appear in the **Problems** panel (`Ctrl+Shift+M`), and the
   status bar shows `strata 2.x.x`.

4. **Run *Strata: Update Solution Files*** once, to turn on autocomplete and the agent skills.

Prefer a guided tour? Open **Help → Welcome** and choose **Get started with Strata**.

**Requirements:** VS Code 1.90 or later, the `strata` CLI 2.x, and (for autocomplete) the
[YAML extension](https://marketplace.visualstudio.com/items?itemName=redhat.vscode-yaml).

## Commands

Open the Command Palette (`Ctrl+Shift+P`) and type **Strata**.

| Command                           | What it does                                                                                                                                     |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Strata: Validate Solution**     | Validate the whole solution now and show a summary.                                                                                              |
| **Strata: Refresh Graph**         | Reload the Graph view after larger edits.                                                                                                        |
| **Strata: Group Graph By...**     | Group the Graph view by tenant, layers (strata 2.17), folder or kind, or list it flat. Also in the view's title bar.                             |
| **Strata: Show in Graph...**      | Show deployments, deployments without templates, or every document. Also in the view's title bar.                                                |
| **Strata: Find Document...**      | Pick any document by name, path or tenant and reveal it in the Graph view. Also in the view's title bar.                                         |
| **Strata: Filter Graph...**       | Keep the documents in the Graph view that match every word typed. **Strata: Clear Graph Filter** (the filled funnel) removes it.                 |
| **Strata: Select Deployment**     | Choose the deployment the Integrations and Policies views show. Also on the status bar.                                                          |
| **Strata: Refresh Integrations**  | Reload the Integrations view for the selected deployment.                                                                                        |
| **Strata: Refresh Policies**      | Reload the Policies view for the selected deployment.                                                                                            |
| **Strata: Check Policies**        | Run `strata policy check` for the selected deployment and record the results.                                                                    |
| **Strata: Update Solution Files** | Run `strata sln update`: refresh the JSON Schemas and the strata agent skill, and add any missing starter files. Asks before it writes anything. |

**Update Solution Files** always rewrites `.strata/`. It rewrites the strata agent skill
(`.claude/skills/strata/`) only while that file still has its "Generated by strata" line. It
creates missing `.vscode/`, `.github/` and `.claude/` starter files but never overwrites one that
exists. Every file it touches is listed in the **Strata** output channel.

## Settings

| Setting                 | Default    | Description                                                                                                       |
| ----------------------- | ---------- | ----------------------------------------------------------------------------------------------------------------- |
| `strata.cliPath`        | `"strata"` | The CLI to run. The default looks in the workspace `.venv`/`venv` first, then `PATH`. Example: `"uv run strata"`. |
| `strata.validateOnSave` | `true`     | Re-validate the whole solution whenever a YAML file is saved.                                                     |
| `strata.linkReferences` | `true`     | Make references links (Ctrl+click, F12, Shift+F12, F2), and reload the Graph view after a save so they match the file. |
| `strata.referenceCodeLens` | `false` | Show `N references` and **Reveal in Graph** above each document's `meta.name`.                                   |
| `strata.tokenHover`     | `true`     | Show a value token's value in each deployment on hover. Secrets are never shown.                                   |
| `strata.tokenCompletion` | `true`    | Complete token kinds after `${` and keys after `${var:` and the other kinds.                                       |
| `strata.quickFixes`     | `true`     | Offer the fixes `strata validate` gives in the light bulb.                                                         |

## Troubleshooting

<details>
<summary><b>The status bar shows an error next to <code>strata</code></b></summary>

The CLI could not be run. Hover the status bar item for the exact error. Usually:

- `strata` is not on `PATH` and there is no workspace `.venv`/`venv`: install it (see
  [Get started](#get-started)) or set `strata.cliPath`, for example `"uv run strata"`.
- `strata.cliPath` points at something that isn't the strata CLI: check the spelling.

</details>

<details>
<summary><b>The extension never starts</b></summary>

It starts when the opened folder contains a `strata.yaml`, at its root or in a subfolder. The CLI
itself also finds a `strata.yaml` in a *parent* folder, but VS Code only looks downward, so open
the folder that contains the manifest (or a parent of it).

</details>

<details>
<summary><b>The Graph view is empty</b></summary>

- Run **Strata: Refresh Graph**. The view doesn't refresh by itself yet.
- The solution may have no cross-document references yet. A lone provider that nothing uses
  produces an empty graph, which is correct.
- If `strata graph edges` fails, a notification explains why. If only `strata graph unreferenced`
  fails, the **Unreferenced** group is left out.

</details>

<details>
<summary><b>Validation results look stale</b></summary>

Saves are debounced by 300 ms and each one validates the whole solution, so when several files are
saved together only the last result is shown, and it covers all of them. Run
**Strata: Validate Solution** to check immediately.

</details>

<details>
<summary><b>No autocomplete in YAML files</b></summary>

- Install the [YAML extension](https://marketplace.visualstudio.com/items?itemName=redhat.vscode-yaml).
- Run **Strata: Update Solution Files** to export the schemas to `.strata/schemas/`.
- Check that `.vscode/settings.json` maps `.strata/schemas/strata.json` under `yaml.schemas`.
  `strata sln init` adds that mapping; older solutions may need it added by hand.

</details>

## Feedback and contributing

- **Bugs and ideas:** [GitHub Issues](https://github.com/huybrechtsxyz/strata/issues)
- **What's new:** [Changelog](https://github.com/huybrechtsxyz/strata/blob/main/src/vscode/CHANGELOG.md)
- **Build it yourself:** [Development guide](https://github.com/huybrechtsxyz/strata/blob/main/src/vscode/DEVELOPMENT.md)
- **How strata works:** [Documentation](https://github.com/huybrechtsxyz/strata/tree/main/docs)

## License

[AGPL-3.0-or-later](https://github.com/huybrechtsxyz/strata/blob/main/LICENSE). Strata for VS Code
is part of the [strata](https://github.com/huybrechtsxyz/strata) project.
