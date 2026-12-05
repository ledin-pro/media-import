#!/usr/bin/env python3
"""Standalone, privacy-preserving ASR benchmark runner for media-import.

The runner invokes ``media-import import`` as an isolated subprocess for each
candidate and repetition.  It uses a fresh output directory and conversion cache
for every run, a shared prewarmed model cache, and a bounded timeout.  Only
redacted numeric measurements and safe candidate configuration are emitted.

It intentionally uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCRIPT_VERSION = "1.0.0"
DEFAULT_REPETITIONS = 3
DEFAULT_TIMEOUT_SECONDS = 1800.0
DEFAULT_MIN_TRANSCRIPT_WORDS = 1
DEFAULT_MIN_WALL_REDUCTION_PCT = 20.0
DEFAULT_MAX_WER_DEGRADATION_PP = 2.0
DEFAULT_PROBE_TIMEOUT_SECONDS = 30.0
TIMESTAMP_SKEW_SECONDS = 120.0
MAX_WER_TOKENS = 200_000

CANDIDATE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
LANGUAGE_TOKEN = re.compile(r"^[A-Za-z][A-Za-z-]{1,15}$")
INTEGER_TOKEN = re.compile(r"^[1-9][0-9]{0,6}$")

ALLOWED_ARGUMENTS: dict[str, set[str] | None] = {
    "--transcription-provider": {
        "auto",
        "existing",
        "docling-mlx",
        "docling-native",
        "gigaam",
        "off",
    },
    "--transcription-policy": {"prefer-existing", "missing", "force"},
    "--frame-mode": {"none", "text", "text-and-images", "images"},
    "--language": None,
}

ALLOWED_ENVIRONMENT: dict[str, set[str] | None] = {
    "MEDIA_IMPORT_TRANSCRIPTION_PROVIDER": {
        "auto",
        "existing",
        "docling-mlx",
        "docling-native",
        "gigaam",
        "off",
    },
    "MEDIA_IMPORT_TRANSCRIPTION_MODEL": None,
    "MEDIA_IMPORT_DOCLING_DEVICE": None,
    "MEDIA_IMPORT_TRANSCRIPTION_LANGUAGE": None,
    "MEDIA_IMPORT_TRANSCRIPTION_TIMEOUT_SECONDS": None,
    "MEDIA_IMPORT_LANGUAGE": None,
}

SENSITIVE_ENVIRONMENT = re.compile(
    r"(?:API[_-]?KEY|ACCESS[_-]?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)",
    re.IGNORECASE,
)
FRONTMATTER = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
HEADING_LINE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+.*$")
VISIBLE_TIME = re.compile(r"\[time:\s*[^\]]*\]", re.IGNORECASE)
WIKILINK = re.compile(r"\[\[[^\]]*\]\]")
MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
HTML_TAG = re.compile(r"<[^>]+>")
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)


class BenchmarkError(ValueError):
    """Raised for invalid benchmark configuration."""


@dataclass(frozen=True)
class Candidate:
    name: str
    args: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()

    def env_dict(self) -> dict[str, str]:
        return dict(self.environment)


@dataclass
class ProcessOutcome:
    returncode: int | None
    timed_out: bool
    wall_seconds: float
    cleanup: str | None


@dataclass
class Verification:
    valid: bool
    reasons: list[str]
    checks: dict[str, bool]
    transcript: str
    transcript_words: int
    timed_events: int
    max_track_end: float | None


@dataclass
class RunMeasurement:
    index: int
    status: str
    exit_code: int | None
    timed_out: bool
    wall_seconds: float
    media_seconds: float | None
    media_minutes_per_minute: float | None
    wall_seconds_per_media_minute: float | None
    transcript_words: int
    transcript_chars: int
    wer: float | None
    valid: bool
    checks: dict[str, bool]
    failure_reasons: list[str]
    model_cache: str
    timeout_cleanup: str | None
    timed_events: int
    transcript: str = field(default="", repr=False)


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _round(value: float | None, digits: int) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def normalize_words(text: str) -> list[str]:
    """Return normalized word tokens using one shared reference/hypothesis path."""

    text = FRONTMATTER.sub("", text, count=1)
    text = HEADING_LINE.sub("", text)
    text = VISIBLE_TIME.sub(" ", text)
    text = WIKILINK.sub(" ", text)
    text = MARKDOWN_IMAGE.sub(" ", text)
    text = MARKDOWN_LINK.sub(r"\1", text)
    text = HTML_TAG.sub(" ", text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = unicodedata.normalize("NFKC", text).casefold()
    return WORD.findall(text)


def _distance(left: Sequence[str], right: Sequence[str]) -> int:
    """Levenshtein distance with Myers' bit-vector algorithm."""

    if not left:
        return len(right)
    if not right:
        return len(left)
    if len(left) > len(right):
        left, right = right, left
    size = len(left)
    masks: dict[str, int] = {}
    for index, token in enumerate(left):
        masks[token] = masks.get(token, 0) | (1 << index)
    mask = (1 << size) - 1
    positive = mask
    negative = 0
    score = size
    last = 1 << (size - 1)
    for token in right:
        equal = masks.get(token, 0)
        combined = equal | negative
        vertical = (((equal & positive) + positive) ^ positive) | equal
        positive_horizontal = negative | ~(vertical | positive)
        negative_horizontal = positive & vertical
        if positive_horizontal & last:
            score += 1
        elif negative_horizontal & last:
            score -= 1
        positive_horizontal = ((positive_horizontal << 1) | 1) & mask
        negative_horizontal = (negative_horizontal << 1) & mask
        positive = (negative_horizontal | ~(combined | positive_horizontal)) & mask
        negative = positive_horizontal & combined
    return score


