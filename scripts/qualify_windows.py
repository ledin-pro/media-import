#!/usr/bin/env python3
"""Native Windows media-import qualification runner (standard library only).

Windows PowerShell in Restricted mode cannot execute ``qualify_windows.ps1``.
This script performs the qualification with Python and never changes the
execution policy. It stages only synthetic fixtures plus explicitly supplied
public inputs, runs ``inspect``, ``import --dry-run``, ``import --confirmed``,
``validate``, and ``import --confirmed --resume`` with bounded timeouts, and
checks the generated manifest instead of trusting exit codes alone.

Privacy: the summary contains route and stage outcomes, check flags, dependency
codes, and redacted error hints. It never contains source paths, filenames,
transcript text, or host/user names. Generated artifacts are removed by default
unless ``--keep-artifacts`` is passed.

Exit codes:
  0  every selected route passed
  1  at least one route was blocked by a missing dependency
  2  at least one route failed for another reason
  3  invalid configuration or environment
  130 interrupted
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlunparse

SCRIPT_VERSION = "1.0.0"
STAGES = ("inspect", "dry-run", "confirmed", "validate", "repeat")
FIXTURES_DIR_NAME = "media тест"
MEDIA_EXTENSIONS = {
    ".aac",
    ".avi",
    ".flac",
    ".m4a",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".ogg",
    ".wav",
    ".webm",
}
SENSITIVE_ENVIRONMENT = re.compile(
    r"(?:API[_-]?KEY|ACCESS[_-]?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)",
    re.IGNORECASE,
)
PRESERVED_MEDIA_IMPORT_ENVIRONMENT = {
    "MEDIA_IMPORT_DOCLING_ARTIFACTS_PATH",
    "MEDIA_IMPORT_OCR_DOCUMENT_ENGINE",
    "MEDIA_IMPORT_OCR_FRAME_ENGINE",
    "MEDIA_IMPORT_OCR_FRAME_CHAIN",
    "MEDIA_IMPORT_OCR_LANGUAGE",
    "MEDIA_IMPORT_OCR_TIMEOUT_SECONDS",
}
GIGAAM_FLAGS = (
    "--frame-mode",
    "none",
    "--language",
    "ru",
    "--transcription-provider",
    "gigaam",
    "--transcription-policy",
    "force",
)
GIGAAM_ENVIRONMENT = (("MEDIA_IMPORT_TRANSCRIPTION_MODEL", "v3_e2e_rnnt"),)
AUTO_LANGUAGE_FLAGS = (
    "--frame-mode",
    "none",
    "--language",
    "auto",
    "--transcription-provider",
    "auto",
    "--transcription-policy",
    "force",
)


def _media_flags(provider: str, language: str) -> tuple[str, ...]:
    """Build ASR flags for a provided public media URL.

    Explicit media imports set only the provider/language that matter, keeping
    the CLI's other defaults. GigaAM additionally forces Russian because the
    provider supports only Russian.
    """

    flags: list[str] = ["--frame-mode", "none"]
    if provider == "gigaam":
        language = "ru"
    if language:
        flags.extend(["--language", language])
    flags.extend(["--transcription-provider", provider, "--transcription-policy", "force"])
    return tuple(flags)
FRONTMATTER = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)
BLOCKER_PREFIXES = ("MISSING_",)
BLOCKER_CODES = {
    "GIGAAM_UNSUPPORTED_DEVICE",
    "LANGUAGE_MODEL_UNAVAILABLE",
    "MLX_REQUIRES_APPLE_SILICON",
    "MODEL_CACHE_INCOMPLETE",
    "MSVC_RUNTIME_LOAD_FAILURE",
    "MISSING_OCR_BINARY",
    "MISSING_PDF_TEXT_BACKEND",
}
# A blocked local fixture caused by Docling's public-URL policy is a known
# limitation, not a missing host dependency. The policy itself is never
# weakened; a real HTTP run must use a public, pinned URL.
LIMITATION_CODES = {
    "LOCAL_URL_POLICY_BLOCKED",
}
BLOCKER_TEXT_PATTERNS = (
    (re.compile(r"WinError\s+126|DLL load failed", re.IGNORECASE), "MSVC_RUNTIME_LOAD_FAILURE"),
    (
        re.compile(r"No module named ['\"]?docling_gigaam", re.IGNORECASE),
        "MISSING_DOCLING_GIGAAM",
    ),
    (re.compile(r"No module named ['\"]?torch", re.IGNORECASE), "MISSING_GIGAAM_RUNTIME"),
    (re.compile(r"OCR CLI is not installed", re.IGNORECASE), "MISSING_OCR_CLI"),
    # `Required binary 'tesseract' was not found` from the OCR CLI.
    (
        re.compile(
            r"Required binary ['\"]?(tesseract)['\"]? was not found", re.IGNORECASE
        ),
        "MISSING_OCR_BINARY",
    ),
    (
        re.compile(
            r"Requires any one of ['\"]?pdftotext['\"]?, ['\"]?pymupdf['\"]?",
            re.IGNORECASE,
        ),
        "MISSING_PDF_TEXT_BACKEND",
    ),
    (re.compile(r"requires LibreOffice|soffice", re.IGNORECASE), "MISSING_SOFFICE"),
    (
        re.compile(r"ffmpeg.*not found|ffprobe.*not found", re.IGNORECASE),
        "MISSING_MEDIA_BINARY",
    ),
    (re.compile(r"No module named ['\"]?docling", re.IGNORECASE), "MISSING_DOCLING"),
    (re.compile(r"HF_HUB_OFFLINE|offline mode", re.IGNORECASE), "MODEL_CACHE_INCOMPLETE"),
    # Docling's deliberate guard: loopback/private URLs are rejected.
    (
        re.compile(r"URL is not allowed|Refusing to download .*non-public URL", re.IGNORECASE),
        "LOCAL_URL_POLICY_BLOCKED",
    ),
)
CODE_COMPONENTS = {
    "MISSING_MSVC_RUNTIME": "Microsoft Visual C++ x64 Redistributable",
    "MSVC_RUNTIME_LOAD_FAILURE": "Microsoft Visual C++ x64 Redistributable",
    "MISSING_DOCLING": "docling",
    "MISSING_DOCLING_EBOOK": "pro-ledin-docling-ebook",
    "MISSING_DOCLING_GIGAAM": "docling-gigaam",
    "MISSING_GIGAAM_RUNTIME": "torch",
    "MISSING_MEDIA_BINARY": "ffmpeg/ffprobe",
    "MISSING_OCR_CLI": "ocr",
    "MISSING_OCR_BINARY": "tesseract",
    "MISSING_FRAME_OCR_ENGINE": "MEDIA_IMPORT_OCR_FRAME_ENGINE",
    "OCR_PAGEWISE_UNSUPPORTED": "pro-ledin-ocr page_routes/routing",
    "MISSING_OCR_PACKAGE": "pro-ledin-ocr",
    "MISSING_PDF_TEXT_BACKEND": "pdftotext or pymupdf",
    "MISSING_SOFFICE": "soffice",
    "LOCAL_URL_POLICY_BLOCKED": "public HTTP source",
    "MODEL_CACHE_INCOMPLETE": "prewarmed model cache",
    "LANGUAGE_MODEL_UNAVAILABLE": "Whisper language model",
}
LIMITATION_RECOMMENDATIONS = {
    "LOCAL_URL_POLICY_BLOCKED": (
        "Docling rejects loopback/private URLs by policy (not weakened). For a real "
        "HTTP qualification, pass --http-source with a public, pinned WAV URL; the "
        "localhost fixture only proves local file handling."
    ),
}
OPTIONAL_CHECKS = {"repeat_resumed"}


class QualifyError(ValueError):
    """Raised for invalid qualification configuration."""


@dataclass(frozen=True)
class Route:
    name: str
    source: str
    fixture: str
    inspect_kind: str
    item_kind: str
    flags: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    expect_asr: bool = False
    expect_gigaam: bool = False
    expect_auto_language: bool = False
    archive_child: bool = False
    require_body: bool = True
    expected_name: str | None = None

    @property
    def is_remote(self) -> bool:
        return self.source.startswith(("http://", "https://"))

    @property
    def wanted_name(self) -> str:
        return self.expected_name or _source_name(self.source)


@dataclass
class Fixtures:
    directory: Path
    text: Path
    vtt: Path
    fb2: Path
    archive: Path
    wav: Path
    video: Path
    image: Path
    pdf: Path
    image_has_text: bool
    video_codec: str


@dataclass(frozen=True)
class Redactor:
    secrets: tuple[str, ...]

    def __call__(self, value: str) -> str:
        text = str(value)
        for secret in self.secrets:
            if secret and len(secret) >= 3:
                text = text.replace(secret, "<redacted>")
        return text


@dataclass(frozen=True)
class RunContext:
    media_import: tuple[str, ...]
    run_root: Path
    model_cache: Path
    environment: dict[str, str]
    timeout_seconds: float
    redactor: Redactor


@dataclass
class ProcessOutcome:
    stdout: str
    stderr: str
    returncode: int | None
    timed_out: bool
    wall_seconds: float
    cleanup: str | None


@dataclass
class StageResult:
    stage: str
    status: str
    exit_code: int | None = None
    timed_out: bool = False
    wall_seconds: float = 0.0
    checks: dict[str, bool] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    cleanup: str | None = None
    error_hint: str | None = None
    output_hash: str | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "status": self.status,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "wall_seconds": round(self.wall_seconds, 3),
            "checks": dict(sorted(self.checks.items())),
            "reasons": list(dict.fromkeys(self.reasons)),
            "diagnostics": [
                {
                    "level": item["level"],
                    "code": item["code"],
                    "component": item.get("component"),
                    "message": item.get("message", ""),
                }
                for item in _dedupe_diagnostics(self.diagnostics)
            ],
        }
        if self.notes:
            data["notes"] = list(dict.fromkeys(self.notes))
        if self.cleanup:
            data["timeout_cleanup"] = self.cleanup
        if self.error_hint:
            data["error_hint"] = self.error_hint
        return data


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Qualify media-import on native Windows without relying on a .ps1 script. "
            "Runs five stages per route, checks manifests, and reports dependency blockers."
        )
    )
    parser.add_argument(
        "--media-import",
        required=True,
        help="media-import executable, .py entry point, or command on PATH",
    )
    parser.add_argument(
        "--run-root",
        type=Path,
        required=True,
        help="new run directory for staged fixtures and outputs",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        type=Path,
        help="directory containing ffmpeg/ffprobe (default: search PATH)",
    )
    parser.add_argument(
        "--public-wav",
        type=Path,
        required=True,
        help="public speech WAV copied into the Cyrillic fixture directory",
    )
    parser.add_argument(
        "--model-cache",
        type=Path,
        required=True,
        help="shared prewarmed Hugging Face model cache",
    )
    parser.add_argument(
        "--pdf-source",
        type=Path,
        help="optional existing PDF input for an additional pdf_source route",
    )
    parser.add_argument(
        "--image-source",
        type=Path,
        help="optional existing image input for an additional image_source route",
    )
    parser.add_argument(
        "--legacy-office-source",
        type=Path,
        help="optional .doc/.xls/.ppt input for a legacy_office route",
    )
    parser.add_argument(
        "--http-source",
        help="optional external HTTP(S) URL instead of the local localhost fixture server",
    )
    parser.add_argument(
        "--http-provider",
        choices=["auto", "existing", "docling-mlx", "docling-native", "gigaam", "off"],
        help=(
            "transcription provider for a provided media --http-source "
            "(default: gigaam); ignored for localhost text/media fixtures"
        ),
    )
    parser.add_argument(
        "--http-model",
        help="transcription model token for a provided media --http-source",
    )
    parser.add_argument(
        "--http-language",
        help="spoken language for a provided media --http-source (default: ru)",
    )
    parser.add_argument(
        "--without-asr",
        action="store_true",
        help="skip audio/video/GigaAM routes; the HTTP route uses a text fixture",
    )
    parser.add_argument(
        "--auto-language",
        action="store_true",
        help="add one auto-language media route in its own conversion cache",
    )
    parser.add_argument(
        "--auto-language-cache",
        type=Path,
        help=(
            "prewarmed conversion cache containing a whisper/ language model to copy "
            "into the auto-language route cache"
        ),
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="set Hugging Face offline variables for every child process",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ROUTE",
        help="run only these routes (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=1800.0,
        help="bounded timeout for every stage command (default 1800)",
    )
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help=(
            "keep staged fixtures, caches, and corpora; by default only summary.json "
            "remains because generated outputs may contain source content"
        ),
    )
    parser.add_argument(
        "--summary-out",
        type=Path,
        help="optional additional path for the redacted JSON summary",
    )
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    return parser


def _positive_float(value: float, name: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise QualifyError(f"{name} must be a positive number")
    return parsed


def _source_name(source: str) -> str:
    parsed = urlparse(source)
    if parsed.scheme in {"http", "https", "file"}:
        return Path(unquote(parsed.path)).name or "remote-source"
    return Path(source).name


def _sanitize_url(value: str) -> str:
    parsed = urlparse(value)
    hostname = parsed.hostname or ""
    netloc = hostname
    if parsed.port:
        netloc = f"{hostname}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, ""))


def _write_text(path: Path, value: str) -> None:
    path.write_bytes(value.encode("utf-8"))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(payload.encode("utf-8"))
    for attempt in range(3):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 2:
                temporary.unlink(missing_ok=True)
                raise
            time.sleep(0.05 * (attempt + 1))


def _print_json(value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "backslashreplace").decode("ascii"))


def _progress(route: str, stage: str, status: str, **extra: Any) -> None:
    details = " ".join(f"{key}={value}" for key, value in sorted(extra.items()))
    line = f"qualify_windows: route={route} stage={stage} status={status}"
    if details:
        line = f"{line} {details}"
    print(line, file=sys.stderr, flush=True)


def _resolve_ffmpeg(value: Path | None) -> tuple[Path, Path]:
    if value is not None:
        base = value.expanduser().resolve()
        if base.is_file():
            directory = base.parent
            ffmpeg = base
        else:
            directory = base
            ffmpeg = directory / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        ffprobe = directory / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
    else:
        ffmpeg_value = shutil.which("ffmpeg")
        ffprobe_value = shutil.which("ffprobe")
        if not ffmpeg_value or not ffprobe_value:
            raise QualifyError("ffmpeg and ffprobe must be on PATH or passed with --ffmpeg-bin")
        ffmpeg = Path(ffmpeg_value).resolve()
        ffprobe = Path(ffprobe_value).resolve()
    if not ffmpeg.is_file() or not ffprobe.is_file():
        raise QualifyError("ffmpeg and ffprobe must both exist in --ffmpeg-bin")
    return ffmpeg, ffprobe


def _resolve_media_import(value: str) -> tuple[str, ...]:
    path = Path(value).expanduser()
    resolved: Path | None = None
    if path.exists():
        resolved = path.resolve()
    else:
        found = shutil.which(value)
        if found:
            resolved = Path(found).resolve()
    if resolved is None:
        raise QualifyError("media-import executable was not found")
    suffix = resolved.suffix.casefold()
    if suffix == ".py":
        return (sys.executable, str(resolved))
    if suffix in {".cmd", ".bat"}:
        return (os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(resolved))
    return (str(resolved),)


def _build_environment(
    *,
    ffmpeg_directory: Path,
    model_cache: Path,
    run_root: Path,
    timeout_seconds: float,
    offline: bool,
) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if (
            not key.startswith("MEDIA_IMPORT_")
            or key in PRESERVED_MEDIA_IMPORT_ENVIRONMENT
        )
        and not SENSITIVE_ENVIRONMENT.search(key)
    }
    for key in (
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
    ):
        environment.pop(key, None)
    environment["PATH"] = str(ffmpeg_directory) + os.pathsep + environment.get("PATH", "")
    temporary = run_root / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            "TMPDIR": str(temporary),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            "HF_HOME": str(model_cache),
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
            "MEDIA_IMPORT_DOCLING_DEVICE": "cpu",
            "MEDIA_IMPORT_TRANSCRIPTION_TIMEOUT_SECONDS": str(
                max(1, int(timeout_seconds) - 30)
            ),
        }
    )
    if offline:
        environment.update(
            {
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "HF_DATASETS_OFFLINE": "1",
            }
        )
    return environment


def _build_secrets(
    *,
    run_root: Path,
    model_cache: Path,
    ffmpeg: Path,
    ffprobe: Path,
    public_wav: Path,
    media_import: tuple[str, ...],
    optional_sources: list[Path],
    auto_language_cache: Path | None,
) -> Redactor:
    values: set[str] = set()
    paths = [
        run_root,
        model_cache,
        ffmpeg,
        ffprobe,
        ffmpeg.parent,
        public_wav,
        Path.home(),
        Path.cwd(),
        *optional_sources,
    ]
    if auto_language_cache is not None:
        paths.append(auto_language_cache)
    for path in paths:
        values.add(str(path))
        values.add(path.as_posix())
        values.add(str(path).replace("\\", "/"))
    for value in media_import:
        values.add(value)
    for path in [public_wav, *optional_sources]:
        if path.name:
            values.add(path.name)
    secrets = tuple(
        sorted(
            (value for value in values if value and len(value) >= 3),
            key=len,
            reverse=True,
        )
    )
    return Redactor(secrets)


def _run_ffmpeg(
    ffmpeg: Path,
    arguments: list[str],
    *,
    timeout_seconds: float,
    redactor: Redactor,
) -> subprocess.CompletedProcess[str]:
    command = [
        str(ffmpeg),
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *arguments,
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise QualifyError("FFmpeg fixture generation timed out") from exc
    if completed.returncode != 0:
        detail = redactor((completed.stderr or completed.stdout or "").strip()[-800:])
        raise QualifyError(f"FFmpeg fixture generation failed: {detail}")
    return completed


def _generate_video(
    ffmpeg: Path,
    wav: Path,
    destination: Path,
    *,
    timeout_seconds: float,
    redactor: Redactor,
) -> str:
    inputs = [
        "-f",
        "lavfi",
        "-i",
        "color=c=white:s=320x240:r=5",
        "-i",
        str(wav),
    ]
    output = [
        "-shortest",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-threads",
        "1",
        str(destination),
    ]
    try:
        _run_ffmpeg(
            ffmpeg,
            [*inputs, "-c:v", "libx264", *output],
            timeout_seconds=timeout_seconds,
            redactor=redactor,
        )
        return "libx264"
    except QualifyError:
        destination.unlink(missing_ok=True)
        _run_ffmpeg(
            ffmpeg,
            [*inputs, "-c:v", "mpeg4", "-q:v", "5", *output],
            timeout_seconds=timeout_seconds,
            redactor=redactor,
        )
        return "mpeg4"


def _generate_pillow_image(destination: Path) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return False
    try:
        font = None
        for size in (48, 36, 24, 16):
            try:
                font = ImageFont.load_default(size=size)
                break
            except Exception:
                continue
        if font is not None:
            image = Image.new("RGB", (640, 240), "white")
            draw = ImageDraw.Draw(image)
            draw.text((40, 90), "Fixture OCR text", fill="black", font=font)
            draw.text((40, 150), "2026 qualification", fill="black", font=font)
        else:
            small = Image.new("RGB", (160, 60), "white")
            draw = ImageDraw.Draw(small)
            draw.text((5, 10), "Fixture OCR text", fill="black")
            draw.text((5, 30), "2026 qualification", fill="black")
            image = small.resize((640, 240), Image.Resampling.NEAREST)
        image.save(destination, format="PNG")
        return True
    except Exception:
        destination.unlink(missing_ok=True)
        return False


def _generate_blank_image(
    ffmpeg: Path,
    destination: Path,
    *,
    timeout_seconds: float,
    redactor: Redactor,
) -> None:
    _run_ffmpeg(
        ffmpeg,
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=640x240",
            "-frames:v",
            "1",
            "-threads",
            "1",
            str(destination),
        ],
        timeout_seconds=timeout_seconds,
        redactor=redactor,
    )


def _pdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_simple_pdf(path: Path, lines: list[str]) -> None:
    # Each line is a separate text object on its own baseline. Several normal
    # sentences give an OCR engine enough glyphs to recognize confidently,
    # without overflowing a single Letter page.
    text_ops = ["BT", "/F1 16 Tf", "72 720 Td", "18 TL"]
    for index, line in enumerate(lines):
        if index:
            text_ops.append("T*")
        text_ops.append(f"({_pdf_escape(line)}) Tj")
    text_ops.append("ET")
    content = "\n".join(text_ops)
    stream = f"<< /Length {len(content.encode('latin-1'))} >>\nstream\n{content}\nendstream"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        stream.encode("latin-1"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii"))
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(output))


def _stage_fixtures(
    run_root: Path,
    *,
    public_wav: Path,
    ffmpeg: Path,
    timeout_seconds: float,
    redactor: Redactor,
    notes: list[str],
) -> Fixtures:
    directory = run_root / FIXTURES_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    wav = directory / "audio clip.wav"
    shutil.copyfile(public_wav, wav)
    text = directory / "text.txt"
    _write_text(text, "Fixture: native Windows.\n")
    vtt = directory / "caption.vtt"
    _write_text(
        vtt,
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nA caption fixture.\n",
    )
    fb2 = directory / "book.fb2"
    _write_text(
        fb2,
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        "<description><title-info><book-title>Fixture</book-title><lang>en</lang>"
        "</title-info></description><body><section><p>A book fixture.</p>"
        "</section></body></FictionBook>",
    )
    archive = directory / "archive.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        info = zipfile.ZipInfo("text.txt", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        bundle.writestr(info, text.read_bytes())
    video = directory / "video.mp4"
    video_codec = _generate_video(
        ffmpeg,
        wav,
        video,
        timeout_seconds=timeout_seconds,
        redactor=redactor,
    )
    if video_codec != "libx264":
        notes.append("video_codec_fallback_mpeg4")
    image = directory / "image.png"
    image_has_text = _generate_pillow_image(image)
    if not image_has_text:
        _generate_blank_image(
            ffmpeg,
            image,
            timeout_seconds=timeout_seconds,
            redactor=redactor,
        )
        notes.append("pillow_unavailable_image_has_no_text")
    pdf = directory / "fixture.pdf"
    _write_simple_pdf(
        pdf,
        [
            "Fixture qualification document for optical character recognition.",
            "The quick brown fox jumps over the lazy dog near the river bank.",
            "Media import should recognize this ordinary printed paragraph cleanly.",
        ],
    )
    return Fixtures(
        directory=directory,
        text=text,
        vtt=vtt,
        fb2=fb2,
        archive=archive,
        wav=wav,
        video=video,
        image=image,
        pdf=pdf,
        image_has_text=image_has_text,
        video_codec=video_codec,
    )


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _start_http_server(directory: Path) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, name="qualify-http", daemon=True)
    thread.start()
    port = int(server.server_address[1])
    return server, thread, f"http://127.0.0.1:{port}"


def _stop_http_server(
    server: ThreadingHTTPServer | None, thread: threading.Thread | None
) -> None:
    if server is not None:
        with suppress(Exception):
            server.shutdown()
        with suppress(Exception):
            server.server_close()
    if thread is not None:
        thread.join(timeout=5)


def _media_url_kind(url: str) -> tuple[str, str, bool]:
    parsed = urlparse(url)
    suffix = Path(unquote(parsed.path)).suffix.casefold()
    if suffix in MEDIA_EXTENSIONS:
        return "media", "media", True
    if suffix == ".vtt":
        return "docling", "docling", False
    return "document", "document", False


def _build_routes(
    args: argparse.Namespace,
    fixtures: Fixtures,
    http_url: str,
    http_mode: str,
    notes: list[str],
) -> list[Route]:
    routes: list[Route] = [
        Route(
            "file_uri",
            fixtures.text.as_uri(),
            "text_file_uri",
            "document",
            "document",
            expected_name=fixtures.text.name,
        ),
        Route(
            "document",
            str(fixtures.text),
            "text_path",
            "document",
            "document",
            expected_name=fixtures.text.name,
        ),
        Route(
            "vtt",
            str(fixtures.vtt),
            "vtt",
            "docling",
            "docling",
            expected_name=fixtures.vtt.name,
        ),
        Route(
            "ebook",
            str(fixtures.fb2),
            "fb2_ebook",
            "document",
            "document",
            flags=("--ebook-image-policy", "skip"),
            expected_name=fixtures.fb2.name,
        ),
        Route(
            "archive",
            str(fixtures.archive),
            "zip_archive",
            "archive",
            "document",
            archive_child=True,
            expected_name=fixtures.text.name,
        ),
        Route(
            "image",
            str(fixtures.image),
            "generated_image",
            "document",
            "document",
            require_body=fixtures.image_has_text,
            expected_name=fixtures.image.name,
        ),
    ]
    if args.image_source is not None:
        source = args.image_source.expanduser().resolve()
        routes.append(
            Route(
                "image_source",
                str(source),
                "provided_image",
                "document",
                "document",
                expected_name=source.name,
            )
        )
    routes.append(
        Route(
            "pdf",
            str(fixtures.pdf),
            "generated_pdf",
            "document",
            "document",
            expected_name=fixtures.pdf.name,
        )
    )
    if args.pdf_source is not None:
        source = args.pdf_source.expanduser().resolve()
        routes.append(
            Route(
                "pdf_source",
                str(source),
                "provided_pdf",
                "document",
                "document",
                expected_name=source.name,
            )
        )
    if args.legacy_office_source is not None:
        source = args.legacy_office_source.expanduser().resolve()
        routes.append(
            Route(
                "legacy_office",
                str(source),
                "provided_legacy_office",
                "document",
                "document",
                expected_name=source.name,
            )
        )
    if args.http_source:
        inspect_kind, item_kind, is_media = _media_url_kind(http_url)
        if is_media and args.without_asr:
            raise QualifyError("a media --http-source requires ASR")
        if is_media:
            provider = args.http_provider or "gigaam"
            language = args.http_language or "ru"
            flags = _media_flags(provider, language)
            environment: tuple[tuple[str, str], ...] = ()
            if args.http_model:
                environment = (("MEDIA_IMPORT_TRANSCRIPTION_MODEL", args.http_model),)
            routes.append(
                Route(
                    "http",
                    http_url,
                    "provided_http",
                    inspect_kind,
                    item_kind,
                    flags=flags,
                    environment=environment,
                    expect_asr=True,
                    expect_gigaam=provider == "gigaam",
                )
            )
        else:
            routes.append(
                Route(
                    "http",
                    http_url,
                    "provided_http",
                    inspect_kind,
                    item_kind,
                )
            )
    elif args.without_asr:
        if http_mode != "localhost":
            raise QualifyError("HTTP text fixture requires the local localhost server")
        routes.append(
            Route(
                "http",
                f"{http_url}/text.txt",
                "http_text",
                "document",
                "document",
                expected_name="text.txt",
            )
        )
    else:
        if http_mode != "localhost":
            raise QualifyError("HTTP media fixture requires the local localhost server")
        routes.append(
            Route(
                "http",
                f"{http_url}/clip.wav",
                "http_media",
                "media",
                "media",
                flags=GIGAAM_FLAGS,
                environment=GIGAAM_ENVIRONMENT,
                expect_asr=True,
                expect_gigaam=True,
                expected_name="clip.wav",
            )
        )
    if not args.without_asr:
        routes.extend(
            [
                Route(
                    "audio",
                    str(fixtures.wav),
                    "public_wav",
                    "media",
                    "media",
                    flags=GIGAAM_FLAGS,
                    environment=GIGAAM_ENVIRONMENT,
                    expect_asr=True,
                    expect_gigaam=True,
                    expected_name=fixtures.wav.name,
                ),
                Route(
                    "video",
                    str(fixtures.video),
                    "synthetic_video",
                    "media",
                    "media",
                    flags=GIGAAM_FLAGS,
                    environment=GIGAAM_ENVIRONMENT,
                    expect_asr=True,
                    expect_gigaam=True,
                    expected_name=fixtures.video.name,
                ),
            ]
        )
    if args.auto_language:
        if args.without_asr:
            raise QualifyError("--auto-language requires ASR")
        routes.append(
            Route(
                "auto_language",
                str(fixtures.wav),
                "public_wav_auto_language",
                "media",
                "media",
                flags=AUTO_LANGUAGE_FLAGS,
                expect_asr=True,
                expect_auto_language=True,
                expected_name=fixtures.wav.name,
            )
        )
    notes.append(f"http_mode_{http_mode}")
    return routes


def _parse_only(values: list[str]) -> set[str]:
    selected: set[str] = set()
    for value in values:
        selected.update(part.strip() for part in value.split(",") if part.strip())
    return selected


def _copy_whisper_cache(source: Path, destination: Path) -> int:
    source_root = source / "whisper"
    if not source_root.is_dir():
        return 0
    copied = 0
    for path in source_root.rglob("*"):
        if not path.is_file():
            continue
        target = destination / "whisper" / path.relative_to(source_root)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(path, target)
        except OSError:
            shutil.copy2(path, target)
        copied += 1
    return copied


def _command(
    route: Route,
    stage: str,
    context: RunContext,
    cache_dir: Path,
    output_dir: Path,
) -> list[str]:
    base = [
        route.source,
        "--output-dir",
        str(context.run_root / f"corpus-{route.name}"),
        "--cache-dir",
        str(cache_dir),
        "--huggingface-cache-dir",
        str(context.model_cache),
        "--asr-profile",
        "off",
        "--json",
        *route.flags,
    ]
    if stage == "inspect":
        return [*context.media_import, "inspect", *base]
    if stage == "dry-run":
        return [*context.media_import, "import", *base, "--dry-run"]
    if stage == "confirmed":
        return [*context.media_import, "import", *base, "--confirmed"]
    if stage == "repeat":
        return [*context.media_import, "import", *base, "--confirmed", "--resume"]
    if stage == "validate":
        return [
            *context.media_import,
            "validate",
            "--output-dir",
            str(output_dir),
            "--json",
        ]
    raise ValueError(f"unknown stage: {stage}")


def _popen_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        creation_flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": creation_flags}
    return {"start_new_session": True}


def _kill_process_tree(process: subprocess.Popen[Any]) -> str:
    if process.poll() is not None:
        return "already_exited"
    cleanup = "unconfirmed"
    if os.name == "nt":
        try:
            outcome = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if outcome.returncode == 0:
                cleanup = "taskkill_tree"
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            process.kill()
            cleanup = "taskkill_tree" if cleanup == "taskkill_tree" else "process_kill"
        except OSError:
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            cleanup = "process_group_kill"
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
                cleanup = "process_kill"
            except OSError:
                pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        return f"{cleanup}_unconfirmed"
    return cleanup


def _execute(
    command: list[str],
    *,
    environment: dict[str, str],
    cwd: Path,
    timeout_seconds: float,
) -> ProcessOutcome:
    started = time.perf_counter()
    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_popen_group_kwargs(),
    )
    timed_out = False
    cleanup: str | None = None
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        cleanup = _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
    return ProcessOutcome(
        stdout=stdout or "",
        stderr=stderr or "",
        returncode=process.returncode,
        timed_out=timed_out,
        wall_seconds=time.perf_counter() - started,
        cleanup=cleanup,
    )


def _parse_json(stdout: str) -> dict[str, Any] | None:
    text = stdout.lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _redacted_message(value: Any, redactor: Redactor) -> str:
    return redactor(str(value or ""))[:300]


def _normalize_diagnostics(
    values: Any, redactor: Redactor
) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    diagnostics: list[dict[str, Any]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        code = str(value.get("code") or "UNKNOWN")
        component = value.get("missing_component") or CODE_COMPONENTS.get(code)
        diagnostics.append(
            {
                "level": str(value.get("level") or "error"),
                "code": code,
                "component": str(component) if component else None,
                "message": _redacted_message(value.get("message"), redactor),
            }
        )
    return diagnostics


def _classify_blocker_text(value: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for pattern, code in BLOCKER_TEXT_PATTERNS:
        if pattern.search(value):
            found.append(
                {
                    "level": "error",
                    "code": code,
                    "component": CODE_COMPONENTS.get(code),
                    "message": "",
                }
            )
    return found


def _item_error_texts(item: dict[str, Any]) -> list[str]:
    """Flatten an item's `errors` field (str, list, or mapping) to text."""

    raw = item.get("errors")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        return [str(value) for value in raw.values()]
    if isinstance(raw, list):
        return [str(value) for value in raw]
    return []


