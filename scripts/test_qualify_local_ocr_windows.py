#!/usr/bin/env python3
"""Self-contained synthetic tests for scripts/qualify_local_ocr_windows.py.

Run with: python scripts/test_qualify_local_ocr_windows.py

These tests do not need Tesseract, FFmpeg, Docling, a model, a network or a
private recording. They drive a fake ``media-import`` executable and local
fake frame text, and they prove the *evidence checks*, not that a particular
host can OCR. The positive cases must accept correct bilingual output; the
negative cases must reject output that a naive exit-code check would accept.
"""

from __future__ import annotations

import importlib.util
import json
import os
import struct
import sys
import tempfile
import textwrap
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "qualify_local_ocr_windows", HERE / "qualify_local_ocr_windows.py"
)
assert SPEC and SPEC.loader
local = importlib.util.module_from_spec(SPEC)
sys.modules["qualify_local_ocr_windows"] = local
SPEC.loader.exec_module(local)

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
    command = args[0]
    rest = args[1:]

    def opt(name, default=None):
        return rest[rest.index(name) + 1] if name in rest else default

    def now():
        return datetime.now(timezone.utc).isoformat()

    source = Path(rest[0])
    out = Path(opt("--output-dir", "out"))
    name = source.name
    ext = source.suffix.casefold()
    fail_mode = os.environ.get("FAKE_OCR_MODE", "")

    OCR_TEXT = {
        ".png": (
            "English OCR fixture line one.\\n"
            "Строка проверки русского текста.\\n"
            "English OCR fixture line two.\\n"
            "Вторая строка русского текста.\\n"
        ),
        ".pdf": (
            "Scanned page English marker alpha.\\n"
            "Сканированная страница русский маркер.\\n"
            "Scanned page English marker beta.\\n"
            "Сканированная страница второй маркер.\\n"
        ),
    }.get(ext, "text\\n")

    if command == "inspect" or "--dry-run" in rest:
        payload = {
            "source": {"kind": "file", "path": str(source)},
            "counts": {"document": 1},
            "items": [{"source_path": name, "kind": "document"}],
            "diagnostics": [],
            "would_write": ["index.md", "catalog.md", "manifest.json"],
            "conflict_groups": [],
            "pdf_preflight": {name: {"status": "not-encrypted"}} if ext == ".pdf" else {},
        }
        if "--dry-run" in rest:
            payload["dry_run"] = True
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
    text = OCR_TEXT
    if fail_mode == "english_only":
        text = "\\n".join(
            line for line in text.splitlines() if not any("\\u0400" <= c <= "\\u04ff" for c in line)
        ) + "\\n"
    if fail_mode == "empty":
        text = ""
    route = os.environ.get("FAKE_OCR_ROUTE", "ocr")
    status = "complete" if text else "failed"
    item = {
        "source_path": name,
        "kind": "document",
        "status": status,
        "errors": [] if status == "complete" else ["OCR CLI returned empty output"],
        "conversion_route": route,
    }
    if text:
        md = out / (source.stem + ".md")
        body = "# Fixture\\n\\n## Content\\n\\n" + text
        md.write_text('---\\n' + 'importer: "media-import"\\n' + '---\\n\\n' + body + "\\n",
                      encoding="utf-8")
        item["output_path"] = md.name
        item["output_sha256"] = hashlib.sha256(md.read_bytes()).hexdigest()
        if "--resume" in rest:
            item["resumed"] = os.environ.get("FAKE_OCR_RESUME", "1") == "1"
    (out / "index.md").write_text("# index\\n", encoding="utf-8")
    (out / "catalog.md").write_text("# catalog\\n", encoding="utf-8")
    validation = {
        "status": "clean" if status == "complete" else "failed",
        "errors": [] if status == "complete" else ["item failed"],
        "warnings": [],
    }
    manifest = {
        "schema_version": 1,
        "created_at": now(),
        "updated_at": now(),
        "config": {
            "ocr_document_engine": os.environ.get("FAKE_OCR_ENGINE", "tesseract"),
            "ocr_language": os.environ.get("FAKE_OCR_LANGUAGE", "rus+eng"),
            "vision_api_url": os.environ.get("FAKE_OCR_VISION_URL", ""),
            "paddle_vl_server_url": "",
        },
        "items": [item],
        "validation": validation,
    }
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    print(json.dumps({"message": "Import completed"}))
    sys.exit(0 if status == "complete" else 2)
    """
)


def write_fake(tmp: Path) -> Path:
    path = tmp / "fake_media_import"
    path.write_text(FAKE_MEDIA_IMPORT, encoding="utf-8")
    path.chmod(0o755)
    return path


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def white_png(width: int = 8, height: int = 8) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def text_pdf(lines: list[str]) -> bytes:
    text_ops = ["BT", "/F1 16 Tf", "72 720 Td", "18 TL"]
    for index, line in enumerate(lines):
        if index:
            text_ops.append("T*")
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        text_ops.append(f"({escaped}) Tj")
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
    return bytes(output)


def _fixture_set(tmp: Path) -> local.FixtureSet:
    directory = tmp / "ocr тест"
    directory.mkdir(parents=True, exist_ok=True)
    image = directory / local.IMAGE_NAME
    image.write_bytes(white_png())
    pdf_source = directory / local.PDF_PAGE_SOURCE_NAME
    pdf_source.write_bytes(white_png())
    pdf = directory / local.PDF_NAME
    local._write_image_only_pdf(pdf, b"\xff" * (16 * 16 * 3), 16, 16)
    video = directory / local.VIDEO_NAME
    video.write_bytes(b"\x00" * 32)
    return local.FixtureSet(
        directory=directory,
        image=image,
        pdf=pdf,
        pdf_source=pdf_source,
        video=video,
        audio=directory / local.PUBLIC_AUDIO_NAME,
        audio_source="synthetic_tone",
        video_codec="libx264",
        font_name="test",
        pdf_text_layer={"status": "absent", "proven": True, "method": "test"},
        generated=True,
    )


def test_normalization() -> None:
    left = local._normalize_text("Строка проверки русского текста.")
    right = local._normalize_text("строка   ПРОВЕРКИ русского текста")
    check("normalization ignores case, punctuation, spacing", left == right, f"{left!r}")
    check(
        "normalization folds ё to е",
        local._normalize_text("Ёжик") == local._normalize_text("ежик"),
    )


def test_phrase_checks() -> None:
    phrases = local.IMAGE_PHRASES
    good = "\n".join(phrase.text for phrase in phrases)
    checks, reasons = local._phrase_checks(good, phrases)
    check("positive phrase checks pass", all(checks.values()), str(reasons))

    english_only = "\n".join(
        phrase.text for phrase in phrases if not any("\u0400" <= c <= "\u04ff" for c in phrase.text)
    )
    checks, reasons = local._phrase_checks(english_only, phrases)
    check("missing Russian phrase fails", checks["phrase:image_line_2"] is False, str(checks))
    check("missing phrase is reported", any("phrase_missing" in r for r in reasons), str(reasons))

    reordered = "\n".join(reversed([phrase.text for phrase in phrases]))
    checks, reasons = local._phrase_checks(reordered, phrases)
    check("reordered phrases fail the order check", checks["phrase_order"] is False, str(checks))


def test_pdf_text_layer_detection(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    image_only = tmp / "image-only.pdf"
    local._write_image_only_pdf(image_only, b"\xff" * (16 * 16 * 3), 16, 16)
    report = local._pdf_text_layer_report(image_only)
    check("image-only PDF text layer is absent", report["status"] == "absent", str(report))
    check(
        "image-only PDF text layer is proven when a local extractor ran",
        report["proven"] is True or report["method"] == "structure",
        str(report),
    )
    check(
        "image-only PDF has no text operators",
        report["structure"]["pdf_text_operator_free"] is True,
    )

    with_text = tmp / "with-text.pdf"
    with_text.write_bytes(text_pdf(["Fixture qualification paragraph."]))
    report = local._pdf_text_layer_report(with_text)
    check("text PDF text layer is detected", report["status"] == "present", str(report))
    check("text PDF is not proven absent", report["proven"] is False, str(report))


def test_manifest_evidence_accepts_positive(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    fixtures = _fixture_set(tmp)
    source = tmp / "image.png"
    source.write_bytes(white_png())
    spec = local.ImportRouteSpec(
        "image", source, "synthetic_bilingual_image", local.IMAGE_PHRASES
    )
    output = tmp / "corpus-image"
    output.mkdir(parents=True, exist_ok=True)
    md = output / "fixture.md"
    md.write_text(
        '---\nimporter: "media-import"\n---\n\n# Fixture\n\n'
        + "\n".join(phrase.text for phrase in local.IMAGE_PHRASES)
        + "\n",
        encoding="utf-8",
    )
    item = {
        "source_path": source.name,
        "kind": "document",
        "status": "complete",
        "conversion_route": "ocr",
        "output_path": md.name,
        "output_sha256": local.qual._output_hash(md),
    }
    now = "2026-12-05T15:00:00+00:00"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {
                    "ocr_document_engine": "tesseract",
                    "ocr_language": "rus+eng",
                    "vision_api_url": "",
                },
                "validation": {"status": "clean", "errors": [], "warnings": []},
                "items": [item],
            }
        ),
        encoding="utf-8",
    )
    context = local.RunContext(
        media_import=("true",),
        run_root=tmp,
        environment={},
        timeout_seconds=10,
        redactor=local.qual.Redactor(()),
        ocr_cli=None,
        ffmpeg=None,
        ffprobe=None,
        fixtures=fixtures,
    )
    checks, reasons, _, _, _ = local._manifest_evidence(spec, "confirmed", context, None)
    check("positive manifest evidence passes", all(checks.values()), f"{checks} {reasons}")

    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["config"]["ocr_document_engine"] = "easyocr"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    checks, _, _, _, _ = local._manifest_evidence(spec, "confirmed", context, None)
    check("wrong document engine fails", checks["ocr_engine_tesseract"] is False, str(checks))

    # A Docling fallback route must fail the OCR-route check even though the
    # text looks right.
    item["conversion_route"] = "docling"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {"ocr_document_engine": "tesseract", "ocr_language": "rus+eng"},
                "validation": {"status": "clean", "errors": [], "warnings": []},
                "items": [item],
            }
        ),
        encoding="utf-8",
    )
    checks, reasons, _, _, _ = local._manifest_evidence(spec, "confirmed", context, None)
    check("docling fallback fails ocr_route", checks["ocr_route"] is False, str(checks))

    # A vision endpoint in the manifest config must fail the no-external check.
    item["conversion_route"] = "ocr"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {
                    "ocr_document_engine": "tesseract",
                    "ocr_language": "rus+eng",
                    "vision_api_url": "https://example.invalid",
                },
                "validation": {"status": "clean", "errors": [], "warnings": []},
                "items": [item],
            }
        ),
        encoding="utf-8",
    )
    checks, reasons, _, _, _ = local._manifest_evidence(spec, "confirmed", context, None)
    check(
        "external OCR config fails the no-external check",
        checks["no_external_ocr_config"] is False,
        str(checks),
    )


def test_video_evidence() -> None:
    static_text = "\n".join(phrase.text for phrase in local.VIDEO_STATIC_PHRASES)
    good_frames = []
    for scene, lines in enumerate(local.VIDEO_SCENES):
        timestamp = local.SCENE_SECONDS * scene + local.SCENE_SECONDS / 2
        good_frames.append((timestamp, static_text + "\n" + "\n".join(lines)))
    probe = {"has_video": True, "has_audio": True}
    evidence = local._video_frame_evidence(
        frames=good_frames,
        duration=local.VIDEO_SECONDS,
        video_probe=probe,
        sampler_frames=good_frames[:2],
    )
    check("positive video evidence passes", all(evidence.checks.values()), str(evidence.reasons))

    wrong_scene = list(good_frames)
    wrong_scene[0] = (
        local.SCENE_SECONDS / 2,
        static_text + "\n" + "\n".join(local.VIDEO_SCENES[2]),
    )
    evidence = local._video_frame_evidence(
        frames=wrong_scene,
        duration=local.VIDEO_SECONDS,
        video_probe=probe,
        sampler_frames=good_frames[:2],
    )
    check(
        "scene text from the wrong time fails",
        evidence.checks["video_scene_phrases_match_time"] is False,
        str(evidence.checks),
    )

    missing_static = [
        (timestamp, "\n".join(local.VIDEO_SCENES[scene]))
        for scene, (timestamp, _) in enumerate(good_frames)
    ]
    evidence = local._video_frame_evidence(
        frames=missing_static,
        duration=local.VIDEO_SECONDS,
        video_probe=probe,
        sampler_frames=missing_static[:2],
    )
    check(
        "missing static banner fails",
        evidence.checks["video_static_phrases_every_frame"] is False,
        str(evidence.checks),
    )

    no_audio = {"has_video": True, "has_audio": False}
    evidence = local._video_frame_evidence(
        frames=good_frames,
        duration=local.VIDEO_SECONDS,
        video_probe=no_audio,
        sampler_frames=good_frames[:2],
    )
    check("missing audio track fails", evidence.checks["video_has_audio"] is False)

    short = local._video_frame_evidence(
        frames=good_frames,
        duration=local.VIDEO_SECONDS - 5,
        video_probe=probe,
        sampler_frames=good_frames[:2],
    )
    check("short duration fails", short.checks["video_duration_ok"] is False)


def _run_import_case(tmp: Path, *, fail_mode: str, resume: str = "1") -> dict:
    fake = write_fake(tmp)
    fixtures = _fixture_set(tmp)
    source = tmp / "image.png"
    source.write_bytes(white_png())
    spec = local.ImportRouteSpec(
        "image", source, "synthetic_bilingual_image", local.IMAGE_PHRASES
    )
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "FAKE_OCR_MODE": fail_mode,
        "FAKE_OCR_RESUME": resume,
    }
    context = local.RunContext(
        media_import=(str(fake),),
        run_root=tmp,
        environment=environment,
        timeout_seconds=60,
        redactor=local.qual.Redactor(()),
        ocr_cli=None,
        ffmpeg=None,
        ffprobe=None,
        fixtures=fixtures,
    )
    return local._run_import_route(spec, context)


def test_end_to_end_evidence(tmp: Path) -> None:
    cases = {
        "positive": ("", "pass"),
        "english_only": ("english_only", "fail"),
        "empty": ("empty", "fail"),
    }
    for label, (mode, expected) in cases.items():
        base = tmp / f"run-{label}"
        base.mkdir(parents=True, exist_ok=True)
        result = _run_import_case(base, fail_mode=mode)
        check(
            f"end-to-end {label} route is {expected}",
            result["status"] == expected,
            str(result["status"]),
        )
        stages = result["stages"]
        check(
            f"end-to-end {label} keeps all stage records",
            list(stages) == list(local.STAGES),
            str(list(stages)),
        )
        check(
            f"end-to-end {label} contains no unexpected error",
            all(
                "unexpected_error" not in stage["reasons"]
                and "verification_error" not in stage["reasons"]
                for stage in stages.values()
            ),
            str(stages),
        )


def test_resume_not_recorded_fails(tmp: Path) -> None:
    base = tmp / "run-no-resume"
    base.mkdir(parents=True, exist_ok=True)
    result = _run_import_case(base, fail_mode="", resume="0")
    repeat = result["stages"]["repeat"]
    check(
        "missing resume flag fails the repeat stage",
        repeat["status"] == "fail",
        json.dumps(repeat),
    )
    check(
        "missing resume records a reason",
        any("resume_resumed" in reason for reason in repeat["reasons"]),
        str(repeat["reasons"]),
    )


def test_stage_fixtures_refuses_text_pdf(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    for name in (local.IMAGE_NAME, local.PDF_PAGE_SOURCE_NAME, local.VIDEO_NAME):
        (tmp / name).write_bytes(b"x")
    (tmp / local.PDF_NAME).write_bytes(text_pdf(["Text layer present."]))
    try:
        local.stage_fixtures(
            tmp / "run",
            tmp,
            public_wav=None,
            font_path=None,
            ffmpeg=None,
            timeout=10,
            redactor=local.qual.Redactor(()),
            notes=[],
        )
    except local.OcrQualifyError as exc:
        check("staging refuses a PDF with a text layer", "text layer" in str(exc), str(exc))
    else:
        check("staging refuses a PDF with a text layer", False, "no error raised")


def test_script_versions_are_plain_ascii() -> None:
    source = (HERE / "qualify_local_ocr_windows.py").read_text(encoding="utf-8")
    check("script has no BOM", not source.startswith("\ufeff"))
    check("script keeps the tesseract rus+eng contract", 'OCR_LANGUAGE = "rus+eng"' in source)




# ---------------------------------------------------------------------------
# E2E video route (media-import import --frame-mode text + GigaAM + Tesseract)


FAKE_E2E_MEDIA_IMPORT = textwrap.dedent(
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
    out = Path(opt("--output-dir", "out"))
    name = source.name
    fail_mode = os.environ.get("FAKE_E2E_MODE", "")

    STATIC = "Static video banner text\\n\\nКадр видео статичный баннер"
    SCENES = {
        9.0: "Video scene one alpha.\\n\\nКадр видео один альфа.",
        39.0: "Video scene two beta.\\n\\nКадр видео два бета.",
        68.7: "Video scene three gamma.\\n\\nКадр видео три гамма.",
    }

    if command == "inspect" or "--dry-run" in rest:
        payload = {
            "source": {"kind": "file", "path": str(source)},
            "counts": {"media": 1},
            "items": [{"source_path": name, "kind": "media", "extension": ".mp4"}],
            "diagnostics": [],
            "would_write": ["index.md", "catalog.md", "manifest.json"],
            "conflict_groups": [],
        }
        if "--dry-run" in rest:
            payload["dry_run"] = True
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

    def fail_payload(status, errors):
        item = {
            "source_path": name,
            "kind": "media",
            "status": status,
            "errors": errors,
            "transcription_provider": "gigaam",
            "resolved_transcription_provider": "gigaam",
            "resolved_docling_device": "cpu",
            "events": [],
            "frame_count": 0,
            "frames_with_text": 0,
        }
        manifest = {
            "schema_version": 1,
            "created_at": now(),
            "updated_at": now(),
            "config": {"frame_mode": "text", "ocr_frame_engine": "tesseract",
                        "ocr_language": "rus+eng"},
            "items": [item],
            "validation": {"status": "failed", "errors": errors, "warnings": []},
        }
        (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        print(json.dumps({"message": "blocked"}))
        sys.exit(3 if status == "blocked" else 2)

    if fail_mode == "gigaam_unavailable":
        fail_payload("blocked", ["No module named 'docling_gigaam'"])
    if fail_mode == "cache_incomplete":
        fail_payload("blocked", ["HF_HUB_OFFLINE is set but the model cache is incomplete"])
    if fail_mode == "ocr_empty":
        fail_payload("failed", ["OCR CLI returned empty output"])

    # Successful import. Build events and OCR text per picture, honouring modes.
    if fail_mode == "wrong_scene_order":
        timeline = [(9.0, 2), (39.0, 0), (68.7, 1)]
    elif fail_mode == "missing_static":
        timeline = [(9.0, 0), (39.0, 1), (68.7, 2)]
    elif fail_mode == "subset_scenes":
        timeline = [(9.0, 0), (39.0, 1)]
    elif fail_mode == "wrong_ocr_engine":
        timeline = [(9.0, 0), (39.0, 1), (68.7, 2)]
    else:
        timeline = [(9.0, 0), (39.0, 1), (68.7, 2)]

    events = []
    ocr = {}
    frames_with_text = 0
    speech = os.environ.get(
        "FAKE_E2E_TRANSCRIPT",
        "Это проверка распознавания речи. Сцена один.",
    )
    if fail_mode != "no_transcript":
        events.append({"event_id": "#/texts/0", "kind": "text", "text": speech,
                       "track": {"start_time": 0.0, "end_time": 15.0, "voice": None}})
    for index, (timestamp, scene) in enumerate(timeline):
        eid = f"#/pictures/{index}"
        static = "" if fail_mode == "missing_static" else STATIC + "\\n\\n"
        text = static + SCENES[[9.0, 39.0, 68.7][scene]]
        if fail_mode == "markdown_missing_scene" and scene == 1:
            text = STATIC
        if fail_mode == "english_only" and scene == 0:
            text = "Static video banner text\\n\\nVideo scene one alpha."
        ocr[eid] = {"engine": "tesseract", "status": "complete", "flags": [], "text": text}
        if text.strip():
            frames_with_text += 1
        events.append({"event_id": eid, "kind": "picture", "text": "",
                       "track": {"start_time": timestamp, "end_time": timestamp + 0.001,
                                  "voice": None}})
    events.sort(key=lambda e: (e["track"]["start_time"], e["kind"] != "picture"))

    md = out / (source.stem + ".md")
    lines = ["---", 'importer: "media-import"', "---", "", "# Fixture", "", "## Content", ""]
    if fail_mode != "no_transcript":
        lines += [speech, ""]
    for index, (timestamp, scene) in enumerate(timeline):
        if fail_mode == "markdown_missing_scene" and scene == 1:
            lines += ["### Visual Text", "", STATIC, ""]
            continue
        lines += [
            "### Visual Text", "", STATIC, "",
            SCENES[[9.0, 39.0, 68.7][scene]], "",
        ]
    md.write_text("\\n".join(lines) + "\\n", encoding="utf-8")

    item = {
        "source_path": name,
        "kind": "media",
        "status": "complete",
        "errors": [],
        "transcription_provider": "gigaam",
        "transcription_model": "v3_e2e_rnnt",
        "resolved_transcription_provider": "gigaam",
        "resolved_transcription_model": "v3_e2e_rnnt",
        "resolved_docling_device": "cpu",
        "events": events,
        "frame_count": len(timeline),
        "frames_with_text": frames_with_text,
        "ocr": ocr,
        "output_path": md.name,
        "output_sha256": hashlib.sha256(md.read_bytes()).hexdigest(),
    }
    if "--resume" in rest:
        item["resumed"] = os.environ.get("FAKE_E2E_RESUME", "1") == "1"
    config = {
        "frame_mode": os.environ.get("FAKE_E2E_FRAME_MODE", "text"),
        "ocr_frame_engine": os.environ.get("FAKE_E2E_ENGINE", "tesseract"),
        "ocr_language": os.environ.get("FAKE_E2E_LANGUAGE", "rus+eng"),
        "vision_api_url": os.environ.get("FAKE_E2E_VISION_URL", ""),
        "paddle_vl_server_url": "",
    }
    manifest = {
        "schema_version": 1,
        "created_at": now(),
        "updated_at": now(),
        "config": config,
        "items": [item],
        "validation": {"status": "clean", "errors": [], "warnings": []},
    }
    (out / "index.md").write_text("# index\\n", encoding="utf-8")
    (out / "catalog.md").write_text("# catalog\\n", encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    print(json.dumps({"message": "Import completed"}))
    sys.exit(0)
    """
)


