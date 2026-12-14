from __future__ import annotations

import hashlib
import importlib.util
import json
import mimetypes
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import DEFAULT_DOCUMENT_OCR_ENGINE, Config
from .office_security import (
    LEGACY_OFFICE_EXTENSIONS,
    REFERENCED_OFFICE_EXTENSIONS,
    inspect_office_package,
    require_soffice,
    stage_sanitized_office,
)
from .paths import is_within
from .pdf_preflight import PdfPasswordRequired, decrypted_pdf, inspect_pdf_encryption
from .progress import ProgressReporter
from .subprocesses import run_quiet


class DoclingDocumentError(RuntimeError):
    """Raised when a document conversion fails."""


@dataclass
class FallbackDocument:
    markdown: str
    route: str

    def export_to_markdown(self) -> str:
        return self.markdown

    def export_to_dict(self) -> dict[str, str]:
        return {
            "schema_name": "MediaImportFallback",
            "route": self.route,
            "markdown": self.markdown,
        }


@dataclass
class FallbackResult:
    document: FallbackDocument
    route: str
    status: str = "success"
    errors: tuple[str, ...] = ()
    # Provenance recorded in the manifest, e.g. which OCR engine and per-page
    # routes produced the document. Never contains prompts or API keys.
    provenance: dict[str, Any] = field(default_factory=dict)
    # Manifest fields for a fallback document (managed assets, warnings).
    details: dict[str, Any] = field(default_factory=dict)


OCR_DOCUMENT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".heic"}

# Documents that the bundled OCR CLI converts. Preflight uses the same set to
# decide whether the CLI and its pagewise PDF contract are required.
OCR_DOCUMENT_SUFFIXES = OCR_DOCUMENT_EXTENSIONS


def _markitdown(source: Path) -> FallbackResult:
    from markitdown import MarkItDown

    markdown = str(MarkItDown().convert(source).markdown).strip()
    if not markdown:
        raise DoclingDocumentError("MarkItDown returned empty output")
    return FallbackResult(FallbackDocument(markdown, "markitdown"), "markitdown")


OFFICE_IMAGE_PART_PREFIXES = {
    ".docx": "word/media/",
    ".xlsx": "xl/media/",
    ".pptx": "ppt/media/",
}
# Package metadata images (for example `docProps/thumbnail.jpeg`) are not
# document content and are never expected in the Markdown export.
OFFICE_NON_CONTENT_PREFIXES = ("docProps/",)
_MARKDOWN_IMAGE_TARGET = re.compile(r"!\[[^\]]*\]\(\s*(?:<([^>]*)>|([^)\s]+))\s*\)")
_UNSAFE_ASSET_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _image_media_parts(source: Path) -> dict[str, str]:
    """Return ``sha256 -> member name`` for image parts embedded in an Office package."""
    prefix = OFFICE_IMAGE_PART_PREFIXES.get(source.suffix.casefold())
    if prefix is None:
        return {}
    parts: dict[str, str] = {}
    try:
        with zipfile.ZipFile(source) as archive:
            for member in archive.infolist():
                name = member.filename
                if not name.startswith(prefix) or name.endswith("/"):
                    continue
                if any(name.startswith(skip) for skip in OFFICE_NON_CONTENT_PREFIXES):
                    continue
                media_type = mimetypes.guess_type(name)[0] or ""
                if not media_type.startswith("image/"):
                    continue
                payload = archive.read(member)
                parts.setdefault(hashlib.sha256(payload).hexdigest(), name)
    except (zipfile.BadZipFile, OSError):
        # The package was already inspected before conversion; an unreadable
        # archive here only means embedded media cannot be audited.
        return {}
    return parts


def _safe_asset_name(index: int, name: str) -> str:
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    cleaned = _UNSAFE_ASSET_NAME.sub("-", stem).strip("-.") or "image"
    cleaned_suffix = "." + _UNSAFE_ASSET_NAME.sub("", suffix.lstrip(".")) if suffix else ""
    return f"{index:03d}-{cleaned}{cleaned_suffix or '.bin'}"


