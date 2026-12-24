/**
 * tokenAssist.ts — hover and completion for value tokens (docs/design/editor-language-features.md, "Token hover and completion"):
 *
 * - Hover (`strata.tokenHover`): on `${var:REGION}`, its value per deployment and the file that declares it, the
 *   selected deployment first.
 * - Completion (`strata.tokenCompletion`): the kinds after `${`, and after `${var:`, `${secret:`, `${feature:`,
 *   `${deployment:`, `${artifact:` and `${output:` what each can name.
 *
 * The values come from `strata values tokens --spans` (`TokenIndex`), asked on the first hover or completion and
 * again after a save. The token itself is read from the line, so unsaved text is served too. A failed load keeps the
 * last answer: a typo elsewhere in the solution does not take the hover away.
 */

import * as vscode from 'vscode';
import { StrataClient } from '../strataClient';
import { completionContext, Declaration, kindCandidates, TokenIndex, tokenAt } from './tokenIndex';

/** The setting that turns the hover on. */
export const HOVER_SETTING = 'tokenHover';

/** The setting that turns the completion on. */
export const COMPLETION_SETTING = 'tokenCompletion';

/** The token kinds whose key holds a second part completion cannot offer yet: `${output:STEP.` waits for a run. */
const STEP_KINDS = new Set(['output']);

function setting(name: string): boolean {
    return vscode.workspace.getConfiguration('strata').get<boolean>(name, true);
}

/** A declaration as a link target: its file, at the declaration's line and column when placed. */
function declarationUri(declaration: Declaration): string {
    const uri = vscode.Uri.file(declaration.sourcePath);
    const range = declaration.range;
    return (range ? uri.with({ fragment: `L${range.line + 1},${range.character + 1}` }) : uri).toString();
}

export class TokenAssist implements vscode.HoverProvider, vscode.CompletionItemProvider, vscode.Disposable {
    private _index: TokenIndex | undefined;
    private _loading: Promise<TokenIndex | undefined> | undefined;
    /** Whether the CLI answered at all once: no refresh after a save until something asked. */
    private _asked = false;
    private _timer: ReturnType<typeof setTimeout> | undefined;
    /** A save came while a load was running: that load read the files before it, so load once more after. */
    private _again = false;
    private readonly _subscriptions: vscode.Disposable[] = [];

    constructor(
        private readonly _client: StrataClient,
        private readonly _root: string,
        private readonly _selected: () => string | undefined,
    ) { }

    /** Register the providers for YAML files on disk, and the refresh after a save. */
    register(): vscode.Disposable {
        const selector: vscode.DocumentSelector = { scheme: 'file', language: 'yaml' };
        this._subscriptions.push(
            vscode.languages.registerHoverProvider(selector, this),
            vscode.languages.registerCompletionItemProvider(selector, this, '{', ':'),
            vscode.workspace.onDidSaveTextDocument((document) => this._saved(document)),
        );
        return this;
    }

    provideHover(document: vscode.TextDocument, position: vscode.Position): vscode.ProviderResult<vscode.Hover> {
        if (!setting(HOVER_SETTING)) return undefined;
        const token = tokenAt(document.lineAt(position.line).text, position.character);
        if (!token) return undefined;
        return this._load().then((index) => {
            const text = index?.hover(token.kind, token.key, declarationUri, this._selected());
            if (!text) return undefined;
            const range = new vscode.Range(position.line, token.start, position.line, token.end);
            return new vscode.Hover(new vscode.MarkdownString(text), range);
        });
    }

    provideCompletionItems(
        document: vscode.TextDocument,
        position: vscode.Position,
    ): vscode.ProviderResult<vscode.CompletionItem[]> {
        if (!setting(COMPLETION_SETTING)) return undefined;
        const line = document.lineAt(position.line).text;
        const context = completionContext(line.slice(0, position.character));
        if (!context) return undefined;
        const range = new vscode.Range(position.line, context.start, position.line, position.character);
        const closed = line[position.character] === '}';
        if (context.what === 'kind') {
            return kindCandidates().map((candidate) => {
                const item = new vscode.CompletionItem(candidate.label, vscode.CompletionItemKind.Keyword);
                item.detail = candidate.detail;
                item.documentation = candidate.documentation ? new vscode.MarkdownString(candidate.documentation) : undefined;
                item.insertText = `${candidate.label}:`;
                item.range = range;
                item.command = { title: 'Suggest', command: 'editor.action.triggerSuggest' };
                return item;
            });
        }
        return this._load().then((index) => {
            if (!index) return undefined;
            const step = STEP_KINDS.has(context.kind);
            // Past `${output:STEP.` the keys are known only after a run.
            if (step && context.prefix.includes('.')) return undefined;
            return index.keyCandidates(context.kind, this._selected()).map((candidate) => {
                const item = new vscode.CompletionItem(
                    candidate.label,
                    step ? vscode.CompletionItemKind.Function : vscode.CompletionItemKind.Variable,
                );
                item.detail = candidate.detail;
                item.documentation = candidate.documentation ? new vscode.MarkdownString(candidate.documentation) : undefined;
                item.insertText = step ? `${candidate.label}.` : closed ? candidate.label : `${candidate.label}}`;
                item.range = range;
                return item;
            });
        });
    }

    /** The index, loading it when nothing has asked yet; the last one when a load fails. */
    private _load(): Promise<TokenIndex | undefined> {
        if (this._index) return Promise.resolve(this._index);
        return this._refresh();
    }

    private _refresh(): Promise<TokenIndex | undefined> {
        if (this._loading) return this._loading;
        this._asked = true;
        this._loading = this._client
            .valueTokens()
            .then((envelope) => {
                if (envelope === 'unsupported' || !envelope.ok) return this._index;
                this._index = new TokenIndex(envelope.data.tokens, envelope.data.deployments, envelope.context.root ?? this._root);
                return this._index;
            })
            .catch(() => this._index)
            .finally(() => {
                this._loading = undefined;
                if (this._again) {
                    this._again = false;
                    void this._refresh();
                }
            });
        return this._loading;
    }

    /** A YAML file was saved: load again once saves stop for a second, if anything has asked before. */
    private _saved(document: vscode.TextDocument): void {
        if (!this._asked || document.uri.scheme !== 'file' || !/\.ya?ml$/i.test(document.uri.fsPath)) return;
        if (this._timer) clearTimeout(this._timer);
        this._timer = setTimeout(() => {
            this._timer = undefined;
            if (this._loading) this._again = true;
            else void this._refresh();
        }, 1000);
    }

    dispose(): void {
        if (this._timer) clearTimeout(this._timer);
        for (const subscription of this._subscriptions) subscription.dispose();
    }
}
