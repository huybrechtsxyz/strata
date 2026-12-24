/**
 * quickFixes.test.ts — which of `strata validate`'s fixes the light bulb offers (docs/design/editor-language-features.md,
 * "Quick fixes"), without VS Code: `npm run test:unit` runs it with Node's own test runner over the compiled `out/`.
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { Fix, TextEdit } from '../strataClient';
import { groupFixes, offeredFixes, stillApplies } from '../providers/quickFixes';

const SPAN = { line: 16, column: 17, end_line: 16, end_column: 27 };

function replace(value: string, edits: TextEdit[] | null = [{ span: SPAN, text: value }]): Fix {
    return {
        title: `Replace with '${value}'`,
        action: 'replace',
        location: 'spec.providers.0.provider',
        value,
        expected: 'azure-mian',
        edits,
    };
}

const REMOVE: Fix = {
    title: 'Remove the pin',
    action: 'remove',
    location: 'spec.pins.charts.ghost',
    edits: [{ span: { line: 29, column: 1, end_line: 31, end_column: 1 }, text: '' }],
};

describe('offeredFixes', () => {
    it('offers nothing for a finding without fixes', () => {
        assert.deepEqual(offeredFixes(undefined), []);
        assert.deepEqual(offeredFixes([]), []);
    });

    it('prefers the only fix of a problem', () => {
        const [fix] = offeredFixes([REMOVE]);
        assert.equal(fix.title, 'Remove the pin');
        assert.equal(fix.preferred, true);
        assert.equal(fix.expected, undefined);
    });

    it('prefers none of several suggestions, and keeps their order', () => {
        const fixes = offeredFixes([replace('azure-main'), replace('azure-north')]);
        assert.deepEqual(
            fixes.map((fix) => [fix.title, fix.preferred, fix.expected]),
            [
                ["Replace with 'azure-main'", false, 'azure-mian'],
                ["Replace with 'azure-north'", false, 'azure-mian'],
            ],
        );
    });

    it('drops a fix the CLI gave no edits for: without --spans, or a file it cannot edit tidily', () => {
        const fixes = offeredFixes([replace('azure-main', null), { ...REMOVE, edits: undefined }, replace('azure-north')]);
        assert.deepEqual(
            fixes.map((fix) => [fix.title, fix.preferred]),
            [["Replace with 'azure-north'", true]],
        );
    });
});

describe('groupFixes', () => {
    it('offers one removal for two findings about the same pin, settling both', () => {
        const groups = groupFixes([
            ['version_pin_unused', offeredFixes([REMOVE])],
            ['stale_pin', offeredFixes([REMOVE])],
        ]);
        assert.equal(groups.length, 1);
        assert.deepEqual(groups[0].problems, ['version_pin_unused', 'stale_pin']);
        assert.equal(groups[0].fix.preferred, true);
    });

    it('keeps fixes that differ in their edits apart', () => {
        const other = { ...REMOVE, edits: [{ span: { line: 7, column: 1, end_line: 9, end_column: 1 }, text: '' }] };
        const groups = groupFixes([
            ['a', offeredFixes([REMOVE])],
            ['b', offeredFixes([other])],
        ]);
        assert.equal(groups.length, 2);
    });
});

describe('stillApplies', () => {
    const [fix] = offeredFixes([replace('azure-main')]);

    it('applies a replacement while its span reads the unknown name', () => {
        assert.equal(stillApplies(fix, () => 'azure-mian'), true);
    });

    it('withholds it once the text there changed', () => {
        assert.equal(stillApplies(fix, () => 'azure-m'), false);
    });

    it('applies a removal: there is nothing to compare', () => {
        const [removal] = offeredFixes([REMOVE]);
        assert.equal(stillApplies(removal, () => 'anything'), true);
    });
});