def _classify_item_errors(item: dict[str, Any], redactor: Redactor) -> list[dict[str, Any]]:
    """Classify missing-dependency and policy messages recorded in the manifest.

    The CLI reports OCR/PDF dependency failures inside the manifest item's
    `errors`, not on the subprocess stderr that `--json` keeps clean. Scanning
    those strings is what lets a live summary name the missing binary.
    """

    found: list[dict[str, Any]] = []
    for text in _item_error_texts(item):
        for value in _classify_blocker_text(text):
            value = dict(value)
            value["message"] = redactor(text)[:300]
            found.append(value)
    return found


def _dedupe_diagnostics(
    values: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    seen: set[tuple[str, str | None, str]] = set()
    result: list[dict[str, Any]] = []
    for value in values:
        key = (value["code"], value.get("component"), value.get("message", ""))
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _is_blocker(code: str, route: Route) -> bool:
    del route
    if code in LIMITATION_CODES:
        return False
    return code in BLOCKER_CODES or code.startswith(BLOCKER_PREFIXES)


def _is_limitation(code: str) -> bool:
    return code in LIMITATION_CODES


def _check_result(
    route: Route,
    stage: str,
    outcome: ProcessOutcome,
    checks: dict[str, bool],
    reasons: list[str],
    diagnostics: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    reasons = list(dict.fromkeys(reasons))
    blocker_diagnostics = [
        item for item in diagnostics if _is_blocker(item["code"], route)
    ]
    if outcome.timed_out:
        return "fail", [*reasons, "timeout"]
    allowed = (0, 1) if stage in {"confirmed", "validate", "repeat"} else (0,)
    required = [name for name in checks if name not in OPTIONAL_CHECKS]
    passed_checks = all(checks[name] for name in required)
    if outcome.returncode not in allowed:
        if blocker_diagnostics:
            return "blocked", reasons or ["nonzero_exit"]
        return "fail", reasons or ["nonzero_exit"]
    if not passed_checks:
        if blocker_diagnostics:
            return "blocked", reasons
        return "fail", reasons
    return "pass", reasons


def _inspect_checks(
    route: Route,
    stage: str,
    payload: dict[str, Any] | None,
    redactor: Redactor,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]]]:
    checks: dict[str, bool] = {
        "json_valid": payload is not None,
        "source_kind_ok": False,
        "expected_kind": False,
        "no_error_diagnostics": True,
        "no_conflict_groups": True,
        "would_write_manifest": False,
    }
    reasons: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    if payload is None:
        return checks, ["invalid_json"], diagnostics
    source = payload.get("source")
    expected_kind = "remote" if route.is_remote else "file"
    checks["source_kind_ok"] = (
        isinstance(source, dict) and source.get("kind") == expected_kind
    )
    counts = payload.get("counts")
    checks["expected_kind"] = (
        isinstance(counts, dict) and int(counts.get(route.inspect_kind, 0) or 0) > 0
    )
    diagnostics = _normalize_diagnostics(payload.get("diagnostics"), redactor)
    checks["no_error_diagnostics"] = not any(
        item["level"] == "error" for item in diagnostics
    )
    groups = payload.get("conflict_groups", [])
    checks["no_conflict_groups"] = not groups
    would_write = payload.get("would_write", [])
    checks["would_write_manifest"] = (
        isinstance(would_write, list) and "manifest.json" in would_write
    )
    if stage == "dry-run":
        checks["dry_run_flag"] = payload.get("dry_run") is True
        checks["no_unresolved_conflicts"] = payload.get("unresolved_conflicts") == []
    if route.name == "ebook":
        ebooks = payload.get("ebooks", {})
        checks["ebook_image_policy"] = (
            isinstance(ebooks, dict)
            and any(
                isinstance(value, dict) and value.get("image_policy") == "skip"
                for value in ebooks.values()
            )
        )
    if route.name in {"pdf", "pdf_source"}:
        preflight = payload.get("pdf_preflight", {})
        checks["pdf_unlocked"] = (
            not isinstance(preflight, dict)
            or all(
                not isinstance(value, dict)
                or value.get("status") != "password-required"
                for value in preflight.values()
            )
        )
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics


