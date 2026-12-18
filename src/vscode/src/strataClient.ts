/**
 * strataClient.ts — thin wrapper around the strata v2 CLI.
 *
 * Every call spawns `strata <command> [args] --output json` and parses the
 * JSON envelope every v2 command produces (see
 * `strata.commands.json_output.build_envelope`):
 *
 *   { ok, command, version, context, summary, diagnostics, data }
 *
 * Exit codes (`strata.commands.exit_codes`):
 *   0  success
 *   1  system failure
 *   2  usage error (bad args, or not inside a solution)
 *   3  validation failure — stdout still carries the envelope
 *
 * `version` is the one exception: it is not envelope-wrapped (`click.echo`
 * of a bare string), so it gets its own method instead of going through
 * `run()`.
 */

import { execFile } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';
import { promisify } from 'util';
import * as vscode from 'vscode';

const execFileAsync = promisify(execFile);

export type Severity = 'error' | 'warning' | 'info';

export interface Diagnostic {
    severity: Severity;
    message: string;
    source?: string;
    location?: string;
    code?: string;
    /** What to do about it, when strata knows (docs/design/diagnostic-guidance.md). */
    hint?: string;
    /** The document in `source` it is about, `kind/name`, when strata knows (CLI 2.20). */
    document?: string;
    /**
     * With `validate --spans` (CLI 2.20): the field it is about, or for a missing field its nearest parent; `null`
     * where strata cannot tell. Absent from an older CLI.
     */
    span?: Span | null;
    /** Obvious changes that settle it, best first (CLI 2.20): the editor's quick fixes. */
    fixes?: Fix[];
}

/** A quick fix from `strata validate`: what it does, and with `--spans` the text edits that do it. */
export interface Fix {
    title: string;
    action: 'replace' | 'remove';
    location: string;
    value?: string;
    expected?: string;
    /** With `--spans`: the edits; `null` where the file does not allow a tidy edit (a flow list, the only entry). */
    edits?: TextEdit[] | null;
}

/** One text edit: put `text` in place of `span`; an empty `text` deletes. */
export interface TextEdit {
    span: Span;
    text: string;
}

export interface Summary {
    errors: number;
    warnings: number;
    info: number;
    documents?: number;
}

export interface Envelope<T> {
    ok: boolean;
    command: string;
    version: string;
    context: Record<string, string>;
    summary: Summary;
    diagnostics: Diagnostic[];
    data: T;
}

/** One edge from `strata graph edges`'s `data.edges` — mirrors `GraphEdge` in graph_controller.py. */
/**
 * Where a reference or a document name sits in its file (`strata graph ... --spans`, CLI 2.20): 1-based lines and
 * columns, the end exclusive, columns in UTF-16 units as VS Code counts them.
 */
export interface Span {
    line: number;
    column: number;
    end_line: number;
    end_column: number;
}

/** One place `strata graph rename` writes the new name (CLI 2.20): `path` is relative to the solution root. */
export interface RenameEdit {
    path: string;
    span: Span;
    text: string;
    document: string;
    location: string;
    via: string;
}

/** `strata graph rename`'s `data`: the edits, and the other places the old name is written. */
export interface RenameData {
    kind: string;
    name: string;
    new_name: string;
    edits: RenameEdit[];
    mentions: { path: string; span: Span; line: string }[];
    written: string[];
}

/** Where a token's value is declared: `values tokens`' `source`. */
export interface TokenSource {
    kind: string;
    name: string;
    /** Relative to the solution root, absolute when outside it. */
    path: string;
}

/** One token as one deployment resolves it (`strata values tokens`, CLI 2.20). */
export interface TokenRow {
    /** `kind:key`, as written between `${` and `}`. */
    token: string;
    kind: string;
    key: string;
    deployment: string;
    store: string | null;
    /** The value when the documents hold it; never a secret's. */
    value: string | null;
    /** What the store is asked for; masked for a constant secret. */
    ref: string | null;
    description: string | null;
    source: TokenSource | null;
    span?: Span | null;
}

export interface TokenData {
    deployments: string[];
    tokens: TokenRow[];
}

export interface GraphEdge {
    source_kind: string;
    source_name: string;
    /** Absolute. */
    source_path: string;
    /** The source file relative to the solution root; absent from a CLI before `strata graph` became a group. */
    path?: string;
    location: string;
    target_kind: string;
    target_name: string;
    resolved: boolean;
    /**
     * How the edge was found: an annotated field (`reference`), a `store: artifact` variable (`store`), a version
     * pin (`pin`) or a `${value:}`/`${artifact:}` token (`token`). Absent from an older CLI; treat as
     * `reference`.
     */
    via?: GraphEdgeVia;
    /**
     * With `--spans` (CLI 2.20): where the source file names the target; `null` where it does not (a field inherited
     * through `extends`). Absent from an older CLI, or a call without `--spans`.
     */
    span?: Span | null;
}

