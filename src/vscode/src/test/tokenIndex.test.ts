/**
 * tokenIndex.test.ts — token hover and completion (docs/design/editor-language-features.md, "Token hover and completion"), without VS Code:
 * `npm run test:unit` runs it with Node's own test runner over the compiled `out/`.
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import type { TokenRow } from '../strataClient';
import { completionContext, HOVER_GROUPS, kindCandidates, shown, TokenIndex, tokenAt } from '../providers/tokenIndex';

function row(token: string, deployment: string, extra: Partial<TokenRow> = {}): TokenRow {
    const [kind, key] = [token.slice(0, token.indexOf(':')), token.slice(token.indexOf(':') + 1)];
    return {
        token,
        kind,
        key,
        deployment,
        store: null,
        value: null,
        ref: null,
        description: null,
        source: { kind: 'environment', name: deployment, path: `environments/${deployment}.yaml` },
        span: { line: 7, column: 12, end_line: 7, end_column: 18 },
        ...extra,
    };
}

const ROWS: TokenRow[] = [
    row('var:REGION', 'prd', { store: 'constant', value: 'westeurope', description: 'Where it runs' }),
    row('var:REGION', 'tst', { store: 'constant', value: 'westeurope', source: { kind: 'environment', name: 'prd', path: 'environments/prd.yaml' } }),
    row('var:REGION', 'dev', { store: 'constant', value: 'northeurope' }),
    row('secret:DB', 'prd', { store: 'constant', ref: '********' }),
    row('secret:TOKEN', 'prd', { store: 'environment', ref: 'CI_TOKEN' }),
    row('output:network', 'prd', { ref: 'tf', source: { kind: 'workspace', name: 'main', path: 'workspace.yaml' } }),
];

const link = (declaration: { path: string }) => `file:///root/${declaration.path}`;

describe('tokenAt', () => {
    it('finds the token under the cursor, its $ and } included', () => {
        const line = '    value: "${var:REGION}-x"';
        const start = line.indexOf('$');
        assert.deepEqual(tokenAt(line, start + 3), { kind: 'var', key: 'REGION', start, end: start + 13 });
        assert.equal(tokenAt(line, start)?.key, 'REGION');
        assert.equal(tokenAt(line, start + 13)?.key, 'REGION');
        assert.equal(tokenAt(line, 2), undefined);
    });

    it('picks the right one of two and skips an escaped one', () => {
        const line = '$${var:A} ${var:B}${secret:C}';
        assert.equal(tokenAt(line, 3), undefined);
        assert.equal(tokenAt(line, 12)?.key, 'B');
        assert.equal(tokenAt(line, 22)?.kind, 'secret');
    });
});

describe('completionContext', () => {
    it('a kind after ${', () => {
        assert.deepEqual(completionContext('value: "${'), { what: 'kind', prefix: '', start: 10 });
        assert.deepEqual(completionContext('value: "${se'), { what: 'kind', prefix: 'se', start: 10 });
    });

    it('a key after ${kind:', () => {
        assert.deepEqual(completionContext('x: ${var:RE'), { what: 'key', kind: 'var', prefix: 'RE', start: 9 });
        assert.deepEqual(completionContext('x: ${output:net.'), { what: 'key', kind: 'output', prefix: 'net.', start: 12 });
    });

    it('nothing outside an open token', () => {
        assert.equal(completionContext('x: ${var:A} y'), undefined);
        assert.equal(completionContext('x: $${'), undefined);
        assert.equal(completionContext('x: ${var:A B'), undefined);
        assert.equal(completionContext('x: plain'), undefined);
    });

    it('offers every kind', () => {
        assert.deepEqual(
            kindCandidates().map((candidate) => candidate.label),
            ['var', 'secret', 'feature', 'output', 'deployment', 'artifact', 'value', 'param'],
        );
    });
});

describe('TokenIndex', () => {
    const index = new TokenIndex(ROWS, ['dev', 'prd', 'tst', 'new'], '/root');

    it('shows a value, a store reference, a masked secret and a step', () => {
        assert.equal(shown(ROWS[0]), '`westeurope`');
        assert.equal(shown(ROWS[4]), 'environment: `CI_TOKEN`');
        assert.equal(shown(ROWS[3]), 'constant: `********`');
        assert.equal(shown(ROWS[5]), 'step, provisioner `tf`');
    });

    it('a hover groups deployments with the same value and declaration, the selected one first', () => {
        const text = index.hover('var', 'REGION', link, 'dev') ?? '';
        const lines = text.split('\n');
        assert.equal(lines[0], '**`${var:REGION}`** variable');
        assert.ok(text.includes('Where it runs'));
        const rows = lines.filter((line) => line.startsWith('| ') && !line.startsWith('| Deployments') && !line.startsWith('| ---'));
        assert.deepEqual(rows, [
            '| **dev** | `northeurope` | [environments/dev.yaml:7](file:///root/environments/dev.yaml) |',
            '| prd, tst | `westeurope` | [environments/prd.yaml:7](file:///root/environments/prd.yaml) |',
        ]);
        assert.ok(text.endsWith('Not resolved for: new.'));
    });

    it('a hover for a token no deployment declares says so', () => {
        assert.equal(index.hover('var', 'NOPE', link), '**`${var:NOPE}`** variable\n\nno deployment declares `NOPE`.');
    });

    it('an output hover names its step whatever the key', () => {
        const text = index.hover('output', 'network.vm_ip', link) ?? '';
        assert.ok(text.startsWith('**`${output:network.vm_ip}`** step output'));
        assert.ok(text.includes('Its output keys exist once the step has run.'));
        assert.ok(text.includes('step, provisioner `tf`'));
        assert.ok(index.hover('output', 'other.x', link)?.includes("no deployment's workspace has a step `other`"));
    });

    it('no hover for a kind it does not list', () => {
        assert.equal(index.hover('value', 'resource.r1.spec.x', link), undefined);
        assert.equal(index.hover('param', 'role.x', link), undefined);
    });

    it('past the limit, the rest of the deployments are counted', () => {
        const many = Array.from({ length: HOVER_GROUPS + 2 }, (_, n) => row('var:X', `d${n}`, { value: `${n}` }));
        const text = new TokenIndex(many, many.map((r) => r.deployment), '/root').hover('var', 'X', link) ?? '';
        assert.ok(text.endsWith('…and 2 more deployments.'));
    });

    it('a long description is shown whole', () => {
        const long = 'x'.repeat(120);
        const text = new TokenIndex([row('var:L', 'prd', { value: '1', description: long })], ['prd'], '/root').hover('var', 'L', link) ?? '';
        assert.ok(text.includes(long));
    });

    it('a value with a pipe stays in its cell', () => {
        const text = new TokenIndex([row('var:P', 'prd', { value: 'a|b' })], ['prd'], '/root').hover('var', 'P', link) ?? '';
        assert.ok(text.includes('`a\\|b`'));
    });

    it('completes keys with the selected deployment value as the detail', () => {
        const candidates = index.keyCandidates('var', 'dev');
        assert.deepEqual(candidates, [{ label: 'REGION', detail: 'northeurope (dev)', documentation: 'Where it runs' }]);
        assert.equal(index.keyCandidates('var')[0].detail, 'in 3 of 4 deployments');
        assert.deepEqual(index.keyCandidates('secret').map((c) => c.label), ['DB', 'TOKEN']);
        assert.deepEqual(index.keyCandidates('value'), []);
    });

    it('a declaration is absolute and placed', () => {
        assert.deepEqual(index.declaration(ROWS[0]), {
            sourcePath: '/root/environments/prd.yaml',
            path: 'environments/prd.yaml',
            range: { line: 6, character: 11, endLine: 6, endCharacter: 17 },
        });
        const outside = row('var:O', 'prd', { source: { kind: 'environment', name: 'x', path: 'C:/elsewhere/x.yaml' }, span: null });
        assert.deepEqual(index.declaration(outside), { sourcePath: 'C:/elsewhere/x.yaml', path: 'C:/elsewhere/x.yaml', range: undefined });
    });
});