def _parse_timestamp(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _body_text(content: str) -> str:
    body = FRONTMATTER.sub("", content, count=1)
    lines = [
        line.strip()
        for line in body.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return "\n".join(lines)


def _output_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_item(items: list[Any], route: Route) -> dict[str, Any] | None:
    wanted = route.wanted_name
    for value in items:
        if not isinstance(value, dict):
            continue
        source_path = str(value.get("source_path") or "")
        source_uri = str(value.get("source_uri") or "")
        if route.is_remote:
            if source_uri and _sanitize_url(source_uri) == _sanitize_url(route.source):
                return value
            if source_uri and _source_name(source_uri) == wanted:
                return value
        if route.archive_child:
            child = source_path.split("!/")[-1]
            if "!/" in source_path and Path(child).name == wanted:
                return value
        elif Path(source_path).name == wanted:
            return value
    return None


def _manifest_checks(
    route: Route,
    stage: str,
    output_root: Path,
    previous_output_hash: str | None,
    redactor: Redactor,
) -> tuple[
    dict[str, bool],
    list[str],
    list[dict[str, Any]],
    str | None,
]:
    checks: dict[str, bool] = {
        "manifest_present": False,
        "manifest_schema": False,
        "manifest_timestamps": False,
        "item_found": False,
        "item_kind": False,
        "item_complete": False,
        "archive_child": True,
        "validation_not_failed": False,
        "no_failed_items": False,
        "output_present": False,
        "output_frontmatter": False,
        "output_hash": False,
        "output_body": False,
    }
    reasons: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    manifest_path = output_root / "manifest.json"
    if not manifest_path.is_file():
        return checks, ["missing_manifest"], diagnostics, None
    checks["manifest_present"] = True
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return checks, ["unreadable_manifest"], diagnostics, None
    if not isinstance(manifest, dict):
        return checks, ["invalid_manifest"], diagnostics, None
    checks["manifest_schema"] = manifest.get("schema_version") == 1
    created = _parse_timestamp(manifest.get("created_at"))
    updated = _parse_timestamp(manifest.get("updated_at"))
    checks["manifest_timestamps"] = (
        created is not None and updated is not None and updated >= created
    )
    items = manifest.get("items")
    if not isinstance(items, list):
        items = []
    item = _find_item(items, route)
    checks["item_found"] = item is not None
    if item is not None:
        source_path = str(item.get("source_path") or "")
        checks["archive_child"] = (
            "!/" in source_path if route.archive_child else True
        )
        checks["item_kind"] = item.get("kind") == route.item_kind
        checks["item_complete"] = item.get("status") == "complete"
        checks["no_failed_items"] = all(
            not isinstance(value, dict)
            or value.get("status") not in {"failed", "conflict", "blocked", "unsupported"}
            for value in items
        )
        validation = manifest.get("validation")
        checks["validation_not_failed"] = (
            isinstance(validation, dict)
            and validation.get("status") in {"clean", "warning"}
            and not validation.get("errors")
        )
        diagnostics = _normalize_diagnostics(item.get("diagnostics"), redactor)
        # A failed or blocked item (for example a missing OCR engine) has no
        # `output_path`; `content` must still exist so the checks below never
        # raise a NameError/TypeError while summarizing the failure.
        content = ""
        actual_hash: str | None = None
        raw_output = str(item.get("output_path") or "")
        if raw_output:
            artifact = (output_root / raw_output).resolve()
            if artifact.is_relative_to(output_root.resolve()):
                checks["output_present"] = artifact.is_file()
            if checks["output_present"]:
                try:
                    content = artifact.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    content = ""
                checks["output_frontmatter"] = content.startswith("---\n") and (
                    'importer: "media-import"' in content
                )
                actual_hash = _output_hash(artifact)
                expected_hash = item.get("output_sha256")
                checks["output_hash"] = bool(expected_hash) and expected_hash == actual_hash
                checks["output_body"] = (
                    bool(_body_text(content)) if route.require_body else True
                )
        if route.expect_asr:
            events = item.get("events")
            timed = 0
            valid_times = True
            if not isinstance(events, list):
                events = []
            for event in events:
                if not isinstance(event, dict):
                    continue
                track = event.get("track")
                if not isinstance(track, dict):
                    continue
                raw_start = track.get("start_time")
                raw_end = track.get("end_time")
                if raw_start is None or raw_end is None:
                    valid_times = False
                    break
                try:
                    start = float(raw_start)
                    end = float(raw_end)
                except (TypeError, ValueError):
                    valid_times = False
                    break
                if (
                    not math.isfinite(start)
                    or not math.isfinite(end)
                    or start < 0
                    or end < start
                ):
                    valid_times = False
                    break
                timed += 1
            checks["media_events"] = timed > 0 and valid_times
            checks["media_transcript"] = bool(WORD.findall(_body_text(content)))
            checks["asr_device"] = item.get("resolved_docling_device") == "cpu"
        if route.expect_gigaam:
            checks["asr_provider"] = (
                item.get("transcription_provider") == "gigaam"
                and item.get("resolved_transcription_provider") == "gigaam"
            )
            checks["asr_model"] = "v3" in str(
                item.get("resolved_transcription_model") or ""
            ).casefold()
        if route.expect_auto_language:
            checks["auto_language_detection"] = (
                item.get("detection_status") in {"complete", "uncertain", "configured"}
                and bool(item.get("detection_method"))
            )
        if route.name == "ebook":
            checks["ebook_route"] = item.get("conversion_route") == "docling-ebook"
        if route.name in {"pdf", "pdf_source", "image", "image_source"}:
            checks["ocr_route"] = item.get("conversion_route") in {"ocr", "docling"}
        if stage == "repeat":
            checks["repeat_resumed"] = item.get("resumed") is True
            checks["repeat_output_unchanged"] = (
                previous_output_hash is not None
                and actual_hash == previous_output_hash
            )
        if item.get("status") in {"blocked", "failed", "conflict", "unsupported"}:
            for error in _item_error_texts(item):
                reasons.append(f"item_error:{_redacted_message(error, redactor)[:120]}")
            # Dependency/policy messages live in the manifest item, not on the
            # clean --json stderr, so classify them here.
            diagnostics.extend(_classify_item_errors(item, redactor))
        for name, value in checks.items():
            if not value:
                reasons.append(f"check_failed:{name}")
        return checks, reasons, diagnostics, actual_hash
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics, None


def _validate_checks(
    payload: dict[str, Any] | None,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]]]:
    checks = {
        "json_valid": payload is not None,
        "status_ok": False,
        "no_errors": False,
    }
    if payload is None:
        return checks, ["invalid_json"], []
    checks["status_ok"] = payload.get("status") in {"clean", "warning"}
    checks["no_errors"] = not payload.get("errors")
    reasons = [f"check_failed:{name}" for name, value in checks.items() if not value]
    return checks, reasons, []


