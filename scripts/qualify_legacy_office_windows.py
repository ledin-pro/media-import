#!/usr/bin/env python3
"""Native qualification helper for legacy Office (DOC, XLS, PPT) conversions.

Approved scope: ``.scratch/windows-office-ocr/spec.md`` item 3. Legacy Office
import converts a binary Office 97-2003 file to its Open XML sibling through a
headless ``soffice`` and then parses it with Docling. This helper proves that
route end to end without installing anything and without touching a Windows
host from here.

What it does:

- builds small synthetic ``.docx``/``.xlsx``/``.pptx`` sources, converts them to
  genuine legacy ``.doc``/``.xls``/``.ppt`` binaries with the external
  LibreOffice already on the machine, using one throwaway profile per
  conversion (``-env:UserInstallation=...``) and ``--headless``;
- proves each generated binary is a real Compound File Binary container with the
  expected module stream (``WordDocument``, ``Workbook``, ``PowerPoint
  Document``) and without macro or embedded-object storages, using a standard
  library scanner;
- runs the same five stages as the sibling harnesses through the real
  ``media-import`` executable: ``inspect``, ``import --dry-run``,
  ``import --confirmed``, ``validate`` and ``import --confirmed --resume``;
- checks fixture-specific text, supported structure and order, validation and
  resume evidence in the manifest and the generated Markdown, not from exit
  codes alone;
- records whether the default LibreOffice profile was created, so an isolated
  profile is verified rather than assumed.

Fixture transfer: ``--emit-fixtures DIR`` writes the three binaries plus
``fixtures.json`` (sizes, SHA-256, module stream, macro-free flag) so another
host can be qualified with ``--fixtures-dir DIR``. Generated binaries are not
committed here; the Windows host only needs the directory, copied as-is.

Reuse: process execution, JSON parsing, redaction, manifest helpers and the
stage-result shape come from the sibling ``qualify_windows.py`` harness.

Privacy: the summary contains route/stage outcomes, check flags, dependency
codes, versions and redacted error hints. It never contains paths, file names,
document text or host/user names. Generated artifacts are removed unless
``--keep-artifacts`` is passed.

Exit codes:
  0  every selected route passed, or fixtures were emitted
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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPT_VERSION = "0.1.0"
STAGES = ("inspect", "dry-run", "confirmed", "validate", "resume")
FIXTURES_DIR_NAME = "office legacy тест"
FIXTURE_NAMES = {
    "doc": "legacy-report.doc",
    "xls": "legacy-sheet.xls",
    "ppt": "legacy-slides.ppt",
}
MODULE_STREAMS = {
    "doc": "WordDocument",
    "xls": "Workbook",
    "ppt": "PowerPoint Document",
}
SOURCE_FORMATS = {
    "doc": ("docx", "MS Word 97"),
    "xls": ("xlsx", "MS Excel 97"),
    "ppt": ("pptx", "MS PowerPoint 97"),
}
FORBIDDEN_STORAGES = (
    "vba",
    "_vba_project",
    "macros",
    "objectpool",
    "mbd",
)
CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ENDOFCHAIN = 0xFFFFFFFE
FREESECT = 0xFFFFFFFF
MARKER_SIZE = (96, 48)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

HERE = Path(__file__).resolve().parent


def _load_harness() -> Any:
    spec = importlib.util.spec_from_file_location("qualify_windows", HERE / "qualify_windows.py")
    if spec is None or spec.loader is None:
        raise SystemExit("qualify_legacy_office_windows: qualify_windows.py not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["qualify_windows"] = module
    spec.loader.exec_module(module)
    return module


qual = _load_harness()

# The fourth and fifth stages differ from the sibling harnesses only by name.
qual.STAGES = STAGES


class LegacyQualifyError(ValueError):
    """Raised for invalid qualification configuration or fixtures."""


@dataclass(frozen=True)
class FixtureSpec:
    route: str
    extension: str
    module: str
    phrases: tuple[str, ...]
    headings: tuple[str, ...] = ()
    heading_relation: str | None = None
    bullets: tuple[str, ...] = ()
    table_rows: tuple[tuple[str, ...], ...] = ()


FIXTURE_SPECS = {
    "doc": FixtureSpec(
        route="doc",
        extension=".doc",
        module=MODULE_STREAMS["doc"],
        phrases=(
            "Legacy Office DOC Fixture",
            "DOC intro alpha marker.",
            "DOC Section Two",
            "DOC body beta marker follows the heading.",
            "DOC bullet one",
            "DOC bullet two",
            "DOC TABLE KEY",
            "doc-cell-a",
            "Проверка русского текста в DOC.",
        ),
        headings=("Legacy Office DOC Fixture", "DOC Section Two"),
        heading_relation="increasing_levels",
        bullets=("DOC bullet one", "DOC bullet two"),
        table_rows=(
            ("DOC TABLE KEY", "DOC TABLE VALUE"),
            ("doc-cell-a", "doc-cell-b"),
        ),
    ),
    "xls": FixtureSpec(
        route="xls",
        extension=".xls",
        module=MODULE_STREAMS["xls"],
        phrases=(
            "XLS CELL KEY",
            "XLS CELL VALUE",
            "xls-alpha",
            "xls-beta",
            "XLS final row marker",
            "Проверка русского текста в XLS.",
        ),
        table_rows=(
            ("XLS CELL KEY", "XLS CELL VALUE"),
            ("xls-alpha", "xls-beta"),
            ("XLS final row marker",),
            ("Проверка русского текста в XLS.",),
        ),
    ),
    "ppt": FixtureSpec(
        route="ppt",
        extension=".ppt",
        module=MODULE_STREAMS["ppt"],
        phrases=(
            "Legacy Office PPT Fixture",
            "PPT intro alpha marker.",
            "PPT bullet beta marker.",
            "PPT Second Slide",
            "PPT second slide gamma marker.",
            "Проверка русского текста в PPT.",
            "PPT Third Slide",
            "PPT final delta marker.",
        ),
        headings=(
            "Legacy Office PPT Fixture",
            "PPT Second Slide",
            "PPT Third Slide",
        ),
        heading_relation="same_level",
        bullets=(
            "PPT intro alpha marker.",
            "PPT bullet beta marker.",
            "PPT second slide gamma marker.",
            "Проверка русского текста в PPT.",
            "PPT final delta marker.",
        ),
    ),
}


@dataclass(frozen=True)
class FixtureEvidence:
    route: str
    ok: bool
    cfb: bool
    macro_free: bool
    module_present: bool
    streams: tuple[str, ...] = ()
    macros: tuple[str, ...] = ()
    size: int = 0
    sha256: str | None = None
    reason: str | None = None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Qualify legacy Office (DOC/XLS/PPT) through headless soffice and "
            "Docling. Generates genuine legacy fixtures from synthetic open "
            "formats, then checks inspect, dry run, confirmed import, validation "
            "and resume evidence."
        )
    )
    parser.add_argument(
        "--media-import",
        help="media-import executable, .py entry point, or command on PATH",
    )
    parser.add_argument(
        "--run-root",
        type=Path,
        help="new run directory for staged fixtures and outputs",
    )
    parser.add_argument(
        "--soffice",
        help=(
            "external soffice/libreoffice executable "
            "(default: PATH, then the macOS application path)"
        ),
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        help=(
            "use pre-generated fixtures instead of converting them "
            f"(expects {', '.join(FIXTURE_NAMES.values())} and fixtures.json "
            "is optional)"
        ),
    )
    parser.add_argument(
        "--emit-fixtures",
        type=Path,
        metavar="DIR",
        help="write the three genuine legacy fixtures plus fixtures.json and exit",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ROUTE",
        help="run only these routes: doc, xls, ppt (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=900.0,
        help="bounded timeout for every stage and conversion command (default 900)",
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
        raise LegacyQualifyError(f"{name} must be a positive number")
    return parsed


def _fixed_datetime() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    import zlib

    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def marker_png() -> bytes:
    """Return a deterministic RGB PNG used only to prove images are ignored."""

    import zlib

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


def _cfb_entries(data: bytes) -> tuple[list[str], dict[str, int]]:
    if len(data) < 512 or not data.startswith(CFB_MAGIC):
        raise LegacyQualifyError("not a Compound File Binary container")
    major_version = struct.unpack_from("<H", data, 26)[0]
    sector_shift = struct.unpack_from("<H", data, 30)[0]
    if sector_shift not in (9, 12):
        raise LegacyQualifyError("unsupported CFB sector size")
    # The sector size must agree with the major version: version 3 is 512-byte
    # sectors, version 4 is 4096-byte sectors. A mismatch means the geometry is
    # inconsistent, so refuse it instead of reading sectors at the wrong offset.
    expected_shift = 9 if major_version == 3 else 12 if major_version == 4 else None
    if expected_shift is None or sector_shift != expected_shift:
        raise LegacyQualifyError("inconsistent CFB sector geometry")
    sector = 1 << sector_shift
    fat_sector_count = struct.unpack_from("<I", data, 44)[0]
    first_directory = struct.unpack_from("<I", data, 48)[0]
    first_difat = struct.unpack_from("<I", data, 68)[0]
    difat_count = struct.unpack_from("<I", data, 72)[0]

    difat: list[int] = []
    for index in range(109):
        value = struct.unpack_from("<I", data, 76 + index * 4)[0]
        if value != FREESECT:
            difat.append(value)
    current = first_difat
    seen_difat = 0
    while current not in (ENDOFCHAIN, FREESECT) and seen_difat <= difat_count:
        offset = _sector_offset(current, sector)
        if offset + sector > len(data):
            raise LegacyQualifyError("CFB DIFAT sector is out of range")
        entries = (sector // 4) - 1
        for index in range(entries):
            value = struct.unpack_from("<I", data, offset + index * 4)[0]
            if value != FREESECT:
                difat.append(value)
        current = struct.unpack_from("<I", data, offset + entries * 4)[0]
        seen_difat += 1
    if len(difat) < fat_sector_count:
        raise LegacyQualifyError("CFB FAT is truncated")

    fat: list[int] = []
    for sector_id in difat[:fat_sector_count]:
        offset = _sector_offset(sector_id, sector)
        if offset + sector > len(data):
            raise LegacyQualifyError("CFB FAT sector is out of range")
        fat.extend(struct.unpack_from(f"<{sector // 4}I", data, offset))

    entries: list[tuple[str, int]] = []
    current = first_directory
    seen: set[int] = set()
    while current not in (ENDOFCHAIN, FREESECT):
        if current in seen or current >= len(fat):
            raise LegacyQualifyError("CFB directory chain is invalid")
        seen.add(current)
        offset = _sector_offset(current, sector)
        if offset + sector > len(data):
            raise LegacyQualifyError("CFB directory sector is out of range")
        for index in range(sector // 128):
            base = offset + index * 128
            name_length = struct.unpack_from("<H", data, base + 64)[0]
            obj_type = data[base + 66]
            if obj_type not in (1, 2, 5) or name_length < 2 or name_length > 64:
                continue
            raw = data[base : base + name_length - 2]
            name = raw.decode("utf-16-le", errors="replace")
            entries.append((name, obj_type))
        current = fat[current]
    names = [name for name, _ in entries]
    types = dict(entries)
    return names, types


def _sector_offset(sector_id: int, sector: int) -> int:
    # Sector #0 begins one header sector into the file: 512 bytes for version 3
    # and 4096 bytes for version 4 (the 512-byte header is zero-padded).
    return sector + sector_id * sector


def verify_legacy_fixture_bytes(data: bytes, extension: str) -> FixtureEvidence:
    """Classify fixture bytes as a safe legacy Office binary for ``extension``."""

    route = extension.lstrip(".").casefold()
    spec = FIXTURE_SPECS.get(route)
    if spec is None:
        raise LegacyQualifyError(f"unknown legacy Office extension: {extension}")
    import hashlib

    sha256 = hashlib.sha256(data).hexdigest()
    if not data.startswith(CFB_MAGIC):
        return FixtureEvidence(
            route=route,
            ok=False,
            cfb=False,
            macro_free=False,
            module_present=False,
            size=len(data),
            sha256=sha256,
            reason="not_cfb",
        )
    names, types = _cfb_entries(data)
    macros = tuple(
        name for name in names if any(marker in name.casefold() for marker in FORBIDDEN_STORAGES)
    )
    # The module entry must be an actual stream (object type 2); a storage of the
    # same name does not hold the document body.
    module_present = any(
        name.casefold() == spec.module.casefold() and types.get(name) == 2
        for name in names
    )
    reason = None
    if macros:
        reason = "macro_or_embedded_storage"
    elif not module_present:
        reason = "missing_module_stream"
    return FixtureEvidence(
        route=route,
        ok=not macros and module_present,
        cfb=True,
        macro_free=not macros,
        module_present=module_present,
        streams=tuple(names),
        macros=macros,
        size=len(data),
        sha256=sha256,
        reason=reason,
    )


def verify_legacy_fixture(path: Path, extension: str) -> FixtureEvidence:
    return verify_legacy_fixture_bytes(path.read_bytes(), extension)


def _build_source_docx(path: Path) -> None:
    from docx import Document

    document = Document()
    properties = document.core_properties
    properties.created = _fixed_datetime()
    properties.modified = _fixed_datetime()
    document.add_heading("Legacy Office DOC Fixture", level=1)
    document.add_paragraph("DOC intro alpha marker.")
    document.add_heading("DOC Section Two", level=2)
    document.add_paragraph("DOC body beta marker follows the heading.")
    document.add_paragraph("DOC bullet one", style="List Bullet")
    document.add_paragraph("DOC bullet two", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "DOC TABLE KEY"
    table.cell(0, 1).text = "DOC TABLE VALUE"
    table.cell(1, 0).text = "doc-cell-a"
    table.cell(1, 1).text = "doc-cell-b"
    document.add_paragraph("Проверка русского текста в DOC.")
    document.save(str(path))


def _build_source_xlsx(path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workbook = Workbook()
    workbook.properties.created = _fixed_datetime()
    workbook.properties.modified = _fixed_datetime()
    sheet = workbook.active
    sheet.title = "Qualification"
    sheet["A1"] = "XLS CELL KEY"
    sheet["B1"] = "XLS CELL VALUE"
    sheet["A2"] = "xls-alpha"
    sheet["B2"] = "xls-beta"
    sheet["A3"] = "XLS final row marker"
    sheet["A4"] = "Проверка русского текста в XLS."
    sheet["A1"].font = Font(bold=True)
    workbook.save(str(path))


def _build_source_pptx(path: Path) -> None:
    from pptx import Presentation

    presentation = Presentation()
    properties = presentation.core_properties
    properties.created = _fixed_datetime()
    properties.modified = _fixed_datetime()

    first = presentation.slides.add_slide(presentation.slide_layouts[1])
    first.shapes.title.text = "Legacy Office PPT Fixture"
    first.placeholders[1].text = "PPT intro alpha marker.\nPPT bullet beta marker."

    second = presentation.slides.add_slide(presentation.slide_layouts[1])
    second.shapes.title.text = "PPT Second Slide"
    second.placeholders[1].text = "PPT second slide gamma marker.\nПроверка русского текста в PPT."

    third = presentation.slides.add_slide(presentation.slide_layouts[1])
    third.shapes.title.text = "PPT Third Slide"
    third.placeholders[1].text = "PPT final delta marker."

    presentation.save(str(path))


SOURCE_BUILDERS = {
    "doc": _build_source_docx,
    "xls": _build_source_xlsx,
    "ppt": _build_source_pptx,
}


def _normalize_ooxml_timestamps(path: Path) -> None:
    """Pin OOXML core timestamps so the derived legacy binary is reproducible.

    openpyxl (and python-docx/python-pptx) stamp `docProps/core.xml` with the
    current time. LibreOffice copies those values into the legacy binary's
    SummaryInformation, so two generation runs would otherwise produce
    different SHA-256 values for the same content.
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


