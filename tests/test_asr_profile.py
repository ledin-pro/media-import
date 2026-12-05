"""Calibrated ASR profile behaviour.

All model runtimes are faked: nothing here downloads a model, imports torch,
touches a GPU, or writes outside `tmp_path`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pro.ledin.media_import import asr_profile as profile_module
from pro.ledin.media_import import language_routing as routing
from pro.ledin.media_import.asr_profile import (
    AsrProfileDeviceError,
    AsrProfileError,
    GpuInfo,
    ProfileBranch,
    apply_profile,
    build_profile,
    clear_profile,
    load_profile,
    machine_fingerprint,
    profile_path,
    profile_status,
    save_profile,
    status_report,
    validate_branch_engine,
)
from pro.ledin.media_import.config import Config


def make_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "source": "source.wav",
        "vault_root": tmp_path / "vault",
        "output_dir": Path("corpus"),
        "cache_dir": tmp_path / "cache",
        "asr_profile_dir": tmp_path / "profiles",
    }
    values.update(overrides)
    return Config(**values)


def cpu_gpu() -> GpuInfo:
    return GpuInfo(available=False, device="cpu")


def cuda_gpu(driver: str = "551.23", name: str = "Radeon RX 7900") -> GpuInfo:
    return GpuInfo(
        available=True, vendor="nvidia", name=name, driver=driver, device="cuda"
    )


def save(
    tmp_path: Path,
    branches: dict[str, ProfileBranch],
    gpu: GpuInfo | None = None,
) -> Path:
    # Default to whatever detect_gpu() reports, so a saved profile always
    # matches how profile_status() will re-inspect the same host.
    resolved_gpu = gpu if gpu is not None else profile_module.detect_gpu()
    profile = build_profile(branches, gpu=resolved_gpu, engine={"torch": "2.15.0"})
    return save_profile(tmp_path / "profiles", profile, confirmed=True)


class FakeDetector:
    def __init__(self, result: routing.LanguageDetectionResult) -> None:
        self.result = result
        self.calls = 0

    def detect(self, source, *, media_sha256, cache_dir, device):
        self.calls += 1
        return self.result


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


# ---------------------------------------------------------------- read-only API


def test_status_does_not_create_the_profile_directory(tmp_path: Path) -> None:
    directory = tmp_path / "profiles"
    status = profile_status("auto", directory)
    assert status.state == "missing"
    assert not directory.exists()


def test_status_report_is_marked_read_only(tmp_path: Path) -> None:
    report = status_report("auto", tmp_path / "profiles")
    assert report["read_only"] is True
    assert report["profile"]["read_only"] is True


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Every file under `root` with its size and mtime."""

    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_discovery_leaves_the_whole_user_tree_untouched(tmp_path: Path, monkeypatch) -> None:
    """First-run discovery is a pure read: nothing anywhere may change."""
    from pro.ledin.media_import import cli

    home = tmp_path / "home"
    home.mkdir()
    (home / "untouched.txt").write_text("keep\n", encoding="utf-8")
    monkeypatch.setenv("MEDIA_IMPORT_ASR_PROFILE_DIR", str(home / "profiles"))
    before = _snapshot(tmp_path)
    torch_before = "torch" in sys.modules

    for command in ("status", "check"):
        cli.main(["asr-profile", command, "--json"])

    assert _snapshot(tmp_path) == before
    assert not (home / "profiles").exists()
    assert ("torch" in sys.modules) == torch_before


def test_status_off_never_looks_for_a_file(tmp_path: Path) -> None:
    status = profile_status("off", tmp_path / "profiles")
    assert status.state == "disabled"
    assert status.branches == {}


def test_status_reports_invalid_json_without_raising(tmp_path: Path) -> None:
    directory = tmp_path / "profiles"
    directory.mkdir()
    target = profile_path(directory)
    target.write_text("{not json", encoding="utf-8")
    status = profile_status("auto", directory)
    assert status.state == "invalid"
    assert status.error is not None


