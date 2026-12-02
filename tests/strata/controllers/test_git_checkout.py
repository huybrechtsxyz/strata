#!/usr/bin/env python3
"""Tests for `git_checkout.ensure_synced_checkout` (docs/design/
audit-commands.md's "Read mechanism — reuse, not reimplement, the push
side's fetch+reset").

Extracted from `audit_push.py`'s own `_ensure_checkout()` once
`strata audit status`'s read-only checkout needed the identical behaviour
(docs/design/audit-commands.md's Phase 2) — these are the direct unit
tests the logic never had in isolation before the extraction (it was only
exercised indirectly via `test_audit_push.py`'s `push_audit_files()`
round-trips). Mirrors that file's own style: mocked `run_command` for the
branching logic, one real end-to-end test against a real local bare repo.
"""

import subprocess
from pathlib import Path

import pytest

from strata.controllers import git_checkout as git_checkout_module
from strata.controllers.git_checkout import ensure_synced_checkout
from strata.utils.transport import CommandResult


def _capture(monkeypatch):
    captured: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        captured.append(list(args))
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    return captured


# ---------------------------------------------------------------------------
# Mocked-command tests
# ---------------------------------------------------------------------------


def test_fresh_checkout_clones_then_fetches_and_resets(tmp_path: Path, monkeypatch):
    captured = _capture(monkeypatch)
    checkout_path = tmp_path / "checkout"

    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path)

    assert result.success is True
    assert captured[0][:2] == ["git", "clone"]
    assert captured[1][:2] == ["git", "fetch"]
    assert captured[2] == ["git", "rev-parse", "--verify", "origin/main"]
    assert captured[3] == ["git", "reset", "--hard", "origin/main"]


def test_existing_checkout_is_not_cloned_again(tmp_path: Path, monkeypatch):
    captured = _capture(monkeypatch)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path)

    assert result.success is True
    assert not any("clone" in c for c in captured)
    assert captured[0][:2] == ["git", "fetch"]


def test_branch_not_yet_on_remote_falls_back_to_origin_head(tmp_path: Path, monkeypatch):
    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[:3] == ["git", "rev-parse", "--verify"] and args[3] == "origin/missing-branch":
            return CommandResult(returncode=1, stdout="", stderr="fatal: unknown revision")
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout("https://example.com/org/repo.git", "missing-branch", checkout_path)

    assert result.success is True


def test_branch_not_on_remote_without_fallback_reports_it_and_does_not_reset(tmp_path: Path, monkeypatch):
    """A read must not show the default branch's files as the missing branch's."""
    captured: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        captured.append(list(args))
        if args[:3] == ["git", "rev-parse", "--verify"] and args[3] == "origin/missing-branch":
            return CommandResult(returncode=1, stdout="", stderr="fatal: unknown revision")
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout(
        "https://example.com/org/repo.git", "missing-branch", checkout_path, fallback_to_default=False
    )

    assert (result.success, result.branch_found) == (True, False)
    assert not any(args[:2] == ["git", "reset"] for args in captured)
    assert ["git", "rev-parse", "--verify", "origin/HEAD"] not in captured


def test_completely_empty_remote_succeeds_without_a_reset(tmp_path: Path, monkeypatch):
    """No commits exist anywhere upstream yet — nothing to reset to, but not a failure."""

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[:2] == ["git", "rev-parse"]:
            return CommandResult(returncode=1, stdout="", stderr="fatal: unknown revision")
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path)

    assert result.success is True


def test_clone_failure_short_circuits_before_any_fetch(tmp_path: Path, monkeypatch):
    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if "clone" in args:
            return CommandResult(returncode=1, stdout="", stderr="fatal: could not read")
        raise AssertionError("should not run further commands after a clone failure")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", tmp_path / "checkout")

    assert result.success is False
    assert "clone" in result.detail


def test_fetch_failure_is_reported(tmp_path: Path, monkeypatch):
    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[:2] == ["git", "fetch"]:
            return CommandResult(returncode=1, stdout="", stderr="fatal: could not read from remote")
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path)

    assert result.success is False
    assert "fetch" in result.detail


def test_reset_failure_is_reported(tmp_path: Path, monkeypatch):
    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        if args[:2] == ["git", "reset"]:
            return CommandResult(returncode=1, stdout="", stderr="fatal: could not reset")
        return CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    checkout_path = tmp_path / "checkout"
    checkout_path.mkdir()

    result = ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path)

    assert result.success is False
    assert "reset" in result.detail


# ---------------------------------------------------------------------------
# Real end-to-end test — a real local bare git repository
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shallow mode — the read checkout (docs/design/deployed-state.md, D3)
# ---------------------------------------------------------------------------


def _capture_with(monkeypatch, stdout_for: dict[str, str]):
    """Like `_capture()`, with a stdout per git subcommand (`ls-remote`, `remote`)."""
    captured: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        captured.append(list(args))
        return CommandResult(returncode=0, stdout=stdout_for.get(args[1], ""), stderr="")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)
    return captured


def test_shallow_fresh_checkout_fetches_only_the_branch_tip(tmp_path: Path, monkeypatch):
    captured = _capture_with(monkeypatch, {"ls-remote": "abc123\trefs/heads/audit\n"})
    checkout_path = tmp_path / "checkout"

    result = ensure_synced_checkout("https://example.com/org/repo.git", "audit", checkout_path, shallow=True)

    assert result.success and result.branch_found
    assert captured == [
        ["git", "init", "-q"],
        ["git", "remote"],
        ["git", "remote", "add", "origin", "https://example.com/org/repo.git"],
        ["git", "ls-remote", "--heads", "origin", "refs/heads/audit"],
        ["git", "fetch", "--depth", "1", "origin", "+refs/heads/audit:refs/remotes/origin/audit"],
        ["git", "reset", "--hard", "refs/remotes/origin/audit"],
    ]
    assert not any("clone" in call for call in captured)


