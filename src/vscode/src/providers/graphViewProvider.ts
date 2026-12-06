/**
 * graphViewProvider.ts — "Graph" tree view: every cross-document reference
 * in the solution, from `strata graph edges --output json`, and the documents
 * nothing uses, from `strata graph unreferenced --output json`.
 *
 * Deliberately a thin renderer. Everything about *what* references what —
 * including whether a reference resolves, how it was found (`via`) and which
 * documents nothing uses — is computed once, server-side, by
 * `graph_controller.build_reference_graph()` and `cleanup_candidates()`; this
 * provider only groups the results and draws them. Re-deriving any of that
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

export type GraphItem = UnreferencedGroupItem | UnreferencedItem | DocumentItem | EdgeItem;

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
        this.contextValue = 'strataGraphUnreferencedDocument';
        this.iconPath = new vscode.ThemeIcon('circle-slash');
        this.description = REASON_TEXT[row.reason] ?? row.reason;
        // `source_path` is absolute; an older CLI gave only an absolute `path`, which resolves to itself.
        this.resourceUri = fileUri(root, row.source_path ?? row.path);
        this.tooltip = `${this.description} — ${row.path}`;
        this.command = { command: 'vscode.open', title: 'Open', arguments: [this.resourceUri] };
    }
}

export class DocumentItem extends vscode.TreeItem {
    constructor(
        public readonly key: string,
        public readonly edges: GraphEdge[],
        root: string | undefined,
    ) {
        super(key, vscode.TreeItemCollapsibleState.Collapsed);
        this.contextValue = 'strataGraphDocument';
        this.iconPath = new vscode.ThemeIcon('file-code');
        const sourcePath = edges[0]?.source_path;
        if (sourcePath) {
            this.resourceUri = fileUri(root, sourcePath);
            this.command = { command: 'vscode.open', title: 'Open', arguments: [this.resourceUri] };
            this.tooltip = this.resourceUri.fsPath;
        }
    }
}

export class EdgeItem extends vscode.TreeItem {
    constructor(
        public readonly edge: GraphEdge,
        root: string | undefined,
    ) {
        super(`${edge.location} → ${edge.target_kind}/${edge.target_name}`, vscode.TreeItemCollapsibleState.None);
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

export class GraphViewProvider implements vscode.TreeDataProvider<GraphItem>, vscode.Disposable {
    private readonly _onDidChangeTreeData = new vscode.EventEmitter<GraphItem | undefined>();
    readonly onDidChangeTreeData = this._onDidChangeTreeData.event;

    private _client: StrataClient | undefined;
    private _edges: GraphEdge[] = [];
    /** `undefined` when the CLI could not list them: the group is left out rather than read as "none". */
    private _unreferenced: UnreferencedRow[] | undefined;
    private _root: string | undefined;

    setClient(client: StrataClient): void {
        this._client = client;
    }

    /** Re-run `strata graph edges` and `strata graph unreferenced`, and refresh the view. */
    async refresh(): Promise<void> {
        if (!this._client) return;
        try {
            const envelope = await this._client.graph();
            this._edges = envelope.data.edges ?? [];
            this._root = envelope.context.root;
        } catch (err) {
            this._edges = [];
            this._root = undefined;
            const message =
                err instanceof StrataCLINotFoundError
                    ? err.message
                    : err instanceof StrataCLIError
                        ? (err.stderr || err.message)
                        : String(err);
            void vscode.window.showWarningMessage(`Strata: graph failed to run — ${message}`);
        }
        this._unreferenced = this._root !== undefined ? await this._loadUnreferenced() : undefined;
        this._onDidChangeTreeData.fire(undefined);
    }

    getTreeItem(element: GraphItem): vscode.TreeItem {
        return element;
    }

    getChildren(element?: GraphItem): GraphItem[] {
        if (!element) {
            const documents = this._groupedBySource().map(([key, edges]) => new DocumentItem(key, edges, this._root));
            return this._unreferenced ? [new UnreferencedGroupItem(this._unreferenced), ...documents] : documents;
        }
        if (element instanceof UnreferencedGroupItem) {
            return element.rows.map((row) => new UnreferencedItem(row, this._root));
        }
        if (element instanceof DocumentItem) {
            return element.edges.map((edge) => new EdgeItem(edge, this._root));
        }
        return [];
    }

    dispose(): void {
        this._onDidChangeTreeData.dispose();
    }

    /**
     * The cleanup candidates, or `undefined` when they could not be listed (a CLI without the command, a run that
     * failed). The edges are the view's main content: a failure here is not worth a notification of its own.
     */
    private async _loadUnreferenced(): Promise<UnreferencedRow[] | undefined> {
        try {
            const envelope = await this._client!.unreferenced();
            return envelope.ok ? (envelope.data?.unreferenced ?? undefined) : undefined;
        } catch {
            return undefined;
        }
    }

    private _groupedBySource(): [string, GraphEdge[]][] {
        const bySource = new Map<string, GraphEdge[]>();
        for (const edge of this._edges) {
            const key = `${edge.source_kind}/${edge.source_name}`;
            if (!bySource.has(key)) bySource.set(key, []);
            bySource.get(key)!.push(edge);
        }
        return [...bySource.entries()].sort(([a], [b]) => a.localeCompare(b));
    }
}
