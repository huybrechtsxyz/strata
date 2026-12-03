#!/usr/bin/env python3
"""A git audit sink's records, read newest first per deployment (docs/design/deployed-state.md, D3).

Shared by `strata deploy status` (`deployed_state.py`) and `strata deploy explain` (`deployment_explain_read.py`,
docs/design/ai-output-review.md, P5b), which read a sink's checkout the same way:

- **The layout is the index**: a record sits at `<prefix>/<deployment>/<yyyymmdd-hhmmss>/_manifest.json`, so the
  folders are listed and a deployment's records are parsed newest first, only as far as the reader goes.
- **A layout that cannot be trusted** (a folder name that is not a timestamp, or a manifest whose `deployment` is not
  its folder's) makes the read fall back to parsing every manifest, as `audit status` does, with one info.
- **Each manifest is parsed once**: a full read after an indexed start parses no record again and warns about an
  unreadable one only once.
"""

import os
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from strata.controllers.audit_read import read_manifest
from strata.controllers.deployment_records import EXPLAIN_JSON, MANIFEST_FILENAME, RECORD_FOLDER, RELATIVE_FILE
from strata.models.audit_manifest_model import DeploymentManifestModel, FailureExplanationModel
from strata.utils.diagnostics import Diagnostics


class SinkRecords:
    """The records under `root`, a sink's checkout joined with its `path`; `None` or a missing folder when nothing
    was pushed yet. `full_read_code` is the code of the info a fallback to the full read adds to `diagnostics`."""

    def __init__(self, root: Path | None, diagnostics: Diagnostics, *, full_read_code: str) -> None:
        self._diagnostics = diagnostics
        self._full_read_code = full_read_code
        self._parsed: dict[Path, DeploymentManifestModel | None] = {}  # a fallback re-reads none of these
        self._folder: dict[int, Path] = {}  # id() of a parsed manifest -> its folder; each is held in `_parsed`
        self._folders: dict[str, list[Path]] = {}
        self._everything: dict[str, list[DeploymentManifestModel]] | None = None
        self._root = root
        if root is None or not root.is_dir():
            self._everything = {}  # nothing pushed yet
            return
        for directory, _subdirs, files in os.walk(root):
            if MANIFEST_FILENAME not in files:
                continue
            folder = Path(directory)
            if not RECORD_FOLDER.match(folder.name):
                self._read_everything("a record's folder is not named <deployment>/<yyyymmdd-hhmmss>")
                return
            self._folders.setdefault(folder.parent.name, []).append(folder)

    @property
    def full_read(self) -> bool:
        """Whether every manifest has been read: the layout could not be trusted, or nothing was pushed yet."""
        return self._everything is not None

    @property
    def parsed(self) -> int:
        """How many manifests were read, for the cost the layout index saves."""
        return len(self._parsed)

    def newest_first(self, deployment: str) -> Iterable[DeploymentManifestModel]:
        """`deployment`'s records, newest first, parsed as they are reached."""
        if self._everything is not None:
            yield from self._everything.get(deployment, [])
            return
        for folder in sorted(self._folders.get(deployment, []), key=lambda path: path.name, reverse=True):
            manifest = self._parse(folder / MANIFEST_FILENAME)
            if manifest is None:
                continue
            if manifest.deployment != deployment:
                self._read_everything(f"{folder / MANIFEST_FILENAME} records deployment '{manifest.deployment}'")
                assert self._everything is not None
                yield from self._everything.get(deployment, [])
                return
            yield manifest

    def folder_of(self, manifest: DeploymentManifestModel) -> Path | None:
        """The folder `manifest` was read from: its record's other files sit beside it."""
        return self._folder.get(id(manifest))

    def explanation_of(self, manifest: DeploymentManifestModel) -> FailureExplanationModel | None:
        """The AI's explanation `manifest` references, read from beside it (docs/design/ai-output-review.md, P5);
        `None` when there is none, or it cannot be read."""
        if manifest.explanation is None or not RELATIVE_FILE.match(manifest.explanation.path):
            return None
        folder = self.folder_of(manifest)
        if folder is None:
            return None
        try:
            return FailureExplanationModel.model_validate_json((folder / EXPLAIN_JSON).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _read_everything(self, why: str) -> None:
        """Parse every manifest, as `audit status` does, and group them per deployment, newest first."""
        if self._everything is not None or self._root is None:
            return
        self._diagnostics.info(
            f"The audit sink's layout could not be used as an index ({why}); every record was read instead.",
            code=self._full_read_code,
        )
        grouped: dict[str, list[DeploymentManifestModel]] = {}
        for path in sorted(self._root.rglob(MANIFEST_FILENAME)):
            manifest = self._parse(path)
            if manifest is not None:
                grouped.setdefault(manifest.deployment, []).append(manifest)
        for manifests in grouped.values():
            manifests.sort(key=lambda m: datetime.fromisoformat(m.started_at), reverse=True)
        self._everything = grouped

    def _parse(self, path: Path) -> DeploymentManifestModel | None:
        if path not in self._parsed:
            manifest = read_manifest(path, self._diagnostics)
            self._parsed[path] = manifest
            if manifest is not None:
                self._folder[id(manifest)] = path.parent
        return self._parsed[path]
