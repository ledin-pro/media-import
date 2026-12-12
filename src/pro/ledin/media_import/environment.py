from __future__ import annotations

import importlib.util
import os
import platform
import shutil
from dataclasses import asdict, dataclass

from .config import Config
from .docling_documents import OCR_DOCUMENT_SUFFIXES, ocr_pagewise_support
from .ebook_documents import MOBI_EXTENSIONS, is_ebook_extension
from .inventory import SourceItem
from .office_security import LEGACY_OFFICE_EXTENSIONS, find_soffice
from .platform_support import ebook_ocr_windows_support

# The Universal C Runtime redistributables that PyTorch's Windows wheels load.
# vcruntime140.dll ships with the VC++ 2015-2022 x64 redistributable;
# vcruntime140_1.dll is the x64 exception-handling addition.  Their absence is
# exactly the `WinError 126 loading c10.dll` failure.
MSVC_RUNTIME_DLLS = ("vcruntime140.dll", "vcruntime140_1.dll")


def is_windows() -> bool:
    """Single seam for Windows detection; tests patch this, not `os.name`.

    Patching `os.name` globally also changes how `pathlib` builds paths: on
    Python 3.11 the flavour's support flag is fixed at import time, so a later
    `os.name = "nt"` makes `Path(...)` try to build a `WindowsPath` and raise
    `NotImplementedError`. Callers therefore go through this helper.
    """

    return os.name == "nt"


def _missing_windows_runtime() -> list[str]:
    """Return the names of missing MSVC runtime DLLs, or an empty list.

    This is a read-only filename probe on System32 and PATH. It never loads the
    DLLs and never changes the host.
    """

    if not is_windows():
        return []
    system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    search = [os.path.join(system_root, "System32")] + [
        entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry
    ]
    found: set[str] = set()
    for directory in search:
        for name in MSVC_RUNTIME_DLLS:
            if name.casefold() in found:
                continue
            try:
                if os.path.isfile(os.path.join(directory, name)):
                    found.add(name.casefold())
            except OSError:
                continue
    return [name for name in MSVC_RUNTIME_DLLS if name.casefold() not in found]


@dataclass(frozen=True)
class Diagnostic:
    level: str
    code: str
    message: str
    missing_component: str | None = None
    source_path: str | None = None

    def public_dict(self) -> dict[str, str | None]:
        return asdict(self)


