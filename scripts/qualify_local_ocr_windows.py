#!/usr/bin/env python3
"""Native Windows local-OCR qualification helper (Tesseract rus+eng).

Approved scope: ``.scratch/windows-office-ocr/spec.md`` item 2. The helper
generates small synthetic fixtures and verifies evidence from the real
``media-import`` executable and the real local ``ocr`` CLI:

- a bilingual (English + Russian) legible PNG;
- an image-only PDF rendered from a legible page image, with an explicit
  proof that the PDF has no text layer;
- a timed video with a static banner, per-scene change text and an audio
  track (a supplied public WAV for real ASR, or locally synthesized speech
  when a local TTS is available).

Evidence is checked from the manifest and generated Markdown, never from exit
codes alone:

- the OCR route is recorded as ``ocr`` and the manifest config names
  ``tesseract`` with ``rus+eng``; no vision/Paddle/external OCR endpoint is set;
- the expected English and Russian phrases are present exactly (after Unicode
  case folding, ``ё`` -> ``е`` and punctuation/whitespace normalization) and
  in the recorded order;
- the scanned PDF is proven text-layer free before import, so phrases in the
  output can only come from OCR of the rendered pixels;
- the video is probed for duration/audio, sampled at known scene midpoints and
  with Docling's own scene-change sampler, and the sampled frames are OCR'd
  locally; static phrases must appear in every checked frame and each frame
  must carry the phrases of the scene its timestamp falls into;
- validation is clean (or a warning without errors) and a ``--resume`` run is
  recorded as ``resumed`` with unchanged output hashes and unchanged OCR text.

No host access, no external OCR service and no system setting changes are made
by this helper. Tesseract and FFmpeg must be supplied on a process-local PATH
(``--tesseract-bin`` / ``--ffmpeg-bin``); nothing is installed. A passing run
is evidence for these synthetic fixtures on the host where it ran. It is not a
general OCR-accuracy claim, not an ASR-quality claim, and not a support or
release claim.

Privacy: the summary contains route/stage outcomes, check flags, dependency
codes, versions and redacted error hints. It never contains fixture paths,
file names, OCR text, audio content or host/user names. Generated artifacts
are removed unless ``--keep-artifacts`` is passed.

Exit codes:
  0  every selected route passed
  1  at least one route was blocked by a missing dependency
  2  at least one route failed for another reason
  3  invalid configuration, fixture or environment
  130 interrupted
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import unicodedata
import wave
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPT_VERSION = "0.1.0"
STAGES = ("inspect", "dry-run", "confirmed", "validate", "repeat")
FIXTURES_DIR_NAME = "ocr тест"
IMAGE_NAME = "bilingual-image.png"
PDF_NAME = "scanned-page.pdf"
PDF_PAGE_SOURCE_NAME = "scanned-page-source.png"
VIDEO_NAME = "timed-scenes.mp4"
E2E_VIDEO_NAME = "scenes-e2e.mp4"
PUBLIC_AUDIO_NAME = "speech.wav"
VIDEO_FPS = 10
SCENE_SECONDS = 6.0
SCENE_COUNT = 3
VIDEO_SECONDS = SCENE_SECONDS * SCENE_COUNT
OCR_ENGINE = "tesseract"
OCR_LANGUAGE = "rus+eng"
IMAGE_SIZE = (1600, 900)
PDF_PAGE_SIZE = (1600, 1000)
VIDEO_SIZE = (1280, 720)
HERE = Path(__file__).resolve().parent

IMAGE_LINES = (
    "English OCR fixture line one.",
    "Строка проверки русского текста.",
    "English OCR fixture line two.",
    "Вторая строка русского текста.",
)

PDF_LINES = (
    "Scanned page English marker alpha.",
    "Сканированная страница русский маркер.",
    "Scanned page English marker beta.",
    "Сканированная страница второй маркер.",
)

VIDEO_STATIC_LINES = (
    "Static video banner text",
    "Кадр видео статичный баннер",
)

VIDEO_SCENES = (
    ("Video scene one alpha.", "Кадр видео один альфа."),
    ("Video scene two beta.", "Кадр видео два бета."),
    ("Video scene three gamma.", "Кадр видео три гамма."),
)

# Production video sampling uses Docling's SimpleSceneChangeFrameSampler with
# cuts_per_minute=2.0, so the target interval is ~30 s. With 30 s scenes the
# sampler yields exactly one representative frame per scene; shorter or longer
# scenes make it select only a subset or add an extra frame. The E2E fixture
# therefore fixes 30 s scenes to test all three known scene phrases rather
# than "whatever subset was sampled".
E2E_SCENE_SECONDS = 30.0
E2E_SCENE_COUNT = 3
E2E_VIDEO_SECONDS = E2E_SCENE_SECONDS * E2E_SCENE_COUNT
E2E_CUTS_PER_MINUTE = 2.0
# GigaAM loads weights from a direct URL (not the Hugging Face hub cache), so
# the E2E route must prove the CPU cache is already warmed before it runs and
# must never trigger a download.
GIGAAM_CACHE_SUBDIR = "docling-gigaam"

LOCAL_OCR_BLOCKER_PATTERNS = (
    (
        re.compile(
            r"Failed loading language|Error opening data file|"
            r"(?:rus|eng)\.traineddata.*(?:not found|missing)|tessdata",
            re.IGNORECASE,
        ),
        "MISSING_OCR_LANGUAGE",
    ),
    (
        re.compile(
            r"No module named ['\"]?(?:scipy|docling)['\"]?|"
            r"video_frame_sampling",
            re.IGNORECASE,
        ),
        "MISSING_VIDEO_SAMPLER",
    ),
)
LOCAL_OCR_COMPONENTS = {
    "MISSING_OCR_LANGUAGE": "tesseract rus+eng language data",
    "MISSING_VIDEO_SAMPLER": "docling video frame sampler (scipy)",
}


def _load_harness() -> Any:
    spec = importlib.util.spec_from_file_location(
        "qualify_windows", HERE / "qualify_windows.py"
    )
    if spec is None or spec.loader is None:
        raise SystemExit("qualify_local_ocr_windows: qualify_windows.py not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["qualify_windows"] = module
    spec.loader.exec_module(module)
    return module


qual = _load_harness()
qual.BLOCKER_TEXT_PATTERNS = (*LOCAL_OCR_BLOCKER_PATTERNS, *qual.BLOCKER_TEXT_PATTERNS)
qual.CODE_COMPONENTS.update(LOCAL_OCR_COMPONENTS)


class OcrQualifyError(ValueError):
    """Raised for invalid qualification configuration or unusable fixtures."""


class OcrDependencyError(RuntimeError):
    """Raised when a local helper dependency is missing."""


@dataclass(frozen=True)
class Phrase:
    label: str
    text: str


IMAGE_PHRASES = tuple(
    Phrase(f"image_line_{index}", line) for index, line in enumerate(IMAGE_LINES, start=1)
)
PDF_PHRASES = tuple(
    Phrase(f"pdf_line_{index}", line) for index, line in enumerate(PDF_LINES, start=1)
)
VIDEO_STATIC_PHRASES = tuple(
    Phrase(f"video_static_{index}", line)
    for index, line in enumerate(VIDEO_STATIC_LINES, start=1)
)
VIDEO_SCENE_PHRASES = tuple(
    tuple(Phrase(f"video_scene_{scene}_line_{index}", line) for index, line in enumerate(lines, 1))
    for scene, lines in enumerate(VIDEO_SCENES)
)
# Default built-in synthetic speech text. It is Russian so GigaAM (Russian-only)
# can recognise it, and it deliberately contains the default expected phrases.
DEFAULT_SYNTHETIC_SPEECH_TEXT = (
    "Это проверка распознавания речи. Сцена один. Сцена два. Сцена три."
)
# Loose positive checks for the built-in synthetic ASR text. These apply only
# to the helper's own synthetic speech; a supplied public WAV requires explicit
# ``--speech-phrase`` values instead (see ``run``), so the check is never
# silently skipped or matched against unrelated audio.
E2E_SPEECH_PHRASES = (
    "проверка распознавания речи",
    "сцена",
)
E2E_SPEECH_PHRASE_OBJECTS = tuple(
    Phrase(f"speech_{index}", line) for index, line in enumerate(E2E_SPEECH_PHRASES, start=1)
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate bilingual synthetic fixtures and verify local Tesseract "
            "rus+eng OCR evidence (spec item 2) on native Windows."
        )
    )
    parser.add_argument(
        "--media-import",
        help="media-import executable, .py entry point, or command on PATH "
        "(required for image/PDF routes)",
    )
    parser.add_argument(
        "--run-root",
        type=Path,
        required=True,
        help="new run directory for staged fixtures and outputs",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        help=(
            "use pre-generated fixtures instead of generating them "
            f"(expects {IMAGE_NAME}, {PDF_NAME}, {PDF_PAGE_SOURCE_NAME}, {VIDEO_NAME})"
        ),
    )
    parser.add_argument(
        "--public-wav",
        type=Path,
        help=(
            "public speech WAV mixed into the generated video; allows a later "
            "real ASR run. Without it the helper synthesizes audio and records "
            "the exact source (TTS or tone), never claiming speech recognition."
        ),
    )
    parser.add_argument(
        "--speech-phrase",
        action="append",
        default=[],
        dest="speech_phrases",
        metavar="PHRASE",
        help=(
            "expected phrase(s) that real ASR of the supplied --public-wav must "
            "contain. Required (at least once) for video_e2e with --public-wav; "
            "repeatable or comma-separated. Never inferred and never silently "
            "skipped. Not used without --public-wav (built-in synthetic speech "
            "uses the default checks)."
        ),
    )
    parser.add_argument(
        "--font",
        type=Path,
        help="TrueType font that covers Latin and Cyrillic (auto-detected by default)",
    )
    parser.add_argument(
        "--tesseract-bin",
        type=Path,
        help="directory containing tesseract(.exe); prepended to the process PATH",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        type=Path,
        help="directory containing ffmpeg/ffprobe; prepended to the process PATH",
    )
    parser.add_argument(
        "--ocr-cli",
        help="local OCR CLI used for direct video-frame checks (default: ocr on PATH)",
    )
    parser.add_argument(
        "--gigaam-cache",
        type=Path,
        help=(
            "prewarmed GigaAM CPU model cache directory (video_e2e needs "
            f"<cache>/{GIGAAM_CACHE_SUBDIR}/v3_e2e_rnnt.ckpt and "
            "v3_e2e_rnnt_tokenizer.model). Never downloaded; an incomplete "
            "cache is a blocker."
        ),
    )
    parser.add_argument(
        "--video-e2e-language",
        default="ru",
        help="spoken language for the video_e2e GigaAM import (default ru)",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ROUTE",
        help=(
            "run only these routes: image, scanned_pdf, video, video_e2e "
            "(repeatable or comma-separated)"
        ),
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=900.0,
        help="bounded timeout for every stage command (default 900)",
    )
    parser.add_argument(
        "--keep-artifacts",
        action="store_true",
        help="keep generated fixtures, caches and corpora (may contain fixture text)",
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
        raise OcrQualifyError(f"{name} must be a positive number")
    return parsed


def _selected_routes(values: list[str]) -> set[str]:
    selected: set[str] = set()
    for value in values:
        selected.update(part.strip() for part in value.split(",") if part.strip())
    return selected


def _parse_speech_phrases(values: list[str]) -> tuple[Phrase, ...]:
    """Flatten ``--speech-phrase`` values (repeatable or comma-separated).

    Blank entries are ignored; duplicates are removed case-insensitively after
    the same normalization used for matching, so the reported set is stable.
    """

    phrases: list[str] = []
    seen: set[str] = set()
    for value in values:
        for part in value.split(","):
            text = part.strip()
            if not text:
                continue
            key = _normalize_text(text)
            if key in seen:
                continue
            seen.add(key)
            phrases.append(text)
    return tuple(
        Phrase(f"speech_{index}", text) for index, text in enumerate(phrases, start=1)
    )


def _validate_e2e_language(language: str) -> None:
    """Refuse a non-Russian language for built-in synthetic speech.

    The built-in synthetic text and its default checks are Russian, and GigaAM is
    Russian-only, so a non-Russian language without a supplied public WAV cannot
    be satisfied by the default audio.
    """

    base = (language or "").split("-", 1)[0].split("_", 1)[0].casefold()
    if base not in {"", "auto", "ru", "rus", "russian"}:
        raise OcrQualifyError(
            "built-in synthetic speech is Russian (GigaAM is Russian-only); for "
            f"--video-e2e-language {language!r} supply --public-wav and an "
            "expected --speech-phrase for that audio instead."
        )


def _validate_speech_phrases(
    selected: set[str],
    public_wav: Path | None,
    raw_phrases: list[str],
) -> tuple[Phrase, ...]:
    """Validate the expected public-speech phrases without weakening checks.

    - video_e2e + --public-wav requires at least one ``--speech-phrase``; the
      built-in synthetic phrases are never assumed for external audio.
    - ``--speech-phrase`` without --public-wav (or outside video_e2e) is an
      error, because it would describe audio the helper does not use.
    """

    phrases = _parse_speech_phrases(raw_phrases)
    if "video_e2e" not in selected:
        if phrases:
            raise OcrQualifyError(
                "--speech-phrase only applies to video_e2e with --public-wav"
            )
        return phrases
    if public_wav is not None:
        if not phrases:
            raise OcrQualifyError(
                "video_e2e with --public-wav requires at least one "
                "--speech-phrase expected in the real ASR transcript; the "
                "built-in synthetic-speech phrases are not assumed for "
                "external audio."
            )
        return phrases
    if phrases:
        raise OcrQualifyError(
            "--speech-phrase describes a supplied --public-wav; omit it for "
            "built-in synthetic speech, which uses the default checks."
        )
    return phrases


def _normalize_text(value: str) -> str:
    """Normalize OCR text for exact, punctuation-insensitive phrase checks."""

    text = unicodedata.normalize("NFKC", str(value)).casefold()
    text = text.replace("ё", "е")
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    text = text.replace("_", " ")
    return " ".join(text.split())


def _phrase_checks(text: str, phrases: tuple[Phrase, ...]) -> tuple[dict[str, bool], list[str]]:
    """Return exact normalized phrase and order checks for ``phrases``."""

    normalized = _normalize_text(text)
    positions: list[int] = []
    checks: dict[str, bool] = {"text_nonempty": bool(normalized)}
    reasons: list[str] = []
    for phrase in phrases:
        needle = _normalize_text(phrase.text)
        position = normalized.find(needle) if needle else -1
        checks[f"phrase:{phrase.label}"] = position >= 0
        positions.append(position)
        if position < 0:
            reasons.append(f"phrase_missing:{phrase.label}")
    ordered = bool(positions) and all(
        left >= 0 and right >= 0 and left < right
        for left, right in zip(positions, positions[1:], strict=False)
    )
    checks["phrase_order"] = (
        ordered if len(positions) > 1 else bool(positions and positions[0] >= 0)
    )
    if not checks["phrase_order"] and len(positions) > 1:
        reasons.append("phrase_order")
    return checks, reasons


@dataclass
class Evidence:
    checks: dict[str, bool] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def merge(self, other: Evidence) -> None:
        self.checks.update(other.checks)
        self.reasons.extend(other.reasons)
        self.diagnostics.extend(other.diagnostics)
        self.notes.extend(other.notes)

    def fail_missing(self) -> None:
        self.reasons.extend(
            f"check_failed:{name}" for name, value in self.checks.items() if not value
        )
        self.reasons = list(dict.fromkeys(self.reasons))


# ---------------------------------------------------------------------------
# Fixture generation


def _font_candidates(explicit: Path | None) -> list[Path]:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit.expanduser())
    env_font = os.environ.get("MEDIA_IMPORT_QUALIFY_FONT")
    if env_font:
        candidates.append(Path(env_font).expanduser())
    windows = os.environ.get("WINDIR")
    if windows:
        fonts = Path(windows) / "Fonts"
        candidates.extend(
            fonts / name
            for name in ("arial.ttf", "segoeui.ttf", "calibri.ttf", "tahoma.ttf")
        )
    candidates.extend(
        [
            Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
            Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
            Path("/System/Library/Fonts/Helvetica.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
            Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
        ]
    )
    seen: set[str] = set()
    unique: list[Path] = []
    for candidate in candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def _font_covers(font: Any, text: str) -> bool:
    for character in set(text):
        if character.isspace():
            continue
        try:
            mask = font.getmask(character)
        except Exception:
            return False
        if mask.getbbox() is None:
            return False
    return True


def _load_font(explicit: Path | None, size: int) -> tuple[Any, str]:
    from PIL import ImageFont

    for candidate in _font_candidates(explicit):
        if not candidate.is_file():
            continue
        try:
            font = ImageFont.truetype(str(candidate), size)
        except Exception:
            continue
        if _font_covers(font, "EnglishРусскийЖжЁё"):
            return font, candidate.name
    raise OcrQualifyError(
        "no Latin+Cyrillic TrueType font was found; pass --font PATH "
        "(for example C:/Windows/Fonts/arial.ttf)"
    )


def _render_page(
    lines: tuple[str, ...],
    *,
    size: tuple[int, int],
    font: Any,
    banner: tuple[str, str] | None = None,
    accent: tuple[int, int, int] = (32, 32, 32),
) -> Any:
    from PIL import Image, ImageDraw

    width, height = size
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    top = 70
    if banner is not None:
        draw.rectangle([0, 0, width, 76], fill=accent)
        english, russian = banner
        draw.text((48, 16), english, fill="white", font=font)
        draw.text((48, 96), russian, fill="black", font=font)
        top = 190
    y = top
    for line in lines:
        draw.text((80, y), line, fill="black", font=font)
        y += int(font.size * 2.3)
    return image


def _write_image_only_pdf(
    path: Path, rgb: bytes, width: int, height: int
) -> dict[str, Any]:
    """Write a one-page PDF whose only content is a full-page RGB image.

    The content stream contains a single image ``Do`` operator; there are no
    font resources and no text-showing operators. The returned dict records the
    structural facts the verifier re-derives from the file.
    """

    if len(rgb) != width * height * 3:
        raise OcrQualifyError("image payload size does not match width*height*3")
    compressed = zlib.compress(rgb, 9)
    content = (
        f"q\n{width} 0 0 {height} 0 0 cm\n/Im0 Do\nQ\n".encode("ascii")
    )
    image_header = (
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
        f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
        f"/Length {len(compressed)} >>"
    ).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /XObject << /Im0 5 0 R >> >> /Contents 4 0 R >>"
        ).encode("ascii"),
        b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n"
        + content
        + b"\nendstream",
        image_header + b"\nstream\n" + compressed + b"\nendstream",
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
    return {
        "width": width,
        "height": height,
        "content_operators": ["q", "cm", "Do", "Q"],
        "font_objects": 0,
        "text_operators": 0,
    }


def _pdf_objects(data: bytes) -> list[bytes]:
    return re.findall(rb"(?ms)\d+\s+0\s+obj\r?\n(.*?)\r?\nendobj", data)


def _pdf_structure_check(data: bytes) -> dict[str, bool]:
    """Detect fonts/text operators in object dictionaries and content streams."""

    objects = _pdf_objects(data)
    font_objects = 0
    text_operators = 0
    image_objects = 0
    for body in objects:
        header, _, payload = body.partition(b"stream")
        if b"/Font" in header or b"/Subtype /Type0" in header or b"/BaseFont" in header:
            font_objects += 1
        if b"/Subtype /Image" in header:
            image_objects += 1
            continue
        if payload and re.search(rb"(?<![A-Za-z])(?:BT|ET|Tj|TJ|Tf)(?![A-Za-z])", payload):
            text_operators += 1
    return {
        "pdf_header": data.startswith(b"%PDF-"),
        "pdf_font_free": font_objects == 0,
        "pdf_text_operator_free": text_operators == 0,
        "pdf_has_image": image_objects >= 1,
        "pdf_font_object_count": font_objects == 0,
        "pdf_text_operator_count": text_operators == 0,
    }


def _pdf_text_layer_report(path: Path) -> dict[str, Any]:
    """Prove (or detect) a text layer using independent local extractors.

    A route only treats "no text layer" as proven when a real text extractor
    ran and returned empty text. The structural scan (no font objects, no
    text-showing operators) is recorded separately; it can detect a layer but
    is never reported as an extractor proof.
    """

    data = path.read_bytes()
    structural = _pdf_structure_check(data)
    extracted: list[dict[str, Any]] = []
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]

        document = pdfium.PdfDocument(str(path))
        text = "".join(
            page.get_textpage().get_text_range() for page in document
        )
        document.close()
        extracted.append({"tool": "pypdfium2", "text": text})
    except Exception as exc:  # pragma: no cover - defensive on odd builds
        extracted.append({"tool": "pypdfium2", "error": type(exc).__name__})
    try:
        import fitz  # type: ignore[import-not-found]

        document = fitz.open(str(path))
        text = "".join(page.get_text() for page in document)
        document.close()
        extracted.append({"tool": "pymupdf", "text": text})
    except Exception as exc:  # pragma: no cover - defensive on odd builds
        extracted.append({"tool": "pymupdf", "error": type(exc).__name__})
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        completed = subprocess.run(
            [pdftotext, str(path), "-"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if completed.returncode == 0:
            extracted.append(
                {
                    "tool": "pdftotext",
                    "text": completed.stdout.decode("utf-8", "replace"),
                }
            )
        else:
            extracted.append({"tool": "pdftotext", "error": f"exit {completed.returncode}"})
    successful = [item for item in extracted if "text" in item]
    if successful:
        status = (
            "absent"
            if all(not str(item["text"]).strip() for item in successful)
            else "present"
        )
        method = ",".join(sorted(str(item["tool"]) for item in successful))
        proven = status == "absent"
    else:
        status = "absent" if structural["pdf_text_operator_free"] else "present"
        method = "structure"
        proven = False
    return {
        "status": status,
        "method": method,
        "proven": proven,
        "extractors": [
            {
                "tool": item["tool"],
                "chars": len(str(item.get("text", ""))),
                **({"error": item["error"]} if "error" in item else {}),
            }
            for item in extracted
        ],
        "structure": {
            key: value
            for key, value in structural.items()
            if isinstance(value, bool)
        },
    }


def _say_voice_for_language(language: str) -> str | None:
    """Return a macOS ``say`` voice name matching ``language`` (e.g. ru)."""

    base = (language or "").split("-", 1)[0].split("_", 1)[0].casefold()
    if not base or base == "auto":
        return None
    try:
        completed = subprocess.run(
            ["say", "-v", "?"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in completed.stdout.splitlines():
        # e.g. "Milena              ru_RU    # Здравствуйте!"
        parts = line.split()
        if len(parts) < 2:
            continue
        # Locate the locale token (``xx_YY`` or ``xx-YY``).
        locale = ""
        for token in parts:
            if ("_" in token or "-" in token) and token[:2].casefold() == base:
                locale = token
                break
        if locale and locale.replace("-", "_").split("_", 1)[0].casefold() == base:
            name = " ".join(parts[: parts.index(locale)])
            if name:
                return name
    return None


def _synthesize_speech(
    text: str, destination: Path, *, language: str = "ru"
) -> tuple[str, str | None]:
    """Create local synthetic speech when a TTS engine exists.

    Returns ``(engine, intermediate_path)``. The voice is chosen to match
    ``language`` so a Russian transcript is actually Russian (macOS ``say`` and
    ``espeak`` otherwise default to English). No network or external service is
    used. When no engine is available the caller falls back to a tone track and
    records that fact instead of claiming speech.
    """

    base = (language or "").split("-", 1)[0].split("_", 1)[0].casefold()
    culture = {"ru": "ru-RU"}.get(base, base)

    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell:
        safe_destination = str(destination).replace("'", "''")
        safe_text = text.replace("'", "''")
        safe_culture = culture.replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like "
            f"'{safe_culture}*' -or $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq '{base}' }} "
            "| Select-Object -First 1; "
            "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
            f"$s.SetOutputToWaveFile('{safe_destination}'); "
            f"$s.Speak('{safe_text}'); "
            "$s.Dispose()"
        )
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        if completed.returncode == 0 and destination.is_file() and destination.stat().st_size > 44:
            return "system_speech", None
    say = shutil.which("say")
    if say:
        aiff = destination.with_suffix(".aiff")
        command = [say]
        voice = _say_voice_for_language(language)
        if voice:
            command.extend(["-v", voice])
        command.extend(["-o", str(aiff), text])
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        if completed.returncode == 0 and aiff.is_file() and aiff.stat().st_size > 44:
            return "say", str(aiff)
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if espeak:
        command = [espeak]
        if base:
            command.extend(["-v", base])
        command.extend(["-w", str(destination), text])
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        if completed.returncode == 0 and destination.is_file() and destination.stat().st_size > 44:
            return "espeak", None
    return "", None


def _write_tone_wav(path: Path, seconds: float) -> None:
    rate = 16000
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = bytearray()
        for index in range(int(rate * seconds)):
            value = 0.10 * math.sin(2 * math.pi * 220.0 * index / rate)
            frames.extend(struct.pack("<h", int(max(-1.0, min(1.0, value)) * 32767)))
        handle.writeframes(bytes(frames))


def _run_tool(
    command: list[str], *, timeout: float, redactor: Any
) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OcrQualifyError(f"local helper command timed out: {Path(command[0]).name}") from exc
    if completed.returncode != 0:
        detail = redactor((completed.stderr or completed.stdout or "").strip()[-500:])
        raise OcrQualifyError(
            f"local helper command failed ({Path(command[0]).name}): {detail}"
        )
    return completed


def _prepare_audio(
    run_root: Path,
    fixtures_dir: Path,
    *,
    public_wav: Path | None,
    ffmpeg: Path,
    timeout: float,
    redactor: Any,
    seconds: float = VIDEO_SECONDS,
    require_speech: bool = False,
    speech_text: str = DEFAULT_SYNTHETIC_SPEECH_TEXT,
    language: str = "ru",
) -> tuple[Path, str]:
    """Return a staged audio track plus an honest source label."""

    destination = fixtures_dir / PUBLIC_AUDIO_NAME
    if public_wav is not None:
        if not public_wav.is_file():
            raise OcrQualifyError("--public-wav must be an existing file")
        _run_tool(
            [
                str(ffmpeg),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(public_wav),
                "-t",
                f"{seconds:.3f}",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(destination),
            ],
            timeout=timeout,
            redactor=redactor,
        )
        return destination, "public_wav"

    engine, intermediate = _synthesize_speech(speech_text, destination, language=language)
    if engine:
        source = Path(intermediate) if intermediate else destination
        normalized = fixtures_dir / PUBLIC_AUDIO_NAME
        _run_tool(
            [
                str(ffmpeg),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(source),
                "-t",
                f"{seconds:.3f}",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(normalized),
            ],
            timeout=timeout,
            redactor=redactor,
        )
        if source != normalized:
            source.unlink(missing_ok=True)
        return normalized, f"local_tts:{engine}"

    if require_speech:
        raise OcrQualifyError(
            "video_e2e requires speech audio: pass --public-wav (no local TTS "
            "engine was found, and a tone track cannot exercise ASR)"
        )
    _write_tone_wav(destination, seconds)
    return destination, "synthetic_tone"


def _generate_video(
    ffmpeg: Path,
    scene_paths: list[Path],
    audio: Path,
    destination: Path,
    *,
    timeout: float,
    redactor: Any,
    scene_seconds: float = SCENE_SECONDS,
) -> str:
    inputs: list[str] = []
    for scene in scene_paths:
        inputs.extend(
            [
                "-loop",
                "1",
                "-framerate",
                str(VIDEO_FPS),
                "-t",
                f"{scene_seconds:.3f}",
                "-i",
                str(scene),
            ]
        )
    inputs.extend(["-i", str(audio)])
    concat = "".join(f"[{index}:v]" for index in range(len(scene_paths)))
    filter_graph = (
        f"{concat}concat=n={len(scene_paths)}:v=1:a=0,"
        f"fps={VIDEO_FPS},format=yuv420p[v]"
    )
    common = [
        "-filter_complex",
        filter_graph,
        "-map",
        "[v]",
        "-map",
        f"{len(scene_paths)}:a",
        "-t",
        f"{scene_seconds * len(scene_paths):.3f}",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-threads",
        "1",
        str(destination),
    ]
    try:
        _run_tool(
            [
                str(ffmpeg),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *inputs,
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                *common,
            ],
            timeout=timeout,
            redactor=redactor,
        )
        return "libx264"
    except OcrQualifyError:
        destination.unlink(missing_ok=True)
        _run_tool(
            [
                str(ffmpeg),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *inputs,
                "-c:v",
                "mpeg4",
                "-q:v",
                "5",
                *common,
            ],
            timeout=timeout,
            redactor=redactor,
        )
        return "mpeg4"


def _generate_e2e_video(
    directory: Path,
    *,
    public_wav: Path | None,
    ffmpeg: Path,
    timeout: float,
    redactor: Any,
    font_path: Path | None,
    notes: list[str],
    language: str = "ru",
) -> tuple[Path, str, str]:
    """Build the 30 s-scene E2E video with real or synthesized speech.

    Returns ``(video_path, audio_source, codec)``. The production sampler uses
    ``cuts_per_minute=2.0`` (~30 s target), so 30 s scenes give exactly one
    representative frame per scene.
    """

    scene_paths: list[Path] = []
    video_font, _ = _load_font(font_path, 40)
    for index, (english, russian) in enumerate(VIDEO_SCENES):
        accent = ((30, 30, 30), (190, 40, 40), (30, 120, 200))[index]
        scene = _render_page(
            (english, russian),
            size=VIDEO_SIZE,
            font=video_font,
            banner=VIDEO_STATIC_LINES,
            accent=accent,
        )
        scene_path = directory / f"e2e-scene-{index + 1}.png"
        scene.save(scene_path, format="PNG")
        scene_paths.append(scene_path)
    audio, audio_source = _prepare_audio(
        directory.parent,
        directory,
        public_wav=public_wav,
        ffmpeg=ffmpeg,
        timeout=timeout,
        redactor=redactor,
        seconds=E2E_VIDEO_SECONDS,
        require_speech=True,
        speech_text=DEFAULT_SYNTHETIC_SPEECH_TEXT,
        language=language,
    )
    if audio_source == "public_wav":
        notes.append("e2e_audio_public_wav")
    elif audio_source.startswith("local_tts"):
        notes.append("e2e_audio_local_tts_default_checks")
    video_path = directory / E2E_VIDEO_NAME
    codec = _generate_video(
        ffmpeg,
        scene_paths,
        audio,
        video_path,
        timeout=timeout,
        redactor=redactor,
        scene_seconds=E2E_SCENE_SECONDS,
    )
    if codec != "libx264":
        notes.append("e2e_video_codec_fallback_mpeg4")
    return video_path, audio_source, codec


@dataclass
class FixtureSet:
    directory: Path
    image: Path
    pdf: Path
    pdf_source: Path
    video: Path | None
    audio: Path | None
    audio_source: str
    video_codec: str
    font_name: str
    pdf_text_layer: dict[str, Any]
    generated: bool
    notes: list[str] = field(default_factory=list)
    # The E2E video is a distinct 30 s-scene fixture so the production scene
    # sampler selects exactly one frame per scene.
    e2e_video: Path | None = None
    e2e_audio_source: str = "not_generated"
    e2e_video_codec: str = "not_generated"


def generate_fixtures(
    run_root: Path,
    *,
    public_wav: Path | None,
    font_path: Path | None,
    ffmpeg: Path | None,
    timeout: float,
    redactor: Any,
    include_video: bool = True,
    include_e2e_video: bool = False,
    e2e_language: str = "ru",
) -> FixtureSet:
    directory = run_root / FIXTURES_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    image_font, image_font_name = _load_font(font_path, 52)
    image = _render_page(IMAGE_LINES, size=IMAGE_SIZE, font=image_font)
    image_class = type(image)
    image_path = directory / IMAGE_NAME
    image_class.save(image, image_path, format="PNG")

    pdf_font, pdf_font_name = _load_font(font_path, 50)
    pdf_page = _render_page(PDF_LINES, size=PDF_PAGE_SIZE, font=pdf_font)
    pdf_source = directory / PDF_PAGE_SOURCE_NAME
    image_class.save(pdf_page, pdf_source, format="PNG")
    pdf_path = directory / PDF_NAME
    _write_image_only_pdf(
        pdf_path,
        pdf_page.convert("RGB").tobytes(),
        PDF_PAGE_SIZE[0],
        PDF_PAGE_SIZE[1],
    )
    pdf_text_layer = _pdf_text_layer_report(pdf_path)
    if pdf_text_layer["status"] != "absent":
        raise OcrQualifyError("generated scanned PDF unexpectedly contains a text layer")
    if not pdf_text_layer["proven"]:
        notes.append("pdf_text_layer_structural_only")

    if not include_video and not include_e2e_video:
        return FixtureSet(
            directory=directory,
            image=image_path,
            pdf=pdf_path,
            pdf_source=pdf_source,
            video=None,
            audio=None,
            audio_source="not_generated",
            video_codec="not_generated",
            font_name=image_font_name or pdf_font_name,
            pdf_text_layer=pdf_text_layer,
            generated=True,
            notes=notes,
        )
    if ffmpeg is None:
        raise OcrDependencyError(
            "video fixture generation needs ffmpeg/ffprobe from --ffmpeg-bin or PATH"
        )
    if not include_video:
        only_e2e_video, only_e2e_audio_source, only_e2e_codec = _generate_e2e_video(
            directory,
            public_wav=public_wav,
            ffmpeg=ffmpeg,
            timeout=timeout,
            redactor=redactor,
            font_path=font_path,
            notes=notes,
            language=e2e_language,
        )
        return FixtureSet(
            directory=directory,
            image=image_path,
            pdf=pdf_path,
            pdf_source=pdf_source,
            video=None,
            audio=None,
            audio_source="not_generated",
            video_codec="not_generated",
            font_name=image_font_name or pdf_font_name,
            pdf_text_layer=pdf_text_layer,
            generated=True,
            notes=notes,
            e2e_video=only_e2e_video,
            e2e_audio_source=only_e2e_audio_source,
            e2e_video_codec=only_e2e_codec,
        )
    scene_paths: list[Path] = []
    video_font, video_font_name = _load_font(font_path, 40)
    for index, (english, russian) in enumerate(VIDEO_SCENES):
        accent = ((30, 30, 30), (190, 40, 40), (30, 120, 200))[index]
        scene = _render_page(
            (english, russian),
            size=VIDEO_SIZE,
            font=video_font,
            banner=VIDEO_STATIC_LINES,
            accent=accent,
        )
        scene_path = directory / f"scene-{index + 1}.png"
        image_class.save(scene, scene_path, format="PNG")
        scene_paths.append(scene_path)
    audio, audio_source = _prepare_audio(
        run_root,
        directory,
        public_wav=public_wav,
        ffmpeg=ffmpeg,
        timeout=timeout,
        redactor=redactor,
    )
    if audio_source == "synthetic_tone":
        notes.append("video_audio_synthetic_tone_no_speech")
    video_path = directory / VIDEO_NAME
    video_codec = _generate_video(
        ffmpeg, scene_paths, audio, video_path, timeout=timeout, redactor=redactor
    )
    if video_codec != "libx264":
        notes.append("video_codec_fallback_mpeg4")
    e2e_video: Path | None = None
    e2e_audio_source = "not_generated"
    e2e_video_codec = "not_generated"
    if include_e2e_video:
        e2e_video, e2e_audio_source, e2e_video_codec = _generate_e2e_video(
            directory,
            public_wav=public_wav,
            ffmpeg=ffmpeg,
            timeout=timeout,
            redactor=redactor,
            font_path=font_path,
            notes=notes,
            language=e2e_language,
        )
    return FixtureSet(
        directory=directory,
        image=image_path,
        pdf=pdf_path,
        pdf_source=pdf_source,
        video=video_path,
        audio=audio,
        audio_source=audio_source,
        video_codec=video_codec,
        font_name=image_font_name or pdf_font_name or video_font_name,
        pdf_text_layer=pdf_text_layer,
        generated=True,
        notes=notes,
        e2e_video=e2e_video,
        e2e_audio_source=e2e_audio_source,
        e2e_video_codec=e2e_video_codec,
    )


def stage_fixtures(
    run_root: Path,
    fixtures_dir: Path | None,
    *,
    public_wav: Path | None,
    font_path: Path | None,
    ffmpeg: Path | None,
    timeout: float,
    redactor: Any,
    notes: list[str],
    include_video: bool = True,
    include_e2e_video: bool = False,
    e2e_language: str = "ru",
) -> FixtureSet:
    if fixtures_dir is None:
        fixtures = generate_fixtures(
            run_root,
            public_wav=public_wav,
            font_path=font_path,
            ffmpeg=ffmpeg,
            timeout=timeout,
            redactor=redactor,
            include_video=include_video,
            include_e2e_video=include_e2e_video,
            e2e_language=e2e_language,
        )
        notes.append("fixtures_generated")
        notes.extend(fixtures.notes)
        return fixtures

    directory = fixtures_dir.expanduser().resolve()
    if not directory.is_dir():
        raise OcrQualifyError("--fixtures-dir must be a directory")
    expected = {
        "image": directory / IMAGE_NAME,
        "pdf": directory / PDF_NAME,
        "pdf_source": directory / PDF_PAGE_SOURCE_NAME,
    }
    if include_video:
        expected["video"] = directory / VIDEO_NAME
    if include_e2e_video:
        expected["e2e_video"] = directory / E2E_VIDEO_NAME
    for label, path in expected.items():
        if not path.is_file():
            raise OcrQualifyError(f"missing pre-generated fixture: {label}")
    pdf_text_layer = _pdf_text_layer_report(expected["pdf"])
    if pdf_text_layer["status"] != "absent":
        raise OcrQualifyError("pre-generated scanned PDF contains a text layer")
    notes.append("fixtures_provided")
    return FixtureSet(
        directory=directory,
        image=expected["image"],
        pdf=expected["pdf"],
        pdf_source=expected["pdf_source"],
        video=expected.get("video"),
        audio=(directory / PUBLIC_AUDIO_NAME) if include_video else None,
        audio_source="provided_fixture" if include_video else "not_generated",
        video_codec="provided",
        font_name="provided",
        pdf_text_layer=pdf_text_layer,
        generated=False,
        e2e_video=expected.get("e2e_video"),
        e2e_audio_source="provided_fixture" if include_e2e_video else "not_generated",
        e2e_video_codec="provided" if include_e2e_video else "not_generated",
    )


# ---------------------------------------------------------------------------
# Local OCR and video checks


def _resolve_ocr_cli(
    value: str | None, media_import: tuple[str, ...] | None = None
) -> Path:
    if value:
        path = Path(value).expanduser()
        if path.is_file():
            return path.resolve()
        found = shutil.which(value)
        if found:
            return Path(found).resolve()
        raise OcrQualifyError("--ocr-cli was not found")
    if media_import is not None:
        executable = Path(media_import[0])
        if executable.is_file():
            sibling = executable.parent / ("ocr.exe" if os.name == "nt" else "ocr")
            if sibling.is_file():
                return sibling.resolve()
    found = shutil.which("ocr")
    if not found:
        raise OcrDependencyError("the local ocr CLI was not found on PATH")
    return Path(found).resolve()


def _ocr_text(
    ocr_cli: Path, image: Path, *, timeout: float, redactor: Any
) -> str:
    completed = _run_tool(
        [
            str(ocr_cli),
            str(image),
            "--engine",
            OCR_ENGINE,
            "--lang",
            OCR_LANGUAGE,
            "--format",
            "txt",
        ],
        timeout=timeout,
        redactor=redactor,
    )
    return completed.stdout


def _probe_video(ffprobe: Path, path: Path, *, timeout: float, redactor: Any) -> dict[str, Any]:
    completed = _run_tool(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        timeout=timeout,
        redactor=redactor,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise OcrQualifyError("ffprobe returned invalid JSON") from exc
    streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    return {
        "duration": float(payload.get("format", {}).get("duration") or 0.0),
        "streams": streams,
        "has_video": any(stream.get("codec_type") == "video" for stream in streams),
        "has_audio": any(stream.get("codec_type") == "audio" for stream in streams),
    }


def _extract_frame(
    ffmpeg: Path, video: Path, timestamp: float, destination: Path, *, timeout: float, redactor: Any
) -> Path:
    _run_tool(
        [
            str(ffmpeg),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{timestamp:.3f}",
            "-i",
            str(video),
            "-frames:v",
            "1",
            str(destination),
        ],
        timeout=timeout,
        redactor=redactor,
    )
    if not destination.is_file():
        raise OcrQualifyError("ffmpeg produced no sampled video frame")
    return destination


def _sample_scene_frames(
    video: Path, destination: Path, *, timeout: float, redactor: Any
) -> list[tuple[float, Path]]:
    try:
        from docling.utils.video_frame_sampling import SimpleSceneChangeFrameSampler
    except Exception as exc:
        raise OcrDependencyError(
            "Docling scene-change sampler is unavailable (docling and scipy are required)"
        ) from exc
    sampler = SimpleSceneChangeFrameSampler(
        cuts_per_minute=2.0,
        min_scene_duration_seconds=2.0,
        max_frames=40,
        smooth_window=2,
        probe_fps=1.0,
    )
    frames = sampler.sample(video)
    destination.mkdir(parents=True, exist_ok=True)
    saved: list[tuple[float, Path]] = []
    for index, frame in enumerate(frames):
        path = destination / f"sampled-{index}-{frame.timestamp:.3f}.png"
        frame.image.save(path, format="PNG")
        saved.append((float(frame.timestamp), path))
    return saved


def _scene_index(timestamp: float) -> int:
    index = int(timestamp // SCENE_SECONDS)
    return max(0, min(SCENE_COUNT - 1, index))


def _video_frame_evidence(
    *,
    frames: list[tuple[float, str]],
    duration: float,
    video_probe: dict[str, Any],
    sampler_frames: list[tuple[float, str]],
) -> Evidence:
    evidence = Evidence()
    evidence.checks["video_duration_ok"] = duration >= VIDEO_SECONDS - 0.5
    evidence.checks["video_has_video"] = bool(video_probe["has_video"])
    evidence.checks["video_has_audio"] = bool(video_probe["has_audio"])

    timestamps = [timestamp for timestamp, _ in frames]
    evidence.checks["video_frames_present"] = len(frames) >= SCENE_COUNT
    evidence.checks["video_frames_timed"] = (
        bool(timestamps)
        and all(0 <= timestamp <= duration + 0.25 for timestamp in timestamps)
        and timestamps == sorted(timestamps)
    )
    expected_static = tuple(
        Phrase(f"static_{fingerprint}", phrase.text)
        for fingerprint, phrase in enumerate(VIDEO_STATIC_PHRASES, start=1)
    )
    static_checks: list[dict[str, bool]] = []
    scene_checks: list[dict[str, bool]] = []
    for timestamp, text in frames:
        scene = _scene_index(timestamp)
        static_result, _ = _phrase_checks(text, expected_static)
        scene_result, _ = _phrase_checks(text, VIDEO_SCENE_PHRASES[scene])
        static_checks.append(static_result)
        scene_checks.append(scene_result)
    evidence.checks["video_static_phrases_every_frame"] = bool(static_checks) and all(
        all(value for name, value in checks.items() if name.startswith("phrase:"))
        for checks in static_checks
    )
    evidence.checks["video_scene_phrases_match_time"] = bool(scene_checks) and all(
        all(value for name, value in checks.items() if name.startswith("phrase:"))
        for checks in scene_checks
    )
    all_scene_text = "\n".join(text for _, text in frames)
    evidence.checks["video_scene_phrases_present"] = all(
        all(
            _phrase_checks(all_scene_text, (phrase,))[0][f"phrase:{phrase.label}"]
            for phrase in scene
        )
        for scene in VIDEO_SCENE_PHRASES
    )
    evidence.checks["video_sampler_frames_present"] = bool(sampler_frames)
    sampler_checks: list[dict[str, bool]] = []
    for timestamp, text in sampler_frames:
        checks, _ = _phrase_checks(
            text,
            (
                *expected_static,
                *VIDEO_SCENE_PHRASES[_scene_index(timestamp)],
            ),
        )
        sampler_checks.append(checks)
    evidence.checks["video_sampler_static_and_scene"] = bool(sampler_checks) and all(
        all(checks.values()) for checks in sampler_checks
    )
    evidence.checks["video_sampler_timed"] = bool(sampler_frames) and all(
        0 <= timestamp <= duration + 0.25 for timestamp, _ in sampler_frames
    )
    # A combined order check across all scene-specific expected phrases that
    # were actually seen keeps the check meaningful even when the sampler picks
    # only some scenes.
    seen = [
        phrase
        for scene in VIDEO_SCENE_PHRASES
        for phrase in scene
        if phrase.text
        and _phrase_checks(all_scene_text, (phrase,))[0][f"phrase:{phrase.label}"]
    ]
    if seen:
        _, order_reasons = _phrase_checks(all_scene_text, tuple(seen))
        evidence.checks["video_scene_order"] = "phrase_order" not in order_reasons
    else:
        evidence.checks["video_scene_order"] = False
    evidence.checks["video_expected_phrase_count"] = bool(expected_static) and all(
        bool(scene) for scene in VIDEO_SCENE_PHRASES
    )
    evidence.fail_missing()
    return evidence


def _video_signature(
    frames: list[tuple[float, str]]
) -> tuple[tuple[float, str], ...]:
    return tuple((round(timestamp, 3), _normalize_text(text)) for timestamp, text in frames)


# ---------------------------------------------------------------------------
# media-import evidence


@dataclass(frozen=True)
class ImportRouteSpec:
    name: str
    source: Path
    fixture: str
    phrases: tuple[Phrase, ...]
    is_pdf: bool = False


@dataclass
class RouteState:
    output_hash: str | None = None
    video_signature: tuple[tuple[float, str], ...] | None = None


@dataclass(frozen=True)
class RunContext:
    media_import: tuple[str, ...] | None
    run_root: Path
    environment: dict[str, str]
    timeout_seconds: float
    redactor: Any
    ocr_cli: Path | None
    ffmpeg: Path | None
    ffprobe: Path | None
    fixtures: FixtureSet


@dataclass
class E2EState:
    output_hash: str | None = None


@dataclass(frozen=True)
class E2EContext:
    media_import: tuple[str, ...] | None
    run_root: Path
    environment: dict[str, str]
    timeout_seconds: float
    redactor: Any
    fixtures: FixtureSet
    gigaam_cache: Path
    language: str
    # Expected phrases for the supplied public speech. When empty, the default
    # synthetic-speech checks apply (only valid for built-in TTS audio).
    speech_phrases: tuple[Phrase, ...] = ()


def _command(spec: ImportRouteSpec, stage: str, context: RunContext) -> list[str]:
    if context.media_import is None:
        raise OcrQualifyError("image/PDF routes require --media-import")
    base = [
        str(spec.source),
        "--output-dir",
        str(context.run_root / f"corpus-{spec.name}"),
        "--cache-dir",
        str(context.run_root / f"cache-{spec.name}"),
        "--asr-profile",
        "off",
        "--json",
        "--ocr-language",
        OCR_LANGUAGE,
        "--frame-mode",
        "none",
    ]
    if stage == "inspect":
        return [*context.media_import, "inspect", *base]
    if stage == "dry-run":
        return [*context.media_import, "import", *base, "--dry-run"]
    if stage == "confirmed":
        return [*context.media_import, "import", *base, "--confirmed"]
    if stage == "validate":
        return [
            *context.media_import,
            "validate",
            "--output-dir",
            str(context.run_root / f"corpus-{spec.name}"),
            "--json",
        ]
    if stage == "repeat":
        return [*context.media_import, "import", *base, "--confirmed", "--resume"]
    raise ValueError(f"unknown stage: {stage}")


def _inspect_checks(
    spec: ImportRouteSpec,
    stage: str,
    payload: dict[str, Any] | None,
    redactor: Any,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]]]:
    route = qual.Route(
        spec.name,
        str(spec.source),
        spec.fixture,
        "document",
        "document",
        expected_name=spec.source.name,
    )
    checks, reasons, diagnostics = qual._inspect_checks(route, stage, payload, redactor)
    if payload is not None:
        items = payload.get("items")
        if not isinstance(items, list):
            items = []
        checks["fixture_listed"] = any(
            isinstance(item, dict)
            and Path(str(item.get("source_path") or "")).name == spec.source.name
            and item.get("kind") == "document"
            for item in items
        )
        blocked_codes = {
            "MISSING_OCR_CLI",
            "MISSING_OCR_BINARY",
            "MISSING_FRAME_OCR_ENGINE",
            "MISSING_OCR_PACKAGE",
            "MISSING_OCR_LANGUAGE",
            "OCR_PAGEWISE_UNSUPPORTED",
        }
        checks["ocr_requirements_clear"] = not any(
            item.get("code") in blocked_codes
            for item in diagnostics
            if isinstance(item, dict)
        )
        if spec.is_pdf:
            preflight = payload.get("pdf_preflight", {})
            checks["pdf_preflight_unlocked"] = not isinstance(preflight, dict) or all(
                not isinstance(value, dict)
                or value.get("status") != "password-required"
                for value in preflight.values()
            )
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics


def _manifest_evidence(
    spec: ImportRouteSpec,
    stage: str,
    context: RunContext,
    previous: RouteState | None,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]], list[str], RouteState | None]:
    route = qual.Route(
        spec.name,
        str(spec.source),
        spec.fixture,
        "document",
        "document",
        expected_name=spec.source.name,
    )
    checks, reasons, diagnostics, actual_hash = qual._manifest_checks(
        route,
        "repeat" if stage == "repeat" else stage,
        context.run_root / f"corpus-{spec.name}",
        previous.output_hash if previous else None,
        context.redactor,
    )
    notes: list[str] = []
    # qual accepts the Docling route too; item 2 must prove the OCR route.
    checks["ocr_route"] = False
    checks["ocr_engine_tesseract"] = False
    checks["ocr_language_bilingual"] = False
    checks["no_external_ocr_config"] = False
    checks["pdf_text_layer_absent"] = not spec.is_pdf or bool(
        context.fixtures.pdf_text_layer["status"] == "absent"
    )
    checks["pdf_text_layer_proven"] = not spec.is_pdf or bool(
        context.fixtures.pdf_text_layer["proven"]
    )
    checks["fixture_phrases_not_in_source"] = True
    output_root = context.run_root / f"corpus-{spec.name}"
    manifest_path = output_root / "manifest.json"
    item: dict[str, Any] | None = None
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
        if isinstance(manifest, dict):
            config = manifest.get("config")
            if isinstance(config, dict):
                checks["ocr_engine_tesseract"] = str(
                    config.get("ocr_document_engine") or ""
                ).casefold() == OCR_ENGINE
                checks["ocr_language_bilingual"] = "rus" in str(
                    config.get("ocr_language") or ""
                ) and "eng" in str(config.get("ocr_language") or "")
                external = any(
                    str(config.get(key) or "").strip()
                    for key in (
                        "vision_api_url",
                        "vision_api_key",
                        "vision_model",
                        "paddle_vl_server_url",
                        "paddle_vl_model",
                    )
                )
                checks["no_external_ocr_config"] = not external
            items = manifest.get("items")
            if isinstance(items, list):
                item = qual._find_item(items, route)
    if item is not None:
        checks["ocr_route"] = item.get("conversion_route") == "ocr"
        if item.get("conversion_route") != "ocr":
            notes.append(f"fallback_route_{item.get('conversion_route')}")
        if stage == "repeat":
            checks["resume_resumed"] = item.get("resumed") is True
            checks["resume_output_unchanged"] = bool(
                previous and previous.output_hash and actual_hash == previous.output_hash
            )
            if item.get("resumed") is not True:
                notes.append("resume_not_recorded")
        raw_output = str(item.get("output_path") or "")
        if raw_output:
            artifact = (output_root / raw_output).resolve()
            if artifact.is_relative_to(output_root.resolve()) and artifact.is_file():
                content = artifact.read_text(encoding="utf-8", errors="replace")
                body = qual.FRONTMATTER.sub("", content, count=1)
                phrase_checks, phrase_reasons = _phrase_checks(body, spec.phrases)
                checks.update(phrase_checks)
                reasons.extend(phrase_reasons)
                if stage == "repeat":
                    checks["resume_phrases_unchanged"] = all(
                        value for name, value in phrase_checks.items()
                    )
        source_bytes = spec.source.read_bytes()
        checks["fixture_phrases_not_in_source"] = all(
            _normalize_text(phrase.text) not in _normalize_text(
                source_bytes.decode("utf-8", "ignore")
            )
            for phrase in spec.phrases
        )
    if item is not None and item.get("status") in {
        "blocked",
        "failed",
        "conflict",
        "unsupported",
    }:
        for error in qual._item_error_texts(item):
            reasons.append(f"item_error:{context.redactor(str(error))[:120]}")
        diagnostics.extend(qual._classify_item_errors(item, context.redactor))
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    state = RouteState(output_hash=actual_hash)
    return checks, reasons, diagnostics, notes, state


def _check_result(
    stage: str,
    outcome: Any,
    checks: dict[str, bool],
    reasons: list[str],
    diagnostics: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    reasons = list(dict.fromkeys(reasons))
    blockers = [item for item in diagnostics if qual._is_blocker(item["code"], route=None)]
    if outcome is not None and outcome.timed_out:
        return "fail", [*reasons, "timeout"]
    allowed = (0, 1) if stage in {"confirmed", "validate", "repeat"} else (0,)
    passed = all(checks.values())
    if outcome is not None and outcome.returncode not in allowed:
        if blockers:
            return "blocked", reasons or ["nonzero_exit"]
        return "fail", reasons or ["nonzero_exit"]
    if not passed:
        if blockers:
            return "blocked", reasons
        return "fail", reasons
    return "pass", reasons


def _run_import_stage(
    spec: ImportRouteSpec,
    stage: str,
    context: RunContext,
    previous: RouteState | None = None,
) -> tuple[Any, RouteState | None]:
    command = _command(spec, stage, context)
    qual._progress(spec.name, stage, "start")
    try:
        outcome = qual._execute(
            command,
            environment=context.environment,
            cwd=context.run_root,
            timeout_seconds=context.timeout_seconds,
        )
    except OSError as exc:
        result = qual.StageResult(
            stage=stage,
            status="fail",
            reasons=["execution_error"],
            error_hint=context.redactor(str(exc))[:300],
        )
        qual._progress(spec.name, stage, result.status)
        return result, None
    payload = qual._parse_json(outcome.stdout)
    state: RouteState | None = None
    notes: list[str] = []
    try:
        if stage in {"inspect", "dry-run"}:
            checks, reasons, diagnostics = _inspect_checks(
                spec, stage, payload, context.redactor
            )
        elif stage == "validate":
            checks, reasons, diagnostics = qual._validate_checks(payload)
        else:
            checks, reasons, diagnostics, notes, state = _manifest_evidence(
                spec, stage, context, previous
            )
        diagnostics = [
            *diagnostics,
            *qual._classify_blocker_text(f"{outcome.stderr}\n{outcome.stdout}"),
        ]
        status, reasons = _check_result(stage, outcome, checks, reasons, diagnostics)
        stage_notes = list(dict.fromkeys(notes))
        if outcome.returncode == 1 and status == "pass":
            stage_notes.append("nonzero_exit_accepted")
        if outcome.cleanup and outcome.cleanup.endswith("_unconfirmed"):
            stage_notes.append("timeout_cleanup_unconfirmed")
        error_hint = None
        if status != "pass":
            error_hint = qual._error_hint(outcome, context.redactor, diagnostics)
    except Exception as exc:  # Verification must never abort the whole run.
        status = "fail"
        checks = {}
        reasons = ["verification_error"]
        stage_notes = []
        diagnostics = []
        error_hint = context.redactor(f"verification failed: {type(exc).__name__}")[:300]
        state = None
    result = qual.StageResult(
        stage=stage,
        status=status,
        exit_code=outcome.returncode,
        timed_out=outcome.timed_out,
        wall_seconds=outcome.wall_seconds,
        checks=checks,
        reasons=reasons,
        notes=stage_notes,
        diagnostics=diagnostics,
        cleanup=outcome.cleanup,
        error_hint=error_hint,
    )
    qual._progress(
        spec.name,
        stage,
        status,
        exit_code=outcome.returncode,
        seconds=f"{outcome.wall_seconds:.1f}",
    )
    return result, state


def _skipped(stage: str, reason: str) -> Any:
    return qual.StageResult(stage=stage, status="skipped", reasons=[reason])


def _import_route_result(spec: ImportRouteSpec, stages: dict[str, Any]) -> dict[str, Any]:
    route = qual.Route(
        spec.name,
        str(spec.source),
        spec.fixture,
        "document",
        "document",
        expected_name=spec.source.name,
    )
    return qual._route_result(route, stages)


def _run_import_route(spec: ImportRouteSpec, context: RunContext) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    stages["inspect"], _ = _run_import_stage(spec, "inspect", context)
    if stages["inspect"].status != "pass":
        for stage in STAGES[1:]:
            stages[stage] = _skipped(stage, "inspect_not_passed")
        return _import_route_result(spec, stages)
    stages["dry-run"], _ = _run_import_stage(spec, "dry-run", context)
    if stages["dry-run"].status != "pass":
        for stage in STAGES[2:]:
            stages[stage] = _skipped(stage, "dry_run_not_passed")
        return _import_route_result(spec, stages)
    stages["confirmed"], confirmed_state = _run_import_stage(spec, "confirmed", context)
    output_dir = context.run_root / f"corpus-{spec.name}"
    if stages["confirmed"].status == "blocked":
        stages["validate"] = _skipped("validate", "confirmed_import_blocked")
    elif (output_dir / "manifest.json").is_file():
        stages["validate"], _ = _run_import_stage(spec, "validate", context)
    else:
        stages["validate"] = _skipped("validate", "missing_manifest")
    if stages["confirmed"].status == "pass" and stages["validate"].status == "pass":
        stages["repeat"], _ = _run_import_stage(
            spec, "repeat", context, previous=confirmed_state
        )
    else:
        stages["repeat"] = _skipped("repeat", "prior_stage_not_passed")
    return _import_route_result(spec, stages)


def _run_import_route_safe(spec: ImportRouteSpec, context: RunContext) -> dict[str, Any]:
    try:
        return _run_import_route(spec, context)
    except Exception as exc:
        stages = {stage: _skipped(stage, "unexpected_error") for stage in STAGES}
        stages["inspect"] = qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(f"route failed: {type(exc).__name__}")[:300],
        )
        qual._progress(spec.name, "route", "fail", error=type(exc).__name__)
        return _import_route_result(spec, stages)


# ---------------------------------------------------------------------------
# Video route (direct frame sampling + local OCR, no ASR claim)


def _video_route_route() -> Any:
    return qual.Route(
        "video",
        str(Path(VIDEO_NAME)),
        "synthetic_video",
        "media",
        "media",
        expected_name=VIDEO_NAME,
    )


def _video_result(stages: dict[str, Any]) -> dict[str, Any]:
    return qual._route_result(_video_route_route(), stages)


def _video_inspect_stage(context: RunContext) -> Any:
    if context.fixtures.video is None:
        return qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["video_fixture_missing"],
        )
    if context.ffprobe is None or context.ffmpeg is None:
        return qual.StageResult(
            stage="inspect",
            status="blocked",
            reasons=["missing_ffmpeg"],
            diagnostics=[
                {
                    "level": "error",
                    "code": "MISSING_MEDIA_BINARY",
                    "component": "ffmpeg/ffprobe",
                    "message": "",
                }
            ],
        )
    try:
        probe = _probe_video(
            context.ffprobe,
            context.fixtures.video,
            timeout=context.timeout_seconds,
            redactor=context.redactor,
        )
    except OcrQualifyError as exc:
        return qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["video_probe_failed"],
            error_hint=context.redactor(str(exc))[:300],
        )
    checks = {
        "video_present": context.fixtures.video.is_file(),
        "video_has_video": bool(probe["has_video"]),
        "video_has_audio": bool(probe["has_audio"]),
        "video_duration_ok": probe["duration"] >= VIDEO_SECONDS - 0.5,
    }
    reasons = [f"check_failed:{name}" for name, value in checks.items() if not value]
    status = "pass" if all(checks.values()) else "fail"
    return qual.StageResult(stage="inspect", status=status, checks=checks, reasons=reasons)


def _video_sample_stage(
    stage: str, context: RunContext, previous: RouteState | None = None
) -> Any:
    if context.fixtures.video is None:
        return (
            qual.StageResult(stage=stage, status="fail", reasons=["video_fixture_missing"]),
            None,
        )
    if context.ffmpeg is None:
        return (
            qual.StageResult(
                stage=stage,
                status="blocked",
                reasons=["missing_ffmpeg"],
                diagnostics=[
                    {
                        "level": "error",
                        "code": "MISSING_MEDIA_BINARY",
                        "component": "ffmpeg/ffprobe",
                        "message": "",
                    }
                ],
            ),
            None,
        )
    if context.ocr_cli is None:
        return (
            qual.StageResult(
                stage=stage,
                status="blocked",
                reasons=["missing_ocr_cli"],
                diagnostics=[
                    {
                        "level": "error",
                        "code": "MISSING_OCR_CLI",
                        "component": "ocr",
                        "message": "",
                    }
                ],
            ),
            None,
        )
    try:
        probe = _probe_video(
            context.ffprobe or context.ffmpeg,
            context.fixtures.video,
            timeout=context.timeout_seconds,
            redactor=context.redactor,
        )
        midpoint_dir = context.run_root / "tmp" / f"frames-{stage}-midpoints"
        midpoint_dir.mkdir(parents=True, exist_ok=True)
        midpoint_frames: list[tuple[float, str]] = []
        for scene in range(SCENE_COUNT):
            timestamp = SCENE_SECONDS * scene + SCENE_SECONDS / 2
            frame = _extract_frame(
                context.ffmpeg,
                context.fixtures.video,
                timestamp,
                midpoint_dir / f"midpoint-{scene + 1}.png",
                timeout=context.timeout_seconds,
                redactor=context.redactor,
            )
            midpoint_frames.append(
                (
                    timestamp,
                    _ocr_text(
                        context.ocr_cli,
                        frame,
                        timeout=context.timeout_seconds,
                        redactor=context.redactor,
                    ),
                )
            )
        sampler_frames = _sample_scene_frames(
            context.fixtures.video,
            context.run_root / "tmp" / f"frames-{stage}-sampler",
            timeout=context.timeout_seconds,
            redactor=context.redactor,
        )
        sampled_with_text: list[tuple[float, str]] = []
        for timestamp, frame in sampler_frames:
            sampled_with_text.append(
                (
                    timestamp,
                    _ocr_text(
                        context.ocr_cli,
                        frame,
                        timeout=context.timeout_seconds,
                        redactor=context.redactor,
                    ),
                )
            )
        evidence = _video_frame_evidence(
            frames=midpoint_frames,
            duration=probe["duration"],
            video_probe=probe,
            sampler_frames=sampled_with_text,
        )
        signature = _video_signature(midpoint_frames + sampled_with_text)
        if stage in {"confirmed", "repeat"}:
            evidence.checks["video_signature_present"] = any(
                text for _, text in midpoint_frames
            )
        if stage == "repeat":
            evidence.checks["video_repeat_resumed"] = bool(
                previous is not None and previous.video_signature is not None
            )
            evidence.checks["video_repeat_signature_unchanged"] = bool(
                previous is not None
                and previous.video_signature is not None
                and previous.video_signature == signature
            )
        evidence.fail_missing()
        status = "pass" if all(evidence.checks.values()) else "fail"
        state: RouteState | None = None
        if status == "pass" and stage in {"confirmed", "repeat"}:
            state = RouteState(video_signature=signature)
        return (
            qual.StageResult(
                stage=stage,
                status=status,
                checks=evidence.checks,
                reasons=evidence.reasons,
                notes=evidence.notes,
                diagnostics=evidence.diagnostics,
            ),
            state,
        )
    except OcrDependencyError as exc:
        return (
            qual.StageResult(
                stage=stage,
                status="blocked",
                reasons=["missing_video_sampler"],
                diagnostics=[
                    {
                        "level": "error",
                        "code": "MISSING_VIDEO_SAMPLER",
                        "component": "docling video frame sampler (scipy)",
                        "message": context.redactor(str(exc))[:300],
                    }
                ],
            ),
            None,
        )
    except OcrQualifyError as exc:
        return (
            qual.StageResult(
                stage=stage,
                status="fail",
                reasons=["video_ocr_failed"],
                error_hint=context.redactor(str(exc))[:300],
            ),
            None,
        )


def _video_route(context: RunContext) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    stages["inspect"] = _video_inspect_stage(context)
    if stages["inspect"].status != "pass":
        for stage in STAGES[1:]:
            stages[stage] = _skipped(stage, "video_inspect_not_passed")
        return _video_result(stages)
    stages["dry-run"], _ = _video_sample_stage("dry-run", context)
    if stages["dry-run"].status != "pass":
        for stage in STAGES[2:]:
            stages[stage] = _skipped(stage, "video_dry_run_not_passed")
        return _video_result(stages)
    stages["confirmed"], confirmed_state = _video_sample_stage("confirmed", context)
    if stages["confirmed"].status == "pass":
        stages["validate"], _ = _video_sample_stage("validate", context)
    else:
        stages["validate"] = _skipped("validate", "video_confirmed_not_passed")
    if stages["confirmed"].status == "pass" and stages["validate"].status == "pass":
        stages["repeat"], _ = _video_sample_stage(
            "repeat", context, previous=confirmed_state
        )
    else:
        stages["repeat"] = _skipped("repeat", "prior_stage_not_passed")
    return _video_result(stages)


def _video_route_safe(context: RunContext) -> dict[str, Any]:
    try:
        return _video_route(context)
    except Exception as exc:
        stages = {stage: _skipped(stage, "unexpected_error") for stage in STAGES}
        stages["inspect"] = qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(f"route failed: {type(exc).__name__}")[:300],
        )
        qual._progress("video", "route", "fail", error=type(exc).__name__)
        return _video_result(stages)


# ---------------------------------------------------------------------------
# E2E video route: media-import import --frame-mode text + GigaAM + Tesseract
#
# This is the accepted acceptance route. Unlike ``video`` above (a standalone
# sampler/OCR comparison), it drives the real production import, reads the
# manifest picture events produced by Docling's scene sampler, and requires the
# OCR text recognised by media-import itself. It uses a prewarmed GigaAM CPU
# cache via an explicit flag/environment and never downloads a model.


E2E_VIDEO_SPEC_NAME = "video_e2e"


def _e2e_route_route() -> Any:
    return qual.Route(
        E2E_VIDEO_SPEC_NAME,
        str(Path(E2E_VIDEO_NAME)),
        "synthetic_video_e2e",
        "media",
        "media",
        expected_name=E2E_VIDEO_NAME,
    )


def _e2e_result(stages: dict[str, Any]) -> dict[str, Any]:
    return qual._route_result(_e2e_route_route(), stages)


def _e2e_command(stage: str, context: E2EContext) -> list[str]:
    if context.media_import is None:
        raise OcrQualifyError("video_e2e requires --media-import")
    if context.fixtures.e2e_video is None:
        raise OcrQualifyError("video_e2e fixture is missing")
    output_dir = f"corpus-{E2E_VIDEO_SPEC_NAME}"
    base = [
        str(context.fixtures.e2e_video),
        "--output-dir",
        str(context.run_root / output_dir),
        "--cache-dir",
        str(context.run_root / f"cache-{E2E_VIDEO_SPEC_NAME}"),
        "--huggingface-cache-dir",
        str(context.gigaam_cache),
        "--asr-profile",
        "off",
        "--json",
        "--ocr-language",
        OCR_LANGUAGE,
        "--frame-mode",
        "text",
        "--language",
        context.language,
        "--transcription-provider",
        "gigaam",
        "--transcription-policy",
        "force",
    ]
    if stage == "inspect":
        return [*context.media_import, "inspect", *base]
    if stage == "dry-run":
        return [*context.media_import, "import", *base, "--dry-run"]
    if stage == "confirmed":
        return [*context.media_import, "import", *base, "--confirmed"]
    if stage == "validate":
        return [
            *context.media_import,
            "validate",
            "--output-dir",
            str(context.run_root / output_dir),
            "--json",
        ]
    if stage == "repeat":
        return [*context.media_import, "import", *base, "--confirmed", "--resume"]
    raise ValueError(f"unknown stage: {stage}")


def _e2e_inspect_checks(
    stage: str,
    payload: dict[str, Any] | None,
    redactor: Any,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]]]:
    route = _e2e_route_route()
    checks, reasons, diagnostics = qual._inspect_checks(route, stage, payload, redactor)
    if payload is not None:
        items = payload.get("items")
        if not isinstance(items, list):
            items = []
        checks["media_item_listed"] = any(
            isinstance(item, dict)
            and Path(str(item.get("source_path") or "")).name == E2E_VIDEO_NAME
            and item.get("kind") == "media"
            for item in items
        )
        blocked_codes = {
            "MISSING_FRAME_OCR_ENGINE",
            "MISSING_OCR_PACKAGE",
            "MISSING_DOCLING_GIGAAM",
            "MISSING_GIGAAM_RUNTIME",
            "MISSING_MEDIA_BINARY",
            "MODEL_CACHE_INCOMPLETE",
        }
        checks["no_dependency_diagnostics"] = not any(
            isinstance(item, dict) and item.get("code") in blocked_codes
            for item in diagnostics
        )
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics


def _video_phrase_checks_for_scene(
    text: str, scene: int
) -> tuple[dict[str, bool], list[str]]:
    """Require the static banner and the exact phrases of one scene."""

    combined = (*VIDEO_STATIC_PHRASES, *VIDEO_SCENE_PHRASES[scene])
    return _phrase_checks(text, combined)


def _e2e_manifest_evidence(
    stage: str,
    context: E2EContext,
    previous: E2EState | None,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]], list[str], E2EState | None]:
    route = _e2e_route_route()
    output_root = context.run_root / f"corpus-{E2E_VIDEO_SPEC_NAME}"
    checks, reasons, diagnostics, actual_hash = qual._manifest_checks(
        route,
        "repeat" if stage == "repeat" else stage,
        output_root,
        previous.output_hash if previous else None,
        context.redactor,
    )
    notes: list[str] = []
    checks.update(
        {
            "e2e_route_gigaam": False,
            "e2e_route_cpu": False,
            "e2e_frame_mode_text": False,
            "e2e_ocr_engine_tesseract": False,
            "e2e_ocr_language_bilingual": False,
            "e2e_no_external_ocr": False,
            "e2e_picture_events": False,
            "e2e_frames_with_text": False,
            "e2e_picture_timestamps_valid": False,
            "e2e_sampler_one_frame_per_scene": False,
            "e2e_static_phrase_every_frame": False,
            "e2e_scene_phrase_sequence": False,
            "e2e_frame_text_in_markdown": False,
        }
    )
    manifest_path = output_root / "manifest.json"
    item: dict[str, Any] | None = None
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            manifest = loaded
            items = manifest.get("items")
            if isinstance(items, list):
                item = qual._find_item(items, route)
    if item is not None:
        raw_config = manifest.get("config")
        config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
        checks["e2e_route_gigaam"] = (
            item.get("transcription_provider") == "gigaam"
            and item.get("resolved_transcription_provider") == "gigaam"
        )
        checks["e2e_route_cpu"] = item.get("resolved_docling_device") == "cpu"
        checks["e2e_frame_mode_text"] = config.get("frame_mode") == "text"
        checks["e2e_ocr_engine_tesseract"] = str(
            config.get("ocr_frame_engine") or ""
        ).casefold() == OCR_ENGINE
        language = str(config.get("ocr_language") or "")
        checks["e2e_ocr_language_bilingual"] = "rus" in language and "eng" in language
        external = any(
            str(config.get(key) or "").strip()
            for key in (
                "vision_api_url",
                "vision_api_key",
                "vision_model",
                "paddle_vl_server_url",
                "paddle_vl_model",
            )
        )
        checks["e2e_no_external_ocr"] = not external
        if stage == "repeat":
            checks["resume_resumed"] = item.get("resumed") is True
            checks["resume_output_unchanged"] = bool(
                previous and previous.output_hash and actual_hash == previous.output_hash
            )
            if item.get("resumed") is not True:
                notes.append("resume_not_recorded")

        ocr_map = item.get("ocr") if isinstance(item.get("ocr"), dict) else {}
        picture_events = [
            event
            for event in (item.get("events") or [])
            if isinstance(event, dict) and event.get("kind") == "picture"
        ]
        checks["e2e_picture_events"] = bool(picture_events)
        checks["e2e_frames_with_text"] = int(item.get("frames_with_text") or 0) == len(
            picture_events
        ) and bool(picture_events)
        expected_count = E2E_SCENE_COUNT
        checks["e2e_sampler_one_frame_per_scene"] = len(picture_events) == expected_count
        if len(picture_events) != expected_count:
            notes.append(f"sampled_frame_count_{len(picture_events)}")

        # Validate OCR text on each picture event in timestamp order, matching
        # the scene its timestamp falls into. The banner must be present in
        # every frame; scene phrases must follow scene order.
        timed: list[tuple[float, str, str]] = []
        timestamps_valid = True
        for event in picture_events:
            event_id = str(event.get("event_id") or "")
            raw_track = event.get("track")
            track: dict[str, Any] = raw_track if isinstance(raw_track, dict) else {}
            start = track.get("start_time")
            timestamp = _finite_timestamp(start)
            if timestamp is None:
                # A missing, non-numeric, non-finite, negative, or out-of-range
                # scene timestamp cannot be mapped to a scene; fail closed
                # instead of clamping it into one.
                timestamps_valid = False
                timestamp = 0.0
            text = ""
            recognized = ocr_map.get(event_id) if isinstance(ocr_map, dict) else None
            if isinstance(recognized, dict):
                text = str(recognized.get("text") or "")
            timed.append((timestamp, event_id, text))
        timed.sort(key=lambda entry: entry[0])
        checks["e2e_picture_timestamps_valid"] = timestamps_valid

        static_ok = bool(timed) and all(
            all(
                value
                for name, value in _phrase_checks(text, VIDEO_STATIC_PHRASES)[0].items()
                if name.startswith("phrase:")
            )
            for _, _, text in timed
        )
        checks["e2e_static_phrase_every_frame"] = static_ok

        sequence_ok = timestamps_valid and bool(timed)
        observed_scenes: list[int] = []
        for timestamp, _, text in timed:
            scene = _scene_index_e2e(timestamp)
            scene_checks, _ = _phrase_checks(text, VIDEO_SCENE_PHRASES[scene])
            scene_ok = all(
                value
                for name, value in scene_checks.items()
                if name.startswith("phrase:")
            )
            if not scene_ok:
                sequence_ok = False
                break
            observed_scenes.append(scene)
        checks["e2e_scene_phrase_sequence"] = sequence_ok and observed_scenes == list(
            range(E2E_SCENE_COUNT)
        )

        raw_output = str(item.get("output_path") or "")
        if raw_output:
            artifact = (output_root / raw_output).resolve()
            if artifact.is_relative_to(output_root.resolve()) and artifact.is_file():
                content = artifact.read_text(encoding="utf-8", errors="replace")
                body = qual.FRONTMATTER.sub("", content, count=1)
                # Split the body at each "### Visual Text" heading so every
                # sampled scene block is checked on its own, in order. This
                # fails if one frame's text is missing even when another frame
                # carries it elsewhere in the document.
                blocks = _visual_text_blocks(body)
                markdown_phrase_ok = (
                    timestamps_valid and len(blocks) == len(timed) and bool(blocks)
                )
                if markdown_phrase_ok:
                    for (timestamp, _, _), block in zip(timed, blocks, strict=False):
                        scene = _scene_index_e2e(timestamp)
                        combined = (*VIDEO_STATIC_PHRASES, *VIDEO_SCENE_PHRASES[scene])
                        if not all(
                            value
                            for name, value in _phrase_checks(block, combined)[0].items()
                            if name.startswith("phrase:")
                        ):
                            markdown_phrase_ok = False
                            break
                checks["e2e_frame_text_in_markdown"] = markdown_phrase_ok

        transcript_text = "\n".join(
            str(event.get("text") or "")
            for event in (item.get("events") or [])
            if isinstance(event, dict) and event.get("kind") == "text"
        )
        checks["e2e_transcript_present"] = bool(transcript_text.strip())
        # Which phrases are required depends on the audio source: the built-in
        # synthetic TTS uses the default checks, while a supplied public WAV
        # carries user-declared phrase(s). A public WAV without declared phrases
        # is rejected in run() before execution, so this is never silently
        # skipped; here we only score against the declared/default set.
        required_speech_phrases = (
            context.speech_phrases
            if context.speech_phrases
            else E2E_SPEECH_PHRASE_OBJECTS
        )
        speech_checks, _ = _phrase_checks(transcript_text, required_speech_phrases)
        matched = [
            name
            for name, value in speech_checks.items()
            if name.startswith("phrase:") and value
        ]
        checks["e2e_speech_phrase_seen"] = bool(matched)
        if not checks["e2e_speech_phrase_seen"]:
            notes.append("no_required_speech_phrase_matched")

    if item is not None and item.get("status") in {
        "blocked",
        "failed",
        "conflict",
        "unsupported",
    }:
        for error in qual._item_error_texts(item):
            reasons.append(f"item_error:{context.redactor(str(error))[:120]}")
        diagnostics.extend(qual._classify_item_errors(item, context.redactor))
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    state = E2EState(output_hash=actual_hash)
    return checks, reasons, diagnostics, notes, state


def _visual_text_blocks(body: str) -> list[str]:
    """Return the text under each ``### Visual Text`` heading, in order."""

    blocks: list[str] = []
    current: list[str] | None = None
    for line in body.splitlines():
        if line.strip().lower() == "### visual text":
            if current is not None:
                blocks.append("\n".join(current).strip())
            current = []
            continue
        if current is not None:
            if line.startswith("#"):
                blocks.append("\n".join(current).strip())
                current = None
            else:
                current.append(line)
    if current is not None:
        blocks.append("\n".join(current).strip())
    return [block for block in blocks if block]


