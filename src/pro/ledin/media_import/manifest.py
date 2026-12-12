from __future__ import annotations

import json
import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import IMPORTER_VERSION
from .paths import atomic_write

SCHEMA_VERSION = 2
# Schema 1 manifests predate the explicit source binding. They stay readable:
# loading migrates them in memory, and the first save keeps a backup of the
# original file before the format is upgraded on disk.
READABLE_SCHEMA_VERSIONS = frozenset({1, SCHEMA_VERSION})


def canonical_source_key(source: dict[str, Any]) -> str | None:
    """Return a stable identity for the canonical import source.

    Local sources compare by resolved absolute path and remote sources by their
    sanitized URI. The key is stored in the manifest so a destination can refuse
    a different source before any write happens.
    """

    if not isinstance(source, dict):
        return None
    uri = source.get("uri")
    path = source.get("path")
    if str(source.get("kind") or "") == "remote" or (not path and uri):
        return f"uri:{uri}" if uri else None
    if path:
        return f"path:{Path(str(path)).expanduser().resolve()}"
    return f"uri:{uri}" if uri else None


def source_block(resolved: object) -> dict[str, Any]:
    """Build the manifest `source` block, including the canonical identity."""

    local_path = getattr(resolved, "local_path", None)
    source_uri = getattr(resolved, "source_uri", None)
    block: dict[str, Any] = {
        "path": str(local_path) if local_path else None,
        "uri": source_uri,
        "kind": str(getattr(resolved, "kind", "")),
    }
    key = canonical_source_key(block)
    if key:
        block["canonical"] = key
    return block


def _migrated(value: dict[str, Any]) -> dict[str, Any]:
    """Return an in-memory schema 2 manifest without touching the file."""

    migrated = dict(value)
    migrated["schema_version"] = SCHEMA_VERSION
    source = migrated.get("source")
    if isinstance(source, dict) and not source.get("canonical"):
        key = canonical_source_key(source)
        if key:
            migrated["source"] = {**source, "canonical": key}
    return migrated


def new_manifest(config: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    block = dict(source)
    key = canonical_source_key(block)
    if key:
        block["canonical"] = key
    return {
        "schema_version": SCHEMA_VERSION,
        "importer": "media-import",
        "importer_version": IMPORTER_VERSION,
        "created_at": now,
        "updated_at": now,
        "config": config,
        "source": block,
        "items": [],
        "duplicates": [],
        "ebook_variant_groups": [],
        "validation": {"status": "pending", "errors": [], "warnings": []},
    }


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read manifest {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema_version") not in READABLE_SCHEMA_VERSIONS:
        raise ValueError(f"Unsupported manifest schema in {path}")
    return _migrated(value)


def _preserve_legacy_backup(path: Path) -> Path | None:
    """Copy a pre-migration manifest once, before the first schema upgrade write."""

    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    schema = value.get("schema_version") if isinstance(value, dict) else None
    if not isinstance(schema, int) or schema >= SCHEMA_VERSION:
        return None
    backup = path.with_name(f"{path.name}.schema-{schema}.bak")
    if not backup.exists():
        shutil.copy2(path, backup)
    return backup


def save_manifest(path: Path, manifest: dict[str, Any], output_root: Path) -> None:
    _preserve_legacy_backup(path)
    manifest["schema_version"] = SCHEMA_VERSION
    manifest["updated_at"] = datetime.now(UTC).isoformat()
    atomic_write(
        path,
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        [output_root],
    )


def status_counts(manifest: dict[str, Any]) -> dict[str, int]:
    return dict(Counter(str(item.get("status", "unknown")) for item in manifest.get("items", [])))


def bound_source_key(manifest: dict[str, Any]) -> str | None:
    """Return the canonical source key recorded in a (possibly legacy) manifest."""

    source = manifest.get("source")
    if not isinstance(source, dict):
        return None
    recorded = source.get("canonical")
    if isinstance(recorded, str) and recorded:
        return recorded
    return canonical_source_key(source)


def binding_error(manifest: dict[str, Any], current: dict[str, Any]) -> str | None:
    """Return a message when the corpus is bound to a different source.

    A legacy schema 1 manifest records no explicit canonical key, but its stored
    source path still identifies the source, so migration derives one and the
    binding holds. Only a manifest with neither a path nor a URI is treated as
    unbound and never blocks.
    """

    recorded = bound_source_key(manifest)
    current_key = canonical_source_key(current)
    if recorded is None or current_key is None or recorded == current_key:
        return None
    return (
        "This output directory is bound to a different source; refusing to write. "
        f"Bound: {recorded}. Requested: {current_key}. "
        "Use a new --output-dir or rebind explicitly."
    )