/**
 * documentRename.ts — what F2 does with `strata graph rename`'s answer (docs/design/editor-language-features.md, "Rename").
 * Pure: no VS Code import, so `npm run test:unit` checks it without an editor.
 *
 * The CLI decides what a rename changes, and refuses when it would miss a reference; the extension turns its edits
 * into a workspace edit, says why it refused, and passes on what it warns about.
 */

import * as path from 'path';
import type { Diagnostic, Envelope, RenameData } from '../strataClient';
import { TextRange, toRange } from './referenceIndex';

/** One edit, its file absolute. */
export interface FileEdit {
    sourcePath: string;
    range: TextRange;
    text: string;
}

/** What to do with the CLI's answer. */
export type RenameOutcome =
    | { kind: 'refused'; message: string }
    | {
          kind: 'edits';
          edits: FileEdit[];
          /** Warnings to confirm before the edits are applied (a deployment's name is its identity). */
          confirm: string[];
          /** Notes to show once applied: other places the old name is written, a file named after it. */
          notes: string[];
      };

/** A finding as one line: its message, and its hint after it. */
function line(item: Diagnostic): string {
    return item.hint ? `${item.message} ${item.hint}` : item.message;
}

/** The outcome of `strata graph rename`, its paths made absolute against `root`. */
export function renameOutcome(envelope: Envelope<RenameData>, root: string): RenameOutcome {
    const errors = envelope.diagnostics.filter((item) => item.severity === 'error');
    if (!envelope.ok || errors.length > 0) {
        const message = errors.length > 0 ? errors.map(line).join(' ') : 'strata could not rename it.';
        return { kind: 'refused', message };
    }
    const edits = envelope.data.edits.map((edit) => ({
        sourcePath: path.resolve(root, edit.path),
        range: toRange(edit.span),
        text: edit.text,
    }));
    const confirm = envelope.diagnostics.filter((item) => item.severity === 'warning').map(line);
    const notes = envelope.diagnostics.filter((item) => item.severity === 'info').map((item) => item.message);
    return { kind: 'edits', edits, confirm, notes };
}

/**
 * The name's range inside a reference: a token link spans `${artifact:api.image_ref}` or `${value:module.api.image}`,
 * and F2 edits `api`, which follows `${artifact:` or the kind's dot. Any other link is the name itself. The whole
 * range when the text does not read so.
 */
export function nameRange(range: TextRange, text: string, name: string): TextRange {
    if (range.line !== range.endLine) return range;
    const token = /^\$\{(?:artifact:|value:[a-z]+\.)/.exec(text);
    const offset = token ? token[0].length : 0;
    if (text.slice(offset, offset + name.length) !== name) return range;
    const start = range.character + offset;
    return { line: range.line, character: start, endLine: range.line, endCharacter: start + name.length };
}
