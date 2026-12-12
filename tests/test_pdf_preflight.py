from pathlib import Path
from types import SimpleNamespace

import pytest

from pro.ledin.media_import.pdf_preflight import (
    PdfPreflightError,
    decrypted_pdf,
    inspect_pdf_encryption,
)


def test_pdf_preflight_reports_missing_qpdf_without_mutation(tmp_path: Path) -> None:
    source = tmp_path / "locked.pdf"
    source.write_bytes(b"not-a-pdf")

    result = inspect_pdf_encryption(source)

    assert result["tool"] == "qpdf"
    assert result["status"] in {"unavailable", "unreadable", "error"}
    assert source.read_bytes() == b"not-a-pdf"


def test_decrypted_pdf_bypasses_non_pdf_when_qpdf_is_installed(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "image.png"
    source.write_bytes(b"image")
    called = False

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/qpdf")

    def fake_run(arguments, **kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    monkeypatch.setattr("subprocess.run", fake_run)
    with decrypted_pdf(source) as prepared:
        assert prepared == source

    assert called is False


def test_decrypted_pdf_uses_temporary_copy(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "restricted.pdf"
    source.write_bytes(b"encrypted")
    captured: dict[str, object] = {}

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/qpdf")

    def fake_run(arguments, **kwargs):
        captured["arguments"] = arguments
        output = Path(arguments[-1])
        output.write_bytes(b"decrypted")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)
    with decrypted_pdf(source) as decrypted:
        assert decrypted.read_bytes() == b"decrypted"

    assert "--decrypt" in captured["arguments"]
    assert source.read_bytes() == b"encrypted"


@pytest.mark.parametrize(
    ("returncode", "status"),
    [(2, "not-encrypted"), (3, "restrictions-only"), (0, "password-required")],
)
def test_pdf_preflight_maps_qpdf_status(
    tmp_path: Path, monkeypatch, returncode: int, status: str
) -> None:
    source = tmp_path / "document.pdf"
    source.write_bytes(b"%PDF-1.7\n")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/qpdf")
    monkeypatch.setattr(
        "subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=returncode, stdout="", stderr=""),
    )

    assert inspect_pdf_encryption(source)["status"] == status


@pytest.mark.parametrize("check_code", [0, 3])
def test_normalization_warning_requires_verified_copy(
    tmp_path: Path, monkeypatch, check_code: int
) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"original")
    warnings: list[str] = []
    checked: list[Path] = []
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/qpdf")

    def fake_run(arguments, **kwargs):
        output = Path(arguments[-1])
        if "--check" in arguments:
            checked.append(output)
            return SimpleNamespace(returncode=check_code, stdout="", stderr="")
        output.write_bytes(b"normalized")
        return SimpleNamespace(returncode=3, stdout="", stderr="qpdf warning")

    monkeypatch.setattr("subprocess.run", fake_run)
    if check_code == 0:
        with decrypted_pdf(source, warn=warnings.append) as prepared:
            assert prepared.read_bytes() == b"normalized"
            assert checked == [prepared]
        assert len(warnings) == 1
    else:
        with (
            pytest.raises(PdfPreflightError, match="failed verification"),
            decrypted_pdf(source, warn=warnings.append),
        ):
            pytest.fail("unverified copy must not be used")
        assert not warnings
    assert source.read_bytes() == b"original"
