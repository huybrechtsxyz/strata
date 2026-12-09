/**
 * graphTree.ts — the Graph view's tree, built from what the CLI returned, the view's Show and Group by choices and
 * its filter (docs/design/graph-command.md, The VS Code Graph view).
 *
 * No `vscode` import, so it runs under `node --test` (src/test/graphTree.test.ts). The provider turns these nodes
 * into tree items; the edges under a document are drawn by the provider, not built here.
 */

import * as path from 'path';
import type {
    ConventionLevels,
    DeploymentRow,
    GraphEdge,
    GraphNodeRow,
    NodeLayers,
    UnreferencedRow,
} from '../strataClient';

/** Which documents the tree holds (D2). */
export type Show = 'deployments' | 'deploymentsWithoutTemplates' | 'all';

/** How the documents are grouped (D3). Layers needs a CLI that gives layer segments (2.17). */
export type Grouping = 'tenant' | 'layers' | 'folder' | 'kind' | 'flat';

export const SHOW_LABELS: Record<Show, string> = {
    deployments: 'Deployments',
    deploymentsWithoutTemplates: 'Deployments without templates',
    all: 'All documents',
};

export const GROUPING_LABELS: Record<Grouping, string> = {
    tenant: 'Tenant',
    layers: 'Layers',
    folder: 'Folder',
    kind: 'Kind',
    flat: 'Flat',
};

/** One document, as the loaded data describes it. */
export interface DocumentInfo {
    kind: string;
    name: string;
    /** Relative to the solution root, with `/` separators. */
    path: string;
    /** Absolute. */
    sourcePath: string;
    /** A deployment's resolved tenant, a tenant document's own name; `null` otherwise or when unknown. */
    tenant: string | null;
    /** A partial deployment: a template. */
    partial: boolean;
    /** The tenants of the deployments that reach it (CLI 2.17); `[]` when none or unknown. */
    tenants: string[];
    /** The layer segments its folder gives (CLI 2.17); `null` when none or unknown. */
    layers: NodeLayers | null;
    /** `meta.labels` and `meta.tags` (CLI 2.17), for the search text. */
    labels: Record<string, unknown> | null;
    tags: unknown[] | null;
}

/** A group: a tenant, a folder, a kind, or one of the fixed groups (Templates, Used by, the trailing group). */
export interface GroupNode {
    type: 'group';
    id: string;
    label: string;
    role: 'group' | 'templates' | 'usedBy' | 'shared' | 'trailing';
    tooltip?: string;
    children: TreeNode[];
    parent: GroupNode | DocumentNode | undefined;
}

/** A document of the tree. It expands to its edges (drawn by the provider) and, for a template, to Used by. */
export interface DocumentNode {
    type: 'document';
    id: string;
    document: DocumentInfo;
    edges: GraphEdge[];
    /** A template's Used by group; empty for any other document. */
    children: GroupNode[];
    parent: GroupNode | undefined;
}

/** A deployment under a template's Used by: a link to it, not a second copy of it (no edges, no expansion). */
export interface LinkNode {
    type: 'link';
    id: string;
    document: DocumentInfo;
    parent: GroupNode;
}

export type TreeNode = GroupNode | DocumentNode | LinkNode;

export interface TreeInput {
    documents: DocumentInfo[];
    edges: GraphEdge[];
    show: Show;
    grouping: Grouping;
    /** The view's filter as typed; empty or absent for none (D5). */
    filter?: string;
    /** The path conventions' segments, for the Layers levels' tooltips. */
    conventions?: ConventionLevels[];
}

const TRAILING_LABEL: Record<Grouping, string | undefined> = {
    tenant: 'No tenant',
    layers: 'Not in a layer',
    folder: undefined,
    kind: undefined,
    flat: undefined,
};

/** `kind/name`, the key every document and edge end is known by. */
export function documentKey(kind: string, name: string): string {
    return `${kind}/${name}`;
}

function byKindAndName(a: DocumentInfo, b: DocumentInfo): number {
    return documentKey(a.kind, a.name).localeCompare(documentKey(b.kind, b.name));
}

/** Whether `show` holds `document`. */
export function isShown(document: DocumentInfo, show: Show): boolean {
    if (show === 'all') return true;
    if (document.kind !== 'deployment') return false;
    return !(show === 'deploymentsWithoutTemplates' && document.partial);
}

/** The Show to switch to so that `document` is in the tree: `show` itself when it already is, else the nearest. */
export function showFor(document: DocumentInfo, show: Show): Show {
    if (isShown(document, show)) return show;
    return document.kind === 'deployment' ? 'deployments' : 'all';
}