def test_profile_directory_env_override_is_used(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MEDIA_IMPORT_ASR_PROFILE_DIR", str(tmp_path / "custom"))
    assert profile_module.default_profile_dir() == (tmp_path / "custom").resolve()


def test_machine_fingerprint_hashes_the_hostname() -> None:
    fingerprint = machine_fingerprint()
    assert "node_sha256" in fingerprint
    assert "node" not in fingerprint


# ----------------------------------------------------------------- save / clear


def test_save_requires_confirmation_even_when_explicitly_called(tmp_path: Path) -> None:
    profile = build_profile({"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    with pytest.raises(AsrProfileError, match="explicit confirmation"):
        save_profile(tmp_path / "profiles", profile, confirmed=False)
    assert not (tmp_path / "profiles").exists()


def test_saved_profile_round_trips(tmp_path: Path) -> None:
    destination = save(
        tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")}
    )
    loaded = load_profile(destination)
    assert loaded.branches["ru"].provider == "gigaam"
    assert loaded.branches["ru"].device == "cpu"
    assert loaded.schema_version == 1


def test_clear_requires_confirmation(tmp_path: Path) -> None:
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    with pytest.raises(AsrProfileError, match="explicit confirmation"):
        clear_profile(tmp_path / "profiles", confirmed=False)
    clear_profile(tmp_path / "profiles", confirmed=True)
    assert profile_status("auto", tmp_path / "profiles").state == "missing"


# ------------------------------------------------------------- engine whitelist


@pytest.mark.parametrize(
    ("branch", "provider", "device"),
    [
        ("ru", "gigaam", "cuda"),
        ("ru", "gigaam", "cpu"),
        ("other", "auto", "cpu"),
        ("other", "docling-native", "cpu"),
        ("other", "auto", "cuda"),
    ],
)
def test_supported_engines_are_accepted(branch, provider, device) -> None:
    validate_branch_engine(branch, provider, device)


@pytest.mark.parametrize(
    ("branch", "provider", "device", "message"),
    [
        ("ru", "const-me-d3d11", "cuda", "not a calibrated ASR engine"),
        ("other", "parakeet", "cuda", "not a calibrated ASR engine"),
        ("ru", "existing", "cpu", "cannot be calibrated for ASR"),
        ("ru", "off", "cpu", "cannot be calibrated for ASR"),
        ("other", "gigaam", "cpu", "Russian only"),
        ("ru", "gigaam", "tpu", "does not support device"),
        ("middle", "auto", "cpu", "unsupported profile branch"),
        ("ru", "gigaam", "mlx", "does not support device"),
    ],
)
def test_unqualified_engines_and_devices_are_rejected(
    branch, provider, device, message
) -> None:
    with pytest.raises(AsrProfileError, match=message):
        validate_branch_engine(branch, provider, device)


def test_mlx_requires_apple_silicon(monkeypatch) -> None:
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module.platform, "machine", lambda: "AMD64")
    with pytest.raises(AsrProfileError, match="Apple Silicon"):
        validate_branch_engine("ru", "docling-mlx", "mlx")


def test_load_rejects_unknown_engine(tmp_path: Path) -> None:
    directory = tmp_path / "profiles"
    directory.mkdir()
    target = profile_path(directory)
    target.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "machine": machine_fingerprint(),
                "engine": {"torch": "2.15.0"},
                "gpu": cpu_gpu().public_dict(),
                "branches": {"ru": {"provider": "cuda-super", "model": "x", "device": "cuda"}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AsrProfileError, match="unsupported provider"):
        load_profile(target)


def test_load_rejects_wrong_schema(tmp_path: Path) -> None:
    directory = tmp_path / "profiles"
    directory.mkdir()
    target = profile_path(directory)
    target.write_text(json.dumps({"schema_version": 99, "branches": {}}), encoding="utf-8")
    with pytest.raises(AsrProfileError, match="Unsupported ASR profile schema"):
        load_profile(target)


# ------------------------------------------------------------------- staleness


def test_fresh_profile_applies(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "fresh"
    application = apply_profile("ru", mode="auto", status=status)
    assert application.applied is True
    assert application.provider == "gigaam"
    assert application.device == "cpu"


def test_engine_upgrade_makes_the_profile_stale(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.16.0"})
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert any(reason.startswith("engine-changed") for reason in status.reasons)


def test_driver_change_makes_a_gpu_profile_stale(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module.detect_gpu, "__call__", lambda: None, raising=False)
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu(driver="551.23"))
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(
        tmp_path,
        {"other": ProfileBranch("auto", "whisper_turbo", "cuda")},
        gpu=cuda_gpu(driver="551.23"),
    )
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu(driver="560.94"))
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert "gpu-driver-changed" in status.reasons


def test_gpu_profile_on_cpu_only_host_fails_clearly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(
        tmp_path,
        {"other": ProfileBranch("auto", "whisper_turbo", "cuda")},
        gpu=cuda_gpu(),
    )
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    application = apply_profile("other", mode="auto", status=profile_status(
        "auto", tmp_path / "profiles"
    ))
    assert application.applied is False
    assert application.error is not None
    assert "Refusing to fall back to CPU silently" in application.error


def test_gpu_profile_stale_only_warns_when_it_kept_cpu(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.16.0"})
    application = apply_profile(
        "ru", mode="auto", status=profile_status("auto", tmp_path / "profiles")
    )
    assert application.applied is False
    assert application.error is None
    assert any("stale" in warning for warning in application.warnings)


def test_off_mode_never_applies_a_saved_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    assert apply_profile("ru", mode="off").applied is False


def test_missing_profile_is_silent_not_warned(tmp_path: Path) -> None:
    application = apply_profile("ru", mode="auto", status=profile_status("auto", tmp_path))
    assert application.applied is False
    assert application.warnings == ()


# --------------------------------------------------------------- routing wiring


def run_route(tmp_path: Path, config: Config, detector, profile=None) -> Config:
    return routing.resolve_media_route(
        "source.wav", config, detector=detector, profile=profile
    )


def test_reusable_vtt_still_wins_over_a_saved_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    config = make_config(tmp_path)
    detector = FakeDetector(confident("en"))
    resolved = routing.resolve_media_route(
        "source.wav", config, reusable_vtt=True, detector=detector
    )
    assert resolved.transcription_provider == "existing"
    assert resolved._route_reason == "reused-existing-vtt"
    assert detector.calls == 0


def test_explicit_provider_supersedes_a_saved_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    config = make_config(tmp_path, transcription_provider="docling-native")
    detector = FakeDetector(confident("ru"))
    resolved = run_route(tmp_path, config, detector)
    assert resolved.transcription_provider == "docling-native"
    assert resolved._route_reason == "explicit-provider"
    assert resolved._route_profile_branch is None
    assert detector.calls == 0


def test_explicit_language_supersedes_a_saved_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(
        tmp_path,
        {"other": ProfileBranch("auto", "whisper_turbo", "cuda")},
        gpu=cuda_gpu(),
    )
    config = make_config(tmp_path, transcription_language="en")
    detector = FakeDetector(confident("en"))
    resolved = run_route(tmp_path, config, detector)
    assert resolved.transcription_language == "en"
    assert resolved._route_reason == "configured-language"
    assert resolved._route_profile_branch is None


def test_other_branch_profile_pins_engine_and_device(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("docling-native", "whisper_turbo", "cpu")})
    config = make_config(tmp_path)
    detector = FakeDetector(confident("en"))
    resolved = run_route(tmp_path, config, detector)
    assert resolved.transcription_provider == "docling-native"
    assert resolved.docling_device == "cpu"
    assert resolved._route_reason == "calibrated-profile:other"
    assert resolved._route_profile_branch == "other"


def test_russian_branch_profile_pins_gigaam(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("gigaam", "v3_e2e_rnnt", "cpu")})
    monkeypatch.setattr(routing, "gigaam_route_available", lambda config: (True, "available"))
    config = make_config(tmp_path)
    resolved = run_route(tmp_path, config, FakeDetector(confident("ru")))
    assert resolved.transcription_provider == "gigaam"
    assert resolved._route_reason == "calibrated-profile:ru"


def test_gpu_profile_without_gpu_blocks_the_route(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(
        tmp_path,
        {"other": ProfileBranch("auto", "whisper_turbo", "cuda")},
        gpu=cuda_gpu(),
    )
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    config = make_config(tmp_path)
    with pytest.raises(AsrProfileDeviceError, match="Refusing to fall back to CPU"):
        run_route(tmp_path, config, FakeDetector(confident("en")))


def test_no_profile_keeps_existing_routing(tmp_path: Path, monkeypatch) -> None:
    # GigaAM absent: Russian must still fall back to Whisper exactly as before,
    # with no profile involvement and no profile metadata.
    monkeypatch.setattr(
        routing, "gigaam_route_available", lambda config: (False, "not installed")
    )
    config = make_config(tmp_path)
    detector = FakeDetector(confident("ru"))
    status = profile_status("auto", tmp_path / "profiles")
    resolved = run_route(tmp_path, config, detector, profile=status)
    assert resolved.transcription_provider == "auto"
    assert resolved.transcription_language == "ru"
    assert resolved._route_reason == "gigaam-unavailable-fallback"
    assert resolved._route_profile_branch is None


def test_windows_defaults_to_a_cpu_baseline(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    report = status_report("auto", tmp_path / "profiles")
    assert report["device_baseline"] == "cpu"
    # The CPU baseline is the Windows default, independent of capability: an
    # NVIDIA adapter may still be listed while the baseline stays CPU.
    assert report["hardware"]["cpu"]["name"]
    assert report["hardware"]["asr_capability"]["device"] == "cpu"


def test_windows_cpu_baseline_is_stable_even_with_a_capable_gpu(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    report = status_report("auto", tmp_path / "profiles")
    assert report["device_baseline"] == "cpu"
    assert report["hardware"]["asr_capability"] == {
        "available": True,
        "device": "cuda",
        "vendor": "nvidia",
    }


# ------------------------------------------------------------------ CLI surface


def test_cli_status_is_read_only_and_needs_no_source(tmp_path: Path, capsys) -> None:
    from pro.ledin.media_import import cli

    directory = tmp_path / "profiles"
    code = cli.main(["asr-profile", "status", "--profile-dir", str(directory), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["profile"]["state"] == "missing"
    assert payload["read_only"] is True
    assert not directory.exists()


def test_cli_check_exits_one_without_a_profile(tmp_path: Path) -> None:
    from pro.ledin.media_import import cli

    code = cli.main(["asr-profile", "check", "--profile-dir", str(tmp_path / "p"), "--json"])
    assert code == 1


def test_cli_save_requires_confirmed(tmp_path: Path) -> None:
    from pro.ledin.media_import import cli

    code = cli.main(
        [
            "asr-profile",
            "save",
            "--profile-dir",
            str(tmp_path / "p"),
            "--branch",
            "ru=gigaam:v3_e2e_rnnt:cpu",
        ]
    )
    assert code == 3
    assert not (tmp_path / "p").exists()


def test_cli_save_then_check_round_trip(tmp_path: Path, monkeypatch, capsys) -> None:
    from pro.ledin.media_import import cli

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    directory = tmp_path / "p"
    save_code = cli.main(
        [
            "asr-profile",
            "save",
            "--profile-dir",
            str(directory),
            "--branch",
            "ru=gigaam:v3_e2e_rnnt:cpu",
            "--branch",
            "other=auto:whisper_turbo:cpu",
            "--confirmed",
            "--json",
        ]
    )
    assert save_code == 0
    capsys.readouterr()
    check_code = cli.main(["asr-profile", "check", "--profile-dir", str(directory), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert check_code == 0
    assert payload["ok"] is True
    assert payload["profile"]["state"] == "fresh"


def test_cli_save_rejects_an_unqualified_engine(tmp_path: Path, capsys) -> None:
    from pro.ledin.media_import import cli

    code = cli.main(
        [
            "asr-profile",
            "save",
            "--profile-dir",
            str(tmp_path / "p"),
            "--branch",
            "other=const-me-d3d11:model:cuda",
            "--confirmed",
        ]
    )
    assert code == 3
    assert "not a calibrated ASR engine" in capsys.readouterr().err


def test_cli_save_rejects_malformed_branch(tmp_path: Path, capsys) -> None:
    from pro.ledin.media_import import cli

    code = cli.main(
        [
            "asr-profile",
            "save",
            "--profile-dir",
            str(tmp_path / "p"),
            "--branch",
            "ru=gigaam:cpu",
            "--confirmed",
        ]
    )
    assert code == 3
    assert "expected NAME=PROVIDER:MODEL:DEVICE" in capsys.readouterr().err


def test_cli_clear_requires_confirmed(tmp_path: Path) -> None:
    from pro.ledin.media_import import cli

    code = cli.main(["asr-profile", "clear", "--profile-dir", str(tmp_path / "p")])
    assert code == 3


def test_cli_import_accepts_profile_flags() -> None:
    from pro.ledin.media_import import cli
    from pro.ledin.media_import.config import load_config

    args = cli._parser().parse_args(
        [
            "inspect",
            "source.wav",
            "--vault-root",
            "/tmp/vault",
            "--output-dir",
            "corpus",
            "--asr-profile",
            "off",
            "--asr-profile-dir",
            "/tmp/profiles",
        ]
    )
    overrides = cli._overrides(args)
    assert overrides["asr_profile"] == "off"
    config = load_config(overrides=overrides, environ={})
    assert config.asr_profile == "off"
    assert config.asr_profile_dir is not None


def test_asr_profile_defaults_to_auto_and_accepts_env() -> None:
    from pro.ledin.media_import.config import load_config

    base = {"source": "s.wav", "vault_root": "/tmp/v", "output_dir": "c"}
    assert load_config(overrides=base, environ={}).asr_profile == "auto"
    disabled = load_config(overrides=base, environ={"MEDIA_IMPORT_ASR_PROFILE": "off"})
    assert disabled.asr_profile == "off"


def test_asr_profile_rejects_unknown_mode() -> None:
    from pro.ledin.media_import.config import ConfigError, load_config

    with pytest.raises(ConfigError, match="Unsupported asr_profile"):
        load_config(
            overrides={
                "source": "s.wav",
                "vault_root": "/tmp/v",
                "output_dir": "c",
                "asr_profile": "always",
            },
            environ={},
        )


# ---------------------------------------------- hardware vs capability split


def _hardware(*adapters) -> tuple:
    from pro.ledin.media_import.asr_profile import HardwareAdapter

    return tuple(HardwareAdapter(**adapter) for adapter in adapters)


def test_windows_baseline_is_cpu_even_with_an_nvidia_gpu_present() -> None:
    from pro.ledin.media_import.config import default_docling_device

    assert default_docling_device() == "cpu" if profile_module.os.name == "nt" else "auto"


def test_windows_default_device_does_not_inherit_docling_auto(monkeypatch) -> None:
    from pro.ledin.media_import import config as config_module

    monkeypatch.setattr(config_module, "is_windows", lambda: True)
    assert config_module.default_docling_device() == "cpu"
    config = config_module.load_config(
        overrides={"source": "s.wav", "vault_root": "/tmp/v", "output_dir": "c"},
        environ={},
    )
    assert config.docling_device == "cpu"


def test_macos_default_device_keeps_auto(monkeypatch) -> None:
    from pro.ledin.media_import import config as config_module

    monkeypatch.setattr(config_module, "is_windows", lambda: False)
    assert config_module.default_docling_device() == "auto"


def test_radeon_hardware_is_reported_without_asr_capability(monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware(
            {"vendor": "amd", "name": "AMD Radeon RX 7900 XTX", "driver": "31.0.24002.92"}
        ),
    )
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    gpu = profile_module.detect_gpu()
    assert gpu.available is False
    assert gpu.device == "cpu"
    assert [adapter.name for adapter in gpu.hardware] == ["AMD Radeon RX 7900 XTX"]


def test_hardware_identity_excludes_virtual_adapters() -> None:
    gpu = GpuInfo(
        available=False,
        hardware=_hardware(
            {"vendor": "amd", "name": "AMD Radeon RX 7900", "driver": "1"},
            {
                "vendor": None,
                "name": "Microsoft Basic Display Adapter",
                "driver": "2",
                "virtual": True,
            },
        ),
    )
    identities = profile_module.hardware_identity(gpu)
    assert len(identities) == 1
    assert "AMD Radeon RX 7900" in identities[0]


def test_radeon_driver_change_invalidates_a_cpu_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware({"vendor": "amd", "name": "Radeon RX 7900", "driver": "OLD"}),
    )
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    assert profile_status("auto", tmp_path / "profiles").state == "fresh"

    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware({"vendor": "amd", "name": "Radeon RX 7900", "driver": "NEW"}),
    )
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert "gpu-hardware-replaced" in status.reasons


def test_added_radeon_gpu_invalidates_a_cpu_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    # A profile with no recorded adapters (host reported none) that later sees
    # one is "unrecorded"; that is still stale, never silently trusted.
    monkeypatch.setattr(profile_module, "physical_hardware", lambda: ())
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware({"vendor": "amd", "name": "Radeon RX 7900", "driver": "1"}),
    )
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert "gpu-hardware-unrecorded" in status.reasons

    # Once recorded, an additional second adapter is reported as "added".
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    assert profile_status("auto", tmp_path / "profiles").state == "fresh"
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware(
            {"vendor": "amd", "name": "Radeon RX 7900", "driver": "1"},
            {"vendor": "intel", "name": "Intel UHD 770", "driver": "1"},
        ),
    )
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert "gpu-hardware-added" in status.reasons


def test_removed_gpu_invalidates_a_cpu_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware({"vendor": "intel", "name": "Intel UHD 770", "driver": "1"}),
    )
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    monkeypatch.setattr(profile_module, "physical_hardware", lambda: ())
    status = profile_status("auto", tmp_path / "profiles")
    assert status.state == "stale"
    assert "gpu-hardware-removed" in status.reasons


def test_unchanged_hardware_keeps_a_cpu_profile_fresh(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    adapters = _hardware({"vendor": "amd", "name": "Radeon RX 7900", "driver": "1"})
    monkeypatch.setattr(profile_module, "physical_hardware", lambda: adapters)
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cpu")})
    assert profile_status("auto", tmp_path / "profiles").state == "fresh"


def test_mac_apple_gpu_is_reported_as_capable(monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "physical_hardware", lambda: ())
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(profile_module.platform, "machine", lambda: "arm64")
    gpu = profile_module.detect_gpu()
    assert gpu.available is True
    assert gpu.device == "mps"


# ------------------------------------------------- explicit settings priority


def test_explicit_device_beats_a_saved_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cuda")}, gpu=cuda_gpu())
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    config = make_config(
        tmp_path,
        transcription_model="whisper_turbo",
        docling_device="cpu",
        _route_explicit_keys=("docling_device", "transcription_model"),
    )
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    assert resolved.docling_device == "cpu"
    assert resolved.transcription_model == "whisper_turbo"


def test_explicit_provider_beats_a_saved_profile_without_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cuda")}, gpu=cuda_gpu())
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    config = make_config(tmp_path, transcription_provider="docling-native")
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    assert resolved.transcription_provider == "docling-native"


def test_explicit_device_overrides_profile_even_if_gpu_missing(tmp_path: Path, monkeypatch) -> None:
    """Explicit config must not be blocked by a profile's vanished GPU."""
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("auto", "whisper_turbo", "cuda")}, gpu=cuda_gpu())
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    config = make_config(
        tmp_path, docling_device="cpu", _route_explicit_keys=("docling_device",)
    )
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    assert resolved.docling_device == "cpu"


# ------------------------------------------------ execution-time CUDA check


def test_execution_time_validation_rejects_cuda_without_torch(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_torch(name, *args, **kwargs):
        if name == "torch":
            raise ImportError("no torch")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_torch)
    with pytest.raises(AsrProfileDeviceError, match="PyTorch is not installed"):
        profile_module.validate_selected_device("cuda")


def test_execution_time_validation_rejects_cpu_only_torch(monkeypatch) -> None:
    """nvidia-smi can show a GPU that a CPU-only torch wheel cannot use."""
    import sys
    import types

    fake = types.ModuleType("torch")
    fake.cuda = types.SimpleNamespace(is_available=lambda: False, device_count=lambda: 0)
    monkeypatch.setitem(sys.modules, "torch", fake)
    with pytest.raises(AsrProfileDeviceError, match="no usable CUDA device"):
        profile_module.validate_selected_device("cuda")


def test_execution_time_validation_accepts_real_cuda(monkeypatch) -> None:
    import sys
    import types

    fake = types.ModuleType("torch")
    fake.cuda = types.SimpleNamespace(is_available=lambda: True, device_count=lambda: 1)
    monkeypatch.setitem(sys.modules, "torch", fake)
    profile_module.validate_selected_device("cuda")  # must not raise


def test_execution_time_validation_ignores_cpu_device() -> None:
    profile_module.validate_selected_device("cpu")  # must not raise


def test_execution_time_validation_rejects_mps_off_apple_silicon(monkeypatch) -> None:
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(profile_module.platform, "machine", lambda: "AMD64")
    with pytest.raises(AsrProfileDeviceError, match="not\\s+Apple Silicon"):
        profile_module.validate_selected_device("mps")


def test_convert_media_validates_device_before_building_a_converter(monkeypatch) -> None:
    from pro.ledin.media_import import docling_media

    called = {"build": False}

    def fail_build(*args, **kwargs):
        called["build"] = True
        raise AssertionError("converter must not be built")

    monkeypatch.setattr(docling_media, "_get_media_converter", fail_build)
    monkeypatch.setattr(
        docling_media,
        "validate_selected_device",
        lambda device: (_ for _ in ()).throw(AsrProfileDeviceError("nope")),
    )
    config = make_config(tmp_path=Path("/tmp"), docling_device="cuda")
    with pytest.raises(AsrProfileDeviceError):
        docling_media.convert_media("source.wav", config, ".wav")
    assert called["build"] is False


# ------------------------------------------------- Windows hardware inventory


class _FakeCompleted:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


def test_cim_inventory_parses_adapters(monkeypatch) -> None:
    payload = json.dumps(
        [
            {
                "Name": "AMD Radeon RX 7900 XTX",
                "DriverVersion": "31.0.24002.92",
                "PNPDeviceID": "PCI\\VEN_1002&DEV_744C",
                "Status": "OK",
            },
            {
                "Name": "Microsoft Basic Display Adapter",
                "DriverVersion": "10.0.1",
                "PNPDeviceID": "ROOT\\BASICDISPLAY\\0000",
            },
            {
                "Name": "NVIDIA GeForce RTX 4080",
                "DriverVersion": "551.23",
                "PNPDeviceID": "PCI\\VEN_10DE&DEV_2704",
            },
        ]
    )
    monkeypatch.setattr(
        profile_module, "run_quiet", lambda *a, **k: _FakeCompleted(payload)
    )
    adapters = profile_module._windows_adapters_from_cim()
    assert [a.name for a in adapters] == [
        "AMD Radeon RX 7900 XTX",
        "Microsoft Basic Display Adapter",
        "NVIDIA GeForce RTX 4080",
    ]
    assert adapters[0].vendor == "amd"
    assert adapters[2].vendor == "nvidia"
    assert adapters[1].virtual is True


def test_cim_inventory_tolerates_a_single_object(monkeypatch) -> None:
    payload = json.dumps(
        {"Name": "Intel UHD Graphics 770", "DriverVersion": "31.0.101", "PNPDeviceID": None}
    )
    monkeypatch.setattr(
        profile_module, "run_quiet", lambda *a, **k: _FakeCompleted(payload)
    )
    adapters = profile_module._windows_adapters_from_cim()
    assert len(adapters) == 1
    assert adapters[0].vendor == "intel"


def test_cim_inventory_returns_empty_on_garbage(monkeypatch) -> None:
    monkeypatch.setattr(
        profile_module, "run_quiet", lambda *a, **k: _FakeCompleted("not json")
    )
    assert profile_module._windows_adapters_from_cim() == []


def test_cim_inventory_returns_empty_on_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        profile_module, "run_quiet", lambda *a, **k: _FakeCompleted("", returncode=1)
    )
    assert profile_module._windows_adapters_from_cim() == []


def test_cim_inventory_survives_missing_powershell(monkeypatch) -> None:
    def raise_oserror(*args, **kwargs):
        raise OSError("powershell not found")

    monkeypatch.setattr(profile_module, "run_quiet", raise_oserror)
    assert profile_module._windows_adapters_from_cim() == []


def test_hardware_inventory_filters_virtual_adapters(monkeypatch) -> None:
    payload = json.dumps(
        [
            {"Name": "AMD Radeon RX 7900", "DriverVersion": "1", "PNPDeviceID": "PCI"},
            {"Name": "Citrix Indirect Display", "DriverVersion": "2", "PNPDeviceID": "ROOT"},
            {"Name": "VMware SVGA II", "DriverVersion": "3", "PNPDeviceID": "PCI"},
        ]
    )
    monkeypatch.setattr(
        profile_module, "run_quiet", lambda *a, **k: _FakeCompleted(payload)
    )
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    adapters = profile_module.windows_hardware_adapters()
    assert [a.name for a in adapters] == ["AMD Radeon RX 7900"]


def test_hardware_inventory_is_empty_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: False)
    assert profile_module.windows_hardware_adapters() == []


