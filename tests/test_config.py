from pathlib import Path

import pytest

from pro.ledin.media_import.config import ConfigError, load_config


def test_config_precedence_and_secret_redaction(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text('{"frame_mode":"images","jobs":2}', encoding="utf-8")
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "sources/demo",
            "frame_mode": "text",
            "external_processing_approved": True,
        },
        config_path=config_file,
        environ={
            "MEDIA_IMPORT_JOBS": "1",
            "MEDIA_IMPORT_OCR_ENGINE": "vision",
            "MEDIA_IMPORT_VISION_API_KEY": "secret",
            "MEDIA_IMPORT_VISION_MODEL": "model",
        },
    )
    assert config.frame_mode == "text"
    assert config.jobs == 1
    assert config.output_root == (tmp_path / "vault/sources/demo").resolve()
    assert "vision_api_key" not in config.public_dict()
    assert "secret" not in str(config.public_dict())


def test_config_supports_disabling_frame_processing(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "sources/demo",
            "frame_mode": "none",
        },
        environ={
            "MEDIA_IMPORT_OCR_ENGINE": "vision",
            "MEDIA_IMPORT_VISION_API_KEY": "secret",
            "MEDIA_IMPORT_VISION_MODEL": "model",
        },
    )
    assert config.frame_mode == "none"
    assert config.external_processing_approved is True


def test_config_accepts_absolute_output_dir_outside_any_vault(tmp_path: Path) -> None:
    # The CLI now takes the corpus directory directly, as an ordinary folder.
    destination = tmp_path / "elsewhere" / "corpus"
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "output_dir": destination,
        },
        environ={},
    )
    assert config.output_root == destination.resolve()


def test_config_rejects_relative_output_escape(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="must not escape"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "output_dir": "../escape",
            },
            environ={},
        )


def test_config_rejects_remote_paddle_service(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="loopback"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
            },
            environ={
                "MEDIA_IMPORT_OCR_ENGINE": "paddleocr-vl-mlx",
                "MEDIA_IMPORT_PADDLE_VL_SERVER_URL": "https://remote.example",
                "MEDIA_IMPORT_PADDLE_VL_MODEL": "model",
            },
        )


def test_mapped_layout_requires_path_map(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="requires path_map"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "layout": "mapped",
            },
            environ={},
        )


def test_parallel_jobs_are_rejected_until_model_execution_is_safe(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="greater than 1"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "jobs": 2,
            },
            environ={},
        )


def test_gigaam_uses_provider_default_model(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "transcription_provider": "gigaam",
        },
        environ={},
    )
    assert config.transcription_model == "v3_e2e_rnnt"


def test_gigaam_preserves_explicit_model(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "transcription_provider": "gigaam",
            "transcription_model": "custom-model",
        },
        environ={},
    )
    assert config.transcription_model == "custom-model"


@pytest.mark.parametrize("language", ["auto", "ru", "rus", "russian", "RUSSIAN"])
def test_gigaam_accepts_russian_languages(tmp_path: Path, language: str) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "transcription_provider": "gigaam",
            "transcription_language": language,
        },
        environ={},
    )
    assert config.transcription_language == language


def test_gigaam_rejects_non_russian_language(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="supports Russian transcription only"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "transcription_provider": "gigaam",
                "transcription_language": "en",
            },
            environ={},
        )


def test_ebook_defaults_to_referenced_images(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
        },
        environ={},
    )
    assert config.ebook_image_policy == "referenced"
    assert config.ebook_mobi_backend == "auto"


def test_ebook_format_preference_defaults_and_supports_custom_env_value(tmp_path: Path) -> None:
    default = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
        },
        environ={},
    )
    custom = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
        },
        environ={"MEDIA_IMPORT_EBOOK_FORMAT_PREFERENCE": "mobi, epub"},
    )

    assert default.ebook_format_preference == (
        "epub",
        "fb2",
        "mobi",
        "azw3",
        "azw",
        "fbz",
        "fb2.zip",
    )
    assert custom.ebook_format_preference == ("mobi", "epub")


def test_ebook_format_preference_accepts_a_json_array(tmp_path: Path) -> None:
    # A JSON config file supplies a list, which must normalize like the
    # comma-separated environment value rather than raise a ConfigError.
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "ebook_format_preference": ["mobi", "EPUB"],
        },
        environ={},
    )

    assert config.ebook_format_preference == ("mobi", "epub")


def test_huggingface_cache_dir_defaults_and_supports_custom_env_value(tmp_path: Path) -> None:
    default = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
        },
        environ={},
    )
    custom_path = tmp_path / "huggingface"
    custom = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
        },
        environ={"MEDIA_IMPORT_HUGGINGFACE_CACHE_DIR": str(custom_path)},
    )

    assert default.huggingface_cache_dir is None
    assert "huggingface_cache_dir" not in default.public_dict()
    assert custom.huggingface_cache_dir == custom_path.resolve()


def test_ebook_rejects_unknown_image_policy(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Unsupported ebook_image_policy"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "ebook_image_policy": "embedded",
            },
            environ={},
        )


