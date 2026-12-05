#!/usr/bin/env python3
"""Synthetic self-tests for scripts/qualify_legacy_office_windows.py.

Run with: python scripts/test_qualify_legacy_office_windows.py

The tests drive a fake ``media-import`` executable and a fake ``soffice``; they
never install LibreOffice, never touch the default LibreOffice profile and never
convert a real document. Genuine legacy binaries are built only on the
qualification host by the helper itself.

Fixture safety is covered with hand-built Compound File Binary containers, so
the CFB scanner, the macro/embedded-object guard and the text-evidence checks
are proven without any Office software.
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
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "qualify_legacy_office_windows", HERE / "qualify_legacy_office_windows.py"
)
assert SPEC and SPEC.loader
legacy = importlib.util.module_from_spec(SPEC)
sys.modules["qualify_legacy_office_windows"] = legacy
SPEC.loader.exec_module(legacy)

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


def skip(name: str, reason: str) -> None:
    print(f"skip - {name}: {reason}")


CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ENDOFCHAIN = 0xFFFFFFFE
FREESECT = 0xFFFFFFFF


def make_cfb(
    streams: dict[str, bytes],
    *,
    sector_size: int = 512,
    entry_types: dict[str, int] | None = None,
    major_version: int | None = None,
) -> bytes:
    """Build a minimal valid CFB container with one stream sector per entry.

    Enough structure for the qualification scanner: header, one FAT sector,
    one directory sector and the requested streams. LibreOffice is never
    involved. ``sector_size`` selects the version-3 (512) or version-4 (4096)
    layout; ``entry_types`` overrides the directory object type (2 = stream,
    1 = storage).
    """

    sector = sector_size
    objects = entry_types or {}
    names = list(streams)
    data_sectors = []
    starts = {}
    next_sector = 2
    for name in names:
        payload = streams[name]
        count = max(1, (len(payload) + sector - 1) // sector)
        starts[name] = next_sector
        for index in range(count):
            chunk = payload[index * sector : (index + 1) * sector]
            data_sectors.append(chunk.ljust(sector, b"\x00"))
            next_sector += 1

    fat = [FREESECT] * (sector // 4)
    fat[0] = ENDOFCHAIN  # FAT sector
    fat[1] = ENDOFCHAIN  # directory sector
    for name in names:
        count = max(1, (len(streams[name]) + sector - 1) // sector)
        start = starts[name]
        for index in range(count):
            current = start + index
            fat[current] = current + 1 if index + 1 < count else ENDOFCHAIN
    fat_sector = b"".join(struct.pack("<I", value) for value in fat)

    entries = []

    def entry(
        name: str,
        obj_type: int,
        start: int,
        size: int,
        child: int = FREESECT,
    ) -> bytes:
        raw = name.encode("utf-16-le")
        raw = raw[:62]
        head = raw + b"\x00\x00"
        head = head.ljust(64, b"\x00")
        body = struct.pack("<H", len(raw) + 2)
        body += bytes([obj_type, 1])
        body += struct.pack("<III", FREESECT, FREESECT, child)
        body += b"\x00" * 16
        body += struct.pack("<I", 0)
        body += b"\x00" * 16
        body += struct.pack("<I", start)
        body += struct.pack("<Q", size)
        return (head + body).ljust(128, b"\x00")

    entries.append(entry("Root Entry", 5, ENDOFCHAIN, 0, child=1))
    for name in names:
        entries.append(
            entry(
                name,
                objects.get(name, 2),
                starts[name],
                len(streams[name]),
            )
        )
    directory = b"".join(entries).ljust(sector, b"\x00")

    header = bytearray(512)
    header[0:8] = CFB_MAGIC
    header[24:26] = struct.pack("<H", 0x003E)
    major = major_version if major_version is not None else (4 if sector == 4096 else 3)
    header[26:28] = struct.pack("<H", major)
    header[28:30] = struct.pack("<H", 0xFFFE)
    header[30:32] = struct.pack("<H", sector.bit_length() - 1)
    header[32:34] = struct.pack("<H", 6)
    header[44:48] = struct.pack("<I", 1)
    header[48:52] = struct.pack("<I", 1)
    header[56:60] = struct.pack("<I", 4096)
    header[60:64] = struct.pack("<I", ENDOFCHAIN)
    header[68:72] = struct.pack("<I", ENDOFCHAIN)
    header[76:80] = struct.pack("<I", 0)
    for offset in range(80, 512, 4):
        header[offset : offset + 4] = struct.pack("<I", FREESECT)
    # The 512-byte header occupies exactly one sector, zero-padded to the file
    # sector size (3584 bytes of padding for version-4 4096-byte sectors).
    header_sector = bytes(header).ljust(sector, b"\x00")
    return header_sector + fat_sector + directory + b"".join(data_sectors)


DOC_BODY = textwrap.dedent(
    """\
    ## Legacy Office DOC Fixture

    DOC intro alpha marker.

    ### DOC Section Two

    DOC body beta marker follows the heading.

    - DOC bullet one
    - DOC bullet two
    | DOC TABLE KEY   | DOC TABLE VALUE   |
    |-----------------|-------------------|
    | doc-cell-a      | doc-cell-b        |

    Проверка русского текста в DOC.
    """
)

XLS_BODY = textwrap.dedent(
    """\
    | XLS CELL KEY                    | XLS CELL VALUE   |
    |---------------------------------|------------------|
    | xls-alpha                       | xls-beta         |
    | XLS final row marker            |                  |
    | Проверка русского текста в XLS. |                  |
    """
)

PPT_BODY = textwrap.dedent(
    """\
    # Legacy Office PPT Fixture

    - PPT intro alpha marker.
    - PPT bullet beta marker.

    # PPT Second Slide

    - PPT second slide gamma marker.
    - Проверка русского текста в PPT.

    # PPT Third Slide

    - PPT final delta marker.
    """
)

BODIES = {"doc": DOC_BODY, "xls": XLS_BODY, "ppt": PPT_BODY}

FAKE_MEDIA_IMPORT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import hashlib, json, os, sys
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
    ext = source.suffix.casefold().lstrip(".")
    fail_mode = __FAIL_MODE__
    bodies = __BODIES__

    if command == "inspect" or "--dry-run" in rest:
        diagnostics = []
        if fail_mode == "missing_soffice":
            diagnostics = [{
                "level": "error",
                "code": "MISSING_SOFFICE",
                "message": "Legacy Office import requires LibreOffice (soffice).",
                "missing_component": "soffice",
                "source_path": name,
            }]
        payload = {
            "source": {"kind": "file", "path": str(source)},
            "counts": {"document": 1},
            "items": [{"source_path": name, "kind": "document", "extension": "." + ext}],
            "diagnostics": diagnostics,
            "would_write": ["index.md", "catalog.md", "manifest.json"],
            "conflict_groups": [],
        }
        if "--dry-run" in rest:
            payload["dry_run"] = True
            payload["only"] = ["documents", "indexes"]
            payload["unresolved_conflicts"] = []
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(3 if diagnostics else 0)

    if command == "validate":
        manifest = out / "manifest.json"
        if not manifest.is_file():
            print(json.dumps({"status": "failed", "errors": ["missing"], "warnings": []}))
            sys.exit(2)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        errors = [] if data.get("validation", {}).get("status") != "failed" else ["failed"]
        print(json.dumps({"status": "failed" if errors else "clean",
                          "errors": errors, "warnings": []}, ensure_ascii=False))
        sys.exit(2 if errors else 0)

    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    item = {"source_path": name, "kind": "document", "extension": "." + ext}
    if fail_mode == "missing_soffice":
        item.update({
            "status": "blocked",
            "errors": ["Legacy Office import requires LibreOffice (soffice)."],
            "diagnostics": [{
                "level": "error", "code": "MISSING_SOFFICE",
                "message": "Legacy Office import requires LibreOffice (soffice).",
                "missing_component": "soffice", "source_path": name,
            }],
        })
        (out / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "created_at": now(), "updated_at": now(),
            "items": [item],
            "validation": {"status": "failed", "errors": ["item blocked"], "warnings": []},
        }, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"message": "Import blocked"}, ensure_ascii=False))
        sys.exit(3)

    body = bodies[ext]
    target = out / (source.stem + ".md")
    content = (
        '---\\ntype: "source"\\nstatus: "complete"\\nimporter: "media-import"\\n---\\n\\n'
        "# " + source.stem + "\\n\\n" + body
    )
    target.write_text(content, encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    item.update({
        "status": "complete",
        "output_path": target.name,
        "output_sha256": digest,
        "conversion_route": "docling",
        "resumed": "--resume" in rest,
    })
    (out / "manifest.json").write_text(json.dumps({
        "schema_version": 1, "created_at": now(), "updated_at": now(),
        "items": [item],
        "validation": {"status": "clean", "errors": [], "warnings": []},
    }, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"message": "ok"}, ensure_ascii=False))
    """
)


