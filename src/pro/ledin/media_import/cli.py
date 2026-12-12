from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from . import IMPORTER_VERSION
from .archives import download_archive, extract_archive, inspect_archive
from .asr_profile import (
    AsrProfileError,
    ProfileBranch,
    build_profile,
    clear_profile,
    save_profile,
    status_report,
    validate_branch_engine,
)
from .config import EBOOK_FORMAT_PREFERENCE, OCR_ENGINES, Config, ConfigError, load_config
from .conflicts import (
    EBOOK_VARIANT_WARNING,
    analyze_conflicts,
    build_output_plan,
    ebook_variant_aliases,
    ebook_variant_groups,
    normalized_output_path,
)
from .dedupe import exact_duplicate_groups, normalized_text_hash
from .docling_adapter import DocumentEvent, Track, iter_events
from .docling_documents import (
    convert_document,
    export_markdown,
    export_office_referenced_markdown,
)
from .docling_imports import load_docling_document
from .docling_media import convert_frames, convert_media, release_media_memory
from .ebook_documents import EBOOK_EXTENSIONS, convert_ebook_document, is_ebook_extension
from .environment import Diagnostic, has_errors, run_preflight
from .inventory import SourceItem, inventory, sha256_file
from .language_routing import resolve_media_route
from .manifest import (
    binding_error,
    bound_source_key,
    load_manifest,
    new_manifest,
    save_manifest,
    source_block,
    status_counts,
)
from .markdown import render_document_markdown, render_media_markdown, title_from_path
from .media_stages import (
    STAGE_ASR,
    STAGE_FRAMES,
    STATE_FAILED,
    STATE_INCOMPLETE,
    STATE_NOT_REQUESTED,
    STATE_SUCCESSFUL,
    STATE_SUCCESSFUL_EMPTY,
    completion_status,
    is_video_extension,
    legacy_stage_records,
    requested_stages,
    reusable_stages,
    sort_stages,
    stage_failure_codes,
    stage_plan,
    stage_record,
)
from .office_security import REFERENCED_OFFICE_EXTENSIONS
from .paths import atomic_write, output_path_for
from .pdf_preflight import PdfPasswordRequired, inspect_pdf_encryption
from .progress import ProgressReporter, _safe_text
from .skill_bundle import SkillBundleError, install_skill
from .sources import resolve_source
from .transcript_compare import compare_transcripts
from .validate import validate_corpus
from .visual_text import recognize_picture, save_picture

VIDEO_EXTENSIONS = {".avi", ".mkv", ".mov", ".mp4", ".webm"}
VTT_TIMING = re.compile(
    r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s+-->\s+"
    r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})"
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="media-import")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for command in ("inspect", "import"):
        child = subparsers.add_parser(command)
        child.add_argument("source")
        child.add_argument(
            "--output-dir",
            type=Path,
            help="Corpus directory: absolute, or relative to the working directory.",
        )
        child.add_argument("--config", type=Path)
        child.add_argument("--cache-dir", type=Path)
        child.add_argument("--huggingface-cache-dir", type=Path)
        child.add_argument("--asset-mode", choices=["reference", "copy"])
        child.add_argument("--frame-mode", choices=["none", "text", "text-and-images", "images"])
        child.add_argument(
            "--media-stages",
            default=None,
            metavar="asr,frames",
            help="Run only the selected media stages (default: asr,frames).",
        )
        child.add_argument("--ebook-image-policy", choices=["skip", "referenced", "ocr"])
        child.add_argument("--ebook-image-policies-file", type=Path)
        child.add_argument("--ebook-format-preference")
        child.add_argument("--ebook-mobi-backend", choices=["auto", "mobitool", "calibre"])
        child.add_argument("--ebook-footnote-mode", choices=["native", "inline"])
        child.add_argument("--ebook-ocr-prompt")
        child.add_argument("--ebook-ocr-prompt-file", type=Path)
        child.add_argument("--ebook-ocr-callback")
        child.add_argument("--ebook-ocr-callback-config", type=Path)
        child.add_argument("--ebook-ocr-timeout-seconds", type=int)
        child.add_argument("--ebook-ocr-max-attempts", type=int)
        child.add_argument("--ebook-restart-ocr", action="store_true", default=None)
        child.add_argument("--layout", choices=["mirror", "mapped"])
        child.add_argument("--language")
        child.add_argument("--ocr-language")
        child.add_argument(
            "--ocr-document-engine",
            choices=sorted(OCR_ENGINES),
            help="OCR engine for PDFs and images (default: tesseract).",
        )
        child.add_argument(
            "--ocr-frame-engine",
            choices=sorted(OCR_ENGINES),
            help="OCR engine for sampled video frames (default: off).",
        )
        child.add_argument(
            "--ocr-document-chain",
            help="Comma-separated escalation engines for flagged document pages.",
        )
        child.add_argument(
            "--ocr-frame-chain",
            help="Comma-separated escalation engines for flagged video frames.",
        )
        child.add_argument(
            "--transcription-policy", choices=["prefer-existing", "missing", "force"]
        )
        child.add_argument("--asr-profile", choices=["off", "auto"])
        child.add_argument("--asr-profile-dir", type=Path)
        child.add_argument(
            "--transcription-provider",
            choices=["auto", "existing", "docling-mlx", "docling-native", "gigaam", "off"],
        )
        child.add_argument("--jobs", type=int)
        child.add_argument("--json", action="store_true", dest="json_output")
        child.add_argument("--verbose", action="store_true")
        if command == "import":
            child.add_argument("--dry-run", action="store_true")
            child.add_argument("--confirmed", action="store_true")
            child.add_argument("--resume", action="store_true")
            child.add_argument("--fail-on-warning", action="store_true")
            child.add_argument("--only", default="media,documents,indexes")
            child.add_argument("--conflict-decisions", type=Path)

    validate = subparsers.add_parser("validate")
    validate.add_argument("--output-dir", type=Path, required=True)
    validate.add_argument("--source", type=Path)
    validate.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail when a requested build stage or approved fallback is incomplete. "
            "By default incompleteness is reported without a failure exit."
        ),
    )
    validate.add_argument("--json", action="store_true", dest="json_output")

    status = subparsers.add_parser("status")
    status.add_argument("--output-dir", type=Path, required=True)
    status.add_argument("--json", action="store_true", dest="json_output")

    prune = subparsers.add_parser(
        "prune",
        help="Remove owned output for sources recorded as missing. Dry-run by default.",
    )
    prune.add_argument("--output-dir", type=Path, required=True)
    prune.add_argument(
        "--source",
        type=Path,
        help=(
            "Source root used to prove a missing entry is still gone. Defaults to "
            "the corpus's bound local source and must match that binding."
        ),
    )
    prune.add_argument(
        "--remove",
        action="store_true",
        help="Actually remove missing entries' owned output instead of only reporting.",
    )
    prune.add_argument(
        "--confirmed",
        action="store_true",
        help="Required with --remove to delete files.",
    )
    prune.add_argument("--json", action="store_true", dest="json_output")

    rebind = subparsers.add_parser(
        "rebind",
        help="Point an existing corpus manifest at its current source without processing.",
    )
    rebind.add_argument("--output-dir", type=Path, required=True)
    rebind.add_argument("--source", type=Path, required=True)
    rebind.add_argument(
        "--confirmed",
        action="store_true",
        help="Required to rewrite the manifest binding.",
    )
    rebind.add_argument("--json", action="store_true", dest="json_output")

    compare = subparsers.add_parser("compare-transcripts")
    compare.add_argument("canonical", type=Path)
    compare.add_argument("variant", type=Path)
    compare.add_argument("--json", action="store_true", dest="json_output")

    asr = subparsers.add_parser(
        "asr-profile",
        help="Inspect or manage the opt-in per-machine calibrated ASR profile.",
    )
    asr_commands = asr.add_subparsers(dest="asr_profile_command", required=True)
    for name in ("status", "check"):
        child = asr_commands.add_parser(name)
        child.add_argument("--profile-dir", type=Path)
        child.add_argument("--json", action="store_true", dest="json_output")
    save = asr_commands.add_parser("save")
    save.add_argument(
        "--branch",
        action="append",
        default=[],
        metavar="NAME=PROVIDER:MODEL:DEVICE",
        help="Calibrated branch, for example ru=gigaam:v3_e2e_rnnt:cuda",
    )
    save.add_argument("--profile-dir", type=Path)
    save.add_argument("--confirmed", action="store_true")
    save.add_argument("--json", action="store_true", dest="json_output")
    clear = asr_commands.add_parser("clear")
    clear.add_argument("--profile-dir", type=Path)
    clear.add_argument("--confirmed", action="store_true")
    clear.add_argument("--json", action="store_true", dest="json_output")

    install = subparsers.add_parser(
        "install-skill",
        help="Install SKILL.md and every reference into an agent skill directory.",
    )
    install.add_argument("--dest", type=Path, required=True)
    install.add_argument("--force", action="store_true")
    install.add_argument("--json", action="store_true", dest="json_output")
    return parser


