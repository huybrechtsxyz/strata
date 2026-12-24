/**
 * graphViewProvider.ts — "Graph" tree view: the solution's documents, grouped as the view's Group by says and
 * limited to what Show and the filter say (docs/design/graph-command.md, The VS Code Graph view), each expanding
 * to the references it makes; the documents nothing uses; and Find, a pick list of every document that reveals the
 * one chosen.
 *
 * From one `strata graph nodes --edges` (CLI 2.17); from an older CLI, `strata graph edges`, `strata graph
 * unreferenced`, `strata deploy list` and, while Show is All documents, `strata graph nodes`, run at the same time;
 * all `--output json`.
 *
 * Deliberately a thin renderer. Everything about *what* references what —
 * including whether a reference resolves, how it was found (`via`) and which
 * documents nothing uses — is computed once, server-side, by
 * `graph_controller.build_reference_graph()` and `cleanup_candidates()`; this
 * provider only groups the results (graphTree.ts) and draws them. Re-deriving any of that
 * client-side (re-parsing YAML, re-walking reference fields) would be exactly
 * the drift v1's own `dependencyGraphProvider.ts` was replaced for — see that
 * CLI's CHANGELOG entry on the diagram preview pane.
 */

import * as path from 'path';
import * as vscode from 'vscode';
import {
    GraphEdge,
    GraphEdgeVia,
    GraphNodesData,
    Envelope,
    StrataCLIError,
    StrataCLINotFoundError,
    StrataClient,
    UnreferencedRow,
} from '../strataClient';
import {
    buildTree,
    DocumentInfo,
    DocumentNode,
    documentsOf,
    documentKey,
    documentNameLine,
    filterWords,
    findDocumentNode,
    GroupNode,
    Grouping,
    GROUPING_LABELS,
    LinkNode,
    LoadedGraph,
    Show,
    SHOW_LABELS,
    showFor,
    TreeNode,
    unreferencedMatches,
} from './graphTree';
import { ReferenceIndex } from './referenceIndex';

export type GraphItem = UnreferencedGroupItem | UnreferencedItem | GroupItem | DocumentItem | LinkItem | EdgeItem;

/** How each `via` looks: an icon and colour, a short tag, and what it means. `reference` is the common case. */
const VIA_STYLE: Record<GraphEdgeVia, { icon: string; color?: string; tag?: string; meaning: string }> = {
    reference: { icon: 'arrow-right', meaning: 'a field that always names a document' },
    store: {
        icon: 'database',
        color: 'charts.blue',
        tag: 'store',
        meaning: "a `store: artifact` variable's value",
    },
    token: {
        icon: 'symbol-variable',
        color: 'charts.green',
        tag: 'token',
        meaning: 'an ${artifact:} or ${value:} token in a string',
    },
    pin: {
        icon: 'pinned',
        color: 'charts.purple',
        tag: 'pin',
        meaning: "a version document's pin (it pins what it names; it does not deploy it)",
    },
};

/** The CLI's own wording (`_REASONS` in graph_command.py); a reason this list lacks is shown as written. */
const REASON_TEXT: Record<string, string> = {
    unreferenced: 'reached by no deployment',
    base_unused: 'partial base nothing extends',
    version_unlisted: 'listed by no deployment',
    artifact_unreferenced: 'named by no document',
};

function fileUri(root: string | undefined, file: string): vscode.Uri {
    return vscode.Uri.file(root ? path.resolve(root, file) : file);
}

/** The "Unreferenced" group at the top of the view: what `strata graph unreferenced` lists. */
export class UnreferencedGroupItem extends vscode.TreeItem {
    constructor(
        public readonly rows: UnreferencedRow[],
        filtered: boolean,
    ) {
        super(
            'Unreferenced',
            rows.length
                ? filtered
                    ? vscode.TreeItemCollapsibleState.Expanded
                    : vscode.TreeItemCollapsibleState.Collapsed
                : vscode.TreeItemCollapsibleState.None,
        );
        // Another id while filtered, so VS Code takes the expanded state instead of the one it remembers.
        this.id = filtered ? 'unreferenced?filtered' : 'unreferenced';
        this.contextValue = 'strataGraphUnreferenced';
        this.iconPath = new vscode.ThemeIcon('trash');
        this.description = rows.length ? `${rows.length}` : 'every document is used';
        this.tooltip = 'Documents nothing uses: cleanup candidates (strata graph unreferenced)';
    }
}

