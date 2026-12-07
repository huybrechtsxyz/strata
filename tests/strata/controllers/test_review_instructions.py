#!/usr/bin/env python3
"""The team's `review.instructions` files (docs/design/ai-output-review.md, "The prompt"): the one reader the review
and `strata validate` share, and validate's check of every listed file."""

import hashlib
from pathlib import Path

import pytest
from test_deploy_controller import _context, _terraform_solution

from strata.controllers.review_instructions import (
    INSTRUCTIONS_LIMIT,
    InstructionsError,
    join_instructions,
    read_instructions,
)


def _files(root: Path, **files: bytes) -> None:
    for name, data in files.items():
        path = root / "reviews" / f"{name}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


def test_no_paths_is_no_instructions(tmp_path):
    assert read_instructions(tmp_path, ()) is None


def test_one_file_is_its_own_text_and_hash(tmp_path):
    _files(tmp_path, plan=b"Our databases are azurerm_postgresql_*.\n")

    instructions = read_instructions(tmp_path, ["reviews/plan.txt"])

    digest = hashlib.sha256(b"Our databases are azurerm_postgresql_*.\n").hexdigest()
    assert instructions.text == "Our databases are azurerm_postgresql_*.\n"
    assert instructions.sha256 == digest
    assert [(f.path, f.sha256) for f in instructions.files] == [("reviews/plan.txt", digest)]


def test_files_are_joined_in_the_order_given_with_one_blank_line(tmp_path):
    _files(tmp_path, shared=b"Shared.\n", ring=b"Ring.", extra=b"Extra.\n")

    instructions = read_instructions(tmp_path, ["reviews/ring.txt", "reviews/shared.txt", "reviews/extra.txt"])

    assert instructions.text == "Ring.\n\nShared.\n\nExtra.\n"
    assert [f.path for f in instructions.files] == ["reviews/ring.txt", "reviews/shared.txt", "reviews/extra.txt"]
    assert instructions.sha256 == hashlib.sha256(instructions.text.encode("utf-8")).hexdigest()


def test_an_empty_file_adds_nothing_but_is_still_recorded():
    assert join_instructions(["A\n", "", "B\n"]) == "A\n\nB\n"
    assert join_instructions(["", ""]) == ""


def test_every_problem_is_reported_with_its_place_in_the_list(tmp_path):
    _files(tmp_path, good=b"Fine.\n", latin=b"caf\xe9\n")

    with pytest.raises(InstructionsError) as caught:
        read_instructions(tmp_path, ["reviews/good.txt", "reviews/missing.txt", "../outside.txt", "reviews/latin.txt"])

    assert [(p.index, p.message) for p in caught.value.problems] == [
        (1, "review.instructions 'reviews/missing.txt' cannot be read"),
        (2, "review.instructions '../outside.txt' is outside the solution"),
        (3, "review.instructions 'reviews/latin.txt' is not UTF-8 text"),
    ]


def test_the_limit_is_for_the_joined_text_not_each_file(tmp_path):
    half = INSTRUCTIONS_LIMIT // 2
    _files(tmp_path, a=b"a" * (half - 1), b=b"b" * (half - 1), c=b"c" * half)

    fits = read_instructions(tmp_path, ["reviews/a.txt", "reviews/b.txt"])
    with pytest.raises(InstructionsError) as caught:
        read_instructions(tmp_path, ["reviews/a.txt", "reviews/c.txt"])

    assert len(fits.text.encode("utf-8")) == INSTRUCTIONS_LIMIT
    (problem,) = caught.value.problems
    assert problem.index is None
    assert problem.message == f"the 2 review.instructions files are {INSTRUCTIONS_LIMIT + 1} bytes joined, over 8192"


def test_one_file_over_the_limit_is_named(tmp_path):
    _files(tmp_path, big=b"x" * (INSTRUCTIONS_LIMIT + 1))

    with pytest.raises(InstructionsError, match=f"'reviews/big.txt' is {INSTRUCTIONS_LIMIT + 1} bytes, over"):
        read_instructions(tmp_path, ["reviews/big.txt"])


# ---------------------------------------------------------------------------
# strata validate
# ---------------------------------------------------------------------------


def _workspace_with(tmp_path: Path, instructions: str) -> Path:
    """`_terraform_solution()` with `spec.review.instructions: <instructions>` (no integration: checked anyway)."""
    root = _terraform_solution(tmp_path)
    workspace = root / "workspace.yaml"
    workspace.write_text(
        workspace.read_text(encoding="utf-8") + f"  review:\n    instructions: {instructions}\n", encoding="utf-8"
    )
    return root


def _findings(root: Path) -> list[tuple[str | None, str]]:
    found = _context(root).resolve()
    return [(item.location, item.message) for item in found.errors if item.code == "review_instructions_unusable"]


def test_validate_accepts_usable_instructions(tmp_path):
    root = _workspace_with(tmp_path, "[reviews/shared.txt, reviews/ring.txt]")
    _files(root, shared=b"Shared.\n", ring=b"Ring.\n")

    assert _findings(root) == []


def test_validate_reports_each_unusable_file_at_its_place(tmp_path):
    root = _workspace_with(tmp_path, "[reviews/shared.txt, reviews/missing.txt, ../outside.txt]")
    _files(root, shared=b"Shared.\n")

    findings = _findings(root)

    assert [location for location, _ in findings] == [
        "spec.review.instructions.1",
        "spec.review.instructions.2",
    ]
    assert "'reviews/missing.txt' cannot be read" in findings[0][1]
    assert findings[0][1].startswith("Workspace 'main': ")


def test_validate_reports_instructions_named_in_another_case(tmp_path, case_insensitive):
    root = _workspace_with(tmp_path, "[reviews/shared.txt, Reviews/Ring.txt]")
    _files(root, shared=b"Shared.\n", ring=b"Ring.\n")

    [(location, message)] = _findings(root)

    assert location == "spec.review.instructions.1"
    expected = "is named in another case than on disk" if case_insensitive else "cannot be read"
    assert expected in message
    if case_insensitive:
        assert message.endswith("the file is 'reviews/ring.txt'. The AI review would be skipped at deploy time.")


def test_validate_reports_a_single_wrong_path(tmp_path):
    root = _workspace_with(tmp_path, "reviews/missing.txt")

    assert [location for location, _ in _findings(root)] == ["spec.review.instructions"]


def test_validate_reports_joined_instructions_over_the_limit(tmp_path):
    root = _workspace_with(tmp_path, "[reviews/a.txt, reviews/b.txt]")
    _files(root, a=b"a" * INSTRUCTIONS_LIMIT, b=b"b")

    (finding,) = _findings(root)

    assert finding[0] == "spec.review.instructions"
    assert f"are {INSTRUCTIONS_LIMIT + 3} bytes joined, over {INSTRUCTIONS_LIMIT}" in finding[1]