def word_error_rate(reference: Sequence[str], hypothesis: Sequence[str]) -> dict[str, Any] | None:
    """Return WER details, or ``None`` when scoring is not possible."""

    if not reference:
        return None
    if max(len(reference), len(hypothesis)) > MAX_WER_TOKENS:
        return None
    distance = _distance(reference, hypothesis)
    return {
        "wer": distance / len(reference),
        "edit_distance": distance,
        "reference_words": len(reference),
        "hypothesis_words": len(hypothesis),
    }


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def verify_run(
    output_root: Path,
    *,
    run_start: float,
    run_end: float,
    min_transcript_words: int,
    duration_seconds: float | None,
) -> Verification:
    """Validate generated manifest, output, timestamps, and transcript."""

    reasons: list[str] = []
    checks: dict[str, bool] = {
        "manifest_present": False,
        "manifest_schema": False,
        "manifest_timestamps": False,
        "media_item_complete": False,
        "output_present": False,
        "output_frontmatter": False,
        "event_timestamps": False,
        "transcript_nonempty": False,
    }
    manifest_path = output_root / "manifest.json"
    if not manifest_path.is_file():
        return Verification(
            False,
            ["missing_manifest"],
            checks,
            "",
            0,
            0,
            None,
        )
    checks["manifest_present"] = True
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Verification(False, ["unreadable_manifest"], checks, "", 0, 0, None)
    if not isinstance(manifest, dict):
        return Verification(False, ["invalid_manifest"], checks, "", 0, 0, None)
    if manifest.get("schema_version") != 1:
        reasons.append("unsupported_manifest_schema")
    else:
        checks["manifest_schema"] = True

    created = _parse_timestamp(manifest.get("created_at"))
    updated = _parse_timestamp(manifest.get("updated_at"))
    if created is None or updated is None:
        reasons.append("invalid_manifest_timestamps")
    elif updated < created:
        reasons.append("nonmonotonic_manifest_timestamps")
    elif (
        created.timestamp() < run_start - TIMESTAMP_SKEW_SECONDS
        or updated.timestamp() > run_end + TIMESTAMP_SKEW_SECONDS
    ):
        reasons.append("manifest_timestamps_outside_run")
    else:
        checks["manifest_timestamps"] = True

    items = manifest.get("items")
    if not isinstance(items, list):
        items = []
    media_items = [
        item for item in items if isinstance(item, dict) and item.get("kind") == "media"
    ]
    if len(media_items) != 1:
        reasons.append(
            "missing_media_item" if not media_items else "multiple_media_items"
        )
        item: dict[str, Any] = {}
    else:
        item = media_items[0]

    if item:
        if item.get("status") == "complete" and item.get("output_path"):
            checks["media_item_complete"] = True
        elif item.get("status") != "complete":
            reasons.append(f"item_status_{str(item.get('status', 'unknown'))}")

    transcript = ""
    output_path: Path | None = None
    if checks["media_item_complete"]:
        raw_output = str(item.get("output_path", ""))
        candidate_path = (output_root / raw_output).resolve()
        try:
            candidate_path.relative_to(output_root.resolve())
        except ValueError:
            reasons.append("unsafe_output_path")
        else:
            output_path = candidate_path
            if output_path.is_file():
                checks["output_present"] = True
            else:
                reasons.append("missing_output")
    if output_path is not None and checks["output_present"]:
        try:
            transcript = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            reasons.append("unreadable_output")
        else:
            frontmatter_ok = transcript.startswith("---\n") and (
                'importer: "media-import"' in transcript
            )
            checks["output_frontmatter"] = frontmatter_ok
            if not frontmatter_ok:
                reasons.append("invalid_output_frontmatter")

    timed_events = 0
    max_track_end: float | None = None
    if item:
        events = item.get("events")
        if not isinstance(events, list):
            events = []
        last_start = -math.inf
        for event in events:
            if not isinstance(event, dict):
                continue
            track = event.get("track")
            if not isinstance(track, dict):
                continue
            start = _finite_number(track.get("start_time"))
            end = _finite_number(track.get("end_time"))
            if start is None or end is None:
                reasons.append("invalid_event_timestamps")
                break
            timed_events += 1
            if start < 0.0 or end < 0.0 or end < start:
                reasons.append("invalid_event_timestamps")
                break
            if start < last_start - 1e-9:
                reasons.append("nonmonotonic_event_timestamps")
                break
            last_start = start
            max_track_end = end if max_track_end is None else max(max_track_end, end)
            if duration_seconds is not None:
                tolerance = max(5.0, duration_seconds * 0.02)
                if end > duration_seconds + tolerance:
                    reasons.append("event_timestamp_exceeds_media")
                    break
        else:
            checks["event_timestamps"] = True
        if not checks["event_timestamps"] and not any(
            reason.startswith(
                (
                    "invalid_event_timestamps",
                    "nonmonotonic_event_timestamps",
                    "event_timestamp_exceeds_media",
                )
            )
            for reason in reasons
        ):
            # No timed events: timestamps are not applicable, not invalid.
            checks["event_timestamps"] = True

    tokens = normalize_words(transcript) if transcript else []
    if len(tokens) >= min_transcript_words:
        checks["transcript_nonempty"] = True
    else:
        reasons.append("empty_transcript")

    # Keep first occurrences while preserving order.
    reasons = list(dict.fromkeys(reasons))
    valid = not reasons
    return Verification(
        valid=valid,
        reasons=reasons,
        checks=checks,
        transcript=transcript,
        transcript_words=len(tokens),
        timed_events=timed_events,
        max_track_end=max_track_end,
    )