def _link_forms(asset: Path) -> list[str]:
    """Return the path spellings pandoc may emit for one extracted asset."""
    absolute = str(asset)
    return [f"<{absolute}>", absolute, asset.as_posix()]


def _stage_pandoc_assets(
    media_root: Path,
    output_path: Path | None,
    output_root: Path | None,
) -> tuple[dict[str, str], list[dict[str, Any]], list[str]]:
    """Plan managed asset paths for pandoc's extracted media.

    Each extracted file maps to ``<stem>_artifacts/pandoc/<NNN>-<name>`` with a
    filename restricted to portable characters, so Markdown image syntax never
    has to carry spaces or parentheses. Nothing is written here: the CLI writes
    the returned payloads through the same conflict-checked path as Docling.
    """
    extracted = (
        [path for path in sorted(media_root.rglob("*")) if path.is_file()]
        if media_root.is_dir()
        else []
    )
    if output_path is None or output_root is None:
        replacements: dict[str, str] = {
            form: "_[image not staged: " + asset.name + "]_"
            for asset in extracted
            for form in _link_forms(asset)
        }
        return replacements, [], [asset.name for asset in extracted]

    asset_dir_name = f"{output_path.stem}_artifacts"
    asset_dir = output_path.parent / asset_dir_name / "pandoc"
    staged: dict[str, str] = {}
    payloads: list[dict[str, Any]] = []
    for index, asset in enumerate(extracted, start=1):
        final_path = asset_dir / _safe_asset_name(index, asset.name)
        if not is_within(final_path, output_root):
            raise ValueError(f"Pandoc asset escapes output root: {asset.name}")
        data = asset.read_bytes()
        payloads.append(
            {
                "path": final_path.relative_to(output_root).as_posix(),
                "data": data,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "media_type": mimetypes.guess_type(asset.name)[0],
            }
        )
        relative = final_path.relative_to(output_path.parent).as_posix()
        for form in _link_forms(asset):
            staged[form] = relative
    return staged, payloads, []


def _resolve_image_targets(
    markdown: str, replacements: dict[str, str]
) -> tuple[str, list[str], list[str]]:
    """Rewrite every Markdown image construct to a safe, non-dangling form.

    Pandoc's extracted paths are replaced by the planned managed asset paths.
    External targets become an explicit "not fetched" marker; any other target
    that does not resolve to a staged asset becomes an "not available" marker.
    Nothing is fetched, and the resulting Markdown never carries a broken link.
    """
    external: list[str] = []
    dangling: list[str] = []

    def replace(match: re.Match[str]) -> str:
        target = (match.group(1) or match.group(2) or "").strip()
        if not target:
            return match.group(0)
        replacement = replacements.get(target)
        if replacement is None and target.startswith("<") and target.endswith(">"):
            replacement = replacements.get(target[1:-1])
        if replacement is None:
            bare = target[1:-1] if target.startswith("<") and target.endswith(">") else target
            replacement = replacements.get(bare)
        if replacement is not None:
            # A staged asset path is a real link; a marker is not.
            if replacement.startswith("_"):
                return replacement
            return f"![]({replacement})"
        bare = target[1:-1] if target.startswith("<") and target.endswith(">") else target
        scheme = bare.split(":", 1)[0].casefold() if ":" in bare else ""
        if scheme in {"http", "https", "ftp"} or bare.startswith("//"):
            external.append(bare)
            return f"_[external image not fetched: {bare}]_"
        dangling.append(bare)
        return f"_[image not available: {bare}]_"

    return _MARKDOWN_IMAGE_TARGET.sub(replace, markdown), external, dangling


