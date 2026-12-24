/**
 * referenceIndex.test.ts — the editor's reference links (docs/design/editor-language-features.md, "Reference navigation"), without VS
 * Code: `npm run test:unit` runs it with Node's own test runner over the compiled `out/`.
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { GraphEdge, GraphNodeRow, Span } from '../strataClient';
import { contains, pathKey, ReferenceIndex, toRange } from '../providers/referenceIndex';

function span(line: number, column: number, endColumn: number): Span {
    return { line, column, end_line: line, end_column: endColumn };
}

function node(kind: string, name: string, path: string, nameSpan: Span | null | undefined): GraphNodeRow {
    const row: GraphNodeRow = { kind, name, path, source_path: `/root/${path}`, in: 0, out: 0 };
    if (nameSpan !== undefined) row.name_span = nameSpan;
    return row;
}

function edge(source: string, target: [string, string], edgeSpan: Span | null | undefined, extra: Partial<GraphEdge> = {}): GraphEdge {
    const row: GraphEdge = {
        source_kind: 'deployment',
        source_name: 'prd',
        source_path: `/root/${source}`,
        location: 'spec.workspace',
        target_kind: target[0],
        target_name: target[1],
        resolved: true,
        via: 'reference',
        ...extra,
    };
    if (edgeSpan !== undefined) row.span = edgeSpan;
    return row;
}

const NODES = [
    node('deployment', 'prd', 'deployments.yaml', span(3, 9, 12)),
    node('deployment', 'tst', 'deployments.yaml', span(10, 9, 12)),
    node('workspace', 'core', 'workspaces/core.yaml', span(4, 9, 13)),
    node('environment', 'prd', 'environments/prd.yaml', null),
];

describe('ReferenceIndex', () => {
    it('converts the CLI span to a 0-based range', () => {
        assert.deepEqual(toRange(span(7, 14, 18)), { line: 6, character: 13, endLine: 6, endCharacter: 17 });
    });

    it('links a placed reference to its target at the target name', () => {
        const index = new ReferenceIndex([edge('deployments.yaml', ['workspace', 'core'], span(5, 14, 18))], NODES);
        assert.equal(index.hasSpans, true);
        const [link] = index.linksIn('/root/deployments.yaml');
        assert.deepEqual(link.range, { line: 4, character: 13, endLine: 4, endCharacter: 17 });
        assert.equal(link.target.sourcePath, '/root/workspaces/core.yaml');
        assert.deepEqual(link.target.nameRange, { line: 3, character: 8, endLine: 3, endCharacter: 12 });
        assert.equal(index.linkAt('/root/deployments.yaml', 4, 15), link);
        assert.equal(index.linkAt('/root/deployments.yaml', 4, 17), link, 'just after the name still counts');
        assert.equal(index.linkAt('/root/deployments.yaml', 4, 12), undefined);
    });

    it('gives no link for an unplaced, an unresolved or an unknown target', () => {
        const index = new ReferenceIndex(
            [
                edge('deployments.yaml', ['workspace', 'core'], null),
                edge('deployments.yaml', ['workspace', 'gone'], span(6, 1, 5), { resolved: false }),
                edge('deployments.yaml', ['tenant', 'acme'], span(7, 1, 5)),
            ],
            NODES,
        );
        assert.deepEqual(index.linksIn('/root/deployments.yaml'), []);
        assert.equal(index.hasSpans, true);
    });

    it('opens a target whose name the CLI could not place at the top of its file', () => {
        const index = new ReferenceIndex([edge('deployments.yaml', ['environment', 'prd'], span(6, 18, 21))], NODES);
        assert.equal(index.linksIn('/root/deployments.yaml')[0].target.nameRange, undefined);
    });

    it('tells an older CLI (no span keys) apart', () => {
        const old = new ReferenceIndex(
            [edge('deployments.yaml', ['workspace', 'core'], undefined)],
            NODES.map((row) => ({ ...row, name_span: undefined })),
        );
        assert.equal(old.hasSpans, false);
        assert.deepEqual(old.linksIn('/root/deployments.yaml'), []);
    });

    it('lists every place that names a document', () => {
        const index = new ReferenceIndex(
            [
                edge('deployments.yaml', ['workspace', 'core'], span(5, 14, 18)),
                edge('deployments.yaml', ['workspace', 'core'], span(12, 14, 18), { source_name: 'tst' }),
                edge('deployments.yaml', ['workspace', 'core'], null, { source_name: 'acc' }),
            ],
            NODES,
        );
        const places = index.referencesTo('workspace', 'core');
        assert.deepEqual(
            places.map((place) => place.range.line),
            [4, 11],
        );
        assert.deepEqual(index.referencesTo('workspace', 'edge'), []);
    });

    it('finds the document a line belongs to by its --- markers', () => {
        const index = new ReferenceIndex([], NODES);
        const file = '/root/deployments.yaml';
        // Document 1 is lines 0-6, the marker at line 7 opens document 2, whose meta.name is on line 9.
        assert.equal(index.documentAt(file, 0, [7])?.name, 'prd');
        assert.equal(index.documentAt(file, 7, [7])?.name, 'tst', 'the marker belongs to the document it opens');
        assert.equal(index.documentAt(file, 8, [7])?.name, 'tst', 'kind: of the second document');
        assert.equal(index.documentAt(file, 20, [7])?.name, 'tst');
        assert.equal(index.documentAt(file, 8)?.name, 'prd', 'without markers, the nearest name above');
        assert.equal(index.documentAt('/root/other.yaml', 0), undefined);
    });

    it('compares Windows paths as the file system does', () => {
        assert.equal(pathKey('E:\\Sln\\Deployments.yaml'), pathKey('e:/sln/deployments.yaml'));
        assert.notEqual(pathKey('/root/A.yaml'), pathKey('/root/a.yaml'));
        const index = new ReferenceIndex(
            [edge('x', ['workspace', 'core'], span(5, 14, 18), { source_path: 'E:\\Sln\\deployments.yaml' })],
            NODES,
        );
        assert.equal(index.linksIn('e:\\sln\\deployments.yaml').length, 1);
        assert.equal(index.knows('e:\\sln\\deployments.yaml'), true);
    });

    it('lists the placed document names of a file, top to bottom', () => {
        const index = new ReferenceIndex([], [NODES[1], NODES[0], NODES[3]]);
        assert.deepEqual(
            index.namesIn('/root/deployments.yaml').map((target) => target.name),
            ['prd', 'tst'],
        );
        assert.deepEqual(index.namesIn('/root/environments/prd.yaml'), [], 'a name the CLI could not place has no lens');
    });

    it('counts the end of a range as inside it', () => {
        const range = { line: 1, character: 2, endLine: 1, endCharacter: 5 };
        assert.equal(contains(range, 1, 5), true);
        assert.equal(contains(range, 1, 6), false);
        assert.equal(contains(range, 2, 0), false);
    });
});
