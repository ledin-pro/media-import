"""Office/Pandoc fallback: managed embedded assets and no dangling links.

The tests build a minimal DOCX package by hand so they do not depend on
`python-docx`. The pandoc subprocess is stubbed unless a real `pandoc` is
available, in which case the real-binary test runs too.
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from pro.ledin.media_import import cli
from pro.ledin.media_import.config import Config
from pro.ledin.media_import.docling_documents import (
    DoclingDocumentError,
    _image_media_parts,
    _pandoc,
    convert_document,
)
from pro.ledin.media_import.inventory import inventory
from pro.ledin.media_import.manifest import load_manifest
from pro.ledin.media_import.office_security import (
    OfficeSecurityError,
    inspect_office_package,
    stage_sanitized_office,
)
from pro.ledin.media_import.sources import resolve_source
from pro.ledin.media_import.validate import validate_corpus

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
    'relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Default Extension="png" ContentType="image/png"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.wordprocessingml.document.main+xml"/></Types>'
)
PACKAGE_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
)
DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
    ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    ' xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
    "<w:body><w:p><w:r><w:t>Body heading</w:t></w:r></w:p>"
    '<w:p><w:r><w:drawing><wp:inline><wp:extent cx="914400" cy="914400"/>'
    '<wp:docPr id="1" name="Picture 1"/><a:graphic>'
    '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
    '<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="image1.png"/><pic:cNvPicPr/>'
    '</pic:nvPicPr><pic:blipFill><a:blip r:embed="rId9"/>'
    "<a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr>"
    '<a:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="914400"/></a:xfrm>'
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
    "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    "<w:p><w:r><w:t>Body tail</w:t></w:r></w:p></w:body></w:document>"
)


def _png(width: int = 4, height: int = 4, rgb: tuple[int, int, int] = (0, 128, 0)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _image_rels(target: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        f'relationships/image" Target="{target}"/></Relationships>'
    )


def _docx(path: Path, *, target: str = "media/image1.png", image: bytes | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.writestr("_rels/.rels", PACKAGE_RELS)
        archive.writestr("word/document.xml", DOCUMENT)
        archive.writestr("word/_rels/document.xml.rels", _image_rels(target))
        archive.writestr("word/media/image1.png", image if image is not None else _png())
    return path


def _config(tmp_path: Path, source: Path, **overrides) -> Config:
    values = {
        "source": str(source),
        "vault_root": tmp_path / "vault",
        "output_dir": Path("corpus"),
        "cache_dir": tmp_path / "cache",
    }
    values.update(overrides)
    return Config(**values)


def _fake_pandoc(monkeypatch, *, extract: bool, markdown: str) -> dict:
    """Stub pandoc so `--extract-media` writes a known image under its root.

    When ``markdown`` contains ``{media}`` it is replaced by the real staged
    media root, mirroring what pandoc prints for extracted files.
    """
    captured: dict = {}
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/local/bin/pandoc" if name == "pandoc" else None
    )

    def fake_run(arguments, **kwargs):
        # Only intercept pandoc; let every other subprocess (for example
        # platform.uname's `uname -p`) run normally.
        is_pandoc = (
            isinstance(arguments, list | tuple)
            and bool(arguments)
            and str(arguments[0]).endswith("pandoc")
        )
        if not is_pandoc:
            return _real_run(arguments, **kwargs)
        captured["arguments"] = list(arguments)
        media_root = Path(arguments[arguments.index("--extract-media") + 1])
        captured["media_root"] = media_root
        captured["staged_source_bytes"] = Path(arguments[1]).read_bytes()
        if extract:
            (media_root / "media").mkdir(parents=True, exist_ok=True)
            (media_root / "media" / "image1.png").write_bytes(_png())
            body = markdown.replace("{media}", str(media_root / "media" / "image1.png"))
        else:
            body = markdown
        return SimpleNamespace(returncode=0, stdout=body, stderr="")

    _real_run = subprocess.run
    monkeypatch.setattr("subprocess.run", fake_run)
    return captured


# --- package inspection ------------------------------------------------------


def test_image_media_parts_lists_only_embedded_images(tmp_path: Path) -> None:
    source = _docx(tmp_path / "report.docx")
    parts = _image_media_parts(source)
    assert len(parts) == 1
    digest, name = next(iter(parts.items()))
    assert name == "word/media/image1.png"
    assert digest == hashlib.sha256(_png()).hexdigest()


def test_inspect_reports_external_image_but_rejects_other_external(tmp_path: Path) -> None:
    # An external image relationship is recognized, not rejected.
    image_only = _docx(tmp_path / "image_only.docx", target="https://example.com/pic.png")
    inspection = inspect_office_package(image_only)
    assert inspection.external_images == ("https://example.com/pic.png",)

    # Any non-image external relationship (for example a remote template that a
    # converter could open) is still a hard rejection.
    unsafe = _docx(tmp_path / "unsafe.docx")
    with zipfile.ZipFile(unsafe, "a") as archive:
        archive.writestr(
            "word/_rels/settings.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/attachedTemplate" '
            'Target="https://example.com/template.dotm" TargetMode="External"/></Relationships>',
        )
    with pytest.raises(OfficeSecurityError, match="External Office relationship"):
        inspect_office_package(unsafe)


def test_stage_sanitized_office_keeps_embedded_and_drops_only_external_images(
    tmp_path: Path,
) -> None:
    # One embedded image relationship plus one external image relationship.
    source = _mixed_external_docx(tmp_path / "mixed.docx")
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr("word/media/image2.png", _png(rgb=(1, 2, 3)))
    staged = tmp_path / "staged.docx"
    dropped = stage_sanitized_office(source, staged)

    assert dropped == ["https://203.0.113.9/pic.png"]
    with zipfile.ZipFile(staged) as archive:
        rels = archive.read("word/_rels/document.xml.rels").decode()
        names = archive.namelist()
    assert "203.0.113.9" not in rels
    assert "media/image1.png" in rels
    # Embedded image parts survive; the external target was never a part.
    assert "word/media/image1.png" in names
    assert "word/media/image2.png" in names


# --- managed embedded assets ------------------------------------------------


def test_pandoc_stages_embedded_image_as_managed_asset(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    _fake_pandoc(
        monkeypatch,
        extract=True,
        markdown="# Body heading\n\n![]({media})\n\nBody tail",
    )
    result = _pandoc(source, output_path, tmp_path / "corpus")

    assert result.status == "success"
    assert "![original]" not in result.document.export_to_markdown()
    assert "report_artifacts/pandoc/001-image1.png" in result.document.export_to_markdown()
    assert "staged/media" not in result.document.export_to_markdown()
    payload = result.details["_asset_payloads"][0]
    assert payload["path"] == "report_artifacts/pandoc/001-image1.png"
    assert payload["sha256"] == hashlib.sha256(_png()).hexdigest()
    assert payload["media_type"] == "image/png"
    assert result.details["assets"][0]["path"] == "report_artifacts/pandoc/001-image1.png"
    assert result.details["fallback_missing_assets"] == []
    assert result.details["office_image_mode"] == "pandoc-extracted"


def test_pandoc_asset_names_are_portable(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    captured: dict = {}
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/pandoc")

    def fake_run(arguments, **kwargs):
        media_root = Path(arguments[arguments.index("--extract-media") + 1])
        (media_root / "media").mkdir(parents=True)
        (media_root / "media" / "my photo (1).png").write_bytes(_png())
        captured["markdown"] = f"![](<{media_root / 'media' / 'my photo (1).png'}>)"
        return SimpleNamespace(returncode=0, stdout=captured["markdown"], stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    result = _pandoc(source, output_path, tmp_path / "corpus")
    body = result.document.export_to_markdown()
    # Spaces and parentheses in the source name do not leak into the link.
    assert " " not in body
    assert "(1)" not in body
    assert "report_artifacts/pandoc/001-my-photo-1.png" in body
    assert result.details["_asset_payloads"][0]["path"].endswith("001-my-photo-1.png")


# --- external images are not fetched ----------------------------------------


def test_pandoc_reports_external_image_without_fetching(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx", target="https://example.com/pic.png")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    captured = _fake_pandoc(monkeypatch, extract=False, markdown="# Body\n\nBody tail")

    result = _pandoc(source, output_path, tmp_path / "corpus")

    assert result.status == "partial"
    assert result.details["fallback_external_images"] == ["https://example.com/pic.png"]
    assert any("not fetched" in warning for warning in result.details["fallback_warnings"])
    # Only the sanitized copy is handed to pandoc; the original never is.
    staged = captured["arguments"][1]
    assert staged != str(source)
    assert b"example.com" not in captured["staged_source_bytes"]
    assert b"media/image1.png" in captured["staged_source_bytes"]


def test_pandoc_without_output_marks_assets_not_staged(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    _fake_pandoc(
        monkeypatch,
        extract=True,
        markdown="# Body\n\n![]({media})\n\nBody tail",
    )
    result = _pandoc(source)
    body = result.document.export_to_markdown()
    # Without an output path the image becomes inline text, not a link.
    assert "image not staged: image1.png" in body
    assert "image1.png)" not in body
    assert result.details.get("_asset_payloads", []) == []
    assert any("not staged" in warning for warning in result.details["fallback_warnings"])


def test_pandoc_relative_unstaged_image_is_marked_not_dangling(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    # Pandoc references a relative path that it never extracted.
    _fake_pandoc(monkeypatch, extract=False, markdown="# Body\n\n![](media/missing.png)")

    result = _pandoc(source, output_path, tmp_path / "corpus")

    body = result.document.export_to_markdown()
    # The whole image construct collapses to a plain marker: no dangling link.
    assert body.rstrip().endswith("_[image not available: media/missing.png]_")
    assert "![" not in body
    assert any("did not resolve" in warning for warning in result.details["fallback_warnings"])
    assert result.status == "partial"


def test_pandoc_unreadable_package_is_rejected_not_forwarded(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "broken.docx"
    source.write_bytes(b"not a zip package")
    output_path = tmp_path / "corpus/broken.md"
    output_path.parent.mkdir()
    captured = _fake_pandoc(monkeypatch, extract=False, markdown="# Body")

    # An unreadable package can never be sanitized, so it is never handed to a
    # converter; staging fails closed.
    with pytest.raises(OfficeSecurityError, match="sanitized Office copy"):
        _pandoc(source, output_path, tmp_path / "corpus")
    assert "staged_source_bytes" not in captured


# --- lost embedded asset marks the import incomplete ------------------------


def test_pandoc_lost_embedded_asset_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    # Pandoc extracts nothing even though the package embeds one image.
    _fake_pandoc(monkeypatch, extract=False, markdown="# Body\n\nBody tail")

    result = _pandoc(source, output_path, tmp_path / "corpus")

    assert result.status == "partial"
    assert result.details["fallback_missing_assets"] == ["word/media/image1.png"]
    assert any("incomplete" in warning for warning in result.details["fallback_warnings"])


def test_pandoc_fails_when_output_is_empty(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/pandoc")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="   ", stderr=""),
    )
    with pytest.raises(DoclingDocumentError, match="empty output"):
        _pandoc(source, output_path, tmp_path / "corpus")


# --- active-content protections stay in force -------------------------------


@pytest.mark.parametrize(
    "member",
    [
        ("word/vbaProject.bin", b"macro"),
        ("word/activeX/activeX1.xml", b"<ax/>"),
        ("word/embeddings/oleObject1.bin", b"ole"),
    ],
)
def test_pandoc_route_still_runs_office_security_preflight(
    tmp_path: Path, monkeypatch, member: tuple[str, bytes]
) -> None:
    from pro.ledin.media_import.office_security import OfficeSecurityError

    source = _docx(tmp_path / "unsafe.docx")
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr(*member)
    _fake_pandoc(monkeypatch, extract=True, markdown="# Body")
    config = _config(tmp_path, source, office_fallback="pandoc")
    with pytest.raises(OfficeSecurityError):
        convert_document(
            source,
            config,
            output_path=tmp_path / "corpus/unsafe.md",
            output_root=tmp_path / "corpus",
        )


def test_pandoc_extraction_uses_sandbox(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    captured = _fake_pandoc(monkeypatch, extract=True, markdown="# Body")
    _pandoc(source, tmp_path / "corpus/report.md", tmp_path / "corpus")
    assert "--sandbox" in captured["arguments"]


# --- CLI integration: assets, warnings and validation -----------------------


def test_cli_records_pandoc_assets_and_validates(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    config = _config(tmp_path, source, office_fallback="pandoc")
    _fake_pandoc(
        monkeypatch,
        extract=True,
        markdown="# Body heading\n\n![]({media})\n\nBody tail",
    )

    def fake_convert(source, config, progress=None, **kwargs):
        return _pandoc(
            Path(source),
            kwargs.get("output_path"),
            kwargs.get("output_root"),
        )

    monkeypatch.setattr(cli, "convert_document", fake_convert)
    first = cli._run_import(config, inventory(resolve_source(str(source))))
    assert first["validation"]["status"] == "clean"

    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["conversion_route"] == "pandoc"
    assert record["office_image_mode"] == "pandoc-extracted"
    asset = record["assets"][0]
    on_disk = config.output_root / asset["path"]
    assert on_disk.is_file()
    assert asset["sha256"] == hashlib.sha256(on_disk.read_bytes()).hexdigest()
    markdown = (config.output_root / record["output_path"]).read_text(encoding="utf-8")
    assert asset["path"] in markdown.replace("\\", "/")
    assert "/tmp/staged" not in markdown

    # Resume must reuse the unchanged record and its managed asset.
    monkeypatch.setattr(
        cli,
        "_process_item",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should resume")),
    )
    cli._run_import(config, inventory(resolve_source(str(source))))
    resumed = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert resumed["resumed"] is True
    assert validate_corpus(config.output_root)["status"] == "clean"


def test_cli_pandoc_partial_reports_incomplete_warning(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    config = _config(tmp_path, source, office_fallback="pandoc")
    _fake_pandoc(monkeypatch, extract=False, markdown="# Body\n\nBody tail")

    def fake_convert(source, config, progress=None, **kwargs):
        return _pandoc(Path(source), kwargs.get("output_path"), kwargs.get("output_root"))

    monkeypatch.setattr(cli, "convert_document", fake_convert)
    cli._run_import(config, inventory(resolve_source(str(source))))
    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["status"] == "partial"
    assert any("incomplete" in warning for warning in record["warnings"])


def test_pandoc_lost_asset_is_incomplete_and_import_nonzero(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    config = _config(tmp_path, source, office_fallback="pandoc")
    # Pandoc extracts no image even though the package embeds one: an approved
    # external compromise that loses an embedded asset.
    _fake_pandoc(monkeypatch, extract=False, markdown="# Body\n\nBody tail")

    def fake_convert(source, config, progress=None, **kwargs):
        return _pandoc(Path(source), kwargs.get("output_path"), kwargs.get("output_root"))

    monkeypatch.setattr(cli, "convert_document", fake_convert)

    code = cli.main(
        [
            "import",
            str(source),
            "--output-dir",
            str(config.output_root),
            "--confirmed",
            "--json",
        ]
    )

    # A lost embedded asset makes the import incomplete: nonzero exit.
    assert code == 2

    report = validate_corpus(config.output_root)
    assert report["integrity"]["ok"] is True
    assert report["completeness"]["ok"] is False
    kinds = {entry["kind"] for entry in report["completeness"]["incomplete"]}
    assert "document-partial" in kinds

    # The default validate command still reports without a failure exit...
    assert cli.main(["validate", "--output-dir", str(config.output_root)]) == 0
    # ...while strict promotion makes it a failure.
    assert cli.main(["validate", "--output-dir", str(config.output_root), "--strict"]) == 2


def test_cli_stale_cleanup_removes_pandoc_assets(tmp_path: Path, monkeypatch) -> None:
    source = _docx(tmp_path / "report.docx")
    config = _config(tmp_path, source, office_fallback="pandoc")
    _fake_pandoc(
        monkeypatch,
        extract=True,
        markdown="# Body\n\n![]({media})",
    )

    def fake_convert(source, config, progress=None, **kwargs):
        return _pandoc(Path(source), kwargs.get("output_path"), kwargs.get("output_root"))

    monkeypatch.setattr(cli, "convert_document", fake_convert)
    cli._run_import(config, inventory(resolve_source(str(source))))
    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    asset = config.output_root / record["assets"][0]["path"]
    assert asset.is_file()

    # Managed assets follow the same owned-file contract as Docling exports:
    # an explicit prune removes only unchanged owned assets.
    removed, conflicts = cli._remove_owned_assets(record, config.output_root)
    assert removed == 1
    assert conflicts == []
    assert not asset.exists()


# --- CLI integration through the public path, no network --------------------


def _forbid_network(monkeypatch) -> None:
    """Fail the test if any socket connection is attempted."""

    def guard(self, address, *args, **kwargs):  # noqa: ANN001
        raise AssertionError(f"unexpected network attempt to {address!r}")

    monkeypatch.setattr("socket.socket.connect", guard, raising=False)
    monkeypatch.setattr("socket.create_connection", guard, raising=False)


def _mixed_external_docx(path: Path) -> Path:
    """Embedded image plus an external image relationship in one package."""
    source = _docx(path)
    with zipfile.ZipFile(source) as archive:
        data = {name: archive.read(name) for name in archive.namelist()}
    rels = data["word/_rels/document.xml.rels"].decode()
    rels = rels.replace(
        'Target="media/image1.png"',
        'Target="media/image1.png"/><Relationship Id="rId77" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
        'Target="https://203.0.113.9/pic.png" TargetMode="External"',
    )
    data["word/_rels/document.xml.rels"] = rels.encode()
    document = (
        data["word/document.xml"]
        .decode()
        .replace(
            "</w:body>",
            '<w:p><w:r><w:drawing><wp:inline><wp:extent cx="914400" cy="914400"/>'
            '<wp:docPr id="9" name="ext"/><a:graphic><a:graphicData '
            'uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
            '<pic:nvPicPr><pic:cNvPr id="0" name="ext"/><pic:cNvPicPr/></pic:nvPicPr>'
            '<pic:blipFill><a:blip r:embed="rId77"/><a:stretch><a:fillRect/></a:stretch>'
            '</pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            '<a:ext cx="914400" cy="914400"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/>'
            "</a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline>"
            "</w:drawing></w:r></w:p></w:body>",
        )
    )
    data["word/document.xml"] = document.encode()
    # Rewrite in place so no duplicate member name is created.
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in data.items():
            archive.writestr(name, payload)
    return source


def test_cli_external_image_reaches_safe_converter_without_network(
    tmp_path: Path, monkeypatch
) -> None:
    _forbid_network(monkeypatch)
    source = _mixed_external_docx(tmp_path / "mixed.docx")
    config = _config(tmp_path, source)
    received = []

    class FakeConverter:
        def convert(self, staged_source):
            staged_source = Path(staged_source)
            assert staged_source != source
            inspection = inspect_office_package(staged_source)
            assert not inspection.external_images
            with zipfile.ZipFile(staged_source) as archive:
                assert archive.read("word/media/image1.png") == _png()
                assert b"203.0.113.9" not in archive.read("word/_rels/document.xml.rels")
            received.append(staged_source)
            from pro.ledin.media_import.docling_documents import FallbackDocument

            return SimpleNamespace(document=FallbackDocument("# Body\n\nTail", "docling"))

    monkeypatch.setattr("docling.document_converter.DocumentConverter", FakeConverter)
    result = cli._run_import(config, inventory(resolve_source(str(source))))

    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["status"] in {"complete", "partial"}
    assert len(received) == 1
    # The external image is reported, never fetched, and never a dangling link.
    assert "https://203.0.113.9/pic.png" in record.get("office_external_images", [])
    assert any("not fetched" in warning for warning in record["warnings"])
    body = (config.output_root / record["output_path"]).read_text(encoding="utf-8")
    assert "203.0.113.9" not in body
    assert result["validation"]["status"] in {"clean", "warning"}


def test_cli_external_image_fallback_path_is_safe_and_reported(tmp_path: Path, monkeypatch) -> None:
    # Force the fallback route even though Docling would also succeed safely, so
    # the Pandoc path is exercised through the public CLI, offline.
    _forbid_network(monkeypatch)
    _fake_pandoc(
        monkeypatch,
        extract=True,
        markdown="# Body\n\n![]({media})\n\nTail",
    )
    source = _mixed_external_docx(tmp_path / "mixed.docx")
    config = _config(tmp_path, source, office_fallback="pandoc")

    def failing_converter(*args, **kwargs):
        raise RuntimeError("forced docling failure")

    import docling.document_converter  # noqa: F401 - ensure the module exists to patch

    monkeypatch.setattr("docling.document_converter.DocumentConverter", failing_converter)
    cli._run_import(config, inventory(resolve_source(str(source))))

    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    assert record["conversion_route"] == "pandoc"
    assert record["status"] == "partial"
    assert "https://203.0.113.9/pic.png" in record.get("fallback_external_images", [])
    assert any("not fetched" in warning for warning in record["warnings"])
    # Embedded image still staged; external target never appears in the body.
    assert record["assets"]
    body = (config.output_root / record["output_path"]).read_text(encoding="utf-8")
    assert "203.0.113.9" not in body


def test_cli_rejects_non_image_external_relationship(tmp_path: Path, monkeypatch) -> None:
    _forbid_network(monkeypatch)
    source = _docx(tmp_path / "template.docx")
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr(
            "word/_rels/settings.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/attachedTemplate" '
            'Target="https://example.com/t.dotm" TargetMode="External"/></Relationships>',
        )
    config = _config(tmp_path, source, office_fallback="pandoc")
    cli._run_import(config, inventory(resolve_source(str(source))))

    record = load_manifest(config.output_root / "manifest.json")["items"][0]
    # A non-image external relationship is a hard, recorded rejection; nothing
    # is converted or fetched.
    assert record["status"] == "failed"
    assert any("External Office relationship" in error for error in record["errors"])
    assert not (config.output_root / "template.md").exists()


def test_sanitizer_keeps_no_external_scheme_in_staged_bytes(tmp_path: Path) -> None:
    source = _mixed_external_docx(tmp_path / "mixed.docx")
    staged = tmp_path / "staged.docx"
    dropped = stage_sanitized_office(source, staged)
    assert dropped == ["https://203.0.113.9/pic.png"]
    with zipfile.ZipFile(staged) as archive:
        for name in archive.namelist():
            payload = archive.read(name)
            # No external image scheme survives, so no later converter step can
            # resolve it. Internal parts (media, styles, rels) are preserved.
            assert b"203.0.113.9" not in payload
            assert b"https://example.com" not in payload
            assert b'TargetMode="External"' not in payload


def test_sanitizer_preserves_internal_relationships_and_media(tmp_path: Path) -> None:
    source = _mixed_external_docx(tmp_path / "mixed.docx")
    staged = tmp_path / "staged.docx"
    stage_sanitized_office(source, staged)
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(staged) as sanitized:
        original_names = set(original.namelist())
        staged_names = set(sanitized.namelist())
        # Every part that is not a relationship file is byte-identical.
        assert staged_names == original_names
        for name in original_names:
            if name.endswith(".rels"):
                continue
            assert original.read(name) == sanitized.read(name)
        # Only the external image relationship was removed from document rels.
        rels = sanitized.read("word/_rels/document.xml.rels").decode()
    assert "media/image1.png" in rels
    assert "TargetMode" not in rels


# --- real pandoc smoke test -------------------------------------------------

_PANDOC = shutil.which("pandoc")


@pytest.mark.skipif(_PANDOC is None, reason="pandoc is not installed")
def test_real_pandoc_extracts_and_rewrites_assets(tmp_path: Path) -> None:
    source = _docx(tmp_path / "report.docx")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    result = _pandoc(source, output_path, tmp_path / "corpus")
    body = result.document.export_to_markdown()
    assert result.status == "success"
    assert "report_artifacts/pandoc/" in body
    assert "Body heading" in body and "Body tail" in body
    payload = result.details["_asset_payloads"][0]
    assert payload["sha256"] == hashlib.sha256(_png()).hexdigest()
    # Writes are staged as payloads, never directly to the corpus.
    assert not (tmp_path / "corpus" / payload["path"]).exists()


@pytest.mark.skipif(_PANDOC is None, reason="pandoc is not installed")
def test_real_pandoc_marks_lost_header_image_incomplete(tmp_path: Path) -> None:
    source = _docx(tmp_path / "report.docx")
    # Add a second embedded image that pandoc never references from the body.
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr("word/media/image2.png", _png(rgb=(10, 20, 30)))
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    result = _pandoc(source, output_path, tmp_path / "corpus")
    assert "word/media/image2.png" in result.details["fallback_missing_assets"]
    assert result.status == "partial"


@pytest.mark.skipif(_PANDOC is None, reason="pandoc is not installed")
def test_real_pandoc_does_not_fetch_external_image(tmp_path: Path) -> None:
    source = _docx(tmp_path / "report.docx", target="https://example.com/pic.png")
    output_path = tmp_path / "corpus/report.md"
    output_path.parent.mkdir()
    result = _pandoc(source, output_path, tmp_path / "corpus")
    assert "https://example.com/pic.png" in result.details["fallback_external_images"]
    assert result.details.get("_asset_payloads", []) == []
    assert result.status == "partial"
