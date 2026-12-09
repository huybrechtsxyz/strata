# Explore the reference graph

Strata documents point at each other by kind and name: a deployment names its workspace, a
workspace names its providers and modules, and so on. The **Graph** view (Strata icon in the
Activity Bar) shows every one of those links.

- Your deployments, grouped by the layers of your path conventions (hub, spoke, ring), or by tenant
  when the solution declares none; the templates they extend in a group of their own, each listing
  the deployments that use it
- **Group by** (title bar) groups by layers, by tenant, by folder or kind, or lists them flat; **Show** switches
  to every document, or leaves the templates out
- **Find** (the search icon) picks any document by name, path or tenant and reveals it; **Filter**
  (the funnel) keeps the documents matching every word you type, `contoso prd` for instance
- Expand a document to see each reference it makes: the field, and the document it points to
- References that don't resolve are flagged **unresolved**
- A reference found in a `store: artifact` variable, a `${...}` token or a version pin is tagged
  `store`, `token` or `pin`; the others are fields that always name a document
- The **Unreferenced** group lists the documents nothing uses, and why: candidates to clean up
- Click a reference to jump to the exact field in the file; its buttons go to the document it names
  instead, in its file or in the tree

Use it to answer "what breaks if I rename this?" before you rename it.

> **Tip:** the graph refreshes when you ask. Use the refresh icon in the view's title bar after
> larger edits.