def _require_office_libraries() -> None:
    try:
        import docx  # noqa: F401
        import openpyxl  # noqa: F401
        import pptx  # noqa: F401
    except ImportError as exc:
        raise LegacyQualifyError(
            "fixture generation needs python-docx, python-openpyxl and "
            "python-pptx; run the helper with the media-import environment"
        ) from exc


def resolve_soffice(value: str | None) -> tuple[str | None, str]:
    """Return (executable, source). Missing is reported, never installed."""

    if value:
        candidate = Path(value).expanduser()
        if not candidate.is_file():
            return None, "missing"
        return str(candidate.resolve()), "provided"
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found, "path"
    mac = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    if os.name == "posix" and mac.is_file():
        return str(mac), "macos_app"
    return None, "missing"


def soffice_version(executable: str, timeout_seconds: float) -> str | None:
    outcome = qual._execute(
        [executable, "--version"],
        environment=dict(os.environ),
        cwd=Path.cwd(),
        timeout_seconds=min(timeout_seconds, 60.0),
    )
    if outcome.returncode != 0 or outcome.timed_out:
        return None
    text = (outcome.stdout or outcome.stderr or "").strip().splitlines()
    return text[0].strip()[:120] if text else None


def _default_profile_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData/Roaming"
        return root / "LibreOffice"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/LibreOffice"
    return Path.home() / ".config/libreoffice"


