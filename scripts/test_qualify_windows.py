#!/usr/bin/env python3
"""Self-contained synthetic tests for scripts/qualify_windows.py.

Run with: python scripts/test_qualify_windows.py
These tests use generated fixtures and a fake media-import executable; they
never touch real recordings, models, networks, or the host's policy settings.

The regression focus is a failed or blocked route (for example a missing
Tesseract or an unreachable HTTP source) that has no output artifact: the
runner must record that failure and keep going instead of aborting with an
UnboundLocalError or TypeError.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "qualify_windows", HERE / "qualify_windows.py"
)
assert SPEC and SPEC.loader
qual = importlib.util.module_from_spec(SPEC)
sys.modules["qualify_windows"] = qual
SPEC.loader.exec_module(qual)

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
    import hashlib, json, os, sys
    from datetime import datetime, timezone
    from pathlib import Path

    args = sys.argv[1:]
    if not args:
        sys.exit(2)
    command = args[0]
    rest = args[1:]

    def opt(name, default=None):
        return rest[rest.index(name) + 1] if name in rest else default

    def now():
        return datetime.now(timezone.utc).isoformat()

    source = rest[0] if rest else "source.txt"
    vault = Path(opt("--vault-root", "."))
    out = vault / opt("--output-dir", "out")
    name = Path(source.split("?", 1)[0]).name
    ext = Path(name).suffix.casefold()
    kind = "media" if ext in {".wav", ".mp3", ".mp4"} else (
        "docling" if ext == ".vtt" else "document"
    )

    if command == "inspect" or "--dry-run" in rest:
        payload = {
            "source": {"kind": "remote" if source.startswith("http") else "file",
                       "path": None if source.startswith("http") else source},
            "counts": {kind: 1},
            "items": [{"source_path": name, "kind": kind}],
            "diagnostics": [],
            "would_write": ["index.md", "catalog.md", "manifest.json"],
            "conflict_groups": [],
            "ebooks": {name: {"image_policy": "skip"}} if ext == ".fb2" else {},
            "pdf_preflight": {name: {"status": "not-encrypted"}} if ext == ".pdf" else {},
        }
        if "--dry-run" in rest:
            payload["dry_run"] = True
            payload["only"] = ["media", "documents", "indexes"]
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
        status = "failed" if errors else "clean"
        print(json.dumps({"status": status, "errors": errors, "warnings": []}))
        sys.exit(2 if errors else 0)

    # import --confirmed
    if not out.is_dir():
        out.mkdir(parents=True, exist_ok=True)
    fail_mode = os.environ.get("FAKE_FAIL", "")
    item = {"source_path": name, "kind": kind}
    if source.startswith("http"):
        item["source_uri"] = source
    status = "complete"
    errors = []
    if fail_mode == "failed" and ext in {".png", ".jpg", ".jpeg"}:
        status = "failed"
        errors = ["OCR CLI failed: tesseract not found"]
    elif fail_mode == "blocked_http" and source.startswith("http"):
        status = "blocked"
        errors = {"fetch": "HTTP 404", "detail": "unreachable"}
    elif fail_mode == "blocked_asr" and kind == "media":
        status = "blocked"
        errors = ["MISSING: docling-gigaam not installed"]
    item.update({"status": status, "errors": errors})
    events = []
    if status == "complete":
        md = out / (Path(name).stem + ".md")
        body = "# Fixture\\n\\n## Content\\n\\nThis is the transcript body text."
        md.write_text('---\\n' + 'importer: "media-import"\\n' + '---\\n\\n' + body + "\\n",
                      encoding="utf-8")
        item["output_path"] = md.name
        item["output_sha256"] = hashlib.sha256(md.read_bytes()).hexdigest()
        item["events"] = [
            {"event_id": "e1", "kind": "text", "text": "hello",
             "track": {"start_time": 0.0, "end_time": 1.0, "voice": None}},
        ]
        item["transcription_provider"] = "gigaam"
        item["resolved_transcription_provider"] = "gigaam"
        item["resolved_transcription_model"] = "v3_e2e_rnnt"
        item["resolved_docling_device"] = "cpu"
        item["detection_status"] = "complete"
        item["detection_method"] = "openai-whisper:base"
        item["conversion_route"] = "ocr"
        if "--resume" in rest:
            item["resumed"] = True
    (out / "index.md").write_text("# index\\n", encoding="utf-8")
    (out / "catalog.md").write_text("# catalog\\n", encoding="utf-8")
    validation = {
        "status": "clean" if status == "complete" else "failed",
        "errors": [] if status == "complete" else ["item " + status],
        "warnings": [],
    }
    manifest = {"schema_version": 1, "created_at": now(), "updated_at": now(),
                "items": [item], "validation": validation}
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    print(json.dumps({"message": "Import completed"}))
    sys.exit(0 if status == "complete" else 2 if status == "failed" else 3)
    """
)


