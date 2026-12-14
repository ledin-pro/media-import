from __future__ import annotations

import gc
import hashlib
import mimetypes
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

from .asr_profile import validate_selected_device
from .config import Config


class DoclingMediaError(RuntimeError):
    """Raised when Docling cannot convert a media source."""


_MEDIA_CONVERTERS: dict[tuple[object, ...], Any] = {}
_MAX_MEDIA_CONVERTERS = 4


def _prepare_huggingface_cache(config: Config) -> None:
    if config.huggingface_cache_dir is None:
        return
    home = config.huggingface_cache_dir
    hub = home / "hub"
    hub.mkdir(parents=True, exist_ok=True)
    os.environ["HF_HOME"] = str(home)
    os.environ["HF_HUB_CACHE"] = str(hub)
    try:
        import huggingface_hub.constants as constants
    except ImportError:
        return
    constants.HF_HOME = str(home)
    constants.HF_HUB_CACHE = str(hub)


def _asr_options(config: Config) -> Any:
    from docling.datamodel import asr_model_specs

    preset_name = config.transcription_model.upper().replace("-", "_")
    aliases = {
        "LARGE_V3_TURBO": "WHISPER_TURBO",
        "WHISPER_LARGE_V3_TURBO": "WHISPER_TURBO",
    }
    preset_name = aliases.get(preset_name, preset_name)
    if not preset_name.startswith("WHISPER_"):
        preset_name = f"WHISPER_{preset_name}"
    if config.transcription_provider == "docling-mlx":
        preset_name = f"{preset_name.removesuffix('_MLX').removesuffix('_NATIVE')}_MLX"
    elif config.transcription_provider == "docling-native":
        preset_name = f"{preset_name.removesuffix('_MLX').removesuffix('_NATIVE')}_NATIVE"
    try:
        options = deepcopy(getattr(asr_model_specs, preset_name))
    except AttributeError as exc:
        raise DoclingMediaError(f"Unknown Docling ASR preset: {preset_name}") from exc
    language = config.transcription_language
    if language and language != "auto" and hasattr(options, "language"):
        options.language = language
    return options


def _accelerator(config: Config) -> Any:
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions

    device = config.docling_device.casefold()
    if device == "auto":
        return AcceleratorOptions()
    try:
        return AcceleratorOptions(device=AcceleratorDevice(device))
    except ValueError:
        return AcceleratorOptions(device=device)


def _converter_key(config: Config, extension: str, sample_frames: bool) -> tuple[object, ...]:
    return (
        extension.casefold() in {".avi", ".mkv", ".mov", ".mp4", ".webm"},
        sample_frames,
        config.transcription_model,
        config.transcription_provider,
        config.transcription_language,
        config.transcription_timeout_seconds,
        config.docling_device,
        str(config.docling_artifacts_path or ""),
        str(config.huggingface_cache_dir or ""),
    )


def _build_media_converter(config: Config, extension: str, sample_frames: bool) -> Any:
    from docling.datamodel.base_models import InputFormat
    from docling.document_converter import DocumentConverter
    from docling.utils.video_frame_sampling import VideoFrameSamplingMode

    common = {
        "document_timeout": float(config.transcription_timeout_seconds),
        "accelerator_options": _accelerator(config),
        "artifacts_path": config.docling_artifacts_path,
    }
    video_extensions = {".avi", ".mkv", ".mov", ".mp4", ".webm"}
    generate_frames = sample_frames and config.frame_mode != "none"
    if config.transcription_provider == "gigaam":
        try:
            from docling_gigaam import GigaAmOptions, audio_format_option, video_format_option
        except ImportError as exc:
            raise DoclingMediaError(
                "The gigaam provider requires docling-gigaam>=0.1,<0.2"
            ) from exc

        language = config.transcription_language.casefold()
        options = GigaAmOptions(
            model_name=config.transcription_model,
            language="ru" if language != "auto" else "auto",
            device=config.docling_device,
        )
        if extension.casefold() in video_extensions:
            format_option = video_format_option(
                options,
                frame_sampling_mode=VideoFrameSamplingMode.SCENE_CHANGE,
                cuts_per_minute=2.0,
                max_sampled_frames=40,
                generate_frame_images=generate_frames,
                enable_diarization=False,
                **common,
            )
            return DocumentConverter(format_options={InputFormat.VIDEO: format_option})
        format_option = audio_format_option(options, **common)
        return DocumentConverter(format_options={InputFormat.AUDIO: format_option})

    from docling.datamodel.pipeline_options import AsrPipelineOptions, VideoPipelineOptions
    from docling.document_converter import AudioFormatOption, VideoFormatOption
    from docling.pipeline.asr_pipeline import AsrPipeline

    asr_options = _asr_options(config)
    if extension.casefold() in video_extensions:
        pipeline_options = VideoPipelineOptions(
            frame_sampling_mode=VideoFrameSamplingMode.SCENE_CHANGE,
            cuts_per_minute=2.0,
            max_sampled_frames=40,
            generate_frame_images=generate_frames,
            enable_diarization=False,
            asr_options=asr_options,
            **common,
        )
        converter = DocumentConverter(
            format_options={InputFormat.VIDEO: VideoFormatOption(pipeline_options=pipeline_options)}
        )
    else:
        pipeline_options = AsrPipelineOptions(asr_options=asr_options, **common)
        converter = DocumentConverter(
            format_options={
                InputFormat.AUDIO: AudioFormatOption(
                    pipeline_cls=AsrPipeline,
                    pipeline_options=pipeline_options,
                )
            }
        )
    return converter