export class UnreferencedItem extends vscode.TreeItem {
    constructor(
        public readonly row: UnreferencedRow,
        root: string | undefined,
    ) {
        super(`${row.kind}/${row.name}`, vscode.TreeItemCollapsibleState.None);
        this.id = `unreferenced:${row.kind}/${row.name}`;
        this.contextValue = 'strataGraphUnreferencedDocument';
        this.iconPath = new vscode.ThemeIcon('circle-slash');
        this.description = REASON_TEXT[row.reason] ?? row.reason;
        // `source_path` is absolute; an older CLI gave only an absolute `path`, which resolves to itself.
        this.resourceUri = fileUri(root, row.source_path ?? row.path);
        this.tooltip = `${this.description} — ${row.path}`;
        this.command = { command: 'vscode.open', title: 'Open', arguments: [this.resourceUri] };
    }
}

/** The icon of a group, by what it groups. */
const GROUP_ICON: Record<Grouping, string> = {
    tenant: 'organization',
    layers: 'layers',
    folder: 'folder',
    kind: 'symbol-class',
    flat: 'folder',
};

/**
 * A tenant, a folder or a kind; or Templates, Used by, or the trailing group of documents a grouping cannot place.
 * Expanded while a filter is on, so what matched is in sight.
 */
export class GroupItem extends vscode.TreeItem {
    constructor(
        public readonly node: GroupNode,
        grouping: Grouping,
        filtered: boolean,
    ) {
        super(node.label, filtered ? vscode.TreeItemCollapsibleState.Expanded : vscode.TreeItemCollapsibleState.Collapsed);
        // Another id while filtered, so VS Code takes the expanded state instead of the one it remembers.
        this.id = filtered ? `${node.id}?filtered` : node.id;
        this.contextValue = `strataGraphGroup;${node.role}`;
        this.tooltip = node.tooltip;
        if (node.role === 'templates') {
            this.iconPath = new vscode.ThemeIcon('files');
        } else if (node.role === 'usedBy') {
            this.iconPath = new vscode.ThemeIcon('references');
            this.description = `${countLinks(node)}`;
        } else if (node.role === 'shared') {
            this.iconPath = new vscode.ThemeIcon('git-merge');
        } else if (node.role === 'trailing') {
            this.iconPath = new vscode.ThemeIcon('question');
        } else {
            this.iconPath = new vscode.ThemeIcon(GROUP_ICON[grouping]);
        }
    }
}

function countLinks(node: GroupNode): number {
    return node.children.reduce((count, child) => count + (child.type === 'group' ? countLinks(child) : 1), 0);
}

/** A document: opens its file, and expands to the references it makes (and, for a template, to Used by). */
export class DocumentItem extends vscode.TreeItem {
    constructor(
        public readonly node: DocumentNode,
        root: string | undefined,
    ) {
        const { kind, name } = node.document;
        const expandable = node.edges.length > 0 || node.children.length > 0;
        super(
            documentKey(kind, name),
            expandable ? vscode.TreeItemCollapsibleState.Collapsed : vscode.TreeItemCollapsibleState.None,
        );
        this.id = node.id;
        this.contextValue = node.document.partial ? 'strataGraphDocument;template' : 'strataGraphDocument';
        this.iconPath = new vscode.ThemeIcon(node.document.partial ? 'file-symlink-file' : 'file-code');
        this.resourceUri = fileUri(root, node.document.sourcePath);
        this.command = { command: 'vscode.open', title: 'Open', arguments: [this.resourceUri] };
        this.tooltip = node.document.path;
    }
}

/** A deployment under a template's Used by: opens its file; its own references are under its place in the tree. */
export class LinkItem extends vscode.TreeItem {
    constructor(
        public readonly node: LinkNode,
        root: string | undefined,
    ) {
        super(documentKey(node.document.kind, node.document.name), vscode.TreeItemCollapsibleState.None);
        this.id = node.id;
        this.contextValue = 'strataGraphUsedBy';
        this.iconPath = new vscode.ThemeIcon('file-code');
        this.resourceUri = fileUri(root, node.document.sourcePath);
        this.command = { command: 'vscode.open', title: 'Open', arguments: [this.resourceUri] };
        this.tooltip = node.document.path;
    }
}