/**
 * The text Find and the filter match a document on (D5): `kind/name`, its path, its tenant and the tenants that
 * reach it, its layer segments (`hub:zone-eu`), its tags and label values, and `template` for a template. Lower
 * case. Against a CLI before 2.17 only `kind/name`, path, tenant and `template` are known.
 */
export function searchText(document: DocumentInfo): string {
    const values = [documentKey(document.kind, document.name), document.path, document.tenant ?? ''];
    values.push(...document.tenants);
    for (const [segment, value] of Object.entries(document.layers?.segments ?? {})) values.push(`${segment}:${value}`);
    values.push(...(document.tags ?? []).map(valueText));
    values.push(...Object.values(document.labels ?? {}).map(valueText));
    if (document.partial) values.push('template');
    return values.join(' ').toLowerCase();
}

/** A tag or label value as text to match: a scalar as written, a list or mapping as its JSON (its keys and values,
 * not `[object Object]`). */
function valueText(value: unknown): string {
    return value !== null && typeof value === 'object' ? JSON.stringify(value) : String(value);
}

/** The words of a filter, lower case; `[]` for none. */
export function filterWords(filter: string | undefined): string[] {
    return (filter ?? '').toLowerCase().split(/\s+/).filter((word) => word.length > 0);
}

/** Whether `text` (a search text) holds every word. No words: everything matches. */
export function matchesWords(text: string, words: string[]): boolean {
    return words.every((word) => text.includes(word));
}

/** Whether an Unreferenced row is kept by the filter: on `kind/name` and its path, as a document is. */
export function unreferencedMatches(row: UnreferencedRow, words: string[]): boolean {
    return matchesWords(`${documentKey(row.kind, row.name)} ${row.path}`.toLowerCase(), words);
}

/** The node a found document is revealed at: its place in the grouping, or under Templates. */
export function findDocumentNode(nodes: TreeNode[], kind: string, name: string): DocumentNode | undefined {
    const id = `doc:${documentKey(kind, name)}`;
    const found = allNodes(nodes).find((node) => node.id === id);
    return found?.type === 'document' ? found : undefined;
}

/** The documents Show keeps, split into templates and the rest. */
function selectDocuments(documents: DocumentInfo[], show: Show): { templates: DocumentInfo[]; others: DocumentInfo[] } {
    const shown = documents.filter((document) => isShown(document, show));
    const templates = shown.filter((document) => document.kind === 'deployment' && document.partial);
    const others = shown.filter((document) => !(document.kind === 'deployment' && document.partial));
    return { templates, others };
}

/** A document several tenants reach, under Tenant: in the Shared group, not under each. */
const SHARED = 'shared';

/** The label of a Layers level: the segment and its value, `hub: zone-eu`. */
function layerLabel(segment: string, value: string): string {
    return `${segment}: ${value}`;
}

/** The key of a segment's description: the convention and the segment, as two conventions may share a name. */
function segmentKey(convention: string, segment: string): string {
    return `${convention}\u0000${segment}`;
}

/**
 * A Layers level's tooltip: its segment's description in the conventions the documents under it follow; several
 * different ones joined, none when no convention describes it.
 */
function levelTooltip(conventions: Set<string>, label: string, descriptions: Map<string, string>): string | undefined {
    const segment = label.split(': ')[0];
    const found = new Set<string>();
    for (const convention of [...conventions].sort()) {
        const description = descriptions.get(segmentKey(convention, segment));
        if (description) found.add(description);
    }
    return found.size > 0 ? [...found].join(' / ') : undefined;
}

/**
 * The group a document belongs in for `grouping`, outermost first; `[]` for none (Flat, or the root folder);
 * `undefined` for the trailing group; `SHARED` for the Shared group. Under Tenant, a document without a tenant of
 * its own goes under the one tenant that reaches it, or Shared when several do (D3).
 */
function groupPath(document: DocumentInfo, grouping: Grouping): string[] | undefined | typeof SHARED {
    switch (grouping) {
        case 'tenant':
            if (document.tenant) return [document.tenant];
            if (document.tenants.length === 1) return [document.tenants[0]];
            return document.tenants.length > 1 ? SHARED : undefined;
        case 'layers': {
            const segments = Object.entries(document.layers?.segments ?? {});
            return segments.length > 0 ? segments.map(([segment, value]) => layerLabel(segment, value)) : undefined;
        }
        case 'kind':
            return [document.kind];
        case 'folder': {
            const parts = document.path.split('/');
            return parts.slice(0, -1).filter((part) => part.length > 0);
        }
        case 'flat':
            return [];
    }
}