def _validate_candidate_value(flag: str, value: str) -> None:
    allowed = ALLOWED_ARGUMENTS.get(flag, set())
    if allowed is None:
        if flag == "--language":
            if not LANGUAGE_TOKEN.fullmatch(value):
                raise BenchmarkError(f"{flag} has an invalid language value")
        elif not SAFE_TOKEN.fullmatch(value):
            raise BenchmarkError(f"{flag} has an invalid value")
        return
    if value not in allowed:
        raise BenchmarkError(f"{flag} has an unsupported value: {value}")


def _validate_candidate_environment(key: str, value: str) -> None:
    if key not in ALLOWED_ENVIRONMENT:
        raise BenchmarkError(
            "candidate environment may only set ASR-local MEDIA_IMPORT_ keys"
        )
    if "/" in value or "\\" in value:
        raise BenchmarkError(f"{key} must not contain a path")
    allowed = ALLOWED_ENVIRONMENT[key]
    if allowed is not None:
        if value not in allowed:
            raise BenchmarkError(f"{key} has an unsupported value: {value}")
    elif key in {
        "MEDIA_IMPORT_TRANSCRIPTION_LANGUAGE",
        "MEDIA_IMPORT_LANGUAGE",
    }:
        if not LANGUAGE_TOKEN.fullmatch(value):
            raise BenchmarkError(f"{key} has an invalid language value")
    elif key == "MEDIA_IMPORT_TRANSCRIPTION_TIMEOUT_SECONDS":
        if not INTEGER_TOKEN.fullmatch(value):
            raise BenchmarkError(f"{key} must be a positive integer")
    elif not SAFE_TOKEN.fullmatch(value):
        raise BenchmarkError(f"{key} has an invalid value")


def parse_candidate(value: Any) -> Candidate:
    if not isinstance(value, dict):
        raise BenchmarkError("candidate must be a JSON object")
    name = value.get("name")
    if not isinstance(name, str) or not CANDIDATE_NAME.fullmatch(name):
        raise BenchmarkError(
            "candidate name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        )
    raw_args = value.get("args", [])
    if not isinstance(raw_args, list) or not all(isinstance(item, str) for item in raw_args):
        raise BenchmarkError(f"candidate {name}: args must be a list of strings")
    arguments: list[str] = []
    index = 0
    while index < len(raw_args):
        token = raw_args[index]
        if token.startswith("--") and "=" in token:
            flag, argument = token.split("=", 1)
            index += 1
        else:
            flag = token
            if index + 1 >= len(raw_args):
                raise BenchmarkError(f"candidate {name}: {flag} requires a value")
            argument = raw_args[index + 1]
            index += 2
        if flag not in ALLOWED_ARGUMENTS:
            raise BenchmarkError(
                f"candidate {name}: argument is not allowed for the ASR benchmark: {flag}"
            )
        _validate_candidate_value(flag, argument)
        arguments.extend([flag, argument])
    raw_environment = value.get("env", {})
    if not isinstance(raw_environment, dict):
        raise BenchmarkError(f"candidate {name}: env must be a JSON object")
    environment: list[tuple[str, str]] = []
    for key, raw_value in raw_environment.items():
        if not isinstance(key, str) or not isinstance(raw_value, str):
            raise BenchmarkError(f"candidate {name}: env keys and values must be strings")
        _validate_candidate_environment(key, raw_value)
        environment.append((key, raw_value))
    return Candidate(name=name, args=tuple(arguments), environment=tuple(environment))


def build_environment(
    candidate: Candidate,
    *,
    temp_dir: Path,
    offline: bool,
    docling_artifacts: Path | None,
) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MEDIA_IMPORT_") and not SENSITIVE_ENVIRONMENT.search(key)
    }
    environment.update(
        {
            "TMPDIR": str(temp_dir),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
        }
    )
    if offline:
        environment.update(
            {
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "HF_DATASETS_OFFLINE": "1",
            }
        )
    if docling_artifacts is not None:
        environment["MEDIA_IMPORT_DOCLING_ARTIFACTS_PATH"] = str(docling_artifacts)
    environment.update(candidate.env_dict())
    return environment