export class EdgeItem extends vscode.TreeItem {
    constructor(
        public readonly edge: GraphEdge,
        root: string | undefined,
        public readonly parentItem: DocumentItem,
        position: number,
    ) {
        super(`${edge.location} → ${edge.target_kind}/${edge.target_name}`, vscode.TreeItemCollapsibleState.None);
        this.id = `${parentItem.node.id}#${position}`;
        // Resolved, it carries Go to Referenced Document and Reveal Referenced Document.
        this.contextValue = edge.resolved ? 'strataGraphEdge;resolved' : 'strataGraphEdge';
        // An older CLI sends no `via`: every edge it drew was an annotated field.
        const style = VIA_STYLE[edge.via ?? 'reference'] ?? VIA_STYLE.reference;
        const found = `Found through ${style.meaning}.`;
        if (edge.resolved) {
            this.iconPath = new vscode.ThemeIcon(
                style.icon,
                style.color ? new vscode.ThemeColor(style.color) : undefined,
            );
            this.description = style.tag;
            this.tooltip = found;
        } else {
            this.iconPath = new vscode.ThemeIcon('warning', new vscode.ThemeColor('problemsWarningIcon.foreground'));
            this.description = style.tag ? `unresolved · ${style.tag}` : 'unresolved';
            this.tooltip = `'${edge.target_name}' does not match any ${edge.target_kind} document. ${found}`;
        }
        this.command = {
            command: 'strata.openGraphLocation',
            title: 'Open Reference Location',
            arguments: [fileUri(root, edge.source_path), edge.location],
        };
    }
}

const SHOW_KEY = 'strata.graph.show';
const GROUPING_KEY = 'strata.graph.groupBy';
/** The context key the title bar reads to show Filter or Clear Filter. */
const FILTERED_CONTEXT = 'strata.graphFiltered';

interface FindItem extends vscode.QuickPickItem {
    document: DocumentInfo;
}

export class GraphViewProvider implements vscode.TreeDataProvider<GraphItem>, vscode.Disposable {
    private readonly _onDidChangeTreeData = new vscode.EventEmitter<GraphItem | undefined>();
    readonly onDidChangeTreeData = this._onDidChangeTreeData.event;

    private _client: StrataClient | undefined;
    private _view: vscode.TreeView<GraphItem> | undefined;
    private _loaded: LoadedGraph = { root: undefined, edges: [], deployments: undefined, nodes: undefined };
    /** `undefined` when the CLI could not list them: the group is left out rather than read as "none". */
    private _unreferenced: UnreferencedRow[] | undefined;
    /** The references the last load placed, for the editor's links (`referenceNavigation.ts`); none before a load. */
    private _references: ReferenceIndex | undefined;
    private readonly _onDidLoadReferences = new vscode.EventEmitter<void>();
    /** A load set the reference index again (or cleared it): the editor's lenses and links follow it. */
    readonly onDidLoadReferences = this._onDidLoadReferences.event;
    private _tree: TreeNode[] = [];
    private readonly _items = new Map<TreeNode, GraphItem>();
    /** The filter as typed; `''` for none. Not kept across a reload (D5). */
    private _filter = '';
    /** Whether the CLI answers `graph nodes --edges` (2.17); `undefined` until the first refresh asks. */
    private _oneCall: boolean | undefined;
    /** The version of the CLI that did not; another version on a later refresh asks again (an upgrade). */
    private _oneCallRefusedBy: string | undefined;

    constructor(private readonly _state: vscode.Memento) { }

    setClient(client: StrataClient): void {
        this._client = client;
        this._oneCall = undefined;
        this._oneCallRefusedBy = undefined;
    }

    /** The tree view, for its description (what Show and Group by are set to). */
    setView(view: vscode.TreeView<GraphItem>): void {
        this._view = view;
        this._describe();
    }

    get show(): Show {
        const value = this._state.get<string>(SHOW_KEY);
        return value !== undefined && value in SHOW_LABELS ? (value as Show) : 'deployments';
    }