def _scene_index_e2e(timestamp: float) -> int:
    index = int(max(0.0, timestamp) // E2E_SCENE_SECONDS)
    return max(0, min(E2E_SCENE_COUNT - 1, index))


def _finite_timestamp(value: Any) -> float | None:
    """Return a valid in-range scene timestamp or ``None``.

    A picture event timestamp must be a finite number within the generated
    video's duration; otherwise it cannot be mapped to a scene and the route
    fails closed instead of clamping it.
    """

    if value is None or isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(timestamp):
        return None
    if timestamp < 0 or timestamp > E2E_VIDEO_SECONDS + 0.25:
        return None
    return timestamp


def _e2e_check_result(
    stage: str,
    outcome: Any,
    checks: dict[str, bool],
    reasons: list[str],
    diagnostics: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    reasons = list(dict.fromkeys(reasons))
    blockers = [item for item in diagnostics if qual._is_blocker(item["code"], route=None)]
    if outcome is not None and outcome.timed_out:
        return "fail", [*reasons, "timeout"]
    allowed = (0, 1) if stage in {"confirmed", "validate", "repeat"} else (0,)
    passed = all(checks.values())
    if outcome is not None and outcome.returncode not in allowed:
        if blockers:
            return "blocked", reasons or ["nonzero_exit"]
        return "fail", reasons or ["nonzero_exit"]
    if not passed:
        if blockers:
            return "blocked", reasons
        return "fail", reasons
    return "pass", reasons


def _run_e2e_stage(
    stage: str,
    context: E2EContext,
    previous: E2EState | None = None,
) -> tuple[Any, E2EState | None]:
    command = _e2e_command(stage, context)
    qual._progress(E2E_VIDEO_SPEC_NAME, stage, "start")
    try:
        outcome = qual._execute(
            command,
            environment=context.environment,
            cwd=context.run_root,
            timeout_seconds=context.timeout_seconds,
        )
    except OSError as exc:
        result = qual.StageResult(
            stage=stage,
            status="fail",
            reasons=["execution_error"],
            error_hint=context.redactor(str(exc))[:300],
        )
        qual._progress(E2E_VIDEO_SPEC_NAME, stage, result.status)
        return result, None
    payload = qual._parse_json(outcome.stdout)
    state: E2EState | None = None
    notes: list[str] = []
    try:
        if stage in {"inspect", "dry-run"}:
            checks, reasons, diagnostics = _e2e_inspect_checks(
                stage, payload, context.redactor
            )
        elif stage == "validate":
            checks, reasons, diagnostics = qual._validate_checks(payload)
        else:
            checks, reasons, diagnostics, notes, state = _e2e_manifest_evidence(
                stage, context, previous
            )
        diagnostics = [
            *diagnostics,
            *qual._classify_blocker_text(f"{outcome.stderr}\n{outcome.stdout}"),
        ]
        status, reasons = _e2e_check_result(stage, outcome, checks, reasons, diagnostics)
        stage_notes = list(dict.fromkeys(notes))
        if outcome.returncode == 1 and status == "pass":
            stage_notes.append("nonzero_exit_accepted")
        if outcome.cleanup and outcome.cleanup.endswith("_unconfirmed"):
            stage_notes.append("timeout_cleanup_unconfirmed")
        error_hint = None
        if status != "pass":
            error_hint = qual._error_hint(outcome, context.redactor, diagnostics)
    except Exception as exc:  # Verification must never abort the whole run.
        status = "fail"
        checks = {}
        reasons = ["verification_error"]
        stage_notes = []
        diagnostics = []
        error_hint = context.redactor(f"verification failed: {type(exc).__name__}")[:300]
        state = None
    result = qual.StageResult(
        stage=stage,
        status=status,
        exit_code=outcome.returncode,
        timed_out=outcome.timed_out,
        wall_seconds=outcome.wall_seconds,
        checks=checks,
        reasons=reasons,
        notes=stage_notes,
        diagnostics=diagnostics,
        cleanup=outcome.cleanup,
        error_hint=error_hint,
    )
    qual._progress(
        E2E_VIDEO_SPEC_NAME,
        stage,
        status,
        exit_code=outcome.returncode,
        seconds=f"{outcome.wall_seconds:.1f}",
    )
    return result, state


def _e2e_route(context: E2EContext) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    stages["inspect"], _ = _run_e2e_stage("inspect", context)
    if stages["inspect"].status != "pass":
        for stage in STAGES[1:]:
            stages[stage] = _skipped(stage, "inspect_not_passed")
        return _e2e_result(stages)
    stages["dry-run"], _ = _run_e2e_stage("dry-run", context)
    if stages["dry-run"].status != "pass":
        for stage in STAGES[2:]:
            stages[stage] = _skipped(stage, "dry_run_not_passed")
        return _e2e_result(stages)
    stages["confirmed"], confirmed_state = _run_e2e_stage("confirmed", context)
    output_dir = context.run_root / f"corpus-{E2E_VIDEO_SPEC_NAME}"
    if stages["confirmed"].status == "blocked":
        stages["validate"] = _skipped("validate", "confirmed_import_blocked")
    elif (output_dir / "manifest.json").is_file():
        stages["validate"], _ = _run_e2e_stage("validate", context)
    else:
        stages["validate"] = _skipped("validate", "missing_manifest")
    if stages["confirmed"].status == "pass" and stages["validate"].status == "pass":
        stages["repeat"], _ = _run_e2e_stage(
            "repeat", context, previous=confirmed_state
        )
    else:
        stages["repeat"] = _skipped("repeat", "prior_stage_not_passed")
    return _e2e_result(stages)


def _e2e_route_safe(context: E2EContext) -> dict[str, Any]:
    try:
        return _e2e_route(context)
    except Exception as exc:
        stages = {stage: _skipped(stage, "unexpected_error") for stage in STAGES}
        stages["inspect"] = qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(f"route failed: {type(exc).__name__}")[:300],
        )
        qual._progress(E2E_VIDEO_SPEC_NAME, "route", "fail", error=type(exc).__name__)
        return _e2e_result(stages)


# ---------------------------------------------------------------------------
# Environment, versions, summary


def _resolve_ffmpeg(value: Path | None) -> tuple[Path, Path]:
    return qual._resolve_ffmpeg(value)


def _resolve_tesseract(value: Path | None) -> Path:
    if value is not None:
        base = value.expanduser().resolve()
        candidates = [base] if base.is_file() else [
            base / ("tesseract.exe" if os.name == "nt" else "tesseract")
        ]
    else:
        found = shutil.which("tesseract")
        if not found:
            raise OcrDependencyError("tesseract was not found on PATH")
        candidates = [Path(found).resolve()]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise OcrDependencyError("tesseract was not found; pass --tesseract-bin")


def _tesseract_languages(tesseract: Path, *, timeout: float) -> set[str]:
    completed = subprocess.run(
        [str(tesseract), "--list-langs"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    combined = f"{completed.stdout}\n{completed.stderr}"
    return {
        line.strip()
        for line in combined.splitlines()
        if line.strip() in {"rus", "eng", "osd"}
    }


def _tesseract_version(tesseract: Path) -> str | None:
    try:
        completed = subprocess.run(
            [str(tesseract), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first = (completed.stdout or completed.stderr).splitlines()
    return first[0].strip() if first else None


def _prepend_tool_path(tesseract: Path, ffmpeg: Path | None, ocr_cli: Path | None) -> None:
    entries: list[str] = []
    for path in (tesseract, ffmpeg, ocr_cli):
        if path is not None:
            entries.append(str(path.parent))
    current = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join([*entries, current]) if entries else current


def _build_environment(
    *,
    run_root: Path,
    tesseract: Path,
    ffmpeg: Path | None,
    ocr_cli: Path | None,
    media_import: tuple[str, ...] | None,
    offline: bool,
) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MEDIA_IMPORT_", "OCR_"))
        and not qual.SENSITIVE_ENVIRONMENT.search(key)
    }
    for key in (
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
        "VISION_API_URL",
        "PADDLE_VL_SERVER_URL",
    ):
        environment.pop(key, None)
    entries = [str(tesseract.parent)]
    if ffmpeg is not None:
        entries.append(str(ffmpeg.parent))
    if ocr_cli is not None:
        entries.append(str(ocr_cli.parent))
    if media_import is not None and len(media_import[0]) > 1:
        executable = Path(media_import[0])
        if executable.is_file():
            entries.append(str(executable.parent))
    entries.append(environment.get("PATH", ""))
    temporary = run_root / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            "PATH": os.pathsep.join(entries),
            "TMPDIR": str(temporary),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            "MEDIA_IMPORT_DOCLING_DEVICE": "cpu",
            "MEDIA_IMPORT_OCR_DOCUMENT_ENGINE": OCR_ENGINE,
            "MEDIA_IMPORT_OCR_FRAME_ENGINE": OCR_ENGINE,
            "MEDIA_IMPORT_OCR_LANGUAGE": OCR_LANGUAGE,
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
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


def _build_redactor(
    run_root: Path,
    *,
    media_import: tuple[str, ...] | None,
    tesseract: Path,
    ffmpeg: Path | None,
    ocr_cli: Path | None,
    public_wav: Path | None,
    gigaam_cache: Path | None = None,
) -> Any:
    values: set[str] = {
        str(run_root),
        run_root.as_posix(),
        str(Path.home()),
        Path.home().as_posix(),
        str(Path.cwd()),
        FIXTURES_DIR_NAME,
        IMAGE_NAME,
        PDF_NAME,
        PDF_PAGE_SOURCE_NAME,
        VIDEO_NAME,
        E2E_VIDEO_NAME,
        PUBLIC_AUDIO_NAME,
        GIGAAM_CACHE_SUBDIR,
        str(tesseract),
        tesseract.parent.as_posix(),
    }
    for path in (ffmpeg, ocr_cli, public_wav, gigaam_cache):
        if path is not None:
            values.add(str(path))
            values.add(str(path.parent))
    if media_import is not None:
        values.update(media_import)
    secrets = tuple(
        sorted(
            (value for value in values if value and len(value) >= 3),
            key=len,
            reverse=True,
        )
    )
    return qual.Redactor(secrets)


def _dependency_versions(
    tesseract: Path,
    ffmpeg: Path | None,
    gigaam_cache: Path | None = None,
) -> dict[str, Any]:
    from importlib import metadata

    versions: dict[str, Any] = {
        "python": platform.python_version(),
        "tesseract": _tesseract_version(tesseract),
        "ocr_languages": sorted(_tesseract_languages(tesseract, timeout=30)),
    }
    if gigaam_cache is not None:
        versions["gigaam_cache"] = _gigaam_cache_report(gigaam_cache)
    if ffmpeg is not None:
        try:
            completed = subprocess.run(
                [str(ffmpeg), "-version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            versions["ffmpeg"] = (
                (completed.stdout or "").splitlines()[0].strip()
                if completed.stdout
                else None
            )
        except (OSError, subprocess.SubprocessError):
            versions["ffmpeg"] = None
    for package in (
        "pro-ledin-media-import",
        "pro-ledin-ocr",
        "docling",
        "pillow",
    ):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _gigaam_root_candidates(gigaam_cache: Path) -> tuple[Path, Path]:
    """Return the two roots a warmed GigaAM cache may use.

    GigaAM resolves ``download_root = cache_root / docling-gigaam`` where
    ``cache_root`` is ``HF_HUB_CACHE`` (if set) or ``HF_HOME/hub``. So the
    weights can sit under either ``<cache>/docling-gigaam`` or
    ``<cache>/hub/docling-gigaam`` depending on which cache the operator warmed.
    """

    return (
        gigaam_cache / GIGAAM_CACHE_SUBDIR,
        gigaam_cache / "hub" / GIGAAM_CACHE_SUBDIR,
    )


def _gigaam_cache_report(gigaam_cache: Path) -> dict[str, Any]:
    matches = [
        relative
        for relative, root in zip(
            ("docling-gigaam", "hub/docling-gigaam"),
            _gigaam_root_candidates(gigaam_cache),
            strict=False,
        )
        if (root / "v3_e2e_rnnt.ckpt").is_file()
        and (root / "v3_e2e_rnnt_tokenizer.model").is_file()
    ]
    return {
        "directory_present": gigaam_cache.is_dir(),
        "complete": bool(matches),
        # Relative layout name only; the absolute cache path is deliberately not
        # reported so the redacted summary never leaks a host directory.
        "relative_layout": matches[0] if matches else None,
    }


def _require_gigaam_cache(gigaam_cache: Path | None) -> dict[str, Any]:
    """Fail closed before any import so GigaAM never attempts a download."""

    if gigaam_cache is None:
        raise OcrQualifyError(
            "video_e2e requires --gigaam-cache pointing at a prewarmed GigaAM "
            f"CPU cache containing {GIGAAM_CACHE_SUBDIR}/v3_e2e_rnnt.ckpt and "
            "v3_e2e_rnnt_tokenizer.model"
        )
    report = _gigaam_cache_report(gigaam_cache)
    if not report["complete"]:
        raise OcrQualifyError(
            "GigaAM cache is incomplete under --gigaam-cache; expected both "
            "v3_e2e_rnnt.ckpt and v3_e2e_rnnt_tokenizer.model under "
            f"{gigaam_cache}/{GIGAAM_CACHE_SUBDIR} or "
            f"{gigaam_cache}/hub/{GIGAAM_CACHE_SUBDIR}. Prewarm it or pass a "
            "complete cache directory."
        )
    return report


def _cleanup_artifacts(run_root: Path) -> list[str]:
    incomplete: list[str] = []
    for child in run_root.iterdir():
        if not (
            child.name.startswith("corpus-")
            or child.name.startswith("cache-")
            or child.name in {"tmp", FIXTURES_DIR_NAME}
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


def _fixtures_info(fixtures: FixtureSet, routes: list[str]) -> dict[str, Any]:
    report = fixtures.pdf_text_layer
    return {
        "generated": fixtures.generated,
        "routes": routes,
        "font": fixtures.font_name,
        "image": {
            "format": "png",
            "width": IMAGE_SIZE[0],
            "height": IMAGE_SIZE[1],
            "sha256": qual._output_hash(fixtures.image),
        },
        "scanned_pdf": {
            "text_layer": report["status"],
            "text_layer_proof": report["proven"],
            "text_layer_method": report["method"],
            "sha256": qual._output_hash(fixtures.pdf),
        },
        "video": (
            {
                "format": "mp4",
                "codec": fixtures.video_codec,
                "duration_seconds": VIDEO_SECONDS,
                "scenes": SCENE_COUNT,
                "scene_seconds": SCENE_SECONDS,
                "audio_source": fixtures.audio_source,
                "sha256": qual._output_hash(fixtures.video),
            }
            if fixtures.video is not None
            else {"generated": False}
        ),
        "e2e_video": (
            {
                "format": "mp4",
                "codec": fixtures.e2e_video_codec,
                "duration_seconds": E2E_VIDEO_SECONDS,
                "scenes": E2E_SCENE_COUNT,
                "scene_seconds": E2E_SCENE_SECONDS,
                "cuts_per_minute": E2E_CUTS_PER_MINUTE,
                "audio_source": fixtures.e2e_audio_source,
                "sha256": qual._output_hash(fixtures.e2e_video),
            }
            if fixtures.e2e_video is not None
            else {"generated": False}
        ),
    }


def _build_summary(
    *,
    route_results: list[dict[str, Any]],
    fixtures: FixtureSet,
    fixtures_info: dict[str, Any],
    versions: dict[str, Any],
    notes: list[str],
    selected: list[str],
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
    return {
        "script": "qualify_local_ocr_windows",
        "script_version": SCRIPT_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": status,
        "scope": (
            "Synthetic-fixture evidence for local Tesseract rus+eng OCR only; "
            "no external OCR, ASR-quality, support or release claim."
        ),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "stages": list(STAGES),
        "ocr": {
            "document_engine": OCR_ENGINE,
            "frame_engine": OCR_ENGINE,
            "language": OCR_LANGUAGE,
            "external_service": False,
            "route": "media-import ocr CLI -> local tesseract",
        },
        "dependency_versions": versions,
        "fixtures": fixtures_info,
        "routes": route_results,
        "selected_routes": selected,
        "dependency_blockers": dependency_blockers,
        "totals": totals,
        "warnings": list(dict.fromkeys(notes)),
        "artifacts_kept": False,
        "cleanup_incomplete": [],
    }


def run(args: argparse.Namespace) -> int:
    run_root = args.run_root.expanduser().resolve()
    if run_root.exists():
        raise OcrQualifyError("Use a new run root.")
    timeout_seconds = _positive_float(args.timeout_seconds, "timeout_seconds")
    # video_e2e is opt-in: it needs --media-import plus a prewarmed GigaAM CPU
    # cache, so a bare run must not demand them. Select it explicitly with
    # ``--only video_e2e`` (or add it to an explicit list).
    selected = _selected_routes(args.only) or {"image", "scanned_pdf", "video"}
    unknown = sorted(selected - {"image", "scanned_pdf", "video", "video_e2e"})
    if unknown:
        raise OcrQualifyError("unknown routes: " + ", ".join(unknown))
    if not selected:
        raise OcrQualifyError("no routes selected")
    media_import: tuple[str, ...] | None = None
    if selected & {"image", "scanned_pdf", "video_e2e"}:
        if not args.media_import:
            raise OcrQualifyError(
                "image/scanned_pdf/video_e2e routes require --media-import "
                "(or select only video)"
            )
        media_import = qual._resolve_media_import(args.media_import)
    if args.public_wav is not None and not args.public_wav.expanduser().is_file():
        raise OcrQualifyError("--public-wav must be an existing file")
    speech_phrases = _validate_speech_phrases(
        selected, args.public_wav, args.speech_phrases
    )
    if "video_e2e" in selected and args.public_wav is None:
        _validate_e2e_language(args.video_e2e_language)

    try:
        tesseract = _resolve_tesseract(args.tesseract_bin)
    except OcrDependencyError as exc:
        raise OcrQualifyError(str(exc)) from exc
    languages = _tesseract_languages(tesseract, timeout=min(timeout_seconds, 60.0))
    missing_languages = {"rus", "eng"} - languages
    if missing_languages:
        raise OcrQualifyError(
            "tesseract is missing language data: " + ", ".join(sorted(missing_languages))
        )
    ffmpeg: Path | None = None
    ffprobe: Path | None = None
    if selected & {"video", "video_e2e"}:
        try:
            ffmpeg, ffprobe = _resolve_ffmpeg(args.ffmpeg_bin)
        except qual.QualifyError as exc:
            raise OcrQualifyError(str(exc)) from exc
    ocr_cli: Path | None = None
    if "video" in selected:
        try:
            ocr_cli = _resolve_ocr_cli(args.ocr_cli, media_import)
        except OcrDependencyError as exc:
            raise OcrQualifyError(str(exc)) from exc

    gigaam_cache: Path | None = None
    if "video_e2e" in selected:
        gigaam_cache = args.gigaam_cache.expanduser().resolve() if args.gigaam_cache else None
        # Fail closed before creating the run root so a download never starts.
        _require_gigaam_cache(gigaam_cache)

    run_root.mkdir(parents=True, exist_ok=False)
    notes: list[str] = []
    redactor = _build_redactor(
        run_root,
        media_import=media_import,
        tesseract=tesseract,
        ffmpeg=ffmpeg,
        ocr_cli=ocr_cli,
        public_wav=args.public_wav,
        gigaam_cache=gigaam_cache,
    )
    _prepend_tool_path(tesseract, ffmpeg, ocr_cli)
    try:
        fixtures = stage_fixtures(
            run_root,
            args.fixtures_dir,
            public_wav=args.public_wav,
            font_path=args.font,
            ffmpeg=ffmpeg,
            timeout=min(timeout_seconds, 600.0),
            redactor=redactor,
            notes=notes,
            include_video="video" in selected,
            include_e2e_video="video_e2e" in selected,
            e2e_language=args.video_e2e_language,
        )
        if args.fixtures_dir is not None and args.public_wav is not None:
            notes.append("public_wav_ignored_with_fixtures_dir")
        environment = _build_environment(
            run_root=run_root,
            tesseract=tesseract,
            ffmpeg=ffmpeg,
            ocr_cli=ocr_cli,
            media_import=media_import,
            offline=False,
        )
        context = RunContext(
            media_import=media_import,
            run_root=run_root,
            environment=environment,
            timeout_seconds=timeout_seconds,
            redactor=redactor,
            ocr_cli=ocr_cli,
            ffmpeg=ffmpeg,
            ffprobe=ffprobe,
            fixtures=fixtures,
        )
        e2e_context: E2EContext | None = None
        if "video_e2e" in selected:
            assert gigaam_cache is not None
            e2e_environment = dict(environment)
            # Point the GigaAM loader at the warmed cache via its explicit
            # environment and force offline Hugging Face resolution so any
            # unexpected hub access fails instead of downloading.
            e2e_environment["HF_HOME"] = str(gigaam_cache)
            e2e_environment["HF_HUB_CACHE"] = str(gigaam_cache / "hub")
            e2e_environment["HF_HUB_OFFLINE"] = "1"
            e2e_environment["TRANSFORMERS_OFFLINE"] = "1"
            e2e_context = E2EContext(
                media_import=media_import,
                run_root=run_root,
                environment=e2e_environment,
                timeout_seconds=timeout_seconds,
                redactor=redactor,
                fixtures=fixtures,
                gigaam_cache=gigaam_cache,
                language=args.video_e2e_language,
                speech_phrases=speech_phrases,
            )
        route_results: list[dict[str, Any]] = []
        if "image" in selected:
            route_results.append(
                _run_import_route_safe(
                    ImportRouteSpec(
                        "image",
                        fixtures.image,
                        "synthetic_bilingual_image",
                        IMAGE_PHRASES,
                    ),
                    context,
                )
            )
        if "scanned_pdf" in selected:
            route_results.append(
                _run_import_route_safe(
                    ImportRouteSpec(
                        "scanned_pdf",
                        fixtures.pdf,
                        "synthetic_image_only_pdf",
                        PDF_PHRASES,
                        is_pdf=True,
                    ),
                    context,
                )
            )
        if "video" in selected:
            route_results.append(_video_route_safe(context))
        if "video_e2e" in selected and e2e_context is not None:
            route_results.append(_e2e_route_safe(e2e_context))
        fixtures_info = _fixtures_info(fixtures, [result["route"] for result in route_results])
        summary = _build_summary(
            route_results=route_results,
            fixtures=fixtures,
            fixtures_info=fixtures_info,
            versions=_dependency_versions(tesseract, ffmpeg, gigaam_cache),
            notes=notes,
            selected=sorted(selected),
        )
    except BaseException:
        if not args.keep_artifacts:
            _cleanup_artifacts(run_root)
        raise
    cleanup_incomplete = [] if args.keep_artifacts else _cleanup_artifacts(run_root)
    summary["artifacts_kept"] = bool(args.keep_artifacts)
    summary["cleanup_incomplete"] = cleanup_incomplete
    if cleanup_incomplete:
        summary["warnings"] = list(
            dict.fromkeys([*summary["warnings"], "cleanup_incomplete"])
        )
    summary_path = run_root / "summary.json"
    qual._write_json(summary_path, summary)
    if args.summary_out is not None:
        destination = args.summary_out.expanduser().resolve()
        if destination != summary_path:
            qual._write_json(destination, summary)
    qual._print_json(summary)
    if summary["status"] == "pass":
        return 0
    if summary["status"] == "blocked":
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return run(args)
    except (OcrQualifyError, qual.QualifyError) as exc:
        print(f"qualify_local_ocr_windows: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("qualify_local_ocr_windows: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            f"qualify_local_ocr_windows: internal error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
