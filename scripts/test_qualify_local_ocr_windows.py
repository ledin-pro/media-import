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
    vault = Path(opt("--vault-root", "."))
    out = vault / opt("--output-dir", "out")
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
            "ocr_engine": os.environ.get("FAKE_OCR_ENGINE", "tesseract"),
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
                    "ocr_engine": "tesseract",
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

    # A Docling fallback route must fail the OCR-route check even though the
    # text looks right.
    item["conversion_route"] = "docling"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "created_at": now,
                "updated_at": now,
                "config": {"ocr_engine": "tesseract", "ocr_language": "rus+eng"},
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
                    "ocr_engine": "tesseract",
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
        test_script_versions_are_plain_ascii()
    print()
    print(f"{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