def _error_hint(
    outcome: ProcessOutcome,
    redactor: Redactor,
    diagnostics: list[dict[str, Any]],
) -> str | None:
    for item in diagnostics:
        if item.get("level") == "error" and item.get("message"):
            return redactor(item["message"])[:300]
    for source in (outcome.stderr, outcome.stdout):
        for line in source.splitlines():
            line = line.strip()
            if not line or line.startswith(("{", "[")):
                continue
            return redactor(line)[:300]
    return None


def _run_stage(
    route: Route,
    stage: str,
    context: RunContext,
    *,
    previous_output_hash: str | None = None,
) -> StageResult:
    cache_dir = context.run_root / f"cache-{route.name}"
    output_dir = context.run_root / f"corpus-{route.name}"
    command = _command(route, stage, context, cache_dir, output_dir)
    environment = dict(context.environment)
    environment.update(dict(route.environment))
    _progress(route.name, stage, "start")
    try:
        outcome = _execute(
            command,
            environment=environment,
            cwd=context.run_root,
            timeout_seconds=context.timeout_seconds,
        )
    except OSError as exc:
        result = StageResult(
            stage=stage,
            status="fail",
            reasons=["execution_error"],
            error_hint=context.redactor(str(exc))[:300],
        )
        _progress(route.name, stage, result.status)
        return result
    payload = _parse_json(outcome.stdout)
    result_hash: str | None = None
    try:
        if stage in {"inspect", "dry-run"}:
            checks, reasons, diagnostics = _inspect_checks(
                route, stage, payload, context.redactor
            )
        elif stage == "validate":
            checks, reasons, diagnostics = _validate_checks(payload)
        else:
            checks, reasons, diagnostics, actual_hash = _manifest_checks(
                route,
                stage,
                output_dir,
                previous_output_hash,
                context.redactor,
            )
            result_hash = actual_hash
        if stage not in {"confirmed", "repeat"}:
            result_hash = None
        diagnostics.extend(
            _classify_blocker_text(f"{outcome.stderr}\n{outcome.stdout}")
        )
        status, reasons = _check_result(
            route, stage, outcome, checks, reasons, diagnostics
        )
        notes: list[str] = []
        if outcome.returncode == 1 and status == "pass":
            notes.append("nonzero_exit_accepted")
        if outcome.cleanup and outcome.cleanup.endswith("_unconfirmed"):
            notes.append("timeout_cleanup_unconfirmed")
        if stage == "repeat" and checks.get("repeat_resumed") is False:
            notes.append("repeat_not_resumed")
        if (
            stage == "validate"
            and checks.get("status_ok")
            and payload
            and payload.get("status") == "warning"
        ):
            notes.append("validation_warning")
        error_hint = None
        if status != "pass":
            error_hint = _error_hint(outcome, context.redactor, diagnostics)
    except Exception as exc:  # Verification must never abort the whole run.
        status = "fail"
        checks = {}
        reasons = ["verification_error"]
        notes = []
        diagnostics = []
        error_hint = context.redactor(f"verification failed: {type(exc).__name__}")[:300]
        result_hash = None
    result = StageResult(
        stage=stage,
        status=status,
        exit_code=outcome.returncode,
        timed_out=outcome.timed_out,
        wall_seconds=outcome.wall_seconds,
        checks=checks,
        reasons=reasons,
        notes=notes,
        diagnostics=diagnostics,
        cleanup=outcome.cleanup,
        error_hint=error_hint,
        output_hash=result_hash,
    )
    _progress(
        route.name,
        stage,
        status,
        exit_code=outcome.returncode,
        seconds=f"{outcome.wall_seconds:.1f}",
    )
    return result


