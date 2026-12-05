from pathlib import Path

import pytest
from ebook_helpers import make_fb2
from pro.ledin.docling_ebook import OcrImageResult

from pro.ledin.media_import.config import Config
from pro.ledin.media_import.ebook_documents import convert_ebook_document


def _config(tmp_path: Path, policy: str) -> Config:
    return Config(
        source=str(tmp_path / "book.fb2"),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        ebook_image_policy=policy,
    )


def test_referenced_ebook_returns_managed_asset_payloads(tmp_path: Path) -> None:
    source = tmp_path / "book.fb2"
    make_fb2(source)
    output_root = tmp_path / "vault/corpus"
    output_path = output_root / "book.md"

    body, document, details = convert_ebook_document(
        source, _config(tmp_path, "referenced"), output_path, output_root
    )

    assert document.name == "Test Book"
    assert "book_artifacts/cover.png" in body
    assert details["conversion_route"] == "docling-ebook"
    assert details["assets"][0]["path"] == "book_artifacts/cover.png"
    assert details["_asset_payloads"][0]["data"].startswith(b"\x89PNG")


def test_skip_ebook_has_no_asset_payloads(tmp_path: Path) -> None:
    source = tmp_path / "book.fb2"
    make_fb2(source)
    output_root = tmp_path / "vault/corpus"

    body, document, details = convert_ebook_document(
        source,
        _config(tmp_path, "skip"),
        output_root / "book.md",
        output_root,
    )

    assert "Hello book." in body
    assert not document.pictures
    assert details["assets"] == []


def test_ocr_ebook_uses_resumable_transform(tmp_path: Path, monkeypatch) -> None:
    import pro.ledin.docling_ebook

    from pro.ledin.media_import.platform_support import ebook_ocr_unsupported_on_windows

    # Upstream 0.2.x cannot fsync a checkpoint directory on Windows, so ebook OCR
    # is a supported-route blocker there rather than a failing conversion. Assert
    # the blocker natively and skip the end-to-end OCR test instead of faking it.
    if ebook_ocr_unsupported_on_windows():
        from pro.ledin.media_import.ebook_documents import EbookOcrUnsupportedError

        config = Config(
            source="book.fb2",
            vault_root=tmp_path / "vault",
            output_dir=Path("corpus"),
            cache_dir=tmp_path / "cache",
            ebook_image_policy="ocr",
            ebook_ocr_prompt="Read the image",
            ebook_ocr_callback="test:callback",
        )
        source = tmp_path / "book.fb2"
        make_fb2(source)
        output_root = tmp_path / "vault/corpus"
        with pytest.raises(EbookOcrUnsupportedError, match="not supported on Windows"):
            convert_ebook_document(
                source, config, output_root / "book.md", output_root
            )
        assert not (tmp_path / "cache/docling-ebook-ocr").exists()
        pytest.skip("ebook OCR is blocked on Windows until upstream fsync is fixed")

    source = tmp_path / "book.fb2"
    make_fb2(source)
    output_root = tmp_path / "vault/corpus"

    class Callback:
        configuration_fingerprint = "test-callback"

        def recognize(self, request):
            return OcrImageResult(text=f"Recognized {request.filename}")

    monkeypatch.setattr(
        pro.ledin.docling_ebook,
        "load_ocr_callback",
        lambda *args, **kwargs: Callback(),
    )
    config = Config(
        source=str(source),
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
        ebook_image_policy="ocr",
        ebook_ocr_prompt="Read the image",
        ebook_ocr_callback="test:callback",
    )

    body, document, details = convert_ebook_document(
        source, config, output_root / "book.md", output_root
    )

    assert "Recognized cover.png" in body
    assert not document.pictures
    assert details["ocr_status"] == "completed"
    assert Path(details["ocr_checkpoint"]).is_file()


