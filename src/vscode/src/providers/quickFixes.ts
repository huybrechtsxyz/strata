/**
 * quickFixes.ts — which of `strata validate`'s fixes the light bulb offers (docs/design/editor-language-features.md,
 * "Quick fixes"). Pure: no VS Code import, so `npm run test:unit` checks it without an editor.
 *
 * The CLI decides what a fix is and turns it into text edits (`validate --spans`); the extension only offers and
 * applies them. A fix without edits is not offered: the CLI found no tidy edit for how the file is written.
 */

import type { Fix, TextEdit } from '../strataClient';

/** A fix the light bulb shows. */
export interface OfferedFix {
    title: string;
    edits: TextEdit[];
    /** The one obvious fix: the only one offered for its problem. VS Code applies it on "Auto Fix". */
    preferred: boolean;
    /** For a replacement: the text each edit's span must still read. */
    expected?: string;
}

/** The fixes of one problem that can be applied, in the CLI's order. */
export function offeredFixes(fixes: readonly Fix[] | undefined): OfferedFix[] {
    const usable = (fixes ?? []).filter((fix): fix is Fix & { edits: TextEdit[] } => !!fix.edits && fix.edits.length > 0);
    return usable.map((fix) => ({
        title: fix.title,
        edits: fix.edits,
        preferred: usable.length === 1,
        ...(fix.action === 'replace' && fix.expected !== undefined ? { expected: fix.expected } : {}),
    }));
}

/** A fix with the problems it settles. */
export interface GroupedFix<P> {
    fix: OfferedFix;
    problems: P[];
}

/**
 * The fixes of several problems at one place, each once, with every problem it settles: two findings about one stale
 * pin both offer to remove it. The same title and the same edits make the same fix; it is preferred when it is for
 * any of its problems.
 */
export function groupFixes<P>(perProblem: ReadonlyArray<readonly [P, readonly OfferedFix[]]>): GroupedFix<P>[] {
    const groups = new Map<string, GroupedFix<P>>();
    for (const [problem, fixes] of perProblem) {
        for (const fix of fixes) {
            const key = JSON.stringify([fix.title, fix.edits]);
            const group = groups.get(key);
            if (group) {
                group.problems.push(problem);
                group.fix = { ...group.fix, preferred: group.fix.preferred || fix.preferred };
            } else {
                groups.set(key, { fix, problems: [problem] });
            }
        }
    }
    return [...groups.values()];
}

/**
 * Whether a replacement still applies to the text: each span reads what the CLI expected. A file edited since the
 * run moves what the spans point at. A removal has nothing to compare; the provider offers no fix in a file changed
 * since the run.
 */
export function stillApplies(fix: OfferedFix, textAt: (edit: TextEdit) => string): boolean {
    return fix.expected === undefined || fix.edits.every((edit) => textAt(edit) === fix.expected);
}
