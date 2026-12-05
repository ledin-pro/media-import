"""Packaging regressions for a clean, compiler-free Windows install.

`docling-slim[format-video]` pulls resemblyzer -> webrtcvad: a 2017 C-extension
sdist with no binary wheels. On Windows it needs MSVC, and the module it builds
imports `pkg_resources`, removed from setuptools 82. media-import disables
speaker diarization for every conversion, so `[format-audio]` supplies all the
ASR and frame-sampling dependencies without that build chain.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"


def _dependencies() -> list[str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return data["project"]["dependencies"]


def test_format_video_is_not_a_dependency() -> None:
    assert not any("[format-video]" in value for value in _dependencies())


def test_audio_extra_supplies_the_asr_stack() -> None:
    audio = [value for value in _dependencies() if "docling-slim[format-audio]" in value]
    assert len(audio) == 1
    assert ">=2.121" in audio[0]


def test_video_frames_do_not_need_the_diarization_stack() -> None:
    # Our code always sets enable_diarization=False; guard against a future
    # change silently reintroducing the C-extension dependency.
    source = (ROOT / "src/pro/ledin/media_import/docling_media.py").read_text(
        encoding="utf-8"
    )
    assert "enable_diarization=False" in source
    assert "enable_diarization=True" not in source


def test_no_module_imports_the_removed_diarization_packages() -> None:
    removed = ("resemblyzer", "webrtcvad", "librosa")
    offenders: list[str] = []
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for package in removed:
            if f"import {package}" in text or f"from {package}" in text:
                offenders.append(f"{path.name}:{package}")
    assert offenders == []


def test_s2t_preset_still_resolves() -> None:
    """whisper-s2t-reborn stays available through format-audio."""

    from pro.ledin.media_import.config import Config
    from pro.ledin.media_import.docling_media import _asr_options

    config = Config(
        source="source.wav",
        vault_root=Path("/tmp/vault"),
        output_dir=Path("corpus"),
        cache_dir=Path("/tmp/cache"),
        transcription_model="whisper_small_s2t",
    )
    options = _asr_options(config)
    assert type(options).__name__.endswith("S2TOptions")


def test_profile_engines_are_a_subset_of_shipped_providers() -> None:
    from pro.ledin.media_import.asr_profile import _PROVIDER_DEVICES
    from pro.ledin.media_import.config import TRANSCRIPTION_PROVIDERS

    # A calibrated profile may only name engines this package already ships.
    assert set(_PROVIDER_DEVICES) <= TRANSCRIPTION_PROVIDERS


@pytest.mark.parametrize("provider", ["gigaam", "auto", "docling-native", "docling-mlx"])
def test_no_profile_engine_is_new(provider: str) -> None:
    from pro.ledin.media_import.config import TRANSCRIPTION_PROVIDERS

    assert provider in TRANSCRIPTION_PROVIDERS


def test_wheel_declares_the_skill_bundle() -> None:
    """The wheel is configured to ship SKILL.md and every reference."""

    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    force_include = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    target_root = "pro/ledin/media_import/skill"
    assert force_include["SKILL.md"] == f"{target_root}/SKILL.md"
    assert force_include["references"] == f"{target_root}/references"


def test_every_reference_file_is_present_in_the_checkout() -> None:
    reference_dir = ROOT / "references"
    names = sorted(path.name for path in reference_dir.glob("*.md"))
    assert "windows.md" in names
    assert len(names) >= 9
