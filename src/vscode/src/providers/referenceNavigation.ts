/**
 * referenceNavigation.ts — references as links in the editor (docs/design/editor-language-features.md, "Reference navigation"):
 *
 * - Document links: every reference the CLI placed is underlined; Ctrl+click opens the document it names at its
 *   `meta.name`.
 * - Go to Definition (F12) and Peek Definition (Alt+F12) on a reference.
 * - Find All References (Shift+F12): on a reference, every place that names the same document; elsewhere in a
 *   document, every place that names that document.
 * - CodeLens (`strata.referenceCodeLens`, off by default): `N references` above each document's `meta.name` when
 *   something names it, and `Reveal in Graph`.
 *
 * The spans come from `strata graph nodes --edges --spans`, which the Graph view loads (`ReferenceIndex`). They
 * describe the file as saved, so a document with unsaved changes gets no links and no definitions: they would point
 * at the wrong text. A save refreshes the index (`strata.linkReferences`).
 */

import * as vscode from 'vscode';
import { contains, Link, pathKey, ReferenceIndex, Target, TextRange } from './referenceIndex';

/** The setting that turns the links on, and the refresh after a save with them. */
export const LINK_SETTING = 'linkReferences';

/** The setting that shows the reference counts above each document. */
export const LENS_SETTING = 'referenceCodeLens';

/** The command a `Reveal in Graph` lens runs, with the document's kind and name. */
export const REVEAL_COMMAND = 'strata.revealDocumentInGraph';

function range(text: TextRange): vscode.Range {
    return new vscode.Range(text.line, text.character, text.endLine, text.endCharacter);
}

/** Where a target opens: its `meta.name`, or the top of its file when the CLI could not place the name. */
function targetRange(target: Target): vscode.Range {
    return target.nameRange ? range(target.nameRange) : new vscode.Range(0, 0, 0, 0);
}

/** The 0-based lines of the `---` markers that separate the documents of a file. */
function separators(document: vscode.TextDocument): number[] {
    const lines: number[] = [];
    for (let line = 0; line < document.lineCount; line++) {
        if (/^---(\s|$)/.test(document.lineAt(line).text)) lines.push(line);
    }
    return lines;
}