def build_command(
    media_import: str,
    audio: Path,
    vault_root: Path,
    output_dir: str,
    cache_dir: Path,
    model_cache: Path,
    candidate: Candidate,
) -> list[str]:
    command = [
        media_import,
        "import",
        str(audio),
        "--vault-root",
        str(vault_root),
        "--output-dir",
        output_dir,
        "--cache-dir",
        str(cache_dir),
        "--huggingface-cache-dir",
        str(model_cache),
        "--frame-mode",
        "none",
        "--asset-mode",
        "reference",
        "--transcription-policy",
        "force",
        "--only",
        "media",
        "--confirmed",
        "--json",
    ]
    command.extend(candidate.args)
    return command


def _popen_group_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _kill_process_tree(process: subprocess.Popen[Any]) -> str:
    """Best-effort process-tree termination; returns a privacy-safe label."""

    if process.poll() is not None:
        return "already_exited"
    cleanup = "unconfirmed"
    if os.name == "nt":
        try:
            outcome = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if outcome.returncode == 0:
                cleanup = "taskkill_tree"
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            process.kill()
            cleanup = "taskkill_tree" if cleanup == "taskkill_tree" else "process_kill"
        except OSError:
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            cleanup = "process_group_kill"
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
                cleanup = "process_kill"
            except OSError:
                pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        return f"{cleanup}_unconfirmed"
    return cleanup


def execute_run(
    command: Sequence[str],
    *,
    environment: dict[str, str],
    timeout_seconds: float,
    passthrough: bool,
) -> ProcessOutcome:
    output = None if passthrough else subprocess.DEVNULL
    started = time.perf_counter()
    process = subprocess.Popen(
        list(command),
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=output,
        **_popen_group_kwargs(),
    )
    timed_out = False
    cleanup: str | None = None
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        cleanup = _kill_process_tree(process)
    wall_seconds = time.perf_counter() - started
    return ProcessOutcome(
        returncode=process.returncode,
        timed_out=timed_out,
        wall_seconds=wall_seconds,
        cleanup=cleanup,
    )


def probe_duration(ffprobe: str, audio: Path, timeout_seconds: float) -> float | None:
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        duration = float(completed.stdout.strip())
    except ValueError:
        return None
    if not math.isfinite(duration) or duration <= 0:
        return None
    return duration


def _load_json(path: Path, description: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkError(f"cannot read {description}: {exc}") from exc
    if not isinstance(value, dict):
        raise BenchmarkError(f"{description} must contain a JSON object")
    return value


def _resolve_executable(value: str) -> str:
    if os.path.sep in value or (os.altsep and os.altsep in value):
        path = Path(value).expanduser()
        if path.is_file():
            return str(path.resolve())
        raise BenchmarkError("media-import executable path does not exist")
    found = shutil.which(value)
    if found is None:
        raise BenchmarkError("media-import executable was not found on PATH")
    return found


def _reference_from_output(path: Path) -> tuple[str, str]:
    manifest_path = path / "manifest.json"
    manifest = _load_json(manifest_path, "reference output manifest")
    items = manifest.get("items")
    if not isinstance(items, list):
        raise BenchmarkError("reference output manifest has no items")
    candidates = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("kind") == "media"
        and item.get("status") == "complete"
        and item.get("output_path")
    ]
    if len(candidates) != 1:
        raise BenchmarkError(
            "reference output must contain exactly one complete media transcript"
        )
    relative = str(candidates[0]["output_path"])
    target = (path / relative).resolve()
    try:
        target.relative_to(path.resolve())
    except ValueError as exc:
        raise BenchmarkError("reference output path escapes its root") from exc
    if not target.is_file():
        raise BenchmarkError("reference transcript is missing")
    try:
        return target.read_text(encoding="utf-8", errors="replace"), "output"
    except OSError as exc:
        raise BenchmarkError(f"cannot read reference transcript: {exc}") from exc


def _load_reference(
    args: argparse.Namespace, manifest: dict[str, Any]
) -> tuple[str | None, str | None]:
    reference_text = args.reference_text or manifest.get("reference_text")
    reference_output = args.reference_output or manifest.get("reference_output")
    if reference_output == "":
        reference_output = None
    if reference_text and reference_output:
        raise BenchmarkError("use only one of --reference-text and --reference-output")
    if reference_text:
        path = Path(str(reference_text)).expanduser()
        if not path.is_file():
            raise BenchmarkError("reference text file does not exist")
        try:
            return path.read_text(encoding="utf-8", errors="replace"), "text"
        except OSError as exc:
            raise BenchmarkError(f"cannot read reference text: {exc}") from exc
    if reference_output:
        return _reference_from_output(Path(str(reference_output)).expanduser()), "output"
    return None, None


def _stats(values: Sequence[float], digits: int) -> dict[str, float | int] | None:
    clean = [float(value) for value in values if value is not None and math.isfinite(value)]
    if not clean:
        return None
    return {
        "count": len(clean),
        "median": round(statistics.median(clean), digits),
        "min": round(min(clean), digits),
        "max": round(max(clean), digits),
    }