def _pandoc(
    source: Path,
    output_path: Path | None = None,
    output_root: Path | None = None,
    *,
    external_images: tuple[str, ...] | list[str] = (),
) -> FallbackResult:
    executable = shutil.which("pandoc")
    if executable is None:
        raise DoclingDocumentError("Pandoc fallback is not installed")
    embedded = _image_media_parts(source)
    with tempfile.TemporaryDirectory(prefix="media-import-pandoc-") as temporary:
        temporary_root = Path(temporary).resolve()
        staged_source = temporary_root / "source" / source.name
        staged_source.parent.mkdir(parents=True)
        external_targets = stage_sanitized_office(source, staged_source)
        media_root = temporary_root / "media"
        completed = run_quiet(
            [
                executable,
                str(staged_source),
                "--to",
                "gfm-raw_html",
                "--wrap=none",
                "--sandbox",
                "--extract-media",
                str(media_root),
            ],
            timeout=600,
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            message = completed.stderr.strip() or "Pandoc returned empty output"
            raise DoclingDocumentError(f"Pandoc fallback failed: {message}")
        replacements, payloads, unstaged = _stage_pandoc_assets(
            media_root, output_path, output_root
        )
        markdown, external, dangling = _resolve_image_targets(
            completed.stdout.strip(), replacements
        )

    extracted_hashes = {payload["sha256"] for payload in payloads}
    lost = sorted(name for digest, name in embedded.items() if digest not in extracted_hashes)
    not_fetched = sorted({*external, *external_targets, *external_images})
    warnings: list[str] = []
    if lost:
        warnings.append(
            "Pandoc did not export embedded Office image(s); the import is incomplete: "
            + ", ".join(lost)
        )
    if not_fetched:
        warnings.append("External Office images were not fetched: " + ", ".join(not_fetched))
    if dangling:
        warnings.append("Image link(s) did not resolve to a managed asset: " + ", ".join(dangling))
    if unstaged:
        warnings.append("Image(s) were not staged as managed assets: " + ", ".join(unstaged))

    details: dict[str, Any] = {
        "fallback_warnings": warnings,
        "fallback_external_images": not_fetched,
        "fallback_missing_assets": lost,
    }
    if payloads and output_path is not None and output_root is not None:
        details["asset_dir"] = (
            (output_path.parent / f"{output_path.stem}_artifacts" / "pandoc")
            .relative_to(output_root)
            .as_posix()
        )
        details["assets"] = [
            {key: value for key, value in payload.items() if key != "data"} for payload in payloads
        ]
        details["_asset_payloads"] = payloads
        details["office_image_mode"] = "pandoc-extracted"
    status = "partial" if warnings else "success"
    return FallbackResult(
        FallbackDocument(markdown, "pandoc"),
        "pandoc",
        status=status,
        details=details,
    )


def _fallback(
    source: Path,
    config: Config,
    cause: Exception,
    output_path: Path | None = None,
    output_root: Path | None = None,
    *,
    external_images: tuple[str, ...] | list[str] = (),
) -> FallbackResult:
    choices = (
        ("markitdown", "pandoc") if config.office_fallback == "auto" else (config.office_fallback,)
    )
    errors = [str(cause)]
    for choice in choices:
        if choice == "none":
            break
        try:
            if choice == "markitdown":
                if importlib.util.find_spec("markitdown") is None:
                    raise DoclingDocumentError("MarkItDown fallback is not installed")
                # `source` is the sanitized copy when external images were
                # stripped, so MarkItDown never resolves an external target.
                return _markitdown(source)
            if choice == "pandoc":
                return _pandoc(
                    source,
                    output_path,
                    output_root,
                    external_images=external_images,
                )
        except DoclingDocumentError as exc:
            errors.append(str(exc))
    raise DoclingDocumentError("; ".join(errors)) from cause


def _ocr_environment(config: Config) -> dict[str, str]:
    """Return a scrubbed environment with explicit OCR endpoint settings.

    Inherited `OCR_*` variables are removed so a previously exported engine or
    endpoint cannot change the route behind this configuration. Only values
    from the effective configuration are forwarded, and the vision key is added
    only when the effective plan actually uses the vision engine.
    """

    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("OCR_")
        and key.upper() not in {"OPENAI_API_KEY", "OPENAI_BASE_URL"}
    }
    if config.vision_api_url:
        environment["OCR_VISION_API_URL"] = config.vision_api_url
    if config.vision_model:
        environment["OCR_VISION_MODEL"] = config.vision_model
    if config.vision_api_key and "vision" in {
        config.ocr_document_engine,
        config.ocr_frame_engine,
        *config.ocr_document_chain,
        *config.ocr_frame_chain,
    }:
        environment["OCR_VISION_API_KEY"] = config.vision_api_key
    return environment


