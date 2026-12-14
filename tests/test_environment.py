from pathlib import Path

from pro.ledin.media_import.config import Config
from pro.ledin.media_import.environment import run_preflight
from pro.ledin.media_import.inventory import SourceItem


def test_gigaam_preflight_reports_missing_package_without_importing(
    tmp_path: Path, monkeypatch
) -> None:
    looked_up = []

    def fake_find_spec(name):
        looked_up.append(name)
        return None if name == "docling_gigaam" else object()

    monkeypatch.setattr("importlib.util.find_spec", fake_find_spec)
    config = Config(
        source="source.wav",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        transcription_provider="gigaam",
        transcription_model="v3_e2e_rnnt",
        docling_device="cpu",
    )
    item = SourceItem(
        source_path="source.wav",
        absolute_path=tmp_path / "source.wav",
        source_uri=None,
        kind="media",
        extension=".wav",
        mime_type="audio/wav",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )

    diagnostics = run_preflight(config, [item], for_import=False)

    assert "docling_gigaam" in looked_up
    assert any(item.code == "MISSING_DOCLING_GIGAAM" for item in diagnostics)


def test_mobi_preflight_requires_configured_backend(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: None)
    config = Config(
        source="book.mobi",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    item = SourceItem(
        source_path="book.mobi",
        absolute_path=tmp_path / "book.mobi",
        source_uri=None,
        kind="document",
        extension=".mobi",
        mime_type="application/x-mobipocket-ebook",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )

    diagnostics = run_preflight(config, [item], for_import=False)

    assert any(item.code == "MISSING_EBOOK_MOBI_BACKEND" for item in diagnostics)


def test_legacy_office_preflight_reports_missing_soffice_per_item(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: None)
    config = Config(
        source="legacy.doc",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    item = SourceItem(
        source_path="legacy.doc",
        absolute_path=tmp_path / "legacy.doc",
        source_uri=None,
        kind="document",
        extension=".doc",
        mime_type="application/msword",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )

    diagnostics = run_preflight(config, [item], for_import=False)

    missing = next(item for item in diagnostics if item.code == "MISSING_SOFFICE")
    assert missing.level == "error"
    assert missing.source_path == "legacy.doc"
    assert missing.missing_component == "soffice"


def _media_item(tmp_path: Path) -> SourceItem:
    return SourceItem(
        source_path="source.wav",
        absolute_path=tmp_path / "source.wav",
        source_uri=None,
        kind="media",
        extension=".wav",
        mime_type="audio/wav",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )


def test_windows_missing_msvc_runtime_is_a_warning_not_an_error(
    tmp_path: Path, monkeypatch
) -> None:
    import pro.ledin.media_import.environment as environment

    monkeypatch.setattr(environment, "is_windows", lambda: True)
    monkeypatch.setattr(environment, "_missing_windows_runtime", lambda: ["vcruntime140.dll"])
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    config = Config(
        source="source.wav",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        docling_device="cpu",
    )

    diagnostics = run_preflight(config, [_media_item(tmp_path)], for_import=True)

    runtime = next(item for item in diagnostics if item.code == "MISSING_MSVC_RUNTIME")
    assert runtime.level == "warning"
    assert "Visual C++" in runtime.message


def test_msvc_runtime_probe_is_empty_off_windows(monkeypatch) -> None:
    import pro.ledin.media_import.environment as environment

    monkeypatch.setattr(environment, "is_windows", lambda: False)
    assert environment._missing_windows_runtime() == []


def test_msvc_runtime_probe_finds_dlls_in_system32(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.environment as environment

    system32 = tmp_path / "Windows/System32"
    system32.mkdir(parents=True)
    for name in environment.MSVC_RUNTIME_DLLS:
        (system32 / name).write_bytes(b"dll")
    monkeypatch.setattr(environment, "is_windows", lambda: True)
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "Windows"))
    monkeypatch.setenv("PATH", "")

    assert environment._missing_windows_runtime() == []


def test_msvc_runtime_probe_reports_partial_install(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.environment as environment

    system32 = tmp_path / "Windows/System32"
    system32.mkdir(parents=True)
    (system32 / "vcruntime140.dll").write_bytes(b"dll")
    monkeypatch.setattr(environment, "is_windows", lambda: True)
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "Windows"))
    monkeypatch.setenv("PATH", "")

    assert environment._missing_windows_runtime() == ["vcruntime140_1.dll"]


def _ebook_item(tmp_path: Path, name: str = "book.epub") -> SourceItem:
    return SourceItem(
        source_path=name,
        absolute_path=tmp_path / name,
        source_uri=None,
        kind="document",
        extension=".epub",
        mime_type="application/epub+zip",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )


def _ebook_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "source": "book.epub",
        "vault_root": tmp_path / "vault",
        "output_dir": Path("corpus"),
        "cache_dir": tmp_path / "cache",
    }
    values.update(overrides)
    return Config(**values)


def test_windows_ebook_ocr_is_blocked_with_actionable_preflight(
    tmp_path: Path, monkeypatch
) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: True)
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    config = _ebook_config(tmp_path, ebook_image_policy="ocr")

    diagnostics = run_preflight(config, [_ebook_item(tmp_path)], for_import=False)

    blocked = next(item for item in diagnostics if item.code == "EBOOK_OCR_UNSUPPORTED_ON_WINDOWS")
    assert blocked.level == "error"
    assert blocked.source_path == "book.epub"
    assert "referenced or skip" in blocked.message
    assert "--ebook-image-policy" in blocked.message