def _public_run(run: RunMeasurement) -> dict[str, Any]:
    return {
        "run": run.index,
        "status": run.status,
        "exit_code": run.exit_code,
        "timed_out": run.timed_out,
        "wall_seconds": _round(run.wall_seconds, 3),
        "media_seconds": _round(run.media_seconds, 3),
        "media_minutes_per_minute": _round(run.media_minutes_per_minute, 3),
        "wall_seconds_per_media_minute": _round(run.wall_seconds_per_media_minute, 3),
        "transcript_words": run.transcript_words,
        "transcript_chars": run.transcript_chars,
        "wer": _round(run.wer, 6),
        "wer_percent": _round(run.wer * 100.0, 3) if run.wer is not None else None,
        "valid": run.valid,
        "checks": run.checks,
        "failure_reasons": run.failure_reasons,
        "model_cache": run.model_cache,
        "timeout_cleanup": run.timeout_cleanup,
        "timed_events": run.timed_events,
    }


def _candidate_public(candidate: Candidate) -> dict[str, Any]:
    return {
        "name": candidate.name,
        "args": list(candidate.args),
        "env": candidate.env_dict(),
    }


def _measurement(
    *,
    index: int,
    outcome: ProcessOutcome,
    output_root: Path,
    run_start: float,
    run_end: float,
    duration_seconds: float | None,
    min_transcript_words: int,
    model_cache: str,
    reference_tokens: Sequence[str] | None,
) -> RunMeasurement:
    if outcome.timed_out:
        return RunMeasurement(
            index=index,
            status="timeout",
            exit_code=outcome.returncode,
            timed_out=True,
            wall_seconds=outcome.wall_seconds,
            media_seconds=duration_seconds,
            media_minutes_per_minute=None,
            wall_seconds_per_media_minute=None,
            transcript_words=0,
            transcript_chars=0,
            wer=None,
            valid=False,
            checks={},
            failure_reasons=["timeout"],
            model_cache=model_cache,
            timeout_cleanup=outcome.cleanup,
            timed_events=0,
        )
    verification = verify_run(
        output_root,
        run_start=run_start,
        run_end=run_end,
        min_transcript_words=min_transcript_words,
        duration_seconds=duration_seconds,
    )
    effective_duration = duration_seconds
    if effective_duration is None:
        effective_duration = verification.max_track_end
    ratio = (
        effective_duration / outcome.wall_seconds
        if effective_duration and outcome.wall_seconds > 0
        else None
    )
    inverse = (
        outcome.wall_seconds / (effective_duration / 60.0)
        if effective_duration and effective_duration > 0
        else None
    )
    wer: float | None = None
    if reference_tokens is not None and verification.transcript:
        hypothesis = normalize_words(verification.transcript)
        result = word_error_rate(reference_tokens, hypothesis)
        if result is not None:
            wer = float(result["wer"])
    reasons = list(verification.reasons)
    if outcome.returncode != 0:
        reasons.insert(0, "exit_nonzero")
    valid = verification.valid and outcome.returncode == 0
    status = "ok" if valid else "failed" if outcome.returncode != 0 else "invalid"
    return RunMeasurement(
        index=index,
        status=status,
        exit_code=outcome.returncode,
        timed_out=False,
        wall_seconds=outcome.wall_seconds,
        media_seconds=effective_duration,
        media_minutes_per_minute=ratio if valid else None,
        wall_seconds_per_media_minute=inverse if valid else None,
        transcript_words=verification.transcript_words,
        transcript_chars=len(verification.transcript),
        wer=wer if valid else None,
        valid=valid,
        checks={**verification.checks, "exit_zero": outcome.returncode == 0},
        failure_reasons=list(dict.fromkeys(reasons)),
        model_cache=model_cache,
        timeout_cleanup=outcome.cleanup,
        timed_events=verification.timed_events,
    )


def _candidate_summary(
    candidate: Candidate,
    runs: list[RunMeasurement],
    *,
    cold_model_cache: bool,
) -> dict[str, Any]:
    valid_runs = [run for run in runs if run.valid]
    steady_runs = [
        run
        for run in valid_runs
        if not (cold_model_cache and run.index == 1)
    ]
    first_run = _public_run(runs[0]) if runs else None
    summary = _candidate_public(candidate)
    summary.update(
        {
            "run_count": len(runs),
            "valid_run_count": len(valid_runs),
            "failed_run_count": len(runs) - len(valid_runs),
            "first_run": first_run,
            "steady_state": {
                "excludes_first_run": cold_model_cache,
                "run_count": len(steady_runs),
                "warm_run_count": len(steady_runs),
                "wall_seconds": _stats(
                    [run.wall_seconds for run in steady_runs], 3
                ),
                "media_minutes_per_minute": _stats(
                    [
                        run.media_minutes_per_minute
                        for run in steady_runs
                        if run.media_minutes_per_minute is not None
                    ],
                    3,
                ),
                "wer_percent": _stats(
                    [
                        run.wer * 100.0
                        for run in steady_runs
                        if run.wer is not None
                    ],
                    3,
                ),
                "transcript_words": _stats(
                    [float(run.transcript_words) for run in steady_runs], 3
                ),
            },
            "runs": [_public_run(run) for run in runs],
        }
    )
    return summary


