/**
 * tokenIndex.ts — what each value token can name, per deployment, for the editor's hover and completion
 * (docs/design/editor-language-features.md, "Token hover and completion"). Built from `strata values tokens --spans`.
 *
 * Imports nothing from VS Code, so `npm run test:unit` covers it with Node's own test runner. The token under the
 * cursor is found in the line's text, so hover and completion work in unsaved text: only the values come from the
 * saved solution. Columns are 0-based, the end exclusive, as VS Code's are.
 */

import type { TokenRow } from '../strataClient';
import { toRange, type TextRange } from './referenceIndex';

/** The token kinds, in the order completion offers them, each with one line of help. */
export const TOKEN_KINDS: ReadonlyArray<{ kind: string; help: string }> = [
    { kind: 'var', help: 'A variable an environment declares.' },
    { kind: 'secret', help: 'A secret an environment declares; resolved at run time, never shown.' },
    { kind: 'feature', help: 'A feature flag an environment declares.' },
    { kind: 'output', help: "A step's output, `STEP.KEY`, once the step has run." },
    { kind: 'deployment', help: 'A built-in of the deployment being run: name, tenant, kube_context, file...' },
    { kind: 'artifact', help: "An artifact's image as the deployment pins it, `NAME.FIELD`." },
    { kind: 'value', help: "Another document's field, `kind.name.path`." },
    { kind: 'param', help: "A parameter set's value, substituted when the deployment's chain is resolved." },
];

/** The kinds `values tokens` lists: the others get no hover or key completion from here. */
const LISTED = new Set(['var', 'secret', 'feature', 'output', 'deployment', 'artifact']);

const NOUNS: Record<string, string> = {
    var: 'variable',
    secret: 'secret',
    feature: 'feature flag',
    output: 'step output',
    deployment: 'deployment built-in',
    artifact: 'artifact image',
};

/** An escaped `$${...}` (a literal, never a token) or a token, in one pass so a token is never read out of an escape. */
const TOKEN_PATTERN = /\$\$\{[^}]*\}|\$\{([a-z]+):([A-Za-z0-9_.-]+)\}/g;

/** Past this many groups of deployments, the hover counts the rest instead of listing them. */
export const HOVER_GROUPS = 10;

/** A token in a line: `start` at its `$`, `end` just after its `}`. */
export interface TokenAt {
    kind: string;
    key: string;
    start: number;
    end: number;
}

/** What the text before the cursor asks completion for: a kind after `${`, or a key after `${kind:`. */
export type CompletionContext =
    | { what: 'kind'; prefix: string; start: number }
    | { what: 'key'; kind: string; prefix: string; start: number };

/** One completion: the text to insert, a short detail, and Markdown help. */
export interface Candidate {
    label: string;
    detail?: string;
    documentation?: string;
}

/** Where a row is declared: an absolute file and, when the CLI placed it, the range of the declaration. */
export interface Declaration {
    sourcePath: string;
    path: string;
    range: TextRange | undefined;
}

/** The token at `character` of `line`, its `$` and `}` included; `undefined` when there is none or it is escaped. */
export function tokenAt(line: string, character: number): TokenAt | undefined {
    TOKEN_PATTERN.lastIndex = 0;
    for (let match = TOKEN_PATTERN.exec(line); match; match = TOKEN_PATTERN.exec(line)) {
        const start = match.index;
        const end = start + match[0].length;
        if (character < start) return undefined;
        if (character <= end && match[1] !== undefined) {
            return { kind: match[1], key: match[2], start, end };
        }
    }
    return undefined;
}

/**
 * What completion is asked for, from the line's text up to the cursor: the last `${` not escaped and not closed. After
 * it, letters only is a kind being typed; `kind:` and key characters a key. Anything else (a space, a quote) is not a
 * token being typed.
 */
export function completionContext(before: string): CompletionContext | undefined {
    const open = before.lastIndexOf('${');
    if (open < 0 || (open > 0 && before[open - 1] === '$')) return undefined;
    const inner = before.slice(open + 2);
    if (inner.includes('}')) return undefined;
    const colon = inner.indexOf(':');
    if (colon < 0) {
        return /^[a-z]*$/.test(inner) ? { what: 'kind', prefix: inner, start: open + 2 } : undefined;
    }
    const kind = inner.slice(0, colon);
    const prefix = inner.slice(colon + 1);
    if (!/^[a-z]+$/.test(kind) || !/^[A-Za-z0-9_.-]*$/.test(prefix)) return undefined;
    return { what: 'key', kind, prefix, start: open + 2 + colon + 1 };
}

/** The kinds, for completion after `${`. */
export function kindCandidates(): Candidate[] {
    return TOKEN_KINDS.map(({ kind, help }) => ({ label: kind, detail: NOUNS[kind] ?? kind, documentation: help }));
}

/** Text for a Markdown table cell: pipes escaped, one line, at most 80 characters. */
function cell(text: string): string {
    const line = text.replace(/\r?\n/g, ' ');
    const short = line.length > 80 ? `${line.slice(0, 79)}…` : line;
    return short.replace(/\|/g, '\\|');
}

/** Inline code, falling back to plain text for a value holding a backtick. */
function code(text: string): string {
    return text.includes('`') ? cell(text) : `\`${cell(text)}\``;
}