def write_fake_media_import(directory: Path) -> Path:
    body = json.dumps(BODIES, ensure_ascii=False)
    script = FAKE_MEDIA_IMPORT.replace("__BODIES__", body).replace(
        "__FAIL_MODE__", 'os.environ.get("FAKE_FAIL", "")'
    )
    path = directory / "fake-media-import"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


FAKE_SOFFICE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, pathlib, sys

    args = sys.argv[1:]
    if "--version" in args:
        print("LibreOffice 99.0.0.0 fake")
        raise SystemExit(0)
    log = os.environ.get("FAKE_SOFFICE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(args) + "\\n")
    profile = [item for item in args if item.startswith("-env:UserInstallation=")]
    if not profile:
        print("isolated profile required", file=sys.stderr)
        raise SystemExit(4)
    outdir = pathlib.Path(args[args.index("--outdir") + 1])
    target = args[args.index("--convert-to") + 1].split(":", 1)[0]
    source = pathlib.Path(args[-1])
    payload = pathlib.Path(os.environ["FAKE_SOFFICE_CFB"]).read_bytes()
    (outdir / (source.stem + "." + target)).write_bytes(payload)
    """
)


def write_fake_soffice(directory: Path) -> Path:
    path = directory / "fake-soffice"
    path.write_text(FAKE_SOFFICE, encoding="utf-8")
    path.chmod(0o755)
    return path


def fixture_spec(route: str):
    return legacy.FIXTURE_SPECS[route]


def run_main(argv: list[str]) -> tuple[int, dict | None, str]:
    stdout = StringIO()
    stderr = StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = legacy.main(argv)
    payload = None
    text = stdout.getvalue().strip()
    if text.startswith("{"):
        payload = json.loads(text)
    return code, payload, stderr.getvalue()


def test_cfb_scanner() -> None:
    payload = make_cfb({"WordDocument": b"hello world", "1Table": b"table"})
    evidence = legacy.verify_legacy_fixture_bytes(payload, ".doc")
    check("cfb fixture is recognised", evidence.cfb is True)
    check("cfb fixture has no macros", evidence.macro_free is True, str(evidence))
    check("cfb fixture streams are named", {"WordDocument", "1Table"} <= set(evidence.streams))
    check(
        "non-cfb bytes are rejected",
        legacy.verify_legacy_fixture_bytes(b"not ole", ".doc").ok is False,
    )
    macro = make_cfb({"VBA": b"macro", "_VBA_PROJECT": b"project"})
    macro_evidence = legacy.verify_legacy_fixture_bytes(macro, ".doc")
    check("macro storages are rejected", macro_evidence.ok is False)
    check(
        "macro names are reported",
        {"VBA", "_VBA_PROJECT"} <= set(macro_evidence.macros),
        str(macro_evidence.macros),
    )
    embedded = make_cfb({"ObjectPool": b"object"})
    check(
        "embedded objects are rejected",
        legacy.verify_legacy_fixture_bytes(embedded, ".doc").ok is False,
    )

    # Version-4 containers use 4096-byte sectors; the sector offset must follow
    # the size declared in the header, not a hard-coded 512.
    v4 = make_cfb({"WordDocument": b"word body"}, sector_size=4096)
    v4_evidence = legacy.verify_legacy_fixture_bytes(v4, ".doc")
    check("4096-byte sector CFB is recognised", v4_evidence.cfb is True, str(v4_evidence))
    check(
        "4096-byte sector CFB keeps its module stream",
        v4_evidence.module_present is True and v4_evidence.ok is True,
        str(v4_evidence),
    )

    # A sector-size field that does not match the declared major version is
    # inconsistent and must be refused rather than silently mis-offset.
    mismatched = bytearray(make_cfb({"WordDocument": b"word"}, sector_size=512))
    mismatched[30:32] = struct.pack("<H", 12)  # claims 4096 sectors, files are 512
    try:
        legacy.verify_legacy_fixture_bytes(bytes(mismatched), ".doc")
    except legacy.LegacyQualifyError:
        check("inconsistent sector geometry is rejected", True)
    else:
        check(
            "inconsistent sector geometry is rejected",
            legacy.verify_legacy_fixture_bytes(bytes(mismatched), ".doc").ok is False,
        )

    # The expected module must be an actual stream (object type 2). A storage
    # (type 1) that merely shares the name does not carry the document.
    storage_only = make_cfb(
        {"WordDocument": b"word"}, entry_types={"WordDocument": 1}
    )
    storage_evidence = legacy.verify_legacy_fixture_bytes(storage_only, ".doc")
    check(
        "module storage is not a module stream",
        storage_evidence.module_present is False and storage_evidence.ok is False,
        str(storage_evidence),
    )


def test_text_evidence() -> None:
    for route, body in BODIES.items():
        checks, reasons = legacy._text_evidence(fixture_spec(route), body)
        check(f"{route} text evidence passes", not reasons, str(reasons))
        check(f"{route} text evidence covers order", checks["office_text_order"] is True)
    broken = DOC_BODY.replace("DOC bullet two\n", "")
    checks, reasons = legacy._text_evidence(fixture_spec("doc"), broken)
    check("missing phrase fails doc evidence", bool(reasons))
    swapped = (
        DOC_BODY.replace("DOC intro alpha marker.", "TEMP")
        .replace("DOC Section Two", "DOC intro alpha marker.")
        .replace("TEMP", "DOC Section Two")
    )
    checks, reasons = legacy._text_evidence(fixture_spec("doc"), swapped)
    check("reordered phrases fail doc evidence", not checks["office_text_order"])
    xls_broken = XLS_BODY.replace("xls-alpha", "wrong")
    check(
        "changed cell fails xls table evidence",
        bool(legacy._text_evidence(fixture_spec("xls"), xls_broken)[1]),
    )


def test_child_environment(tmp_path: Path) -> None:
    soffice = write_fake_soffice(tmp_path)
    notes: list[str] = []
    environment = legacy._build_environment(tmp_path / "run", str(soffice), notes)
    first = environment["PATH"].split(os.pathsep)[0]
    check("soffice directory leads the child PATH", Path(first) == soffice.parent)
    check("office fallback is disabled", environment["MEDIA_IMPORT_OFFICE_FALLBACK"] == "none")
    check("temporary directory is isolated", environment["TMPDIR"] == str(tmp_path / "run/tmp"))


def test_emit_and_run(tmp_path: Path) -> None:
    media = write_fake_media_import(tmp_path)
    soffice = write_fake_soffice(tmp_path)
    cfb = make_cfb(
        {
            "WordDocument": b"legacy",
            "Workbook": b"legacy",
            "PowerPoint Document": b"legacy",
            "1Table": b"table",
        }
    )
    cfb_path = tmp_path / "fixture.cfb"
    cfb_path.write_bytes(cfb)
    os.environ["FAKE_SOFFICE_CFB"] = str(cfb_path)
    log = tmp_path / "soffice.log"
    os.environ["FAKE_SOFFICE_LOG"] = str(log)

    try:
        import docx  # noqa: F401
        import openpyxl  # noqa: F401
        import pptx  # noqa: F401
    except ImportError:
        skip("fixture emission", "python-docx/python-pptx/openpyxl not installed")
    else:
        fixtures = tmp_path / "emitted"
        code, summary, stderr = run_main(
            [
                "--media-import",
                str(media),
                "--soffice",
                str(soffice),
                "--emit-fixtures",
                str(fixtures),
            ]
        )
        check("emit fixtures exits 0", code == 0, stderr)
        check(
            "emit fixtures writes three binaries",
            all((fixtures / name).is_file() for name in legacy.FIXTURE_NAMES.values()),
        )
        check("emit fixtures writes a manifest", (fixtures / "fixtures.json").is_file())
        check(
            "emit fixtures verifies macro freedom",
            summary is not None and summary["fixtures"]["macro_free"] is True,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        check(
            "every conversion used an isolated profile",
            all(any(a.startswith("-env:UserInstallation=") for a in call) for call in calls),
        )
        check("every conversion ran headless", all("--headless" in call for call in calls))

        # A provided fixture set must not need any fixture-generation libraries.
        run_root = tmp_path / "run"
        code, summary, stderr = run_main(
            [
                "--media-import",
                str(media),
                "--soffice",
                str(soffice),
                "--fixtures-dir",
                str(fixtures),
                "--run-root",
                str(run_root),
            ]
        )
        check("provided fixtures pass", code == 0, stderr)
        assert summary is not None
        check("summary status pass", summary["status"] == "pass", json.dumps(summary))
        check(
            "all stages pass",
            all(
                stage["status"] == "pass"
                for route in summary["routes"]
                for stage in route["stages"].values()
            ),
            json.dumps(summary["routes"], ensure_ascii=False),
        )
        check(
            "conversion route recorded as docling",
            all(
                route["stages"]["confirmed"]["checks"]["conversion_route_docling"]
                for route in summary["routes"]
            ),
        )
        check(
            "resume is recorded",
            all(
                route["stages"]["resume"]["checks"]["resume_resumed"] for route in summary["routes"]
            ),
        )
        check("fixtures are marked macro free", summary["fixtures"]["macro_free"] is True)

    run_root = tmp_path / "provided-run"
    fixtures = tmp_path / "provided"
    fixtures.mkdir()
    for name in legacy.FIXTURE_NAMES.values():
        (fixtures / name).write_bytes(
            make_cfb({"WordDocument": b"word", "Workbook": b"book", "PowerPoint Document": b"ppt"})
        )
    code, summary, stderr = run_main(
        [
            "--media-import",
            str(media),
            "--soffice",
            str(tmp_path / "no-such-soffice"),
            "--fixtures-dir",
            str(fixtures),
            "--run-root",
            str(run_root),
        ]
    )
    check("run without soffice still passes with fixtures", code == 0, stderr)
    assert summary is not None
    check("missing soffice is not invented", summary["libreoffice"]["available"] is False)
    check(
        "default profile creation is checked",
        "default_profile_created" in summary["environment_guards"],
    )

    text = json.dumps(summary, ensure_ascii=False, sort_keys=True)
    check("summary hides run paths", str(run_root) not in text and str(tmp_path) not in text)
    check(
        "summary hides fixture names",
        not any(name in text for name in legacy.FIXTURE_NAMES.values()),
    )
    check("summary hides soffice path", "fake-soffice" not in text)

    blocked_root = tmp_path / "blocked-run"
    os.environ["FAKE_FAIL"] = "missing_soffice"
    try:
        code, summary, stderr = run_main(
            [
                "--media-import",
                str(media),
                "--fixtures-dir",
                str(fixtures),
                "--run-root",
                str(blocked_root),
            ]
        )
    finally:
        os.environ.pop("FAKE_FAIL", None)
    check("missing soffice blocks the route", code == 1, stderr)
    assert summary is not None
    check(
        "blocked summary names soffice",
        any(item["component"] == "soffice" for item in summary["dependency_blockers"]),
        json.dumps(summary["dependency_blockers"]),
    )

    unsafe = tmp_path / "unsafe"
    unsafe.mkdir()
    for name in legacy.FIXTURE_NAMES.values():
        (unsafe / name).write_bytes(make_cfb({"VBA": b"macro"}))
    code, _, stderr = run_main(
        [
            "--media-import",
            str(media),
            "--fixtures-dir",
            str(unsafe),
            "--run-root",
            str(tmp_path / "unsafe-run"),
        ]
    )
    check("macro-bearing fixtures are rejected", code == 3)
    check("rejection is explained", "macro" in stderr.lower(), stderr)


def test_emit_without_soffice(tmp_path: Path) -> None:
    media = write_fake_media_import(tmp_path)
    argv = [
        "--media-import",
        str(media),
        "--soffice",
        str(tmp_path / "no-such-soffice"),
        "--emit-fixtures",
        str(tmp_path / "fixtures"),
    ]
    code, _, stderr = run_main(argv)
    check("fixture emission requires soffice", code == 3, stderr)
    check("missing soffice is named", "soffice" in stderr.lower(), stderr)


def main() -> int:
    temporary = tempfile.mkdtemp(prefix="legacy-office-selftest-")
    try:
        test_cfb_scanner()
        test_text_evidence()
        for name in ("env", "run", "nosoffice"):
            (Path(temporary) / name).mkdir(parents=True, exist_ok=True)
        test_child_environment(Path(temporary) / "env")
        test_emit_and_run(Path(temporary) / "run")
        test_emit_without_soffice(Path(temporary) / "nosoffice")
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
