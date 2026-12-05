#!/usr/bin/env python3
"""Self-contained synthetic tests for scripts/qualify_office_windows.py.

Run with: python scripts/test_qualify_office_windows.py

Like ``test_qualify_windows.py`` these tests use a generated fixture set and a
fake ``media-import`` executable instead of real Office files, Docling models or
host tools. They prove the evidence checks themselves, not that a particular
host can convert Office documents.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import struct
import sys
import tempfile
import textwrap
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "qualify_office_windows", HERE / "qualify_office_windows.py"
)
assert SPEC and SPEC.loader
office = importlib.util.module_from_spec(SPEC)
sys.modules["qualify_office_windows"] = office
SPEC.loader.exec_module(office)

PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"ok - {name}")
    else:
        FAIL += 1
        print(f"FAIL - {name}" + (f": {detail}" if detail else ""))


FAKE_MEDIA_IMPORT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import hashlib, json, os, shutil, sys
    from datetime import datetime, timezone
    from pathlib import Path

    args = sys.argv[1:]
    command = args[0]
    rest = args[1:]

    def opt(name, default=None):
        return rest[rest.index(name) + 1] if name in rest else default

    def now():
        return datetime.now(timezone.utc).isoformat()

    source = Path(rest[0])
    vault = Path(opt("--vault-root", "."))
    out = vault / opt("--output-dir", "out")
    cache = Path(opt("--cache-dir", vault / "cache"))
    name = source.name
    ext = source.suffix.casefold()
    corpus = {"docx": "docx", "xlsx": "xlsx", "pptx": "pptx"}.get(ext.lstrip("."), "doc")
    fail_mode = os.environ.get("FAKE_FAIL", "")

    if command == "inspect" or "--dry-run" in rest:
        if fail_mode == "missing_backend":
            payload = {
                "source": {"kind": "file", "path": str(source)},
                "counts": {"document": 1},
                "items": [{"source_path": name, "kind": "document", "extension": ext}],
                "diagnostics": [
                    {
                        "level": "error",
                        "code": "MISSING_DOCX_BACKEND",
                        "message": "Missing dependency: python-docx",
                        "missing_component": "python-docx",
                        "source_path": name,
                    }
                ],
                "would_write": ["index.md", "catalog.md", "manifest.json"],
                "conflict_groups": [],
            }
            if "--dry-run" in rest:
                payload["dry_run"] = True
                payload["only"] = ["documents", "indexes"]
                payload["unresolved_conflicts"] = []
            print(json.dumps(payload))
            sys.exit(0)
        payload = {
            "source": {"kind": "file", "path": str(source)},
            "counts": {"document": 1},
            "items": [{"source_path": name, "kind": "document", "extension": ext}],
            "diagnostics": [],
            "would_write": ["index.md", "catalog.md", "manifest.json"],
            "conflict_groups": [],
        }
        if "--dry-run" in rest:
            payload["dry_run"] = True
            payload["only"] = ["documents", "indexes"]
            payload["unresolved_conflicts"] = []
        print(json.dumps(payload))
        sys.exit(0)

    if command == "validate":
        manifest = out / "manifest.json"
        if not manifest.is_file():
            print(json.dumps({"status": "failed", "errors": ["missing"], "warnings": []}))
            sys.exit(2)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        errors = [] if data.get("validation", {}).get("status") != "failed" else ["failed"]
        print(json.dumps({"status": "failed" if errors else "clean",
                          "errors": errors, "warnings": []}))
        sys.exit(2 if errors else 0)

    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    item = {"source_path": name, "kind": "document", "extension": ext}
    if fail_mode == "missing_backend":
        item.update({
            "status": "blocked",
            "errors": ["Missing dependency: python-docx"],
            "diagnostics": [
                {"level": "error", "code": "MISSING_DOCX_BACKEND",
                 "message": "Missing dependency: python-docx",
                 "missing_component": "python-docx", "source_path": name}
            ],
        })
        (out / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "created_at": now(), "updated_at": now(),
            "items": [item],
            "validation": {"status": "failed", "errors": ["item blocked"], "warnings": []},
        }), encoding="utf-8")
        print(json.dumps({"message": "Import blocked"}))
        sys.exit(3)

    bodies = {
        "docx": (
            "## Modern Office DOCX Fixture\\n\\n"
            "DOCX intro alpha marker.\\n\\n"
            "### DOCX Section Two\\n\\n"
            "DOCX body beta marker follows the heading.\\n\\n"
            "- DOCX bullet one\\n- DOCX bullet two\\n"
            "| DOCX TABLE KEY | DOCX TABLE VALUE |\\n|---|---|\\n"
            "| docx-cell-a | docx-cell-b |\\n\\n"
            "Проверка русского текста в DOCX.\\n\\n"
            "DOCX image caption before marker image.\\n\\n"
            "![Image](docx_artifacts/image_000000.png)\\n"
        ),
        "xlsx": (
            "| XLSX CELL KEY | XLSX CELL VALUE |\\n|---|---|\\n"
            "| xlsx-alpha | xlsx-beta |\\n"
            "| XLSX final row marker |  |\\n"
            "| Проверка русского текста в XLSX. |  |\\n\\n"
            "![Image](xlsx_artifacts/image_000000.png)\\n"
        ),
        "pptx": (
            "# Modern Office PPTX Fixture\\n\\n"
            "- PPTX intro alpha marker.\\n- PPTX bullet beta marker.\\n\\n"
            "# PPTX Second Slide\\n\\n"
            "- PPTX second slide gamma marker.\\n"
            "- Проверка русского текста в PPTX.\\n\\n"
            "![Image](pptx_artifacts/image_000000.png)\\n\\n"
            "# PPTX Third Slide\\n\\n- PPTX final delta marker.\\n"
        ),
    }
    stem = source.stem
    asset_dir = f"{stem}_artifacts"
    asset_name = f"{asset_dir}/image_000000.png"
    marker = Path(os.environ.get("QUALIFY_TEST_FAKE_MARKER", ""))
    (out / asset_dir).mkdir(parents=True, exist_ok=True)
    asset_path = out / asset_name
    if marker.is_file():
        shutil.copyfile(marker, asset_path)
    else:
        asset_path.write_bytes(b"not a png")
    body = bodies[corpus].replace(f"{corpus}_artifacts", asset_dir)
    md = out / f"{stem}.md"
    md.write_text('---\\nimporter: "media-import"\\n---\\n\\n' + body, encoding="utf-8")
    data = asset_path.read_bytes()
    item.update({
        "status": "complete",
        "output_path": md.name,
        "output_sha256": hashlib.sha256(md.read_bytes()).hexdigest(),
        "conversion_route": "docling",
        "office_image_mode": "referenced",
        "asset_dir": asset_dir,
        "assets": [
            {
                "path": asset_name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "media_type": "image/png",
            }
        ],
    })
    if "--resume" in rest:
        item["resumed"] = True
    (out / "index.md").write_text("# index\\n", encoding="utf-8")
    (out / "catalog.md").write_text("# catalog\\n", encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps({
        "schema_version": 1, "created_at": now(), "updated_at": now(),
        "items": [item],
        "validation": {"status": "clean", "errors": [], "warnings": []},
    }), encoding="utf-8")
    print(json.dumps({"message": "Import completed"}))
    sys.exit(0)
    """
)