def test_adapter_vendor_detection() -> None:
    detect = profile_module._adapter_vendor
    assert detect("NVIDIA GeForce RTX 4080", None) == "nvidia"
    assert detect("Radeon RX 7900", None) == "amd"
    assert detect("Intel(R) UHD Graphics 770", None) == "intel"
    assert detect("Apple M3 Max", None) == "apple"
    assert detect("Unknown Device", "PCI\\VEN_10DE&DEV_1234") == "nvidia"
    assert detect("Unknown Device", "PCI\\VEN_8086&DEV_1234") == "intel"
    assert detect("Some Display", None) is None


def test_virtual_adapter_markers() -> None:
    for name in (
        "Microsoft Basic Display Adapter",
        "Remote Display Adapter",
        "Parsec Virtual Display",
        "VirtualBox Graphics Adapter",
        "Hyper-V Video",
        "IddSampleDriver",
    ):
        assert profile_module._is_virtual_adapter(name) is True
    assert profile_module._is_virtual_adapter("Radeon RX 7900") is False


def test_registry_inventory_parses_values(monkeypatch) -> None:
    """Exercise the registry fallback with a fake `winreg` module."""
    import sys
    import types

    module = types.ModuleType("winreg")
    module.HKEY_LOCAL_MACHINE = object()

    values = {
        "0000": {
            "DriverDesc": "AMD Radeon RX 7900 XTX",
            "DriverVersion": "31.0.24002.92",
            "InfPath": "oem12.inf",
        },
        "0001": {"DriverDesc": "Microsoft Basic Display Adapter", "DriverVersion": "10.0"},
        "Properties": {"DriverDesc": "not-an-adapter-key"},
    }

    class _Key:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def open_key(root, name):
        # Only the class key and numeric subkeys exist.
        return _Key(name)

    def enum_key(root, index):
        keys = ["0000", "0001", "Properties"]
        if index >= len(keys):
            raise OSError("no more")
        return keys[index]

    def query_value_ex(subkey, name):
        data = values.get(subkey.name, {})
        if name not in data:
            raise OSError("missing")
        return data[name], 1

    module.OpenKey = open_key
    module.EnumKey = enum_key
    module.QueryValueEx = query_value_ex
    monkeypatch.setitem(sys.modules, "winreg", module)
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module, "run_quiet", lambda *a, **k: _FakeCompleted("", 1))

    adapters = profile_module.windows_hardware_adapters()
    assert [a.name for a in adapters] == ["AMD Radeon RX 7900 XTX"]
    assert adapters[0].vendor == "amd"
    assert adapters[0].driver == "31.0.24002.92"