def _convert_to_legacy(
    soffice: str,
    source: Path,
    target: str,
    output_dir: Path,
    profile_dir: Path,
    timeout_seconds: float,
) -> Path:
    target_suffix, filter_name = SOURCE_FORMATS[target]
    del target_suffix
    profile_dir.mkdir(parents=True, exist_ok=True)
    command = [
        soffice,
        f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
        "--headless",
        "--convert-to",
        f"{target}:{filter_name}",
        "--outdir",
        str(output_dir),
        str(source),
    ]
    outcome = qual._execute(
        command,
        environment=dict(os.environ),
        cwd=output_dir,
        timeout_seconds=timeout_seconds,
    )
    expected = output_dir / f"{source.stem}.{target}"
    if outcome.timed_out:
        raise LegacyQualifyError("soffice conversion timed out")
    if outcome.returncode != 0 or not expected.is_file():
        raise LegacyQualifyError(
            "soffice conversion failed; the external LibreOffice prerequisite is not usable"
        )
    final = output_dir / FIXTURE_NAMES[target]
    if final != expected:
        os.replace(expected, final)
    return final


def generate_fixtures(
    directory: Path,
    soffice: str,
    timeout_seconds: float,
    keep_sources: bool = False,
) -> dict[str, Path]:
    """Build synthetic open-format sources and convert each to genuine legacy."""

    _require_office_libraries()
    directory.mkdir(parents=True, exist_ok=True)
    sources = directory / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    profiles = directory / "profiles"
    paths: dict[str, Path] = {}
    try:
        for route, builder in SOURCE_BUILDERS.items():
            source_suffix = SOURCE_FORMATS[route][0]
            source = sources / f"source.{source_suffix}"
            builder(source)
            _normalize_ooxml_timestamps(source)
            target = _convert_to_legacy(
                soffice,
                source,
                route,
                directory,
                profiles / route,
                timeout_seconds,
            )
            paths[route] = target
    finally:
        if not keep_sources:
            shutil.rmtree(sources, ignore_errors=True)
            shutil.rmtree(profiles, ignore_errors=True)
    return paths