    /**
     * The grouping in use: the one chosen, except Layers while the CLI gives no layers (then Tenant). None chosen:
     * Layers when the solution declares path conventions, else Tenant (no layers to group by).
     */
    get grouping(): Grouping {
        const value = this._state.get<string>(GROUPING_KEY);
        if (value === undefined || !(value in GROUPING_LABELS)) return this._hasConventions ? 'layers' : 'tenant';
        const chosen = value as Grouping;
        return chosen === 'layers' && !this._hasLayers ? 'tenant' : chosen;
    }

    /** Whether the loaded data gives layers: from a CLI 2.17 or later. */
    private get _hasLayers(): boolean {
        return this._loaded.conventions !== undefined;
    }

    /** Whether the loaded data gives layers and the solution declares at least one path convention. */
    private get _hasConventions(): boolean {
        return (this._loaded.conventions?.length ?? 0) > 0;
    }

    /**
     * Re-run the CLI and redraw. The calls run at the same time: each one pays strata's start-up, which is most of
     * its cost on a large solution (docs/design/graph-command.md, The VS Code Graph view).
     */
    async refresh(): Promise<void> {
        if (!this._client) return;
        const client = this._client;
        // Whether this refresh falls back only because the one call's answer was too large for one read: the CLI
        // supports it, so the fallback below does not count as a refusal.
        let tooLarge = false;
        if (this._oneCall !== false) {
            try {
                const view = await client.graphView();
                if (view === 'tooLarge') {
                    tooLarge = true;
                } else {
                    this._oneCall = view !== 'unsupported';
                    if (view !== 'unsupported') {
                        this._loadView(view);
                        this._rebuild();
                        return;
                    }
                }
            } catch (err) {
                this._failed(err);
                return;
            }
        }
        const [edges, unreferenced, deployments, nodes] = await Promise.allSettled([
            client.graph(),
            client.unreferenced(),
            client.deploymentList(),
            // Every document: for All documents, and again once Find needed it, so Find stays quick.
            this.show === 'all' || this._loaded.nodes !== undefined ? client.nodes() : Promise.resolve(undefined),
        ]);
        if (edges.status === 'fulfilled') {
            // An upgraded CLI answers with another version than the one that refused the one call: ask it again.
            const version = edges.value.version;
            if (tooLarge) {
                // Not refused: the next refresh asks the one call again.
            } else if (this._oneCallRefusedBy === undefined) {
                this._oneCallRefusedBy = version;
            } else if (version !== this._oneCallRefusedBy) {
                this._oneCall = undefined;
                this._oneCallRefusedBy = undefined;
                return this.refresh();
            }
            this._loaded = {
                root: edges.value.context.root,
                edges: edges.value.data.edges ?? [],
                deployments: deployments.status === 'fulfilled' ? deployments.value.data?.deployments : undefined,
                nodes: nodes.status === 'fulfilled' ? nodes.value?.data?.nodes : undefined,
            };
            // An older CLI: no spans, so no links; the index still answers Find All References with nothing.
            this._references = new ReferenceIndex(this._loaded.edges, this._loaded.nodes ?? []);
            this._onDidLoadReferences.fire();
            this._unreferenced =
                unreferenced.status === 'fulfilled' && unreferenced.value.ok
                    ? (unreferenced.value.data?.unreferenced ?? undefined)
                    : undefined;
        } else {
            this._failed(edges.reason);
            return;
        }
        this._rebuild();
    }

    /** The references the last refresh loaded, with their places in the files when the CLI gave them. */
    get references(): ReferenceIndex | undefined {
        return this._references;
    }

    /** What one `graph nodes --edges` gave: the documents with their grouping values, the edges, and Unreferenced. */
    private _loadView(view: Envelope<GraphNodesData>): void {
        const nodes = view.data?.nodes ?? [];
        this._references = new ReferenceIndex(view.data?.edges ?? [], nodes);
        this._onDidLoadReferences.fire();
        this._loaded = {
            root: view.context.root,
            edges: view.data?.edges ?? [],
            deployments: undefined,
            nodes,
            conventions: view.data?.conventions ?? [],
        };
        // The rows give the reason `graph unreferenced` would; a failed run gives none, so the group is left out.
        this._unreferenced = view.ok
            ? nodes
                  .filter((row) => row.unreferenced)
                  .map((row) => ({
                      kind: row.kind,
                      name: row.name,
                      path: row.path,
                      source_path: row.source_path,
                      reason: row.unreferenced as string,
                  }))
            : undefined;
    }

