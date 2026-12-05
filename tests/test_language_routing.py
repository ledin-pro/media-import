from pathlib import Path

import pro.ledin.media_import.language_routing as routing
from pro.ledin.media_import.config import Config


class FakeDetector:
    def __init__(self, result: routing.LanguageDetectionResult) -> None:
        self.result = result
        self.calls = 0

    def detect(self, source, *, media_sha256, cache_dir, device):
        self.calls += 1
        return self.result


class FailingDetector:
    def __init__(self) -> None:
        self.calls = 0

    def detect(self, source, *, media_sha256, cache_dir, device):
        self.calls += 1
        raise RuntimeError("temporary detector failure")


def make_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "source": "source.wav",
        "vault_root": tmp_path / "vault",
        "output_dir": Path("corpus"),
        "cache_dir": tmp_path / "cache",
    }
    values.update(overrides)
    return Config(**values)


def confident(language: str) -> routing.LanguageDetectionResult:
    return routing.LanguageDetectionResult(
        detected_language=language,
        confidence=0.95,
        sample_count=5,
        status="complete",
        method="test-detector",
        vote_share=1.0,
        margin=0.9,
        attempted_sample_count=5,
    )


def test_explicit_provider_bypasses_detection(tmp_path: Path) -> None:
    detector = FakeDetector(confident("ru"))
    config = make_config(tmp_path, transcription_provider="docling-native")

    resolved = routing.resolve_media_route("source.wav", config, detector=detector)

    assert detector.calls == 0
    assert resolved.transcription_provider == "docling-native"
    assert resolved._route_reason == "explicit-provider"


def test_configured_language_bypasses_detection_and_routes_russian(
    tmp_path: Path, monkeypatch
) -> None:
    detector = FakeDetector(confident("en"))
    config = make_config(tmp_path, transcription_language="ru")
    monkeypatch.setattr(routing, "gigaam_route_available", lambda config: (True, "available"))

    resolved = routing.resolve_media_route("source.wav", config, detector=detector)

    assert detector.calls == 0
    assert resolved.transcription_provider == "gigaam"
    assert resolved.transcription_model == "v3_e2e_rnnt"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "configured-russian"


def test_confident_russian_routes_to_gigaam(tmp_path: Path, monkeypatch) -> None:
    detector = FakeDetector(confident("ru"))
    config = make_config(tmp_path)
    monkeypatch.setattr(routing, "gigaam_route_available", lambda config: (True, "available"))

    resolved = routing.resolve_media_route("source.wav", config, detector=detector)

    assert detector.calls == 1
    assert resolved.transcription_provider == "gigaam"
    assert resolved.transcription_model == "v3_e2e_rnnt"
    assert resolved.transcription_language == "ru"
    assert resolved._route_detected_language == "ru"
    assert resolved._route_reason == "confident-russian"


def test_unavailable_gigaam_falls_back_with_warning(tmp_path: Path, monkeypatch) -> None:
    detector = FakeDetector(confident("ru"))
    config = make_config(tmp_path)
    monkeypatch.setattr(
        routing,
        "gigaam_route_available",
        lambda config: (False, "docling-gigaam is not installed"),
    )

    resolved = routing.resolve_media_route("source.wav", config, detector=detector)

    assert resolved.transcription_provider == "auto"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "gigaam-unavailable-fallback"
    assert "falling back" in resolved._route_warnings[0]


def test_uncertain_language_stays_on_whisper_auto(tmp_path: Path) -> None:
    detector = FakeDetector(
        routing.LanguageDetectionResult(
            confidence=0.55,
            sample_count=5,
            status="uncertain",
            method="test-detector",
            attempted_sample_count=5,
        )
    )

    resolved = routing.resolve_media_route(
        "source.wav", make_config(tmp_path), detector=detector
    )

    assert resolved.transcription_provider == "auto"
    assert resolved.transcription_language == "auto"
    assert resolved._route_reason == "language-uncertain-or-mixed"


def test_short_media_uses_one_unique_sample() -> None:
    assert routing._sample_starts(10.0) == [0.0]


def test_mixed_votes_are_not_confident() -> None:
    result = routing._aggregate(
        [
            {"ru": 0.95, "en": 0.05},
            {"ru": 0.95, "en": 0.05},
            {"ru": 0.95, "en": 0.05},
            {"ru": 0.05, "en": 0.95},
            {"ru": 0.05, "en": 0.95},
        ],
        attempted=5,
    )

    assert result.status == "uncertain"
    assert result.detected_language is None