def stage_fixtures(
    run_root: Path,
    fixtures_dir: Path | None,
    soffice: str | None,
    timeout_seconds: float,
    notes: list[str],
    keep_artifacts: bool,
) -> tuple[dict[str, Path], dict[str, FixtureEvidence]]:
    if fixtures_dir is not None:
        directory = fixtures_dir.expanduser().resolve()
        if not directory.is_dir():
            raise LegacyQualifyError("--fixtures-dir must be a directory")
        notes.append("fixtures_provided")
    else:
        if soffice is None:
            raise LegacyQualifyError(
                "fixture generation requires an external soffice/libreoffice; "
                "pass --soffice or install LibreOffice"
            )
        directory = run_root / FIXTURES_DIR_NAME
        generate_fixtures(directory, soffice, timeout_seconds, keep_artifacts)
        notes.append("fixtures_generated")
    paths: dict[str, Path] = {}
    evidence: dict[str, FixtureEvidence] = {}
    for route, name in FIXTURE_NAMES.items():
        path = directory / name
        if not path.is_file():
            raise LegacyQualifyError(f"missing legacy Office fixture: {name}")
        result = verify_legacy_fixture(path, FIXTURE_SPECS[route].extension)
        if not result.cfb:
            raise LegacyQualifyError(f"fixture is not a legacy Office binary: {name}")
        if not result.macro_free:
            raise LegacyQualifyError(f"fixture contains macro or embedded-object storage: {name}")
        if not result.module_present:
            raise LegacyQualifyError(f"fixture is missing the expected module stream: {name}")
        paths[route] = path
        evidence[route] = result
    return paths, evidence


