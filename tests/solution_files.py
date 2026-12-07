#!/usr/bin/env python3
"""Files a test solution needs beside its documents.

`strata validate` checks that every `source_path` a build copies is there (`source_path_checks.py`). A real
solution has its Terraform roots and charts committed; a test that writes only the documents gets them from
`create_declared_sources()`, called by the test module's own `_write()`.
"""

from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

#: A path with a token or a wildcard is filled or matched at build time: nothing to create.
_PATTERN_CHARACTERS = frozenset("{}*?[]$")


def create_declared_sources(root: Path, content: str) -> None:
    """Create what every `source_path` in `content` names in the solution's own repository, as a real one has it: a
    file when the last part has an extension (`openapi.json`), a folder otherwise.

    Only a `source_path` beside no `remote` and no `location` is in the solution; one in a remote's or an asset's
    own repository is left alone. Content that is not YAML, or is a template, creates nothing.
    """
    try:
        documents = list(yaml.safe_load_all(content))
    except yaml.YAMLError:
        return
    for document in documents:
        for relative in _solution_source_paths(document):
            if _PATTERN_CHARACTERS.intersection(relative):
                continue
            path = root / relative
            if PurePosixPath(relative).suffix:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch(exist_ok=True)
            else:
                path.mkdir(parents=True, exist_ok=True)


def _solution_source_paths(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        value = node.get("source_path")
        if isinstance(value, str) and "remote" not in node and "location" not in node:
            yield value
        for child in node.values():
            yield from _solution_source_paths(child)
    elif isinstance(node, list):
        for child in node:
            yield from _solution_source_paths(child)