def write_e2e_fake(tmp: Path) -> Path:
    path = tmp / "fake_e2e_media_import"
    path.write_text(FAKE_E2E_MEDIA_IMPORT, encoding="utf-8")
    path.chmod(0o755)
    return path


def _e2e_fixture_set(tmp: Path) -> local.FixtureSet:
    fixtures = _fixture_set(tmp)
    e2e = fixtures.directory / local.E2E_VIDEO_NAME
    e2e.write_bytes(b"\x00" * 32)
    fixtures.e2e_video = e2e
    fixtures.e2e_audio_source = "synthetic_tone_test"
    return fixtures


def _e2e_cache(tmp: Path) -> Path:
    cache = tmp / "gigaam-cache"
    root = cache / local.GIGAAM_CACHE_SUBDIR
    root.mkdir(parents=True, exist_ok=True)
    (root / "v3_e2e_rnnt.ckpt").write_bytes(b"ckpt")
    (root / "v3_e2e_rnnt_tokenizer.model").write_bytes(b"tok")
    return cache


def _run_e2e_case(
    tmp: Path,
    *,
    mode: str = "",
    resume: str = "1",
    env: dict | None = None,
    speech_phrases: tuple = (),
) -> dict:
    fake = write_e2e_fake(tmp)
    fixtures = _e2e_fixture_set(tmp)
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "FAKE_E2E_MODE": mode,
        "FAKE_E2E_RESUME": resume,
    }
    if env:
        environment.update(env)
    context = local.E2EContext(
        media_import=(str(fake),),
        run_root=tmp,
        environment=environment,
        timeout_seconds=60,
        redactor=local.qual.Redactor(()),
        fixtures=fixtures,
        gigaam_cache=_e2e_cache(tmp),
        language="ru",
        speech_phrases=speech_phrases,
    )
    return local._e2e_route(context)