def _skipped(stage: str, reason: str) -> StageResult:
    return StageResult(stage=stage, status="skipped", reasons=[reason])


def _run_route_safe(route: Route, context: RunContext) -> dict[str, Any]:
    """Run one route, containing any unexpected error so the rest still run."""

    try:
        return _run_route(route, context)
    except Exception as exc:
        stages = {
            stage: _skipped(stage, "unexpected_error") for stage in STAGES
        }
        stages["inspect"] = StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(
                f"route failed: {type(exc).__name__}"
            )[:300],
        )
        _progress(route.name, "route", "fail", error=type(exc).__name__)
        return _route_result(route, stages)


def _run_route(route: Route, context: RunContext) -> dict[str, Any]:
    stages: dict[str, StageResult] = {}
    stages["inspect"] = _run_stage(route, "inspect", context)
    if stages["inspect"].status != "pass":
        for stage in STAGES[1:]:
            stages[stage] = _skipped(stage, "inspect_not_passed")
        return _route_result(route, stages)
    stages["dry-run"] = _run_stage(route, "dry-run", context)
    if stages["dry-run"].status != "pass":
        for stage in STAGES[2:]:
            stages[stage] = _skipped(stage, "dry_run_not_passed")
        return _route_result(route, stages)
    stages["confirmed"] = _run_stage(route, "confirmed", context)
    output_dir = context.run_root / f"corpus-{route.name}"
    if stages["confirmed"].status == "blocked":
        stages["validate"] = _skipped("validate", "confirmed_import_blocked")
    elif (output_dir / "manifest.json").is_file():
        stages["validate"] = _run_stage(route, "validate", context)
    else:
        stages["validate"] = _skipped("validate", "missing_manifest")
    if stages["confirmed"].status == "pass" and stages["validate"].status == "pass":
        stages["repeat"] = _run_stage(
            route,
            "repeat",
            context,
            previous_output_hash=stages["confirmed"].output_hash,
        )
    else:
        stages["repeat"] = _skipped("repeat", "prior_stage_not_passed")
    return _route_result(route, stages)