export type GraphEdgeVia = 'reference' | 'store' | 'pin' | 'token';

export interface GraphData {
    edges: GraphEdge[];
}

/**
 * Why `strata graph unreferenced` lists a document: reached by no deployment, a partial base nothing extends, a
 * version document no deployment lists, an artifact no document names. A newer CLI may add one; show it as written.
 */
export type UnreferencedReason = 'unreferenced' | 'base_unused' | 'version_unlisted' | 'artifact_unreferenced';

/** One `strata graph unreferenced` row: a cleanup candidate. */
export interface UnreferencedRow {
    kind: string;
    name: string;
    /** Relative to the solution root; an older CLI (`graph --unreferenced`) gave the absolute path here. */
    path: string;
    /** Absolute; absent from an older CLI. */
    source_path?: string;
    reason: UnreferencedReason | string;
}

export interface UnreferencedData {
    unreferenced: UnreferencedRow[];
}

/** The layer segments a document's folder gives: the path convention it matches, and its values (CLI 2.17). */
export interface NodeLayers {
    follows: string;
    segments: Record<string, string>;
}

/**
 * One `strata graph nodes` row: every document, with how many edges leave it and point at it (2.16), and what a view
 * groups it by (2.17; absent before).
 */
export interface GraphNodeRow {
    kind: string;
    name: string;
    /** Relative to the solution root. */
    path: string;
    /** Absolute. */
    source_path: string;
    in: number;
    out: number;
    tenant?: string | null;
    tenants?: string[];
    partial?: boolean;
    layers?: NodeLayers | null;
    labels?: Record<string, unknown> | null;
    tags?: unknown[] | null;
    unreferenced?: string | null;
    /** With `--spans` (CLI 2.20): where the document's `meta.name` value is; `null` when the file does not write it. */
    name_span?: Span | null;
}

/** One `spec.paths` convention's segments, for the levels of a grouping by layers (CLI 2.17). */
export interface ConventionLevels {
    name: string;
    segments: { name: string; description: string | null }[];
}

export interface GraphNodesData {
    nodes: GraphNodeRow[];
    /** CLI 2.17 or later. */
    conventions?: ConventionLevels[];
    /** With `--edges` (CLI 2.17 or later). */
    edges?: GraphEdge[];
}

/** One `strata deploy list` row (`DeploymentSummary` in deployment_resolution.py). */
export interface DeploymentRow {
    name: string;
    workspace: string | null;
    extends: string | null;
    tenant: string | null;
    /** Every version document the deployment lists, through `extends` (docs/design/version-composition.md V16). */
    versions: string[];
    ring: string | null;
    order: number | null;
    wave: string | null;
    environments: string[];
    partial: boolean;
    source: string;
}

export interface ReadinessProblem {
    code: string;
    message: string;
}

/** One `strata integration list` row (`_row_json` in integration_command.py). */
export interface IntegrationRow {
    name: string;
    type: string;
    declared: boolean;
    registered: boolean;
    enabled: boolean;
    required: boolean;
    local_tool: boolean;
    command: string | null;
    available: boolean | null;
    required_version: string | null;
    installed_version: string | null;
    connection_check: boolean;
    ok: boolean;
    credential_holder: boolean;
    problems: ReadinessProblem[];
    used_for: string[];
    source: string | null;
}

/** `ManifestPolicyResultModel`, as recorded in policy_results.json. */
export interface PolicyResult {
    policy_name: string;
    policy_type: string;
    phase: string;
    enforcement: string;
    passed: boolean;
    violations: string[];
}

/** One `strata policy list` row. */
export interface PolicyRow {
    name: string;
    phase: string;
    enforcement: string;
    backing: string;
    check: boolean;
    findings: boolean;
    last_result: PolicyResult | null;
}

/** `strata policy findings` data: one of three shapes, told apart by its keys. */
export interface CveFindingsData {
    policy: string;
    scanner: string;
    scanner_version: string;
    severities: string[];
    findings: {
        vulnerability_id: string;
        severity: string;
        package_name: string;
        installed_version: string;
        fixed_version: string | null;
        allowlisted: boolean;
    }[];
}