type Leaf = (document: DocumentInfo, parent: GroupNode | undefined) => TreeNode;

/**
 * Group `documents` under `parent` by `grouping`: groups sorted by label, then the documents at this level, then the
 * trailing group ("No tenant") for the ones the grouping cannot place. Ids are `prefix` plus the group path, so the
 * same group has the same id in every build.
 */
function groupDocuments(
    documents: DocumentInfo[],
    grouping: Grouping,
    prefix: string,
    parent: GroupNode | undefined,
    leaf: Leaf,
    descriptions: Map<string, string> = new Map(),
): TreeNode[] {
    interface Branch {
        groups: Map<string, Branch>;
        documents: DocumentInfo[];
        /** The path conventions of the documents at or below it, for a Layers level's tooltip. */
        conventions: Set<string>;
    }
    const newBranch = (): Branch => ({ groups: new Map(), documents: [], conventions: new Set() });
    const root: Branch = newBranch();
    const unplaced: DocumentInfo[] = [];
    const shared: DocumentInfo[] = [];
    for (const document of documents) {
        const path = groupPath(document, grouping);
        if (path === undefined) {
            unplaced.push(document);
            continue;
        }
        if (path === SHARED) {
            shared.push(document);
            continue;
        }
        let branch = root;
        for (const part of path) {
            if (!branch.groups.has(part)) branch.groups.set(part, newBranch());
            branch = branch.groups.get(part)!;
            if (document.layers) branch.conventions.add(document.layers.follows);
        }
        branch.documents.push(document);
    }

    const build = (branch: Branch, path: string[], owner: GroupNode | undefined): TreeNode[] => {
        const nodes: TreeNode[] = [];
        for (const [label, child] of [...branch.groups.entries()].sort(([a], [b]) => a.localeCompare(b))) {
            // A folder holding only one folder is shown as one, `deploy/hubs/zone-eu`, as the Explorer does.
            let names = [label];
            let target = child;
            if (grouping === 'folder') {
                while (target.documents.length === 0 && target.groups.size === 1) {
                    const [[nextLabel, next]] = [...target.groups.entries()];
                    names = [...names, nextLabel];
                    target = next;
                }
            }
            const groupPathParts = [...path, ...names];
            const group: GroupNode = {
                type: 'group',
                id: `${prefix}${groupPathParts.join('/')}`,
                label: names.join('/'),
                role: 'group',
                // A Layers level: what its segment means, as the conventions of the documents under it describe it.
                tooltip: grouping === 'layers' ? levelTooltip(child.conventions, label, descriptions) : undefined,
                children: [],
                parent: owner,
            };
            group.children = build(target, groupPathParts, group);
            nodes.push(group);
        }
        for (const document of [...branch.documents].sort(byKindAndName)) nodes.push(leaf(document, owner));
        return nodes;
    };

    const nodes = build(root, [], parent);
    if (shared.length > 0) {
        const group: GroupNode = {
            type: 'group',
            id: `${prefix}~shared`,
            label: 'Shared',
            role: 'shared',
            tooltip: 'Documents the deployments of several tenants use',
            children: [],
            parent,
        };
        group.children = [...shared].sort(byKindAndName).map((document) => leaf(document, group));
        nodes.push(group);
    }
    const trailing = TRAILING_LABEL[grouping];
    if (unplaced.length > 0 && trailing) {
        const group: GroupNode = {
            type: 'group',
            id: `${prefix}~trailing`,
            label: trailing,
            role: 'trailing',
            children: [],
            parent,
        };
        group.children = [...unplaced].sort(byKindAndName).map((document) => leaf(document, group));
        nodes.push(group);
    }
    return nodes;
}

/**
 * The tree: the Templates group (when there are templates to show), then the other documents grouped. Each
 * template expands to Used by: the deployments that `extends` it, grouped as the view is.
 *
 * With a filter, a document is kept when its search text holds every word, with the groups above it. A template is
 * also kept when one of the deployments that extend it matches; its Used by then lists only those (filter `contoso`:
 * the templates contoso's deployments use, each with contoso's deployments under Used by).
 */
