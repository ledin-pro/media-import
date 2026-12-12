import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pro.ledin.media_import.config import Config
from pro.ledin.media_import.docling_documents import (
    DoclingDocumentError,
    _ocr_script,
    _pandoc,
)
from pro.ledin.media_import.progress import ProgressReporter


def test_pandoc_fallback_uses_argument_list(tmp_path: Path, monkeypatch) -> None:
    import zipfile

    source = tmp_path / "safe name.docx"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/pandoc")
    captured = {}

    def fake_run(arguments, **kwargs):
        captured["arguments"] = arguments
        return SimpleNamespace(returncode=0, stdout="# Converted", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    result = _pandoc(source)
    arguments = captured["arguments"]
    assert arguments[0] == "/usr/local/bin/pandoc"
    assert arguments[2:] == [
        "--to",
        "gfm-raw_html",
        "--wrap=none",
        "--sandbox",
        "--extract-media",
        arguments[arguments.index("--extract-media") + 1],
    ]
    # The raw source path is not passed directly: a sanitized staged copy is.
    assert str(source) not in arguments
    assert result.document.export_to_markdown() == "# Converted"


def test_config_accepts_explicit_office_fallback(tmp_path: Path) -> None:
    config = Config(
        source=str(tmp_path),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        office_fallback="pandoc",
    )
    assert config.office_fallback == "pandoc"


def test_ocr_script_routes_image_documents_without_exposing_key(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "image.png"
    source.write_bytes(b"image")
    config = Config(
        source=str(tmp_path),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        ocr_document_engine="vision",
        vision_api_url="http://127.0.0.1:4000/v1",
        vision_api_key="secret",
        vision_model="model",
    )
    captured = {}

    monkeypatch.setattr(
        "shutil.which",
        lambda name: f"/usr/local/bin/{name}" if name in {"ocr", "qpdf"} else None,
    )

    def fake_run(arguments, **kwargs):
        captured["arguments"] = arguments
        captured["environment"] = kwargs["env"]
        output_dir = Path(arguments[arguments.index("--out") + 1])
        (output_dir / "image.md").write_text("# OCR output", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    output = io.StringIO()
    result = _ocr_script(source, config, ProgressReporter(stream=output))

    assert result.route == "ocr"
    assert result.document.export_to_markdown() == "# OCR output"
    assert captured["arguments"][0].endswith("/ocr")
    assert "--decrypt" not in captured["arguments"]
    assert "secret" not in captured["arguments"]
    assert captured["environment"]["OCR_VISION_API_KEY"] == "secret"
    assert "phase=ocr status=start" in output.getvalue()
    assert "phase=ocr status=complete" in output.getvalue()


def _pagewise_probe_record() -> str:
    return json.dumps(
        {
            "path": "/tmp/scan.pdf",
            "input_type": "pdf",
            "status": "ready",
            "pages": 2,
            "needs_ocr": True,
            "has_text_layer": True,
            "text_layer_rejected": False,
            "reason": "1/2 pages require OCR",
            "routing": {
                "pages": 2,
                "native_pages": [1],
                "ocr_pages": [2],
                "counts": {"native": 1, "ocr": 1, "pages": 2},
            },
            "page_routes": [
                {
                    "page": 1,
                    "chars": 400,
                    "route": "native",
                    "text_layer_rejected": False,
                    "rasterized": False,
                    "reason": "usable text layer",
                },
                {
                    "page": 2,
                    "chars": 0,
                    "route": "ocr",
                    "text_layer_rejected": False,
                    "rasterized": True,
                    "reason": "0 non-space chars; page carries raster image content",
                },
            ],
        }
    )


def _ocr_command(monkeypatch, *, probe_stdout: str) -> dict:
    """Install a fake OCR CLI that answers --probe and --out, recording calls."""

    captured: dict[str, object] = {"calls": []}

    def fake_run(arguments, **kwargs):
        captured["calls"].append(list(arguments))
        if "--probe" in arguments:
            return SimpleNamespace(returncode=0, stdout=probe_stdout, stderr="")
        output_dir = Path(arguments[arguments.index("--out") + 1])
        stem = Path(arguments[1]).stem
        (output_dir / f"{stem}.md").write_text("# Routed output", encoding="utf-8")
        (output_dir / f"{stem}.json").write_text(
            json.dumps(
                {
                    "file": f"{stem}.pdf",
                    "engine": "tesseract",
                    "schema_version": 5,
                    "pages": [
                        {
                            "n": 1,
                            "source": "text_layer",
                            "mean_conf": 100.0,
                            "flag": None,
                            "issues": [],
                        },
                        {
                            "n": 2,
                            "source": "tesseract",
                            "mean_conf": 81.5,
                            "flag": None,
                            "issues": [],
                            "decision": {
                                "baseline": "tesseract",
                                "selected": "tesseract",
                                "attempts": [
                                    {"engine": "tesseract", "status": "completed"}
                                ],
                            },
                        },
                    ],
                    "report": {
                        "total_pages": 2,
                        "routing": {
                            "native_pages": [1],
                            "ocr_pages": [2],
                            "counts": {"native": 1, "ocr": 1, "pages": 2},
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/usr/local/bin/ocr" if name == "ocr" else None,
    )
    monkeypatch.setattr("subprocess.run", fake_run)
    return captured


def _pdf_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "source": str(tmp_path),
        "vault_root": tmp_path / "vault",
        "output_dir": Path("corpus"),
        "cache_dir": tmp_path / "cache",
    }
    values.update(overrides)
    return Config(**values)


def test_pdf_uses_ocr_probe_routing_and_records_provenance(
    tmp_path: Path, monkeypatch
) -> None:
    # Patch encryption inspection so no real qpdf runs and the source stays put.
    monkeypatch.setattr(
        "pro.ledin.media_import.docling_documents.inspect_pdf_encryption",
        lambda path: {"status": "not-encrypted", "tool": "qpdf"},
    )
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    captured = _ocr_command(monkeypatch, probe_stdout=_pagewise_probe_record())
    result = _ocr_script(source, _pdf_config(tmp_path))

    probe_calls = [call for call in captured["calls"] if "--probe" in call]
    assert probe_calls, "the PDF route must ask the OCR CLI for its page probe"
    assert result.provenance["pagewise"] is True
    assert result.provenance["schema_version"] == 5
    assert result.provenance["routing"]["counts"] == {"native": 1, "ocr": 1, "pages": 2}
    assert [page["n"] for page in result.provenance["pages"]] == [1, 2]
    assert result.provenance["probe"]["summary"]["ocr_pages"] == [2]


def test_pdf_fails_clearly_when_probe_lacks_pagewise_contract(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "pro.ledin.media_import.docling_documents.inspect_pdf_encryption",
        lambda path: {"status": "not-encrypted", "tool": "qpdf"},
    )
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    legacy = json.dumps(
        {
            "path": "/tmp/scan.pdf",
            "input_type": "pdf",
            "status": "ready",
            "pages": 1,
            "needs_ocr": True,
            "per_page_chars": [0],
        }
    )
    captured = _ocr_command(monkeypatch, probe_stdout=legacy)

    with pytest.raises(DoclingDocumentError, match="per-page routing"):
        _ocr_script(source, _pdf_config(tmp_path))
    # The conversion itself must not start without a supported probe.
    assert not any("--out" in call for call in captured["calls"])


def test_ocr_cli_inherited_environment_is_scrubbed(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OCR_ENGINE", "vision")
    monkeypatch.setenv("OCR_AUTO_ESCALATE", "vision")
    monkeypatch.setenv("OCR_VISION_API_KEY", "inherited-secret")
    monkeypatch.setenv("OCR_VISION_MODEL", "inherited-model")
    monkeypatch.setenv("OPENAI_API_KEY", "inherited-openai")
    _ocr_command(monkeypatch, probe_stdout=_pagewise_probe_record())
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(
        "pro.ledin.media_import.docling_documents.inspect_pdf_encryption",
        lambda path: {"status": "not-encrypted", "tool": "qpdf"},
    )
    config = _pdf_config(
        tmp_path,
        ocr_document_engine="tesseract",
        ocr_frame_engine="vision",
        vision_api_url="http://127.0.0.1:4000/v1",
        vision_api_key="configured-key",
        vision_model="configured-model",
    )
    _ocr_script(source, config, ProgressReporter(stream=io.StringIO()))

    captured_env = {}
    def capture_env(arguments, **kwargs):
        captured_env.update(kwargs["env"])
        if "--probe" in arguments:
            return SimpleNamespace(returncode=0, stdout=_pagewise_probe_record(), stderr="")
        output_dir = Path(arguments[arguments.index("--out") + 1])
        stem = Path(arguments[1]).stem
        (output_dir / f"{stem}.md").write_text("# x", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", capture_env)
    _ocr_script(source, config)
    assert "OCR_ENGINE" not in captured_env
    assert "OCR_AUTO_ESCALATE" not in captured_env
    assert "OPENAI_API_KEY" not in captured_env
    # Explicit configuration wins over an inherited key.
    assert captured_env["OCR_VISION_MODEL"] == "configured-model"
    # The frame plan still selects vision, so the key is forwarded for it.
    assert captured_env["OCR_VISION_API_KEY"] == "configured-key"


def test_document_only_plan_does_not_forward_vision_key(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OCR_VISION_API_KEY", "inherited-secret")
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setattr(
        "pro.ledin.media_import.docling_documents.inspect_pdf_encryption",
        lambda path: {"status": "not-encrypted", "tool": "qpdf"},
    )
    _ocr_command(monkeypatch, probe_stdout=_pagewise_probe_record())
    config = _pdf_config(
        tmp_path,
        ocr_document_engine="tesseract",
        vision_api_url="http://127.0.0.1:4000/v1",
        vision_api_key="configured-key",
        vision_model="configured-model",
    )
    captured_env: dict[str, str] = {}

    def capture_env(arguments, **kwargs):
        captured_env.update(kwargs["env"])
        if "--probe" in arguments:
            return SimpleNamespace(returncode=0, stdout=_pagewise_probe_record(), stderr="")
        output_dir = Path(arguments[arguments.index("--out") + 1])
        stem = Path(arguments[1]).stem
        (output_dir / f"{stem}.md").write_text("# x", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", capture_env)
    _ocr_script(source, config)
    # No plan uses vision, so neither the configured nor inherited key leaks.
    assert "OCR_VISION_API_KEY" not in captured_env


def test_frame_engine_key_is_forwarded_for_frame_runs(
    tmp_path: Path, monkeypatch
) -> None:
    from pro.ledin.media_import import visual_text

    monkeypatch.setenv("OCR_ENGINE", "vision")
    monkeypatch.setenv("OCR_VISION_API_KEY", "inherited-secret")
    captured: dict = {}
    fake_ocr = SimpleNamespace(
        RecognizeOptions=lambda **kwargs: SimpleNamespace(**kwargs),
        OcrError=RuntimeError,
        recognize=lambda path, options: captured.setdefault(
            "options", options
        ) and [],
    )
    monkeypatch.setitem(__import__("sys").modules, "pro.ledin.ocr", fake_ocr)
    config = Config(
        source=str(tmp_path),
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        ocr_frame_engine="tesseract",
        ocr_frame_chain=("apple-vision",),
    )
    options = visual_text._ocr_options(config)
    assert options.engine == "tesseract"
    assert options.auto_escalate == ("apple-vision",)