export class ReferenceNavigation
    implements vscode.DocumentLinkProvider, vscode.DefinitionProvider, vscode.ReferenceProvider, vscode.CodeLensProvider {
    /** Files saved since the index was built: their spans describe the old text until the next refresh. */
    private readonly _stale = new Set<string>();
    private readonly _onDidChangeCodeLenses = new vscode.EventEmitter<void>();
    readonly onDidChangeCodeLenses = this._onDidChangeCodeLenses.event;

    constructor(private readonly _index: () => ReferenceIndex | undefined) { }

    /** The index was loaded again: the lenses follow it. */
    indexChanged(): void {
        this._onDidChangeCodeLenses.fire();
    }

    /** A file was saved: no links in it until the index is built again. */
    markStale(sourcePath: string): void {
        this._stale.add(pathKey(sourcePath));
        this._onDidChangeCodeLenses.fire();
    }

    /** The index was built again from the files as saved. */
    clearStale(): void {
        this._stale.clear();
        // The load's own event came while the saved files were still marked: ask for their lenses again.
        this._onDidChangeCodeLenses.fire();
    }

    /** Register the three providers for YAML files on disk. */
    register(): vscode.Disposable {
        const selector: vscode.DocumentSelector = { scheme: 'file', language: 'yaml' };
        return vscode.Disposable.from(
            vscode.languages.registerDocumentLinkProvider(selector, this),
            vscode.languages.registerDefinitionProvider(selector, this),
            vscode.languages.registerReferenceProvider(selector, this),
            vscode.languages.registerCodeLensProvider(selector, this),
            vscode.workspace.onDidChangeConfiguration((event) => {
                if (event.affectsConfiguration(`strata.${LENS_SETTING}`) || event.affectsConfiguration(`strata.${LINK_SETTING}`)) {
                    this._onDidChangeCodeLenses.fire();
                }
            }),
            this._onDidChangeCodeLenses,
        );
    }

    /** The index, when the setting is on and the document matches the file it was built from. */
    private _for(document: vscode.TextDocument): ReferenceIndex | undefined {
        if (!vscode.workspace.getConfiguration('strata').get<boolean>(LINK_SETTING, true)) return undefined;
        const index = this._index();
        return index && index.knows(document.uri.fsPath) ? index : undefined;
    }

    /** Whether the document's text may differ from what the index placed: unsaved changes, or saved since. */
    private _changed(document: vscode.TextDocument): boolean {
        return document.isDirty || this._stale.has(pathKey(document.uri.fsPath));
    }

    /**
     * The document F2 renames at `position`: on a reference, the document it names; on a `meta.name`, that
     * document. With the range of the name under the cursor. `'changed'` for a file whose text the index no longer
     * describes; `undefined` anywhere else, or with the links turned off.
     */
    renameTarget(
        document: vscode.TextDocument,
        position: vscode.Position,
    ): { target: Target; range: TextRange } | 'changed' | undefined {
        const index = this._for(document);
        if (!index) return undefined;
        if (this._changed(document)) return 'changed';
        const file = document.uri.fsPath;
        const link = index.linkAt(file, position.line, position.character);
        if (link) return { target: link.target, range: link.range };
        const own = index
            .namesIn(file)
            .find((target) => target.nameRange && contains(target.nameRange, position.line, position.character));
        return own?.nameRange ? { target: own, range: own.nameRange } : undefined;
    }

    provideDocumentLinks(document: vscode.TextDocument): vscode.DocumentLink[] {
        const index = this._for(document);
        if (!index || this._changed(document)) return [];
        return index.linksIn(document.uri.fsPath).map((link) => this._documentLink(link));
    }

    private _documentLink(link: Link): vscode.DocumentLink {
        const target = link.target;
        const line = (target.nameRange?.line ?? 0) + 1;
        const uri = vscode.Uri.file(target.sourcePath).with({ fragment: `L${line}` });
        const documentLink = new vscode.DocumentLink(range(link.range), uri);
        documentLink.tooltip = `Open ${target.kind}/${target.name} (${target.path})`;
        return documentLink;
    }

    provideDefinition(document: vscode.TextDocument, position: vscode.Position): vscode.LocationLink[] | undefined {
        const index = this._for(document);
        if (!index || this._changed(document)) return undefined;
        const link = index.linkAt(document.uri.fsPath, position.line, position.character);
        if (!link) return undefined;
        const target = targetRange(link.target);
        return [
            {
                originSelectionRange: range(link.range),
                targetUri: vscode.Uri.file(link.target.sourcePath),
                targetRange: target,
                targetSelectionRange: target,
            },
        ];
    }

    provideReferences(
        document: vscode.TextDocument,
        position: vscode.Position,
        context: vscode.ReferenceContext,
    ): vscode.Location[] | undefined {
        const index = this._for(document);
        if (!index) return undefined;
        const file = document.uri.fsPath;
        // On a reference (in a saved file), its target; anywhere else, the document the cursor is in.
        const link = this._changed(document) ? undefined : index.linkAt(file, position.line, position.character);
        const target = link?.target ?? index.documentAt(file, position.line, separators(document));
        if (!target) return undefined;
        const places = index
            .referencesTo(target.kind, target.name)
            .map((place) => new vscode.Location(vscode.Uri.file(place.sourcePath), range(place.range)));
        if (context.includeDeclaration && target.nameRange) {
            places.unshift(new vscode.Location(vscode.Uri.file(target.sourcePath), range(target.nameRange)));
        }
        return places;
    }

    provideCodeLenses(document: vscode.TextDocument): vscode.CodeLens[] {
        if (!vscode.workspace.getConfiguration('strata').get<boolean>(LENS_SETTING, false)) return [];
        const index = this._for(document);
        if (!index || this._changed(document)) return [];
        const lenses: vscode.CodeLens[] = [];
        for (const target of index.namesIn(document.uri.fsPath)) {
            const at = range(target.nameRange!);
            const places = index.referencesTo(target.kind, target.name);
            if (places.length > 0) {
                const locations = places.map((place) => new vscode.Location(vscode.Uri.file(place.sourcePath), range(place.range)));
                lenses.push(
                    new vscode.CodeLens(at, {
                        title: places.length === 1 ? '1 reference' : `${places.length} references`,
                        tooltip: `What names ${target.kind}/${target.name}`,
                        command: 'editor.action.showReferences',
                        arguments: [document.uri, at.start, locations],
                    }),
                );
            }
            lenses.push(
                new vscode.CodeLens(at, {
                    title: 'Reveal in Graph',
                    tooltip: `Select ${target.kind}/${target.name} in the Graph view`,
                    command: REVEAL_COMMAND,
                    arguments: [target.kind, target.name],
                }),
            );
        }
        return lenses;
    }
}
