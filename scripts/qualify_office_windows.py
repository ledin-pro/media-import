#!/usr/bin/env python3
"""Native Windows modern Office qualification helper (DOCX, XLSX, PPTX).

Approved scope: ``.scratch/windows-office-ocr/spec.md`` item 1. Docling is the
only conversion route: success must be recorded with ``conversion_route``
``docling`` and must not require LibreOffice.

The helper generates small synthetic Office fixtures (unique text markers,
heading/list/table structure, one managed PNG image where the format supports
it), then runs the same five stages as ``qualify_windows.py`` through the real
``media-import`` executable: ``inspect``, ``import --dry-run``,
``import --confirmed``, ``validate`` and ``import --confirmed --resume``.

Evidence is checked in the manifest and the generated Markdown, not from exit
codes alone:

- fixture-specific text is present in the recorded order;
- supported structure is present (heading levels, bullet list, Markdown table);
- the managed image is referenced in Markdown and recorded as a referenced
  asset with a matching SHA-256, size and MediaType whose pixels match the
  fixture marker image;
- validation is clean and a resume run is recorded as ``resumed`` with an
  unchanged Markdown output hash and unchanged image asset;
- ``soffice``/``libreoffice`` are removed from the child ``PATH`` for the run,
  so passing routes prove there is no LibreOffice prerequisite.

Reuse: process execution, JSON parsing, redaction and the stage-result shape
come from the sibling ``qualify_windows.py`` harness instead of being copied.

Privacy: the summary contains route/stage outcomes, check flags, dependency
codes, versions and redacted error hints. It never contains fixture paths,
file names, document text or host/user names. Generated artifacts are removed
unless ``--keep-artifacts`` is passed.

Exit codes:
  0  every selected route passed
  1  at least one route was blocked by a missing dependency
  2  at least one route failed for another reason
  3  invalid configuration, fixtures or environment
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
import sys
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPT_VERSION = "0.1.0"
STAGES = ("inspect", "dry-run", "confirmed", "validate", "resume")
FIXTURES_DIR_NAME = "office тест"
MARKER_SIZE = (96, 48)
FIXTURE_NAMES = {
    "docx": "modern-report.docx",
    "xlsx": "modern-sheet.xlsx",
    "pptx": "modern-slides.pptx",
}
MARKER_NAME = "marker.png"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
IMAGE_REFERENCE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")

HERE = Path(__file__).resolve().parent


def _load_harness() -> Any:
    spec = importlib.util.spec_from_file_location(
        "qualify_windows", HERE / "qualify_windows.py"
    )
    if spec is None or spec.loader is None:
        raise SystemExit("qualify_office_windows: qualify_windows.py not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["qualify_windows"] = module
    spec.loader.exec_module(module)
    return module


qual = _load_harness()

OFFICE_BLOCKER_PATTERNS = (
    (
        re.compile(
            r"python-docx.*required|The 'python-docx' package|No module named ['\"]?docx['\"]?",
            re.IGNORECASE,
        ),
        "MISSING_DOCX_BACKEND",
    ),
    (
        re.compile(
            r"python-pptx.*required|The 'python-pptx' package|No module named ['\"]?pptx['\"]?",
            re.IGNORECASE,
        ),
        "MISSING_PPTX_BACKEND",
    ),
    (
        re.compile(
            r"openpyxl.*required|The 'openpyxl' package|No module named ['\"]?openpyxl['\"]?",
            re.IGNORECASE,
        ),
        "MISSING_XLSX_BACKEND",
    ),
)
OFFICE_COMPONENTS = {
    "MISSING_DOCX_BACKEND": "python-docx",
    "MISSING_PPTX_BACKEND": "python-pptx",
    "MISSING_XLSX_BACKEND": "openpyxl",
}
# Teach the reused route summarizer about the Office-specific blocker codes.
qual.BLOCKER_TEXT_PATTERNS = (*OFFICE_BLOCKER_PATTERNS, *qual.BLOCKER_TEXT_PATTERNS)
qual.CODE_COMPONENTS.update(OFFICE_COMPONENTS)
# The reused route summary builds its stage map from ``qual.STAGES``; this
# helper's fifth stage is ``resume`` (same command semantics as ``repeat``).
qual.STAGES = STAGES


class OfficeQualifyError(ValueError):
    """Raised for invalid qualification configuration or fixtures."""


@dataclass(frozen=True)
class FixtureSpec:
    route: str
    extension: str
    phrases: tuple[str, ...]
    headings: tuple[str, ...] = ()
    heading_relation: str | None = None
    bullets: tuple[str, ...] = ()
    table_rows: tuple[tuple[str, ...], ...] = ()
    image_required: bool = False
    image_after: str | None = None
    image_before: str | None = None


FIXTURE_SPECS = {
    "docx": FixtureSpec(
        route="docx",
        extension=".docx",
        phrases=(
            "Modern Office DOCX Fixture",
            "DOCX intro alpha marker.",
            "DOCX Section Two",
            "DOCX body beta marker follows the heading.",
            "DOCX bullet one",
            "DOCX bullet two",
            "DOCX TABLE KEY",
            "DOCX TABLE VALUE",
            "docx-cell-a",
            "docx-cell-b",
            "Проверка русского текста в DOCX.",
            "DOCX image caption before marker image.",
        ),
        headings=("Modern Office DOCX Fixture", "DOCX Section Two"),
        heading_relation="increasing_levels",
        bullets=("DOCX bullet one", "DOCX bullet two"),
        table_rows=(
            ("DOCX TABLE KEY", "DOCX TABLE VALUE"),
            ("docx-cell-a", "docx-cell-b"),
        ),
        image_required=True,
        image_after="DOCX image caption before marker image.",
    ),
    "xlsx": FixtureSpec(
        route="xlsx",
        extension=".xlsx",
        phrases=(
            "XLSX CELL KEY",
            "XLSX CELL VALUE",
            "xlsx-alpha",
            "xlsx-beta",
            "XLSX final row marker",
            "Проверка русского текста в XLSX.",
        ),
        table_rows=(
            ("XLSX CELL KEY", "XLSX CELL VALUE"),
            ("xlsx-alpha", "xlsx-beta"),
            ("XLSX final row marker",),
            ("Проверка русского текста в XLSX.",),
        ),
        image_required=True,
        image_after="XLSX final row marker",
    ),
    "pptx": FixtureSpec(
        route="pptx",
        extension=".pptx",
        phrases=(
            "Modern Office PPTX Fixture",
            "PPTX intro alpha marker.",
            "PPTX bullet beta marker.",
            "PPTX Second Slide",
            "PPTX second slide gamma marker.",
            "Проверка русского текста в PPTX.",
            "PPTX Third Slide",
            "PPTX final delta marker.",
        ),
        headings=("Modern Office PPTX Fixture", "PPTX Second Slide", "PPTX Third Slide"),
        heading_relation="same_level",
        bullets=(
            "PPTX intro alpha marker.",
            "PPTX bullet beta marker.",
            "PPTX second slide gamma marker.",
            "PPTX final delta marker.",
        ),
        image_required=True,
        image_after="Проверка русского текста в PPTX.",
        image_before="PPTX Third Slide",
    ),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Qualify modern Office (DOCX/XLSX/PPTX) on native Windows through "
            "Docling. Generates synthetic fixtures and checks inspect, dry run, "
            "confirmed import, validation and resume evidence."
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
        "--fixtures-dir",
        type=Path,
        help=(
            "use pre-generated fixtures instead of generating them "
            f"(expects {', '.join(FIXTURE_NAMES.values())} and {MARKER_NAME})"
        ),
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ROUTE",
        help="run only these routes: docx, xlsx, pptx (repeatable or comma-separated)",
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
        raise OfficeQualifyError(f"{name} must be a positive number")
    return parsed


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def marker_png() -> bytes:
    """Return a deterministic RGB PNG marker image (no Pillow dependency)."""

    width, height = MARKER_SIZE
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray(b"\x00")
        for x in range(width):
            border = x < 4 or y < 4 or x >= width - 4 or y >= height - 4
            if border:
                pixel = (24, 64, 160)
            elif (x - width // 2) * (height // 2) + (y - height // 2) * 2 > 0:
                pixel = (230, 220, 40)
            else:
                pixel = (40, 180, 120)
            row.extend(pixel)
        rows.append(bytes(row))
    raw = b"".join(rows)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def _png_size(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(PNG_SIGNATURE) or len(data) < 24 or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _fixed_datetime() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


def _normalize_zip_timestamps(path: Path) -> None:
    """Rewrite an OOXML archive with fixed member and core timestamps.

    python-docx/python-pptx/openpyxl stamp every member with the current time
    and openpyxl also refreshes `docProps/core.xml` `dcterms:modified` on save,
    so two generation runs differ byte-for-byte. Qualification fixtures should
    be reproducible: the source hash and the output hash then only change when
    the fixture content does.
    """

    import zipfile

    fixed_date = b"2026-01-01T00:00:00Z"
    core_timestamp = re.compile(
        rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
    )
    with zipfile.ZipFile(path) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    temporary = path.with_name(path.name + ".tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as rebuilt:
        for info, data in members:
            if info.filename == "docProps/core.xml":
                data = core_timestamp.sub(rb"\g<1>" + fixed_date + rb"\g<2>", data)
            fixed = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
            fixed.compress_type = info.compress_type
            fixed.external_attr = info.external_attr
            rebuilt.writestr(fixed, data)
    os.replace(temporary, path)



def _write_marker(directory: Path) -> Path:
    marker = directory / MARKER_NAME
    marker.write_bytes(marker_png())
    return marker


def _build_docx(path: Path, marker: Path) -> None:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    properties = document.core_properties
    properties.created = _fixed_datetime()
    properties.modified = _fixed_datetime()
    document.add_heading("Modern Office DOCX Fixture", level=1)
    document.add_paragraph("DOCX intro alpha marker.")
    document.add_heading("DOCX Section Two", level=2)
    document.add_paragraph("DOCX body beta marker follows the heading.")
    document.add_paragraph("DOCX bullet one", style="List Bullet")
    document.add_paragraph("DOCX bullet two", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "DOCX TABLE KEY"
    table.cell(0, 1).text = "DOCX TABLE VALUE"
    table.cell(1, 0).text = "docx-cell-a"
    table.cell(1, 1).text = "docx-cell-b"
    document.add_paragraph("Проверка русского текста в DOCX.")
    document.add_paragraph("DOCX image caption before marker image.")
    document.add_picture(str(marker), width=Inches(1.6))
    document.save(str(path))


def _build_xlsx(path: Path, marker: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as ExcelImage
    from openpyxl.styles import Font

    workbook = Workbook()
    workbook.properties.created = _fixed_datetime()
    # openpyxl rewrites `modified` on save, so pin it by patching the writer.
    workbook.properties.modified = _fixed_datetime()
    sheet = workbook.active
    sheet.title = "Qualification"
    sheet["A1"] = "XLSX CELL KEY"
    sheet["B1"] = "XLSX CELL VALUE"
    sheet["A2"] = "xlsx-alpha"
    sheet["B2"] = "xlsx-beta"
    sheet["A3"] = "XLSX final row marker"
    sheet["A4"] = "Проверка русского текста в XLSX."
    sheet["A1"].font = Font(bold=True)
    sheet.add_image(ExcelImage(str(marker)), "D2")
    workbook.save(str(path))


def _build_pptx(path: Path, marker: Path) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    properties = presentation.core_properties
    properties.created = _fixed_datetime()
    properties.modified = _fixed_datetime()

    first = presentation.slides.add_slide(presentation.slide_layouts[1])
    first.shapes.title.text = "Modern Office PPTX Fixture"
    first.placeholders[1].text = "PPTX intro alpha marker.\nPPTX bullet beta marker."

    second = presentation.slides.add_slide(presentation.slide_layouts[1])
    second.shapes.title.text = "PPTX Second Slide"
    second.placeholders[1].text = (
        "PPTX second slide gamma marker.\nПроверка русского текста в PPTX."
    )
    second.shapes.add_picture(str(marker), Inches(1), Inches(4), width=Inches(1.6))

    third = presentation.slides.add_slide(presentation.slide_layouts[1])
    third.shapes.title.text = "PPTX Third Slide"
    third.placeholders[1].text = "PPTX final delta marker."

    presentation.save(str(path))


def generate_fixtures(directory: Path) -> dict[str, Path]:
    """Write the DOCX/XLSX/PPTX fixtures and the marker image.

    Fixture generation is the only part that needs the Office libraries Docling
    already depends on; the qualification checks themselves are standard
    library only.
    """

    directory.mkdir(parents=True, exist_ok=True)
    marker = _write_marker(directory)
    builders = {"docx": _build_docx, "xlsx": _build_xlsx, "pptx": _build_pptx}
    try:
        import docx  # noqa: F401
        import openpyxl  # noqa: F401
        import pptx  # noqa: F401
    except ImportError as exc:
        raise OfficeQualifyError(
            "fixture generation needs python-docx, python-pptx and openpyxl; "
            "run the helper with the media-import environment"
        ) from exc
    paths: dict[str, Path] = {}
    for route, builder in builders.items():
        path = directory / FIXTURE_NAMES[route]
        builder(path, marker)
        _normalize_zip_timestamps(path)
        paths[route] = path
    return paths


def stage_fixtures(
    run_root: Path, fixtures_dir: Path | None, notes: list[str]
) -> dict[str, Path]:
    if fixtures_dir is None:
        directory = run_root / FIXTURES_DIR_NAME
        paths = generate_fixtures(directory)
        notes.append("fixtures_generated")
        return paths
    directory = fixtures_dir.expanduser().resolve()
    if not directory.is_dir():
        raise OfficeQualifyError("--fixtures-dir must be a directory")
    paths = {}
    for route, name in FIXTURE_NAMES.items():
        path = directory / name
        if not path.is_file():
            raise OfficeQualifyError(f"missing pre-generated fixture: {name}")
        paths[route] = path
    if not (directory / MARKER_NAME).is_file():
        raise OfficeQualifyError(f"missing pre-generated fixture: {MARKER_NAME}")
    notes.append("fixtures_provided")
    return paths


@dataclass(frozen=True)
class OfficeRoute:
    name: str
    spec: FixtureSpec
    source: Path
    marker: Path
    route: Any

    @classmethod
    def build(cls, spec: FixtureSpec, source: Path, marker: Path) -> OfficeRoute:
        route = qual.Route(
            spec.route,
            str(source),
            f"synthetic_{spec.route}",
            "document",
            "document",
            expected_name=source.name,
        )
        return cls(spec.route, spec, source, marker, route)


@dataclass(frozen=True)
class RunContext:
    media_import: tuple[str, ...]
    run_root: Path
    environment: dict[str, str]
    timeout_seconds: float
    redactor: Any
    marker_size: tuple[int, int]


@dataclass
class RouteState:
    output_hash: str | None = None
    assets: dict[str, str] = field(default_factory=dict)


def _command(route: OfficeRoute, stage: str, context: RunContext) -> list[str]:
    base = [
        str(route.source),
        "--vault-root",
        str(context.run_root),
        "--output-dir",
        f"corpus-{route.name}",
        "--cache-dir",
        str(context.run_root / f"cache-{route.name}"),
        "--json",
    ]
    if stage == "inspect":
        return [*context.media_import, "inspect", *base]
    if stage == "dry-run":
        return [*context.media_import, "import", *base, "--dry-run"]
    if stage == "confirmed":
        return [*context.media_import, "import", *base, "--confirmed"]
    if stage == "resume":
        return [*context.media_import, "import", *base, "--confirmed", "--resume"]
    if stage == "validate":
        return [
            *context.media_import,
            "validate",
            "--output-dir",
            str(context.run_root / f"corpus-{route.name}"),
            "--json",
        ]
    raise ValueError(f"unknown stage: {stage}")


def _path_without_soffice(notes: list[str]) -> str:
    entries = os.environ.get("PATH", "").split(os.pathsep)
    names = ("soffice", "soffice.exe", "libreoffice", "libreoffice.exe")
    kept = [
        entry
        for entry in entries
        if not any((Path(entry) / name).is_file() for name in names)
    ]
    hidden = len(entries) - len(kept)
    if hidden:
        notes.append("soffice_hidden_from_path")
    return os.pathsep.join(kept)


def _build_environment(run_root: Path, notes: list[str]) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MEDIA_IMPORT_") and not qual.SENSITIVE_ENVIRONMENT.search(key)
    }
    for key in (
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_DATASETS_OFFLINE",
    ):
        environment.pop(key, None)
    temporary = run_root / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            "PATH": _path_without_soffice(notes),
            "TMPDIR": str(temporary),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            "MEDIA_IMPORT_DOCLING_DEVICE": "cpu",
            "MEDIA_IMPORT_OFFICE_FALLBACK": "none",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
        }
    )
    return environment


def _build_redactor(run_root: Path, media_import: tuple[str, ...]) -> Any:
    values: set[str] = set()
    for path in (run_root, Path.home(), Path.cwd()):
        values.add(str(path))
        values.add(path.as_posix())
        values.add(str(path).replace("\\", "/"))
    values.add(FIXTURES_DIR_NAME)
    for name in (*FIXTURE_NAMES.values(), MARKER_NAME):
        values.add(name)
    for value in media_import:
        values.add(value)
    secrets = tuple(
        sorted(
            (value for value in values if value and len(value) >= 3),
            key=len,
            reverse=True,
        )
    )
    return qual.Redactor(secrets)


def _dependency_versions() -> dict[str, str | None]:
    from importlib import metadata

    versions: dict[str, str | None] = {
        "python": platform.python_version(),
    }
    for package in (
        "docling",
        "docling-core",
        "python-docx",
        "python-pptx",
        "openpyxl",
        "pro-ledin-media-import",
    ):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _line_index(lines: list[str], needle: str) -> int | None:
    for index, line in enumerate(lines):
        if needle in line:
            return index
    return None


def _heading_levels(lines: list[str], headings: tuple[str, ...]) -> list[int]:
    levels: list[int] = []
    for heading in headings:
        found = None
        for line in lines:
            match = re.match(r"^(#{1,6})\s+(.*\S)\s*$", line.strip())
            if match and match.group(2) == heading:
                found = len(match.group(1))
                break
        if found is None:
            return []
        levels.append(found)
    return levels


def _text_evidence(
    spec: FixtureSpec, body: str, marker_size: tuple[int, int]
) -> tuple[dict[str, bool], list[str], list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []
    notes: list[str] = []
    lines = body.splitlines()

    positions = [_line_index(lines, phrase) for phrase in spec.phrases]
    checks["office_text_phrases"] = all(position is not None for position in positions)
    found_positions = [position for position in positions if position is not None]
    checks["office_text_order"] = positions == sorted(
        position if position is not None else -1 for position in positions
    ) and bool(found_positions)

    levels = _heading_levels(lines, spec.headings) if spec.headings else []
    checks["office_structure_headings"] = bool(levels) if spec.headings else True
    if spec.headings and levels:
        if spec.heading_relation == "increasing_levels":
            checks["office_structure_headings"] = all(
                left < right for left, right in zip(levels, levels[1:], strict=False)
            )
        elif spec.heading_relation == "same_level":
            checks["office_structure_headings"] = len(set(levels)) == 1

    checks["office_structure_bullets"] = all(
        any(line.strip().startswith(("- ", "* ")) and bullet in line for line in lines)
        for bullet in spec.bullets
    )

    table_positions: list[int] = []
    table_ok = True
    for expected in spec.table_rows:
        cells = [cell for cell in expected if cell]
        position = None
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            if all(cell in stripped for cell in cells):
                position = index
                break
        if position is None:
            table_ok = False
            break
        table_positions.append(position)
    if table_positions:
        table_ok = table_ok and table_positions == sorted(table_positions)
    checks["office_structure_table"] = table_ok if spec.table_rows else True

    references = IMAGE_REFERENCE.findall(body)
    checks["office_image_reference"] = bool(references) if spec.image_required else True
    if spec.image_required and references:
        # Docling's referenced mode links the managed asset under
        # `<stem>_artifacts/`, never an external or absolute path.
        checks["office_image_reference"] = any(
            "_artifacts/" in path and not path.startswith(("/", "http://", "https://"))
            for path in references
        )
        if spec.image_after is not None:
            anchor = _line_index(lines, spec.image_after)
            image_line = _line_index(lines, references[0])
            checks["office_image_placement_after"] = (
                anchor is not None and image_line is not None and image_line > anchor
            )
        if spec.image_before is not None:
            anchor = _line_index(lines, spec.image_before)
            image_line = _line_index(lines, references[0])
            checks["office_image_placement_before"] = (
                anchor is not None and image_line is not None and image_line < anchor
            )
    if spec.image_required:
        marker_note = f"marker_{marker_size[0]}x{marker_size[1]}"
        notes.append(marker_note)
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, notes


def _asset_evidence(
    item: dict[str, Any],
    output_root: Path,
    body: str,
    marker_size: tuple[int, int],
) -> tuple[dict[str, bool], list[str], list[str], dict[str, str]]:
    checks: dict[str, bool] = {
        "office_image_mode": item.get("office_image_mode") == "referenced",
        "office_image_asset_present": False,
        "office_image_asset_hash": False,
        "office_image_asset_size": False,
        "office_image_asset_media_type": False,
        "office_image_dimensions": False,
        "office_image_markdown_link": False,
    }
    reasons: list[str] = []
    notes: list[str] = []
    assets = item.get("assets")
    if not isinstance(assets, list):
        assets = []
    asset_hashes: dict[str, str] = {}
    if assets:
        asset = assets[0] if isinstance(assets[0], dict) else {}
        raw_path = str(asset.get("path") or "")
        expected_hash = str(asset.get("sha256") or "")
        expected_size = asset.get("size")
        if raw_path:
            artifact = (output_root / raw_path).resolve()
            if artifact.is_relative_to(output_root.resolve()) and artifact.is_file():
                checks["office_image_asset_present"] = True
                data = artifact.read_bytes()
                actual_hash = qual._output_hash(artifact)
                checks["office_image_asset_hash"] = bool(expected_hash) and (
                    actual_hash == expected_hash
                )
                checks["office_image_asset_size"] = (
                    isinstance(expected_size, int) and expected_size == len(data)
                )
                checks["office_image_asset_media_type"] = asset.get("media_type") == "image/png"
                checks["office_image_dimensions"] = _png_size(data) == marker_size
                checks["office_image_markdown_link"] = raw_path in body
                if actual_hash == expected_hash:
                    asset_hashes[raw_path] = actual_hash
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, notes, asset_hashes


def _manifest_evidence(
    route: OfficeRoute,
    stage: str,
    context: RunContext,
    previous: RouteState | None,
) -> tuple[
    dict[str, bool],
    list[str],
    list[dict[str, Any]],
    list[str],
    RouteState | None,
]:
    checks: dict[str, bool] = {
        "manifest_present": False,
        "manifest_schema": False,
        "manifest_timestamps": False,
        "item_found": False,
        "item_kind": False,
        "item_complete": False,
        "no_failed_items": False,
        "conversion_route_docling": False,
        "validation_not_failed": False,
        "output_present": False,
        "output_frontmatter": False,
        "output_hash": False,
        "output_body": False,
    }
    reasons: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    notes: list[str] = []
    output_root = context.run_root / f"corpus-{route.name}"
    manifest_path = output_root / "manifest.json"
    state: RouteState | None = None
    if not manifest_path.is_file():
        return checks, ["missing_manifest"], diagnostics, notes, None
    checks["manifest_present"] = True
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return checks, ["unreadable_manifest"], diagnostics, notes, None
    if not isinstance(manifest, dict):
        return checks, ["invalid_manifest"], diagnostics, notes, None
    checks["manifest_schema"] = manifest.get("schema_version") == 1
    created = qual._parse_timestamp(manifest.get("created_at"))
    updated = qual._parse_timestamp(manifest.get("updated_at"))
    checks["manifest_timestamps"] = (
        created is not None and updated is not None and updated >= created
    )
    items = manifest.get("items")
    if not isinstance(items, list):
        items = []
    item = qual._find_item(items, route.route)
    checks["item_found"] = item is not None
    if item is None:
        for name, value in checks.items():
            if not value:
                reasons.append(f"check_failed:{name}")
        return checks, reasons, diagnostics, notes, None

    checks["item_kind"] = item.get("kind") == "document"
    checks["item_complete"] = item.get("status") == "complete"
    checks["no_failed_items"] = all(
        not isinstance(value, dict)
        or value.get("status") not in {"failed", "conflict", "blocked", "unsupported"}
        for value in items
    )
    checks["conversion_route_docling"] = item.get("conversion_route") == "docling"
    validation = manifest.get("validation")
    checks["validation_not_failed"] = (
        isinstance(validation, dict)
        and validation.get("status") in {"clean", "warning"}
        and not validation.get("errors")
    )
    if isinstance(validation, dict) and validation.get("status") == "warning":
        notes.append("validation_warning")
    if item.get("conversion_route") not in {None, "docling"}:
        notes.append(f"fallback_route_{item.get('conversion_route')}")

    content = ""
    artifact_hash: str | None = None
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
            artifact_hash = qual._output_hash(artifact)
            expected_hash = item.get("output_sha256")
            checks["output_hash"] = bool(expected_hash) and expected_hash == artifact_hash
            body = qual.FRONTMATTER.sub("", content, count=1)
            checks["output_body"] = bool(qual._body_text(content))
            text_checks, text_reasons, text_notes = _text_evidence(
                route.spec, body, context.marker_size
            )
            checks.update(text_checks)
            reasons.extend(text_reasons)
            notes.extend(text_notes)
            if route.spec.image_required:
                asset_checks, asset_reasons, asset_notes, asset_hashes = _asset_evidence(
                    item, output_root, body, context.marker_size
                )
                checks.update(asset_checks)
                reasons.extend(asset_reasons)
                notes.extend(asset_notes)
            else:
                asset_hashes = {}
            state = RouteState(artifact_hash, asset_hashes)
            if stage == "resume":
                checks["resume_resumed"] = item.get("resumed") is True
                checks["resume_output_unchanged"] = (
                    previous is not None
                    and previous.output_hash is not None
                    and artifact_hash == previous.output_hash
                )
                if route.spec.image_required:
                    checks["resume_asset_unchanged"] = (
                        previous is not None
                        and bool(previous.assets)
                        and previous.assets == asset_hashes
                    )
                else:
                    checks["resume_asset_unchanged"] = True
                if item.get("resumed") is not True:
                    notes.append("resume_not_recorded")

    if item.get("status") in {"blocked", "failed", "conflict", "unsupported"}:
        for error in qual._item_error_texts(item):
            reasons.append(f"item_error:{str(error)[:120]}")
        diagnostics.extend(qual._classify_item_errors(item, context.redactor))
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics, notes, state


def _inspect_checks(
    route: OfficeRoute,
    stage: str,
    payload: dict[str, Any] | None,
    redactor: Any,
) -> tuple[dict[str, bool], list[str], list[dict[str, Any]]]:
    checks: dict[str, bool] = {
        "json_valid": payload is not None,
        "source_kind_ok": False,
        "document_count": False,
        "fixture_listed": False,
        "no_error_diagnostics": True,
        "no_conflict_groups": True,
        "would_write_manifest": False,
    }
    reasons: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    if payload is None:
        return checks, ["invalid_json"], diagnostics
    source = payload.get("source")
    checks["source_kind_ok"] = isinstance(source, dict) and source.get("kind") == "file"
    counts = payload.get("counts")
    checks["document_count"] = (
        isinstance(counts, dict) and int(counts.get("document", 0) or 0) > 0
    )
    items = payload.get("items")
    if not isinstance(items, list):
        items = []
    checks["fixture_listed"] = any(
        isinstance(item, dict)
        and Path(str(item.get("source_path") or "")).name == FIXTURE_NAMES[route.name]
        and item.get("kind") == "document"
        and item.get("extension") == route.spec.extension
        for item in items
    )
    diagnostics = qual._normalize_diagnostics(payload.get("diagnostics"), redactor)
    checks["no_error_diagnostics"] = not any(
        item["level"] == "error" for item in diagnostics
    )
    checks["no_soffice_diagnostic"] = not any(
        item.get("code") == "MISSING_SOFFICE" for item in diagnostics
    )
    checks["no_conflict_groups"] = not payload.get("conflict_groups", [])
    would_write = payload.get("would_write", [])
    checks["would_write_manifest"] = (
        isinstance(would_write, list) and "manifest.json" in would_write
    )
    if stage == "dry-run":
        checks["dry_run_flag"] = payload.get("dry_run") is True
        checks["no_unresolved_conflicts"] = payload.get("unresolved_conflicts") == []
    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons, diagnostics


def _check_result(
    stage: str,
    outcome: Any,
    checks: dict[str, bool],
    reasons: list[str],
    diagnostics: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    reasons = list(dict.fromkeys(reasons))
    blockers = [
        item for item in diagnostics if qual._is_blocker(item["code"], route=None)
    ]
    if outcome.timed_out:
        return "fail", [*reasons, "timeout"]
    allowed = (0, 1) if stage in {"confirmed", "validate", "resume"} else (0,)
    passed = all(value for value in checks.values())
    if outcome.returncode not in allowed:
        if blockers:
            return "blocked", reasons or ["nonzero_exit"]
        return "fail", reasons or ["nonzero_exit"]
    if not passed:
        if blockers:
            return "blocked", reasons
        return "fail", reasons
    return "pass", reasons


def _run_stage(
    route: OfficeRoute,
    stage: str,
    context: RunContext,
    previous: RouteState | None = None,
) -> tuple[Any, RouteState | None]:
    command = _command(route, stage, context)
    qual._progress(route.name, stage, "start")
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
        qual._progress(route.name, stage, result.status)
        return result, None
    payload = qual._parse_json(outcome.stdout)
    state: RouteState | None = None
    notes: list[str] = []
    try:
        if stage in {"inspect", "dry-run"}:
            checks, reasons, diagnostics = _inspect_checks(
                route, stage, payload, context.redactor
            )
        elif stage == "validate":
            checks, reasons, diagnostics = qual._validate_checks(payload)
        else:
            checks, reasons, diagnostics, notes, state = _manifest_evidence(
                route, stage, context, previous
            )
        diagnostics = [
            *diagnostics,
            *qual._classify_blocker_text(f"{outcome.stderr}\n{outcome.stdout}"),
        ]
        status, reasons = _check_result(stage, outcome, checks, reasons, diagnostics)
        stage_notes: list[str] = [*notes]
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
        route.name,
        stage,
        status,
        exit_code=outcome.returncode,
        seconds=f"{outcome.wall_seconds:.1f}",
    )
    return result, state


def _skipped(stage: str, reason: str) -> Any:
    return qual.StageResult(stage=stage, status="skipped", reasons=[reason])


def _route_result(route: OfficeRoute, stages: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = qual._route_result(route.route, stages)
    return result


def _run_route(route: OfficeRoute, context: RunContext) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    stages["inspect"], _ = _run_stage(route, "inspect", context)
    if stages["inspect"].status != "pass":
        for stage in STAGES[1:]:
            stages[stage] = _skipped(stage, "inspect_not_passed")
        return _route_result(route, stages)
    stages["dry-run"], _ = _run_stage(route, "dry-run", context)
    if stages["dry-run"].status != "pass":
        for stage in STAGES[2:]:
            stages[stage] = _skipped(stage, "dry_run_not_passed")
        return _route_result(route, stages)
    stages["confirmed"], confirmed_state = _run_stage(route, "confirmed", context)
    output_dir = context.run_root / f"corpus-{route.name}"
    if stages["confirmed"].status == "blocked":
        stages["validate"] = _skipped("validate", "confirmed_import_blocked")
    elif (output_dir / "manifest.json").is_file():
        stages["validate"], _ = _run_stage(route, "validate", context)
    else:
        stages["validate"] = _skipped("validate", "missing_manifest")
    if stages["confirmed"].status == "pass" and stages["validate"].status == "pass":
        stages["resume"], _ = _run_stage(
            route, "resume", context, previous=confirmed_state
        )
    else:
        stages["resume"] = _skipped("resume", "prior_stage_not_passed")
    return _route_result(route, stages)


def _run_route_safe(route: OfficeRoute, context: RunContext) -> dict[str, Any]:
    try:
        return _run_route(route, context)
    except Exception as exc:
        stages = {stage: _skipped(stage, "unexpected_error") for stage in STAGES}
        stages["inspect"] = qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(
                f"route failed: {type(exc).__name__}"
            )[:300],
        )
        qual._progress(route.name, "route", "fail", error=type(exc).__name__)
        return _route_result(route, stages)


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


def _build_summary(
    route_results: list[dict[str, Any]],
    notes: list[str],
    fixtures_info: dict[str, Any],
    versions: dict[str, str | None],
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
        "script": "qualify_office_windows",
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
        "dependency_versions": dict(sorted(versions.items())),
        "fixtures": fixtures_info,
        "routes": route_results,
        "dependency_blockers": dependency_blockers,
        "totals": totals,
        "warnings": list(dict.fromkeys(notes)),
        "artifacts_kept": False,
        "cleanup_incomplete": [],
    }


def _selected_routes(values: list[str]) -> set[str]:
    selected: set[str] = set()
    for value in values:
        selected.update(part.strip() for part in value.split(",") if part.strip())
    return selected


def run(args: argparse.Namespace) -> int:
    run_root = args.run_root.expanduser().resolve()
    if run_root.exists():
        raise OfficeQualifyError("Use a new run root.")
    timeout_seconds = _positive_float(args.timeout_seconds, "timeout_seconds")
    media_import = qual._resolve_media_import(args.media_import)
    selected = _selected_routes(args.only)
    unknown = sorted(selected - set(FIXTURE_SPECS))
    if unknown:
        raise OfficeQualifyError("unknown routes: " + ", ".join(unknown))
    routes_to_run = [
        name for name in FIXTURE_SPECS if not selected or name in selected
    ]
    if not routes_to_run:
        raise OfficeQualifyError("no routes selected")

    run_root.mkdir(parents=True, exist_ok=False)
    notes: list[str] = []
    try:
        fixture_paths = stage_fixtures(run_root, args.fixtures_dir, notes)
        marker = (
            args.fixtures_dir.expanduser().resolve() / MARKER_NAME
            if args.fixtures_dir is not None
            else run_root / FIXTURES_DIR_NAME / MARKER_NAME
        )
        marker_size = _png_size(marker.read_bytes()) if marker.is_file() else None
        if marker_size != MARKER_SIZE:
            raise OfficeQualifyError("fixture marker image has unexpected dimensions")
        environment = _build_environment(run_root, notes)
        redactor = _build_redactor(run_root, media_import)
        context = RunContext(
            media_import=media_import,
            run_root=run_root,
            environment=environment,
            timeout_seconds=timeout_seconds,
            redactor=redactor,
            marker_size=marker_size,
        )
        routes = [
            OfficeRoute.build(FIXTURE_SPECS[name], fixture_paths[name], marker)
            for name in routes_to_run
        ]
        route_results = [_run_route_safe(route, context) for route in routes]
        fixtures_info = {
            "generated": args.fixtures_dir is None,
            "routes": list(routes_to_run),
            "marker": {
                "format": "png",
                "width": marker_size[0],
                "height": marker_size[1],
                "sha256": qual._output_hash(marker),
            },
            "soffice_hidden": "soffice_hidden_from_path" in notes,
        }
        summary = _build_summary(
            route_results,
            notes,
            fixtures_info,
            _dependency_versions(),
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
    except (OfficeQualifyError, qual.QualifyError) as exc:
        print(f"qualify_office_windows: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("qualify_office_windows: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            f"qualify_office_windows: internal error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