export interface CheckovFindingsData {
    policy: string;
    scanner_version: string | null;
    framework: string;
    severities: string[];
    nothing: string | null;
    targets: {
        target: string;
        path: string | null;
        missing: string | null;
        findings: {
            check_id: string;
            check_name: string;
            resource: string;
            file_path: string;
            file_line_range: number[] | null;
            severity: string;
            unrated: boolean;
        }[];
    }[];
}

export interface ImageFindingsData {
    policy: string;
    integration: string;
    severities: string[];
    images: {
        image: string;
        platform_name: string | null;
        status: string;
        detail: string | null;
        issues: {
            id: string;
            severity: string;
            cve_id: string | null;
            package: string | null;
            link: string | null;
            allowlisted: boolean;
        }[];
    }[];
}

export type FindingsData = CveFindingsData | CheckovFindingsData | ImageFindingsData;

/** The CLI itself could not be found on `strata.cliPath` (ENOENT), nor in a workspace `.venv`. */
export class StrataCLINotFoundError extends Error {
    constructor(cliPath: string) {
        super(`strata CLI not found (looked for '${cliPath}'). Set "strata.cliPath" if it is not on PATH or in a workspace .venv.`);
    }
}

/** The CLI ran but failed in a way that produced no parseable envelope. */
export class StrataCLIError extends Error {
    constructor(
        message: string,
        public readonly stderr: string,
        /** Whether its answer was more than the call's `maxBuffer`, so it was cut off unread. */
        public readonly tooLarge = false,
    ) {
        super(message);
    }
}

/** The most a call reads of the CLI's answer. */
const MAX_BUFFER = 10 * 1024 * 1024;
/** The most `graph nodes --edges` may answer: every document and every edge at once. */
const GRAPH_VIEW_MAX_BUFFER = 256 * 1024 * 1024;

const DEFAULT_CLI_PATH = 'strata';
const VENV_DIR_NAMES = ['.venv', 'venv'];

function getConfiguredCliPath(): string {
    return vscode.workspace.getConfiguration('strata').get<string>('cliPath', DEFAULT_CLI_PATH);
}

/** A `strata` binary inside a workspace-local virtualenv, if one exists. Only consulted when `strata.cliPath` is left at its default. */
function findVenvCliPath(cwd: string): string | undefined {
    const binDir = process.platform === 'win32' ? 'Scripts' : 'bin';
    const exeName = process.platform === 'win32' ? 'strata.exe' : 'strata';

    for (const venvName of VENV_DIR_NAMES) {
        const candidate = path.join(cwd, venvName, binDir, exeName);
        if (fs.existsSync(candidate)) {
            return candidate;
        }
    }
    return undefined;
}

/** Resolve the CLI path to invoke: an explicit `strata.cliPath` always wins, else fall back to a workspace `.venv`/`venv`, else plain `strata` on PATH. */
function resolveCliPath(cwd: string): string {
    const configured = getConfiguredCliPath();
    if (configured !== DEFAULT_CLI_PATH) {
        return configured;
    }
    return findVenvCliPath(cwd) ?? DEFAULT_CLI_PATH;
}

/** Node attaches `.stdout`/`.stderr`/`.code` to the rejection of a failed `execFile`. */
interface ExecFileError extends Error {
    code?: string | number;
    stdout?: string;
    stderr?: string;
}

export class StrataClient {
    /** Whether the CLI takes `graph nodes --spans`: unknown until asked, `false` once it refused this session. */
    private _spans: boolean | undefined;
    /** The same for `validate --spans`. */
    private _validateSpans: boolean | undefined;
    /** Whether the CLI has `values tokens`: unknown until first asked. */
    private _tokens: boolean | undefined;

    constructor(private readonly cwd: string) { }