def test_windows_ebook_referenced_policy_is_not_blocked(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: True)
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    for policy in ("referenced", "skip"):
        config = _ebook_config(tmp_path, ebook_image_policy=policy)
        diagnostics = run_preflight(config, [_ebook_item(tmp_path)], for_import=False)
        assert not any(
            item.code == "EBOOK_OCR_UNSUPPORTED_ON_WINDOWS" for item in diagnostics
        ), policy


def test_ebook_ocr_is_supported_off_windows(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: False)
    assert support.ebook_ocr_unsupported_on_windows() is False


def test_gate_blocks_verified_broken_release(monkeypatch) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: True)
    monkeypatch.setattr(
        support, "installed_distribution_version", lambda distribution: "0.2.0"
    )
    result = support.ebook_ocr_windows_support()
    assert result.blocked is True
    assert result.verified_broken is True
    assert "verified to fail" in (result.reason or "")


def test_gate_does_not_claim_unverified_releases_are_broken(monkeypatch) -> None:
    """Only 0.2.0 is verified; other 0.2.x is "not qualified", not "known broken"."""
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: True)
    for version in ("0.2.1", "0.2.7"):
        monkeypatch.setattr(
            support, "installed_distribution_version", lambda d, v=version: v
        )
        result = support.ebook_ocr_windows_support()
        assert result.blocked is True
        assert result.verified_broken is False
        assert "not qualified" in (result.reason or "")
        assert "verified to fail" not in (result.reason or "")


def test_gate_allows_an_unrelated_future_series(monkeypatch) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: True)
    monkeypatch.setattr(
        support, "installed_distribution_version", lambda distribution: "0.3.0"
    )
    assert support.ebook_ocr_windows_support().blocked is False


def test_gate_is_inert_off_windows_and_when_not_installed(monkeypatch) -> None:
    import pro.ledin.media_import.platform_support as support

    monkeypatch.setattr(support, "is_windows", lambda: False)
    assert support.ebook_ocr_windows_support().blocked is False
    # Not installed is reported by MISSING_DOCLING_EBOOK, not this gate.
    monkeypatch.setattr(support, "is_windows", lambda: True)
    monkeypatch.setattr(
        support, "installed_distribution_version", lambda distribution: None
    )
    assert support.ebook_ocr_windows_support().blocked is False


def test_release_series_ignores_local_and_patch_segments() -> None:
    import pro.ledin.media_import.platform_support as support

    assert support.release_series("0.2.0") == "0.2"
    assert support.release_series("0.2.0+local") == "0.2"
    assert support.release_series("0.3") == "0.3"


def _document_item(tmp_path: Path, name: str = "scan.pdf") -> SourceItem:
    return SourceItem(
        source_path=name,
        absolute_path=tmp_path / name,
        source_uri=None,
        kind="document",
        extension=Path(name).suffix,
        mime_type="application/pdf",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )


def _video_item(tmp_path: Path) -> SourceItem:
    return SourceItem(
        source_path="clip.mp4",
        absolute_path=tmp_path / "clip.mp4",
        source_uri=None,
        kind="media",
        extension=".mp4",
        mime_type="video/mp4",
        size=1,
        mtime_ns=1,
        sha256="hash",
    )


def test_frame_ocr_without_frame_engine_is_reported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    config = Config(
        source="clip.mp4",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        frame_mode="text",
    )
    diagnostics = run_preflight(config, [_video_item(tmp_path)], for_import=False)
    codes = {item.code for item in diagnostics}
    assert "MISSING_FRAME_OCR_ENGINE" in codes
    assert "MISSING_OCR_ENGINE" not in codes


def test_document_pdf_requires_pagewise_ocr_contract(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.environment as environment

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ocr")
    monkeypatch.setattr(
        environment, "ocr_pagewise_support", lambda config=None: {
            "supported": False,
            "error": "installed pro-ledin-ocr does not expose per-page routing",
        }
    )
    config = Config(
        source="scan.pdf",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    diagnostics = run_preflight(config, [_document_item(tmp_path)], for_import=False)
    blocked = next(item for item in diagnostics if item.code == "OCR_PAGEWISE_UNSUPPORTED")
    assert blocked.source_path == "scan.pdf"
    assert "page_routes" in blocked.message


def test_document_image_needs_cli_but_not_pagewise(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.media_import.environment as environment

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ocr")
    monkeypatch.setattr(
        environment, "ocr_pagewise_support", lambda config=None: {"supported": False}
    )
    config = Config(
        source="photo.png",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    diagnostics = run_preflight(
        config, [_document_item(tmp_path, "photo.png")], for_import=False
    )
    assert "OCR_PAGEWISE_UNSUPPORTED" not in {item.code for item in diagnostics}


def test_missing_ocr_cli_blocks_document_import(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    monkeypatch.setattr("shutil.which", lambda name: None)
    config = Config(
        source="scan.pdf",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    diagnostics = run_preflight(config, [_document_item(tmp_path)], for_import=True)
    assert "MISSING_OCR_CLI" in {item.code for item in diagnostics}