def test_status_report_separates_reported_hardware_from_capability(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        profile_module,
        "physical_hardware",
        lambda: _hardware({"vendor": "amd", "name": "Radeon RX 7900", "driver": "1"}),
    )
    monkeypatch.setattr(profile_module, "_nvidia_gpu", lambda: None)
    report = status_report("auto", tmp_path / "profiles")
    assert report["device_baseline"] == "cpu"
    assert [a["name"] for a in report["hardware"]["adapters"]] == ["Radeon RX 7900"]
    assert report["hardware"]["asr_capability"]["available"] is False
    assert report["hardware"]["asr_capability"]["device"] == "cpu"


def test_status_does_not_import_models(monkeypatch) -> None:
    """status/check must stay model-free; only execution validates CUDA.

    Compares against the state before the call instead of assuming torch is
    absent: another test may have left a fake torch module installed.
    """
    import sys

    before = "torch" in sys.modules
    profile_status("auto", None)
    assert ("torch" in sys.modules) == before


def test_hardware_probe_does_not_import_torch(monkeypatch) -> None:
    import sys

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    status_report("auto", None)
    assert "torch" not in sys.modules


def test_load_config_records_explicit_route_keys() -> None:
    from pro.ledin.media_import.config import load_config

    base = {"source": "s.wav", "vault_root": "/tmp/v", "output_dir": "c"}
    assert load_config(overrides=base, environ={})._route_explicit_keys == ()
    device = load_config(overrides={**base, "docling_device": "cpu"}, environ={})
    assert device._route_explicit_keys == ("docling_device",)
    env_device = load_config(
        overrides=base, environ={"MEDIA_IMPORT_DOCLING_DEVICE": "cuda"}
    )
    assert env_device._route_explicit_keys == ("docling_device",)
    model = load_config(overrides={**base, "transcription_model": "whisper_small"}, environ={})
    assert model._route_explicit_keys == ("transcription_model",)