export function buildTree(input: TreeInput): TreeNode[] {
    const edgesBySource = new Map<string, GraphEdge[]>();
    for (const edge of input.edges) {
        const key = documentKey(edge.source_kind, edge.source_name);
        if (!edgesBySource.has(key)) edgesBySource.set(key, []);
        edgesBySource.get(key)!.push(edge);
    }
    const byKey = new Map(input.documents.map((document) => [documentKey(document.kind, document.name), document]));

    const documentNode = (document: DocumentInfo, parent: GroupNode | undefined): DocumentNode => ({
        type: 'document',
        id: `doc:${documentKey(document.kind, document.name)}`,
        document,
        edges: edgesBySource.get(documentKey(document.kind, document.name)) ?? [],
        children: [],
        parent,
    });

    const descriptions = new Map<string, string>();
    for (const convention of input.conventions ?? []) {
        for (const segment of convention.segments) {
            if (segment.description) descriptions.set(segmentKey(convention.name, segment.name), segment.description);
        }
    }
    const words = filterWords(input.filter);
    const matches = (document: DocumentInfo): boolean => matchesWords(searchText(document), words);
    const usersOf = (template: DocumentInfo): DocumentInfo[] =>
        input.edges
            .filter(
                (edge) =>
                    edge.source_kind === 'deployment' &&
                    edge.location === 'spec.extends' &&
                    edge.target_kind === 'deployment' &&
                    edge.target_name === template.name,
            )
            .map((edge) => byKey.get(documentKey(edge.source_kind, edge.source_name)))
            .filter((user): user is DocumentInfo => user !== undefined);

    const selected = selectDocuments(input.documents, input.show);
    const others = selected.others.filter(matches);
    const templates = selected.templates
        .map((template) => {
            const users = usersOf(template);
            return { template, users: matches(template) ? users : users.filter(matches) };
        })
        .filter(({ template, users }) => matches(template) || users.length > 0);
    const nodes: TreeNode[] = [];

    if (templates.length > 0) {
        const group: GroupNode = {
            type: 'group',
            id: 'templates',
            label: 'Templates',
            role: 'templates',
            tooltip: 'Partial deployments the others extend. Each is shown once; Used by lists what extends it.',
            children: [],
            parent: undefined,
        };
        group.children = [...templates]
            .sort((a, b) => byKindAndName(a.template, b.template))
            .map(({ template, users }) => {
                const node = documentNode(template, group);
                if (users.length > 0) {
                    const usedBy: GroupNode = {
                        type: 'group',
                        id: `usedby:${template.name}`,
                        label: 'Used by',
                        role: 'usedBy',
                        tooltip: `The deployments that extend ${template.name}`,
                        children: [],
                        parent: node,
                    };
                    const link: Leaf = (user, parent) => ({
                        type: 'link',
                        id: `usedby:${template.name}:${documentKey(user.kind, user.name)}`,
                        document: user,
                        parent: parent ?? usedBy,
                    });
                    usedBy.children = groupDocuments(
                        users,
                        input.grouping,
                        `usedby:${template.name}:group:`,
                        usedBy,
                        link,
                        descriptions,
                    );
                    node.children = [usedBy];
                }
                return node;
            });
        nodes.push(group);
    }

    nodes.push(
        ...groupDocuments(others, input.grouping, `group:${input.grouping}:`, undefined, documentNode, descriptions),
    );
    return nodes;
}

/** Every node of `nodes` and below, depth first: for finding a node by id and for tests. */
export function allNodes(nodes: TreeNode[]): TreeNode[] {
    const found: TreeNode[] = [];
    const visit = (node: TreeNode): void => {
        found.push(node);
        if (node.type !== 'link') node.children.forEach(visit);
    };
    nodes.forEach(visit);
    return found;
}

/** What the CLI returned on the last refresh; Show and Group by rebuild the tree from it without a call. */
export interface LoadedGraph {
    root: string | undefined;
    edges: GraphEdge[];
    deployments: DeploymentRow[] | undefined;
    /** `undefined` until Show is All documents, or from a CLI without `graph nodes`. */
    nodes: GraphNodeRow[] | undefined;
    /** The path conventions' segments; `undefined` from a CLI before 2.17, which gives no layers. */
    conventions?: ConventionLevels[];
}

/** `file` relative to `root`, with `/` separators, as the CLI's `path` fields are. */
function relativeTo(root: string | undefined, file: string): string {
    const relative = root ? path.relative(root, file) : file;
    return relative.split(path.sep).join('/');
}

/** A tenant value still holding a parameter (`${param:...}`) names no tenant yet. */
function tenantOf(value: string | null | undefined): string | null {
    return value && !value.includes('${') ? value : null;
}

/**
 * The documents the tree is built from. Deployments come from the edges (every deployment names its workspace) and
 * from `deploy list`, which gives their tenant and whether they are templates. With All documents, every document
 * from `graph nodes`; from a CLI without it (before 2.16), the documents that name something and the unreferenced
 * ones, which is what that CLI can tell.
 */