def _get_media_converter(config: Config, extension: str, sample_frames: bool) -> Any:
    key = _converter_key(config, extension, sample_frames)
    converter = _MEDIA_CONVERTERS.get(key)
    if converter is None:
        _prepare_huggingface_cache(config)
        if len(_MEDIA_CONVERTERS) >= _MAX_MEDIA_CONVERTERS:
            _MEDIA_CONVERTERS.pop(next(iter(_MEDIA_CONVERTERS)))
        converter = _build_media_converter(config, extension, sample_frames)
        _MEDIA_CONVERTERS[key] = converter
    return converter


def release_media_memory() -> None:
    """Release temporary Python and accelerator allocations between items."""
    gc.collect()
    try:
        import mlx.core as mx

        mx.clear_cache()
    except (ImportError, AttributeError):
        pass


class MediaConversionResult:
    """Minimal stand-in for Docling's ConversionResult for the frames stage."""

    def __init__(self, document: Any, *, status: str = "success", errors: list[str] | None = None):
        self.document = document
        self.status = status
        self.errors = list(errors or [])


def _document_origin(source: Path | str, extension: str) -> Any:
    from docling_core.types.doc import DocumentOrigin

    path = Path(source)
    name = path.name or f"media{extension}"
    mimetype = mimetypes.guess_type(name)[0] or "video/mp4"
    binary_hash = 0
    if path.is_file():
        digest = hashlib.sha256(path.read_bytes()).digest()
        binary_hash = int.from_bytes(digest[:8], "big")
    return DocumentOrigin(mimetype=mimetype, binary_hash=binary_hash, filename=name)


def convert_frames(source: Path | str, config: Config, extension: str) -> Any:
    """Sample video frames and build a document without touching ASR.

    A frames-only run must never instantiate the ASR model, so this bypasses
    Docling's ``VideoPipeline`` (whose constructor always builds the transcriber)
    and uses the public frame sampler directly.
    """

    from docling.utils.video_frame_sampling import (
        SimpleSceneChangeFrameSampler,
    )
    from docling_core.types.doc import (
        ContentLayer,
        DoclingDocument,
        ImageRef,
        TrackSource,
    )

    if config.frame_mode == "none":
        document = DoclingDocument(
            name=Path(source).stem or "video", origin=_document_origin(source, extension)
        )
        return MediaConversionResult(document)

    sampler = SimpleSceneChangeFrameSampler(
        cuts_per_minute=2.0,
        max_frames=40,
    )
    try:
        frames = sampler.sample(Path(source))
    except Exception as exc:  # frame sampling exposes ffmpeg-backed errors
        raise DoclingMediaError(f"Video frame sampling failed: {exc}") from exc

    document = DoclingDocument(
        name=Path(source).stem or "video", origin=_document_origin(source, extension)
    )
    errors: list[str] = []
    for frame in frames:
        try:
            document.add_picture(
                image=ImageRef.from_pil(frame.image, dpi=72),
                content_layer=ContentLayer.BODY,
                source=TrackSource(
                    start_time=frame.timestamp,
                    end_time=frame.timestamp + 0.001,
                    identifier=(
                        f"scene:{frame.scene_id}" if frame.scene_id is not None else None
                    ),
                ),
            )
        except Exception as exc:  # defensive, mirrors Docling's own handling
            errors.append(f"Failed to add frame at {frame.timestamp:.3f}s: {exc}")
    status = "failure" if not document.pictures and errors else "success"
    return MediaConversionResult(document, status=status, errors=errors)


def convert_media(
    source: Path | str, config: Config, extension: str, *, sample_frames: bool = True
) -> Any:
    # Validate the selected accelerator immediately before touching a model.
    # A saved CUDA calibration on a CPU-only torch wheel must fail here rather
    # than transcribe silently on CPU.
    validate_selected_device(config.docling_device)
    converter = _get_media_converter(config, extension, sample_frames)
    try:
        result = converter.convert(source)
    except Exception as exc:  # Docling exposes backend-specific exceptions.
        raise DoclingMediaError(f"Docling media conversion failed: {exc}") from exc
    if result.document is None:
        raise DoclingMediaError("Docling returned no document")
    return result
