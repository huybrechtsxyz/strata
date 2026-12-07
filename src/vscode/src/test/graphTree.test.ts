/**
 * graphTree.test.ts — the Graph view's tree (docs/work/graph-view-grouping.md, D2-D5), without VS Code:
 * `npm run test:unit` runs it with Node's own test runner over the compiled `out/`.
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { GraphEdge } from '../strataClient';
import {
    allNodes,
    buildTree,
    DocumentInfo,
    filterWords,
    findDocumentNode,
    GroupNode,
    Grouping,
    searchText,
    Show,
    showFor,
    TreeNode,
    unreferencedMatches,
} from '../providers/graphTree';

function doc(kind: string, name: string, path: string, extra: Partial<DocumentInfo> = {}): DocumentInfo {
    return { kind, name, path, sourcePath: `/root/${path}`, tenant: null, partial: false, ...extra };
}

function extendsEdge(source: string, template: string): GraphEdge {
    return {
        source_kind: 'deployment',
        source_name: source,
        source_path: `/root/${source}.yaml`,
        location: 'spec.extends',
        target_kind: 'deployment',
        target_name: template,
        resolved: true,
        via: 'reference',
    };
}

const DOCUMENTS: DocumentInfo[] = [
    doc('deployment', 'api-template', 'stacks/api/deployment.yaml', { partial: true }),
    doc('deployment', 'api-contoso-prd', 'deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml', { tenant: 'contoso' }),
    doc('deployment', 'api-contoso-dev', 'deploy/hubs/zone-eu/contoso-001/contosop01/dev/api.yaml', { tenant: 'contoso' }),
    doc('deployment', 'api-fabrikam-prd', 'deploy/hubs/zone-us/fabrikam-001/fabrikamp01/prd/api.yaml', { tenant: 'fabrikam' }),
    doc('deployment', 'bootstrap', 'deploy/bootstrap.yaml'),
    doc('environment', 'api-contoso-prd-env', 'deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.env.yaml'),
    doc('tenant', 'contoso', 'customers/contoso/tenant.yaml', { tenant: 'contoso' }),
];

const EDGES: GraphEdge[] = [
    extendsEdge('api-contoso-prd', 'api-template'),
    extendsEdge('api-contoso-dev', 'api-template'),
    extendsEdge('api-fabrikam-prd', 'api-template'),
];

function build(show: Show, grouping: Grouping, filter?: string): TreeNode[] {
    return buildTree({ documents: DOCUMENTS, edges: EDGES, show, grouping, filter });
}

function find(name: string): DocumentInfo {
    const found = DOCUMENTS.find((document) => document.name === name);
    assert.ok(found, name);
    return found;
}

/** The tree without its Templates group, for the grouping alone. */
function grouped(show: Show, grouping: Grouping, filter?: string): TreeNode[] {
    return build(show, grouping, filter).filter((node) => node.id !== 'templates');
}

/** The tree as text: one line per node, indented, for comparing a whole tree at once. */
function outline(nodes: TreeNode[], depth = 0): string[] {
    return nodes.flatMap((node) => {
        const label = node.type === 'group' ? `[${node.label}]` : `${node.document.kind}/${node.document.name}`;
        const children = node.type === 'link' ? [] : outline(node.children, depth + 1);
        return [`${'  '.repeat(depth)}${label}`, ...children];
    });
}

describe('buildTree', () => {
    it('groups deployments by tenant, templates apart, the unplaced last', () => {
        assert.deepEqual(outline(build('deployments', 'tenant')), [
            '[Templates]',
            '  deployment/api-template',
            '    [Used by]',
            '      [contoso]',
            '        deployment/api-contoso-dev',
            '        deployment/api-contoso-prd',
            '      [fabrikam]',
            '        deployment/api-fabrikam-prd',
            '[contoso]',
            '  deployment/api-contoso-dev',
            '  deployment/api-contoso-prd',
            '[fabrikam]',
            '  deployment/api-fabrikam-prd',
            '[No tenant]',
            '  deployment/bootstrap',
        ]);
    });

    it('leaves the templates out when Show says so', () => {
        const lines = outline(build('deploymentsWithoutTemplates', 'tenant'));
        assert.ok(!lines.includes('[Templates]'));
        assert.ok(!lines.some((line) => line.includes('api-template')));
    });

    it('shows every document with All documents; a tenant document under its own name', () => {
        assert.deepEqual(outline(grouped('all', 'tenant')), [
            '[contoso]',
            '  deployment/api-contoso-dev',
            '  deployment/api-contoso-prd',
            '  tenant/contoso',
            '[fabrikam]',
            '  deployment/api-fabrikam-prd',
            '[No tenant]',
            '  deployment/bootstrap',
            '  environment/api-contoso-prd-env',
        ]);
    });

    it('groups by folder, a chain of single-child folders as one', () => {
        assert.deepEqual(outline(grouped('all', 'folder')), [
            '[customers/contoso]',
            '  tenant/contoso',
            '[deploy]',
            '  [hubs]',
            '    [zone-eu/contoso-001/contosop01]',
            '      [dev]',
            '        deployment/api-contoso-dev',
            '      [prd]',
            '        deployment/api-contoso-prd',
            '        environment/api-contoso-prd-env',
            '    [zone-us/fabrikam-001/fabrikamp01/prd]',
            '      deployment/api-fabrikam-prd',
            '  deployment/bootstrap',
        ]);
    });

    it('groups by kind, and lists flat', () => {
        const kinds = build('all', 'kind').filter((node): node is GroupNode => node.type === 'group');
        assert.deepEqual(
            kinds.map((node) => node.label),
            ['Templates', 'deployment', 'environment', 'tenant'],
        );
        assert.deepEqual(outline(build('deployments', 'flat')).slice(-4), [
            'deployment/api-contoso-dev',
            'deployment/api-contoso-prd',
            'deployment/api-fabrikam-prd',
            'deployment/bootstrap',
        ]);
    });

    it('gives a document its edges, and a template its Used by', () => {
        const tree = build('deployments', 'flat');
        const leaf = allNodes(tree).find((node) => node.id === 'doc:deployment/api-contoso-prd');
        assert.ok(leaf && leaf.type === 'document');
        assert.deepEqual(
            leaf.edges.map((edge) => edge.target_name),
            ['api-template'],
        );
        const template = allNodes(tree).find((node) => node.id === 'doc:deployment/api-template');
        assert.ok(template && template.type === 'document');
        assert.deepEqual(
            template.children.map((node) => node.label),
            ['Used by'],
        );
    });

    it('gives every node a unique id that is the same in the next build', () => {
        for (const grouping of ['tenant', 'folder', 'kind', 'flat'] as Grouping[]) {
            for (const show of ['deployments', 'deploymentsWithoutTemplates', 'all'] as Show[]) {
                const first = allNodes(build(show, grouping)).map((node) => node.id);
                const second = allNodes(build(show, grouping)).map((node) => node.id);
                assert.equal(new Set(first).size, first.length, `${show} · ${grouping}: ids are unique`);
                assert.deepEqual(first, second, `${show} · ${grouping}: ids are stable`);
            }
        }
    });

    it('gives every node the parent it sits under', () => {
        const tree = build('all', 'folder');
        const check = (nodes: TreeNode[], parent: TreeNode | undefined): void => {
            for (const node of nodes) {
                assert.equal(node.parent, parent, `${node.id}'s parent`);
                if (node.type !== 'link') check(node.children, node);
            }
        };
        check(tree, undefined);
    });

    it('treats a template no deployment extends as a template without Used by', () => {
        const tree = buildTree({
            documents: [doc('deployment', 'spare', 'stacks/spare.yaml', { partial: true })],
            edges: [],
            show: 'deployments',
            grouping: 'tenant',
        });
        assert.deepEqual(outline(tree), ['[Templates]', '  deployment/spare']);
    });
});

