/**
 * referenceIndex.ts — the solution's references by file and by target, for the editor's links, Go to Definition and
 * Find All References (docs/design/editor-language-features.md, "Reference navigation"). Built from what the Graph view loads with
 * `strata graph nodes --edges --spans`; no CLI call of its own.
 *
 * Imports nothing from VS Code, so `npm run test:unit` covers it with Node's own test runner. Ranges are 0-based, the
 * end exclusive, as VS Code's are; the CLI's spans are 1-based and converted here.
 */

import type { GraphEdge, GraphNodeRow, Span } from '../strataClient';

/** A 0-based range, the end exclusive, as `vscode.Range` takes it. */
export interface TextRange {
    line: number;
    character: number;
    endLine: number;
    endCharacter: number;
}

/** A document of the solution: where its file is and where its `meta.name` is in it. */
export interface Target {
    kind: string;
    name: string;
    /** Absolute. */
    sourcePath: string;
    /** Relative to the solution root, for a tooltip. */
    path: string;
    /** `undefined` when the CLI gave no `name_span` (the file does not write the name). */
    nameRange: TextRange | undefined;
}

/** One reference in a file, linked to the document it names. */
export interface Link {
    range: TextRange;
    target: Target;
    via: string;
}

/** One place that names a document: a file and a range in it. */
export interface Place {
    sourcePath: string;
    range: TextRange;
}

/** `kind/name`, the key a target is looked up by. */
function key(kind: string, name: string): string {
    return `${kind}/${name}`;
}

/** A file path compared as the file system does: separators unified, and on Windows (a drive letter) case ignored. */
export function pathKey(sourcePath: string): string {
    const unified = sourcePath.replace(/\\/g, '/');
    return /^[A-Za-z]:\//.test(unified) ? unified.toLowerCase() : unified;
}

/** A CLI span as a 0-based range. */
export function toRange(span: Span): TextRange {
    return {
        line: span.line - 1,
        character: span.column - 1,
        endLine: span.end_line - 1,
        endCharacter: span.end_column - 1,
    };
}

/** Whether `line:character` is inside `range`, its end included so a cursor just after a name still counts. */
export function contains(range: TextRange, line: number, character: number): boolean {
    if (line < range.line || line > range.endLine) return false;
    if (line === range.line && character < range.character) return false;
    if (line === range.endLine && character > range.endCharacter) return false;
    return true;
}

export class ReferenceIndex {
    /** Whether the CLI gave spans at all (2.20 or later, asked with `--spans`). */
    readonly hasSpans: boolean = false;
    private readonly _links = new Map<string, Link[]>();
    private readonly _references = new Map<string, Place[]>();
    private readonly _names = new Map<string, Target[]>();
    private readonly _targets = new Map<string, Target>();

    /**
     * Index `edges` and `nodes`. Only what the CLI placed counts: an edge without a `span`, or whose target is no
     * document (`resolved: false`), gives no link. `true` for `hasSpans` once any row carries a span key, so a caller
     * tells an older CLI (no keys at all) from a solution with nothing to link.
     */
    constructor(edges: readonly GraphEdge[], nodes: readonly GraphNodeRow[]) {
        for (const node of nodes) {
            const target: Target = {
                kind: node.kind,
                name: node.name,
                sourcePath: node.source_path,
                path: node.path,
                nameRange: node.name_span ? toRange(node.name_span) : undefined,
            };
            this._targets.set(key(node.kind, node.name), target);
            if (node.name_span !== undefined) this.hasSpans = true;
            if (target.nameRange) {
                const file = pathKey(node.source_path);
                this._names.set(file, [...(this._names.get(file) ?? []), target]);
            }
        }
        for (const names of this._names.values()) names.sort((a, b) => a.nameRange!.line - b.nameRange!.line);
        for (const edge of edges) {
            if (edge.span !== undefined) this.hasSpans = true;
            if (!edge.span || !edge.resolved) continue;
            const target = this._targets.get(key(edge.target_kind, edge.target_name));
            if (!target) continue;
            const range = toRange(edge.span);
            const file = pathKey(edge.source_path);
            this._links.set(file, [...(this._links.get(file) ?? []), { range, target, via: edge.via ?? 'reference' }]);
            const targetKey = key(edge.target_kind, edge.target_name);
            this._references.set(targetKey, [
                ...(this._references.get(targetKey) ?? []),
                { sourcePath: edge.source_path, range },
            ]);
        }
    }

    /** Whether the file holds any document the index knows. */
    knows(sourcePath: string): boolean {
        const file = pathKey(sourcePath);
        return this._links.has(file) || this._names.has(file);
    }

    /** Every link in a file, in the order the CLI listed the edges. */
    linksIn(sourcePath: string): readonly Link[] {
        return this._links.get(pathKey(sourcePath)) ?? [];
    }

    /** The link at a position, or `undefined`. */
    linkAt(sourcePath: string, line: number, character: number): Link | undefined {
        return this.linksIn(sourcePath).find((link) => contains(link.range, line, character));
    }

    /** The document `kind/name`, or `undefined`. */
    target(kind: string, name: string): Target | undefined {
        return this._targets.get(key(kind, name));
    }

    /**
     * The document of a file a line belongs to. `separators` are the 0-based lines of the file's `---` document
     * markers, which the caller reads from the open text: a line belongs to the document between the markers around
     * it. Without a name in that stretch (or without markers), the nearest name at or above the line, else the first.
     */
    documentAt(sourcePath: string, line: number, separators: readonly number[] = []): Target | undefined {
        const names = this._names.get(pathKey(sourcePath)) ?? [];
        const segment = (at: number): number => separators.filter((separator) => separator <= at).length;
        const same = names.find((target) => segment(target.nameRange!.line) === segment(line));
        if (same) return same;
        let found: Target | undefined = names[0];
        for (const target of names) {
            if (target.nameRange!.line <= line) found = target;
            else break;
        }
        return found;
    }

    /** The documents of a file whose `meta.name` the CLI placed, top to bottom. */
    namesIn(sourcePath: string): readonly Target[] {
        return this._names.get(pathKey(sourcePath)) ?? [];
    }

    /** Every place that names `kind/name`, in the order the CLI listed the edges. */
    referencesTo(kind: string, name: string): readonly Place[] {
        return this._references.get(key(kind, name)) ?? [];
    }
}