def _route_result(route: Route, stages: dict[str, StageResult]) -> dict[str, Any]:
    blockers: dict[tuple[str, str | None], dict[str, Any]] = {}
    limitations: dict[tuple[str, str | None], dict[str, Any]] = {}
    for stage in stages.values():
        for item in stage.diagnostics:
            key = (item["code"], item.get("component"))
            if _is_limitation(item["code"]):
                limitations[key] = {
                    "code": item["code"],
                    "component": item.get("component"),
                    "recommendation": LIMITATION_RECOMMENDATIONS.get(item["code"]),
                }
                continue
            if not _is_blocker(item["code"], route):
                continue
            blockers[key] = {
                "code": item["code"],
                "component": item.get("component"),
            }
    if any(stage.status == "fail" for stage in stages.values()):
        status = "fail"
    elif any(stage.status == "blocked" for stage in stages.values()) or blockers:
        status = "blocked"
    elif all(stage.status == "pass" for stage in stages.values()):
        status = "pass"
    else:
        status = "fail"
    # A route stopped only by a policy limitation is not a host-dependency
    # failure: report it as blocked, keeping the limitation and recommendation.
    if status == "fail" and limitations and not blockers:
        status = "blocked"
    notes: list[str] = []
    for stage in stages.values():
        notes.extend(stage.notes)
    return {
        "route": route.name,
        "fixture": route.fixture,
        "status": status,
        "stages": {name: stages[name].public() for name in STAGES},
        "blockers": [
            blockers[key] for key in sorted(blockers, key=lambda item: (item[0], item[1] or ""))
        ],
        "limitations": [
            limitations[key]
            for key in sorted(limitations, key=lambda item: (item[0], item[1] or ""))
        ],
        "notes": list(dict.fromkeys(notes)),
    }