    /** The CLI could not be run, or failed with no answer: an empty view and a warning saying why. */
    private _failed(err: unknown): void {
        this._loaded = { root: undefined, edges: [], deployments: undefined, nodes: undefined };
        this._unreferenced = undefined;
        this._references = undefined;
        this._onDidLoadReferences.fire();
        const message =
            err instanceof StrataCLINotFoundError
                ? err.message
                : err instanceof StrataCLIError
                    ? (err.stderr || err.message)
                    : String(err);
        void vscode.window.showWarningMessage(`Strata: graph failed to run — ${message}`);
        this._rebuild();
    }

    /** Group by: a pick list of the groupings, the current one marked; Layers says when the CLI cannot give it. */
    async chooseGrouping(): Promise<void> {
        const current = this.grouping;
        const unavailable = (grouping: Grouping): boolean => grouping === 'layers' && !this._hasLayers;
        const picked = await vscode.window.showQuickPick(
            (Object.keys(GROUPING_LABELS) as Grouping[]).map((grouping) => ({
                label: `${grouping === current ? '$(check)' : '$(blank)'} ${GROUPING_LABELS[grouping]}`,
                description: unavailable(grouping) ? 'needs strata 2.17' : undefined,
                grouping,
            })),
            { title: 'Strata Graph: Group by', placeHolder: `Grouped by ${GROUPING_LABELS[current]}` },
        );
        if (!picked || picked.grouping === current) return;
        if (unavailable(picked.grouping)) {
            void vscode.window.showInformationMessage(
                'Strata: grouping by layers needs strata 2.17 or later, which gives each document the segments of its ' +
                    'path convention (spec.paths). Upgrade the CLI, then refresh the Graph view.',
            );
            return;
        }
        await this._state.update(GROUPING_KEY, picked.grouping);
        this._rebuild();
    }

    /** Show: a pick list of what the tree holds, the current choice marked. All documents may need one call. */
    async chooseShow(): Promise<void> {
        const current = this.show;
        const picked = await vscode.window.showQuickPick(
            (Object.keys(SHOW_LABELS) as Show[]).map((show) => ({
                label: `${show === current ? '$(check)' : '$(blank)'} ${SHOW_LABELS[show]}`,
                show,
            })),
            { title: 'Strata Graph: Show', placeHolder: `Showing ${SHOW_LABELS[current]}` },
        );
        if (!picked || picked.show === current) return;
        await this._state.update(SHOW_KEY, picked.show);
        if (picked.show === 'all') await this._loadNodes();
        this._rebuild();
    }

    /**
     * Find: a pick list of every document, whatever Show says, matched on `kind/name`, path and tenant. The one
     * chosen is revealed and selected in the tree; Show is switched (and the filter cleared) when they hide it. The
     * button on an item opens its file instead.
     */
    async find(): Promise<void> {
        const pick = vscode.window.createQuickPick<FindItem>();
        pick.title = 'Strata Graph: Find Document';
        pick.placeholder = 'Type part of a name, a path, a tenant or a layer (ring: prd)';
        pick.matchOnDescription = true;
        pick.matchOnDetail = true;
        const open: vscode.QuickInputButton = { iconPath: new vscode.ThemeIcon('go-to-file'), tooltip: 'Open File' };
        const fill = (): void => {
            pick.items = documentsOf(this._loaded, this._unreferenced, 'all')
                .sort((a, b) => documentKey(a.kind, a.name).localeCompare(documentKey(b.kind, b.name)))
                .map((document) => ({
                    label: documentKey(document.kind, document.name),
                    description: document.path,
                    // Matched too: the tenant and, from strata 2.17, the layer segments (`ring: prd`).
                    detail: [
                        document.tenant ? `tenant: ${document.tenant}` : '',
                        ...Object.entries(document.layers?.segments ?? {}).map(([segment, value]) => `${segment}: ${value}`),
                        document.partial ? 'template' : '',
                    ]
                        .filter((part) => part)
                        .join(' · ') || undefined,
                    buttons: [open],
                    document,
                }));
        };
        fill();
        if (this._loaded.nodes === undefined && this._loaded.root) {
            // The documents that name nothing are known only from `graph nodes`: list what is loaded meanwhile.
            pick.busy = true;
            void this._loadNodes().then(() => {
                pick.busy = false;
                fill();
            });
        }
        const chosen = await new Promise<{ document: DocumentInfo; openFile: boolean } | undefined>((resolve) => {
            pick.onDidAccept(() => {
                const [item] = pick.selectedItems;
                resolve(item ? { document: item.document, openFile: false } : undefined);
                pick.hide();
            });
            pick.onDidTriggerItemButton((event) => {
                resolve({ document: event.item.document, openFile: true });
                pick.hide();
            });
            pick.onDidHide(() => resolve(undefined));
            pick.show();
        });
        pick.dispose();
        if (!chosen) return;
        if (chosen.openFile) {
            await vscode.commands.executeCommand('vscode.open', fileUri(this._loaded.root, chosen.document.sourcePath));
            return;
        }
        await this._reveal(chosen.document);
    }

