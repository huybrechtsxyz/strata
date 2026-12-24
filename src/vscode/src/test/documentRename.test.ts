/**
 * documentRename.test.ts — what F2 does with `strata graph rename`'s answer (docs/design/editor-language-features.md,
 * "Rename"), without VS Code: `npm run test:unit` runs it with Node's own test runner over the compiled `out/`.
 */

import assert from 'node:assert/strict';
import * as path from 'node:path';
import { describe, it } from 'node:test';
import type { Diagnostic, Envelope, RenameData } from '../strataClient';
import { nameRange, renameOutcome } from '../providers/documentRename';

const ROOT = path.resolve('/sln');

function envelope(diagnostics: Diagnostic[], ok = true): Envelope<RenameData> {
    return {
        ok,
        command: 'graph rename',
        version: '2.20.0',
        context: {},
        summary: { errors: 0, warnings: 0, info: 0 },
        diagnostics,
        data: {
            kind: 'artifact',
            name: 'api',
            new_name: 'shop-api',
            edits: [
                {
                    path: 'artifacts/api.yaml',
                    span: { line: 4, column: 9, end_line: 4, end_column: 12 },
                    text: 'shop-api',
                    document: 'artifact/api',
                    location: 'meta.name',
                    via: 'name',
                },
                {
                    path: 'workspaces/main.yaml',
                    span: { line: 86, column: 27, end_line: 86, end_column: 30 },
                    text: 'shop-api',
                    document: 'workspace/main',
                    location: 'spec.custom.api_image',
                    via: 'token',
                },
            ],
            mentions: [],
            written: [],
        },
    };
}

describe('renameOutcome', () => {
    it('turns the edits into 0-based ranges in absolute files', () => {
        const outcome = renameOutcome(envelope([]), ROOT);
        assert.equal(outcome.kind, 'edits');
        if (outcome.kind !== 'edits') return;
        assert.deepEqual(outcome.edits[1], {
            sourcePath: path.resolve(ROOT, 'workspaces/main.yaml'),
            range: { line: 85, character: 26, endLine: 85, endCharacter: 29 },
            text: 'shop-api',
        });
        assert.deepEqual([outcome.confirm, outcome.notes], [[], []]);
    });

    it('refuses with the reasons the CLI gives, hints included', () => {
        const refused = renameOutcome(
            envelope(
                [
                    {
                        severity: 'error',
                        message: 'workspace/main names it at spec.x, but its file does not write the name there.',
                        hint: 'Rename it by hand.',
                        code: 'rename_reference_not_written',
                    },
                ],
                false,
            ),
            ROOT,
        );
        assert.deepEqual(refused, {
            kind: 'refused',
            message: 'workspace/main names it at spec.x, but its file does not write the name there. Rename it by hand.',
        });
    });

    it('asks to confirm a warning and passes notes on', () => {
        const outcome = renameOutcome(
            envelope([
                { severity: 'warning', message: "A deployment's name is its identity.", hint: 'Plan it.' },
                { severity: 'info', message: "'api' is also written in 2 places.", hint: 'Check each.' },
            ]),
            ROOT,
        );
        assert.equal(outcome.kind, 'edits');
        if (outcome.kind !== 'edits') return;
        assert.deepEqual(outcome.confirm, ["A deployment's name is its identity. Plan it."]);
        assert.deepEqual(outcome.notes, ["'api' is also written in 2 places."]);
    });

    it('refuses a failed run without findings in general terms', () => {
        assert.deepEqual(renameOutcome(envelope([], false), ROOT), { kind: 'refused', message: 'strata could not rename it.' });
    });
});

describe('nameRange', () => {
    const link = { line: 85, character: 15, endLine: 85, endCharacter: 46 };

    it('is the name after ${artifact:', () => {
        assert.deepEqual(nameRange(link, '${artifact:example-api.image_ref}', 'example-api'), {
            line: 85,
            character: 26,
            endLine: 85,
            endCharacter: 37,
        });
    });

    it("is the name after the kind's dot in ${value:, even when the kind is the same word", () => {
        const range = nameRange(link, '${value:module.module.image}', 'module');
        assert.deepEqual([range.character, range.endCharacter], [30, 36]);
    });

    it('is the whole link for a plain reference, or text that does not read so', () => {
        assert.deepEqual(nameRange(link, 'azure-main', 'azure-main'), {
            line: 85,
            character: 15,
            endLine: 85,
            endCharacter: 25,
        });
        assert.deepEqual(nameRange(link, '${artifact:other.x}', 'api'), link);
    });
});