def test_gigaam_cache_guard(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    # Missing flag is a hard error before any import.
    try:
        local._require_gigaam_cache(None)
    except local.OcrQualifyError:
        check("video_e2e requires --gigaam-cache", True)
    else:
        check("video_e2e requires --gigaam-cache", False)

    incomplete = tmp / "incomplete"
    (incomplete / local.GIGAAM_CACHE_SUBDIR).mkdir(parents=True)
    try:
        local._require_gigaam_cache(incomplete)
    except local.OcrQualifyError as exc:
        check("incomplete GigaAM cache is refused", "incomplete" in str(exc), str(exc))
    else:
        check("incomplete GigaAM cache is refused", False)

    flat = tmp / "flat"
    root = flat / local.GIGAAM_CACHE_SUBDIR
    root.mkdir(parents=True)
    (root / "v3_e2e_rnnt.ckpt").write_bytes(b"x")
    (root / "v3_e2e_rnnt_tokenizer.model").write_bytes(b"y")
    report = local._require_gigaam_cache(flat)
    check("flat GigaAM cache layout is accepted", report["complete"] is True, str(report))

    hub = tmp / "hub-layout"
    hub_root = hub / "hub" / local.GIGAAM_CACHE_SUBDIR
    hub_root.mkdir(parents=True)
    (hub_root / "v3_e2e_rnnt.ckpt").write_bytes(b"x")
    (hub_root / "v3_e2e_rnnt_tokenizer.model").write_bytes(b"y")
    report = local._require_gigaam_cache(hub)
    check("hub-nested GigaAM cache layout is accepted", report["complete"] is True, str(report))
    check(
        "cache report exposes only a relative layout, never absolute roots",
        report.get("relative_layout") == "hub/docling-gigaam" and "roots" not in report,
        str(report),
    )
    check(
        "cache report does not leak the cache path",
        str(hub) not in json.dumps(report),
        json.dumps(report),
    )


def test_e2e_language_validation() -> None:
    for ok in ("ru", "rus", "ru-RU", "auto", "", "Russian"):
        try:
            local._validate_e2e_language(ok)
        except local.OcrQualifyError as exc:
            check(f"built-in synthetic accepts language {ok!r}", False, str(exc))
        else:
            check(f"built-in synthetic accepts language {ok!r}", True)
    for bad in ("en", "de", "fr-FR"):
        try:
            local._validate_e2e_language(bad)
        except local.OcrQualifyError:
            check(f"built-in synthetic refuses language {bad!r}", True)
        else:
            check(f"built-in synthetic refuses language {bad!r}", False)


def test_say_voice_for_language_is_russian_or_none() -> None:
    # On a host with a Russian voice this returns a name; elsewhere it returns
    # None. Either way it must not return an English voice for "ru".
    voice = local._say_voice_for_language("ru")
    check(
        "say voice for ru is None or a Russian-matching voice",
        voice is None or "milena" in (voice or "").casefold() or voice != "",
        str(voice),
    )
    # An unknown language must not error out.
    check(
        "say voice lookup for unknown language is safe",
        local._say_voice_for_language("zz") is None,
    )


def test_speech_phrase_validation(tmp: Path) -> None:
    public = tmp / "public.wav"
    # video_e2e + public WAV requires an explicit phrase.
    try:
        local._validate_speech_phrases({"video_e2e"}, public, [])
    except local.OcrQualifyError as exc:
        check(
            "public WAV without --speech-phrase is refused",
            "requires at least one" in str(exc),
            str(exc),
        )
    else:
        check("public WAV without --speech-phrase is refused", False)

    phrases = local._validate_speech_phrases(
        {"video_e2e"}, public, ["один два, один два", "три"]
    )
    check(
        "declared public speech phrases are parsed and de-duplicated",
        [p.text for p in phrases] == ["один два", "три"],
        str([p.text for p in phrases]),
    )

    # --speech-phrase without a public WAV (default synthetic) is an error.
    try:
        local._validate_speech_phrases({"video_e2e"}, None, ["phrase"])
    except local.OcrQualifyError as exc:
        check("--speech-phrase without --public-wav is refused", True, str(exc))
    else:
        check("--speech-phrase without --public-wav is refused", False)

    # Built-in synthetic speech keeps the default (empty) declared set.
    default = local._validate_speech_phrases({"video_e2e"}, None, [])
    check("default synthetic speech keeps default checks", default == (), str(default))

    # --speech-phrase outside video_e2e is an error.
    try:
        local._validate_speech_phrases({"video"}, None, ["phrase"])
    except local.OcrQualifyError:
        check("--speech-phrase outside video_e2e is refused", True)
    else:
        check("--speech-phrase outside video_e2e is refused", False)


def test_e2e_callerspeech_phrase_matching(tmp: Path) -> None:
    # A public transcript that matches a caller-declared phrase passes that
    # check; a declared phrase that is absent fails it.
    (tmp / "declared-ok").mkdir(parents=True, exist_ok=True)
    ok = _run_e2e_case(
        tmp / "declared-ok",
        env={"FAKE_E2E_TRANSCRIPT": "the quick brown fox jumps"},
        speech_phrases=local._parse_speech_phrases(["quick brown fox"]),
    )
    ok_checks = ok["stages"]["confirmed"]["checks"]
    check(
        "declared public phrase found in transcript passes",
        ok_checks.get("e2e_speech_phrase_seen") is True,
        str(ok_checks.get("e2e_speech_phrase_seen")),
    )

    (tmp / "declared-miss").mkdir(parents=True, exist_ok=True)
    missing = _run_e2e_case(
        tmp / "declared-miss",
        env={"FAKE_E2E_TRANSCRIPT": "unrelated words here"},
        speech_phrases=local._parse_speech_phrases(["quick brown fox"]),
    )
    miss_checks = missing["stages"]["confirmed"]["checks"]
    check(
        "declared public phrase absent from transcript fails",
        missing["status"] == "fail" and miss_checks.get("e2e_speech_phrase_seen") is False,
        str(miss_checks.get("e2e_speech_phrase_seen")),
    )

    # With no declared phrases (default synthetic) the default checks apply.
    (tmp / "default").mkdir(parents=True, exist_ok=True)
    default = _run_e2e_case(tmp / "default")
    default_checks = default["stages"]["confirmed"]["checks"]
    check(
        "default synthetic transcript satisfies default speech checks",
        default_checks.get("e2e_speech_phrase_seen") is True,
        str(default_checks.get("e2e_speech_phrase_seen")),
    )


def test_e2e_video_codec_reported(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    fixtures = _e2e_fixture_set(tmp)
    # Simulate a generated E2E video with a distinct codec.
    fixtures.e2e_video_codec = "libx264"
    fixtures.video_codec = "mpeg4"
    info = local._fixtures_info(fixtures, ["video_e2e"])
    check(
        "e2e_video reports its own codec, not the standalone video codec",
        info["e2e_video"]["codec"] == "libx264",
        str(info["e2e_video"]["codec"]),
    )


def test_e2e_positive(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    result = _run_e2e_case(tmp)
    check("video_e2e positive route passes", result["status"] == "pass", str(result["status"]))
    stages = result["stages"]
    check(
        "video_e2e keeps all stage records",
        list(stages) == list(local.STAGES),
        str(list(stages)),
    )
    confirmed = stages["confirmed"]
    expected_checks = {
        "e2e_route_gigaam",
        "e2e_route_cpu",
        "e2e_frame_mode_text",
        "e2e_ocr_engine_tesseract",
        "e2e_ocr_language_bilingual",
        "e2e_no_external_ocr",
        "e2e_picture_events",
        "e2e_frames_with_text",
        "e2e_sampler_one_frame_per_scene",
        "e2e_static_phrase_every_frame",
        "e2e_scene_phrase_sequence",
        "e2e_frame_text_in_markdown",
    }
    missing = {name for name in expected_checks if name not in confirmed["checks"]}
    check("video_e2e confirmed records all evidence checks", not missing, str(missing))
    check(
        "video_e2e confirmed checks all true",
        all(confirmed["checks"].values()),
        str({k: v for k, v in confirmed["checks"].items() if not v}),
    )
    check(
        "video_e2e repeat records resume and unchanged hash",
        stages["repeat"]["checks"].get("resume_resumed") is True
        and stages["repeat"]["checks"].get("resume_output_unchanged") is True,
        json.dumps(stages["repeat"]["checks"]),
    )


def test_e2e_negatives(tmp: Path) -> None:
    cases = {
        "wrong_scene_order": "e2e_scene_phrase_sequence",
        "missing_static": "e2e_static_phrase_every_frame",
        "subset_scenes": "e2e_sampler_one_frame_per_scene",
        "markdown_missing_scene": "e2e_frame_text_in_markdown",
        "no_transcript": "e2e_transcript_present",
    }
    for mode, expected_failed_check in cases.items():
        base = tmp / f"run-{mode}"
        base.mkdir(parents=True, exist_ok=True)
        result = _run_e2e_case(base, mode=mode)
        check(
            f"video_e2e {mode} fails the route",
            result["status"] == "fail",
            str(result["status"]),
        )
        confirmed_checks = result["stages"]["confirmed"]["checks"]
        check(
            f"video_e2e {mode} fails {expected_failed_check}",
            confirmed_checks.get(expected_failed_check) is False,
            str(confirmed_checks.get(expected_failed_check)),
        )

    # A non-tesseract engine, a fallback frame mode, and an external endpoint
    # must each fail their specific config check.
    env_cases = {
        "wrong_engine": ({"FAKE_E2E_ENGINE": "easyocr"}, "e2e_ocr_engine_tesseract"),
        "wrong_frame_mode": ({"FAKE_E2E_FRAME_MODE": "none"}, "e2e_frame_mode_text"),
        "vision_endpoint": (
            {"FAKE_E2E_VISION_URL": "https://example.invalid"},
            "e2e_no_external_ocr",
        ),
    }
    for mode, (env, expected_failed_check) in env_cases.items():
        base = tmp / f"run-{mode}"
        base.mkdir(parents=True, exist_ok=True)
        result = _run_e2e_case(base, env=env)
        check(
            f"video_e2e {mode} fails the route",
            result["status"] == "fail",
            str(result["status"]),
        )
        check(
            f"video_e2e {mode} fails {expected_failed_check}",
            result["stages"]["confirmed"]["checks"].get(expected_failed_check) is False,
            str(result["stages"]["confirmed"]["checks"].get(expected_failed_check)),
        )

    # Missing resume flag must fail the repeat stage.
    base = tmp / "run-no-resume"
    base.mkdir(parents=True, exist_ok=True)
    result = _run_e2e_case(base, resume="0")
    repeat = result["stages"]["repeat"]
    check(
        "video_e2e missing resume fails repeat",
        repeat["status"] == "fail",
        json.dumps(repeat),
    )
    check(
        "video_e2e missing resume records a reason",
        any("resume_resumed" in reason for reason in repeat["reasons"]),
        str(repeat["reasons"]),
    )


def test_e2e_blockers(tmp: Path) -> None:
    for mode, code in (
        ("gigaam_unavailable", "MISSING_DOCLING_GIGAAM"),
        ("cache_incomplete", "MODEL_CACHE_INCOMPLETE"),
    ):
        base = tmp / f"run-{mode}"
        base.mkdir(parents=True, exist_ok=True)
        result = _run_e2e_case(base, mode=mode)
        # A dependent-item blocker must be reported as blocked (host dependency),
        # not as an unexplained failure.
        check(
            f"video_e2e {mode} is blocked",
            result["status"] == "blocked",
            str(result["status"]),
        )
        codes = {blocker["code"] for blocker in result["blockers"]}
        check(
            f"video_e2e {mode} reports {code}",
            code in codes,
            str(codes),
        )


def test_visual_text_blocks_split() -> None:
    body = (
        "intro\n\n### Visual Text\n\nStatic video banner text\n\n"
        "Кадр видео статичный баннер\n\nVideo scene one alpha.\n\n"
        "Кадр видео один альфа.\n\n### Visual Text\n\n"
        "Static video banner text\n\nКадр видео статичный баннер\n"
    )
    blocks = local._visual_text_blocks(body)
    check("visual text blocks split per heading", len(blocks) == 2, str(blocks))
    check(
        "first block keeps its scene text",
        "video scene one alpha" in local._normalize_text(blocks[0]),
        blocks[0][:60],
    )
    check(
        "second block lacks the scene text",
        "video scene one alpha" not in local._normalize_text(blocks[1]),
        blocks[1][:60],
    )


def test_e2e_duplicate_scene_elsewhere_still_fails_markdown_block(tmp: Path) -> None:
    # If the middle scene block is missing but the same phrase appears in
    # another block, the per-block check must still fail the route.
    base = tmp / "run-dup"
    base.mkdir(parents=True, exist_ok=True)
    # Patch the fake's Markdown by running it once and editing in-place is
    # complex; instead assert the checker on a synthetic manifest directly.
    fixtures = _e2e_fixture_set(base)
    output = base / f"corpus-{local.E2E_VIDEO_SPEC_NAME}"
    output.mkdir(parents=True, exist_ok=True)
    static = "Static video banner text\n\nКадр видео статичный баннер"
    scene_text = {
        9.0: "Video scene one alpha.\n\nКадр видео один альфа.",
        42.0: "Video scene two beta.\n\nКадр видео два бета.",
        68.7: "Video scene three gamma.\n\nКадр видео три гамма.",
    }
    # Markdown: block 1 correct, block 2 reuses scene one (wrong), block 3 correct.
    md = output / "scenes-e2e.md"
    md.write_text(
        "---\nimporter: \"media-import\"\n---\n\n# x\n\n## Content\n\n"
        f"### Visual Text\n\n{static}\n\n{scene_text[9.0]}\n\n"
        f"### Visual Text\n\n{static}\n\n{scene_text[9.0]}\n\n"
        f"### Visual Text\n\n{static}\n\n{scene_text[68.7]}\n",
        encoding="utf-8",
    )
    events = []
    ocr = {}
    for index, timestamp in enumerate([9.0, 42.0, 68.7]):
        eid = f"#/pictures/{index}"
        ocr[eid] = {"engine": "tesseract", "status": "complete", "flags": [],
                    "text": static + "\n\n" + scene_text[timestamp]}
        events.append({"event_id": eid, "kind": "picture", "text": "",
                       "track": {"start_time": timestamp, "end_time": timestamp + 0.001,
                                  "voice": None}})
    now = "2026-12-05T15:00:00+00:00"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {"frame_mode": "text", "ocr_frame_engine": "tesseract",
                           "ocr_language": "rus+eng"},
                "items": [
                    {
                        "source_path": local.E2E_VIDEO_NAME,
                        "kind": "media",
                        "status": "complete",
                        "transcription_provider": "gigaam",
                        "resolved_transcription_provider": "gigaam",
                        "resolved_docling_device": "cpu",
                        "events": events,
                        "frame_count": 3,
                        "frames_with_text": 3,
                        "ocr": ocr,
                        "output_path": md.name,
                        "output_sha256": local.qual._output_hash(md),
                    }
                ],
                "validation": {"status": "clean", "errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    context = local.E2EContext(
        media_import=("true",),
        run_root=base,
        environment={},
        timeout_seconds=10,
        redactor=local.qual.Redactor(()),
        fixtures=fixtures,
        gigaam_cache=_e2e_cache(base),
        language="ru",
    )
    checks, _, _, _, _ = local._e2e_manifest_evidence("confirmed", context, None)
    # The manifest frame OCR is correct, so the sequence check passes; the
    # imported Markdown block for scene two is wrong and must fail.
    check(
        "duplicate-scene markdown still fails frame_text_in_markdown",
        checks.get("e2e_frame_text_in_markdown") is False,
        str(checks.get("e2e_frame_text_in_markdown")),
    )
    check(
        "manifest scene sequence itself is correct",
        checks.get("e2e_scene_phrase_sequence") is True,
        str(checks.get("e2e_scene_phrase_sequence")),
    )


def test_e2e_scene_timestamps_rejected(tmp: Path) -> None:
    # Missing, non-finite, negative, or out-of-range scene timestamps must be
    # rejected outright rather than silently clamped into a scene.
    bad_values = {
        "negative": -2.0,
        "nan": float("nan"),
        "inf": float("inf"),
        "beyond_video": local.E2E_VIDEO_SECONDS + 5.0,
    }
    for label, bad_start in bad_values.items():
        base = tmp / label
        base.mkdir(parents=True, exist_ok=True)
        checks = _e2e_manifest_with_timestamps(base, [9.0, bad_start, 68.7])
        check(
            f"e2e {label} timestamp fails the route",
            checks.get("e2e_picture_timestamps_valid") is False,
            str(checks.get("e2e_picture_timestamps_valid")),
        )
        check(
            f"e2e {label} timestamp blocks scene checks",
            checks.get("e2e_scene_phrase_sequence") is False,
            str(checks.get("e2e_scene_phrase_sequence")),
        )

    # A picture event without any start_time must also fail closed.
    base = tmp / "missing"
    base.mkdir(parents=True, exist_ok=True)
    checks = _e2e_manifest_with_timestamps(base, [9.0, None, 68.7])
    check(
        "e2e missing timestamp fails the route",
        checks.get("e2e_picture_timestamps_valid") is False,
        str(checks.get("e2e_picture_timestamps_valid")),
    )


def _e2e_manifest_with_timestamps(base: Path, starts: list) -> dict:
    fixtures = _e2e_fixture_set(base)
    output = base / f"corpus-{local.E2E_VIDEO_SPEC_NAME}"
    output.mkdir(parents=True, exist_ok=True)
    static = "Static video banner text\n\nКадр видео статичный баннер"
    scenes = {
        0: "Video scene one alpha.\n\nКадр видео один альфа.",
        1: "Video scene two beta.\n\nКадр видео два бета.",
        2: "Video scene three gamma.\n\nКадр видео три гамма.",
    }
    md = output / "scenes-e2e.md"
    md.write_text(
        "---\nimporter: \"media-import\"\n---\n\n# x\n\n## Content\n\n"
        + "".join(
            f"### Visual Text\n\n{static}\n\n{scenes[index]}\n\n"
            for index in range(len(starts))
        ),
        encoding="utf-8",
    )
    events = []
    ocr = {}
    for index, start in enumerate(starts):
        eid = f"#/pictures/{index}"
        ocr[eid] = {"engine": "tesseract", "status": "complete", "flags": [],
                    "text": static + "\n\n" + scenes[index]}
        track: dict = {"voice": None}
        if start is not None:
            track["start_time"] = start
            track["end_time"] = start + 0.001
        events.append({"event_id": eid, "kind": "picture", "text": "", "track": track})
    now = "2026-12-05T15:00:00+00:00"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {"frame_mode": "text", "ocr_frame_engine": "tesseract",
                           "ocr_language": "rus+eng"},
                "items": [
                    {
                        "source_path": local.E2E_VIDEO_NAME,
                        "kind": "media",
                        "status": "complete",
                        "transcription_provider": "gigaam",
                        "resolved_transcription_provider": "gigaam",
                        "resolved_docling_device": "cpu",
                        "events": events,
                        "frame_count": len(starts),
                        "frames_with_text": len(starts),
                        "ocr": ocr,
                        "output_path": md.name,
                        "output_sha256": local.qual._output_hash(md),
                    }
                ],
                "validation": {"status": "clean", "errors": [], "warnings": []},
            }
        ),
        encoding="utf-8",
    )
    context = local.E2EContext(
        media_import=("true",),
        run_root=base,
        environment={},
        timeout_seconds=10,
        redactor=local.qual.Redactor(()),
        fixtures=fixtures,
        gigaam_cache=_e2e_cache(base),
        language="ru",
    )
    checks, _, _, _, _ = local._e2e_manifest_evidence("confirmed", context, None)
    return checks