def test_explicit_route_keys_never_leak_into_the_manifest_config() -> None:
    from pro.ledin.media_import.config import load_config

    config = load_config(
        overrides={
            "source": "s.wav",
            "vault_root": "/tmp/v",
            "output_dir": "c",
            "docling_device": "cpu",
        },
        environ={},
    )
    public = config.public_dict()
    assert not any("explicit" in key for key in public)
    assert public["docling_device"] == "cpu"


# ------------------------------- explicit choice replaces the whole selection


def test_explicit_language_and_device_never_pair_gigaam_with_whisper_model(
    tmp_path: Path, monkeypatch
) -> None:
    """The reported bug: gigaam provider with a profile's whisper_turbo model."""
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    # Calibrate the Russian branch to Whisper on CPU.
    save(tmp_path, {"ru": ProfileBranch("auto", "whisper_turbo", "cpu")})
    monkeypatch.setattr(routing, "gigaam_route_available", lambda config: (True, "available"))

    config = make_config(
        tmp_path,
        transcription_language="ru",
        docling_device="cpu",
        _route_explicit_keys=("docling_device", "transcription_language"),
    )
    resolved = run_route(tmp_path, config, FakeDetector(confident("ru")))

    assert resolved.transcription_provider == "gigaam"
    # The gigaam provider must keep its own default model, not whisper_turbo.
    assert resolved.transcription_model == "v3_e2e_rnnt"
    assert resolved.docling_device == "cpu"
    assert resolved._route_profile_branch is None