def _parse_probe_record(stdout: str) -> dict[str, Any] | None:
    """Return the first NDJSON probe record, or None when none is usable."""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return None
        return record if isinstance(record, dict) else None
    return None


def _supports_pagewise_routing(record: dict[str, Any]) -> bool:
    """Return whether a probe record carries the per-page routing contract."""

    routes = record.get("page_routes")
    routing = record.get("routing")
    if not isinstance(routes, list) or not routes:
        return False
    if not isinstance(routing, dict):
        return False
    if not isinstance(routing.get("counts"), dict):
        return False
    for route in routes:
        if not isinstance(route, dict):
            return False
        if not {"page", "chars", "route"} <= set(route):
            return False
        if route.get("route") not in {"native", "ocr"}:
            return False
    return True


def probe_document_routing(source: Path, config: Config) -> dict[str, Any]:
    """Run the installed OCR CLI probe for one document, locally only.

    Returns the routing summary and per-page routes already computed by the OCR
    package. Media import never re-derives page routing; when the installed
    package lacks the contract the result reports `supported: false` so callers
    can fail clearly instead of simulating it.
    """

    executable = shutil.which("ocr")
    if executable is None:
        return {"supported": False, "error": "OCR CLI is not installed"}
    completed = run_quiet(
        [executable, str(source), "--probe"],
        timeout=min(config.ocr_timeout_seconds, 300),
        env=_ocr_environment(config),
    )
    record = _parse_probe_record(completed.stdout or "")
    if completed.returncode != 0 or record is None:
        detail = (completed.stderr or completed.stdout or "probe failed").strip()
        return {"supported": False, "error": detail.splitlines()[0] if detail else ""}
    if not _supports_pagewise_routing(record):
        return {
            "supported": False,
            "error": (
                "installed pro-ledin-ocr does not expose per-page routing "
                "(page_routes/routing); upgrade is required for PDF imports"
            ),
        }
    result: dict[str, Any] = {
        "supported": True,
        "status": record.get("status"),
        "needs_ocr": record.get("needs_ocr"),
        "reason": record.get("reason"),
        "routing": record.get("routing"),
        "page_routes": record.get("page_routes"),
    }
    return result


def _write_probe_pdf(path: Path) -> bool:
    """Write a one-page text PDF for pagewise capability probing.

    Prefers PyMuPDF, falling back to a minimal hand-built PDF so the probe does
    not require an optional dependency. Returns False when neither is possible.
    """

    try:
        import fitz

        document = fitz.open()
        page = document.new_page()
        page.insert_text((72, 72), "Pagewise OCR probe text for integration verification.")
        document.save(str(path))
        document.close()
        return True
    except Exception:
        pass
    content = (
        b"BT /F1 12 Tf 72 720 Td "
        b"(Pagewise OCR probe text for integration verification.) Tj ET"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    try:
        payload = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for index, obj in enumerate(objects, start=1):
            offsets.append(len(payload))
            payload += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
        xref = len(payload)
        payload += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        for offset in offsets[1:]:
            payload += b"%010d 00000 n \n" % offset
        payload += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
            len(objects) + 1,
            xref,
        )
        path.write_bytes(bytes(payload))
        return True
    except OSError:
        return False


