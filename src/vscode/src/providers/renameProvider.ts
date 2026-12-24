/**
 * renameProvider.ts — F2 on a document's `meta.name`, or on a reference to it, renames the document and every
 * reference (docs/design/editor-language-features.md, "Rename").
 *
 * The CLI computes the edits (`strata graph rename`, without `--write`) from the files as saved, and refuses when it
 * would miss a reference; this provider applies them as one workspace edit, so Ctrl+Z undoes the rename in every
 * file. It needs the links (`strata.linkReferences`): they say which document is under the cursor.
 */

import * as vscode from 'vscode';
import { StrataCLIError, StrataClient } from '../strataClient';
import { nameRange, renameOutcome } from './documentRename';
import { ReferenceNavigation } from './referenceNavigation';
import { TextRange } from './referenceIndex';

function range(text: TextRange): vscode.Range {
    return new vscode.Range(text.line, text.character, text.endLine, text.endCharacter);
}

export class DocumentRenameProvider implements vscode.RenameProvider {
    constructor(
        private readonly _navigation: ReferenceNavigation,
        private readonly _client: StrataClient,
        private readonly _root: string,
    ) {}

    register(): vscode.Disposable {
        return vscode.languages.registerRenameProvider({ scheme: 'file', language: 'yaml' }, this);
    }

    prepareRename(document: vscode.TextDocument, position: vscode.Position): { range: vscode.Range; placeholder: string } {
        const found = this._navigation.renameTarget(document, position);
        if (found === 'changed') throw new Error('Save the file first: strata renames from the files as saved.');
        if (!found) throw new Error("Rename works on a document's meta.name, or on a reference to a document.");
        const link = range(found.range);
        const name = range(nameRange(found.range, document.getText(link), found.target.name));
        return { range: name, placeholder: found.target.name };
    }

    async provideRenameEdits(
        document: vscode.TextDocument,
        position: vscode.Position,
        newName: string,
    ): Promise<vscode.WorkspaceEdit | undefined> {
        const found = this._navigation.renameTarget(document, position);
        if (!found || found === 'changed') return undefined;
        const unsaved = vscode.workspace.textDocuments.filter((open) => open.isDirty && open.languageId === 'yaml');
        if (unsaved.length > 0) {
            throw new Error('Save all YAML files first: strata renames from the files as saved.');
        }
        const { kind, name } = found.target;
        let envelope;
        try {
            envelope = await this._client.renameDocument(kind, name, newName.trim());
        } catch (err) {
            throw new Error(`strata graph rename failed: ${err instanceof StrataCLIError ? err.stderr || err.message : String(err)}`);
        }
        if (envelope === 'unsupported') throw new Error('Renaming a document needs strata 2.20 or later.');
        const outcome = renameOutcome(envelope, this._root);
        if (outcome.kind === 'refused') throw new Error(outcome.message);

        if (outcome.confirm.length > 0) {
            const choice = await vscode.window.showWarningMessage(
                `Rename ${kind}/${name} to ${newName}?`,
                { modal: true, detail: outcome.confirm.join('\n\n') },
                'Rename',
            );
            if (choice !== 'Rename') return undefined;
        }
        const edit = new vscode.WorkspaceEdit();
        for (const change of outcome.edits) {
            edit.replace(vscode.Uri.file(change.sourcePath), range(change.range), change.text);
        }
        if (outcome.notes.length > 0) {
            // Shown as the edit is handed over: a preview the engineer cancels still had these to say.
            void vscode.window.showInformationMessage(`${kind}/${name} → ${newName}: ${outcome.notes.join(' ')}`);
        }
        return edit;
    }
}