def test_explicit_setting_does_not_merge_a_profile_device(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    save(tmp_path, {"other": ProfileBranch("docling-native", "whisper_turbo", "cuda")})
    monkeypatch.setattr(profile_module, "detect_gpu", lambda: cuda_gpu())
    config = make_config(
        tmp_path,
        transcription_language="en",
        _route_explicit_keys=("transcription_language",),
    )
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    # No CUDA from the profile: the caller's explicit language bypasses it all.
    assert resolved.docling_device == config.docling_device
    assert resolved.transcription_provider == "auto"
    assert resolved._route_profile_device is None


def test_explicit_model_is_not_replaced_by_the_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("docling-native", "whisper_turbo", "cpu")})
    config = make_config(
        tmp_path,
        transcription_model="whisper_small",
        _route_explicit_keys=("transcription_model",),
    )
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    assert resolved.transcription_model == "whisper_small"
    assert resolved.transcription_provider == "auto"
    assert resolved._route_reason == "confident-non-russian"


def test_explicit_gigaam_keeps_gigaam_model_default(tmp_path: Path, monkeypatch) -> None:
    from pro.ledin.media_import.config import load_config

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"ru": ProfileBranch("auto", "whisper_turbo", "cpu")})
    config = load_config(
        overrides={
            "source": "s.wav",
            "vault_root": str(tmp_path / "vault"),
            "output_dir": "c",
            "transcription_provider": "gigaam",
            "transcription_language": "ru",
            "asr_profile_dir": tmp_path / "profiles",
        },
        environ={},
    )
    assert config.transcription_model == "v3_e2e_rnnt"
    resolved = run_route(tmp_path, config, FakeDetector(confident("ru")))
    assert resolved.transcription_provider == "gigaam"
    assert resolved.transcription_model == "v3_e2e_rnnt"