def ocr_pagewise_support(config: Config | None = None) -> dict[str, Any]:
    """Probe a generated PDF and report whether the OCR CLI is pagewise-capable.

    Used by preflight and `inspect`; it performs one local `ocr --probe` run and
    never contacts a remote endpoint. A package without `page_routes`/`routing`
    is reported as unsupported so the PDF route fails clearly instead of
    simulating per-page routing here.
    """

    executable = shutil.which("ocr")
    if executable is None:
        return {"supported": False, "error": "OCR CLI is not installed"}
    timeout = 120 if config is None else min(config.ocr_timeout_seconds, 120)
    with tempfile.TemporaryDirectory(prefix="media-import-ocr-probe-") as directory:
        probe_path = Path(directory) / "probe.pdf"
        if not _write_probe_pdf(probe_path):
            return {"supported": True, "reason": "probe fixture unavailable; assumed"}
        if config is None:
            completed = run_quiet([executable, str(probe_path), "--probe"], timeout=timeout)
            record = _parse_probe_record(completed.stdout or "")
            if completed.returncode != 0 or record is None:
                detail = (completed.stderr or completed.stdout or "probe failed").strip()
                return {"supported": False, "error": detail.splitlines()[0] if detail else ""}
            supported = _supports_pagewise_routing(record)
            return {
                "supported": supported,
                "error": ""
                if supported
                else (
                    "installed pro-ledin-ocr does not expose per-page routing (page_routes/routing)"
                ),
            }
        result = probe_document_routing(probe_path, config)
    return {
        "supported": bool(result.get("supported")),
        "error": result.get("error", ""),
    }


def _provenance_from_json(json_path: Path, engine: str, *, pagewise: bool) -> dict[str, Any]:
    """Summarize OCR JSON provenance without copying recognized text.

    Structural facts only: output schema version, engine, routing summary, page
    count, and per page `n`, source, confidence, flag, issues, and the strict
    escalation decision. Keeps the manifest small and free of document content.
    """

    empty = {
        "engine": engine,
        "pagewise": pagewise,
        "schema_version": None,
        "routing": None,
        "pages": [],
    }
    if not json_path.is_file():
        return empty
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    pages = payload.get("pages")
    if not isinstance(pages, list):
        return empty
    report = payload.get("report") if isinstance(payload.get("report"), dict) else {}
    summary = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        entry: dict[str, Any] = {
            "n": page.get("n"),
            "source": page.get("source"),
            "mean_conf": page.get("mean_conf"),
            "flag": page.get("flag"),
            "issues": list(page.get("issues") or []),
        }
        decision = page.get("decision")
        if isinstance(decision, dict):
            entry["decision"] = {
                "baseline": decision.get("baseline"),
                "selected": decision.get("selected"),
                "attempts": [
                    {"engine": attempt.get("engine"), "status": attempt.get("status")}
                    for attempt in decision.get("attempts") or []
                    if isinstance(attempt, dict)
                ],
            }
        summary.append(entry)
    return {
        "engine": payload.get("engine", engine),
        "pagewise": pagewise,
        "schema_version": payload.get("schema_version"),
        "routing": report.get("routing") if isinstance(report, dict) else None,
        "pages": summary,
    }