    /**
     * Go to Referenced Document, the button on a resolved reference: open the document it names, on its
     * `meta.name` line, as the row itself opens the field that names it.
     */
    async openTarget(item: EdgeItem): Promise<void> {
        const target = await this._target(item.edge);
        if (!target) return;
        const document = await vscode.workspace.openTextDocument(fileUri(this._loaded.root, target.sourcePath));
        const editor = await vscode.window.showTextDocument(document);
        const lines = Array.from({ length: document.lineCount }, (_, index) => document.lineAt(index).text);
        const line = documentNameLine(lines, target.kind, target.name);
        if (line < 0) return;
        const range = document.lineAt(line).range;
        editor.selection = new vscode.Selection(range.start, range.end);
        editor.revealRange(range, vscode.TextEditorRevealType.InCenter);
    }

    /** Reveal Referenced Document: select the document a reference names in the tree, as Find does. */
    async revealTarget(item: EdgeItem): Promise<void> {
        const target = await this._target(item.edge);
        if (target) await this._reveal(target);
    }

    /** Select the document `kind/name` in the tree, as Find does (the editor's Reveal in Graph lens). */
    async revealDocument(kind: string, name: string): Promise<void> {
        const document = await this._document(kind, name);
        if (document) await this._reveal(document);
    }

    /** Filter: keep the documents whose search text holds every word typed, with the groups above them. */
    async chooseFilter(): Promise<void> {
        const typed = await vscode.window.showInputBox({
            title: 'Strata Graph: Filter',
            prompt:
                'Words to match, all of them, case ignored: kind/name, path, tenant and, with strata 2.17, the tenants ' +
                'that use it, layer segments (ring:prd), tags and labels. Empty clears the filter.',
            placeHolder: 'contoso prd',
            value: this._filter,
        });
        if (typed === undefined) return;
        await this._setFilter(typed);
    }

    async clearFilter(): Promise<void> {
        await this._setFilter('');
    }

    getTreeItem(element: GraphItem): vscode.TreeItem {
        return element;
    }

    getChildren(element?: GraphItem): GraphItem[] {
        if (!element) {
            const top = this._tree.map((node) => this._itemOf(node));
            if (!this._unreferenced) return top;
            const words = filterWords(this._filter);
            const rows = this._unreferenced.filter((row) => unreferencedMatches(row, words));
            // While filtering, an Unreferenced group with no match is left out like any other group.
            if (words.length > 0 && rows.length === 0) return top;
            return [new UnreferencedGroupItem(rows, words.length > 0), ...top];
        }
        if (element instanceof UnreferencedGroupItem) {
            return element.rows.map((row) => new UnreferencedItem(row, this._loaded.root));
        }
        if (element instanceof GroupItem) {
            return element.node.children.map((node) => this._itemOf(node));
        }
        if (element instanceof DocumentItem) {
            const edges = element.node.edges.map((edge, position) => new EdgeItem(edge, this._loaded.root, element, position));
            return [...element.node.children.map((node) => this._itemOf(node)), ...edges];
        }
        return [];
    }