def test_profile_still_applies_when_only_placeholders_are_passed(
    tmp_path: Path, monkeypatch
) -> None:
    """`auto` means "decide automatically", so it must not disable the profile."""
    from pro.ledin.media_import.config import load_config

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    save(tmp_path, {"other": ProfileBranch("docling-native", "whisper_turbo", "cpu")})
    config = load_config(
        overrides={
            "source": "s.wav",
            "vault_root": str(tmp_path / "vault"),
            "output_dir": "c",
            "transcription_provider": "auto",
            "transcription_language": "auto",
            "docling_device": "auto",
            "asr_profile_dir": tmp_path / "profiles",
        },
        environ={},
    )
    assert config._route_explicit_keys == ()
    resolved = run_route(tmp_path, config, FakeDetector(confident("en")))
    assert resolved.transcription_provider == "docling-native"
    assert resolved._route_reason == "calibrated-profile:other"


def test_explicit_keys_ignore_placeholders_but_keep_real_values() -> None:
    from pro.ledin.media_import.config import _explicit_route_keys

    assert _explicit_route_keys({}) == ()
    assert _explicit_route_keys({"transcription_provider": "auto"}) == ()
    assert _explicit_route_keys({"transcription_language": "AUTO"}) == ()
    assert _explicit_route_keys({"docling_device": "auto"}) == ()
    assert _explicit_route_keys({"transcription_model": "whisper_turbo"}) == (
        "transcription_model",
    )
    assert _explicit_route_keys(
        {"transcription_provider": "gigaam", "docling_device": "cpu"}
    ) == ("docling_device", "transcription_provider")


# --------------------------------------------- end-to-end profile CLI workflow


