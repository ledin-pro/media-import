import zipfile
from pathlib import Path

import pytest

from pro.ledin.media_import.office_security import OfficeSecurityError, inspect_office_package


def test_office_package_rejects_macros(tmp_path: Path) -> None:
    path = tmp_path / "unsafe.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", "<document />")
        archive.writestr("word/vbaProject.bin", b"macro")
    with pytest.raises(OfficeSecurityError, match="active or embedded"):
        inspect_office_package(path)


def test_office_package_rejects_external_relationships(tmp_path: Path) -> None:
    path = tmp_path / "external.pptx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<Relationship TargetMode="External" Target="https://example.com" />',
        )
    with pytest.raises(OfficeSecurityError, match="External Office relationship"):
        inspect_office_package(path)


def test_office_package_reports_external_images_without_rejecting(tmp_path: Path) -> None:
    path = tmp_path / "images.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/image" Target="https://example.com/pic.png" '
            'TargetMode="External"/></Relationships>',
        )
    inspection = inspect_office_package(path)
    assert inspection.external_images == ("https://example.com/pic.png",)


def test_office_package_rejects_external_non_image_relationships(tmp_path: Path) -> None:
    path = tmp_path / "template.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/_rels/settings.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/attachedTemplate" '
            'Target="file:///etc/hosts" TargetMode="External"/></Relationships>',
        )
    with pytest.raises(OfficeSecurityError, match="External Office relationship"):
        inspect_office_package(path)


def test_office_package_rejects_external_hyperlink_relationships(tmp_path: Path) -> None:
    # The original policy rejected every external relationship. Only external
    # images are now the narrow exception; external hyperlinks still fail closed.
    path = tmp_path / "links.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
            'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/hyperlink" Target="https://example.com/notes" '
            'TargetMode="External"/></Relationships>',
        )
    with pytest.raises(OfficeSecurityError, match="External Office relationship"):
        inspect_office_package(path)