def _overrides(args: argparse.Namespace) -> dict[str, Any]:
    names = (
        "source",
        "output_dir",
        "cache_dir",
        "huggingface_cache_dir",
        "asset_mode",
        "frame_mode",
        "media_stages",
        "ebook_image_policy",
        "ebook_format_preference",
        "ebook_mobi_backend",
        "ebook_footnote_mode",
        "ebook_ocr_prompt",
        "ebook_ocr_prompt_file",
        "ebook_ocr_callback",
        "ebook_ocr_callback_config",
        "ebook_ocr_timeout_seconds",
        "ebook_ocr_max_attempts",
        "ebook_restart_ocr",
        "layout",
        "language",
        "ocr_language",
        "ocr_document_engine",
        "ocr_frame_engine",
        "ocr_document_chain",
        "ocr_frame_chain",
        "transcription_policy",
        "asr_profile",
        "asr_profile_dir",
        "transcription_provider",
        "jobs",
        "verbose",
    )
    values = {name: getattr(args, name, None) for name in names}
    policies_file = getattr(args, "ebook_image_policies_file", None)
    if policies_file is not None:
        try:
            policies = json.loads(policies_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(
                f"Cannot read ebook image policies file {policies_file}: {exc}"
            ) from exc
        values["ebook_image_policies"] = policies
    return values


def _emit(value: dict[str, Any], json_output: bool) -> None:
    if json_output:
        payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
        print(_safe_text(payload, stream=sys.stdout))
        return
    if "message" in value:
        print(_safe_text(str(value["message"]), stream=sys.stdout))
    for key, item in value.items():
        if key == "message":
            continue
        line = f"{key}: {json.dumps(item, ensure_ascii=False, sort_keys=True)}"
        print(_safe_text(line, stream=sys.stdout))


def _safe_error_message(error: Exception, config: Config) -> str:
    message = str(error)
    secrets = [config.vision_api_key, config.ebook_ocr_prompt]
    if config.ebook_ocr_prompt_file is not None:
        with suppress(OSError):
            secrets.append(config.ebook_ocr_prompt_file.read_text(encoding="utf-8").strip())
    if config.ebook_ocr_callback_config is not None:
        try:
            value = json.loads(config.ebook_ocr_callback_config.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            value = None
        if isinstance(value, dict):
            for key, secret in value.items():
                if any(
                    token in str(key).casefold() for token in ("key", "token", "secret", "password")
                ):
                    secrets.append(str(secret))
    for secret in sorted({value for value in secrets if value}, key=len, reverse=True):
        message = message.replace(secret, "[redacted]")
    return message


def _asset_label(source_path: str) -> str:
    return (
        "Ebook"
        if any(source_path.casefold().endswith(ext) for ext in EBOOK_EXTENSIONS)
        else "Managed"
    )


def _inspect(
    config: Config,
    *,
    for_import: bool,
    progress: ProgressReporter | None = None,
) -> tuple[dict[str, Any], list[SourceItem]]:
    source = resolve_source(config.source)
    items = inventory(source, progress)
    diagnostics = run_preflight(config, items, for_import=for_import)
    counts = Counter(item.kind for item in items)
    candidate_paths = {
        item.source_path: normalized_output_path(_output_source_path(item, config))
        for item in items
    }
    ebook_variants = ebook_variant_groups(items, config.ebook_format_preference)
    ebook_aliases = ebook_variant_aliases(ebook_variants)
    manifest: dict[str, Any] | None = None
    manifest_path = config.output_root / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = load_manifest(manifest_path)
        except ValueError:
            manifest = None
    pdf_preflight = {
        item.source_path: inspect_pdf_encryption(item.absolute_path)
        for item in items
        if item.extension == ".pdf" and item.absolute_path is not None
    }
    associated_vtt = {
        vtt.source_path
        for media in items
        if media.kind == "media"
        for vtt in [_matching_vtt(media, items)]
        if vtt is not None and config.transcription_policy != "force"
    }
    archive_summaries: dict[str, Any] = {}
    for item in items:
        if item.kind == "archive" and item.absolute_path:
            try:
                summary = inspect_archive(item.absolute_path)
                archive_summaries[item.source_path] = summary.public_dict()
            except ValueError as exc:
                archive_summaries[item.source_path] = {"error": str(exc)}
    result = {
        "source": {
            "kind": source.kind,
            "path": str(source.local_path) if source.local_path else None,
            "uri": source.source_uri,
            "canonical": source_block(source).get("canonical"),
        },
        "destination": str(config.output_root),
        "counts": dict(sorted(counts.items())),
        "items": [item.public_dict() for item in items],
        "duplicates": exact_duplicate_groups(items, config.ebook_format_preference),
        "ebook_variant_groups": ebook_variants,
        "archives": archive_summaries,
        "diagnostics": [item.public_dict() for item in diagnostics],
        "would_write": ["index.md", "catalog.md", "manifest.json"],
        "existing_output": _inspect_existing_output(config, items),
        "binding": _inspect_binding(manifest, source_block(source)),
        "conflict_groups": analyze_conflicts(
            items,
            candidate_paths,
            existing_manifest=manifest,
            output_root=config.output_root,
            ignored_sources=associated_vtt | set(ebook_aliases),
        ),
        "pdf_preflight": pdf_preflight,
        "ocr": config.ocr_plan(),
        "media_stage_plan": _media_stage_plan(config, items, manifest),
        "ebooks": {
            item.source_path: {
                "format": item.extension.lstrip("."),
                "conversion_route": "docling-ebook",
                "image_policy": config.ebook_image_policy_for(item.source_path),
                "mobi_backend": config.ebook_mobi_backend,
                "planned_output": candidate_paths[item.source_path],
                "planned_asset_dir": (
                    str(Path(candidate_paths[item.source_path]).with_suffix("")) + "_artifacts"
                    if config.ebook_image_policy_for(item.source_path) == "referenced"
                    else None
                ),
            }
            for item in items
            if is_ebook_extension(item.extension)
        },
    }
    return result, items


def _load_conflict_decisions(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Invalid conflict decisions file: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise ConfigError("Conflict decisions must be a JSON object of output path to source path")
    return data


def _inspect_binding(
    manifest: dict[str, Any] | None, current_source: dict[str, Any]
) -> dict[str, Any]:
    """Report whether the destination is bound to a different source."""

    current = current_source.get("canonical")
    if manifest is None:
        return {"bound": None, "requested": current, "mismatch": False}
    recorded = bound_source_key(manifest)
    error = binding_error(manifest, current_source)
    return {
        "bound": recorded,
        "requested": current,
        "mismatch": error is not None,
        "error": error,
    }


def _media_stage_plan(
    config: Config,
    items: list[SourceItem],
    manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    """Summarise requested stages and per-item plan for inspect and dry-run."""

    previous_by_source: dict[str, dict[str, Any]] = {}
    if manifest is not None:
        previous_by_source = {
            str(entry.get("source_path")): entry
            for entry in manifest.get("items", [])
            if isinstance(entry, dict)
        }
    per_item: dict[str, Any] = {}
    for item in items:
        if item.kind != "media":
            continue
        per_item[item.source_path] = stage_plan(
            config, item, previous_by_source.get(item.source_path)
        )
    return {
        "requested": sort_stages(config.media_stages),
        "items": per_item,
    }


def _inspect_existing_output(config: Config, items: list[SourceItem]) -> dict[str, Any]:
    manifest_path = config.output_root / "manifest.json"
    if not manifest_path.exists():
        return {"manifest": False, "changes": [], "conflicts": [], "stale": []}
    try:
        manifest = load_manifest(manifest_path)
    except ValueError as exc:
        return {"manifest": True, "error": str(exc)}
    previous = {str(item.get("source_path")): item for item in manifest.get("items", [])}
    changes: list[str] = []
    conflicts: list[str] = []
    current = {item.source_path for item in items}
    for item in items:
        old = previous.get(item.source_path)
        if old and old.get("source_sha256") != item.sha256:
            changes.append(item.source_path)
        if old and old.get("output_path") and old.get("output_sha256"):
            output = config.output_root / str(old["output_path"])
            if output.exists() and sha256_file(output) != old["output_sha256"]:
                conflicts.append(item.source_path)
        if old and _modified_owned_assets(old, config.output_root):
            conflicts.append(item.source_path)
    return {
        "manifest": True,
        "changes": sorted(changes),
        "conflicts": sorted(conflicts),
        "stale": sorted(path for path in previous if path not in current),
    }


def _expand_archives(
    items: list[SourceItem], config: Config, progress: ProgressReporter | None = None
) -> list[SourceItem]:
    expanded: list[SourceItem] = []
    for item in items:
        if item.kind != "archive":
            expanded.append(item)
            continue
        identity = item.sha256 or hashlib.sha256(item.source_path.encode()).hexdigest()
        archive_path = item.absolute_path
        if archive_path is None:
            if item.source_uri is None:
                raise ValueError(f"Archive has no source: {item.source_path}")
            archive_path = download_archive(
                item.source_uri,
                config.cache_dir / "downloads" / f"{identity}{item.extension}",
            )
        destination = config.cache_dir / "archives" / identity
        if progress:
            progress.emit("archive", "start", source=item.source_path)
        if not destination.exists():
            extract_archive(archive_path, destination)
        children = inventory(resolve_source(str(destination)), progress)
        if progress:
            progress.emit("archive", "complete", source=item.source_path, items=len(children))
        expanded.extend(
            replace(child, source_path=f"{item.source_path}!/{child.source_path}")
            for child in children
        )
    return expanded


def _source_value(item: SourceItem) -> Path | str:
    if item.absolute_path is not None:
        return item.absolute_path
    if item.source_uri is not None:
        return item.source_uri
    raise ValueError(f"Item has no source: {item.source_path}")


def _output_source_path(item: SourceItem, config: Config) -> str:
    source_path = item.source_path[:-4] if item.extension == ".fb2.zip" else item.source_path
    if config.layout == "mirror":
        return source_path
    matches = [
        (source, destination)
        for source, destination in config.path_map.items()
        if source_path == source or source_path.startswith(f"{source}/")
    ]
    if not matches:
        raise ConfigError(f"No path_map entry matches source path: {source_path}")
    source, destination = max(matches, key=lambda pair: len(pair[0]))
    suffix = source_path[len(source) :].lstrip("/")
    return "/".join(part for part in (destination, suffix) if part)


def _metadata(item: SourceItem, config: Config, status: str, content_kind: str) -> dict[str, Any]:
    metadata = {
        "type": "source",
        "source": Path(config.source).name or config.source,
        "content_kind": content_kind,
        "source_path": item.source_path if not item.source_uri else None,
        "source_uri": item.source_uri,
        "source_paths": [item.source_path],
        "source_hashes": [f"sha256:{item.sha256}"] if item.sha256 else [],
        "status": status,
        "language": config.transcription_language,
        "importer": "media-import",
        "importer_version": IMPORTER_VERSION,
        "transcription_provider": config.transcription_provider
        if content_kind == "media_transcript"
        else None,
        "transcription_model": config.transcription_model
        if content_kind == "media_transcript"
        else None,
        "original_format": item.extension.lstrip("."),
    }
    if content_kind == "media_transcript":
        metadata.update(_route_fields(config))
    return metadata


def _route_fields(config: Config) -> dict[str, Any]:
    """Expose requested and resolved media routing without changing old fields."""

    requested_provider = config._route_requested_provider or config.transcription_provider
    requested_model = config._route_requested_model or config.transcription_model
    requested_language = config._route_requested_language or config.transcription_language
    status = config._route_status
    method = config._route_method
    return {
        "requested_transcription_provider": requested_provider,
        "resolved_transcription_provider": config.transcription_provider,
        "requested_transcription_model": requested_model,
        "resolved_transcription_model": config.transcription_model,
        "requested_transcription_language": requested_language,
        "resolved_transcription_language": config.transcription_language,
        "detected_language": config._route_detected_language,
        "detection_confidence": config._route_confidence,
        "detection_sample_count": config._route_sample_count,
        "detection_status": status,
        "detection_method": method,
        "transcription_route_reason": config._route_reason,
        "route_warnings": list(config._route_warnings),
        "auto_routed": config._route_auto_detected,
        "asr_profile_branch": config._route_profile_branch,
        "asr_profile_device": config._route_profile_device,
        "asr_profile_warnings": list(config._route_profile_warnings),
        "resolved_docling_device": config.docling_device,
    }


def _vtt_events(path: Path) -> list[DocumentEvent]:
    events: list[DocumentEvent] = []
    cue: list[str] = []
    index = 0
    pending_track: Track | None = None

    def seconds(hours: str | None, minutes: str, secs: str, millis: str) -> float:
        return int(hours or 0) * 3600 + int(minutes) * 60 + int(secs) + int(millis) / 1000

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines() + [""]:
        line = raw.strip()
        if "-->" in line:
            match = VTT_TIMING.search(line)
            if match:
                values = match.groups()
                pending_track = Track(
                    seconds(values[0], values[1], values[2], values[3]),
                    seconds(values[4], values[5], values[6], values[7]),
                    None,
                )
            continue
        if not line:
            if cue:
                text = " ".join(cue).strip()
                if text and text.casefold() != "webvtt":
                    events.append(DocumentEvent(f"vtt-{index}", "text", text, pending_track, None))
                    index += 1
                cue.clear()
                pending_track = None
            continue
        if line.isdigit() or line.casefold() == "webvtt":
            continue
        cue.append(line)
    return events


def _matching_vtt(item: SourceItem, items: list[SourceItem]) -> SourceItem | None:
    stem = Path(item.source_path).with_suffix("")
    for candidate in items:
        if candidate.extension == ".vtt" and Path(candidate.source_path).with_suffix("") == stem:
            return candidate
    return None


def _conversion_status(result: Any) -> tuple[str, list[str]]:
    status_value = str(getattr(result, "status", "success")).casefold()
    errors = [
        str(getattr(error, "error_message", error)) for error in getattr(result, "errors", [])
    ]
    if "failure" in status_value:
        return "failed", errors
    if "partial" in status_value or errors:
        return "partial", errors
    return "complete", errors


def _cache_docling(
    document: Any,
    item: SourceItem,
    config: Config,
    *,
    exclude_images: bool = False,
) -> str | None:
    identity = item.sha256 or hashlib.sha256(item.source_path.encode()).hexdigest()
    path = config.cache_dir / "docling" / f"{identity}.json"
    try:
        if exclude_images and hasattr(document, "model_dump"):
            data = document.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
                exclude={"pictures": {"__all__": {"image"}}},
            )
        else:
            data = document.export_to_dict()
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    except Exception:
        return None
    atomic_write(path, payload + "\n", [config.cache_dir])
    return str(path)


def _process_item(
    item: SourceItem,
    items: list[SourceItem],
    config: Config,
    output_root: Path,
    progress: ProgressReporter | None = None,
    output_path: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    if item.kind == "media":
        return _run_media_stages(
            item,
            items,
            config,
            output_root,
            config._stage_previous,
            progress,
        )

    title = title_from_path(item.source_path)
    events: list[DocumentEvent] = []
    errors: list[str] = []
    cache_path: str | None = None
    office_details: dict[str, Any] = {}

    if item.kind == "document":
        started = time.monotonic()
        if progress:
            progress.emit(
                "document",
                "start",
                source=item.source_path,
                engine=config.ocr_document_engine or "docling",
            )
        result: Any = None
        try:
            if is_ebook_extension(item.extension):
                if output_path is None:
                    raise ValueError("Ebook conversion requires a resolved output path")
                ebook_config = replace(
                    config,
                    ebook_image_policy=config.ebook_image_policy_for(item.source_path),
                )
                body, document, ebook_details = convert_ebook_document(
                    _source_value(item), ebook_config, output_path, output_root
                )
                status, errors = "complete", []
                cache_path = None
                route = "docling-ebook"
            else:
                result = convert_document(
                    _source_value(item),
                    config,
                    progress=progress,
                    output_path=output_path,
                    output_root=output_root,
                )
                status, errors = _conversion_status(result)
                document = result.document
                cache_path = _cache_docling(document, item, config)
                fallback_details = dict(getattr(result, "details", {}) or {})
                if (
                    item.extension in REFERENCED_OFFICE_EXTENSIONS
                    and output_path is not None
                    and hasattr(document, "save_as_markdown")
                    and not fallback_details.get("assets")
                ):
                    body, office_details = export_office_referenced_markdown(
                        document, output_path, output_root
                    )
                    # Preserve fallback-only reporting (for example external
                    # images that were safely skipped) alongside the export.
                    for key in ("fallback_warnings", "fallback_external_images",
                                "fallback_missing_assets", "office_external_images"):
                        if key in fallback_details:
                            office_details[key] = fallback_details[key]
                else:
                    body = export_markdown(document)
                    office_details = fallback_details
                ebook_details = {}
                route = str(getattr(result, "route", "docling"))
        except Exception:
            if progress:
                progress.emit(
                    "document",
                    "failed",
                    source=item.source_path,
                    elapsed=f"{time.monotonic() - started:.1f}s",
                )
            raise
        if progress:
            progress.emit(
                "document",
                "complete",
                result=status,
                source=item.source_path,
                route=route,
                elapsed=f"{time.monotonic() - started:.1f}s",
            )
        details: dict[str, Any] = {
            "status": status,
            "errors": errors,
            "warnings": list(ebook_details.get("ebook_warnings", [])),
            "cache_path": cache_path,
            "content_sha256": normalized_text_hash(body),
            "conversion_route": route,
        }
        ocr_provenance = getattr(result, "provenance", None) if route == "ocr" else None
        if isinstance(ocr_provenance, dict) and ocr_provenance:
            details["ocr_provenance"] = ocr_provenance
        details.update(ebook_details)
        details.update(office_details)
        details["warnings"] = list(
            dict.fromkeys(
                [
                    *details["warnings"],
                    *office_details.get("fallback_warnings", []),
                ]
            )
        )
        return render_document_markdown(
            title=title,
            metadata=_metadata(item, config, status, "document"),
            body=body,
        ), details

    if item.kind == "docling" and item.absolute_path:
        if item.extension == ".vtt":
            events = _vtt_events(item.absolute_path)
            text = render_media_markdown(
                title=title,
                metadata=_metadata(item, config, "complete", "media_transcript"),
                events=events,
                visual_text={},
            )
            return text, {
                "status": "complete",
                "errors": [],
                "events": [event.manifest_dict() for event in events],
            }
        started = time.monotonic()
        if progress:
            progress.emit("document", "start", source=item.source_path, engine="docling")
        document = load_docling_document(item.absolute_path)
        events = list(iter_events(document))
        if any(event.track is not None for event in events):
            text = render_media_markdown(
                title=title,
                metadata=_metadata(item, config, "complete", "media_transcript"),
                events=events,
                visual_text={},
            )
        else:
            body = export_markdown(document)
            text = render_document_markdown(
                title=title,
                metadata=_metadata(item, config, "complete", "document"),
                body=body,
            )
        details = {
            "status": "complete",
            "errors": [],
            "events": [event.manifest_dict() for event in events],
        }
        if not any(event.track is not None for event in events):
            details["content_sha256"] = normalized_text_hash(body)
        if progress:
            progress.emit(
                "document",
                "complete",
                result="complete",
                source=item.source_path,
                route="docling-import",
                elapsed=f"{time.monotonic() - started:.1f}s",
            )
        return text, details

    raise ValueError(f"Unsupported source type: {item.kind}")


def _write_indexes(output_root: Path, records: list[dict[str, Any]]) -> None:
    rows = [
        "# Catalog",
        "",
        "| Kind | Source | Artifact | Status | Duplicate of |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in records:
        artifact = item.get("output_path")
        link = f"[[{Path(str(artifact)).with_suffix('').as_posix()}]]" if artifact else ""
        kind = item.get("kind", "")
        source_path = item.get("source_path", "")
        status = item.get("status", "")
        canonical = item.get("canonical_output_path")
        canonical_link = (
            f"[[{Path(str(canonical)).with_suffix('').as_posix()}]]" if canonical else ""
        )
        rows.append(f"| {kind} | `{source_path}` | {link} | {status} | {canonical_link} |")
    catalog = "\n".join(rows) + "\n"
    index = (
        "# Imported Corpus\n\n"
        "1. Search [[catalog]] by title, source path, or content kind.\n"
        "2. Open the linked transcript or document.\n"
        "3. Read `### Visual Text` blocks for sampled slide or screen text.\n"
        "4. Use source provenance in frontmatter when citing content.\n"
    )
    atomic_write(output_root / "catalog.md", catalog, [output_root])
    atomic_write(output_root / "index.md", index, [output_root])
    grouped: dict[Path, list[dict[str, Any]]] = {}
    for record in records:
        output_path = record.get("output_path")
        if not output_path:
            continue
        parent = Path(str(output_path)).parent
        if parent == Path("."):
            continue
        grouped.setdefault(parent, []).append(record)
    for parent, children in grouped.items():
        directory = output_root / parent
        index_path = directory / "index.md"
        existing_index = (
            index_path.read_text(encoding="utf-8", errors="replace") if index_path.exists() else ""
        )
        is_generated_index = "generated_by: media-import-directory-index" in existing_index
        if index_path.exists() and not is_generated_index:
            index_path = directory / "directory-index.md"
        lines = [
            "---",
            "generated_by: media-import-directory-index",
            "---",
            "",
            f"# {parent.name}",
            "",
        ]
        ordered_children = sorted(
            children, key=lambda value: str(value.get("output_path", "")).casefold()
        )
        for child in ordered_children:
            child_path = Path(str(child["output_path"]))
            link = child_path.relative_to(parent).with_suffix("").as_posix()
            lines.append(f"- [[{link}]] — `{child.get('source_path', '')}`")
        atomic_write(index_path, "\n".join(lines) + "\n", [output_root])


def _owned_assets_match(record: dict[str, Any], output_root: Path) -> bool:
    for asset in record.get("assets", []):
        path = (output_root / str(asset.get("path", ""))).resolve()
        expected = asset.get("sha256")
        if (
            not path.is_relative_to(output_root.resolve())
            or not path.is_file()
            or not expected
            or sha256_file(path) != expected
        ):
            return False
    return True


def _modified_owned_assets(record: dict[str, Any], output_root: Path) -> list[str]:
    modified: list[str] = []
    for asset in record.get("assets", []):
        relative = str(asset.get("path", ""))
        path = (output_root / relative).resolve()
        expected = asset.get("sha256")
        if (
            path.is_relative_to(output_root.resolve())
            and path.is_file()
            and expected
            and sha256_file(path) != expected
        ):
            modified.append(relative)
    return modified


def _remove_owned_assets(record: dict[str, Any], output_root: Path) -> tuple[int, list[str]]:
    removed = 0
    conflicts: list[str] = []
    parents: set[Path] = set()
    for asset in record.get("assets", []):
        relative = str(asset.get("path", ""))
        path = (output_root / relative).resolve()
        if not path.is_relative_to(output_root.resolve()):
            conflicts.append(relative)
            continue
        parents.add(path.parent)
        if not path.exists():
            continue
        expected = asset.get("sha256")
        if not expected or sha256_file(path) != expected:
            conflicts.append(relative)
            continue
        path.unlink()
        removed += 1
    for parent in sorted(parents, key=lambda value: len(value.parts), reverse=True):
        if parent != output_root.resolve() and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    return removed, conflicts


def _rollback_asset_writes(
    writes: list[tuple[Path, bytes | None, bytes]],
) -> None:
    for path, previous, payload in reversed(writes):
        try:
            if not path.is_file() or path.read_bytes() != payload:
                continue
            if previous is None:
                path.unlink()
            else:
                path.write_bytes(previous)
        except OSError:
            continue


def _auto_route_matches(previous: dict[str, Any], config: Config) -> bool:
    """Legacy auto records without a resolved route are never resumable.

    The resolved device is part of the route: a profile can move the same
    provider/model between CPU and a GPU, and that changes the output. A record
    from before the device was stored is treated as a mismatch, so an existing
    auto item is re-imported instead of reused on an unverified device.
    """

    if not config._route_auto_detected:
        return True
    expected = {
        "resolved_transcription_provider": config.transcription_provider,
        "resolved_transcription_language": config.transcription_language,
        "resolved_transcription_model": config.transcription_model,
        "resolved_docling_device": config.docling_device,
    }
    return all(key in previous and previous[key] == value for key, value in expected.items())


def _track_from_manifest(value: Any) -> Track | None:
    if not isinstance(value, dict):
        return None
    return Track(
        start_time=value.get("start_time"),
        end_time=value.get("end_time"),
        voice=value.get("voice"),
    )


def _media_stage_skip_reason(stage: str, config: Config, item: SourceItem) -> str | None:
    """Return why a selected stage cannot run for this item, or ``None``."""

    if stage == STAGE_ASR and config.transcription_provider == "off":
        return "transcription_provider=off"
    if stage == STAGE_FRAMES:
        if not is_video_extension(item.extension):
            return "source is not a video"
        if config.frame_mode == "none":
            return "frame_mode=none"
    return None


def _reused_stage_record(
    name: str,
    previous_stage: dict[str, Any],
    *,
    base: dict[str, Any],
) -> dict[str, Any]:
    """Carry a previously successful stage forward unchanged."""

    record = dict(previous_stage)
    record["status"] = previous_stage.get("status", STATE_SUCCESSFUL)
    for key in ("transcription_provider", "cache_path"):
        if key in base:
            record[key] = base[key]
    return record


def _prior_stage_payload(
    name: str,
    previous: dict[str, Any] | None,
    previous_stage: dict[str, Any],
) -> dict[str, Any]:
    """Extract a retained stage's rendered payload from the previous run."""

    payload: dict[str, Any] = {}
    if not previous:
        return payload
    if name == STAGE_ASR:
        payload["events"] = [
            dict(event) for event in previous.get("asr_events", previous.get("events", []))
        ]
        payload["provider"] = previous_stage.get(
            "transcription_provider", previous.get("transcription_provider")
        )
    elif name == STAGE_FRAMES:
        payload["visual"] = {
            str(key): dict(value)
            for key, value in (previous.get("frame_ocr") or {}).items()
            if isinstance(value, dict)
        }
    return payload


def _media_output_path(
    item: SourceItem,
    config: Config,
    previous: dict[str, Any] | None,
    planned_relative: str,
    output_root: Path,
    source_hash: str,
) -> Path:
    """Resolve the markdown path without combining two source versions.

    When the source hash changed, the old artifact is a different version. Its
    owned output is kept untouched and the new version is written to a path
    disambiguated by the new hash prefix, so one file never mixes versions.
    """

    if planned_relative == normalized_output_path(_output_source_path(item, config)):
        output_path = output_path_for(
            _output_source_path(item, config), output_root, source_hash
        )
    else:
        output_path = output_path_for(planned_relative, output_root, source_hash)
    previous_hash = (previous or {}).get("source_sha256")
    previous_output = (previous or {}).get("output_path")
    if previous and previous_hash and previous_hash != item.sha256 and previous_output:
        previous_path = (output_root / str(previous_output)).resolve()
        if output_path.resolve() == previous_path:
            output_path = output_path.with_name(
                f"{output_path.stem}-{source_hash[:8]}{output_path.suffix}"
            )
    return output_path


def _run_media_stages(
    item: SourceItem,
    items: list[SourceItem],
    resolved_config: Config,
    output_root: Path,
    previous: dict[str, Any] | None,
    progress: ProgressReporter | None,
) -> tuple[str, dict[str, Any]]:
    """Run only the stages selected for this item, preserving prior success.

    Returns the rendered Markdown, the record details, the per-stage records,
    and whether any requested stage failed or is incomplete.
    """

    requested = requested_stages(resolved_config, item)
    prior_stages = legacy_stage_records(previous) if previous else {}
    same_hash = (
        previous is not None and previous.get("source_sha256") == item.sha256
    )
    retained = reusable_stages(previous, item.sha256) if same_hash else {}

    asr_events: list[dict[str, Any]] = []
    visual_results: dict[str, dict[str, Any]] = {}
    provider: str | None = None
    cache_path: str | None = None
    stage_records: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    need_asr = STAGE_ASR in requested and STAGE_ASR not in retained
    need_frames = STAGE_FRAMES in requested and STAGE_FRAMES not in retained

    # Load retained stages first so a fresh stage can be merged beside them.
    if STAGE_ASR in retained:
        carried = _prior_stage_payload(STAGE_ASR, previous, retained[STAGE_ASR])
        asr_events = carried.get("events", [])
        provider = carried.get("provider")
        cache_path = retained[STAGE_ASR].get("cache_path", (previous or {}).get("cache_path"))
    if STAGE_FRAMES in retained:
        carried = _prior_stage_payload(STAGE_FRAMES, previous, retained[STAGE_FRAMES])
        visual_results = carried.get("visual", {})

    # A page VTT always supplies ASR unless the policy forces a fresh pass.
    vtt = _matching_vtt(item, items)
    use_vtt = (
        vtt is not None
        and vtt.absolute_path
        and resolved_config.transcription_policy != "force"
    )

    if need_asr:
        if use_vtt and vtt and vtt.absolute_path:
            asr_events = [
                event.manifest_dict() for event in _vtt_events(vtt.absolute_path)
            ]
            provider = "existing"
            state = STATE_SUCCESSFUL_EMPTY if not asr_events else STATE_SUCCESSFUL
            stage_records[STAGE_ASR] = stage_record(
                state, source_sha256=item.sha256, transcription_provider=provider
            )
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result="reused",
                    source=item.source_path,
                    provider=provider,
                )
        elif resolved_config.transcription_provider in {"existing", "off"}:
            provider = resolved_config.transcription_provider
            errors.append("No reusable transcript is available and ASR is disabled")
            stage_records[STAGE_ASR] = stage_record(
                STATE_FAILED,
                source_sha256=item.sha256,
                transcription_provider=provider,
                reason="no reusable transcript and ASR disabled",
            )
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result="failed",
                    source=item.source_path,
                    provider=provider,
                )
        else:
            started = time.monotonic()
            if progress:
                progress.emit(
                    "transcription",
                    "start",
                    source=item.source_path,
                    provider=resolved_config.transcription_provider,
                )
            try:
                result = convert_media(
                    _source_value(item), resolved_config, item.extension, sample_frames=False
                )
            except Exception:
                if progress:
                    progress.emit(
                        "transcription",
                        "failed",
                        source=item.source_path,
                        elapsed=f"{time.monotonic() - started:.1f}s",
                    )
                raise
            status, status_errors = _conversion_status(result)
            errors.extend(status_errors)
            document = result.document
            cache_path = _cache_docling(
                document, item, resolved_config, exclude_images=True
            )
            provider = resolved_config.transcription_provider
            asr_events = [
                event.manifest_dict()
                for event in iter_events(document)
                if event.kind == "text"
            ]
            empty = not any(event.get("text") for event in asr_events)
            if status == "failed" or status == "partial":
                state = STATE_FAILED if status == "failed" else STATE_INCOMPLETE
            else:
                state = STATE_SUCCESSFUL_EMPTY if empty else STATE_SUCCESSFUL
            stage_records[STAGE_ASR] = stage_record(
                state,
                source_sha256=item.sha256,
                transcription_provider=provider,
                empty=empty,
                cache_path=cache_path,
            )
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result=state,
                    source=item.source_path,
                    provider=provider,
                    elapsed=f"{time.monotonic() - started:.1f}s",
                )

    if need_frames:
        started = time.monotonic()
        if progress:
            progress.emit("frames", "start", source=item.source_path)
        frame_result = convert_frames(_source_value(item), resolved_config, item.extension)
        frame_events = list(iter_events(frame_result.document))
        frame_error: list[str] = []
        for event in frame_events:
            if event.kind != "picture":
                continue
            visual: dict[str, Any] = {}
            if resolved_config.frame_mode in {"text-and-images", "images"}:
                identity = item.sha256 or hashlib.sha256(item.source_path.encode()).hexdigest()
                event_hash = hashlib.sha256(event.event_id.encode()).hexdigest()[:12]
                image_relative = (
                    Path("assets")
                    / f"{Path(item.source_path).stem}-{identity[:8]}"
                    / f"{event_hash}.png"
                )
                save_picture(
                    frame_result.document,
                    event.item,
                    output_root / image_relative,
                    output_root,
                )
                visual["image_path"] = image_relative.as_posix()
            if resolved_config.frame_mode in {"text", "text-and-images"}:
                ocr_started = time.monotonic()
                if progress:
                    progress.emit(
                        "ocr",
                        "start",
                        detail=True,
                        source=item.source_path,
                        frame=event.event_id,
                        engine=resolved_config.ocr_frame_engine
                        or resolved_config.ocr_engine
                        or "default",
                    )
                try:
                    visual.update(
                        recognize_picture(frame_result.document, event.item, resolved_config)
                    )
                except Exception as exc:
                    frame_error.append(f"Frame OCR failed for {event.event_id}: {exc}")
                if progress:
                    progress.emit(
                        "ocr",
                        "complete",
                        detail=True,
                        source=item.source_path,
                        frame=event.event_id,
                        elapsed=f"{time.monotonic() - ocr_started:.1f}s",
                    )
            visual_results[event.event_id] = visual
        frame_count = len(visual_results)
        if frame_error:
            errors.extend(frame_error)
            state = STATE_INCOMPLETE
        else:
            state = STATE_SUCCESSFUL_EMPTY if not frame_count else STATE_SUCCESSFUL
        stage_records[STAGE_FRAMES] = stage_record(
            state,
            source_sha256=item.sha256,
            frame_count=frame_count,
            frames_with_text=sum(
                bool(value.get("text")) for value in visual_results.values()
            ),
            cache_path=None,
        )
        if progress:
            progress.emit(
                "frames",
                "complete",
                result=state,
                source=item.source_path,
                elapsed=f"{time.monotonic() - started:.1f}s",
            )

    # Retained stages keep their prior record; unselected stages are recorded so
    # a later run can distinguish "not requested" from "failed".
    for name in STAGE_ASR, STAGE_FRAMES:
        if name in retained:
            stage_records[name] = _reused_stage_record(
                name,
                retained[name],
                base={"transcription_provider": provider, "cache_path": cache_path},
            )
        elif name not in stage_records:
            if name in requested:
                reason = _media_stage_skip_reason(name, resolved_config, item)
                stage_records[name] = stage_record(
                    STATE_FAILED,
                    source_sha256=item.sha256,
                    reason=reason or "stage did not run",
                )
            elif name in prior_stages and not same_hash:
                stage_records[name] = stage_record(
                    STATE_NOT_REQUESTED,
                    source_sha256=item.sha256,
                    reason="source hash changed; prior output not combined",
                )
            else:
                stage_records[name] = stage_record(
                    STATE_NOT_REQUESTED, source_sha256=item.sha256
                )

    overall = completion_status(stage_records, expected=requested)
    if not requested:
        overall = "complete"

    # Render only the retained or requested stages; a frames-only pass has no
    # transcript events and must not invent them.
    all_events = [
        DocumentEvent(
            event_id=str(event.get("event_id")),
            kind=str(event.get("kind")),
            text=str(event.get("text", "")),
            track=_track_from_manifest(event.get("track")),
            item=None,
        )
        for event in asr_events
    ]
    metadata = _metadata(item, resolved_config, overall, "media_transcript")
    if provider:
        metadata["transcription_provider"] = provider
    text = render_media_markdown(
        title=title_from_path(item.source_path),
        metadata=metadata,
        events=all_events,
        visual_text=visual_results,
    )
    details = {
        "status": overall,
        "errors": errors,
        "transcription_provider": provider,
        "transcription_model": resolved_config.transcription_model,
        "stages": stage_records,
        "requested_stages": requested,
        "asr_events": asr_events,
        "events": asr_events,
        "frame_ocr": visual_results,
        "frame_count": len(visual_results),
        "frames_with_text": sum(
            bool(value.get("text")) for value in visual_results.values()
        ),
        "cache_path": cache_path,
    }
    return text, details


def _run_import(
    config: Config,
    items: list[SourceItem],
    managed_kinds: set[str] | None = None,
    progress: ProgressReporter | None = None,
    conflict_decisions: dict[str, str] | None = None,
    preflight_diagnostics: list[Diagnostic] | None = None,
) -> dict[str, Any]:
    output_root = config.output_root
    ebook_variants = ebook_variant_groups(items, config.ebook_format_preference)
    ebook_aliases = ebook_variant_aliases(ebook_variants)
    duplicate_groups = exact_duplicate_groups(items, config.ebook_format_preference)
    duplicate_aliases = {
        alias: cast(str, group["canonical"])
        for group in duplicate_groups
        for alias in cast(list[str], group.get("aliases", []))
    }
    duplicate_aliases.update(ebook_aliases)
    associated_vtt = {
        vtt.source_path: media.source_path
        for media in items
        if media.kind == "media"
        for vtt in [_matching_vtt(media, items)]
        if vtt is not None and config.transcription_policy != "force"
    }
    candidate_paths = {
        item.source_path: normalized_output_path(_output_source_path(item, config))
        for item in items
    }
    planned_outputs, selected_aliases, unresolved = build_output_plan(
        items,
        candidate_paths,
        conflict_decisions or {},
        {**duplicate_aliases, **associated_vtt},
    )
    if unresolved:
        names = ", ".join(unresolved)
        raise ConfigError(
            f"Unresolved same-basename media conflicts; provide --conflict-decisions: {names}"
        )
    duplicate_aliases.update(selected_aliases)

    manifest_path = output_root / "manifest.json"
    source = resolve_source(config.source)
    current_source = source_block(source)
    # Refuse a destination bound to another source before the output root,
    # cache directory, or manifest is touched. This runs for dry-run and live.
    if manifest_path.exists():
        try:
            existing = load_manifest(manifest_path)
        except ValueError:
            existing = None
        if existing is not None:
            error = binding_error(existing, current_source)
            if error is not None:
                raise ConfigError(error)

    output_root.mkdir(parents=True, exist_ok=True)
    config.cache_dir.mkdir(parents=True, exist_ok=True)
    manifest = new_manifest(config.public_dict(), current_source)
    if manifest_path.exists():
        old_manifest = load_manifest(manifest_path)
        old_by_source = {
            str(item.get("source_path")): item for item in old_manifest.get("items", [])
        }
        old_config_value = old_manifest.get("config")
        old_config = dict(old_config_value) if isinstance(old_config_value, dict) else {}
        if "ebook_format_preference" not in old_config:
            old_config["ebook_format_preference"] = list(EBOOK_FORMAT_PREFERENCE)
        same_profile = old_config == config.public_dict()
    else:
        old_by_source = {}
        same_profile = False
    if managed_kinds is not None:
        manifest["items"].extend(
            dict(item)
            for item in old_by_source.values()
            if item.get("kind") not in managed_kinds and not item.get("stale")
        )
    manifest["duplicates"] = duplicate_groups
    manifest["ebook_variant_groups"] = ebook_variants
    content_canonicals = {
        str(item["content_sha256"]): str(item.get("output_path", ""))
        for item in old_by_source.values()
        if item.get("status") == "complete" and item.get("content_sha256")
    }
    if progress:
        progress.emit("import", "start", items=len(items), output=str(output_root))

    total = len(items)
    for index, item in enumerate(items, start=1):
        if progress:
            progress.emit(
                "item",
                "start",
                index=index,
                total=total,
                kind=item.kind,
                source=item.source_path,
            )
        record: dict[str, Any] = {
            "source_path": item.source_path,
            "source_uri": item.source_uri,
            "source_sha256": item.sha256,
            "size": item.size,
            "mtime_ns": item.mtime_ns,
            "kind": item.kind,
            "status": "pending",
            "warnings": [],
            "errors": [],
        }
        if item.source_path in duplicate_aliases:
            is_ebook_variant = item.source_path in ebook_aliases
            record.update(
                {
                    "status": "duplicate",
                    "canonical_source_path": ebook_aliases.get(
                        item.source_path, duplicate_aliases[item.source_path]
                    ),
                }
            )
            if is_ebook_variant:
                record.update(
                    {
                        "duplicate_reason": "ebook-variant",
                        "content_compared": False,
                        "alias_of": ebook_aliases[item.source_path],
                        "warnings": [EBOOK_VARIANT_WARNING],
                    }
                )
            manifest["items"].append(record)
            save_manifest(manifest_path, manifest, output_root)
            if progress:
                progress.emit(
                    "item",
                    "complete",
                    index=index,
                    total=total,
                    result="duplicate",
                    source=item.source_path,
                )
            continue
        if item.source_path in associated_vtt:
            record.update(
                {
                    "status": "reused",
                    "canonical_source_path": associated_vtt[item.source_path],
                }
            )
            manifest["items"].append(record)
            save_manifest(manifest_path, manifest, output_root)
            if progress:
                progress.emit(
                    "item",
                    "complete",
                    index=index,
                    total=total,
                    result="reused",
                    source=item.source_path,
                )
            continue
        if item.kind == "unsupported":
            record.update(
                {"status": "unsupported", "errors": [f"Unsupported source type: {item.kind}"]}
            )
            manifest["items"].append(record)
            save_manifest(manifest_path, manifest, output_root)
            if progress:
                progress.emit(
                    "item",
                    "complete",
                    index=index,
                    total=total,
                    result="unsupported",
                    source=item.source_path,
                )
            continue
        asset_writes: list[tuple[Path, bytes | None, bytes]] = []
        try:
            source_hash = item.sha256 or hashlib.sha256(item.source_path.encode()).hexdigest()
            planned_relative = planned_outputs[item.source_path]
            if planned_relative == candidate_paths[item.source_path]:
                output_path = output_path_for(
                    _output_source_path(item, config), output_root, source_hash
                )
            else:
                output_path = output_path_for(planned_relative, output_root, source_hash)
            relative_output = output_path.relative_to(output_root).as_posix()
            previous = old_by_source.get(item.source_path)
            if item.kind == "media":
                output_path = _media_output_path(
                    item,
                    config,
                    previous,
                    planned_relative,
                    output_root,
                    source_hash,
                )
                relative_output = output_path.relative_to(output_root).as_posix()
            resolved_config = config
            route_diagnostics: list[Diagnostic] = []
            if item.kind == "media":
                vtt = _matching_vtt(item, items)
                reusable_vtt = (
                    vtt is not None
                    and vtt.absolute_path is not None
                    and config.transcription_policy != "force"
                )
                resolved_config = resolve_media_route(
                    _source_value(item),
                    config,
                    media_sha256=item.sha256,
                    reusable_vtt=reusable_vtt,
                )
                route = _route_fields(resolved_config)
                record.update(route)
                record["warnings"].extend(resolved_config._route_warnings)
                if (
                    config.transcription_provider == "auto"
                    and (
                        resolved_config.transcription_provider != config.transcription_provider
                        or resolved_config.transcription_language != config.transcription_language
                        or resolved_config.transcription_model != config.transcription_model
                    )
                ):
                    route_diagnostics = run_preflight(
                        resolved_config,
                        [item],
                        for_import=True,
                    )
                    record["warnings"].extend(
                        diagnostic.message
                        for diagnostic in route_diagnostics
                        if diagnostic.level == "warning"
                    )
            if (
                item.kind != "media"
                and same_profile
                and previous
                and previous.get("source_sha256") == item.sha256
                and previous.get("output_path") == relative_output
                and previous.get("output_sha256")
                and output_path.exists()
                and sha256_file(output_path) == previous["output_sha256"]
                and _owned_assets_match(previous, output_root)
                and _auto_route_matches(previous, resolved_config)
            ):
                reused = dict(previous)
                reused["resumed"] = True
                # A record previously marked missing (source temporarily gone)
                # returns to its successful state when the source is present
                # again and all hashes still match.
                if reused.get("status") == "missing":
                    reused["status"] = "complete"
                reused.pop("stale", None)
                manifest["items"].append(reused)
                save_manifest(manifest_path, manifest, output_root)
                if progress:
                    progress.emit(
                        "item",
                        "complete",
                        index=index,
                        total=total,
                        result="resumed",
                        source=item.source_path,
                    )
                continue
            item_diagnostics = [
                diagnostic
                for diagnostic in preflight_diagnostics or []
                if diagnostic.source_path == item.source_path and diagnostic.level == "error"
            ]
            item_diagnostics.extend(
                diagnostic for diagnostic in route_diagnostics if diagnostic.level == "error"
            )
            if item_diagnostics:
                record.update(
                    {
                        "status": "blocked",
                        "diagnostics": [
                            diagnostic.public_dict() for diagnostic in item_diagnostics
                        ],
                        "errors": [diagnostic.message for diagnostic in item_diagnostics],
                    }
                )
                manifest["items"].append(record)
                save_manifest(manifest_path, manifest, output_root)
                if progress:
                    progress.emit(
                        "item",
                        "complete",
                        index=index,
                        total=total,
                        result="blocked",
                        source=item.source_path,
                    )
                continue
            modified_assets = _modified_owned_assets(previous, output_root) if previous else []
            if previous and (
                (
                    output_path.exists()
                    and previous.get("output_sha256")
                    and sha256_file(output_path) != previous["output_sha256"]
                )
                or modified_assets
            ):
                errors = ["Existing owned output was modified; refusing to overwrite"]
                if modified_assets:
                    errors = [
                        f"Existing owned {_asset_label(item.source_path).lower()} assets were "
                        "modified; "
                        "refusing to overwrite: "
                        + ", ".join(modified_assets)
                    ]
                record.update(
                    {
                        "status": "conflict",
                        "output_path": relative_output,
                        "errors": errors,
                    }
                )
                manifest["items"].append(record)
                save_manifest(manifest_path, manifest, output_root)
                if progress:
                    progress.emit(
                        "item",
                        "complete",
                        index=index,
                        total=total,
                        result="conflict",
                        source=item.source_path,
                    )
                continue
            try:
                stage_config = (
                    replace(resolved_config, _stage_previous=previous)
                    if item.kind == "media"
                    else resolved_config
                )
                text, details = _process_item(
                    item,
                    items,
                    stage_config,
                    output_root,
                    progress,
                    output_path,
                )
            finally:
                if item.kind == "media":
                    release_media_memory()
            asset_payloads = details.pop("_asset_payloads", [])
            content_hash = details.get("content_sha256")
            if item.kind == "document" and content_hash in content_canonicals:
                for key in ("assets", "asset_dir", "office_image_mode"):
                    details.pop(key, None)
                record.update(details)
                record.update(
                    {
                        "status": "duplicate",
                        "canonical_output_path": content_canonicals[str(content_hash)],
                    }
                )
                manifest["items"].append(record)
                save_manifest(manifest_path, manifest, output_root)
                if progress:
                    progress.emit(
                        "item",
                        "complete",
                        index=index,
                        total=total,
                        result="duplicate",
                        source=item.source_path,
                    )
                continue
            previous_assets = {
                str(asset.get("path")): asset for asset in (previous or {}).get("assets", [])
            }
            asset_conflicts: list[str] = []
            for asset in asset_payloads:
                relative_asset = str(asset["path"])
                destination = (output_root / relative_asset).resolve()
                old_asset = previous_assets.get(relative_asset)
                if destination.exists() and (
                    old_asset is None
                    or not old_asset.get("sha256")
                    or sha256_file(destination) != old_asset["sha256"]
                ):
                    asset_conflicts.append(relative_asset)
            if asset_conflicts:
                record.update(details)
                record.update(
                    {
                        "status": "conflict",
                        "output_path": relative_output,
                        "errors": [
                        f"{_asset_label(item.source_path)} asset path is occupied or modified; "
                        "refusing to overwrite: "
                            + ", ".join(asset_conflicts)
                        ],
                    }
                )
                manifest["items"].append(record)
                save_manifest(manifest_path, manifest, output_root)
                continue
            for asset in asset_payloads:
                destination = output_root / str(asset["path"])
                asset_payload = asset["data"]
                previous_bytes = destination.read_bytes() if destination.is_file() else None
                asset_writes.append((destination, previous_bytes, asset_payload))
                atomic_write(destination, asset_payload, [output_root])
            if item.kind == "media" and details.get("status") == "failed":
                # A requested media stage failed. Keep any previous successful
                # artifact untouched and record the failure; do not write a
                # partial version over it.
                record.update(details)
                record["errors"].extend(
                    stage_failure_codes(details, expected_stages=details.get("requested_stages"))
                )
                if previous:
                    record["retained_output_path"] = previous.get("output_path")
                    record["retained_output_sha256"] = previous.get("output_sha256")
                manifest["items"].append(record)
                save_manifest(manifest_path, manifest, output_root)
                if progress:
                    progress.emit(
                        "item",
                        "complete",
                        index=index,
                        total=total,
                        result="failed",
                        source=item.source_path,
                    )
                continue
            atomic_write(output_path, text, [output_root])
            record.update(details)
            if item.kind == "media":
                record.update(_route_fields(resolved_config))
            new_asset_paths = {str(asset.get("path")) for asset in details.get("assets", [])}
            if previous:
                obsolete = {
                    "assets": [
                        asset
                        for asset in previous.get("assets", [])
                        if str(asset.get("path")) not in new_asset_paths
                    ]
                }
                _, obsolete_conflicts = _remove_owned_assets(obsolete, output_root)
                if obsolete_conflicts:
                    record["warnings"].append(
                        f"Old {_asset_label(item.source_path).lower()} assets were modified "
                        "and retained: "
                        + ", ".join(obsolete_conflicts)
                    )
            if config.asset_mode == "copy" and item.absolute_path is not None:
                original_relative = Path("originals") / Path(item.source_path.replace("!/", "/"))
                original_path = output_root / original_relative
                atomic_write(original_path, item.absolute_path.read_bytes(), [output_root])
                record["original_copy"] = original_relative.as_posix()
            elif config.asset_mode == "copy":
                record["warnings"].append(
                    "Remote source was not copied; conversion used the sanitized source URI"
                )
            record.update(
                {
                    "output_path": relative_output,
                    "output_sha256": sha256_file(output_path),
                }
            )
            if content_hash:
                content_canonicals[str(content_hash)] = relative_output
        except PdfPasswordRequired as exc:
            _rollback_asset_writes(asset_writes)
            record.update({"status": "blocked", "errors": [str(exc)]})
        except Exception as exc:
            _rollback_asset_writes(asset_writes)
            blocked = getattr(exc, "code", "") in {"drm_unsupported", "missing_soffice"} or (
                type(exc).__name__ == "OcrCheckpointMismatchError"
            )
            record.update(
                {
                    "status": "blocked" if blocked else "failed",
                    "errors": [_safe_error_message(exc, config)],
                }
            )
            if item.kind == "media" and previous and previous.get("output_path"):
                record["retained_output_path"] = previous.get("output_path")
                record["retained_output_sha256"] = previous.get("output_sha256")
                record["requested_stages"] = requested_stages(resolved_config, item)
                stage = STAGE_ASR
                record["stages"] = {
                    stage: stage_record(
                        STATE_FAILED,
                        source_sha256=item.sha256,
                        reason=_safe_error_message(exc, config),
                    )
                }
        manifest["items"].append(record)
        save_manifest(manifest_path, manifest, output_root)
        if progress:
            progress.emit(
                "item",
                "complete",
                index=index,
                total=total,
                result=record["status"],
                source=item.source_path,
            )

    current_sources = {item.source_path for item in items}
    if progress:
        progress.emit("missing-mark", "start")
    missing_marked = 0
    for source_path, previous in old_by_source.items():
        if managed_kinds is not None and previous.get("kind") not in managed_kinds:
            continue
        if source_path in current_sources:
            continue
        # Default behaviour keeps a vanished source visible as `missing` and
        # leaves its owned output untouched. Removal is a separate, explicit
        # `prune` step so a transient unmount cannot silently delete a corpus.
        missing_record = dict(previous)
        missing_record.update({"status": "missing", "stale": True})
        missing_record.pop("errors", None)
        if str(previous.get("status")) != "missing":
            missing_marked += 1
        manifest["items"].append(missing_record)
        save_manifest(manifest_path, manifest, output_root)
    if progress:
        progress.emit("missing-mark", "complete", marked=missing_marked)

    if progress:
        progress.emit("indexes", "start")
    _write_indexes(output_root, manifest["items"])
    if progress:
        progress.emit("indexes", "complete")
        progress.emit("validation", "start")
    validation = validate_corpus(output_root, source.local_path, persist=True)
    if progress:
        progress.emit("validation", "complete", result=validation["status"])
        progress.emit("import", "complete", result=validation["status"])
    return {
        "message": "Import completed",
        "output_dir": str(output_root),
        "manifest": str(manifest_path),
        "counts": status_counts(load_manifest(manifest_path)),
        "validation": validation,
    }


def _refresh_indexes(config: Config) -> dict[str, Any]:
    manifest_path = config.output_root / "manifest.json"
    if not manifest_path.exists():
        raise ConfigError("Cannot refresh indexes without an existing manifest")
    manifest = load_manifest(manifest_path)
    _write_indexes(config.output_root, manifest.get("items", []))
    # `--only indexes` is an import invocation, so it persists the report.
    validation = validate_corpus(config.output_root, None, persist=True)
    return {
        "message": "Indexes refreshed",
        "output_dir": str(config.output_root),
        "manifest": str(manifest_path),
        "counts": status_counts(manifest),
        "validation": validation,
    }


def _parse_only(value: str) -> set[str]:
    selected = {item.strip() for item in value.split(",") if item.strip()}
    allowed = {"media", "documents", "indexes"}
    invalid = selected - allowed
    if invalid or not selected:
        names = ", ".join(sorted(invalid)) if invalid else "empty selection"
        raise ConfigError(f"Unsupported --only value: {names}")
    return selected


def _parse_branch_spec(value: str) -> tuple[str, ProfileBranch]:
    """Parse `NAME=PROVIDER:MODEL:DEVICE` for `asr-profile save`."""

    name, separator, remainder = value.partition("=")
    name = name.strip().casefold()
    if not separator or not name:
        raise AsrProfileError(f"Invalid --branch {value!r}; expected NAME=PROVIDER:MODEL:DEVICE")
    parts = [part.strip() for part in remainder.split(":")]
    if len(parts) != 3 or not all(parts):
        raise AsrProfileError(
            f"Invalid --branch {value!r}; expected NAME=PROVIDER:MODEL:DEVICE"
        )
    provider, model, device = (part.casefold() for part in parts)
    validate_branch_engine(name, provider, device)
    return name, ProfileBranch(provider=provider, model=model, device=device)


def _missing_entries(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Return records whose source vanished and that still own output."""

    entries: list[dict[str, Any]] = []
    for item in manifest.get("items", []):
        if str(item.get("status")) != "missing":
            continue
        entries.append(item)
    return entries


def _relative_target(output_root: Path, relative: str) -> tuple[Path | None, str | None]:
    """Resolve a stored relative path safely, refusing symlinks and escapes.

    A recorded relative path is only trusted if it stays inside the corpus root
    and no path component is a symlink. This stops a prune or rebind from
    following a crafted link out of the corpus, or writing through one.
    """

    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        return None, f"path escapes corpus root: {relative}"
    candidate = output_root / rel
    current = output_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return None, f"path traverses a symlink: {relative}"
    resolved = candidate.resolve()
    if not resolved.is_relative_to(output_root):
        return None, f"path resolves outside corpus root: {relative}"
    return resolved, None


def _owned_outputs(records: list[dict[str, Any]]) -> dict[str, list[int]]:
    """Map each owned output/asset path to the record indices that reference it.

    A relative path is "shared" when more than one record claims it, so a prune
    must never delete a file another surviving record still points at.
    """

    owners: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        relative = record.get("output_path")
        if relative:
            owners.setdefault(str(relative), []).append(index)
        for asset in record.get("assets", []):
            path = asset.get("path")
            if path:
                owners.setdefault(str(path), []).append(index)
    return owners


def _purge_marker_path(output_root: Path) -> Path:
    return output_root / "manifest.purged.json"


def _load_purged(output_root: Path) -> list[str]:
    path = _purge_marker_path(output_root)
    if not path.is_file():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(value, dict) and isinstance(value.get("sources"), list):
        return [str(item) for item in value["sources"]]
    return []


def _save_purged(output_root: Path, sources: list[str]) -> None:
    atomic_write(
        _purge_marker_path(output_root),
        json.dumps({"sources": sorted(set(sources))}, ensure_ascii=False, indent=2) + "\n",
        [output_root],
    )


def _prune_binding(
    manifest: dict[str, Any],
    requested: Path | None,
) -> tuple[Path | None, str | None]:
    """Resolve the source used to prove a missing entry has not reappeared.

    Prune defaults to the corpus's own bound local source; it never invents an
    inventory from an arbitrary directory. An explicit `--source` must match the
    recorded canonical source, and any inability to verify presence is an error
    rather than an empty inventory that would let a reappeared source be pruned.
    """

    recorded = bound_source_key(manifest)
    bound_path: Path | None = None
    if isinstance(recorded, str) and recorded.startswith("path:"):
        bound_path = Path(recorded[len("path:") :])

    if requested is not None:
        requested_key = f"path:{requested.resolve()}"
        if recorded is not None and requested_key != recorded:
            return None, (
                "The requested --source does not match the corpus binding. "
                f"Bound: {recorded}. Requested: {requested_key}."
            )
        return requested.resolve(), None

    if bound_path is None:
        return None, (
            "The corpus is not bound to a local filesystem source, so presence of "
            "missing entries cannot be verified. Pass --source explicitly; prune "
            "refuses to delete without proof that a source is still gone."
        )
    return bound_path, None


def _prune_command(args: argparse.Namespace) -> int:
    output_root = args.output_dir.expanduser().resolve()
    manifest_path = output_root / "manifest.json"
    if not manifest_path.exists():
        raise ConfigError("Cannot prune without an existing manifest")
    manifest = load_manifest(manifest_path)

    requested = args.source.expanduser().resolve() if args.source else None
    source_root, binding_problem = _prune_binding(manifest, requested)
    if binding_problem is not None:
        raise ConfigError(binding_problem)
    assert source_root is not None

    # Presence must be proven from the bound source. A missing or unreadable
    # source, or an inventory failure, aborts rather than yielding an empty set
    # that would let a still-present source be pruned.
    try:
        resolved = resolve_source(str(source_root))
    except ValueError as exc:
        raise ConfigError(f"Cannot verify the bound source for prune: {exc}") from exc
    try:
        present_sources = {item.source_path for item in inventory(resolved)}
    except Exception as exc:  # noqa: BLE001 - any inventory failure must abort prune
        raise ConfigError(f"Cannot inventory the bound source for prune: {exc}") from exc

    # Archive members are recorded as `archive.zip!/member`. A member is present
    # if it survives a fresh expansion of its parent archive. Expand the archives
    # referenced by the missing entries so a member that reappeared inside a
    # present archive is never pruned.
    missing_records = _missing_entries(manifest)
    archive_parents = {
        str(record.get("source_path", "")).split("!/", 1)[0]
        for record in missing_records
        if "!/" in str(record.get("source_path", ""))
    }
    expanded_members: set[str] = set()
    archive_problem: str | None = None
    if archive_parents:
        cache_dir = Path(os.environ.get("MEDIA_IMPORT_CACHE_DIR") or "~/.cache/media-import")
        cache_dir = cache_dir.expanduser().resolve()
        parent_items = [
            item
            for item in inventory(resolved)
            if item.source_path in archive_parents and item.kind == "archive"
        ]
        present_parents = {item.source_path for item in parent_items}
        for parent in archive_parents:
            if parent not in present_parents:
                continue
            try:
                expanded = _expand_archives(
                    [item for item in parent_items if item.source_path == parent],
                    Config(source=str(source_root), output_dir=output_root, cache_dir=cache_dir),
                )
            except Exception as exc:  # noqa: BLE001 - expansion failure must abort prune
                archive_problem = f"Cannot expand archive {parent} for prune: {exc}"
                break
            expanded_members.update(item.source_path for item in expanded)
        if archive_problem is not None:
            raise ConfigError(archive_problem)

    records = list(manifest.get("items", []))
    owners = _owned_outputs(records)
    # Every surviving/owned output path across all records. An asset that is
    # also some record's output must never be deleted as if it were free.
    all_output_paths = {
        str(record.get("output_path"))
        for record in records
        if record.get("output_path")
    }

    planned: list[dict[str, Any]] = []
    for record in missing_records:
        source_path = str(record.get("source_path", ""))
        relative = str(record.get("output_path") or "")
        problems: list[str] = []
        hash_safe = False
        present = False
        archive_member_present: bool | None = None

        if "!/" in source_path:
            archive_member_present = source_path in expanded_members
            present = present or archive_member_present
        else:
            present = source_path in present_sources

        path: Path | None = None
        if relative:
            path, path_problem = _relative_target(output_root, relative)
            if path_problem is not None:
                problems.append(path_problem)
            elif path is not None:
                # A shared output is never removed: another record still owns it.
                if len(owners.get(relative, [])) > 1:
                    problems.append(f"output {relative} is shared with another record")
                elif not path.exists():
                    problems.append(f"owned output {relative} is missing on disk")
                else:
                    expected = record.get("output_sha256")
                    if not expected:
                        problems.append(f"owned output {relative} has no recorded hash")
                    elif sha256_file(path) == expected:
                        hash_safe = True
                    else:
                        problems.append(f"owned output {relative} was modified")
        else:
            problems.append("record has no owned output")

        asset_checks: list[dict[str, str]] = []
        for asset in record.get("assets", []):
            asset_relative = str(asset.get("path", ""))
            asset_hash = asset.get("sha256")
            if len(owners.get(asset_relative, [])) > 1:
                problems.append(f"asset {asset_relative} is shared with another record")
                continue
            if asset_relative in all_output_paths:
                # An asset path is also some record's output; never delete it.
                problems.append(f"asset {asset_relative} is another record's output")
                continue
            target, asset_problem = _relative_target(output_root, asset_relative)
            if asset_problem is not None:
                problems.append(asset_problem)
                continue
            if target is None:
                continue
            if not target.is_file():
                problems.append(f"owned asset {asset_relative} is missing on disk")
                continue
            if not asset_hash or sha256_file(target) != asset_hash:
                problems.append(f"owned asset {asset_relative} was modified")
                continue
            asset_checks.append({"path": asset_relative})

        # A present source is never removable, even if it was marked missing.
        is_removable = hash_safe and not problems and not present

        planned_entry = {
            "source_path": source_path,
            "output_path": record.get("output_path"),
            "source_present": present,
            "output_hash_safe": hash_safe,
            "assets_verified": asset_checks,
            "problems": problems,
            "removable": is_removable,
        }
        if archive_member_present is not None:
            planned_entry["archive_member_present"] = archive_member_present
        planned.append(planned_entry)

    removable_entries = [entry for entry in planned if entry["removable"]]
    result: dict[str, Any] = {
        "message": "Prune preview" if not args.remove else "Prune completed",
        "output_dir": str(output_root),
        "source": str(source_root),
        "dry_run": not args.remove,
        "candidates": planned,
        "removable_count": len(removable_entries),
    }

    if not args.remove:
        _emit(result, args.json_output)
        return 0

    if not args.confirmed:
        raise ConfigError("prune --remove requires --confirmed after reviewing the preview")

    planned_by_path = {
        str(entry["output_path"]): entry for entry in planned if entry["output_path"]
    }
    if not removable_entries:
        # Nothing is safe to remove, but persist the reason on each record so a
        # silent no-op is impossible to misread.
        kept_only: list[dict[str, Any]] = []
        for record in manifest.get("items", []):
            candidate = planned_by_path.get(str(record.get("output_path") or ""))
            if candidate is not None and candidate["problems"]:
                kept_only.append({**record, "prune_error": "; ".join(candidate["problems"])})
            else:
                kept_only.append(record)
        manifest["items"] = kept_only
        save_manifest(manifest_path, manifest, output_root)
        result["removed_count"] = 0
        result["pruned_sources"] = []
        _emit(result, args.json_output)
        return 0

    removable_by_path = {
        str(entry["output_path"]): entry for entry in removable_entries if entry["output_path"]
    }
    kept: list[dict[str, Any]] = []
    removed_count = 0
    pruned_sources: list[str] = []
    failed_sources: list[str] = []
    for record in records:
        relative = str(record.get("output_path") or "")
        removable_entry = removable_by_path.get(relative)
        if removable_entry is None:
            kept.append(record)
            continue

        failure: str | None = None
        output_removed = False
        path, path_problem = _relative_target(output_root, relative)
        if path_problem is not None or path is None:
            failure = path_problem or "output path is unsafe"
        else:
            expected = record.get("output_sha256")
            # Re-check the hash immediately before deleting, so a change between
            # planning and removal cannot delete a modified file.
            if not path.is_file():
                failure = f"owned output {relative} disappeared before removal"
            elif not expected or sha256_file(path) != expected:
                failure = f"owned output {relative} changed before removal"

        asset_targets: list[Path] = []
        if failure is None:
            for asset in record.get("assets", []):
                asset_relative = str(asset.get("path", ""))
                asset_hash = asset.get("sha256")
                target, asset_problem = _relative_target(output_root, asset_relative)
                if asset_problem is not None or target is None:
                    failure = asset_problem or f"unsafe asset {asset_relative}"
                    break
                if not target.is_file():
                    failure = f"owned asset {asset_relative} disappeared before removal"
                    break
                if not asset_hash or sha256_file(target) != asset_hash:
                    failure = f"owned asset {asset_relative} changed before removal"
                    break
                asset_targets.append(target)

        if failure is not None:
            failed_sources.append(str(record.get("source_path", "")))
            kept.append(
                {
                    **record,
                    "status": "missing",
                    "stale": True,
                    "prune_error": failure,
                }
            )
            continue

        try:
            assert path is not None
            path.unlink()
            output_removed = True
            removed_count += 1
            for target in asset_targets:
                target.unlink()
                removed_count += 1
        except OSError as exc:
            failed_sources.append(str(record.get("source_path", "")))
            kept.append(
                {
                    **record,
                    "status": "missing",
                    "stale": True,
                    "prune_error": f"cannot remove owned output: {exc}",
                }
            )
            continue

        pruned_sources.append(str(record.get("source_path", "")))
        kept.append(
            {
                **record,
                "status": "removed",
                "pruned": True,
                "stale": True,
                "output_removed": output_removed,
            }
        )

    manifest["items"] = kept
    save_manifest(manifest_path, manifest, output_root)
    _write_indexes(output_root, kept)
    # Validate without a source: a removed output must not be re-read as if it
    # still belonged to a present source.
    validate_corpus(output_root, None)
    if pruned_sources:
        _save_purged(output_root, [*_load_purged(output_root), *pruned_sources])
    result["removed_count"] = removed_count
    result["pruned_sources"] = sorted(pruned_sources)
    if failed_sources:
        result["failed_sources"] = sorted(failed_sources)
    _emit(result, args.json_output)
    return 0


def _verify_prior_source(
    record: dict[str, Any],
    source_root: Path,
    cache_dir: Path,
) -> str | None:
    """Return a problem string when a prior source path/hash cannot be proven.

    Every non-pruned record must still resolve against the candidate source with
    its recorded hash, including archive members, which are verified by a fresh
    expansion of their parent archive.
    """

    relative = record.get("source_path")
    expected = record.get("source_sha256")
    if not relative:
        return None
    if expected is None:
        # Aliased/reused records carry no hash of their own; their canonical
        # target is verified separately.
        return None
    relative = str(relative)
    if "!/" in relative:
        return _verify_archive_member(relative, expected, source_root, cache_dir)
    candidate = source_root / relative
    if not candidate.exists():
        return f"missing source file: {relative}"
    if sha256_file(candidate) != expected:
        return f"source changed since import: {relative}"
    return None


def _verify_archive_member(
    relative: str,
    expected: str,
    source_root: Path,
    cache_dir: Path,
) -> str | None:
    parent, member = relative.split("!/", 1)
    archive_path = source_root / parent
    if not archive_path.is_file():
        return f"missing source archive: {parent}"
    try:
        identity = sha256_file(archive_path)
        destination = cache_dir / "archives" / f"rebind-{identity}"
        if not destination.exists():
            extract_archive(archive_path, destination)
    except Exception as exc:  # noqa: BLE001 - an unreadable archive is a problem
        return f"cannot read source archive {parent}: {exc}"
    candidate = destination / member
    if not candidate.is_file():
        return f"missing archive member: {relative}"
    if sha256_file(candidate) != expected:
        return f"archive member changed since import: {relative}"
    return None


def _reference_problems(artifact: Path, output_root: Path) -> list[str]:
    """Return broken or unsafe embedded references inside one Markdown artifact.

    Generated Markdown embeds asset/image links relative to the corpus, and
    frontmatter records only the source basename, never an absolute path. A
    rebind therefore never has to rewrite references; this check proves that and
    surfaces any artifact that does depend on an out-of-corpus path.
    """

    from urllib.parse import unquote

    problems: list[str] = []
    content = artifact.read_text(encoding="utf-8", errors="replace")
    embedded = re.compile(r"!\[\[([^\]|#]+)")
    markdown_image = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
    for link in embedded.findall(content):
        target = (output_root / link).resolve()
        if not target.is_relative_to(output_root.resolve()) or not target.exists():
            problems.append(f"broken embedded reference {link}")
    for link in markdown_image.findall(content):
        decoded = unquote(link.strip("<>"))
        if decoded.startswith(("data:", "http://", "https://")):
            continue
        relative_link = Path(decoded)
        if relative_link.is_absolute() or ".." in relative_link.parts:
            problems.append(f"reference depends on an out-of-corpus path: {decoded}")
            continue
        target = (artifact.parent / relative_link).resolve()
        if not target.is_relative_to(output_root.resolve()) or not target.exists():
            problems.append(f"broken reference {decoded}")
    return problems


def _rebind_command(args: argparse.Namespace) -> int:
    output_root = args.output_dir.expanduser().resolve()
    manifest_path = output_root / "manifest.json"
    if not manifest_path.exists():
        raise ConfigError("Cannot rebind without an existing manifest")
    if not args.source:
        raise ConfigError("rebind requires an explicit --source")
    manifest = load_manifest(manifest_path)
    try:
        source = resolve_source(str(args.source.expanduser().resolve()))
    except ValueError as exc:
        raise ConfigError(f"Cannot resolve rebind --source: {exc}") from exc
    current_source = source_block(source)
    new_key = current_source.get("canonical")
    old_key = bound_source_key(manifest)
    if source.local_path is None:
        raise ConfigError("rebind requires a local filesystem source")
    source_root = (
        source.local_path if source.local_path.is_dir() else source.local_path.parent
    )
    cache_dir = Path(os.environ.get("MEDIA_IMPORT_CACHE_DIR") or "~/.cache/media-import")
    cache_dir = cache_dir.expanduser().resolve()

    problems: list[str] = []
    to_restore: list[str] = []
    checked: list[dict[str, Any]] = []

    # Prove every prior relative path/hash, except records already pruned. If the
    # rebind source also holds a pruned original again, restore the record.
    for record in manifest.get("items", []):
        source_relative = str(record.get("source_path", ""))
        if record.get("pruned") or record.get("status") == "removed":
            # A pruned original is not a validation failure; if the rebind source
            # now holds it again with the recorded hash, restore it to a
            # re-importable `missing` state so the next import picks it up.
            if _verify_prior_source(record, source_root, cache_dir) is None:
                to_restore.append(source_relative)
            continue
        problem = _verify_prior_source(record, source_root, cache_dir)
        if problem is not None:
            problems.append(problem)
            continue
        output_path = record.get("output_path")
        if not output_path:
            continue
        # A removed output is not validated; any surviving output/asset must
        # still resolve and keep its recorded hash.
        target, target_problem = _relative_target(output_root, str(output_path))
        if target_problem is not None:
            problems.append(target_problem)
            continue
        if target is None:
            continue
        if not target.is_file():
            problems.append(f"missing output artifact: {output_path}")
            continue
        expected = record.get("output_sha256")
        if expected and sha256_file(target) != expected:
            problems.append(f"owned output was modified: {output_path}")
            continue
        for asset_path in _modified_owned_assets(record, output_root):
            problems.append(f"owned asset was modified: {asset_path}")
        problems.extend(_reference_problems(target, output_root))
        checked.append({"source_path": source_relative, "output_path": output_path})

    result: dict[str, Any] = {
        "message": "Rebind preview",
        "output_dir": str(output_root),
        "bound_source": old_key,
        "requested_source": new_key,
        "source_path": str(source.local_path),
        "checked_outputs": len(checked),
        "problems": problems,
        "restore_sources": sorted(to_restore),
        # References and provenance are corpus-relative, so a rebind never has to
        # rewrite them; this reports the invariant rather than silently assuming.
        "references_rebased": False,
        "references_verified": True,
        "dry_run": not args.confirmed,
    }
    if problems:
        _emit(result, args.json_output)
        return 2

    if not args.confirmed:
        _emit(result, args.json_output)
        return 0

    # Rewrite the binding and restore any proven reappeared originals to a
    # re-importable state. Paths/hashes are already verified above, so no
    # processing re-runs here; the next import will resume them.
    manifest["source"] = current_source
    restored = set(to_restore)
    for record in manifest.get("items", []):
        if str(record.get("source_path", "")) in restored and (
            record.get("pruned") or record.get("status") == "removed"
        ):
            record.pop("pruned", None)
            record.pop("output_removed", None)
            record["status"] = "missing"
            record["stale"] = True
    save_manifest(manifest_path, manifest, output_root)
    if restored:
        _save_purged(output_root, [s for s in _load_purged(output_root) if s not in restored])
    result["message"] = "Rebind completed"
    result["dry_run"] = False
    result["restored_count"] = len(restored)
    _emit(result, args.json_output)
    return 0


def _install_skill_command(args: argparse.Namespace) -> int:
    result = install_skill(args.dest, force=args.force)
    payload = result.public_dict()
    payload["message"] = (
        f"Installed the media-import skill bundle into {result.destination}"
    )
    _emit(payload, args.json_output)
    return 0


def _asr_profile_command(args: argparse.Namespace) -> int:
    directory = args.profile_dir.resolve() if args.profile_dir else None
    if args.asr_profile_command in {"status", "check"}:
        mode = os.environ.get("MEDIA_IMPORT_ASR_PROFILE", "auto").strip().casefold() or "auto"
        report = status_report(mode, directory)
        if args.asr_profile_command == "check":
            state = report["profile"]["state"]
            report["ok"] = state in {"fresh", "disabled"}
        _emit(report, args.json_output)
        if args.asr_profile_command == "check" and not report["ok"]:
            return 1
        return 0
    if args.asr_profile_command == "save":
        if not args.branch:
            raise AsrProfileError("asr-profile save requires at least one --branch")
        branches: dict[str, ProfileBranch] = {}
        for value in args.branch:
            name, branch = _parse_branch_spec(value)
            branches[name] = branch
        profile = build_profile(branches)
        destination = save_profile(directory, profile, confirmed=args.confirmed)
        _emit(
            {
                "message": "Calibrated ASR profile saved",
                "path": str(destination),
                "branches": {name: value.public_dict() for name, value in branches.items()},
            },
            args.json_output,
        )
        return 0
    if args.asr_profile_command == "clear":
        destination = clear_profile(directory, confirmed=args.confirmed)
        _emit(
            {"message": "Calibrated ASR profile removed", "path": str(destination)},
            args.json_output,
        )
        return 0
    raise ConfigError(f"Unsupported asr-profile command: {args.asr_profile_command}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "asr-profile":
            return _asr_profile_command(args)
        if args.command == "install-skill":
            return _install_skill_command(args)
        if args.command == "prune":
            return _prune_command(args)
        if args.command == "rebind":
            return _rebind_command(args)
        if args.command == "validate":
            result = validate_corpus(
                args.output_dir.resolve(),
                args.source.resolve() if args.source else None,
                strict=args.strict,
            )
            _emit(result, args.json_output)
            return 0 if result["ok"] else 2
        if args.command == "status":
            manifest = load_manifest(args.output_dir.resolve() / "manifest.json")
            result = {
                "output_dir": str(args.output_dir.resolve()),
                "counts": status_counts(manifest),
                "validation": manifest.get("validation", {}),
            }
            _emit(result, args.json_output)
            return 0
        if args.command == "compare-transcripts":
            result = compare_transcripts(args.canonical, args.variant)
            _emit(result, args.json_output)
            return 0

        config = load_config(overrides=_overrides(args), config_path=args.config)
        progress = ProgressReporter(verbose=config.verbose)
        only = _parse_only(args.only) if args.command == "import" else set()
        inspection, items = _inspect(
            config,
            for_import=False,
            progress=progress,
        )
        if args.command == "inspect" or args.dry_run:
            inspection["dry_run"] = args.command == "import"
            if args.command == "import":
                inspection["only"] = sorted(only)
                inspection["media_stages"] = sort_stages(config.media_stages)
                decisions = _load_conflict_decisions(args.conflict_decisions)
                ebook_variants = ebook_variant_groups(items, config.ebook_format_preference)
                ebook_aliases = ebook_variant_aliases(ebook_variants)
                duplicates = exact_duplicate_groups(items, config.ebook_format_preference)
                duplicate_aliases = {
                    alias: cast(str, group["canonical"])
                    for group in duplicates
                    for alias in cast(list[str], group.get("aliases", []))
                }
                duplicate_aliases.update(ebook_aliases)
                associated_vtt = {
                    vtt.source_path: media.source_path
                    for media in items
                    if media.kind == "media"
                    for vtt in [_matching_vtt(media, items)]
                    if vtt is not None and config.transcription_policy != "force"
                }
                candidates = {
                    item.source_path: normalized_output_path(_output_source_path(item, config))
                    for item in items
                }
                _, _, unresolved = build_output_plan(
                    items,
                    candidates,
                    decisions,
                    {**duplicate_aliases, **associated_vtt},
                )
                inspection["unresolved_conflicts"] = unresolved
            _emit(inspection, args.json_output)
            binding = inspection.get("binding", {})
            # A dry-run import must surface the same block a live run would, so
            # the caller sees the mismatch before ever confirming.
            if args.command == "import" and isinstance(binding, dict) and binding.get("mismatch"):
                return 3
            return 3 if any(item["level"] == "error" for item in inspection["diagnostics"]) else 0
        if not args.confirmed:
            raise ConfigError("A real import requires --confirmed after reviewing --dry-run")
        if only == {"indexes"}:
            result = _refresh_indexes(config)
            _emit(result, args.json_output)
            validation = result["validation"]
            if not validation.get("integrity", {}).get("ok", True):
                return 2
            if not validation.get("completeness", {}).get("ok", True):
                return 2
            return 0
        items = _expand_archives(items, config, progress)
        managed_kinds: set[str] = set()
        if "media" in only:
            managed_kinds.add("media")
        if "documents" in only:
            managed_kinds.update({"document", "docling"})
        items = [item for item in items if item.kind in managed_kinds or item.kind == "unsupported"]
        expanded_diagnostics = run_preflight(config, items, for_import=True)
        fatal_diagnostics = [
            diagnostic
            for diagnostic in expanded_diagnostics
            if diagnostic.code != "MISSING_SOFFICE"
        ]
        if has_errors(fatal_diagnostics):
            _emit(
                {"diagnostics": [item.public_dict() for item in fatal_diagnostics]},
                args.json_output,
            )
            return 3
        decisions = _load_conflict_decisions(args.conflict_decisions)
        result = _run_import(
            config,
            items,
            managed_kinds,
            progress,
            decisions,
            expanded_diagnostics,
        )
        _emit(result, args.json_output)
        validation = result["validation"]
        imported_items = load_manifest(Path(result["manifest"])).get("items", [])
        missing_soffice = any(
            item.get("status") == "blocked"
            and any(
                diagnostic.get("code") == "MISSING_SOFFICE"
                for diagnostic in item.get("diagnostics", [])
            )
            for item in imported_items
        )
        if missing_soffice:
            return 3
        integrity_ok = validation.get("integrity", {}).get("ok", True)
        completeness_ok = validation.get("completeness", {}).get("ok", True)
        if not integrity_ok:
            return 2
        # A requested stage or an approved Office fallback that lost an asset is
        # incomplete: the import did not fully build what was asked for, so it
        # returns nonzero even though the retained artifacts are intact.
        if not completeness_ok:
            return 2
        if validation.get("warnings") and args.fail_on_warning:
            return 2
        return 0
    except (ConfigError, SkillBundleError, ValueError) as exc:
        print(f"media-import: {exc}", file=sys.stderr)
        return 3
