"""Opt-in, per-user, per-machine calibrated ASR profiles.

A profile records which *already supported* transcription engine and compute
device were validated on this machine for each automatic language branch
(``ru`` and everything else). It never introduces a new engine: the recorded
provider must be one of the package's existing ``TRANSCRIPTION_PROVIDERS`` and
the recorded device must be one that provider genuinely supports.

Profiles are strictly opt-in. ``asr-profile status`` and ``asr-profile check``
are read-only: they never create directories, write files, download models, or
import a model runtime. Only ``asr-profile save`` writes, and only after an
explicit ``--confirmed``.

Routing precedence is fixed:

1. A reusable VTT is always the transcript source.
2. An explicit provider or language in configuration supersedes any profile.
3. Otherwise, a fresh profile may pin the engine and device for the detected
   branch.

A profile that was calibrated on a GPU fails clearly when that GPU (or its
driver) is no longer present. It is never silently downgraded to CPU.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import TRANSCRIPTION_PROVIDERS
from .paths import atomic_write
from .subprocesses import run_quiet

PROFILE_SCHEMA_VERSION = 1
PROFILE_BRANCHES = ("ru", "other")
PROFILE_MODES = {"off", "auto"}

CPU_DEVICE = "cpu"
CUDA_DEVICE = "cuda"
MPS_DEVICE = "mps"
GPU_DEVICES = {CUDA_DEVICE, MPS_DEVICE}

ENGINE_PACKAGES = (
    "docling",
    "docling-gigaam",
    "torch",
    "mlx-whisper",
    "openai-whisper",
    "whisper-s2t-reborn",
)

# Only devices each already-shipped provider genuinely supports.  This is the
# guard that prevents a profile from naming an unqualified new GPU engine.
_PROVIDER_DEVICES: dict[str, frozenset[str]] = {
    "gigaam": frozenset({CPU_DEVICE, CUDA_DEVICE, MPS_DEVICE}),
    "auto": frozenset({"auto", CPU_DEVICE, CUDA_DEVICE, MPS_DEVICE, "mlx"}),
    "docling-native": frozenset({"auto", CPU_DEVICE, CUDA_DEVICE, MPS_DEVICE}),
    "docling-mlx": frozenset({"mlx"}),
}


class AsrProfileError(ValueError):
    """Raised when a calibrated ASR profile is invalid or unsafe."""


class AsrProfileDeviceError(RuntimeError):
    """Raised when a saved profile's GPU/device is no longer usable.

    This is intentionally not downgraded to CPU: a calibration that was
    validated on a GPU must fail loudly when that GPU disappears.
    """

    code = "asr_profile_device_unavailable"


@dataclass(frozen=True)
class HardwareAdapter:
    """One display adapter reported by the host, regardless of ASR support.

    Reported hardware is deliberately separate from *capability*: a Radeon or
    Intel adapter must be trackable so a changed GPU/driver invalidates a
    profile, even though no shipped ASR path can use it.
    """

    vendor: str | None
    name: str
    driver: str | None = None
    pnp_id: str | None = None
    virtual: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "name": self.name,
            "driver": self.driver,
            "pnp_id": self.pnp_id,
            "virtual": self.virtual,
        }

    @property
    def identity(self) -> str:
        parts = [self.vendor or "", self.name, self.driver or ""]
        return "|".join(parts)


@dataclass(frozen=True)
class GpuInfo:
    """Accelerator information: hardware inventory plus ASR capability.

    `available`/`device` describe what the *shipped* transcription stack can
    actually use (CUDA or Apple MPS). `hardware` lists every real adapter so
    hardware changes are observable for CPU-only calibrations too.
    """

    available: bool
    vendor: str | None = None
    name: str | None = None
    driver: str | None = None
    device: str = CPU_DEVICE
    hardware: tuple[HardwareAdapter, ...] = ()

    def public_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "vendor": self.vendor,
            "name": self.name,
            "driver": self.driver,
            "device": self.device,
            "hardware": [adapter.public_dict() for adapter in self.hardware],
        }


@dataclass(frozen=True)
class ProfileBranch:
    provider: str
    model: str
    device: str
    notes: str | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "device": self.device,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class CalibratedProfile:
    schema_version: int
    machine: dict[str, Any]
    engine: dict[str, str | None]
    gpu: dict[str, Any]
    branches: dict[str, ProfileBranch]
    calibrated_at: str | None = None
    updated_at: str | None = None
    path: Path | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "machine": self.machine,
            "engine": self.engine,
            "gpu": self.gpu,
            "branches": {name: branch.public_dict() for name, branch in self.branches.items()},
            "calibrated_at": self.calibrated_at,
            "updated_at": self.updated_at,
            "path": str(self.path) if self.path else None,
        }


@dataclass(frozen=True)
class ProfileStatus:
    state: str
    mode: str
    path: Path
    reasons: tuple[str, ...] = ()
    branches: dict[str, ProfileBranch] = field(default_factory=dict)
    gpu: GpuInfo = field(default_factory=lambda: GpuInfo(available=False))
    engine: dict[str, str | None] = field(default_factory=dict)
    machine: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def readable(self) -> bool:
        return self.state in {"fresh", "stale"}

    def public_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "mode": self.mode,
            "path": str(self.path),
            "read_only": True,
            "reasons": list(self.reasons),
            "branches": {
                name: branch.public_dict() for name, branch in self.branches.items()
            },
            "gpu": self.gpu.public_dict(),
            "engine": self.engine,
            "machine": self.machine,
            "error": self.error,
        }


@dataclass(frozen=True)
class ProfileApplication:
    """The result of trying to apply a profile to one routing decision."""

    applied: bool
    device: str | None = None
    provider: str | None = None
    model: str | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None

    @property
    def device_unavailable(self) -> bool:
        return self.error is not None


def _hash_identity(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def machine_fingerprint() -> dict[str, Any]:
    """Describe this machine without exposing a raw hostname."""

    processor = (
        os.environ.get("PROCESSOR_IDENTIFIER", "").strip()
        if os.name == "nt"
        else platform.processor().strip()
    )
    node = platform.node().strip()
    return {
        "system": platform.system() or os.name,
        "machine": platform.machine() or "unknown",
        "processor": processor or "unknown",
        "node_sha256": _hash_identity(node) if node else None,
    }


def machine_identity(fingerprint: dict[str, Any] | None = None) -> str:
    value = fingerprint or machine_fingerprint()
    material = "|".join(
        [
            str(value.get("system", "")),
            str(value.get("machine", "")),
            str(value.get("processor", "")),
            str(value.get("node_sha256") or ""),
        ]
    )
    return _hash_identity(material)


def engine_fingerprint() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for package in ENGINE_PACKAGES:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def is_windows() -> bool:
    """Single seam for Windows detection; tests patch this, not `os.name`.

    Patching `os.name` globally also changes how `pathlib` builds paths, which
    breaks on POSIX, so callers must go through this helper.
    """

    return os.name == "nt"


def _nvidia_gpu() -> GpuInfo | None:
    executable = shutil.which("nvidia-smi")
    if executable is None and is_windows():
        system_root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
        candidate = Path(system_root) / "System32/nvidia-smi.exe"
        if candidate.is_file():
            executable = str(candidate)
    if executable is None:
        return None
    try:
        completed = run_quiet(
            [executable, "--query-gpu=name,driver_version", "--format=csv,noheader"],
            timeout=10,
        )
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    line = (completed.stdout or "").strip().splitlines()
    if not line:
        return None
    name, _, driver = line[0].partition(",")
    name = name.strip()
    if not name:
        return None
    return GpuInfo(
        available=True,
        vendor="nvidia",
        name=name,
        driver=driver.strip() or None,
        device=CUDA_DEVICE,
    )


# A display adapter whose name matches these is a virtual/remote/software
# device, not a physical GPU; it must not make hardware look changed.
_VIRTUAL_ADAPTER_MARKERS = (
    "microsoft basic display",
    "remote display",
    "virtual",
    "vmware",
    "virtualbox",
    "hyper-v",
    "citrix",
    "parsec",
    "spacedesk",
    "meta virtual",
    "indirect display",
    "idd",
)
_DRIVER_DLL = re.compile(r"\\\\([^\\]+\.dll)$", re.IGNORECASE)


def _adapter_vendor(name: str, pnp_id: str | None) -> str | None:
    lowered = f"{name} {pnp_id or ''}".casefold()
    if "nvidia" in lowered or (pnp_id or "").upper().startswith("PCI\\VEN_10DE"):
        return "nvidia"
    if "amd" in lowered or "radeon" in lowered or "advanced micro devices" in lowered:
        return "amd"
    if "intel" in lowered:
        return "intel"
    if "apple" in lowered:
        return "apple"
    if (pnp_id or "").upper().startswith("PCI\\VEN_8086"):
        return "intel"
    return None


def _is_virtual_adapter(name: str) -> bool:
    lowered = name.casefold()
    return any(marker in lowered for marker in _VIRTUAL_ADAPTER_MARKERS)


def _windows_adapters_from_cim() -> list[HardwareAdapter]:
    """Read display adapters via CIM, the primary bounded source."""

    try:
        completed = run_quiet(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-CimInstance Win32_VideoController | "
                "Select-Object Name,DriverVersion,PNPDeviceID,Status | "
                "ConvertTo-Json -Compress",
            ],
            timeout=15,
        )
    except (OSError, ValueError):
        return []
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        return []
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return []
    rows = payload if isinstance(payload, list) else [payload]
    adapters: list[HardwareAdapter] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("Name") or "").strip()
        if not name:
            continue
        pnp_id = str(row.get("PNPDeviceID") or "").strip() or None
        driver = str(row.get("DriverVersion") or "").strip() or None
        adapters.append(
            HardwareAdapter(
                vendor=_adapter_vendor(name, pnp_id),
                name=name,
                driver=driver,
                pnp_id=pnp_id,
                virtual=_is_virtual_adapter(name),
            )
        )
    return adapters


def _windows_adapters_from_registry() -> list[HardwareAdapter]:
    """Fallback inventory read straight from the display-adapter registry key.

    Read-only: `winreg` only opens existing keys. It is used when PowerShell is
    unavailable or restricted by policy.
    """

    try:
        import winreg
    except ImportError:
        return []
    # `winreg` is Windows-only, so typeshed exposes it conditionally; bind it to
    # `Any` to keep type-checking portable while the runtime calls stay exact.
    registry: Any = winreg
    path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    adapters: list[HardwareAdapter] = []
    try:
        with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, path) as root:
            index = 0
            while True:
                try:
                    subkey_name = registry.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                if not subkey_name.isdigit():
                    continue
                try:
                    with registry.OpenKey(root, subkey_name) as subkey:
                        name = _registry_value(subkey, registry, "DriverDesc")
                        if not name:
                            continue
                        driver = _registry_value(subkey, registry, "DriverVersion")
                        inf_path = _registry_value(subkey, registry, "InfPath")
                        pnp_id = f"INF\\{inf_path}" if inf_path else None
                        adapters.append(
                            HardwareAdapter(
                                vendor=_adapter_vendor(name, pnp_id),
                                name=name,
                                driver=driver,
                                pnp_id=pnp_id,
                                virtual=_is_virtual_adapter(name),
                            )
                        )
                except OSError:
                    continue
    except OSError:
        return []
    return adapters


def _registry_value(subkey: Any, winreg_module: Any, name: str) -> str | None:
    try:
        value, _ = winreg_module.QueryValueEx(subkey, name)
    except OSError:
        return None
    text = str(value).strip()
    return text or None


def windows_hardware_adapters() -> list[HardwareAdapter]:
    """Return physical display adapters on Windows using bounded local reads.

    CIM is preferred; the registry is a fallback. Virtual and display-only
    adapters are flagged rather than dropped so the caller can filter but the
    record stays honest. Never imports torch and never writes anything.
    """

    if not is_windows():
        return []
    adapters = _windows_adapters_from_cim()
    if not adapters:
        adapters = _windows_adapters_from_registry()
    unique: dict[str, HardwareAdapter] = {}
    for adapter in adapters:
        if adapter.virtual:
            continue
        unique[adapter.identity] = adapter
    return sorted(unique.values(), key=lambda item: item.name.casefold())


def physical_hardware() -> tuple[HardwareAdapter, ...]:
    if is_windows():
        return tuple(windows_hardware_adapters())
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return (
            HardwareAdapter(
                vendor="apple",
                name="Apple Silicon GPU",
                driver=platform.mac_ver()[0] or None,
            ),
        )
    return ()


def detect_gpu() -> GpuInfo:
    """Detect reported hardware and the accelerator the shipped stack supports.

    Read-only and best-effort: it never imports torch, never queries CUDA
    through a Python binding, and downloads nothing. On Windows the hardware
    inventory is always collected (so AMD/Intel changes are observable), while
    `available` remains true only when ``nvidia-smi`` confirms an NVIDIA GPU —
    the single Windows GPU path the shipped providers support. Otherwise the
    documented baseline is CPU.
    """

    hardware = physical_hardware()
    found = _nvidia_gpu()
    if found is not None:
        return replace(found, hardware=hardware)
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return GpuInfo(
            available=True,
            vendor="apple",
            name="Apple Silicon GPU",
            driver=platform.mac_ver()[0] or None,
            device=MPS_DEVICE,
            hardware=hardware,
        )
    return GpuInfo(available=False, hardware=hardware)


def hardware_identity(gpu: GpuInfo | dict[str, Any]) -> list[str]:
    """Stable, order-independent identities of the reported adapters."""

    if isinstance(gpu, GpuInfo):
        entries = gpu.public_dict().get("hardware") or []
    else:
        entries = gpu.get("hardware") or []
    identities: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("virtual"):
            continue
        identities.append(
            "|".join(
                [
                    str(entry.get("vendor") or ""),
                    str(entry.get("name") or ""),
                    str(entry.get("driver") or ""),
                ]
            )
        )
    return sorted(identities)


def default_profile_dir() -> Path:
    override = os.environ.get("MEDIA_IMPORT_ASR_PROFILE_DIR", "").strip()
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override))).resolve()
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData/Local"
        return root / "media-import" / "asr-profiles"
    if platform.system() == "Darwin":
        return Path.home() / "Library/Application Support/media-import/asr-profiles"
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if base else Path.home() / ".config"
    return root / "media-import" / "asr-profiles"


def profile_path(directory: Path | None = None) -> Path:
    """Return this machine's profile file inside `directory`."""

    root = directory if directory is not None else default_profile_dir()
    return root / f"{machine_identity()}.json"