def _gate_comparison(
    summaries: list[dict[str, Any]],
    *,
    baseline: str | None,
    smoke: bool,
    reference_used: bool,
    min_wall_reduction_pct: float,
    max_wer_degradation_pp: float,
    required_repetitions: int,
) -> dict[str, Any] | None:
    if baseline is None:
        return None
    by_name = {item["name"]: item for item in summaries}
    baseline_summary = by_name.get(baseline)
    if baseline_summary is None:
        raise BenchmarkError("--baseline does not match a candidate name")
    baseline_wall = (baseline_summary.get("steady_state") or {}).get("wall_seconds")
    baseline_wer = (baseline_summary.get("steady_state") or {}).get("wer_percent")
    baseline_median_wall = baseline_wall["median"] if baseline_wall else None
    baseline_median_wer = baseline_wer["median"] if baseline_wer else None
    entries: dict[str, Any] = {}
    for summary in summaries:
        if summary["name"] == baseline:
            continue
        steady = summary.get("steady_state") or {}
        wall = steady.get("wall_seconds")
        wer = steady.get("wer_percent")
        median_wall = wall["median"] if wall else None
        median_wer = wer["median"] if wer else None
        wall_reduction = (
            (baseline_median_wall - median_wall) / baseline_median_wall * 100.0
            if baseline_median_wall and median_wall is not None
            else None
        )
        wer_degradation = (
            median_wer - baseline_median_wer
            if median_wer is not None and baseline_median_wer is not None
            else None
        )
        repetitions_ok = (
            not smoke
            and int(steady.get("warm_run_count") or 0) >= required_repetitions
            and int(
                ((baseline_summary.get("steady_state") or {}).get("warm_run_count")) or 0
            )
            >= required_repetitions
        )
        wall_ok = (
            wall_reduction is not None
            and wall_reduction >= min_wall_reduction_pct
        )
        wer_ok = (
            wer_degradation is not None
            and wer_degradation <= max_wer_degradation_pp
            if reference_used
            else None
        )
        complete = (
            not smoke
            and repetitions_ok
            and wall_ok
            and wer_ok is not None
        )
        overall = bool(complete and wall_ok and wer_ok)
        entries[summary["name"]] = {
            "wall_reduction_pct": _round(wall_reduction, 3),
            "wer_degradation_pp": _round(wer_degradation, 3),
            "gates": {
                "smoke_only": smoke,
                "repetitions_ok": repetitions_ok,
                "wall_ok": None if smoke else wall_ok,
                "wer_ok": None if smoke or not reference_used else wer_ok,
                "complete": None if smoke else complete,
                "overall_pass": None if smoke else overall,
            },
        }
    return {
        "baseline": baseline,
        "baseline_median_wall_seconds": _round(baseline_median_wall, 3),
        "baseline_median_wer_percent": _round(baseline_median_wer, 3),
        "min_wall_reduction_pct": min_wall_reduction_pct,
        "max_wer_degradation_pp": max_wer_degradation_pp,
        "required_repetitions": required_repetitions,
        "reference_used": reference_used,
        "candidates": entries,
    }


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise BenchmarkError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise BenchmarkError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise BenchmarkError(f"{name} must be a positive integer")
    return parsed


def _positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise BenchmarkError(f"{name} must be a positive number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise BenchmarkError(f"{name} must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise BenchmarkError(f"{name} must be a positive number")
    return parsed


def _nonnegative_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise BenchmarkError(f"{name} must be a non-negative number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise BenchmarkError(f"{name} must be a non-negative number") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise BenchmarkError(f"{name} must be a non-negative number")
    return parsed


def _merge_setting(
    cli_value: Any,
    manifest: dict[str, Any],
    key: str,
    default: Any,
) -> Any:
    if cli_value is not None:
        return cli_value
    return manifest.get(key, default)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Benchmark local media-import ASR candidates with isolated output, "
            "a prewarmed model cache, bounded timeouts, and redacted metrics."
        )
    )
    parser.add_argument("--manifest", type=Path, help="JSON benchmark manifest")
    parser.add_argument(
        "--candidate-json",
        action="append",
        default=[],
        metavar="JSON",
        help="candidate object (repeatable); merged with manifest candidates",
    )
    parser.add_argument("--audio", type=Path, help="fixed local audio or video input")
    parser.add_argument("--model-cache-dir", type=Path, help="shared prewarmed model cache")
    parser.add_argument(
        "--docling-artifacts",
        type=Path,
        help="optional shared Docling/native-Whisper artifacts directory",
    )
    parser.add_argument("--repetitions", type=int, help="full-run repetitions (default 3)")
    parser.add_argument("--timeout-seconds", type=float, help="bounded per-run timeout")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="single run per candidate; gates are not claimed",
    )
    parser.add_argument(
        "--cold-model-cache",
        action="store_true",
        help="run 1 uses a fresh empty model cache; later runs use the shared cache",
    )
    parser.add_argument(
        "--allow-model-download",
        action="store_true",
        help="allow network model fetch for the cold-model-cache run (default offline)",
    )
    parser.add_argument("--reference-text", type=Path, help="public reference transcript")
    parser.add_argument(
        "--reference-output",
        type=Path,
        help="separate prior media-import output directory used as reference",
    )
    parser.add_argument("--baseline", help="candidate name used for comparative gates")
    parser.add_argument(
        "--min-wall-reduction-pct",
        type=float,
        help="wall-time reduction gate (default 20)",
    )
    parser.add_argument(
        "--max-wer-degradation-pp",
        type=float,
        help="WER degradation gate in percentage points (default 2)",
    )
    parser.add_argument(
        "--min-transcript-words",
        type=int,
        help="minimum normalized transcript words (default 1)",
    )
    parser.add_argument("--media-import", default="media-import", help="media-import executable")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable")
    parser.add_argument(
        "--summary-out",
        type=Path,
        help="optional path for the redacted JSON summary",
    )
    parser.add_argument(
        "--passthrough",
        action="store_true",
        help="debug: forward child stdout/stderr (may expose private content)",
    )
    parser.add_argument(
        "--fail-on-gate",
        action="store_true",
        help="return 1 when comparative gates fail or are incomplete",
    )
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    return parser