def test_checkpoint_path_keeps_readable_layout_off_windows(
    tmp_path: Path, monkeypatch
) -> None:
    from pro.ledin.media_import import ebook_documents

    # Force the non-Windows branch so this assertion also runs on Windows hosts.
    monkeypatch.setattr(ebook_documents, "is_windows", lambda: False)
    config = Config(
        source="book.fb2",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    source_hash, profile_hash = "a" * 64, "b" * 64
    path = ebook_documents._ocr_checkpoint_path(config, source_hash, profile_hash)
    assert path == tmp_path / "cache/docling-ebook-ocr" / source_hash / f"{profile_hash}.json"


def test_checkpoint_headroom_matches_upstream_side_file_names() -> None:
    """Anchor the reserve to the sibling names the library actually creates.

    Upstream `docling-ebook` writes `name + ".lock"` and a
    `"." + name + "." + <8-char mkstemp random> + ".tmp"` sibling, so the real
    worst-case growth is 14 characters, not a conservative guess.
    """
    from pro.ledin.media_import import ebook_documents

    name = "0123456789abcdef.json"
    lock = f"{name}.lock"
    temporary = f".{name}.{'x' * 8}.tmp"
    measured = max(len(lock), len(temporary)) - len(name)
    assert measured == 14
    assert measured == ebook_documents.WINDOWS_CHECKPOINT_HEADROOM


def test_deep_windows_cache_still_yields_a_fitting_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression: a deep Windows temp root plus two 64-char hashes overflowed.

    A 155-character cache root (pytest temp + garbage + test name) left the
    readable layout at ~308 characters. The compact tiers must still fit without
    relying on extended-length path support.
    """
    from pro.ledin.media_import import ebook_documents

    monkeypatch.setattr(ebook_documents, "is_windows", lambda: True)
    cache = tmp_path / "cache"
    config = Config(
        source="book.fb2",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=cache,
    )
    source_hash, profile_hash = "a" * 64, "b" * 64
    # Model the Windows budget as a pure length check so the test is
    # host-independent (POSIX `.absolute()` is irrelevant here).
    budget = ebook_documents.WINDOWS_MAX_PATH - ebook_documents.WINDOWS_CHECKPOINT_HEADROOM
    root_length = 155

    def fits(candidate: Path) -> bool:
        name_length = len(str(candidate)) - len(str(cache))
        return root_length + name_length <= budget

    monkeypatch.setattr(ebook_documents, "_checkpoint_fits", fits)

    path = ebook_documents._ocr_checkpoint_path(config, source_hash, profile_hash)

    assert fits(path)
    # The readable layout is ~200 chars of leaf, so it cannot fit under 155 + 200.
    readable = cache / "docling-ebook-ocr" / source_hash / f"{profile_hash}.json"
    assert not fits(readable)
    # A unique, non-plaintext identity is preserved.
    other = ebook_documents._ocr_checkpoint_path(config, source_hash, "c" * 64)
    assert other != path


def test_chosen_checkpoint_always_fits_or_fails_clearly(
    tmp_path: Path, monkeypatch
) -> None:
    """Platform-agnostic invariant: never return an over-budget path."""
    from pro.ledin.media_import import ebook_documents

    monkeypatch.setattr(ebook_documents, "is_windows", lambda: True)
    cache = tmp_path / ("e" * 40) / "cache"
    config = Config(
        source="book.fb2",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=cache,
    )
    try:
        path = ebook_documents._ocr_checkpoint_path(config, "a" * 64, "b" * 64)
    except ValueError as exc:
        assert "Windows path-length limit" in str(exc)
    else:
        assert ebook_documents._checkpoint_fits(path)


def test_checkpoint_path_reports_an_actionable_error_when_nothing_fits(
    tmp_path: Path, monkeypatch
) -> None:
    from pro.ledin.media_import import ebook_documents

    monkeypatch.setattr(ebook_documents, "is_windows", lambda: True)
    monkeypatch.setattr(ebook_documents, "_checkpoint_fits", lambda candidate: False)
    config = Config(
        source="book.fb2",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )

    with pytest.raises(ValueError, match="exceeds the Windows path-length limit"):
        ebook_documents._ocr_checkpoint_path(config, "a" * 64, "b" * 64)


def test_checkpoint_path_contains_no_plaintext_source_identity(
    tmp_path: Path, monkeypatch
) -> None:
    """The compact fallback must not leak a path or content into the cache name."""
    from pro.ledin.media_import import ebook_documents

    monkeypatch.setattr(ebook_documents, "is_windows", lambda: True)
    monkeypatch.setattr(
        ebook_documents,
        "_checkpoint_fits",
        lambda candidate: candidate.parent.name == "ebook-ocr",
    )
    config = Config(
        source="book.fb2",
        vault_root=tmp_path / "vault",
        output_dir=Path("corpus"),
        cache_dir=tmp_path / "cache",
    )
    path = ebook_documents._ocr_checkpoint_path(config, "a" * 64, "b" * 64)
    assert path.stem == ebook_documents.hashlib.sha256(
        f"{'a' * 64}:{'b' * 64}".encode()
    ).hexdigest()[: len(path.stem)]