def _parse_branch(name: str, value: object) -> ProfileBranch:
    if not isinstance(value, dict):
        raise AsrProfileError(f"branch {name!r} must be a JSON object")
    provider = str(value.get("provider", "")).strip().casefold()
    model = str(value.get("model", "")).strip()
    device = str(value.get("device", CPU_DEVICE)).strip().casefold() or CPU_DEVICE
    if provider not in TRANSCRIPTION_PROVIDERS:
        raise AsrProfileError(f"branch {name!r} has an unsupported provider: {provider}")
    if not model:
        raise AsrProfileError(f"branch {name!r} must record a model")
    validate_branch_engine(name, provider, device)
    notes = value.get("notes")
    return ProfileBranch(
        provider=provider,
        model=model,
        device=device,
        notes=str(notes) if notes else None,
    )


def validate_branch_engine(branch: str, provider: str, device: str) -> None:
    """Reject engines or devices the package does not already support."""

    if branch not in PROFILE_BRANCHES:
        raise AsrProfileError(f"unsupported profile branch: {branch}")
    if provider in {"existing", "off"}:
        raise AsrProfileError(
            f"provider {provider!r} cannot be calibrated for ASR; "
            "it does not run a transcription engine"
        )
    allowed = _PROVIDER_DEVICES.get(provider)
    if allowed is None:
        raise AsrProfileError(
            f"provider {provider!r} is not a calibrated ASR engine; "
            f"choose one of {sorted(_PROVIDER_DEVICES)}"
        )
    if device not in allowed:
        raise AsrProfileError(
            f"provider {provider!r} does not support device {device!r}; "
            f"supported: {sorted(allowed)}"
        )
    if device == "mlx" and not (
        platform.system() == "Darwin" and platform.machine() == "arm64"
    ):
        raise AsrProfileError("device 'mlx' requires Apple Silicon macOS")
    if branch == "other" and provider == "gigaam":
        raise AsrProfileError(
            "the 'other' branch cannot use gigaam; gigaam transcribes Russian only"
        )


