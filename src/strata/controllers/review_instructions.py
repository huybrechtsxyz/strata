#!/usr/bin/env python3
"""The team's `review.instructions` files, read once for every AI use and for `strata validate`
(docs/design/ai-output-review.md, "The prompt").

One reader, so the review and `validate` cannot disagree on what a usable list is: every file inside the solution,
readable, named in the case it has on disk, and UTF-8 text, and the joined text at most `INSTRUCTIONS_LIMIT` bytes. The files are joined as written, in
the order given, with one blank line between two files; one file is therefore its own text, unchanged, and its
`sha256` and the joined text's are the same.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from strata.models.audit_manifest_model import InstructionFileModel
from strata.utils.path_safety import CASE_MISMATCH, case_mismatch

#: The joined instructions, at most this many bytes (UTF-8).
INSTRUCTIONS_LIMIT = 8 * 1024


@dataclass(frozen=True)
class Instructions:
    """The joined text the model reads, its SHA-256, and each file's path and SHA-256, in order."""

    text: str
    sha256: str
    files: tuple[InstructionFileModel, ...]


@dataclass(frozen=True)
class InstructionsProblem:
    """Why the instructions cannot be used. `index` is the file's position in the list, `None` for the whole list."""

    message: str
    index: int | None = None


class InstructionsError(Exception):
    """The instructions cannot be used; `problems` holds every reason found, in list order."""

    def __init__(self, problems: Sequence[InstructionsProblem]) -> None:
        super().__init__("; ".join(problem.message for problem in problems))
        self.problems = tuple(problems)


def read_instructions(root: Path, paths: Sequence[str]) -> Instructions | None:
    """The instructions `paths` name, relative to the solution `root`, or `None` when there are none.

    Raises:
        InstructionsError: A file is outside the solution, cannot be read, is named in another case than on disk
            (`path_safety.case_mismatch()`: Linux would not find it) or is not UTF-8 text, or the joined text is over
            `INSTRUCTIONS_LIMIT`. Every problem is reported, not only the first.
    """
    if not paths:
        return None
    base = root.resolve()
    problems: list[InstructionsProblem] = []
    texts: list[str] = []
    files: list[InstructionFileModel] = []
    for index, relative in enumerate(paths):
        path = (base / relative).resolve()
        if not path.is_relative_to(base):
            problems.append(InstructionsProblem(f"review.instructions '{relative}' is outside the solution", index))
            continue
        try:
            data = path.read_bytes()
        except OSError:
            problems.append(InstructionsProblem(f"review.instructions '{relative}' cannot be read", index))
            continue
        on_disk = case_mismatch(base, relative)
        if on_disk is not None:
            problems.append(InstructionsProblem(f"review.instructions '{relative}' {CASE_MISMATCH} '{on_disk}'", index))
            continue
        try:
            texts.append(data.decode("utf-8"))
        except UnicodeDecodeError:
            problems.append(InstructionsProblem(f"review.instructions '{relative}' is not UTF-8 text", index))
            continue
        files.append(InstructionFileModel(path=relative, sha256=hashlib.sha256(data).hexdigest()))
    text = join_instructions(texts)
    size = len(text.encode("utf-8"))
    if size > INSTRUCTIONS_LIMIT:
        if len(paths) == 1:
            message = f"review.instructions '{paths[0]}' is {size} bytes, over {INSTRUCTIONS_LIMIT}"
        else:
            message = f"the {len(paths)} review.instructions files are {size} bytes joined, over {INSTRUCTIONS_LIMIT}"
        problems.append(InstructionsProblem(message))
    if problems:
        raise InstructionsError(problems)
    return Instructions(text=text, sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), files=tuple(files))


def join_instructions(texts: Sequence[str]) -> str:
    """The files' texts as written, in order, with one blank line between two of them; an empty file adds nothing."""
    joined = ""
    for text in texts:
        if not text:
            continue
        if joined:
            joined += "\n" if joined.endswith("\n") else "\n\n"
        joined += text
    return joined