def _write_fixtures_manifest(
    directory: Path,
    evidence: dict[str, FixtureEvidence],
    libreoffice: dict[str, Any],
) -> Path:
    payload = {
        "schema_version": 1,
        "generator": "qualify_legacy_office_windows",
        "generator_version": SCRIPT_VERSION,
        "harness_scripts": sorted(
            {path.name for path in (HERE / "qualify_windows.py", Path(__file__)) if path.is_file()}
        ),
        "libreoffice_version": libreoffice.get("version"),
        "fixtures": {
            route: {
                "name": FIXTURE_NAMES[route],
                "extension": FIXTURE_SPECS[route].extension,
                "size": item.size,
                "sha256": item.sha256,
                "module": FIXTURE_SPECS[route].module,
                "cfb": item.cfb,
                "macro_free": item.macro_free,
            }
            for route, item in sorted(evidence.items())
        },
    }
    path = directory / "fixtures.json"
    qual._write_json(path, payload)
    return path


@dataclass(frozen=True)
class LegacyRoute:
    name: str
    spec: FixtureSpec
    source: Path
    route: Any

    @classmethod
    def build(cls, spec: FixtureSpec, source: Path) -> LegacyRoute:
        route = qual.Route(
            spec.route,
            str(source),
            f"synthetic_{spec.route}",
            "document",
            "document",
            expected_name=source.name,
        )
        return cls(spec.route, spec, source, route)