def _ocr_script(
    source: Path, config: Config, progress: ProgressReporter | None = None
) -> FallbackResult:
    executable = shutil.which("ocr")
    if executable is None:
        raise DoclingDocumentError("OCR CLI is not installed")

    engine = config.ocr_document_engine or DEFAULT_DOCUMENT_OCR_ENGINE
    pagewise = source.suffix.casefold() == ".pdf"
    if pagewise:
        pdf_status = inspect_pdf_encryption(source)["status"]
        if pdf_status == "password-required":
            raise PdfPasswordRequired("PDF is password-protected; provide an unlocked copy")

    command = [
        executable,
        str(source),
        "--engine",
        engine,
        "--format",
        "md,txt,json",
    ]
    chain = config.ocr_document_chain
    if chain:
        command.extend(["--auto-escalate", ",".join(chain)])
    if config.ocr_language != "auto":
        command.extend(["--lang", config.ocr_language])

    environment = _ocr_environment(config)

    with tempfile.TemporaryDirectory(prefix="media-import-ocr-") as output_dir:
        command.extend(["--out", output_dir])
        started = time.monotonic()
        if progress:
            progress.emit(
                "ocr",
                "start",
                source=str(source),
                engine=engine,
            )
        routing: dict[str, Any] | None = None
        pdf_notes: list[str] = []
        with decrypted_pdf(source, warn=pdf_notes.append) as ocr_source:
            command[1] = str(ocr_source)
            if pagewise:
                # The page split must come from the OCR package's own probe;
                # media import never re-implements per-page routing. A package
                # without the contract fails here instead of being emulated.
                probe = probe_document_routing(ocr_source, config)
                if not probe.get("supported"):
                    if progress:
                        progress.emit(
                            "ocr",
                            "failed",
                            source=str(source),
                            engine=engine,
                            elapsed=f"{time.monotonic() - started:.1f}s",
                        )
                    raise DoclingDocumentError(
                        "OCR CLI cannot provide per-page routing for PDF imports: "
                        f"{probe.get('error') or 'unsupported probe output'}. "
                        "Upgrade pro-ledin-ocr to a release that exposes "
                        "page_routes/routing, or import page images instead."
                    )
                routing = {
                    "status": probe.get("status"),
                    "needs_ocr": probe.get("needs_ocr"),
                    "summary": probe.get("routing"),
                    "page_routes": probe.get("page_routes"),
                }
            completed = run_quiet(command, timeout=config.ocr_timeout_seconds, env=environment)
        markdown_path = Path(output_dir) / f"{source.stem}.md"
        if completed.returncode != 0 or not markdown_path.exists():
            detail = (completed.stderr or completed.stdout or "OCR returned no output").strip()
            if progress:
                progress.emit(
                    "ocr",
                    "failed",
                    source=str(source),
                    engine=engine,
                    elapsed=f"{time.monotonic() - started:.1f}s",
                )
            raise DoclingDocumentError(f"OCR CLI failed: {detail}")
        markdown = markdown_path.read_text(encoding="utf-8", errors="replace").strip()
        if not markdown:
            if progress:
                progress.emit(
                    "ocr",
                    "failed",
                    source=str(source),
                    engine=engine,
                    elapsed=f"{time.monotonic() - started:.1f}s",
                )
            raise DoclingDocumentError("OCR CLI returned empty output")
        provenance = _provenance_from_json(
            Path(output_dir) / f"{source.stem}.json", engine, pagewise=pagewise
        )
        if routing is not None:
            provenance["probe"] = routing
        if pdf_notes:
            provenance["pdf_normalization"] = pdf_notes
        if progress:
            progress.emit(
                "ocr",
                "complete",
                source=str(source),
                engine=engine,
                elapsed=f"{time.monotonic() - started:.1f}s",
            )
        return FallbackResult(
            FallbackDocument(markdown, "ocr"),
            "ocr",
            provenance=provenance,
        )


def convert_document(
    source: Path | str,
    config: Config,
    progress: ProgressReporter | None = None,
    *,
    output_path: Path | None = None,
    output_root: Path | None = None,
) -> Any:
    extension = Path(str(source).split("?", 1)[0]).suffix.casefold()
    if extension in LEGACY_OFFICE_EXTENSIONS:
        require_soffice()
    if isinstance(source, Path) and extension in OCR_DOCUMENT_EXTENSIONS:
        return _ocr_script(source, config, progress)
    external_images: tuple[str, ...] = ()
    conversion_source: Path | str = source
    staging: tempfile.TemporaryDirectory[str] | None = None
    if isinstance(source, Path) and extension in REFERENCED_OFFICE_EXTENSIONS:
        inspection = inspect_office_package(source)
        external_images = inspection.external_images
        if external_images:
            # The original must never reach a converter: both Docling and Pandoc
            # resolve image targets, so an external one could be fetched. The
            # sanitized copy preserves embedded images and drops only the
            # external image relationships, which are reported below.
            staging = tempfile.TemporaryDirectory(prefix="media-import-office-safe-")
            conversion_source = Path(staging.name) / source.name
            stage_sanitized_office(source, Path(conversion_source))
    try:
        result = _convert_with_docling(
            conversion_source,
            source,
            config,
            extension,
            output_path,
            output_root,
            external_images,
        )
    finally:
        if staging is not None:
            staging.cleanup()
    return result