def test_whisper_detector_uses_configured_or_system_huggingface_cache(
    tmp_path: Path, monkeypatch
) -> None:
    captured: list[Path | None] = []
    monkeypatch.setattr(routing.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(routing.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(routing, "_probe_duration", lambda source: 1.0)
    monkeypatch.setattr(routing, "_sample_starts", lambda duration: [0.0])
    monkeypatch.setattr(routing, "_extract_sample", lambda source, start, duration: b"sample")
    monkeypatch.setattr(routing, "_usable_wav", lambda payload: True)

    def fake_detect(samples, cache_dir):
        captured.append(cache_dir)
        return [{"en": 1.0}]

    monkeypatch.setattr(routing, "_detect_with_mlx", fake_detect)
    detector = routing.WhisperLanguageDetector(tmp_path / "huggingface")

    detector.detect(
        "source.wav",
        media_sha256=None,
        cache_dir=tmp_path / "cache",
        device="auto",
    )
    routing.WhisperLanguageDetector().detect(
        "source.wav",
        media_sha256=None,
        cache_dir=tmp_path / "cache",
        device="auto",
    )

    assert captured == [tmp_path / "huggingface", None]


def test_unavailable_detection_is_not_cached(tmp_path: Path) -> None:
    detector = FailingDetector()
    arguments = {
        "source": "source.wav",
        "media_sha256": "hash",
        "cache_dir": tmp_path / "cache",
        "detector": detector,
    }

    first = routing.detect_language(**arguments)
    second = routing.detect_language(**arguments)

    assert first.status == "unavailable"
    assert second.status == "unavailable"
    assert detector.calls == 2


def test_saved_russian_profile_survives_gigaam_being_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    """A valid saved Russian non-GigaAM engine must not be thrown away.

    The GigaAM availability probe only decides the *standard* Russian route.
    If the user calibrated another local engine for Russian, that selection
    still governs the branch and must not be replaced by Whisper auto.
    """

    from pro.ledin.media_import.asr_profile import GpuInfo, ProfileBranch, ProfileStatus

    profile = ProfileStatus(
        state="fresh",
        mode="auto",
        path=tmp_path / "profiles" / "machine.json",
        branches={"ru": ProfileBranch("docling-native", "whisper_turbo", "cpu")},
        gpu=GpuInfo(available=False),
    )
    monkeypatch.setattr(
        routing,
        "gigaam_route_available",
        lambda config: (False, "docling-gigaam is not installed"),
    )

    resolved = routing.resolve_media_route(
        "source.wav",
        make_config(tmp_path),
        detector=FakeDetector(confident("ru")),
        profile=profile,
    )

    assert resolved.transcription_provider == "docling-native"
    assert resolved.transcription_model == "whisper_turbo"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "calibrated-profile:ru"
    assert resolved._route_profile_branch == "ru"
    assert resolved._route_warnings == ()


def test_saved_russian_gpu_profile_still_fails_closed_without_gigaam(
    tmp_path: Path, monkeypatch
) -> None:
    """A required-GPU Russian profile must not fall back when GigaAM is absent."""

    import pytest

    from pro.ledin.media_import.asr_profile import (
        AsrProfileDeviceError,
        GpuInfo,
        ProfileBranch,
        ProfileStatus,
    )

    profile = ProfileStatus(
        state="fresh",
        mode="auto",
        path=tmp_path / "profiles" / "machine.json",
        branches={"ru": ProfileBranch("docling-native", "whisper_turbo", "cuda")},
        gpu=GpuInfo(available=False),
    )
    monkeypatch.setattr(
        routing,
        "gigaam_route_available",
        lambda config: (False, "docling-gigaam is not installed"),
    )

    with pytest.raises(AsrProfileDeviceError, match="Refusing to fall back to CPU"):
        routing.resolve_media_route(
            "source.wav",
            make_config(tmp_path),
            detector=FakeDetector(confident("ru")),
            profile=profile,
        )


def test_stale_or_invalid_russian_profile_falls_back_to_gigaam_route(
    tmp_path: Path, monkeypatch
) -> None:
    """A profile that cannot apply leaves the standard Russian route intact."""

    from pro.ledin.media_import.asr_profile import GpuInfo, ProfileBranch, ProfileStatus

    profile = ProfileStatus(
        state="stale",
        mode="auto",
        path=tmp_path / "profiles" / "machine.json",
        reasons=("engine-changed:torch",),
        branches={"ru": ProfileBranch("docling-native", "whisper_turbo", "cpu")},
        gpu=GpuInfo(available=False),
    )
    monkeypatch.setattr(
        routing, "gigaam_route_available", lambda config: (True, "available")
    )

    resolved = routing.resolve_media_route(
        "source.wav",
        make_config(tmp_path),
        detector=FakeDetector(confident("ru")),
        profile=profile,
    )

    assert resolved.transcription_provider == "gigaam"
    assert resolved._route_reason == "confident-russian"
    assert resolved._route_profile_branch is None
    assert resolved._route_warnings


def test_gigaam_unavailable_without_a_profile_keeps_the_documented_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        routing, "gigaam_route_available", lambda config: (False, "not installed")
    )
    resolved = routing.resolve_media_route(
        "source.wav",
        make_config(tmp_path),
        detector=FakeDetector(confident("ru")),
    )
    assert resolved.transcription_provider == "auto"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "gigaam-unavailable-fallback"
    assert "falling back" in resolved._route_warnings[0]


def test_saved_gigaam_russian_profile_falls_back_when_gigaam_disappears(
    tmp_path: Path, monkeypatch
) -> None:
    """A saved GigaAM selection cannot run without GigaAM; fall back cleanly."""

    from pro.ledin.media_import.asr_profile import (
        GpuInfo,
        ProfileBranch,
        ProfileStatus,
    )

    profile = ProfileStatus(
        state="fresh",
        mode="auto",
        path=tmp_path / "profiles" / "machine.json",
        branches={"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")},
        gpu=GpuInfo(available=False),
    )
    monkeypatch.setattr(
        routing,
        "gigaam_route_available",
        lambda config: (False, "docling-gigaam is not installed"),
    )

    resolved = routing.resolve_media_route(
        "source.wav",
        make_config(tmp_path),
        detector=FakeDetector(confident("ru")),
        profile=profile,
    )

    assert resolved.transcription_provider == "auto"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "gigaam-unavailable-fallback"
    assert resolved._route_profile_branch is None
    assert "falling back" in resolved._route_warnings[0]