@dataclass(frozen=True)
class RunContext:
    media_import: tuple[str, ...]
    run_root: Path
    environment: dict[str, str]
    timeout_seconds: float
    redactor: Any


@dataclass
class RouteState:
    output_hash: str | None = None


def _command(route: LegacyRoute, stage: str, context: RunContext) -> list[str]:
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


def _build_environment(run_root: Path, soffice: str | None, notes: list[str]) -> dict[str, str]:
    """Child environment with isolated tmp and an explicit soffice discovery."""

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
    path = environment.get("PATH", "")
    if soffice is not None:
        path = os.pathsep.join([str(Path(soffice).parent), *path.split(os.pathsep)])
        notes.append("soffice_on_child_path")
    else:
        notes.append("soffice_not_on_child_path")
    environment.update(
        {
            "PATH": path,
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


def _build_redactor(run_root: Path, media_import: tuple[str, ...], soffice: str | None) -> Any:
    values: set[str] = set()
    for path in (run_root, Path.home(), Path.cwd()):
        values.add(str(path))
        values.add(path.as_posix())
        values.add(str(path).replace("\\", "/"))
    values.add(FIXTURES_DIR_NAME)
    for name in FIXTURE_NAMES.values():
        values.add(name)
    for value in media_import:
        values.add(value)
    if soffice:
        values.add(soffice)
        values.add(Path(soffice).name)
    secrets = tuple(
        sorted(
            (value for value in values if value and len(value) >= 3),
            key=len,
            reverse=True,
        )
    )
    return qual.Redactor(secrets)


def _dependency_versions(soffice_version_text: str | None) -> dict[str, str | None]:
    from importlib import metadata

    versions: dict[str, str | None] = {
        "python": platform.python_version(),
        "libreoffice": soffice_version_text,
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


def _text_evidence(spec: FixtureSpec, body: str) -> tuple[dict[str, bool], list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []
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

    for name, value in checks.items():
        if not value:
            reasons.append(f"check_failed:{name}")
    return checks, reasons


def _manifest_evidence(
    route: LegacyRoute,
    stage: str,
    context: RunContext,
    previous: RouteState | None,
) -> tuple[
    dict[str, bool],
    list[str],
    list[dict[str, Any]],
    list[dict[str, Any]],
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
    output_root = context.run_root / f"corpus-{route.name}"
    manifest_path = output_root / "manifest.json"
    state: RouteState | None = None
    if not manifest_path.is_file():
        return checks, ["missing_manifest"], diagnostics, [], None
    checks["manifest_present"] = True
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return checks, ["unreadable_manifest"], diagnostics, [], None
    if not isinstance(manifest, dict):
        return checks, ["invalid_manifest"], diagnostics, [], None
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
        return checks, reasons, diagnostics, [], None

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
    notes: list[str] = []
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
            text_checks, text_reasons = _text_evidence(route.spec, body)
            checks.update(text_checks)
            reasons.extend(text_reasons)
            state = RouteState(artifact_hash)
            if stage == "resume":
                checks["resume_resumed"] = item.get("resumed") is True
                checks["resume_output_unchanged"] = (
                    previous is not None
                    and previous.output_hash is not None
                    and artifact_hash == previous.output_hash
                )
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
    route: LegacyRoute,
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
    checks["document_count"] = isinstance(counts, dict) and int(counts.get("document", 0) or 0) > 0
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
    checks["no_error_diagnostics"] = not any(item["level"] == "error" for item in diagnostics)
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
    blockers = [item for item in diagnostics if qual._is_blocker(item["code"], route=None)]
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
    route: LegacyRoute,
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
            checks, reasons, diagnostics = _inspect_checks(route, stage, payload, context.redactor)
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


def _route_result(route: LegacyRoute, stages: dict[str, Any]) -> dict[str, Any]:
    return qual._route_result(route.route, stages)


def _run_route(route: LegacyRoute, context: RunContext) -> dict[str, Any]:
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
        stages["resume"], _ = _run_stage(route, "resume", context, previous=confirmed_state)
    else:
        stages["resume"] = _skipped("resume", "prior_stage_not_passed")
    return _route_result(route, stages)


def _run_route_safe(route: LegacyRoute, context: RunContext) -> dict[str, Any]:
    try:
        return _run_route(route, context)
    except Exception as exc:
        stages = {stage: _skipped(stage, "unexpected_error") for stage in STAGES}
        stages["inspect"] = qual.StageResult(
            stage="inspect",
            status="fail",
            reasons=["unexpected_error"],
            error_hint=context.redactor(f"route failed: {type(exc).__name__}")[:300],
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


def _selected_routes(values: list[str]) -> set[str]:
    selected: set[str] = set()
    for value in values:
        selected.update(part.strip() for part in value.split(",") if part.strip())
    return selected


def _environment_guards(before: bool, default_profile: Path, notes: list[str]) -> dict[str, Any]:
    after = default_profile.exists()
    created = bool(not before and after)
    return {
        "isolated_profile": True,
        "headless": True,
        "default_profile_path_checked": True,
        "default_profile_created": created,
        "system_install_invoked": False,
        "notes": sorted(set(notes)),
    }


def _libreoffice_info(
    soffice: str | None,
    source: str,
    version: str | None,
) -> dict[str, Any]:
    return {
        "available": soffice is not None,
        "external": True,
        "version": version,
        "source": source,
        "isolated_profile": True,
        "headless": True,
    }


def _fixtures_info(
    generated: bool,
    routes: list[str],
    evidence: dict[str, FixtureEvidence],
) -> dict[str, Any]:
    return {
        "generated": generated,
        "routes": list(routes),
        "macro_free": all(item.macro_free for item in evidence.values()),
        "cfb": all(item.cfb for item in evidence.values()),
        "modules": {route: FIXTURE_SPECS[route].module for route in sorted(evidence)},
        "sizes": {route: item.size for route, item in sorted(evidence.items())},
        "sha256": {route: item.sha256 for route, item in sorted(evidence.items())},
    }


def _build_summary(
    route_results: list[dict[str, Any]],
    notes: list[str],
    fixtures_info: dict[str, Any],
    versions: dict[str, str | None],
    libreoffice: dict[str, Any],
    environment_guards: dict[str, Any],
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
        "script": "qualify_legacy_office_windows",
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
        "libreoffice": libreoffice,
        "fixtures": fixtures_info,
        "environment_guards": environment_guards,
        "routes": route_results,
        "dependency_blockers": dependency_blockers,
        "totals": totals,
        "warnings": list(dict.fromkeys(notes)),
        "artifacts_kept": False,
        "cleanup_incomplete": [],
    }


def _emit(args: argparse.Namespace, timeout_seconds: float) -> int:
    directory = args.emit_fixtures.expanduser().resolve()
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise LegacyQualifyError("--emit-fixtures must be a new or empty directory")
    directory.mkdir(parents=True, exist_ok=True)
    soffice, source = resolve_soffice(args.soffice)
    if soffice is None:
        raise LegacyQualifyError(
            "fixture generation requires an external soffice/libreoffice; "
            "pass --soffice or install LibreOffice"
        )
    default_profile = _default_profile_path()
    before = default_profile.exists()
    notes: list[str] = []
    version = soffice_version(soffice, timeout_seconds)
    generate_fixtures(directory, soffice, timeout_seconds, keep_sources=False)
    evidence: dict[str, FixtureEvidence] = {}
    for route, name in FIXTURE_NAMES.items():
        path = directory / name
        if not path.is_file():
            raise LegacyQualifyError(f"soffice did not produce a legacy fixture: {name}")
        item = verify_legacy_fixture(path, FIXTURE_SPECS[route].extension)
        if not item.ok:
            raise LegacyQualifyError(
                f"generated fixture failed verification: {name} ({item.reason})"
            )
        evidence[route] = item
    libreoffice = _libreoffice_info(soffice, source, version)
    _write_fixtures_manifest(directory, evidence, libreoffice)
    if source != "provided":
        notes.append(f"soffice_source_{source}")
    summary = {
        "script": "qualify_legacy_office_windows",
        "script_version": SCRIPT_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "emit",
        "status": "pass",
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "libreoffice": libreoffice,
        "fixtures": _fixtures_info(True, sorted(evidence), evidence),
        "environment_guards": _environment_guards(before, default_profile, notes),
        "warnings": list(dict.fromkeys(notes)),
        "artifacts_kept": True,
    }
    qual._print_json(summary)
    return 0


def run(args: argparse.Namespace) -> int:
    timeout_seconds = _positive_float(args.timeout_seconds, "timeout_seconds")
    if args.emit_fixtures is not None:
        return _emit(args, timeout_seconds)

    if not args.media_import:
        raise LegacyQualifyError("--media-import is required unless --emit-fixtures is used")
    if args.run_root is None:
        raise LegacyQualifyError("--run-root is required unless --emit-fixtures is used")
    run_root = args.run_root.expanduser().resolve()
    if run_root.exists():
        raise LegacyQualifyError("Use a new run root.")
    selected = _selected_routes(args.only)
    unknown = sorted(selected - set(FIXTURE_SPECS))
    if unknown:
        raise LegacyQualifyError("unknown routes: " + ", ".join(unknown))
    routes_to_run = [name for name in FIXTURE_SPECS if not selected or name in selected]
    if not routes_to_run:
        raise LegacyQualifyError("no routes selected")

    media_import = qual._resolve_media_import(args.media_import)
    soffice, source = resolve_soffice(args.soffice)
    default_profile = _default_profile_path()
    before = default_profile.exists()
    run_root.mkdir(parents=True, exist_ok=False)
    notes: list[str] = []
    version = soffice_version(soffice, timeout_seconds) if soffice else None
    try:
        fixture_paths, evidence = stage_fixtures(
            run_root,
            args.fixtures_dir,
            soffice,
            timeout_seconds,
            notes,
            args.keep_artifacts,
        )
        environment = _build_environment(run_root, soffice, notes)
        redactor = _build_redactor(run_root, media_import, soffice)
        context = RunContext(
            media_import=media_import,
            run_root=run_root,
            environment=environment,
            timeout_seconds=timeout_seconds,
            redactor=redactor,
        )
        routes = [
            LegacyRoute.build(FIXTURE_SPECS[name], fixture_paths[name]) for name in routes_to_run
        ]
        route_results = [_run_route_safe(route, context) for route in routes]
        fixtures_info = _fixtures_info(args.fixtures_dir is None, routes_to_run, evidence)
        libreoffice = _libreoffice_info(soffice, source, version)
        summary = _build_summary(
            route_results,
            notes,
            fixtures_info,
            _dependency_versions(version),
            libreoffice,
            _environment_guards(before, default_profile, notes),
        )
    except BaseException:
        if not args.keep_artifacts:
            _cleanup_artifacts(run_root)
        raise
    cleanup_incomplete = [] if args.keep_artifacts else _cleanup_artifacts(run_root)
    summary["artifacts_kept"] = bool(args.keep_artifacts)
    summary["cleanup_incomplete"] = cleanup_incomplete
    if cleanup_incomplete:
        summary["warnings"] = list(dict.fromkeys([*summary["warnings"], "cleanup_incomplete"]))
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
    except (LegacyQualifyError, qual.QualifyError) as exc:
        print(f"qualify_legacy_office_windows: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("qualify_legacy_office_windows: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            f"qualify_legacy_office_windows: internal error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