describe('search', () => {
    it('matches on kind/name, path, tenant and "template", in lower case', () => {
        assert.equal(
            searchText(find('api-contoso-prd')),
            'deployment/api-contoso-prd deploy/hubs/zone-eu/contoso-001/contosop01/prd/api.yaml contoso',
        );
        assert.ok(searchText(find('api-template')).endsWith(' template'));
        assert.deepEqual(filterWords('  Contoso   PRD '), ['contoso', 'prd']);
        assert.deepEqual(filterWords(undefined), []);
    });

    it('keeps the documents holding every word, with the groups above them', () => {
        assert.deepEqual(outline(grouped('deployments', 'tenant', 'CONTOSO prd')), [
            '[contoso]',
            '  deployment/api-contoso-prd',
        ]);
        // One match left: its folder chain is one entry.
        assert.deepEqual(outline(grouped('all', 'folder', 'zone-us')), [
            '[deploy/hubs/zone-us/fabrikam-001/fabrikamp01/prd]',
            '  deployment/api-fabrikam-prd',
        ]);
    });

    it('keeps a template one of whose users matches, with only those under Used by', () => {
        assert.deepEqual(outline(build('deployments', 'tenant', 'fabrikam')), [
            '[Templates]',
            '  deployment/api-template',
            '    [Used by]',
            '      [fabrikam]',
            '        deployment/api-fabrikam-prd',
            '[fabrikam]',
            '  deployment/api-fabrikam-prd',
        ]);
    });

    it('keeps every user of a template that matches itself', () => {
        const tree = build('deployments', 'flat', 'template');
        assert.deepEqual(outline(tree), [
            '[Templates]',
            '  deployment/api-template',
            '    [Used by]',
            '      deployment/api-contoso-dev',
            '      deployment/api-contoso-prd',
            '      deployment/api-fabrikam-prd',
        ]);
    });

    it('builds an empty tree when nothing matches', () => {
        assert.deepEqual(build('all', 'tenant', 'nothing-has-this'), []);
    });

    it('filters Unreferenced rows on kind/name and path', () => {
        const row = { kind: 'version', name: 'old-api', path: 'versions/contoso/old.yaml', reason: 'version_unlisted' };
        assert.ok(unreferencedMatches(row, filterWords('contoso version')));
        assert.ok(!unreferencedMatches(row, filterWords('fabrikam')));
    });
});

describe('find', () => {
    it('switches Show only when it hides the document', () => {
        assert.equal(showFor(find('api-contoso-prd'), 'deploymentsWithoutTemplates'), 'deploymentsWithoutTemplates');
        assert.equal(showFor(find('api-template'), 'deploymentsWithoutTemplates'), 'deployments');
        assert.equal(showFor(find('api-contoso-prd-env'), 'deployments'), 'all');
        assert.equal(showFor(find('contoso'), 'all'), 'all');
    });

    it('reveals a document at its place in the grouping, a template under Templates', () => {
        const tree = build('deployments', 'tenant');
        const leaf = findDocumentNode(tree, 'deployment', 'api-contoso-prd');
        assert.ok(leaf);
        assert.equal(leaf.parent?.id, 'group:tenant:contoso');
        const template = findDocumentNode(tree, 'deployment', 'api-template');
        assert.equal(template?.parent?.id, 'templates');
        assert.equal(findDocumentNode(tree, 'environment', 'api-contoso-prd-env'), undefined);
    });
});