def _candidate_inputs(
    args: argparse.Namespace, manifest: dict[str, Any]
) -> list[Candidate]:
    raw: list[Any] = []
    manifest_candidates = manifest.get("candidates", [])
    if manifest_candidates:
        if not isinstance(manifest_candidates, list):
            raise BenchmarkError("manifest candidates must be a list")
        raw.extend(manifest_candidates)
    for value in args.candidate_json:
        try:
            raw.append(json.loads(value))
        except json.JSONDecodeError as exc:
            raise BenchmarkError(f"invalid --candidate-json: {exc}") from exc
    if not raw:
        raise BenchmarkError("at least one candidate is required")
    candidates = [parse_candidate(value) for value in raw]
    names = [candidate.name for candidate in candidates]
    if len(names) != len(set(names)):
        raise BenchmarkError("candidate names must be unique")
    return candidates


def run_benchmark(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    manifest = _load_json(args.manifest, "benchmark manifest") if args.manifest else {}

    audio_value = _merge_setting(args.audio, manifest, "audio", None)
    if not audio_value:
        raise BenchmarkError("--audio or manifest audio is required")
    audio = Path(str(audio_value)).expanduser().resolve()
    if not audio.is_file():
        raise BenchmarkError("benchmark audio input must be a local file")

    model_cache_value = _merge_setting(
        args.model_cache_dir, manifest, "model_cache_dir", None
    )
    if not model_cache_value:
        raise BenchmarkError("--model-cache-dir or manifest model_cache_dir is required")
    model_cache = Path(str(model_cache_value)).expanduser().resolve()
    if not model_cache.is_dir():
        raise BenchmarkError("shared model cache directory does not exist")
    if not any(model_cache.iterdir()):
        raise BenchmarkError(
            "shared model cache is empty; prewarm it before benchmarking"
        )

    artifacts_value = _merge_setting(
        args.docling_artifacts, manifest, "docling_artifacts", None
    )
    docling_artifacts = (
        Path(str(artifacts_value)).expanduser().resolve() if artifacts_value else None
    )
    if docling_artifacts is not None and not docling_artifacts.is_dir():
        raise BenchmarkError("Docling artifacts directory does not exist")

    repetitions = _positive_int(
        _merge_setting(args.repetitions, manifest, "repetitions", DEFAULT_REPETITIONS),
        "repetitions",
    )
    timeout_seconds = _positive_float(
        _merge_setting(
            args.timeout_seconds,
            manifest,
            "timeout_seconds",
            DEFAULT_TIMEOUT_SECONDS,
        ),
        "timeout_seconds",
    )
    smoke = bool(args.smoke or manifest.get("smoke", False))
    if smoke:
        repetitions = 1
    cold_model_cache = bool(
        args.cold_model_cache or manifest.get("cold_model_cache", False)
    )
    allow_model_download = bool(
        args.allow_model_download or manifest.get("allow_model_download", False)
    )
    min_transcript_words = _positive_int(
        _merge_setting(
            args.min_transcript_words,
            manifest,
            "min_transcript_words",
            DEFAULT_MIN_TRANSCRIPT_WORDS,
        ),
        "min_transcript_words",
    )
    min_wall_reduction_pct = _nonnegative_float(
        _merge_setting(
            args.min_wall_reduction_pct,
            manifest,
            "min_wall_reduction_pct",
            DEFAULT_MIN_WALL_REDUCTION_PCT,
        ),
        "min_wall_reduction_pct",
    )
    max_wer_degradation_pp = _nonnegative_float(
        _merge_setting(
            args.max_wer_degradation_pp,
            manifest,
            "max_wer_degradation_pp",
            DEFAULT_MAX_WER_DEGRADATION_PP,
        ),
        "max_wer_degradation_pp",
    )
    baseline = _merge_setting(args.baseline, manifest, "baseline", None)
    if baseline is not None and not isinstance(baseline, str):
        raise BenchmarkError("baseline must be a candidate name")

    candidates = _candidate_inputs(args, manifest)
    if baseline is not None and baseline not in {candidate.name for candidate in candidates}:
        raise BenchmarkError("baseline must name a configured candidate")

    reference_text, reference_kind = _load_reference(args, manifest)
    reference_tokens = (
        normalize_words(reference_text) if reference_text is not None else None
    )
    if reference_tokens is not None and not reference_tokens:
        raise BenchmarkError("reference transcript is empty after normalization")

    media_import = _resolve_executable(str(args.media_import))
    duration = probe_duration(
        str(args.ffprobe), audio, DEFAULT_PROBE_TIMEOUT_SECONDS
    )
    warnings: list[str] = []
    if duration is None:
        warnings.append(
            "ffprobe duration unavailable; per-run manifest track end is used when possible"
        )
    if reference_tokens is None:
        warnings.append(
            "no reference text provided; WER and the WER gate cannot be evaluated"
        )
    if smoke:
        warnings.append("smoke mode uses one run per candidate; gates are not claimed")
    if cold_model_cache and not smoke and repetitions <= DEFAULT_REPETITIONS:
        warnings.append(
            "cold-model-cache run is excluded from steady state; use at least "
            f"{DEFAULT_REPETITIONS + 1} repetitions so {DEFAULT_REPETITIONS} warm "
            "runs remain for the gate"
        )

    summaries: list[dict[str, Any]] = []
    run_failures = 0
    with tempfile.TemporaryDirectory(prefix="media-import-asr-bench-") as workspace:
        base = Path(workspace)
        for candidate in candidates:
            runs: list[RunMeasurement] = []
            for index in range(1, repetitions + 1):
                run_dir = base / candidate.name / f"run-{index}"
                vault_root = run_dir / "vault"
                output_dir = "out"
                cache_dir = run_dir / "cache"
                child_temp = run_dir / "tmp"
                for path in (vault_root, cache_dir, child_temp):
                    path.mkdir(parents=True, exist_ok=True)
                cold_run = cold_model_cache and index == 1
                if cold_run:
                    run_model_cache = run_dir / "models"
                    run_model_cache.mkdir(parents=True, exist_ok=True)
                else:
                    run_model_cache = model_cache
                offline = not (cold_run and allow_model_download)
                environment = build_environment(
                    candidate,
                    temp_dir=child_temp,
                    offline=offline,
                    docling_artifacts=docling_artifacts,
                )
                command = build_command(
                    media_import,
                    audio,
                    vault_root,
                    output_dir,
                    cache_dir,
                    run_model_cache,
                    candidate,
                )
                run_start = time.time()
                outcome = execute_run(
                    command,
                    environment=environment,
                    timeout_seconds=timeout_seconds,
                    passthrough=args.passthrough,
                )
                run_end = time.time()
                measurement = _measurement(
                    index=index,
                    outcome=outcome,
                    output_root=vault_root / output_dir,
                    run_start=run_start,
                    run_end=run_end,
                    duration_seconds=duration,
                    min_transcript_words=min_transcript_words,
                    model_cache="empty" if cold_run else "shared",
                    reference_tokens=reference_tokens,
                )
                runs.append(measurement)
                if not measurement.valid:
                    run_failures += 1
                # Delete private generated material as soon as metrics are extracted.
                shutil.rmtree(run_dir, ignore_errors=True)
            summaries.append(
                _candidate_summary(
                    candidate,
                    runs,
                    cold_model_cache=cold_model_cache,
                )
            )

    comparison = _gate_comparison(
        summaries,
        baseline=baseline,
        smoke=smoke,
        reference_used=reference_tokens is not None,
        min_wall_reduction_pct=min_wall_reduction_pct,
        max_wer_degradation_pp=max_wer_degradation_pp,
        required_repetitions=DEFAULT_REPETITIONS,
    )
    if comparison is None:
        warnings.append("no baseline; comparative wall and WER gates are not evaluated")
    elif reference_tokens is None:
        warnings.append("WER gate is incomplete because no reference was supplied")

    summary = {
        "script": "benchmark_asr",
        "script_version": SCRIPT_VERSION,
        "generated_at": _iso_now(),
        "smoke": smoke,
        "repetitions_requested": repetitions,
        "timeout_seconds": timeout_seconds,
        "media_seconds": _round(duration, 3),
        "media_seconds_source": "ffprobe" if duration is not None else "manifest_fallback",
        "cold_model_cache": cold_model_cache,
        "model_download_allowed_for_cold_run": allow_model_download,
        "offline_steady_runs": True,
        "device_verified": False,
        "script_api_calls": 0,
        "gates": {
            "min_wall_reduction_pct": min_wall_reduction_pct,
            "max_wer_degradation_pp": max_wer_degradation_pp,
            "required_repetitions": DEFAULT_REPETITIONS,
            "reference_used": reference_tokens is not None,
        },
        "reference": {
            "used": reference_tokens is not None,
            "kind": reference_kind,
            "words": len(reference_tokens) if reference_tokens is not None else None,
        },
        "candidates": summaries,
        "comparison": comparison,
        "warnings": warnings,
    }

    if args.summary_out is not None:
        destination = args.summary_out.expanduser()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    gate_failed = False
    if comparison is not None and not smoke:
        for entry in comparison["candidates"].values():
            if entry["gates"]["overall_pass"] is not True:
                gate_failed = True
                break

    exit_code = 2 if run_failures else 0
    if exit_code == 0 and args.fail_on_gate and gate_failed:
        exit_code = 1
    return summary, exit_code


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        summary, exit_code = run_benchmark(args)
    except BenchmarkError as exc:
        print(f"benchmark_asr: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("benchmark_asr: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # Keep unpredictable failures redacted.
        print(f"benchmark_asr: internal error ({type(exc).__name__})", file=sys.stderr)
        return 3
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