def _convert_with_docling(
    conversion_source: Path | str,
    original_source: Path | str,
    config: Config,
    extension: str,
    output_path: Path | None,
    output_root: Path | None,
    external_images: tuple[str, ...],
) -> Any:
    from docling.document_converter import DocumentConverter

    # When external images were stripped, the staged copy is the only safe input;
    # hand it to the fallback too so the original never reaches any converter.
    fallback_source = conversion_source if isinstance(conversion_source, Path) else None
    fallback = (
        (
            lambda cause: _fallback(
                fallback_source,
                config,
                cause,
                output_path,
                output_root,
                external_images=external_images,
            )
        )
        if fallback_source is not None and extension in REFERENCED_OFFICE_EXTENSIONS
        else None
    )
    try:
        converter = DocumentConverter()
        result = converter.convert(conversion_source)
    except Exception as exc:
        if fallback is not None:
            return fallback(exc)
        raise DoclingDocumentError(f"Docling document conversion failed: {exc}") from exc
    if result.document is None:
        error = DoclingDocumentError("Docling returned no document")
        if fallback is not None:
            return fallback(error)
        raise error
    if not str(result.document.export_to_markdown()).strip() and fallback is not None:
        return fallback(DoclingDocumentError("Docling returned empty output"))
    if external_images:
        # Docling cannot carry extra manifest fields, so wrap its result with a
        # report that records the external images it safely skipped.
        return _ReportedResult(
            result,
            {
                "office_external_images": list(external_images),
                "fallback_warnings": [
                    "External Office images were not fetched: " + ", ".join(external_images)
                ],
            },
        )
    return result


class _ReportedResult:
    """Wrap a converter result with extra manifest details and warnings."""

    def __init__(self, result: Any, details: dict[str, Any]) -> None:
        self._result = result
        self.details = details
        self.document = result.document
        self.route = str(getattr(result, "route", "docling"))
        self.status = getattr(result, "status", "success")
        self.errors: list[str] = []
        self.provenance = getattr(result, "provenance", None)

    def export_to_markdown(self) -> str:
        return str(self.document.export_to_markdown())


def export_markdown(document: Any) -> str:
    return str(document.export_to_markdown()).strip()


def export_office_referenced_markdown(
    document: Any, output_path: Path, output_root: Path
) -> tuple[str, dict[str, Any]]:
    """Export a Docling Office document and stage its referenced images as assets."""
    from docling_core.types.doc import ImageRefMode

    asset_dir_name = f"{output_path.stem}_artifacts"
    payloads: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="media-import-office-") as temporary:
        temporary_root = Path(temporary).resolve()
        temporary_markdown = temporary_root / output_path.name
        temporary_assets = temporary_root / asset_dir_name
        document.save_as_markdown(
            temporary_markdown,
            artifacts_dir=Path(asset_dir_name),
            image_mode=ImageRefMode.REFERENCED,
        )
        body = temporary_markdown.read_text(encoding="utf-8")
        for asset in sorted(temporary_assets.rglob("*")):
            if not asset.is_file() or not is_within(asset, temporary_assets):
                continue
            relative_asset = asset.relative_to(temporary_assets)
            if any(part in {"", ".", ".."} for part in relative_asset.parts):
                raise ValueError(f"Unsafe Office asset path: {relative_asset}")
            final_path = output_path.parent / asset_dir_name / relative_asset
            if not is_within(final_path, output_root):
                raise ValueError(f"Office asset escapes output root: {relative_asset}")
            data = asset.read_bytes()
            media_type = mimetypes.guess_type(asset.name)[0]
            payloads.append(
                {
                    "path": final_path.relative_to(output_root).as_posix(),
                    "data": data,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "media_type": media_type,
                }
            )

    details = {
        "asset_dir": (output_path.parent / asset_dir_name).relative_to(output_root).as_posix(),
        "assets": [
            {key: value for key, value in payload.items() if key != "data"} for payload in payloads
        ],
        "_asset_payloads": payloads,
        "office_image_mode": ImageRefMode.REFERENCED.value,
    }
    return body.strip(), details