def run_preflight(config: Config, items: list[SourceItem], *, for_import: bool) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    has_media = any(item.kind == "media" for item in items)
    has_visual_media = any(
        item.extension in {".avi", ".mkv", ".mov", ".mp4", ".webm"} for item in items
    )
    ebook_items = [item for item in items if is_ebook_extension(item.extension)]
    legacy_office_items = [
        item for item in items if item.extension in LEGACY_OFFICE_EXTENSIONS
    ]

    if importlib.util.find_spec("docling") is None:
        diagnostics.append(
            Diagnostic(
                "error",
                "MISSING_DOCLING",
                "Install docling and docling-slim[format-audio].",
                "docling",
            )
        )
    if is_windows() and has_media:
        missing_runtime = _missing_windows_runtime()
        if missing_runtime:
            diagnostics.append(
                Diagnostic(
                    "warning",
                    "MISSING_MSVC_RUNTIME",
                    "PyTorch on Windows requires the Microsoft Visual C++ "
                    "2015-2022 x64 Redistributable; install it from Microsoft "
                    "before running ASR. Missing: " + ", ".join(missing_runtime),
                    "Microsoft Visual C++ x64 Redistributable",
                )
            )
    if ebook_items:
        try:
            ebook_available = importlib.util.find_spec("pro.ledin.docling_ebook") is not None
        except ModuleNotFoundError:
            ebook_available = False
        if not ebook_available:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_DOCLING_EBOOK",
                    "Install pro-ledin-docling-ebook>=0.2,<0.3 to import ebooks.",
                    "pro-ledin-docling-ebook",
                )
            )
        ocr_ebook_items = [
            item
            for item in ebook_items
            if config.ebook_image_policy_for(item.source_path) == "ocr"
        ]
        ocr_support = ebook_ocr_windows_support() if ocr_ebook_items else None
        if ocr_support is not None and ocr_support.blocked:
            if ocr_support.verified_broken:
                detail = (
                    "its checkpoint writer opens the containing directory with "
                    "os.open(), which Windows rejects with PermissionError "
                    "[Errno 13] after the checkpoint file has already been "
                    "replaced"
                )
            else:
                detail = (
                    "no release in the supported dependency line has been "
                    "verified to write an OCR checkpoint on Windows"
                )
            diagnostics.extend(
                Diagnostic(
                    "error",
                    "EBOOK_OCR_UNSUPPORTED_ON_WINDOWS",
                    f"Ebook OCR is not supported on Windows with "
                    f"pro-ledin-docling-ebook {ocr_support.installed_version}: "
                    f"{detail}. A fixed release cannot be pinned yet; the "
                    "replacement version is not identified. Use "
                    "--ebook-image-policy referenced or skip (both work on "
                    "Windows), or run ebook OCR on macOS/Linux.",
                    "pro-ledin-docling-ebook",
                    item.source_path,
                )
                for item in ocr_ebook_items
            )
        if any(item.extension in MOBI_EXTENSIONS for item in ebook_items):
            required = {
                "mobitool": ("mobitool",),
                "calibre": ("ebook-convert",),
                "auto": ("mobitool", "ebook-convert"),
            }[config.ebook_mobi_backend]
            if not any(shutil.which(executable) for executable in required):
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "MISSING_EBOOK_MOBI_BACKEND",
                        "MOBI/AZW import requires mobitool or Calibre ebook-convert.",
                        " or ".join(required),
                    )
                )
        if (
            ocr_ebook_items
            and config.ebook_ocr_callback != "pro-ledin-ocr"
        ):
            module = config.ebook_ocr_callback.split(":", 1)[0]
            try:
                callback_available = bool(module) and importlib.util.find_spec(module) is not None
            except (ImportError, ModuleNotFoundError):
                callback_available = False
            if not callback_available:
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "MISSING_EBOOK_OCR_CALLBACK",
                        f"Could not import ebook OCR callback module: {module}",
                        module,
                    )
                )
    if legacy_office_items and find_soffice() is None:
        diagnostics.extend(
            Diagnostic(
                "error",
                "MISSING_SOFFICE",
                "Legacy Office import requires LibreOffice (soffice).",
                "soffice",
                item.source_path,
            )
            for item in legacy_office_items
        )
    if has_media:
        for executable in ("ffmpeg", "ffprobe"):
            if shutil.which(executable) is None:
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "MISSING_MEDIA_BINARY",
                        f"Docling media conversion requires {executable}.",
                        executable,
                    )
                )
    if has_visual_media and config.frame_mode in {"text", "text-and-images"}:
        # Frames are opt-in and independent of documents: only an explicit
        # frame engine (or its legacy alias) turns frame OCR on.
        if config.ocr_frame_engine is None:
            diagnostics.append(
                Diagnostic(
                    "error" if for_import else "warning",
                    "MISSING_FRAME_OCR_ENGINE",
                    "Set MEDIA_IMPORT_OCR_FRAME_ENGINE (or the legacy "
                    "MEDIA_IMPORT_OCR_ENGINE) to recognize sampled frame text.",
                    "MEDIA_IMPORT_OCR_FRAME_ENGINE",
                )
            )
        elif importlib.util.find_spec("pro.ledin.ocr") is None:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_OCR_PACKAGE",
                    "Install pro-ledin-ocr.",
                    "pro-ledin-ocr",
                )
            )
    ocr_document_items = [item for item in items if item.extension in OCR_DOCUMENT_SUFFIXES]
    if ocr_document_items:
        if importlib.util.find_spec("pro.ledin.ocr") is None:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_OCR_PACKAGE",
                    "Documents (including PDFs) are converted by pro-ledin-ocr "
                    "and its `ocr` CLI; install pro-ledin-ocr.",
                    "pro-ledin-ocr",
                )
            )
        elif shutil.which("ocr") is None:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_OCR_CLI",
                    "Install pro-ledin-ocr so the `ocr` CLI is on PATH.",
                    "ocr",
                )
            )
        else:
            pagewise = ocr_pagewise_support()
            if not pagewise["supported"]:
                diagnostics.extend(
                    Diagnostic(
                        "error",
                        "OCR_PAGEWISE_UNSUPPORTED",
                        "PDF page routing requires a pro-ledin-ocr build that "
                        "emits `page_routes`/`routing` from `ocr --probe`. "
                        f"{pagewise['error']}",
                        "pro-ledin-ocr",
                        item.source_path,
                    )
                    for item in ocr_document_items
                    if item.extension == ".pdf"
                )
    if config.transcription_provider == "docling-mlx" and (
        platform.system() != "Darwin" or platform.machine() != "arm64"
    ):
        diagnostics.append(
            Diagnostic(
                "error",
                "MLX_REQUIRES_APPLE_SILICON",
                "docling-mlx requires Apple Silicon macOS.",
                "Apple Silicon",
            )
        )
    if has_media and config.transcription_provider == "gigaam":
        if importlib.util.find_spec("docling_gigaam") is None:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_DOCLING_GIGAAM",
                    "Install docling-gigaam>=0.1,<0.2 to use the gigaam provider.",
                    "docling-gigaam",
                )
            )
        if importlib.util.find_spec("torch") is None:
            diagnostics.append(
                Diagnostic(
                    "error",
                    "MISSING_GIGAAM_RUNTIME",
                    "The gigaam provider requires a PyTorch runtime supplied by docling-gigaam.",
                    "torch",
                )
            )
        device = config.docling_device.casefold()
        if device == "mlx":
            diagnostics.append(
                Diagnostic(
                    "error",
                    "GIGAAM_UNSUPPORTED_DEVICE",
                    "The gigaam provider does not support the MLX device; "
                    "use auto, cpu, cuda, or mps.",
                    "MEDIA_IMPORT_DOCLING_DEVICE",
                )
            )
        elif device == "mps" or (
            device == "auto" and platform.system() == "Darwin" and platform.machine() == "arm64"
        ):
            diagnostics.append(
                Diagnostic(
                    "warning",
                    "GIGAAM_MPS_CAVEAT",
                    "GigaAM can use MPS, but its local Silero long-form path may run "
                    "unsupported operations on CPU.",
                    None,
                )
            )
    if config.docling_artifacts_path and not config.docling_artifacts_path.exists():
        diagnostics.append(
            Diagnostic(
                "error",
                "MISSING_DOCLING_ARTIFACTS",
                f"Docling artifacts path does not exist: {config.docling_artifacts_path}",
                str(config.docling_artifacts_path),
            )
        )
    return diagnostics


def gigaam_route_available(config: Config) -> tuple[bool, str]:
    """Return whether an automatic route may select GigaAM without crashing."""

    try:
        if importlib.util.find_spec("docling_gigaam") is None:
            return False, "docling-gigaam is not installed"
    except (ImportError, ModuleNotFoundError):
        return False, "docling-gigaam is not importable"
    try:
        if importlib.util.find_spec("torch") is None:
            return False, "the PyTorch runtime is not installed"
    except (ImportError, ModuleNotFoundError):
        return False, "the PyTorch runtime is not importable"
    if config.docling_device.casefold() == "mlx":
        return False, "GigaAM does not support the MLX device"
    return True, "available"


def has_errors(diagnostics: list[Diagnostic]) -> bool:
    return any(item.level == "error" for item in diagnostics)
