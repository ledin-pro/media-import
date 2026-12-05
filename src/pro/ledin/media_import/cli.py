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
from .config import EBOOK_FORMAT_PREFERENCE, Config, ConfigError, load_config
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
from .docling_media import convert_media, release_media_memory
from .ebook_documents import EBOOK_EXTENSIONS, convert_ebook_document, is_ebook_extension
from .environment import Diagnostic, has_errors, run_preflight
from .inventory import SourceItem, inventory, sha256_file
from .language_routing import resolve_media_route
from .manifest import load_manifest, new_manifest, save_manifest, status_counts
from .markdown import render_document_markdown, render_media_markdown, title_from_path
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
        child.add_argument("--vault-root", type=Path)
        child.add_argument("--output-dir", type=Path)
        child.add_argument("--config", type=Path)
        child.add_argument("--cache-dir", type=Path)
        child.add_argument("--huggingface-cache-dir", type=Path)
        child.add_argument("--asset-mode", choices=["reference", "copy"])
        child.add_argument("--frame-mode", choices=["none", "text", "text-and-images", "images"])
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
    validate.add_argument("--json", action="store_true", dest="json_output")

    status = subparsers.add_parser("status")
    status.add_argument("--output-dir", type=Path, required=True)
    status.add_argument("--json", action="store_true", dest="json_output")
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
        "vault_root",
        "output_dir",
        "cache_dir",
        "huggingface_cache_dir",
        "asset_mode",
        "frame_mode",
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
        "conflict_groups": analyze_conflicts(
            items,
            candidate_paths,
            existing_manifest=manifest,
            output_root=config.output_root,
            ignored_sources=associated_vtt | set(ebook_aliases),
        ),
        "pdf_preflight": pdf_preflight,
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
    title = title_from_path(item.source_path)
    visual_results: dict[str, dict[str, Any]] = {}
    events: list[DocumentEvent] = []
    errors: list[str] = []
    cache_path: str | None = None
    office_details: dict[str, Any] = {}

    if item.kind == "media":
        vtt = _matching_vtt(item, items)
        use_vtt = vtt is not None and config.transcription_policy != "force"
        if use_vtt and vtt and vtt.absolute_path:
            events = _vtt_events(vtt.absolute_path)
            status = "complete"
            provider = "existing"
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result="reused",
                    source=item.source_path,
                    provider=provider,
                )
        elif config.transcription_provider in {"existing", "off"}:
            events = []
            status = "partial"
            provider = config.transcription_provider
            errors.append("No reusable transcript is available and ASR is disabled")
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result="partial",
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
                    provider=config.transcription_provider,
                )
            try:
                result = convert_media(_source_value(item), config, item.extension)
            except Exception:
                if progress:
                    progress.emit(
                        "transcription",
                        "failed",
                        source=item.source_path,
                        elapsed=f"{time.monotonic() - started:.1f}s",
                    )
                raise
            status, errors = _conversion_status(result)
            document = result.document
            events = list(iter_events(document))
            cache_path = _cache_docling(
                document,
                item,
                config,
                exclude_images=item.extension in VIDEO_EXTENSIONS,
            )
            provider = config.transcription_provider
            if progress:
                progress.emit(
                    "transcription",
                    "complete",
                    result=status,
                    source=item.source_path,
                    provider=provider,
                    elapsed=f"{time.monotonic() - started:.1f}s",
                )
            if item.extension in VIDEO_EXTENSIONS:
                for event in events:
                    if event.kind != "picture":
                        continue
                    visual: dict[str, Any] = {}
                    if config.frame_mode in {"text-and-images", "images"}:
                        identity = (
                            item.sha256 or hashlib.sha256(item.source_path.encode()).hexdigest()
                        )
                        event_hash = hashlib.sha256(event.event_id.encode()).hexdigest()[:12]
                        image_relative = (
                            Path("assets")
                            / f"{Path(item.source_path).stem}-{identity[:8]}"
                            / f"{event_hash}.png"
                        )
                        save_picture(
                            document,
                            event.item,
                            output_root / image_relative,
                            output_root,
                        )
                        visual["image_path"] = image_relative.as_posix()
                    if config.frame_mode in {"text", "text-and-images"}:
                        ocr_started = time.monotonic()
                        if progress:
                            progress.emit(
                                "ocr",
                                "start",
                                detail=True,
                                source=item.source_path,
                                frame=event.event_id,
                                engine=config.ocr_engine or "default",
                            )
                        visual.update(recognize_picture(document, event.item, config))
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
        metadata = _metadata(item, config, status, "media_transcript")
        metadata["transcription_provider"] = provider
        text = render_media_markdown(
            title=title,
            metadata=metadata,
            events=events,
            visual_text=visual_results,
        )
        details = {
            "status": status,
            "errors": errors,
            "transcription_provider": provider,
            "transcription_model": config.transcription_model,
            "events": [event.manifest_dict() for event in events],
            "frame_count": sum(event.kind == "picture" for event in events),
            "frames_with_text": sum(bool(value.get("text")) for value in visual_results.values()),
            "ocr": visual_results,
            "cache_path": cache_path,
        }
        return text, details

    if item.kind == "document":
        started = time.monotonic()
        if progress:
            progress.emit(
                "document",
                "start",
                source=item.source_path,
                engine=config.ocr_engine or "docling",
            )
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
                result = convert_document(_source_value(item), config, progress=progress)
                status, errors = _conversion_status(result)
                document = result.document
                cache_path = _cache_docling(document, item, config)
                if (
                    item.extension in REFERENCED_OFFICE_EXTENSIONS
                    and output_path is not None
                    and hasattr(document, "save_as_markdown")
                ):
                    body, office_details = export_office_referenced_markdown(
                        document, output_path, output_root
                    )
                else:
                    body = export_markdown(document)
                    office_details = {}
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
        details = {
            "status": status,
            "errors": errors,
            "warnings": list(ebook_details.get("ebook_warnings", [])),
            "cache_path": cache_path,
            "content_sha256": normalized_text_hash(body),
            "conversion_route": route,
        }
        details.update(ebook_details)
        details.update(office_details)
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

    output_root.mkdir(parents=True, exist_ok=True)
    config.cache_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_root / "manifest.json"
    source = resolve_source(config.source)
    manifest = new_manifest(
        config.public_dict(),
        {
            "path": str(source.local_path) if source.local_path else None,
            "uri": source.source_uri,
            "kind": source.kind,
        },
    )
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
                same_profile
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
                text, details = _process_item(
                    item,
                    items,
                    resolved_config,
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
        progress.emit("stale-cleanup", "start")
    stale_removed = 0
    stale_conflicts = 0
    for source_path, previous in old_by_source.items():
        if managed_kinds is not None and previous.get("kind") not in managed_kinds:
            continue
        if source_path in current_sources or not previous.get("output_path"):
            continue
        stale_path = (output_root / str(previous["output_path"])).resolve()
        expected_hash = previous.get("output_sha256")
        stale_record = dict(previous)
        asset_label = _asset_label(str(previous.get("source_path", ""))).lower()
        markdown_removed = False
        if (
            stale_path.exists()
            and expected_hash
            and sha256_file(stale_path) == expected_hash
            and 'importer: "media-import"'
            in stale_path.read_text(encoding="utf-8", errors="replace")
        ):
            stale_path.unlink()
            markdown_removed = True
        elif stale_path.exists():
            stale_record.update(
                {
                    "status": "conflict",
                    "stale": True,
                    "errors": ["Stale owned output was modified; refusing to remove"],
                }
            )
            stale_conflicts += 1
            manifest["items"].append(stale_record)
            save_manifest(manifest_path, manifest, output_root)
            continue
        asset_removed, asset_conflicts = _remove_owned_assets(previous, output_root)
        if asset_conflicts:
            stale_record.update(
                {
                    "status": "conflict",
                    "stale": True,
                    "errors": [
                        f"Stale {asset_label} assets could not be removed: "
                        + ", ".join(asset_conflicts)
                    ],
                }
            )
            stale_conflicts += 1
        else:
            stale_record.update({"status": "removed", "stale": True})
        stale_removed += int(markdown_removed) + asset_removed
        manifest["items"].append(stale_record)
        save_manifest(manifest_path, manifest, output_root)
    if progress:
        progress.emit(
            "stale-cleanup",
            "complete",
            removed=stale_removed,
            conflicts=stale_conflicts,
        )

    if progress:
        progress.emit("indexes", "start")
    _write_indexes(output_root, manifest["items"])
    if progress:
        progress.emit("indexes", "complete")
        progress.emit("validation", "start")
    validation = validate_corpus(output_root, source.local_path)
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
    validation = validate_corpus(config.output_root, None)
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
        if args.command == "validate":
            result = validate_corpus(
                args.output_dir.resolve(), args.source.resolve() if args.source else None
            )
            _emit(result, args.json_output)
            return 2 if result["status"] == "failed" else 1 if result["status"] == "warning" else 0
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
            return 3 if any(item["level"] == "error" for item in inspection["diagnostics"]) else 0
        if not args.confirmed:
            raise ConfigError("A real import requires --confirmed after reviewing --dry-run")
        if only == {"indexes"}:
            result = _refresh_indexes(config)
            _emit(result, args.json_output)
            return 0 if result["validation"]["status"] == "clean" else 1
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
        validation_status = result["validation"]["status"]
        imported_items = load_manifest(Path(result["manifest"])).get("items", [])
        if any(
            item.get("status") == "blocked"
            and any(
                diagnostic.get("code") == "MISSING_SOFFICE"
                for diagnostic in item.get("diagnostics", [])
            )
            for item in imported_items
        ):
            return 3
        code = 2 if validation_status == "failed" else 1 if validation_status == "warning" else 0
        if args.fail_on_warning and code == 1:
            return 2
        return code
    except (ConfigError, SkillBundleError, ValueError) as exc:
        print(f"media-import: {exc}", file=sys.stderr)
        return 3