def _cleanup_artifacts(run_root: Path) -> list[str]:
    incomplete: list[str] = []
    for child in run_root.iterdir():
        if not (
            child.name.startswith("corpus-")
            or child.name.startswith("cache-")
            or child.name in {"http", "tmp", FIXTURES_DIR_NAME}
        ):
            continue
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        except OSError:
            incomplete.append(child.name)
    return incomplete


def _build_summary(
    *,
    route_results: list[dict[str, Any]],
    notes: list[str],
    asr_info: dict[str, Any],
    fixtures_info: dict[str, Any],
    http_mode: str,
) -> dict[str, Any]:
    totals = {"routes": len(route_results), "pass": 0, "blocked": 0, "fail": 0}
    for result in route_results:
        totals[result["status"]] = totals.get(result["status"], 0) + 1
    if any(result["status"] == "fail" for result in route_results):
        status = "fail"
    elif any(result["status"] == "blocked" for result in route_results):
        status = "blocked"
    else:
        status = "pass"
    grouped: dict[tuple[str, str | None], set[str]] = {}
    for result in route_results:
        for blocker in result["blockers"]:
            key = (blocker["code"], blocker.get("component"))
            grouped.setdefault(key, set()).add(result["route"])
    dependency_blockers = [
        {
            "code": code,
            "component": component,
            "routes": sorted(grouped[(code, component)]),
        }
        for code, component in sorted(grouped, key=lambda item: (item[0], item[1] or ""))
    ]
    limitation_groups: dict[tuple[str, str | None], set[str]] = {}
    for result in route_results:
        for limitation in result.get("limitations", []):
            key = (limitation["code"], limitation.get("component"))
            limitation_groups.setdefault(key, set()).add(result["route"])
    limitations = [
        {
            "code": code,
            "component": component,
            "routes": sorted(limitation_groups[(code, component)]),
            "recommendation": LIMITATION_RECOMMENDATIONS.get(code),
        }
        for code, component in sorted(
            limitation_groups, key=lambda item: (item[0], item[1] or "")
        )
    ]
    return {
        "script": "qualify_windows",
        "script_version": SCRIPT_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": status,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "stages": list(STAGES),
        "asr": asr_info,
        "http": {"mode": http_mode},
        "fixtures": fixtures_info,
        "routes": route_results,
        "dependency_blockers": dependency_blockers,
        "limitations": limitations,
        "totals": totals,
        "warnings": list(dict.fromkeys(notes)),
        "artifacts_kept": False,
        "cleanup_incomplete": [],
    }