    getParent(element: GraphItem): GraphItem | undefined {
        if (element instanceof EdgeItem) return element.parentItem;
        if (element instanceof GroupItem || element instanceof DocumentItem || element instanceof LinkItem) {
            const parent = element.node.parent;
            return parent ? this._itemOf(parent) : undefined;
        }
        return undefined;
    }

    dispose(): void {
        this._onDidChangeTreeData.dispose();
        this._onDidLoadReferences.dispose();
    }

    private _itemOf(node: TreeNode): GraphItem {
        let item = this._items.get(node);
        if (!item) {
            item =
                node.type === 'group'
                    ? new GroupItem(node, this.grouping, this._filter.length > 0)
                    : node.type === 'document'
                        ? new DocumentItem(node, this._loaded.root)
                        : new LinkItem(node, this._loaded.root);
            this._items.set(node, item);
        }
        return item;
    }

    /** `graph nodes`, once: every document, also those that name nothing. A CLI without it leaves them out. */
    private async _loadNodes(): Promise<void> {
        if (this._loaded.nodes !== undefined || !this._client || !this._loaded.root) return;
        const nodes = await this._client.nodes().catch(() => undefined);
        this._loaded = { ...this._loaded, nodes: nodes?.data?.nodes };
    }

    private async _setFilter(filter: string): Promise<void> {
        this._filter = filter.trim();
        await vscode.commands.executeCommand('setContext', FILTERED_CONTEXT, this._filter.length > 0);
        this._rebuild();
    }

    /** The document `edge` names; `graph nodes` is loaded first when only it knows the document (one naming nothing). */
    private async _target(edge: GraphEdge): Promise<DocumentInfo | undefined> {
        return this._document(edge.target_kind, edge.target_name);
    }

    /** The document `kind/name`, loading `graph nodes` first when only it knows the document. */
    private async _document(kind: string, name: string): Promise<DocumentInfo | undefined> {
        const find = (): DocumentInfo | undefined =>
            documentsOf(this._loaded, this._unreferenced, 'all').find(
                (document) => document.kind === kind && document.name === name,
            );
        let target = find();
        if (!target) {
            await this._loadNodes();
            target = find();
        }
        if (!target) {
            void vscode.window.showWarningMessage(
                `Strata Graph: cannot tell which file holds ${documentKey(kind, name)}. ` +
                    'Refresh the view; a CLI before 2.16 lists only the documents that name something.',
            );
        }
        return target;
    }

    /** Reveal and select `document`: switch Show when it hides the document, and clear a filter that does. */
    private async _reveal(document: DocumentInfo): Promise<void> {
        const notes: string[] = [];
        const show = showFor(document, this.show);
        if (show !== this.show) {
            await this._state.update(SHOW_KEY, show);
            if (show === 'all') await this._loadNodes();
            notes.push(`Show is now ${SHOW_LABELS[show]}`);
        }
        this._rebuild();
        let node = findDocumentNode(this._tree, document.kind, document.name);
        if (!node && this._filter) {
            await this._setFilter('');
            notes.push('the filter is cleared');
            node = findDocumentNode(this._tree, document.kind, document.name);
        }
        if (notes.length > 0) {
            vscode.window.setStatusBarMessage(`Strata Graph: ${notes.join('; ')}, to show ${document.name}.`, 5000);
        }
        if (!node || !this._view) return;
        await this._view.reveal(this._itemOf(node), { select: true, focus: true, expand: false });
    }

    private _rebuild(): void {
        this._tree = buildTree({
            documents: documentsOf(this._loaded, this._unreferenced, this.show),
            edges: this._loaded.edges,
            show: this.show,
            grouping: this.grouping,
            filter: this._filter,
            conventions: this._loaded.conventions,
        });
        this._items.clear();
        this._describe();
        this._onDidChangeTreeData.fire(undefined);
    }

    private _describe(): void {
        if (!this._view) return;
        const parts = [SHOW_LABELS[this.show], GROUPING_LABELS[this.grouping]];
        if (this._filter) parts.push(`filter: ${this._filter}`);
        this._view.description = parts.join(' · ');
        const words = filterWords(this._filter);
        const none =
            words.length > 0 &&
            this._tree.length === 0 &&
            !(this._unreferenced ?? []).some((row) => unreferencedMatches(row, words));
        this._view.message = none ? `No document matches "${this._filter}".` : undefined;
    }
}
