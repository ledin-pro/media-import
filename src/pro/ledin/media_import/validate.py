"""Corpus validation: separate integrity from build completeness.

Two independent judgments are produced for every manifest:

- **integrity** proves the recorded artifacts are present, inside the corpus
  root, and unmodified (owned output and assets), and that the recorded source
  is unchanged.
- **completeness** proves every requested build stage (currently the media
  ``asr`` and ``frames`` stages, plus incomplete Office/Pandoc fallbacks)
  reached a successful state for the recorded source hash.

They are reported separately and machine-readably, so a caller can tell a
tampered corpus (integrity failure) from a legitimately incomplete one (a
requested stage that failed or an Office fallback that lost an embedded image).
Neither alone forces a nonzero exit at the library layer; the ``validate`` CLI
decides, and ``--strict`` is the only place incompleteness becomes a failure.

Validation is read-only. It never rewrites the manifest or migrates its schema;
``persist=True`` is used only by the import path, which is already writing the
manifest, to store the latest report.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .ebook_documents import EBOOK_EXTENSIONS
from .inventory import sha256_file
from .manifest import load_manifest, save_manifest
from .media_stages import STAGE_ORDER, STATE_UNKNOWN, requested_stage_names

EMBEDDED_WIKILINK = re.compile(r"!\[\[([^\]|#]+)")
MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
_FRONTMATTER = re.compile(r"^---\n.*?\n---\n", re.DOTALL)

# Item statuses whose owned output is expected to exist and be inspected.
# Statuses skipped entirely because they own no artifact of their own.
_NO_ARTIFACT_STATUSES = {
    "blocked",
    "unsupported",
    "duplicate",
    "reused",
    "removed",
    "missing",
}


def _body_is_empty(content: str) -> bool:
    body = _FRONTMATTER.sub("", content, count=1)
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        return False
    return True


def _status_for(integrity_ok: bool, completeness_ok: bool) -> str:
    """Return the legacy combined status from the two judgments.

    ``failed`` only when integrity is violated. An incomplete-but-intact corpus
    is ``warning`` so the default ``validate`` exit stays zero; the ``--strict``
    CLI promotes it to a failure.
    """

    if not integrity_ok:
        return "failed"
    if not completeness_ok:
        return "warning"
    return "clean"


def _integrity_check(
    output_root: Path, manifest: dict[str, Any], source: Path | None
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []

    seen_outputs: set[str] = set()
    for item in manifest.get("items", []):
        source_path = str(item.get("source_path", ""))
        output_path = item.get("output_path")
        item_status = item.get("status")
        if item_status in {"failed", "conflict"}:
            # A conflict is a modified owned file (integrity failure). A failed
            # item is a build failure, not integrity; completeness reports it.
            if item_status == "conflict":
                errors.append(f"{item_status}: {source_path}")
            continue
        if item_status in {"blocked", "unsupported", "duplicate", "reused", "removed", "missing"}:
            if item_status in {"blocked", "unsupported"}:
                warnings.append(f"{item_status}: {source_path}")
            continue
        if not output_path:
            warnings.append(f"No output artifact recorded for {source_path}")
            continue
        if output_path in seen_outputs:
            errors.append(f"Duplicate output path: {output_path}")
            continue
        seen_outputs.add(str(output_path))
        artifact = (output_root / str(output_path)).resolve()
        try:
            artifact.relative_to(output_root.resolve())
        except ValueError:
            errors.append(f"Output escapes corpus root: {output_path}")
            continue
        if not artifact.exists():
            errors.append(f"Missing output artifact: {output_path}")
            continue
        content = artifact.read_text(encoding="utf-8", errors="replace")
        if not content.startswith("---\n") or 'importer: "media-import"' not in content:
            errors.append(f"Invalid media-import frontmatter: {output_path}")
        if _body_is_empty(content):
            warnings.append(f"Empty body (no text beyond headings): {output_path}")
        expected_hash = item.get("output_sha256")
        actual_hash = sha256_file(artifact)
        if expected_hash and expected_hash != actual_hash:
            errors.append(f"Owned output was modified: {output_path}")
        for link in EMBEDDED_WIKILINK.findall(content):
            target = (output_root / link).resolve()
            if not target.is_relative_to(output_root.resolve()) or not target.exists():
                errors.append(f"Broken embedded asset in {output_path}: {link}")
        for link in MARKDOWN_IMAGE.findall(content):
            decoded = unquote(link.strip("<>"))
            if decoded.startswith(("data:", "http://", "https://")):
                continue
            relative_link = Path(decoded)
            if relative_link.is_absolute() or ".." in relative_link.parts:
                errors.append(f"Unsafe Markdown image in {output_path}: {decoded}")
                continue
            target = (artifact.parent / relative_link).resolve()
            if not target.is_relative_to(output_root.resolve()) or not target.exists():
                errors.append(f"Broken Markdown image in {output_path}: {decoded}")
        asset_label = (
            "ebook"
            if any(source_path.casefold().endswith(extension) for extension in EBOOK_EXTENSIONS)
            else "managed"
        )
        for asset in item.get("assets", []):
            asset_path = str(asset.get("path", ""))
            target = (output_root / asset_path).resolve()
            if not target.is_relative_to(output_root.resolve()):
                errors.append(f"{asset_label.capitalize()} asset escapes corpus root: {asset_path}")
                continue
            if not target.is_file():
                errors.append(f"Missing {asset_label} asset: {asset_path}")
                continue
            expected_asset_hash = asset.get("sha256")
            if expected_asset_hash and sha256_file(target) != expected_asset_hash:
                errors.append(f"Owned {asset_label} asset was modified: {asset_path}")

    for required in ("index.md", "catalog.md"):
        if not (output_root / required).exists():
            errors.append(f"Missing corpus index: {required}")

    if source is not None and source.exists():
        source_root = source if source.is_dir() else source.parent
        for item in manifest.get("items", []):
            expected = item.get("source_sha256")
            relative = item.get("source_path")
            if not expected or not relative:
                continue
            if "!/" in str(relative):
                continue
            candidate = source if source.is_file() else source_root / str(relative)
            if candidate.exists() and sha256_file(candidate) != expected:
                errors.append(f"Source changed since import: {relative}")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
    }


def _media_completeness(item: dict[str, Any]) -> dict[str, Any] | None:
    """Return the per-item stage completeness for a media record, or ``None``."""

    if str(item.get("kind")) != "media":
        return None
    if str(item.get("status")) in {"missing", "duplicate", "reused", "unsupported"}:
        return None
    expected = requested_stage_names(item)
    if not expected:
        return None
    from .media_stages import item_completeness

    return item_completeness(item, expected_stages=expected)


def _completeness_check(manifest: dict[str, Any]) -> dict[str, Any]:
    incomplete: list[dict[str, Any]] = []
    warnings: list[str] = []

    for item in manifest.get("items", []):
        source_path = item.get("source_path")
        media_result = _media_completeness(item)
        if media_result is not None:
            if not media_result["ok"]:
                incomplete.append(
                    {
                        "source_path": source_path,
                        "kind": "media-stage",
                        "issues": media_result["issues"],
                        "stages": media_result["stages"],
                    }
                )
            if any(
                stage.get("status") == STATE_UNKNOWN
                for name, stage in media_result["stages"].items()
                if name in STAGE_ORDER
            ):
                warnings.append(
                    f"Legacy media stage state for {source_path}: "
                    "re-import to record explicit stages"
                )
            continue

        # A failed item is a requested stage/step that did not finish.
        if str(item.get("status")) == "failed":
            failures = [str(error) for error in item.get("errors", []) if error]
            incomplete.append(
                {
                    "source_path": source_path,
                    "kind": "failed",
                    "issues": failures or ["item failed"],
                    "stages": {},
                }
            )
            continue

        # An Office/Pandoc fallback can carry a partial status because an
        # approved compromise lost an embedded asset or external image.
        if str(item.get("status")) == "partial" and str(item.get("kind")) == "document":
            issues = _document_partial_issues(item)
            if issues:
                incomplete.append(
                    {
                        "source_path": source_path,
                        "kind": "document-partial",
                        "issues": issues,
                        "stages": {},
                    }
                )

    return {
        "ok": not incomplete,
        "incomplete": incomplete,
        "warnings": warnings,
    }


def _document_partial_issues(item: dict[str, Any]) -> list[str]:
    """Return reasons a document is incomplete, if it was recorded as partial."""

    reasons: list[str] = []
    missing = [str(name) for name in item.get("fallback_missing_assets", []) if name]
    if missing:
        reasons.append("embedded asset(s) not exported: " + ", ".join(missing))
    external = [str(name) for name in item.get("fallback_external_images", []) if name]
    if external:
        reasons.append("external image(s) not fetched: " + ", ".join(external))
    for warning in item.get("warnings", []):
        text = str(warning)
        if text and text not in reasons and "incomplete" in text.casefold():
            reasons.append(text)
    return reasons


def validate_corpus(
    output_root: Path,
    source: Path | None = None,
    *,
    persist: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate a corpus and return separate integrity and completeness reports.

    ``integrity`` and ``completeness`` are independent machine-readable blocks.
    ``status`` is the legacy combined status: ``failed`` on an integrity error,
    ``warning`` when the corpus is intact but incomplete, otherwise ``clean``.
    ``ok`` is true when nothing failed (completeness is reported, not fatal).

    ``strict`` promotes incompleteness to a failure (``ok`` false, ``status``
    ``failed``). It is used by ``validate --strict``; the default only reports.

    ``persist`` writes the report into the manifest. It is off by default so
    read-only callers (``validate``, ``status`` refresh, ``prune``) never rewrite
    or migrate the manifest; the import path sets it because it already writes.
    """

    manifest_path = output_root / "manifest.json"
    try:
        manifest = load_manifest(manifest_path)
    except ValueError as exc:
        return {
            "status": "failed",
            "ok": False,
            "strict": strict,
            "integrity": {"ok": False, "errors": [str(exc)], "warnings": []},
            "completeness": {"ok": False, "incomplete": [], "warnings": []},
            "errors": [str(exc)],
            "warnings": [],
        }

    integrity = _integrity_check(output_root, manifest, source)
    completeness = _completeness_check(manifest)

    integrity_ok = integrity["ok"]
    completeness_ok = completeness["ok"]
    status = _status_for(integrity_ok, completeness_ok)
    ok = integrity_ok
    if strict and not completeness_ok:
        ok = False
        status = "failed"

    errors = list(integrity["errors"])
    warnings = list(integrity["warnings"]) + list(completeness["warnings"])
    if strict and not completeness_ok:
        errors.extend(
            f"incomplete: {entry['source_path']} ({entry['kind']})"
            for entry in completeness["incomplete"]
        )

    result = {
        "status": status,
        "ok": ok,
        "strict": strict,
        "integrity": integrity,
        "completeness": completeness,
        "errors": errors,
        "warnings": warnings,
    }

    if persist:
        manifest["validation"] = result
        save_manifest(manifest_path, manifest, output_root)
    return result


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()