def run(args: argparse.Namespace) -> int:
    run_root = args.run_root.expanduser().resolve()
    if run_root.exists():
        raise QualifyError("Use a new run root.")
    timeout_seconds = _positive_float(args.timeout_seconds, "timeout_seconds")
    public_wav = args.public_wav.expanduser().resolve()
    if not public_wav.is_file():
        raise QualifyError("--public-wav must be an existing file")
    model_cache = args.model_cache.expanduser().resolve()
    if not model_cache.is_dir():
        raise QualifyError("shared model cache directory does not exist")
    cache_nonempty = any(model_cache.iterdir())
    if not cache_nonempty and not args.without_asr:
        raise QualifyError("shared model cache is empty; prewarm it before qualification")
    if args.auto_language and args.without_asr:
        raise QualifyError("--auto-language requires ASR")
    optional_sources = [
        value.expanduser().resolve()
        for value in (
            args.pdf_source,
            args.image_source,
            args.legacy_office_source,
            args.auto_language_cache,
        )
        if value is not None
    ]
    for value in optional_sources:
        if not value.exists():
            raise QualifyError("an optional input path does not exist")
    if args.auto_language_cache is not None and not args.auto_language_cache.is_dir():
        raise QualifyError("--auto-language-cache must be a directory")
    if args.http_source:
        parsed = urlparse(args.http_source)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise QualifyError("--http-source must be an HTTP(S) URL")
        if parsed.username or parsed.password:
            raise QualifyError("credential-bearing source URLs are not supported")
    ffmpeg, ffprobe = _resolve_ffmpeg(args.ffmpeg_bin)
    media_import = _resolve_media_import(args.media_import)
    run_root.mkdir(parents=True, exist_ok=False)
    redactor = _build_secrets(
        run_root=run_root,
        model_cache=model_cache,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        public_wav=public_wav,
        media_import=media_import,
        optional_sources=[value for value in optional_sources if value is not None],
        auto_language_cache=args.auto_language_cache,
    )
    environment = _build_environment(
        ffmpeg_directory=ffmpeg.parent,
        model_cache=model_cache,
        run_root=run_root,
        timeout_seconds=timeout_seconds,
        offline=args.offline,
    )
    notes: list[str] = []
    if not cache_nonempty:
        notes.append("model_cache_empty_without_asr")
    if args.offline:
        notes.append("offline_mode")
    server: ThreadingHTTPServer | None = None
    thread: threading.Thread | None = None
    try:
        fixtures = _stage_fixtures(
            run_root,
            public_wav=public_wav,
            ffmpeg=ffmpeg,
            timeout_seconds=min(timeout_seconds, 300.0),
            redactor=redactor,
            notes=notes,
        )
        auto_warm = False
        if args.auto_language:
            auto_cache = run_root / "cache-auto_language"
            auto_cache.mkdir(parents=True, exist_ok=True)
            if args.auto_language_cache is not None:
                copied = _copy_whisper_cache(
                    args.auto_language_cache.expanduser().resolve(), auto_cache
                )
                auto_warm = copied > 0
                notes.append(
                    "auto_language_cache_warm"
                    if auto_warm
                    else "auto_language_cache_missing_whisper"
                )
            else:
                notes.append("auto_language_cache_route_only")
            if args.offline and not auto_warm:
                notes.append("auto_language_model_may_be_unavailable_offline")
        if args.http_source:
            http_url = args.http_source
            http_mode = "provided"
        else:
            http_directory = run_root / "http"
            http_directory.mkdir(parents=True, exist_ok=True)
            _write_text(http_directory / "text.txt", "Fixture HTTP text.\n")
            if not args.without_asr:
                shutil.copyfile(fixtures.wav, http_directory / "clip.wav")
            server, thread, http_url = _start_http_server(http_directory)
            http_mode = "localhost"
        routes = _build_routes(args, fixtures, http_url, http_mode, notes)
        selected = _parse_only(args.only)
        if selected:
            available = {route.name for route in routes}
            missing = sorted(selected - available)
            if missing:
                raise QualifyError(
                    "unknown or unavailable routes: " + ", ".join(missing)
                )
            routes = [route for route in routes if route.name in selected]
        if not routes:
            raise QualifyError("no routes selected")
        context = RunContext(
            media_import=media_import,
            run_root=run_root,
            model_cache=model_cache,
            environment=environment,
            timeout_seconds=timeout_seconds,
            redactor=redactor,
        )
        route_results = [_run_route_safe(route, context) for route in routes]
        asr_info = {
            "enabled": not args.without_asr,
            "provider": "gigaam",
            "model": "v3_e2e_rnnt",
            "device": "cpu",
            "frame_mode": "none",
            "model_cache": "shared_prewarmed" if cache_nonempty else "empty",
            "auto_language_case": bool(args.auto_language),
            "auto_language_cache_warm": auto_warm,
            "offline": bool(args.offline),
        }
        fixtures_info = {
            "video_codec": fixtures.video_codec,
            "generated_image_has_text": fixtures.image_has_text,
            "generated_pdf": fixtures.pdf.is_file(),
            "optional_inputs": {
                "pdf": args.pdf_source is not None,
                "image": args.image_source is not None,
                "legacy_office": args.legacy_office_source is not None,
            },
        }
        summary = _build_summary(
            route_results=route_results,
            notes=notes,
            asr_info=asr_info,
            fixtures_info=fixtures_info,
            http_mode=http_mode,
        )
    except BaseException:
        _stop_http_server(server, thread)
        if not args.keep_artifacts:
            _cleanup_artifacts(run_root)
        raise
    _stop_http_server(server, thread)
    cleanup_incomplete = [] if args.keep_artifacts else _cleanup_artifacts(run_root)
    summary["artifacts_kept"] = bool(args.keep_artifacts)
    summary["cleanup_incomplete"] = cleanup_incomplete
    if cleanup_incomplete:
        summary["warnings"] = list(
            dict.fromkeys([*summary["warnings"], "cleanup_incomplete"])
        )
    summary_path = run_root / "summary.json"
    _write_json(summary_path, summary)
    if args.summary_out is not None:
        destination = args.summary_out.expanduser().resolve()
        if destination != summary_path:
            _write_json(destination, summary)
    _print_json(summary)
    if summary["status"] == "pass":
        return 0
    if summary["status"] == "blocked":
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return run(args)
    except QualifyError as exc:
        print(f"qualify_windows: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("qualify_windows: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            f"qualify_windows: internal error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
