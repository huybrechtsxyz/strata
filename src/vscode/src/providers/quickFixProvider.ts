/**
 * quickFixProvider.ts — the light bulb on a problem from `strata validate` (docs/design/editor-language-features.md,
 * "Quick fixes"): the fixes the CLI gave with the problem, applied as the text edits it gave. Nothing here knows what a fix
 * means; `quickFixes.ts` picks which to offer.
 */

import * as vscode from 'vscode';
import type { TextEdit } from '../strataClient';
import { DiagnosticsProvider } from './diagnosticsProvider';
import { groupFixes, stillApplies } from './quickFixes';

/** `strata.quickFixes`: offer the CLI's fixes in the light bulb. */
export const QUICK_FIX_SETTING = 'quickFixes';

const SOURCE = 'strata';

export class QuickFixProvider implements vscode.CodeActionProvider {
    static readonly metadata: vscode.CodeActionProviderMetadata = {
        providedCodeActionKinds: [vscode.CodeActionKind.QuickFix],
    };

    constructor(private readonly _diagnostics: DiagnosticsProvider) {}

    register(): vscode.Disposable {
        return vscode.languages.registerCodeActionsProvider(
            [{ language: 'yaml', scheme: 'file' }],
            this,
            QuickFixProvider.metadata,
        );
    }

    provideCodeActions(
        document: vscode.TextDocument,
        _range: vscode.Range | vscode.Selection,
        context: vscode.CodeActionContext,
    ): vscode.CodeAction[] {
        if (!vscode.workspace.getConfiguration('strata').get<boolean>(QUICK_FIX_SETTING, true)) return [];
        if (context.only && !vscode.CodeActionKind.QuickFix.intersects(context.only)) return [];
        const textAt = (edit: TextEdit): string => document.getText(toRange(edit));
        const perProblem = context.diagnostics
            .filter((diagnostic) => diagnostic.source === SOURCE)
            .map((diagnostic) => [diagnostic, this._diagnostics.fixesFor(diagnostic, document)] as const);
        return groupFixes(perProblem)
            .filter(({ fix }) => stillApplies(fix, textAt))
            .map(({ fix, problems }) => {
                const action = new vscode.CodeAction(fix.title, vscode.CodeActionKind.QuickFix);
                action.diagnostics = problems;
                action.isPreferred = fix.preferred;
                action.edit = new vscode.WorkspaceEdit();
                for (const edit of fix.edits) action.edit.replace(document.uri, toRange(edit), edit.text);
                return action;
            });
    }
}

function toRange(edit: TextEdit): vscode.Range {
    const { line, column, end_line, end_column } = edit.span;
    return new vscode.Range(line - 1, column - 1, end_line - 1, end_column - 1);
}