export function documentsOf(loaded: LoadedGraph, unreferenced: UnreferencedRow[] | undefined, show: Show): DocumentInfo[] {
    const documents = new Map<string, DocumentInfo>();
    const add = (kind: string, name: string, relative: string | undefined, absolute: string): void => {
        const key = documentKey(kind, name);
        if (documents.has(key)) return;
        documents.set(key, {
            kind,
            name,
            path: relative ?? relativeTo(loaded.root, absolute),
            sourcePath: absolute,
            tenant: kind === 'tenant' ? name : null,
            partial: false,
            tenants: [],
            layers: null,
            labels: null,
            tags: null,
        });
    };
    for (const edge of loaded.edges) {
        if (show === 'all' || edge.source_kind === 'deployment') {
            add(edge.source_kind, edge.source_name, edge.path, edge.source_path);
        }
    }
    for (const row of loaded.deployments ?? []) add('deployment', row.name, undefined, row.source);
    // Every deployment from `graph nodes` too: from 2.17 it replaces `deploy list`, and a template may name nothing.
    for (const row of loaded.nodes ?? []) {
        if (row.kind === 'deployment') add(row.kind, row.name, row.path, row.source_path);
    }
    if (show === 'all') {
        for (const row of loaded.nodes ?? []) add(row.kind, row.name, row.path, row.source_path);
        // An older CLI's `path` here was absolute; `source_path` is absent from it.
        for (const row of unreferenced ?? []) add(row.kind, row.name, undefined, row.source_path ?? row.path);
    }
    for (const row of loaded.deployments ?? []) {
        const document = documents.get(documentKey('deployment', row.name));
        if (document) {
            document.tenant = tenantOf(row.tenant);
            document.partial = row.partial;
        }
    }
    // A CLI from 2.17 gives every document's grouping values in `graph nodes`; an older one leaves them out.
    for (const row of loaded.nodes ?? []) {
        const document = documents.get(documentKey(row.kind, row.name));
        if (!document || row.tenants === undefined) continue;
        document.tenant = tenantOf(row.tenant);
        document.tenants = row.tenants;
        // `partial` is any base as written; only a partial deployment is a template here.
        document.partial = row.kind === 'deployment' && (row.partial ?? document.partial);
        document.layers = row.layers ?? null;
        document.labels = row.labels ?? null;
        document.tags = row.tags ?? null;
    }
    return [...documents.values()];
}

/** A scalar as YAML writes it on one line: quotes and a trailing comment taken off. */
function scalar(text: string): string {
    const value = text.replace(/\s+#.*$/, '').trim();
    return /^(['"]).*\1$/.test(value) ? value.slice(1, -1) : value;
}

/**
 * The line of the `meta.name` that names the document `kind/name` in a file's `lines`, which may hold several
 * documents (`---`); `-1` when none does. Best effort, not a parser: it reads the top-level `kind:` and the `name:`
 * indented under the top-level `meta:` of each document. A document whose kind it cannot read still counts when its
 * name matches and no document of the right kind does.
 */
export function documentNameLine(lines: readonly string[], kind: string, name: string): number {
    let fallback = -1;
    let documentKind: string | undefined;
    let nameLine = -1;
    let inMeta = false;
    /** The indentation of `meta:`'s own keys, from the first of them; a deeper `name:` is not `meta.name`. */
    let metaIndent = -1;
    const settle = (): number | undefined => {
        if (nameLine < 0) return undefined;
        if (documentKind?.toLowerCase() === kind.toLowerCase()) return nameLine;
        if (documentKind === undefined && fallback < 0) fallback = nameLine;
        return undefined;
    };
    for (let index = 0; index < lines.length; index++) {
        const line = lines[index];
        if (/^(---|\.\.\.)\s*(#.*)?$/.test(line)) {
            const found = settle();
            if (found !== undefined) return found;
            documentKind = undefined;
            nameLine = -1;
            inMeta = false;
            continue;
        }
        if (/^\s*(#.*)?$/.test(line)) continue;
        if (/^\S/.test(line)) {
            inMeta = /^meta\s*:\s*(#.*)?$/.test(line);
            metaIndent = -1;
            const kindMatch = /^kind\s*:(.*)$/.exec(line);
            if (kindMatch) documentKind = scalar(kindMatch[1]);
            continue;
        }
        if (!inMeta || nameLine >= 0) continue;
        const indent = line.length - line.trimStart().length;
        if (metaIndent < 0) metaIndent = indent;
        const nameMatch = indent === metaIndent ? /^\s+name\s*:(.*)$/.exec(line) : null;
        if (nameMatch && scalar(nameMatch[1]) === name) nameLine = index;
    }
    return settle() ?? fallback;
}