/** What a row shows for its value: the value, else the store and what it is asked for, else a dash. */
export function shown(row: TokenRow): string {
    if (row.kind === 'output') return row.ref ? `step, provisioner ${code(row.ref)}` : 'step';
    if (row.value !== null) return code(row.value);
    if (row.ref !== null) return `${row.store ?? 'store'}: ${code(row.ref)}`;
    return row.store ? `${row.store}` : '—';
}

/** Deployments that resolve a token the same way: the same value from the same declaration. */
interface Group {
    deployments: string[];
    row: TokenRow;
}

export class TokenIndex {
    private readonly _rows = new Map<string, TokenRow[]>();
    private readonly _keys = new Map<string, string[]>();

    /**
     * @param rows `values tokens`' rows.
     * @param deployments The deployments they were listed for.
     * @param root The solution root, to make a relative `source.path` absolute.
     */
    constructor(
        rows: readonly TokenRow[],
        readonly deployments: readonly string[],
        private readonly _root: string,
    ) {
        for (const row of rows) {
            const token = `${row.kind}:${row.key}`;
            const list = this._rows.get(token);
            if (list) list.push(row);
            else this._rows.set(token, [row]);
            const keys = this._keys.get(row.kind) ?? [];
            if (!keys.includes(row.key)) keys.push(row.key);
            this._keys.set(row.kind, keys);
        }
        for (const keys of this._keys.values()) keys.sort();
    }

    /** Whether hover and completion have anything to say about tokens of `kind`. */
    lists(kind: string): boolean {
        return LISTED.has(kind);
    }

    /** Every deployment's row for `kind:key`, the `selected` deployment's first. */
    rowsFor(kind: string, key: string, selected?: string): TokenRow[] {
        const rows = [...(this._rows.get(`${kind}:${key}`) ?? [])];
        return rows.sort((a, b) => Number(b.deployment === selected) - Number(a.deployment === selected));
    }

    /** Where `row` is declared, or `undefined` when the CLI named no document. */
    declaration(row: TokenRow): Declaration | undefined {
        if (!row.source) return undefined;
        const path = row.source.path;
        const absolute = /^([A-Za-z]:)?[\\/]/.test(path) ? path : `${this._root.replace(/[\\/]+$/, '')}/${path}`;
        return { sourcePath: absolute, path, range: row.span ? toRange(row.span) : undefined };
    }

    /** The keys of `kind` any deployment can resolve, for completion after `${kind:`. */
    keyCandidates(kind: string, selected?: string): Candidate[] {
        if (!this.lists(kind)) return [];
        return (this._keys.get(kind) ?? []).map((key) => {
            const rows = this.rowsFor(kind, key, selected);
            const own = rows.find((row) => row.deployment === selected);
            const detail = own
                ? `${shown(own).replace(/`/g, '')} (${own.deployment})`
                : `in ${rows.length} of ${this.deployments.length} deployments`;
            const description = rows.find((row) => row.description)?.description ?? undefined;
            return { label: key, detail, documentation: description };
        });
    }

    /**
     * The hover for `kind:key`: what it is, then its value per group of deployments with the declaration, the
     * `selected` deployment's group first, and the deployments that cannot resolve it. `link` makes a declaration a
     * Markdown link target (a URI); `undefined` for a kind `values tokens` does not list.
     */
    hover(kind: string, key: string, link: (declaration: Declaration) => string, selected?: string): string | undefined {
        if (!this.lists(kind)) return undefined;
        const title = `**\`\${${kind}:${key}}\`** ${NOUNS[kind] ?? kind}`;
        // `${output:STEP.KEY}`: the rows are per step.
        const step = kind === 'output' ? key.split('.')[0] : undefined;
        const rows = this.rowsFor(kind, step ?? key, selected);
        if (rows.length === 0) {
            const what = step !== undefined ? `no deployment's workspace has a step \`${step}\`` : `no deployment declares \`${key}\``;
            return `${title}\n\n${what}.`;
        }
        const lines = [title];
        const description = rows.find((row) => row.description)?.description;
        if (description) lines.push('', description);
        if (kind === 'output') lines.push('', 'Its output keys exist once the step has run.');
        lines.push('', '| Deployments | Value | Declared in |', '| --- | --- | --- |');
        const groups = this._groups(rows);
        for (const group of groups.slice(0, HOVER_GROUPS)) {
            const names = group.deployments.map((name) => (name === selected ? `**${name}**` : name)).join(', ');
            const declaration = this.declaration(group.row);
            const where = declaration
                ? `[${cell(declaration.path)}${declaration.range ? `:${declaration.range.line + 1}` : ''}](${link(declaration)})`
                : '—';
            lines.push(`| ${names} | ${shown(group.row)} | ${where} |`);
        }
        if (groups.length > HOVER_GROUPS) {
            const rest = groups.slice(HOVER_GROUPS).reduce((count, group) => count + group.deployments.length, 0);
            lines.push('', `…and ${rest} more deployments.`);
        }
        const missing = this.deployments.filter((name) => !rows.some((row) => row.deployment === name));
        if (missing.length > 0) lines.push('', `Not resolved for: ${missing.join(', ')}.`);
        return lines.join('\n');
    }

    /** `rows` grouped by what they show and where it is declared, in the order of their first row. */
    private _groups(rows: TokenRow[]): Group[] {
        const groups = new Map<string, Group>();
        for (const row of rows) {
            const key = JSON.stringify([shown(row), row.source?.path ?? null, row.span?.line ?? null]);
            const group = groups.get(key);
            if (group) group.deployments.push(row.deployment);
            else groups.set(key, { deployments: [row.deployment], row });
        }
        return [...groups.values()];
    }
}
