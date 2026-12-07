/**
 * graphViewProvider.ts — "Graph" tree view: the solution's documents, grouped as the view's Group by says and
 * limited to what Show says (docs/work/graph-view-grouping.md), each expanding to the references it makes; and the
 * documents nothing uses. From `strata graph edges`, `strata graph unreferenced`, `strata deploy list` and, while
 * Show is All documents, `strata graph nodes`, all `--output json` and run at the same time.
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
    StrataCLIError,
    StrataCLINotFoundError,
    StrataClient,
    UnreferencedRow,
} from '../strataClient';
import {
    buildTree,
    DocumentNode,
    documentsOf,
    documentKey,
    GroupNode,
    Grouping,
    GROUPING_LABELS,
    LinkNode,
    LoadedGraph,
    Show,
    SHOW_LABELS,
    TreeNode,
} from './graphTree';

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
    constructor(public readonly rows: UnreferencedRow[]) {
        super(
            'Unreferenced',
            rows.length ? vscode.TreeItemCollapsibleState.Collapsed : vscode.TreeItemCollapsibleState.None,
        );
        this.id = 'unreferenced';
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
    folder: 'folder',
    kind: 'symbol-class',
    flat: 'folder',
};

/** A tenant, a folder or a kind; or Templates, Used by, or the trailing group of documents a grouping cannot place. */
export class GroupItem extends vscode.TreeItem {
    constructor(
        public readonly node: GroupNode,
        grouping: Grouping,
    ) {
        super(node.label, vscode.TreeItemCollapsibleState.Collapsed);
        this.id = node.id;
        this.contextValue = `strataGraphGroup;${node.role}`;
        this.tooltip = node.tooltip;
        if (node.role === 'templates') {
            this.iconPath = new vscode.ThemeIcon('files');
        } else if (node.role === 'usedBy') {
            this.iconPath = new vscode.ThemeIcon('references');
            this.description = `${countLinks(node)}`;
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
        this.contextValue = 'strataGraphEdge';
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

export class GraphViewProvider implements vscode.TreeDataProvider<GraphItem>, vscode.Disposable {
    private readonly _onDidChangeTreeData = new vscode.EventEmitter<GraphItem | undefined>();
    readonly onDidChangeTreeData = this._onDidChangeTreeData.event;

    private _client: StrataClient | undefined;
    private _view: vscode.TreeView<GraphItem> | undefined;
    private _loaded: LoadedGraph = { root: undefined, edges: [], deployments: undefined, nodes: undefined };
    /** `undefined` when the CLI could not list them: the group is left out rather than read as "none". */
    private _unreferenced: UnreferencedRow[] | undefined;
    private _tree: TreeNode[] = [];
    private readonly _items = new Map<TreeNode, GraphItem>();

    constructor(private readonly _state: vscode.Memento) { }

    setClient(client: StrataClient): void {
        this._client = client;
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

    get grouping(): Grouping {
        const value = this._state.get<string>(GROUPING_KEY);
        return value !== undefined && value in GROUPING_LABELS ? (value as Grouping) : 'tenant';
    }

    /**
     * Re-run the CLI and redraw. The calls run at the same time: each one pays strata's start-up, which is most of
     * its cost on a large solution (docs/work/graph-view-grouping.md, D6).
     */
    async refresh(): Promise<void> {
        if (!this._client) return;
        const client = this._client;
        const [edges, unreferenced, deployments, nodes] = await Promise.allSettled([
            client.graph(),
            client.unreferenced(),
            client.deploymentList(),
            this.show === 'all' ? client.nodes() : Promise.resolve(undefined),
        ]);
        if (edges.status === 'fulfilled') {
            this._loaded = {
                root: edges.value.context.root,
                edges: edges.value.data.edges ?? [],
                deployments: deployments.status === 'fulfilled' ? deployments.value.data?.deployments : undefined,
                nodes: nodes.status === 'fulfilled' ? nodes.value?.data?.nodes : undefined,
            };
            this._unreferenced =
                unreferenced.status === 'fulfilled' && unreferenced.value.ok
                    ? (unreferenced.value.data?.unreferenced ?? undefined)
                    : undefined;
        } else {
            this._loaded = { root: undefined, edges: [], deployments: undefined, nodes: undefined };
            this._unreferenced = undefined;
            const err = edges.reason;
            const message =
                err instanceof StrataCLINotFoundError
                    ? err.message
                    : err instanceof StrataCLIError
                        ? (err.stderr || err.message)
                        : String(err);
            void vscode.window.showWarningMessage(`Strata: graph failed to run — ${message}`);
        }
        this._rebuild();
    }

    /** Group by: a pick list of the groupings, the current one marked. */
    async chooseGrouping(): Promise<void> {
        const current = this.grouping;
        const picked = await vscode.window.showQuickPick(
            (Object.keys(GROUPING_LABELS) as Grouping[]).map((grouping) => ({
                label: `${grouping === current ? '$(check)' : '$(blank)'} ${GROUPING_LABELS[grouping]}`,
                grouping,
            })),
            { title: 'Strata Graph: Group by', placeHolder: `Grouped by ${GROUPING_LABELS[current]}` },
        );
        if (!picked || picked.grouping === current) return;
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
        if (picked.show === 'all' && this._loaded.nodes === undefined && this._client && this._loaded.root) {
            const nodes = await this._client.nodes().catch(() => undefined);
            this._loaded = { ...this._loaded, nodes: nodes?.data?.nodes };
        }
        this._rebuild();
    }

    getTreeItem(element: GraphItem): vscode.TreeItem {
        return element;
    }

    getChildren(element?: GraphItem): GraphItem[] {
        if (!element) {
            const top = this._tree.map((node) => this._itemOf(node));
            return this._unreferenced ? [new UnreferencedGroupItem(this._unreferenced), ...top] : top;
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
    }

    private _itemOf(node: TreeNode): GraphItem {
        let item = this._items.get(node);
        if (!item) {
            item =
                node.type === 'group'
                    ? new GroupItem(node, this.grouping)
                    : node.type === 'document'
                        ? new DocumentItem(node, this._loaded.root)
                        : new LinkItem(node, this._loaded.root);
            this._items.set(node, item);
        }
        return item;
    }

    private _rebuild(): void {
        this._tree = buildTree({
            documents: documentsOf(this._loaded, this._unreferenced, this.show),
            edges: this._loaded.edges,
            show: this.show,
            grouping: this.grouping,
        });
        this._items.clear();
        this._describe();
        this._onDidChangeTreeData.fire(undefined);
    }

    private _describe(): void {
        if (this._view) this._view.description = `${SHOW_LABELS[this.show]} · ${GROUPING_LABELS[this.grouping]}`;
    }
}