def write_fake(tmp: Path) -> Path:
    path = tmp / "fake_media_import"
    path.write_text(FAKE_MEDIA_IMPORT, encoding="utf-8")
    path.chmod(0o755)
    return path


def manifest_case(output: Path, item: dict, status: str = "clean") -> None:
    output.mkdir(parents=True, exist_ok=True)
    now = "2026-12-04T15:00:00+00:00"
    manifest = {
        "schema_version": 1,
        "created_at": now,
        "updated_at": now,
        "validation": {
            "status": status,
            "errors": [] if status != "failed" else ["failed"],
            "warnings": [],
        },
        "items": [item],
    }
    (output / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def check_manifest(route: qual.Route, item: dict, status: str = "clean"):
    output = Path(tempfile.mkdtemp())
    manifest_case(output, item, status)
    (output / "out.md").write_text(
        '---\nimporter: "media-import"\n---\n\n# x\n\ntext\n', encoding="utf-8"
    )
    redactor = qual.Redactor(())
    try:
        return qual._manifest_checks(route, "confirmed", output, None, redactor)
    finally:
        import shutil

        shutil.rmtree(output, ignore_errors=True)


def test_failed_item_without_output() -> None:
    media = qual.Route(
        "http", "http://127.0.0.1:9/clip.wav", "http_media", "media", "media",
        expect_asr=True, expect_gigaam=True, expected_name="clip.wav",
    )
    cases = {
        "blocked-dict-errors": (
            {"source_path": "clip.wav", "kind": "media", "status": "blocked",
             "errors": {"fetch": "HTTP 404", "detail": "unreachable"}, "output_path": None},
            "failed",
        ),
        "failed-string-errors": (
            {"source_path": "clip.wav", "kind": "media", "status": "failed",
             "errors": "OCR CLI is not installed", "output_path": None},
            "failed",
        ),
        "failed-none-errors": (
            {"source_path": "clip.wav", "kind": "media", "status": "failed",
             "errors": None},
            "failed",
        ),
        "blocked-no-errors-key": (
            {"source_path": "clip.wav", "kind": "media", "status": "blocked"},
            "failed",
        ),
    }
    for label, (item, status) in cases.items():
        try:
            checks, reasons, _, _ = check_manifest(media, item, status)
        except Exception as exc:  # noqa: BLE001 - the point is to prove no raise
            check(f"no-output {label} does not raise", False, f"{type(exc).__name__}: {exc}")
            continue
        check(f"no-output {label} does not raise", True)
        check(f"no-output {label} is incomplete", checks.get("item_complete") is False)
        check(f"no-output {label} records a reason", bool(reasons))


def test_missing_referenced_output() -> None:
    doc = qual.Route(
        "image", "image.png", "generated_image", "document", "document",
        expected_name="image.png",
    )
    item = {
        "source_path": "image.png",
        "kind": "document",
        "status": "failed",
        "errors": ["OCR CLI failed: tesseract not found"],
        "output_path": "image.md",
        "output_sha256": "deadbeef",
    }
    checks, reasons, _, _ = check_manifest(doc, item, "failed")
    check("missing artifact is not 'present'", checks.get("output_present") is False)
    check("missing artifact yields a reason", "check_failed:output_present" in reasons)


def test_complete_item_without_events() -> None:
    media = qual.Route(
        "audio", "a.wav", "public_wav", "media", "media",
        expect_asr=True, expect_gigaam=True, expected_name="a.wav",
    )
    item = {
        "source_path": "a.wav",
        "kind": "media",
        "status": "complete",
        "output_path": "out.md",
        "output_sha256": None,
        "events": None,
    }
    checks, reasons, _, _ = check_manifest(media, item)
    check("complete item with no events does not raise", True)
    check("complete item with no events lacks timed events", checks.get("media_events") is False)


def test_item_error_classification() -> None:
    redactor = qual.Redactor(())
    cases = {
        "missing-tesseract": (
            "Required binary 'tesseract' was not found",
            "MISSING_OCR_BINARY",
            "tesseract",
        ),
        "missing-pdf-backend": (
            "Requires any one of 'pdftotext', 'pymupdf'; none was found",
            "MISSING_PDF_TEXT_BACKEND",
            "pdftotext or pymupdf",
        ),
        "missing-soffice": (
            "Legacy Office import requires LibreOffice (soffice).",
            "MISSING_SOFFICE",
            "soffice",
        ),
        "local-url-policy": (
            "URL is not allowed: http://127.0.0.1:8000/clip.wav",
            "LOCAL_URL_POLICY_BLOCKED",
            "public HTTP source",
        ),
    }
    for label, (text, code, component) in cases.items():
        found = qual._classify_item_errors({"errors": [text]}, redactor)
        match = [item for item in found if item["code"] == code]
        check(f"classifies {label}", bool(match), str(found))
        if match:
            check(
                f"{label} names the component",
                match[0]["component"] == component,
                str(match[0]),
            )
    # dict-shaped item errors are classified too
    found = qual._classify_item_errors(
        {"errors": {"ocr": "Required binary 'tesseract' was not found"}}, redactor
    )
    check(
        "classifies dict-shaped item errors",
        any(item["code"] == "MISSING_OCR_BINARY" for item in found),
        str(found),
    )
    # A local URL policy block is a limitation, not a host dependency blocker.
    route = qual.Route("http", "http://127.0.0.1/clip.wav", "http_media", "media", "media")
    check(
        "local URL policy is not a blocker",
        qual._is_blocker("LOCAL_URL_POLICY_BLOCKED", route) is False,
    )
    check(
        "local URL policy is a limitation",
        qual._is_limitation("LOCAL_URL_POLICY_BLOCKED") is True,
    )
    check(
        "missing tesseract is a blocker",
        qual._is_blocker("MISSING_OCR_BINARY", route) is True,
    )


def test_blocked_confirmed_import_does_not_validate_failed_manifest(tmp_path, monkeypatch):
    route = qual.Route("image", "fixture.png", "image", "document", "document")
    output = tmp_path / "corpus-image"
    output.mkdir()
    (output / "manifest.json").write_text("{}", encoding="utf-8")
    calls = []

    def run_stage(route, stage, context):
        calls.append(stage)
        status = "blocked" if stage == "confirmed" else "pass"
        return qual.StageResult(stage=stage, status=status)

    monkeypatch.setattr(qual, "_run_stage", run_stage)
    context = qual.RunContext((), tmp_path, tmp_path, {}, 1, qual.Redactor(()))
    assert qual._run_route(route, context)["status"] == "blocked"
    assert calls == ["inspect", "dry-run", "confirmed"]


def test_http_media_overrides() -> None:
    url = (
        "https://raw.githubusercontent.com/ggml-org/whisper.cpp/"
        "d1be6fde11ac6e0407606b4e42fe72d34add8037/samples/jfk.wav"
    )
    args = qual._parser().parse_args(
        [
            "--media-import", "mi", "--run-root", "/tmp/r",
            "--public-wav", "w.wav", "--model-cache", "m",
            "--http-source", url,
            "--http-provider", "docling-native",
            "--http-model", "whisper_small",
            "--http-language", "en",
        ]
    )
    fixtures = qual.Fixtures(
        Path("/tmp"), Path("/tmp/t.txt"), Path("/tmp/c.vtt"), Path("/tmp/b.fb2"),
        Path("/tmp/a.zip"), Path("/tmp/w.wav"), Path("/tmp/v.mp4"),
        Path("/tmp/i.png"), Path("/tmp/p.pdf"), True, "libx264",
    )
    routes = qual._build_routes(args, fixtures, url, "provided", [])
    http = next(route for route in routes if route.name == "http")
    pairs = dict(zip(http.flags, http.flags[1:], strict=False))
    check(
        "public URL uses docling-native",
        pairs.get("--transcription-provider") == "docling-native",
        str(pairs),
    )
    check("public URL uses given language", pairs.get("--language") == "en", str(pairs))
    check(
        "public URL model is passed via environment",
        dict(http.environment).get("MEDIA_IMPORT_TRANSCRIPTION_MODEL") == "whisper_small",
    )
    check("public URL is not forced to GigaAM", http.expect_gigaam is False)
    check("public URL still expects ASR", http.expect_asr is True)


def test_simple_pdf_has_multiple_lines() -> None:
    import tempfile

    path = Path(tempfile.mkdtemp()) / "fixture.pdf"
    try:
        qual._write_simple_pdf(
            path,
            [
                "Fixture qualification document for optical character recognition.",
                "The quick brown fox jumps over the lazy dog near the river bank.",
                "Media import should recognize this ordinary printed paragraph cleanly.",
            ],
        )
        data = path.read_bytes()
        check("synthetic PDF is a PDF", data.startswith(b"%PDF-"))
        # Each Tj operator emits one text line; three lines must be present.
        check("synthetic PDF has three text lines", data.count(b") Tj") == 3)
        try:
            import pymupdf
        except Exception:
            print("skip - pymupdf not installed; text extraction check skipped")
        else:
            text = pymupdf.open(path)[0].get_text()
            check("synthetic PDF text is extractable", "quick brown fox" in text, text[:120])
    finally:
        import shutil

        shutil.rmtree(path.parent, ignore_errors=True)


def run_end_to_end(tmp: Path) -> None:
    def stage_fixture_bundle(base: Path) -> Path:
        # A staged fixture directory that already satisfies the runner's fixture
        # layout, so this test does not need FFmpeg. We call the route runner
        # directly, which is the unit under regression.
        directory = base / "media тест"
        directory.mkdir(parents=True)
        (directory / "text.txt").write_text("Fixture text.\n", encoding="utf-8")
        (directory / "caption.vtt").write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nA caption fixture.\n",
            encoding="utf-8",
        )
        (directory / "book.fb2").write_text("<FictionBook/>", encoding="utf-8")
        (directory / "audio clip.wav").write_bytes(b"RIFF....WAVEfmt " + b"\x00" * 32)
        (directory / "broken.png").write_bytes(b"not an image")
        return directory

    fake = write_fake(tmp)
    models = tmp / "models"
    (models / "hub").mkdir(parents=True)
    (models / "hub" / "marker").write_text("warm", encoding="utf-8")
    fixtures = stage_fixture_bundle(tmp)
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONUTF8": "1",
        "HF_HOME": str(models),
        "MEDIA_IMPORT_DOCLING_DEVICE": "cpu",
    }
    context = qual.RunContext(
        media_import=(str(fake),),
        run_root=tmp,
        model_cache=models,
        environment=environment,
        timeout_seconds=60,
        redactor=qual.Redactor(()),
    )

    routes = [
        qual.Route(
            "document", str(fixtures / "text.txt"), "text_path",
            "document", "document", expected_name="text.txt",
        ),
        qual.Route(
            "image", str(fixtures / "broken.png"), "generated_image",
            "document", "document", expected_name="broken.png",
        ),
        qual.Route(
            "http", "http://127.0.0.1:9/clip.wav", "http_media",
            "media", "media", expect_asr=True, expect_gigaam=True,
            expected_name="clip.wav",
        ),
    ]

    original = os.environ.copy()
    results = {}
    try:
        for route in routes:
            fail_mode = "blocked_http" if route.name == "http" else "failed"
            # Each route gets its own run root so caches/outputs do not collide.
            route_context = qual.RunContext(
                media_import=context.media_import,
                run_root=tmp / f"run-{route.name}",
                model_cache=models,
                environment={**environment, "FAKE_FAIL": fail_mode},
                timeout_seconds=60,
                redactor=qual.Redactor(()),
            )
            route_context.run_root.mkdir(parents=True)
            results[route.name] = qual._run_route_safe(route, route_context)
    finally:
        os.environ.clear()
        os.environ.update(original)

    check(
        "failed image route is recorded, not aborted",
        results["image"]["status"] == "fail",
        str(results["image"]["status"]),
    )
    check(
        "blocked http route is recorded as blocked",
        results["http"]["status"] in {"blocked", "fail"},
        str(results["http"]["status"]),
    )
    for route in ("image", "http"):
        stages = results[route]["stages"]
        check(
            f"{route} has all five stage records",
            list(stages) == list(qual.STAGES),
            str(list(stages)),
        )
        check(
            f"{route} failure is contained (no unexpected error)",
            all(
                "unexpected_error" not in stage["reasons"]
                and "verification_error" not in stage["reasons"]
                for stage in stages.values()
            ),
            str(stages),
        )


def main() -> int:
    test_failed_item_without_output()
    test_missing_referenced_output()
    test_complete_item_without_events()
    test_item_error_classification()
    test_http_media_overrides()
    test_simple_pdf_has_multiple_lines()
    with tempfile.TemporaryDirectory() as raw:
        run_end_to_end(Path(raw))
    print()
    print(f"{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