def load_profile(path: Path) -> CalibratedProfile:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AsrProfileError(f"Cannot read ASR profile {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AsrProfileError(f"ASR profile is not valid JSON {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise AsrProfileError("ASR profile must contain a JSON object")
    schema = payload.get("schema_version")
    if schema != PROFILE_SCHEMA_VERSION:
        raise AsrProfileError(
            f"Unsupported ASR profile schema {schema!r}; expected {PROFILE_SCHEMA_VERSION}"
        )
    raw_branches = payload.get("branches")
    if not isinstance(raw_branches, dict) or not raw_branches:
        raise AsrProfileError("ASR profile must define at least one branch")
    unknown = set(raw_branches) - set(PROFILE_BRANCHES)
    if unknown:
        raise AsrProfileError(f"Unsupported ASR profile branches: {sorted(unknown)}")
    branches = {name: _parse_branch(name, value) for name, value in raw_branches.items()}
    machine = payload.get("machine")
    engine = payload.get("engine")
    gpu = payload.get("gpu")
    if not isinstance(machine, dict):
        raise AsrProfileError("ASR profile must record the calibrated machine")
    if not isinstance(engine, dict):
        raise AsrProfileError("ASR profile must record calibrated engine versions")
    if not isinstance(gpu, dict):
        raise AsrProfileError("ASR profile must record GPU availability")
    return CalibratedProfile(
        schema_version=PROFILE_SCHEMA_VERSION,
        machine=machine,
        engine={str(key): (str(value) if value is not None else None)
                for key, value in engine.items()},
        gpu=gpu,
        branches=branches,
        calibrated_at=(
            str(payload["calibrated_at"]) if payload.get("calibrated_at") else None
        ),
        updated_at=str(payload["updated_at"]) if payload.get("updated_at") else None,
        path=path,
    )


def build_profile(
    branches: dict[str, ProfileBranch],
    *,
    gpu: GpuInfo | None = None,
    engine: dict[str, str | None] | None = None,
    machine: dict[str, Any] | None = None,
    calibrated_at: str | None = None,
) -> CalibratedProfile:
    if not branches:
        raise AsrProfileError("A calibrated profile must define at least one branch")
    for name, branch in branches.items():
        validate_branch_engine(name, branch.provider, branch.device)
    now = datetime.now(UTC).isoformat()
    return CalibratedProfile(
        schema_version=PROFILE_SCHEMA_VERSION,
        machine=machine or machine_fingerprint(),
        engine=engine if engine is not None else engine_fingerprint(),
        gpu=(gpu or detect_gpu()).public_dict(),
        branches=branches,
        calibrated_at=calibrated_at or now,
        updated_at=now,
    )


def save_profile(
    directory: Path | None,
    profile: CalibratedProfile,
    *,
    confirmed: bool,
) -> Path:
    """Write the profile after explicit opt-in. The only writing entry point."""

    if not confirmed:
        raise AsrProfileError(
            "Saving a calibrated ASR profile requires explicit confirmation"
        )
    destination = profile_path(directory)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": profile.schema_version,
        "machine": profile.machine,
        "engine": profile.engine,
        "gpu": profile.gpu,
        "branches": {
            name: branch.public_dict() for name, branch in profile.branches.items()
        },
        "calibrated_at": profile.calibrated_at,
        "updated_at": profile.updated_at,
    }
    atomic_write(
        destination,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        [destination.parent],
    )
    return destination


def clear_profile(directory: Path | None, *, confirmed: bool) -> Path:
    """Remove this machine's profile. Destructive, so it requires confirmation."""

    if not confirmed:
        raise AsrProfileError("Removing an ASR profile requires explicit confirmation")
    destination = profile_path(directory)
    destination.unlink(missing_ok=True)
    return destination


def _staleness_reasons(
    profile: CalibratedProfile, current_gpu: GpuInfo, current_engine: dict[str, str | None]
) -> list[str]:
    reasons: list[str] = []
    recorded_system = profile.machine.get("system")
    system_changed = bool(recorded_system) and recorded_system != platform.system()
    identity_changed = machine_identity(profile.machine) != machine_identity()
    if system_changed or identity_changed:
        reasons.append("machine-changed")
    for package, expected in profile.engine.items():
        actual = current_engine.get(package)
        if expected != actual:
            reasons.append(f"engine-changed:{package}")
    recorded_gpu = profile.gpu or {}
    if recorded_gpu.get("available") and not current_gpu.available:
        reasons.append("gpu-unavailable")
    elif recorded_gpu.get("available") and current_gpu.available:
        if (
            recorded_gpu.get("driver")
            and current_gpu.driver
            and recorded_gpu["driver"] != current_gpu.driver
        ):
            reasons.append("gpu-driver-changed")
        if (
            recorded_gpu.get("name")
            and current_gpu.name
            and recorded_gpu["name"] != current_gpu.name
        ):
            reasons.append("gpu-changed")
        if recorded_gpu.get("device") and recorded_gpu["device"] != current_gpu.device:
            reasons.append("gpu-device-changed")
    # Reported hardware is tracked independently of ASR capability: swapping a
    # Radeon or Intel adapter, or updating its driver, must invalidate a
    # calibration even when the calibrated device is CPU.
    recorded_hardware = hardware_identity(recorded_gpu)
    current_hardware = hardware_identity(current_gpu)
    if recorded_hardware and recorded_hardware != current_hardware:
        removed = sorted(set(recorded_hardware) - set(current_hardware))
        added = sorted(set(current_hardware) - set(recorded_hardware))
        if removed and added:
            reasons.append("gpu-hardware-replaced")
        elif added:
            reasons.append("gpu-hardware-added")
        else:
            reasons.append("gpu-hardware-removed")
    elif current_hardware and not recorded_hardware and not recorded_gpu.get("available"):
        # A profile saved before hardware inventory existed, or on a host where
        # it was unavailable, now sees adapters: record it as new information
        # rather than silently trusting it.
        reasons.append("gpu-hardware-unrecorded")
    return reasons


def profile_status(mode: str, directory: Path | None = None) -> ProfileStatus:
    """Read-only profile state. Never creates directories or writes files."""

    path = profile_path(directory)
    if mode not in PROFILE_MODES:
        return ProfileStatus(
            state="invalid",
            mode=mode,
            path=path,
            error=f"Unsupported asr_profile mode: {mode}",
        )
    if mode == "off":
        return ProfileStatus(state="disabled", mode=mode, path=path)
    if not path.is_file():
        return ProfileStatus(state="missing", mode=mode, path=path)
    current_gpu = detect_gpu()
    current_engine = engine_fingerprint()
    try:
        profile = load_profile(path)
    except AsrProfileError as exc:
        return ProfileStatus(
            state="invalid",
            mode=mode,
            path=path,
            gpu=current_gpu,
            engine=current_engine,
            error=str(exc),
        )
    reasons = tuple(_staleness_reasons(profile, current_gpu, current_engine))
    return ProfileStatus(
        state="stale" if reasons else "fresh",
        mode=mode,
        path=path,
        reasons=reasons,
        branches=profile.branches,
        gpu=current_gpu,
        engine=current_engine,
        machine=profile.machine,
    )


def branch_for(detected_language: str | None, *, russian_confident: bool) -> str:
    if russian_confident and detected_language == "ru":
        return "ru"
    return "other"


def apply_profile(
    branch: str,
    *,
    mode: str = "auto",
    directory: Path | None = None,
    status: ProfileStatus | None = None,
) -> ProfileApplication:
    """Return the engine/device a fresh profile pins for one branch.

    Explicit configuration is handled by the caller before this function runs,
    so an application here only ever refines an automatic route.
    """

    if mode != "auto":
        return ProfileApplication(applied=False)
    state = status or profile_status(mode, directory)
    if state.state in {"disabled", "missing"}:
        # No profile was ever saved: standard routing, no noise. Saving a profile
        # is the opt-in act, so reruns pick it up without an environment variable.
        return ProfileApplication(applied=False)
    if state.state == "invalid":
        return ProfileApplication(
            applied=False,
            warnings=(
                f"asr_profile=auto but the calibrated profile is invalid "
                f"({state.error}); using default routing.",
            ),
        )
    selected = state.branches.get(branch)
    if selected is None:
        return ProfileApplication(applied=False)
    if state.state == "stale":
        gpu_failure = any(
            reason in {"gpu-unavailable", "gpu-device-changed"}
            or reason.startswith("gpu-")
            for reason in state.reasons
        )
        if gpu_failure and selected.device in GPU_DEVICES:
            recorded = state.gpu.public_dict()
            return ProfileApplication(
                applied=False,
                error=(
                    "The calibrated ASR profile for this branch requires "
                    f"{selected.device!r}, but the machine's GPU or driver no longer "
                    f"matches the calibrated device (reasons: {', '.join(state.reasons)}; "
                    f"recorded driver: {recorded.get('driver') or 'unknown'}, "
                    f"current: {state.gpu.driver or 'none'}). Refusing to fall back to "
                    "CPU silently. Re-run calibration or set asr_profile=off."
                ),
            )
        return ProfileApplication(
            applied=False,
            warnings=(
                "Calibrated ASR profile is stale ("
                + ", ".join(state.reasons)
                + "); using default routing instead of an invalid calibration.",
            ),
        )
    if selected.device in GPU_DEVICES and not state.gpu.available:
        return ProfileApplication(
            applied=False,
            error=(
                f"The calibrated ASR profile requires {selected.device!r}, but no such "
                "GPU is available on this machine. Refusing to fall back to CPU "
                "silently; re-run calibration or set asr_profile=off."
            ),
        )
    return ProfileApplication(
        applied=True,
        device=selected.device,
        provider=selected.provider,
        model=selected.model,
    )


def status_report(mode: str, directory: Path | None = None) -> dict[str, Any]:
    """Structured, read-only report for ``asr-profile status`` and ``check``."""

    status = profile_status(mode, directory)
    # `profile_status` only inspects hardware when a profile exists, so a host
    # with no profile yet must still report its live capability for the baseline.
    live_gpu = (
        status.gpu
        if (status.gpu.hardware or status.gpu.available)
        else detect_gpu()
    )
    # `device_baseline` is the documented default route, not the best available
    # capability. Windows always starts from CPU even when an NVIDIA GPU exists;
    # `asr_capability` below reports what the installed stack could use.
    baseline = CPU_DEVICE if is_windows() else live_gpu.device
    reported = live_gpu.public_dict()
    # Hardware inventory is reported even with no saved profile, so a user can
    # see what the host reports before calibrating. `asr_capability` stays
    # separate: presence of an adapter does not mean the ASR stack can use it.
    hardware_adapters = reported.get("hardware") or [
        adapter.public_dict() for adapter in physical_hardware()
    ]
    capability = reported
    return {
        "profile": status.public_dict(),
        "device_baseline": baseline,
        "hardware": {
            "adapters": hardware_adapters,
            "cpu": cpu_inventory(),
            "available_memory_bytes": available_memory_bytes(),
            "engines": engine_inventory(),
            "asr_capability": {
                "available": capability.get("available", False),
                "device": capability.get("device", CPU_DEVICE),
                "vendor": capability.get("vendor"),
            },
        },
        "platform": {
            "system": platform.system() or os.name,
            "machine": platform.machine() or "unknown",
            "python": platform.python_version(),
            "executable": sys.executable,
        },
        "read_only": True,
    }


def validate_selected_device(device: str) -> None:
    """Execution-time check that the selected device really exists.

    Hardware inventory (nvidia-smi, CIM) proves a GPU is *present*; it does not
    prove the installed Python stack can use it. A CPU-only torch wheel reports
    no CUDA devices, so a saved CUDA calibration must fail here instead of
    quietly transcribing on CPU. This is called immediately before conversion,
    not from `status`/`check`, which stay model-free.
    """

    if device not in GPU_DEVICES:
        return
    if device == CUDA_DEVICE:
        try:
            import torch  # noqa: PLC0415 - deliberately deferred
        except ImportError as exc:
            raise AsrProfileDeviceError(
                "The calibrated ASR profile selects CUDA, but PyTorch is not "
                "installed. Refusing to fall back to CPU silently."
            ) from exc
        try:
            available = bool(torch.cuda.is_available())
            count = int(torch.cuda.device_count()) if available else 0
        except Exception as exc:  # torch raises backend-specific errors
            raise AsrProfileDeviceError(
                f"The calibrated ASR profile selects CUDA, but the CUDA runtime "
                f"could not be queried ({exc}). Refusing to fall back to CPU silently."
            ) from exc
        if not available or count < 1:
            raise AsrProfileDeviceError(
                "The calibrated ASR profile selects CUDA, but this Python "
                "environment exposes no usable CUDA device (a CPU-only PyTorch "
                "wheel can report a GPU in hardware inventory while torch.cuda "
                "stays unavailable). Refusing to fall back to CPU silently; "
                "install a CUDA-enabled build, re-run calibration, or set "
                "asr_profile=off."
            )
    elif device == MPS_DEVICE:
        if not (platform.system() == "Darwin" and platform.machine() == "arm64"):
            raise AsrProfileDeviceError(
                "The calibrated ASR profile selects MPS, but this machine is not "
                "Apple Silicon. Refusing to fall back to CPU silently."
            )


def _macos_cpu_name() -> str | None:
    """Read the marketing CPU name with one bounded local syscall."""

    try:
        completed = run_quiet(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=5)
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    name = (completed.stdout or "").strip()
    return name or None


def _linux_cpu_name() -> str | None:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key.strip() in {"model name", "Model", "Hardware"}:
            name = value.strip()
            if name:
                return name
    return None


def cpu_inventory() -> dict[str, Any]:
    """Report the local CPU without importing a model runtime.

    Read-only and bounded: environment/stdlib reads plus, on macOS, one
    ``sysctl`` call. Physical-core counts are left ``None`` when the platform
    does not expose them cheaply, rather than guessed.
    """

    name: str | None
    processors = ""
    if is_windows():
        name = os.environ.get("PROCESSOR_IDENTIFIER", "").strip() or None
        processors = os.environ.get("NUMBER_OF_PROCESSORS", "").strip()
    else:
        if platform.system() == "Darwin":
            name = _macos_cpu_name()
        elif platform.system() == "Linux":
            name = _linux_cpu_name()
        else:
            name = None
        name = name or platform.processor().strip() or None
    logical = os.cpu_count()
    if logical is None and processors.isdigit():
        logical = int(processors)
    return {
        "name": name or "unknown",
        "logical_cores": logical,
        "physical_cores": None,
        "machine": platform.machine() or "unknown",
    }


def _windows_available_memory() -> int | None:
    """Available physical memory via the Win32 API, without an extra package."""

    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        ok = kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except (AttributeError, OSError):
        return None
    if not ok:
        return None
    return int(status.ullAvailPhys)


def _posix_available_memory() -> int | None:
    if platform.system() == "Darwin":
        return _macos_available_memory()
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_AVPHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None
    if not isinstance(page_size, int) or not isinstance(pages, int):
        return None
    if page_size <= 0 or pages <= 0:
        return None
    return page_size * pages


def _macos_available_memory() -> int | None:
    """Free + inactive pages from one bounded `vm_stat` read.

    macOS has no ``SC_AVPHYS_PAGES``; ``vm_stat`` is the local, dependency-free
    source the OS itself exposes.
    """

    try:
        completed = run_quiet(["vm_stat"], timeout=5)
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    page_size = 4096
    pages: int | None = None
    for line in (completed.stdout or "").splitlines():
        label, _, value = line.partition(":")
        if label.strip() == "page size of":
            digits = re.search(r"(\d+)", value)
            if digits:
                page_size = int(digits.group(1))
        elif label.strip() in {"Pages free", "Pages inactive"}:
            digits = re.search(r"(\d+)", value)
            if digits:
                pages = (pages or 0) + int(digits.group(1))
    if pages is None or page_size <= 0:
        return None
    return pages * page_size


def available_memory_bytes() -> int | None:
    """Locally measurable available RAM, or ``None`` when the host cannot say.

    Read-only: a single Win32 memory query or ``os.sysconf``. No package, model,
    or network import is involved.
    """

    return _windows_available_memory() if is_windows() else _posix_available_memory()


def engine_inventory() -> dict[str, Any]:
    """Report installed engine packages and the device the shipped stack can use.

    ``packages`` comes from package metadata only (``importlib.metadata``), so it
    stays cheap and never imports the runtime. ``asr_device`` / ``gpu_available``
    state capability: presence of a package does not mean this machine can
    accelerate it.
    """

    versions = engine_fingerprint()
    capability = detect_gpu()
    return {
        "packages": [
            {"package": package, "version": versions.get(package)}
            for package in ENGINE_PACKAGES
        ],
        "asr_device": capability.device if capability.available else CPU_DEVICE,
        "gpu_available": capability.available,
    }
