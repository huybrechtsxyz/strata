# How To: Find What Uses a Document Before You Change It

Documents name each other by kind and name, not by path. Before you rename, delete or change one, find every
document that names it, and what a deployment would stop getting. `strata graph` answers both without running
anything; it reads the solution's files only.

## 1. Find what names it

```text
$ strata graph edges --to artifact/example-api
workspace/main  (workspaces/main.yaml)
    spec.custom.api_image -> artifact/example-api  [token]
version/prd  (versions/prd.yaml)
    spec.pins.artifacts.example-api -> artifact/example-api  [pin]
environment/prd  (environments/prd.yaml)
    spec.variables.2.value -> artifact/example-api  [store]
```

Each line is one place to change: the document, the field (`spec.variables.2.value`) and how the name was found.
An untagged line is a field that always names a document; `[store]` is a `store: artifact` variable, `[token]` an
`${artifact:}` or `${value:}` token in a string, `[pin]` a version document's pin.

Give a kind alone (`--to artifact`) for every edge into any artifact, and `--via pin` (repeatable) to keep only one
kind of edge. `--depth 2` also shows what names those documents: the chain back to the deployments.

## 2. See what a deployment gets from it

```text
$ strata graph reach prd-contoso-deployment
```

lists every document the deployment deploys: its `extends` chain and tenant defaults resolved, and everything
their references reach. If the document you are changing is in the list, this deployment is affected. A version
pin or a `store: artifact` variable is not followed here: use step 1 for those.

To see the edges themselves, as written, with pins: `strata graph edges --from deployment/prd-contoso-deployment
--depth 3`.

## 3. Check before you delete

```text
$ strata graph nodes
  artifact/example-api            in   3  out   0  (artifacts/example-api.yaml)
  integration/terraform           in   0  out   0  (integrations/terraform.yaml)
```

`in` counts what names the document. `in 0` alone does not make it safe to delete: a deployment is a starting point
and is never named, and some kinds (`integration`, `attributeconfig`, `providerconfig`) are found by type, not by
name. `strata graph unreferenced` is the list of documents nothing uses, with the reason for each:

```text
$ strata graph unreferenced
  module/spare  reached by no deployment  (modules/spare.yaml)
```

## 4. Rename it everywhere

```text
$ strata graph rename artifact/example-api orders-api
```

lists every edit: the document's `meta.name`, each field naming it, the name inside `${value:}` and `${artifact:}`
tokens, and version pin keys. Nothing is written until you add `--write`. Comments and other text that happen to hold
the old name are listed as mentions, not changed. It refuses, writing nothing, when a reference has no place in a
file it could edit.

## In VS Code

With the strata extension, the same answers are in the editor: Shift+F12 anywhere in a document lists every place
that names it, F12 on a reference opens what it names, and F2 on a `meta.name` or a reference renames the document
(Shift+Enter previews, Ctrl+Z undoes). `strata.referenceCodeLens` shows the count above each document. See
[editor-language-features.md](../design/editor-language-features.md).

## For scripts and agents

Every subcommand takes `--path` (where the solution is) and `--output json`. Rows carry `path`, relative to the
solution root, which is the one to quote. Nothing here fails the run: a reference that does not resolve is listed
with `resolved: false`. `strata validate` is the pass/fail.

The design, with every rule: [graph-command.md](../design/graph-command.md).