def test_shallow_existing_checkout_repoints_origin_instead_of_adding_it(tmp_path: Path, monkeypatch):
    captured = _capture_with(monkeypatch, {"remote": "origin\n", "ls-remote": "abc123\trefs/heads/main\n"})
    checkout_path = tmp_path / "checkout"
    (checkout_path / ".git").mkdir(parents=True)

    ensure_synced_checkout("https://example.com/org/repo.git", "main", checkout_path, shallow=True)

    assert captured[0] == ["git", "remote"]
    assert captured[1] == ["git", "remote", "set-url", "origin", "https://example.com/org/repo.git"]


def test_shallow_missing_branch_reports_it_without_fetching(tmp_path: Path, monkeypatch):
    captured = _capture_with(monkeypatch, {})

    result = ensure_synced_checkout("https://example.com/org/repo.git", "audit", tmp_path / "c", shallow=True)

    assert result.success and not result.branch_found
    assert not any(call[1] in ("fetch", "reset") for call in captured)


def test_shallow_ls_remote_failure_is_reported(tmp_path: Path, monkeypatch):
    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        failed = args[1] == "ls-remote"
        return CommandResult(returncode=1 if failed else 0, stdout="", stderr="auth failed" if failed else "")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)

    result = ensure_synced_checkout("https://example.com/org/repo.git", "audit", tmp_path / "c", shallow=True)

    assert not result.success
    assert "ls-remote" in result.detail and "auth failed" in result.detail


def test_shallow_git_remote_failure_is_reported_not_hidden_behind_remote_add(tmp_path: Path, monkeypatch):
    captured: list[list[str]] = []

    def _fake_run_command(args, *, cwd=None, env=None, timeout=60, input=None, line_callback=None):
        captured.append(list(args))
        failed = list(args) == ["git", "remote"]
        return CommandResult(returncode=1 if failed else 0, stdout="", stderr="not a git repository" if failed else "")

    monkeypatch.setattr(git_checkout_module, "run_command", _fake_run_command)

    result = ensure_synced_checkout("https://example.com/org/repo.git", "audit", tmp_path / "c", shallow=True)

    assert not result.success
    assert result.detail == "'git remote' failed: not a git repository"
    assert captured[-1] == ["git", "remote"]


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, timeout=10, check=False)
        return True
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
@pytest.mark.slow
def test_real_sync_round_trip(tmp_path: Path):
    """Real clone -> fetch -> reset against a real local bare repository, run
    twice: once against a genuinely empty remote (no commits at all), once
    after a real commit lands on the branch — confirming both the "nothing
    to reset to yet" path and the ordinary fetch+reset path actually work,
    not just that the right subprocess args were assembled."""
    bare_repo = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_repo)], check=True, capture_output=True)
    checkout_path = tmp_path / "checkout"

    first = ensure_synced_checkout(str(bare_repo), "main", checkout_path)
    assert first.success, first.detail
    assert (checkout_path / ".git").exists()

    # Make a real commit land on the remote via an independent clone, then
    # confirm a second sync of the SAME checkout picks it up.
    other_clone = tmp_path / "other-clone"
    subprocess.run(["git", "clone", str(bare_repo), str(other_clone)], check=True, capture_output=True)
    (other_clone / "file.txt").write_text("hello")
    subprocess.run(["git", "-C", str(other_clone), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(other_clone), "-c", "user.name=t", "-c", "user.email=t@t.com", "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(other_clone), "push", "origin", "main"], check=True, capture_output=True)

    second = ensure_synced_checkout(str(bare_repo), "main", checkout_path)
    assert second.success, second.detail
    assert (checkout_path / "file.txt").exists()
    assert (checkout_path / "file.txt").read_text() == "hello"


def _commit(clone: Path, name: str, content: str) -> None:
    (clone / name).write_text(content)
    subprocess.run(["git", "-C", str(clone), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@t.com", "commit", "-m", name],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(clone), "push", "origin", "HEAD:audit"], check=True, capture_output=True)


@pytest.mark.skipif(not _git_available(), reason="git not on PATH")
@pytest.mark.slow
def test_real_shallow_sync_reads_the_tip_with_one_commit_of_history(tmp_path: Path):
    """Against a real bare repository: a missing branch is reported, then the tip is fetched with depth 1, and a
    later sync of the same checkout picks up a newer tip."""
    bare_repo = tmp_path / "bare.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_repo)], check=True, capture_output=True)
    checkout_path = tmp_path / "checkout"
    url = bare_repo.as_uri()  # file://, so git honours --depth (it ignores it for a plain local path)

    missing = ensure_synced_checkout(url, "audit", checkout_path, shallow=True)
    assert missing.success and not missing.branch_found, missing.detail

    writer = tmp_path / "writer"
    subprocess.run(["git", "clone", str(bare_repo), str(writer)], check=True, capture_output=True)
    for index in range(3):
        _commit(writer, f"record-{index}.json", "{}")

    first = ensure_synced_checkout(url, "audit", checkout_path, shallow=True)
    assert first.success and first.branch_found, first.detail
    assert sorted(path.name for path in checkout_path.glob("record-*.json")) == [
        "record-0.json",
        "record-1.json",
        "record-2.json",
    ]
    history = subprocess.run(
        ["git", "-C", str(checkout_path), "rev-list", "--count", "HEAD"], check=True, capture_output=True, text=True
    )
    assert history.stdout.strip() == "1"

    _commit(writer, "record-3.json", "{}")
    second = ensure_synced_checkout(url, "audit", checkout_path, shallow=True)
    assert second.success, second.detail
    assert (checkout_path / "record-3.json").exists()
