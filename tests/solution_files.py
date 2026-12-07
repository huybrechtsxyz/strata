#!/usr/bin/env python3
"""Files a test solution needs beside its documents.

`strata validate` checks that every `source_path` a build copies is there (`source_path_checks.py`). A real
solution has its Terraform roots and charts committed; a test that writes only the documents gets them from
`create_declared_sources()`, called by the test module's own `_write()`.
"""

import re
from pathlib import Path

#: A `source_path: <path>`, block or flow style. One under a remote also gets a folder in the solution: harmless, as
#: validate looks for it in the remote's checkout, which a test without one does not have.
_SOURCE_PATH = re.compile(r"\bsource_path:[ \t]*['\"]?([^'\"\s,}#]+)")
#: A path with a token or a wildcard is filled or matched at build time: nothing to create.
_PATTERN = re.compile(r"[{}*?\[\]$]")


def create_declared_sources(root: Path, content: str) -> None:
    """Create a folder under `root` for every plain `source_path` in `content`, as the solution's own repository
    would have it."""
    for path in _SOURCE_PATH.findall(content):
        if not _PATTERN.search(path):
            (root / path).mkdir(parents=True, exist_ok=True)
