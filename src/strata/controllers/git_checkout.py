#!/usr/bin/env python3
"""Shared git checkout sync — clone-if-absent, then fetch + reset to a known
remote ref (docs/design/audit-commands.md's "Read mechanism — reuse, not
reimplement, the push side's fetch+reset").

Extracted from `audit_push.py`'s own private `_ensure_checkout()` (docs/design/audit-trail.md,
"The git sink") once a second caller needed the
exact same behaviour: `strata audit status`'s read-only checkout
(docs/design/audit-commands.md's Phase 3, `controllers/audit_read.py`) needs
the identical clone/fetch/reset sequence, with none of `audit_push.py`'s
write-specific steps (`_configure_identity()`, `git add`, `git commit`,
`git push`). Same "fetch and push are one capability" instinct
`remote_resolution.py`'s own docstring already states for credential
handling, applied here to the sync mechanics themselves — not duplicated
logic between a push module and a read module.

**`fetch`/`env` (found missing on review, 2026-10-08)** — `remote_resolution.
resolve_remote()` already honours both `RemoteFetch.EXTERNAL` (never attempts
its own clone; raises naming the expected checkout path) and `auth`/
`resolved_values`-derived credentials for a plain read. This module's two
callers (`audit_push.py`, `audit_read.py`) did neither — every audit git
operation always attempted an ambient, unauthenticated `git clone` of
`remote.url` regardless of `remote.fetch`/`remote.integration`, silently
ignoring both. `fetch` defaults to `RemoteFetch.STRATA` and `env` to `None`,
so every pre-existing call site (none of which knew about either) keeps
today's behaviour exactly.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from strata.models.solution_model import RemoteFetch
from strata.utils.transport import run_command

_GIT_TIMEOUT = 300


@dataclass(frozen=True)
class SyncResult:
    """The outcome of a checkout sync attempt. Never raised — each caller
    (`audit_push.py`'s `PushResult`, `audit_read.py`'s `AuditReadError`)
    decides how to surface a failure in its own vocabulary."""

    success: bool
    detail: str = ""
    #: `False` when `branch` does not exist on the remote and the caller asked for no fallback.
    branch_found: bool = True


def ensure_synced_checkout(
    url: str,
    branch: str,
    checkout_path: Path,
    *,
    fetch: RemoteFetch = RemoteFetch.STRATA,
    env: Mapping[str, str] | None = None,
    fallback_to_default: bool = True,
    shallow: bool = False,
) -> SyncResult:
    """Clone if absent, then always fetch + reset to a known-good remote ref —
    `origin/<branch>` when it already exists, else the remote's default branch.

    Never leaves stale local-only commits from a previous failed attempt
    sitting on HEAD — every call starts from a ref the remote actually has.
    Used identically by a push destination (always refreshed immediately
    before writing) and a read-only checkout (always refreshed immediately
    before globbing) — neither trusts an existing checkout indefinitely,
    unlike `resolve_remote()`'s pinned-ref read-path caching, which
    deliberately does (a pinned ref's content cannot change out from under
    it; a mutable branch tip can).

    Args:
        fetch: `remote.fetch` — `RemoteFetch.EXTERNAL` means CI/a developer
            is responsible for placing `checkout_path` themselves; this
            function must never attempt its own clone in that case, matching
            `remote_resolution.resolve_remote()`'s own handling of the same
            field for a plain (non-audit) remote read.
        env: Merged into every network-touching git subprocess call
            (`clone`/`fetch`) — `remote.integration`'s resolved credentials,
            via `strata.integrations.git_push.credential_env()`. `None`
            (default) preserves today's ambient-only behaviour exactly.
        fallback_to_default: When `branch` does not exist on the remote,
            reset to the remote's default branch (`True`, what a push wants:
            its first push creates `branch` from there) or leave the checkout
            alone and report `branch_found=False` (what a read wants: the
            default branch's files are not `branch`'s).
        shallow: Fetch only the tip of `branch`, nothing else (`_sync_shallow()`): what a read checkout wants, since
            it reads only the tip's files and in CI is cloned afresh on every run (docs/design/deployed-state.md, D3).
            Never falls back to the default branch; `fetch` is ignored, since only strata's own read checkout asks
            for it. A push keeps the full checkout: it commits and rebases.
    """
    if shallow:
        return _sync_shallow(url, branch, checkout_path, env=env)
    if not checkout_path.exists():
        if fetch is RemoteFetch.EXTERNAL:
            return SyncResult(
                False,
                f"fetch: external, expected an existing checkout at '{checkout_path}', but nothing is there. "
                "Make sure your CI checkout step (or a manual git clone/copy) places it at exactly this path "
                "before running strata.",
            )
        checkout_path.parent.mkdir(parents=True, exist_ok=True)
        clone_result = run_command(["git", "clone", url, str(checkout_path)], env=env, timeout=_GIT_TIMEOUT)
        if not clone_result.is_successful:
            return SyncResult(False, f"'git clone {url}' failed: {clone_result.stderr.strip()}")

    fetch_result = run_command(["git", "fetch", "origin"], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT)
    if not fetch_result.is_successful:
        return SyncResult(False, f"'git fetch origin' failed: {fetch_result.stderr.strip()}")

    reset_ref = f"origin/{branch}"
    verify_result = run_command(
        ["git", "rev-parse", "--verify", reset_ref], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT
    )
    if not verify_result.is_successful:
        if not fallback_to_default:
            return SyncResult(True, branch_found=False)
        # branch doesn't exist upstream yet — fall back to the remote's default branch
        default_verify = run_command(
            ["git", "rev-parse", "--verify", "origin/HEAD"], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT
        )
        if not default_verify.is_successful:
            # a brand-new, completely empty remote (no commits at all) — nothing to
            # reset to; the fresh clone/existing checkout is already the correct
            # starting state.
            return SyncResult(True)
        reset_ref = "origin/HEAD"

    reset_result = run_command(["git", "reset", "--hard", reset_ref], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT)
    if not reset_result.is_successful:
        return SyncResult(False, f"'git reset --hard {reset_ref}' failed: {reset_result.stderr.strip()}")
    return SyncResult(True)


def _sync_shallow(url: str, branch: str, checkout_path: Path, *, env: Mapping[str, str] | None) -> SyncResult:
    """Bring `checkout_path` to the tip of `branch` on `url`, fetching that one commit only.

    `git init` plus a remote instead of `git clone`: a clone of a branch that does not exist fails, and the read must
    tell that case (no record pushed yet) from a real failure. `git ls-remote` asks first, so a missing branch is
    `branch_found=False`, and the fetch then takes only `branch`, at depth 1. An existing checkout, including a full
    clone an older strata made, is refreshed the same way, with its `origin` pointed at `url`.
    """
    if not (checkout_path / ".git").exists():
        checkout_path.mkdir(parents=True, exist_ok=True)
        init_result = run_command(["git", "init", "-q"], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT)
        if not init_result.is_successful:
            return SyncResult(False, f"'git init' failed: {init_result.stderr.strip()}")
    remote_result = run_command(["git", "remote"], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT)
    if not remote_result.is_successful:
        return SyncResult(False, f"'git remote' failed: {remote_result.stderr.strip()}")
    verb = "set-url" if "origin" in remote_result.stdout.split() else "add"
    origin_result = run_command(
        ["git", "remote", verb, "origin", url], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT
    )
    if not origin_result.is_successful:
        return SyncResult(False, f"'git remote {verb} origin {url}' failed: {origin_result.stderr.strip()}")

    ls_result = run_command(
        ["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        cwd=checkout_path,
        env=env,
        timeout=_GIT_TIMEOUT,
    )
    if not ls_result.is_successful:
        return SyncResult(False, f"'git ls-remote {url}' failed: {ls_result.stderr.strip()}")
    if not ls_result.stdout.strip():
        return SyncResult(True, branch_found=False)

    tracking = f"refs/remotes/origin/{branch}"
    fetch_result = run_command(
        ["git", "fetch", "--depth", "1", "origin", f"+refs/heads/{branch}:{tracking}"],
        cwd=checkout_path,
        env=env,
        timeout=_GIT_TIMEOUT,
    )
    if not fetch_result.is_successful:
        return SyncResult(False, f"'git fetch --depth 1 origin {branch}' failed: {fetch_result.stderr.strip()}")
    reset_result = run_command(["git", "reset", "--hard", tracking], cwd=checkout_path, env=env, timeout=_GIT_TIMEOUT)
    if not reset_result.is_successful:
        return SyncResult(False, f"'git reset --hard origin/{branch}' failed: {reset_result.stderr.strip()}")
    return SyncResult(True)