    /** Run one `strata` subcommand and parse its JSON envelope. */
    private async run<T>(args: string[], maxBuffer = MAX_BUFFER): Promise<Envelope<T>> {
        const cliPath = resolveCliPath(this.cwd);
        const [command, ...rest] = cliPath.split(' ');

        try {
            const { stdout } = await execFileAsync(command, [...rest, ...args, '--output', 'json'], {
                cwd: this.cwd,
                maxBuffer,
            });
            return JSON.parse(stdout) as Envelope<T>;
        } catch (err) {
            const error = err as ExecFileError;
            if (error.code === 'ENOENT') {
                throw new StrataCLINotFoundError(cliPath);
            }
            // Exit codes 2/3 still print a complete JSON envelope on stdout —
            // only a crash before the command ran produces nothing parseable.
            if (error.stdout && error.stdout.trim().length > 0) {
                try {
                    return JSON.parse(error.stdout) as Envelope<T>;
                } catch {
                    // fall through to the generic failure below
                }
            }
            throw new StrataCLIError(error.message, error.stderr ?? '', error.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER');
        }
    }

    /**
     * `strata validate [path] --spans` — the whole solution, never one file (v2 has no `-f`), each finding placed in
     * its file. A CLI before 2.20 rejects `--spans`: it is asked again without, and not asked for spans again this
     * session.
     */
    async validate(path?: string): Promise<Envelope<Record<string, never>>> {
        const spans = this._validateSpans !== false;
        try {
            const envelope = await this.run<Record<string, never>>([
                'validate',
                ...(path ? [path] : []),
                ...(spans ? ['--spans'] : []),
            ]);
            if (spans) this._validateSpans = true;
            return envelope;
        } catch (err) {
            if (spans && err instanceof StrataCLIError && /no such option:?\s*['"]?--spans/i.test(err.stderr)) {
                this._validateSpans = false;
                return this.validate(path);
            }
            throw err;
        }
    }

    /**
     * `strata graph edges [--path path]` — every cross-document reference, resolved or not.
     *
     * The extension is versioned apart from the CLI and runs whatever `strata` it finds, so the CLI may predate
     * `strata graph` becoming a group (ADR-0069). Such a CLI reads `edges` as its positional PATH and still answers
     * with an envelope, whose `command` is `graph` rather than `graph edges`: then the old form is asked instead.
     * Given a path, such a CLI rejects `--path` before printing any envelope: that failure is tried against the old
     * form too. One extra call, only against an old CLI, and no version number to keep in step.
     */
    async graph(path?: string): Promise<Envelope<GraphData>> {
        return this.withLegacyFallback<GraphData>(
            ['graph', 'edges', ...(path ? ['--path', path] : [])],
            ['graph', ...(path ? [path] : [])],
        );
    }

    /**
     * `strata graph unreferenced [--path path]` — the documents nothing uses (cleanup candidates).
     *
     * Against a CLI from before ADR-0069 the same fallback as `graph()`: it reads `unreferenced` as its PATH and
     * answers with `command: 'graph'`, so the old `graph --unreferenced` is asked instead.
     */
    async unreferenced(path?: string): Promise<Envelope<UnreferencedData>> {
        return this.withLegacyFallback<UnreferencedData>(
            ['graph', 'unreferenced', ...(path ? ['--path', path] : [])],
            ['graph', '--unreferenced', ...(path ? [path] : [])],
        );
    }

    /**
     * Ask `current`; ask `legacy` (the form before ADR-0069) when the answer comes from an old CLI: an envelope
     * whose `command` is `graph`, or a failure with no envelope at all (an old CLI rejecting `--path`). When the
     * legacy form fails too, the first failure is the one reported: against a new CLI it is the real one.
     */
    private async withLegacyFallback<T>(current: string[], legacy: string[]): Promise<Envelope<T>> {
        let envelope: Envelope<T>;
        try {
            envelope = await this.run<T>(current);
        } catch (err) {
            if (!(err instanceof StrataCLIError)) throw err;
            try {
                return await this.run<T>(legacy);
            } catch {
                throw err;
            }
        }
        return envelope.command === 'graph' ? this.run<T>(legacy) : envelope;
    }

    /**
     * `strata graph nodes [--path path]` — every document, including one that names nothing; `undefined` from a CLI
     * without the command (before 2.16). Such a CLI reads `nodes` as a PATH: it either answers as the old `graph`
     * (`command: 'graph'`) or fails, and there is no older form to ask.
     */
    async nodes(path?: string): Promise<Envelope<GraphNodesData> | undefined> {
        try {
            const envelope = await this.run<GraphNodesData>(['graph', 'nodes', ...(path ? ['--path', path] : [])]);
            return envelope.command === 'graph nodes' ? envelope : undefined;
        } catch (err) {
            if (err instanceof StrataCLIError) return undefined;
            throw err;
        }
    }

    /**
     * `strata graph nodes --edges` (CLI 2.17): every document with what the Graph view groups it by, and every edge,
     * in one run. `'unsupported'` from an older CLI: 2.16 rejects `--edges` as an unknown option (exit 2, no
     * envelope), and one from before 2.16 reads `nodes` as a PATH and answers as `graph`. Any other failure is thrown.
     */
    async graphView(path?: string): Promise<Envelope<GraphNodesData> | 'unsupported' | 'tooLarge'> {
        const spans = this._spans !== false;
        try {
            const envelope = await this.run<GraphNodesData>(
                ['graph', 'nodes', '--edges', ...(spans ? ['--spans'] : []), ...(path ? ['--path', path] : [])],
                GRAPH_VIEW_MAX_BUFFER,
            );
            if (spans && envelope.command === 'graph nodes') this._spans = true;
            return envelope.command === 'graph nodes' ? envelope : 'unsupported';
        } catch (err) {
            // A CLI before 2.20 knows `--edges` but not `--spans`: ask again without it, and stop asking this session.
            if (spans && err instanceof StrataCLIError && /no such option:?\s*['"]?--spans/i.test(err.stderr)) {
                this._spans = false;
                return this.graphView(path);
            }
            if (err instanceof StrataCLIError && /no such option/i.test(err.stderr)) return 'unsupported';
            // More than even its larger buffer holds: the separate calls each answer less.
            if (err instanceof StrataCLIError && err.tooLarge) return 'tooLarge';
            throw err;
        }
    }

    /**
     * `strata values tokens --spans`: what every token can name, per deployment that is not partial, read from the
     * documents alone. `'unsupported'` from a CLI before 2.20, which has no such command (exit 2, no envelope); it is
     * not asked again this session.
     */
    async valueTokens(): Promise<Envelope<TokenData> | 'unsupported'> {
        if (this._tokens === false) return 'unsupported';
        try {
            const envelope = await this.run<TokenData>(['values', 'tokens', '--spans'], GRAPH_VIEW_MAX_BUFFER);
            this._tokens = true;
            return envelope;
        } catch (err) {
            if (err instanceof StrataCLIError && /no such command:?\s*['"]?tokens/i.test(err.stderr)) {
                this._tokens = false;
                return 'unsupported';
            }
            throw err;
        }
    }

    /**
     * `strata graph rename KIND/NAME NEW_NAME` without `--write`: the edits that rename the document and every
     * reference to it. A refusal (exit 2 or 3) is an envelope with `ok: false` and its findings. `'unsupported'` from
     * a CLI before 2.20, whose `graph` group reads `rename` as an old flat `PATH` and fails without an envelope.
     */
    async renameDocument(kind: string, name: string, newName: string): Promise<Envelope<RenameData> | 'unsupported'> {
        try {
            const envelope = await this.run<RenameData>(['graph', 'rename', `${kind}/${name}`, newName]);
            return envelope.command === 'graph rename' ? envelope : 'unsupported';
        } catch (err) {
            if (err instanceof StrataCLIError && /was replaced by|no such command/i.test(err.stderr)) return 'unsupported';
            throw err;
        }
    }

    /** `strata sln update` — rewrites `.strata/` and creates missing scaffold files; never overwrites a user-owned one. */
    async slnUpdate(): Promise<Envelope<Record<string, never>>> {
        return this.run<Record<string, never>>(['sln', 'update']);
    }

    /** `strata deploy list` — every deployment, partial bases marked. */
    async deploymentList(): Promise<Envelope<{ deployments: DeploymentRow[] }>> {
        return this.run(['deploy', 'list']);
    }

    /** `strata integration list [--deployment D]` — local readiness; offline. */
    async integrationList(deployment?: string): Promise<Envelope<{ integrations: IntegrationRow[] }>> {
        return this.run(['integration', 'list', ...(deployment ? ['--deployment', deployment] : [])]);
    }

    /** `strata integration check NAME [--deployment D]` — readiness plus the connection check. */
    async integrationCheck(name: string, deployment?: string): Promise<Envelope<unknown>> {
        return this.run(['integration', 'check', name, ...(deployment ? ['--deployment', deployment] : [])]);
    }

    /** `strata policy list D` — configured policies with their last recorded result; offline. */
    async policyList(deployment: string): Promise<Envelope<{ policies: PolicyRow[] }>> {
        return this.run(['policy', 'list', deployment]);
    }

    /** `strata policy check D [--policy N]` — evaluates now and records the results. */
    async policyCheck(deployment: string, policy?: string): Promise<Envelope<{ checked: string[] }>> {
        return this.run(['policy', 'check', deployment, ...(policy ? ['--policy', policy] : [])]);
    }

    /** `strata policy findings D --policy N` — itemised findings, read-only. */
    async policyFindings(deployment: string, policy: string): Promise<Envelope<FindingsData>> {
        return this.run(['policy', 'findings', deployment, '--policy', policy]);
    }

    /** `strata version` — a bare string, not an envelope. */
    async version(): Promise<string> {
        const cliPath = resolveCliPath(this.cwd);
        const [command, ...rest] = cliPath.split(' ');
        const { stdout } = await execFileAsync(command, [...rest, 'version'], { cwd: this.cwd });
        return stdout.trim();
    }
}