def test_saved_profile_is_reused_by_later_imports(
    tmp_path: Path, monkeypatch
) -> None:
    """The documented Windows flow: save once, reuse on the next import.

    This crosses the CLI seam and the routing seam, so the profile that the
    user saved is the exact profile a later import applies.
    """
    from pro.ledin.media_import import cli
    from pro.ledin.media_import.config import load_config

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    profile_dir = tmp_path / "profiles"

    saved = cli.main(
        [
            "asr-profile",
            "save",
            "--profile-dir",
            str(profile_dir),
            "--branch",
            "other=docling-native:whisper_small:cpu",
            "--confirmed",
        ]
    )
    assert saved == 0

    # A fresh import reads the saved file; it does not need a second flag.
    config = load_config(
        overrides={
            "source": "s.wav",
            "vault_root": tmp_path / "vault",
            "output_dir": "c",
            "asr_profile_dir": profile_dir,
        },
        environ={},
    )
    resolved = routing.resolve_media_route(
        "source.wav", config, detector=FakeDetector(confident("en"))
    )
    assert resolved.transcription_provider == "docling-native"
    assert resolved.transcription_model == "whisper_small"
    assert resolved.docling_device == "cpu"
    assert resolved._route_reason == "calibrated-profile:other"


def test_explicit_override_bypasses_the_saved_profile_on_import(
    tmp_path: Path, monkeypatch
) -> None:
    """A meaningful explicit selection replaces the profile as one unit."""
    from pro.ledin.media_import import cli
    from pro.ledin.media_import.config import load_config

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    profile_dir = tmp_path / "profiles"
    assert (
        cli.main(
            [
                "asr-profile",
                "save",
                "--profile-dir",
                str(profile_dir),
                "--branch",
                "other=docling-native:whisper_small:cpu",
                "--confirmed",
            ]
        )
        == 0
    )

    config = load_config(
        overrides={
            "source": "s.wav",
            "vault_root": tmp_path / "vault",
            "output_dir": "c",
            "asr_profile_dir": profile_dir,
            "transcription_model": "whisper_turbo",
        },
        environ={},
    )
    resolved = routing.resolve_media_route(
        "source.wav", config, detector=FakeDetector(confident("en"))
    )
    assert resolved.transcription_model == "whisper_turbo"
    assert resolved._route_profile_branch is None
    assert resolved._route_reason == "confident-non-russian"


def test_profile_commands_leave_the_users_default_directory_untouched(
    tmp_path: Path, monkeypatch
) -> None:
    """Saved settings must land only where the caller points them."""
    from pro.ledin.media_import import cli
    from pro.ledin.media_import.config import load_config

    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    monkeypatch.setattr(profile_module, "engine_fingerprint", lambda: {"torch": "2.15.0"})
    user_default = tmp_path / "user-default"
    monkeypatch.setenv("MEDIA_IMPORT_ASR_PROFILE_DIR", str(user_default))

    scoped = tmp_path / "scoped"
    assert (
        cli.main(
            [
                "asr-profile",
                "save",
                "--profile-dir",
                str(scoped),
                "--branch",
                "ru=gigaam:v3_e2e_rnnt:cpu",
                "--confirmed",
            ]
        )
        == 0
    )
    assert (scoped / f"{profile_module.machine_identity()}.json").is_file()
    assert not user_default.exists()

    untouched = load_config(
        overrides={"source": "s.wav", "vault_root": tmp_path / "v", "output_dir": "c"},
        environ={},
    )
    assert untouched.asr_profile_dir is None
    # Resolution happens at use time, so an import's default still points at the
    # environment location the scoped save never wrote to.
    assert profile_module.default_profile_dir() == user_default.resolve()
    assert profile_module.profile_status("auto").state == "missing"
    assert not user_default.exists()


# ------------------------------------------------ inventory / CPU / memory


def test_status_report_includes_cpu_memory_and_engine_inventory(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(profile_module, "detect_gpu", cpu_gpu)
    report = status_report("auto", tmp_path / "profiles")
    hardware = report["hardware"]

    cpu = hardware["cpu"]
    assert cpu["name"]
    assert cpu["machine"]
    assert isinstance(cpu["logical_cores"], int) and cpu["logical_cores"] > 0

    assert isinstance(hardware["available_memory_bytes"], int)
    assert hardware["available_memory_bytes"] > 0

    engines = hardware["engines"]
    packages = {entry["package"] for entry in engines["packages"]}
    assert "torch" in packages and "docling-gigaam" in packages
    assert engines["asr_device"] == "cpu"
    assert engines["gpu_available"] is False


def test_cpu_inventory_on_windows_reads_the_environment(monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.setenv("PROCESSOR_IDENTIFIER", "Intel64 Family 6 Model 186")
    monkeypatch.setenv("NUMBER_OF_PROCESSORS", "16")
    monkeypatch.setattr(profile_module.os, "cpu_count", lambda: None)

    cpu = profile_module.cpu_inventory()
    assert cpu["name"] == "Intel64 Family 6 Model 186"
    assert cpu["logical_cores"] == 16


def test_cpu_inventory_tolerates_a_missing_identifier(monkeypatch) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: True)
    monkeypatch.delenv("PROCESSOR_IDENTIFIER", raising=False)
    monkeypatch.delenv("NUMBER_OF_PROCESSORS", raising=False)
    monkeypatch.setattr(profile_module.os, "cpu_count", lambda: None)

    cpu = profile_module.cpu_inventory()
    assert cpu["name"] == "unknown"
    assert cpu["logical_cores"] is None
    assert cpu["physical_cores"] is None


def test_available_memory_is_measurable_here() -> None:
    value = profile_module.available_memory_bytes()
    assert value is not None and value > 0


def test_available_memory_returns_none_when_the_host_cannot_report(
    monkeypatch,
) -> None:
    monkeypatch.setattr(profile_module, "is_windows", lambda: False)
    monkeypatch.setattr(profile_module.platform, "system", lambda: "Linux")

    def no_sysconf(name):
        raise ValueError(name)

    monkeypatch.setattr(profile_module.os, "sysconf", no_sysconf, raising=False)
    assert profile_module.available_memory_bytes() is None