def test_ebook_supports_per_source_image_policies(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "ebook_image_policies": {
                "fiction/book.epub": "skip",
                "reference/book.epub": "referenced",
            },
        },
        environ={},
    )
    assert config.ebook_image_policy_for("fiction/book.epub") == "skip"
    assert config.ebook_image_policy_for("reference/book.epub") == "referenced"
    assert config.ebook_image_policy_for("other/book.epub") == "referenced"


def test_ebook_per_source_ocr_requires_prompt(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="requires exactly one"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "ebook_image_policies": {"book.epub": "ocr"},
            },
            environ={},
        )


def test_ebook_ocr_requires_prompt(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="requires exactly one"):
        load_config(
            overrides={
                "source": str(tmp_path),
                "vault_root": tmp_path / "vault",
                "output_dir": "out",
                "ebook_image_policy": "ocr",
            },
            environ={},
        )


def test_ebook_ocr_redacts_prompt_and_api_key(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "vault_root": tmp_path / "vault",
            "output_dir": "out",
            "ebook_image_policy": "ocr",
            "ebook_ocr_prompt": "Read every label faithfully",
            "external_processing_approved": True,
        },
        environ={
            "MEDIA_IMPORT_VISION_API_URL": "https://vision.example/v1",
            "MEDIA_IMPORT_VISION_API_KEY": "secret",
            "MEDIA_IMPORT_VISION_MODEL": "vision-model",
        },
    )
    public = config.public_dict()
    assert "ebook_ocr_prompt" not in public
    assert "ebook_ocr_prompt_sha256" in public
    assert "secret" not in str(public)


def test_document_ocr_defaults_to_local_engine_and_frames_stay_off(tmp_path: Path) -> None:
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": "out"},
        environ={},
    )
    assert config.ocr_document_engine == "tesseract"
    assert config.ocr_frame_engine is None
    assert config.ocr_engine is None
    assert config.ocr_document_chain == ()
    assert config.ocr_frame_chain == ()
    plan = config.ocr_plan()
    assert plan["document"] == {"engine": "tesseract", "chain": [], "origin": "default"}
    assert plan["frame"]["engine"] is None
    assert plan["frame"]["origin"] == "unset"


def test_legacy_ocr_engine_alias_applies_only_to_frames(tmp_path: Path) -> None:
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": "out"},
        environ={"MEDIA_IMPORT_OCR_ENGINE": "apple-vision"},
    )
    assert config.ocr_frame_engine == "apple-vision"
    assert config.ocr_document_engine == "tesseract"
    assert config.ocr_engine == "apple-vision"
    plan = config.ocr_plan()
    assert plan["frame"]["origin"] == "legacy-alias:MEDIA_IMPORT_OCR_ENGINE"
    assert plan["document"]["origin"] == "default"


def test_explicit_frame_engine_beats_legacy_alias(tmp_path: Path) -> None:
    config = load_config(
        overrides={"source": str(tmp_path), "output_dir": "out"},
        environ={
            "MEDIA_IMPORT_OCR_ENGINE": "vision",
            "MEDIA_IMPORT_OCR_FRAME_ENGINE": "tesseract",
            "MEDIA_IMPORT_VISION_API_KEY": "secret",
            "MEDIA_IMPORT_VISION_MODEL": "model",
        },
    )
    assert config.ocr_frame_engine == "tesseract"
    assert config.ocr_plan()["frame"]["origin"] == "env:MEDIA_IMPORT_OCR_FRAME_ENGINE"


def test_document_and_frame_chains_are_independent(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "output_dir": "out",
            "ocr_document_engine": "tesseract",
            "ocr_document_chain": "easyocr,vision",
            "ocr_frame_engine": "tesseract",
            "ocr_frame_chain": "apple-vision",
            "vision_api_key": "secret",
            "vision_model": "model",
        },
        environ={},
    )
    assert config.ocr_document_chain == ("easyocr", "vision")
    assert config.ocr_frame_chain == ("apple-vision",)
    plan = config.ocr_plan()
    assert plan["document"]["chain"] == ["easyocr", "vision"]
    assert plan["frame"]["chain"] == ["apple-vision"]


def test_ocr_plan_never_reports_api_key(tmp_path: Path) -> None:
    config = load_config(
        overrides={
            "source": str(tmp_path),
            "output_dir": "out",
            "ocr_document_engine": "vision",
            "vision_api_url": "http://127.0.0.1:4000/v1",
            "vision_api_key": "top-secret",
            "vision_model": "model",
        },
        environ={},
    )
    plan = config.ocr_plan()
    assert plan["vision"]["api_key_set"] is True
    assert "top-secret" not in str(plan)
    assert "top-secret" not in str(config.public_dict())


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"ocr_document_engine": "auto"}, "Unsupported OCR engine"),
        ({"ocr_frame_engine": "magic"}, "Unsupported OCR engine"),
        ({"ocr_document_chain": "tesseract,tesseract"}, "duplicate engine"),
        ({"ocr_frame_chain": "tesseract,"}, "empty engine"),
    ],
)
def test_invalid_ocr_selection_is_rejected(
    tmp_path: Path, overrides: dict, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(
            overrides={"source": str(tmp_path), "output_dir": "out", **overrides},
            environ={},
        )