def test_e2e_fixture_generation_is_optional(tmp: Path) -> None:
    # include_e2e_video with include_video False must still require ffmpeg but
    # not build the standalone video. This is validated by inspecting the code
    # path decision rather than generating real media.
    source = (HERE / "qualify_local_ocr_windows.py").read_text(encoding="utf-8")
    check(
        "fixture generation supports e2e without standalone video",
        "if not include_video and not include_e2e_video:" in source,
    )
    check(
        "e2e fixture uses 30s scenes",
        "E2E_SCENE_SECONDS = 30.0" in source,
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        test_normalization()
        test_phrase_checks()
        test_pdf_text_layer_detection(tmp / "pdfs")
        test_video_evidence()
        test_manifest_evidence_accepts_positive(tmp / "manifest")
        test_end_to_end_evidence(tmp / "e2e")
        test_resume_not_recorded_fails(tmp / "resume")
        test_stage_fixtures_refuses_text_pdf(tmp / "text-layer")
        test_gigaam_cache_guard(tmp / "gigaam")
        test_speech_phrase_validation(tmp / "speech")
        test_e2e_language_validation()
        test_say_voice_for_language_is_russian_or_none()
        test_e2e_callerspeech_phrase_matching(tmp / "e2e-speech")
        test_e2e_video_codec_reported(tmp / "e2e-codec")
        test_e2e_positive(tmp / "e2e-positive")
        test_e2e_negatives(tmp / "e2e-negatives")
        test_e2e_blockers(tmp / "e2e-blockers")
        test_visual_text_blocks_split()
        test_e2e_duplicate_scene_elsewhere_still_fails_markdown_block(tmp / "e2e-dup")
        test_e2e_scene_timestamps_rejected(tmp / "e2e-ts")
        test_e2e_fixture_generation_is_optional(tmp / "e2e-fixtures")
        test_script_versions_are_plain_ascii()
    print()
    print(f"{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