def write_fake(tmp: Path) -> Path:
    path = tmp / "fake_media_import"
    path.write_text(FAKE_MEDIA_IMPORT, encoding="utf-8")
    path.chmod(0o755)
    return path


def png_size(data: bytes) -> tuple[int, int] | None:
    if not data.startswith(office.PNG_SIGNATURE) or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def test_marker_png() -> None:
    first = office.marker_png()
    second = office.marker_png()
    check("marker PNG is deterministic", first == second)
    check("marker PNG has a PNG signature", first.startswith(office.PNG_SIGNATURE))
    check("marker PNG has the declared size", png_size(first) == office.MARKER_SIZE)
    check("marker PNG is small", len(first) < 50_000, str(len(first)))
    # The dimension parser must also reject a non-PNG.
    check("non-PNG has no size", office._png_size(b"not a png") is None)


def test_fixture_generation_determinism(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    try:
        import docx  # noqa: F401
        import openpyxl  # noqa: F401
        import pptx  # noqa: F401
    except ImportError:
        print("skip - Office fixture libraries are not installed")
        return
    first = office.generate_fixtures(tmp / "fixtures-a")
    time.sleep(1.1)
    second = office.generate_fixtures(tmp / "fixtures-b")
    check("all three fixtures are generated", set(first) == {"docx", "xlsx", "pptx"})
    for route in ("docx", "xlsx", "pptx"):
        check(
            f"{route} fixture is byte-identical across runs",
            first[route].read_bytes() == second[route].read_bytes(),
            route,
        )
        check(
            f"{route} fixture is a valid OOXML archive",
            first[route].read_bytes().startswith(b"PK\x03\x04"),
        )
        check(f"{route} fixture is small", first[route].stat().st_size < 100_000)


def _evidence(route: str, body: str) -> tuple[dict[str, bool], list[str], list[str]]:
    return office._text_evidence(
        office.FIXTURE_SPECS[route], body, office.MARKER_SIZE
    )


DOCX_BODY = textwrap.dedent(
    """\
    ## Modern Office DOCX Fixture

    DOCX intro alpha marker.

    ### DOCX Section Two

    DOCX body beta marker follows the heading.

    - DOCX bullet one
    - DOCX bullet two
    | DOCX TABLE KEY   | DOCX TABLE VALUE   |
    |------------------|--------------------|
    | docx-cell-a      | docx-cell-b        |

    Проверка русского текста в DOCX.

    DOCX image caption before marker image.

    ![Image](modern-report_artifacts/image_000000.png)
    """
)

XLSX_BODY = textwrap.dedent(
    """\
    | XLSX CELL KEY         | XLSX CELL VALUE   |
    |-----------------------|-------------------|
    | xlsx-alpha            | xlsx-beta         |
    | XLSX final row marker |                   |
    | Проверка русского текста в XLSX. |        |

    ![Image](modern-sheet_artifacts/image_000000.png)
    """
)

PPTX_BODY = textwrap.dedent(
    """\
    # Modern Office PPTX Fixture

    - PPTX intro alpha marker.
    - PPTX bullet beta marker.

    # PPTX Second Slide

    - PPTX second slide gamma marker.
    - Проверка русского текста в PPTX.

    ![Image](modern-slides_artifacts/image_000000.png)

    # PPTX Third Slide

    - PPTX final delta marker.
    """
)


def test_text_evidence_positive() -> None:
    for route, body in (
        ("docx", DOCX_BODY),
        ("xlsx", XLSX_BODY),
        ("pptx", PPTX_BODY),
    ):
        checks, reasons, notes = _evidence(route, body)
        check(f"{route} text evidence passes", not reasons, str(reasons))
        check(f"{route} reports fixture text", checks.get("office_text_phrases") is True)
        check(f"{route} reports text order", checks.get("office_text_order") is True)
        check(f"{route} reports image reference", checks.get("office_image_reference") is True)
        check(f"{route} notes the marker dimensions", bool(notes), str(notes))


def test_text_evidence_negatives() -> None:
    checks, reasons, _ = _evidence("docx", DOCX_BODY.replace("DOCX bullet two", ""))
    check(
        "missing bullet fails structure",
        checks.get("office_structure_bullets") is False
        and "check_failed:office_structure_bullets" in reasons,
        str(reasons),
    )
    checks, reasons, _ = _evidence(
        "docx", DOCX_BODY.replace("docx-cell-a", "other-cell")
    )
    check(
        "missing table cell fails structure",
        checks.get("office_structure_table") is False,
        str(reasons),
    )
    checks, reasons, _ = _evidence(
        "docx", DOCX_BODY.replace("## Modern Office DOCX Fixture", "Modern Office DOCX Fixture")
    )
    check(
        "demoted heading fails heading structure",
        checks.get("office_structure_headings") is False,
        str(reasons),
    )
    checks, reasons, _ = _evidence(
        "docx", DOCX_BODY.replace("### DOCX Section Two", "## DOCX Section Two")
    )
    check(
        "non-increasing heading levels fail heading structure",
        checks.get("office_structure_headings") is False,
        str(reasons),
    )
    checks, reasons, _ = _evidence(
        "pptx", PPTX_BODY.replace("# PPTX Third Slide", "## PPTX Third Slide")
    )
    check(
        "mixed PPTX heading levels fail same-level structure",
        checks.get("office_structure_headings") is False,
        str(reasons),
    )
    checks, _reasons, _ = _evidence("docx", DOCX_BODY.replace("DOCX intro alpha marker.", ""))
    check(
        "missing text fails phrase check",
        checks.get("office_text_phrases") is False,
    )
    reordered = DOCX_BODY.replace("DOCX intro alpha marker.", "TEMP")
    reordered = reordered.replace("DOCX bullet one", "DOCX intro alpha marker.")
    reordered = reordered.replace("TEMP", "DOCX bullet one")
    checks, reasons, _ = _evidence("docx", reordered)
    check("reordered text fails order", checks.get("office_text_order") is False, str(reasons))
    checks, reasons, _ = _evidence(
        "docx", DOCX_BODY.replace("![Image](modern-report_artifacts/image_000000.png)", "")
    )
    check(
        "missing image fails image reference",
        checks.get("office_image_reference") is False,
        str(reasons),
    )
    external = DOCX_BODY.replace(
        "![Image](modern-report_artifacts/image_000000.png)",
        "![Image](https://example.test/image.png)",
    )
    checks, reasons, _ = _evidence("docx", external)
    check(
        "external image link fails image reference",
        checks.get("office_image_asset_link") is False
        or checks.get("office_image_reference") is False,
        str(reasons),
    )
    moved_image = DOCX_BODY.replace(
        "![Image](modern-report_artifacts/image_000000.png)", ""
    ).replace(
        "DOCX intro alpha marker.",
        "DOCX intro alpha marker.\n\n![Image](modern-report_artifacts/image_000000.png)",
    )
    checks, reasons, _ = _evidence("docx", moved_image)
    check(
        "image before its caption fails placement",
        checks.get("office_image_placement_after") is False,
        str(reasons),
    )


def _make_output(tmp: Path, body: str, marker: Path, **asset_overrides):
    output = tmp / "corpus-docx"
    assets = output / "modern-report_artifacts"
    assets.mkdir(parents=True)
    artifact = assets / "image_000000.png"
    artifact.write_bytes(marker.read_bytes())
    md = output / "modern-report.md"
    md.write_text('---\nimporter: "media-import"\n---\n\n' + body, encoding="utf-8")
    item = {
        "source_path": "modern-report.docx",
        "kind": "document",
        "status": "complete",
        "output_path": md.name,
        "output_sha256": office.qual._output_hash(md),
        "conversion_route": "docling",
        "office_image_mode": "referenced",
        "asset_dir": "modern-report_artifacts",
        "assets": [
            {
                "path": "modern-report_artifacts/image_000000.png",
                "sha256": office.qual._output_hash(artifact),
                "size": artifact.stat().st_size,
                "media_type": "image/png",
            }
        ],
    }
    for key, value in asset_overrides.items():
        if key == "assets":
            item["assets"] = value
        else:
            item[key] = value
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "items": [item],
                "validation": {"status": "clean", "errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    return output


def test_asset_evidence(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    marker = tmp / "marker.png"
    marker.write_bytes(office.marker_png())
    route = office.OfficeRoute.build(
        office.FIXTURE_SPECS["docx"], tmp / "modern-report.docx", marker
    )
    output = _make_output(tmp, DOCX_BODY, marker)
    context = office.RunContext(
        media_import=(), run_root=tmp, environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    checks, reasons, _, _, state = office._manifest_evidence(route, "confirmed", context, None)
    check("manifest evidence passes", not reasons, str(reasons))
    check("asset is recorded as referenced", checks.get("office_image_mode") is True)
    check("asset hash and size match", checks.get("office_image_asset_hash") is True)
    check("marker dimensions are verified", checks.get("office_image_dimensions") is True)
    check("conversion route is docling", checks.get("conversion_route_docling") is True)
    check("asset state is captured", state is not None and bool(state.assets))

    good_asset = json.loads((output / "manifest.json").read_text())["items"][0]["assets"][0]
    bad_hash = [{**good_asset, "sha256": "0" * 64}]
    output = _make_output(tmp / "hash", DOCX_BODY, marker, assets=bad_hash)
    context = office.RunContext(
        media_import=(), run_root=tmp / "hash", environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    checks, reasons, _, _, _ = office._manifest_evidence(route, "confirmed", context, None)
    check(
        "wrong asset hash fails evidence",
        checks.get("office_image_asset_hash") is False
        and "check_failed:office_image_asset_hash" in reasons,
        str(reasons),
    )

    bad_size = [{**good_asset, "size": 1}]
    output = _make_output(tmp / "size", DOCX_BODY, marker, assets=bad_size)
    context = office.RunContext(
        media_import=(), run_root=tmp / "size", environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    checks, _, _, _, _ = office._manifest_evidence(route, "confirmed", context, None)
    check("wrong asset size fails evidence", checks.get("office_image_asset_size") is False)

    _make_output(tmp / "none", DOCX_BODY, marker, assets=[])
    context = office.RunContext(
        media_import=(), run_root=tmp / "none", environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    checks, reasons, _, _, _ = office._manifest_evidence(route, "confirmed", context, None)
    check(
        "missing asset record fails evidence",
        checks.get("office_image_asset_present") is False,
        str(reasons),
    )

    _make_output(tmp / "fallback", DOCX_BODY, marker, conversion_route="markitdown")
    context = office.RunContext(
        media_import=(), run_root=tmp / "fallback", environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    checks, reasons, _, notes, _ = office._manifest_evidence(route, "confirmed", context, None)
    check(
        "a fallback route fails the docling-only claim",
        checks.get("conversion_route_docling") is False
        and "fallback_route_markitdown" in notes,
        str(reasons),
    )


def test_resume_evidence(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    marker = tmp / "marker.png"
    marker.write_bytes(office.marker_png())
    route = office.OfficeRoute.build(
        office.FIXTURE_SPECS["docx"], tmp / "modern-report.docx", marker
    )
    output = _make_output(tmp, DOCX_BODY, marker)
    context = office.RunContext(
        media_import=(), run_root=tmp, environment={}, timeout_seconds=1,
        redactor=office.qual.Redactor(()), marker_size=office.MARKER_SIZE,
    )
    _, _, _, _, confirmed = office._manifest_evidence(route, "confirmed", context, None)

    manifest = json.loads((output / "manifest.json").read_text())
    manifest["items"][0]["resumed"] = True
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    checks, reasons, _, _, _ = office._manifest_evidence(
        route, "resume", context, previous=confirmed
    )
    check("clean resume evidence passes", not reasons, str(reasons))
    check("resume is recorded", checks.get("resume_resumed") is True)
    check("resume output hash is unchanged", checks.get("resume_output_unchanged") is True)
    check("resume asset hash is unchanged", checks.get("resume_asset_unchanged") is True)

    (output / "modern-report.md").write_text("changed\n", encoding="utf-8")
    checks, reasons, _, _, _ = office._manifest_evidence(
        route, "resume", context, previous=confirmed
    )
    check(
        "changed output fails resume evidence",
        checks.get("resume_output_unchanged") is False
        or checks.get("output_hash") is False,
        str(reasons),
    )

    manifest["items"][0].pop("resumed")
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    checks, _, _, notes, _ = office._manifest_evidence(
        route, "resume", context, previous=confirmed
    )
    check("missing resumed flag fails", checks.get("resume_resumed") is False)
    check("missing resumed flag is noted", "resume_not_recorded" in notes)


def test_check_result_classification() -> None:
    class Outcome:
        timed_out = False
        returncode = 2

    blocked_diagnostics = [
        {"level": "error", "code": "MISSING_DOCX_BACKEND", "component": "python-docx"}
    ]
    status, _ = office._check_result(
        "confirmed", Outcome(), {"item_complete": False}, ["check_failed:item_complete"],
        blocked_diagnostics,
    )
    check("missing backend is reported as blocked", status == "blocked", status)
    status, _ = office._check_result(
        "confirmed", Outcome(), {"item_complete": False}, ["check_failed:item_complete"], []
    )
    check("non-dependency failure is reported as fail", status == "fail", status)

    class Timeout:
        timed_out = True
        returncode = None

    status, reasons = office._check_result("inspect", Timeout(), {"json_valid": True}, [], [])
    check("timeout always fails", status == "fail" and "timeout" in reasons, str(reasons))


def test_soffice_hidden_from_path(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    fake_bin = tmp / "fakebin"
    fake_bin.mkdir()
    (fake_bin / "soffice").write_text("#!/bin/sh\n", encoding="utf-8")
    original = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = str(fake_bin) + os.pathsep + original
        notes: list[str] = []
        value = office._path_without_soffice(notes)
        check(
            "soffice directory is removed from PATH",
            str(fake_bin) not in value.split(os.pathsep),
        )
        check("hiding soffice is recorded", "soffice_hidden_from_path" in notes)
        check("other PATH entries survive", fake_bin.parent.as_posix() in value or value != "")
    finally:
        os.environ["PATH"] = original



def test_build_environment(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    original = os.environ.copy()
    try:
        os.environ["MEDIA_IMPORT_TRANSCRIPTION_MODEL"] = "leak"
        os.environ["HF_HOME"] = "/should/be/dropped"
        notes: list[str] = []
        environment = office._build_environment(tmp / "run", notes)
    finally:
        os.environ.clear()
        os.environ.update(original)
    check(
        "ambient MEDIA_IMPORT variables are dropped",
        "MEDIA_IMPORT_TRANSCRIPTION_MODEL" not in environment,
    )
    check("ambient HF_HOME is dropped", "HF_HOME" not in environment)
    check(
        "office fallback is pinned to none",
        environment.get("MEDIA_IMPORT_OFFICE_FALLBACK") == "none",
    )
    check(
        "docling runs on CPU",
        environment.get("MEDIA_IMPORT_DOCLING_DEVICE") == "cpu",
    )
    temporary_root = (tmp / "run").resolve()
    check(
        "temporary directory lives under the run root",
        Path(environment["TMPDIR"]).resolve() == temporary_root / "tmp",
    )


def test_fixture_staging(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    notes: list[str] = []
    try:
        paths = office.stage_fixtures(tmp / "run", None, notes)
    except office.OfficeQualifyError as exc:
        print(f"skip - fixture libraries unavailable: {exc}")
        return
    check("staging records generation", notes == ["fixtures_generated"], str(notes))
    check("staging writes all routes", set(paths) == {"docx", "xlsx", "pptx"})
    marker = tmp / "run" / office.FIXTURES_DIR_NAME / office.MARKER_NAME
    check("staging writes the marker image", marker.is_file())

    provided = tmp / "provided"
    provided.mkdir()
    for name in (*office.FIXTURE_NAMES.values(), office.MARKER_NAME):
        shutil.copyfile(
            next(iter(paths.values())).parent / name
            if (next(iter(paths.values())).parent / name).is_file()
            else marker,
            provided / name,
        )
    notes = []
    staged = office.stage_fixtures(tmp / "run2", provided, notes)
    check("provided fixtures are reused", notes == ["fixtures_provided"], str(notes))
    check("provided fixtures resolve to the same names", set(staged) == {"docx", "xlsx", "pptx"})

    missing = tmp / "missing"
    missing.mkdir()
    try:
        office.stage_fixtures(tmp / "run3", missing, [])
    except office.OfficeQualifyError:
        check("missing provided fixtures are rejected", True)
    else:
        check("missing provided fixtures are rejected", False)


def run_end_to_end(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    fake = write_fake(tmp)
    try:
        fixtures = office.generate_fixtures(tmp / "fixtures")
    except office.OfficeQualifyError as exc:
        print(f"skip - fixture libraries unavailable: {exc}")
        return
    marker = tmp / "fixtures" / office.MARKER_NAME
    original = os.environ.copy()
    results = {}
    try:
        for route in ("docx", "xlsx", "pptx"):
            run_root = tmp / f"run-{route}"
            run_root.mkdir()
            notes: list[str] = []
            environment = office._build_environment(run_root, notes)
            environment = {key: value for key, value in environment.items()
                           if not key.startswith("MEDIA_IMPORT_")}
            environment["QUALIFY_TEST_FAKE_MARKER"] = str(marker)
            os.environ["QUALIFY_TEST_FAKE_MARKER"] = str(marker)
            context = office.RunContext(
                media_import=(str(fake),),
                run_root=run_root,
                environment=environment,
                timeout_seconds=60,
                redactor=office.qual.Redactor(()),
                marker_size=office.MARKER_SIZE,
            )
            route_obj = office.OfficeRoute.build(
                office.FIXTURE_SPECS[route], fixtures[route], marker
            )
            results[route] = office._run_route_safe(route_obj, context)
    finally:
        os.environ.clear()
        os.environ.update(original)

    for route in ("docx", "xlsx", "pptx"):
        result = results[route]
        check(f"{route} route passes end to end", result["status"] == "pass", str(result))
        check(
            f"{route} has all five stage records",
            list(result["stages"]) == list(office.STAGES),
            str(list(result["stages"])),
        )
        check(
            f"{route} resume evidence is present",
            result["stages"]["resume"]["checks"].get("resume_resumed") is True,
            str(result["stages"]["resume"]["checks"]),
        )
        check(
            f"{route} image evidence is present",
            result["stages"]["confirmed"]["checks"].get("office_image_asset_hash") is True,
        )

    # A blocked backend must be reported as blocked, not a generic failure.
    run_root = tmp / "run-blocked"
    run_root.mkdir()
    notes = []
    environment = office._build_environment(run_root, notes)
    environment = {key: value for key, value in environment.items()
                   if not key.startswith("MEDIA_IMPORT_")}
    environment["FAKE_FAIL"] = "missing_backend"
    os.environ["FAKE_FAIL"] = "missing_backend"
    try:
        context = office.RunContext(
            media_import=(str(fake),),
            run_root=run_root,
            environment=environment,
            timeout_seconds=60,
            redactor=office.qual.Redactor(()),
            marker_size=office.MARKER_SIZE,
        )
        route_obj = office.OfficeRoute.build(
            office.FIXTURE_SPECS["docx"], fixtures["docx"], marker
        )
        blocked = office._run_route_safe(route_obj, context)
    finally:
        os.environ.pop("FAKE_FAIL", None)
    check(
        "a missing DOCX backend blocks the route",
        blocked["status"] == "blocked",
        str(blocked["status"]),
    )
    check(
        "the blocker names python-docx",
        any(item["component"] == "python-docx" for item in blocked["blockers"]),
        str(blocked["blockers"]),
    )


def run_summary(tmp: Path) -> None:
    tmp.mkdir(parents=True)
    fake = write_fake(tmp)
    try:
        office.generate_fixtures(tmp / "fixtures")
    except office.OfficeQualifyError as exc:
        print(f"skip - fixture libraries unavailable: {exc}")
        return
    marker = tmp / "fixtures" / office.MARKER_NAME
    original = os.environ.copy()
    os.environ["QUALIFY_TEST_FAKE_MARKER"] = str(marker)
    fake_bin = tmp / "office-bin"
    fake_bin.mkdir()
    (fake_bin / ("soffice.exe" if os.name == "nt" else "soffice")).touch()
    os.environ["PATH"] = str(fake_bin) + os.pathsep + original.get("PATH", "")
    run_root = tmp / "summary-run"
    try:
        exit_code = office.run(
            office._parser().parse_args(
                [
                    "--media-import", str(fake),
                    "--run-root", str(run_root),
                    "--fixtures-dir", str(tmp / "fixtures"),
                ]
            )
        )
    finally:
        os.environ.clear()
        os.environ.update(original)
    check("summary run exits 0", exit_code == 0, str(exit_code))
    summary = json.loads((run_root / "summary.json").read_text(encoding="utf-8"))
    check("summary status is pass", summary["status"] == "pass", str(summary["status"]))
    check("summary lists all three routes", summary["totals"]["routes"] == 3)
    check("summary hides soffice", summary["fixtures"]["soffice_hidden"] is True)
    check(
        "summary records dependency versions",
        "docling" in summary["dependency_versions"],
    )
    text = json.dumps(summary)
    check(
        "summary does not leak fixture names",
        all(name not in text for name in (*office.FIXTURE_NAMES.values(), office.MARKER_NAME)),
        text[:200],
    )
    check(
        "summary does not leak the run root",
        str(run_root) not in text and str(tmp) not in text,
    )
    check("summary leaves no corpora behind", not (run_root / "corpus-docx").exists())


def main() -> int:
    test_marker_png()
    test_text_evidence_positive()
    test_text_evidence_negatives()
    test_check_result_classification()
    with tempfile.TemporaryDirectory() as raw:
        base = Path(raw)
        test_fixture_generation_determinism(base / "determinism")
        test_asset_evidence(base / "assets")
        test_resume_evidence(base / "resume")
        test_soffice_hidden_from_path(base / "path")
        test_build_environment(base / "environment")
        test_fixture_staging(base / "staging")
        run_end_to_end(base / "e2e")
        run_summary(base / "summary")
    print()
    print(f"{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
