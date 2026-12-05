"""Compare one whisper.cpp executable's Vulkan route with its CPU negative control.

One pinned executable, one model, one pinned public FLEURS subset. The Vulkan
route runs with the GPU enabled; the CPU route runs the *same* executable with
``--no-gpu``. Profiling is a separate phase and never feeds the timed
measurements: it proves operation-level offload from the pinned ggml-vulkan
timestamp-query logger (``GGML_VK_PERF_LOGGER``), not from enumeration alone.

Pinned reference: whisper.cpp v1.9.6 commit 96ec4d9823e9d0211944172da35f9f29134af990.
Relevant upstream formats:
  ggml/src/ggml-vulkan/ggml-vulkan.cpp  vk_perf_logger::print_timings
      "Vulkan Timings:"
      "<name>: <count> x <avg> us = <total> us[ (<gflops> GFLOPS/s)]"
      "Total time: <total> us."
      "ggml_vulkan: <idx> = <device> (<driver>) | ..."
          (DEBUG level; surfaced only if the backend prints it during
          registration, so absence fails the adapter mapping closed)
  src/whisper.cpp  whisper_backend_init_gpu / whisper_model_load
      "whisper_backend_init_gpu: using VulkanN backend"
      "whisper_init_with_params_no_state: use gpu    = N"
      "whisper_model_load:      VulkanN total size = ... MB"
      "whisper_model_load:           CPU total size = ... MB"

Standard library only. Windows host, native whisper.cpp build; see
``scripts/MXL-WIN.md``.
"""

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

SCRIPT_VERSION = "1.0.0"
PINNED_COMMIT = "96ec4d9823e9d0211944172da35f9f29134af990"
MIN_WALL_REDUCTION_PCT = 20.0
MAX_WER_DEGRADATION_PP = 2.0
DEFAULT_REPETITIONS = 3
PERF_LOGGER_ENV = "GGML_VK_PERF_LOGGER"
PERF_FREQUENCY_ENV = "GGML_VK_PERF_LOGGER_FREQUENCY"

WORD = re.compile(r"\w+", re.UNICODE)
VULKAN_DEVICE = re.compile(
    r"(?m)^ggml_vulkan:\s*(?P<index>\d+)\s*=\s*(?P<name>.+?)\s*\|"
)
VULKAN_DEVICE_DETAIL = re.compile(r"^(?P<name>.+?)\s*\((?P<driver>[^()]*)\)\s*$")
USING_BACKEND = re.compile(
    r"(?m)^whisper_backend_init_gpu:\s*using\s+(Vulkan\d+)\s+backend\s*$"
)
USE_GPU = re.compile(
    r"(?m)^whisper_init_with_params_no_state:\s*use gpu\s*=\s*(\d)\s*$"
)
MODEL_BUFFER = re.compile(
    r"(?m)^whisper_model_load:\s+(?P<buf>\S+)\s+total size\s*="
)
TIMINGS_HEADER = re.compile(r"^Vulkan Timings:\s*$")
_NUM = r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
TIMING_OP = re.compile(
    rf"^(?P<name>.+?):\s+(?P<count>\d+)\s+x\s+(?P<avg>{_NUM})\s+us\s+=\s+"
    rf"(?P<total>{_NUM})\s+us(?:\s+\((?P<gflops>{_NUM})\s+GFLOPS/s\))?\s*$"
)
TIMINGS_TOTAL = re.compile(rf"^Total time:\s+(?P<total>{_NUM})\s+us\.\s*$")
INFERENCE_OP = "MUL_MAT"


def words(text):
    """Normalize like ``compare_windows_engines.py``: casefold, ё -> е, tokens."""
    return WORD.findall(
        unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    )


def distance(reference, hypothesis):
    row = list(range(len(hypothesis) + 1))
    for i, word in enumerate(reference, 1):
        previous, row = row, [i]
        for j, candidate in enumerate(hypothesis, 1):
            row.append(
                min(
                    row[-1] + 1,
                    previous[j] + 1,
                    previous[j - 1] + (word != candidate),
                )
            )
    return row[-1]


def parse_timings(stderr):
    """Parse pinned ``Vulkan Timings`` blocks; empty when no Vulkan graph ran."""
    ops = []
    blocks = 0
    totals = []
    in_block = False
    for line in stderr.splitlines():
        stripped = line.strip()
        if TIMINGS_HEADER.match(stripped):
            blocks += 1
            in_block = True
            continue
        if not in_block:
            continue
        total = TIMINGS_TOTAL.match(stripped)
        if total:
            totals.append(float(total.group("total")))
            in_block = False
            continue
        match = TIMING_OP.match(stripped)
        if match:
            ops.append(
                {
                    "name": match.group("name").strip(),
                    "count": int(match.group("count")),
                    "avg_us": float(match.group("avg")),
                    "total_us": float(match.group("total")),
                    "gflops": float(match.group("gflops"))
                    if match.group("gflops")
                    else None,
                }
            )
    inference = [
        op
        for op in ops
        if INFERENCE_OP in op["name"] and op["count"] > 0 and op["total_us"] > 0.0
    ]
    names = sorted({op["name"] for op in inference})
    return {
        "blocks": blocks,
        "op_count": len(ops),
        # Timings repeat once per graph compute at FREQUENCY=1, so keep aggregate
        # names for evidence and only the first occurrence of each op for reference.
        "inference_op_count": len(inference),
        "inference_ops": names,
        "inference_total_us": round(sum(op["total_us"] for op in inference), 3),
        "total_us": max(totals) if totals else None,
    }


def parse_log(stderr):
    """Parse the pinned backend, buffer and timing diagnostics from one run."""
    devices = {}
    for match in VULKAN_DEVICE.finditer(stderr):
        raw = match.group("name").strip()
        detail = VULKAN_DEVICE_DETAIL.match(raw)
        if detail:
            devices[int(match.group("index"))] = {
                "name": detail.group("name").strip(),
                "driver": detail.group("driver").strip(),
            }
        else:
            devices[int(match.group("index"))] = {"name": raw, "driver": None}
    using = USING_BACKEND.search(stderr)
    use_gpu = USE_GPU.search(stderr)
    buffers = MODEL_BUFFER.findall(stderr)
    backend = using.group(1) if using else None
    return {
        "devices": devices,
        "using_backend": backend,
        "selected_name": (
            devices.get(int(backend[len("Vulkan"):]), {}).get("name")
            if backend
            else None
        ),
        "use_gpu_flag": int(use_gpu.group(1)) if use_gpu else None,
        "vulkan_buffers": [name for name in buffers if name.startswith("Vulkan")],
        "cpu_buffer": "CPU" in buffers,
        "timings": parse_timings(stderr),
    }


def _adapter_key(name):
    """Compare adapter names ignoring case and whitespace formatting only.

    Driver stacks report the same device as ``AMD Radeon(TM) Graphics`` or
    ``AMD Radeon (TM) Graphics``; spacing must not decide the offload result.
    """
    return re.sub(r"\s+", "", name).casefold()


def adapter_matches(selected_name, adapter):
    return selected_name is not None and _adapter_key(adapter) in _adapter_key(selected_name)


def vulkan_evidence_reasons(parsed, adapter):
    """Operation-level offload proof; empty list means the GPU really ran."""
    reasons = []
    if parsed["use_gpu_flag"] != 1:
        reasons.append("use_gpu_not_enabled")
    if parsed["using_backend"] is None:
        reasons.append("vulkan_backend_not_selected")
    elif parsed["selected_name"] is None:
        reasons.append("vulkan_adapter_unmapped")
    elif not adapter_matches(parsed["selected_name"], adapter):
        reasons.append("vulkan_adapter_not_matched")
    if not parsed["vulkan_buffers"]:
        reasons.append("vulkan_gpu_buffers_missing")
    timings = parsed["timings"]
    if timings["blocks"] == 0:
        reasons.append("vulkan_timings_missing")
    elif timings["inference_op_count"] == 0:
        reasons.append("vulkan_inference_ops_missing")
    return reasons


def timed_route_reasons(parsed, device):
    """Timed-run route check from INFO-level facts only.

    Adapter mapping and operation timings are proven once in the profiling
    phase. A timed repetition must still show the device actually selected the
    Vulkan backend and holds GPU buffers, which is what a silent fallback to
    CPU would break. The adapter enumeration line is DEBUG level upstream and is
    not required here.
    """
    reasons = []
    if device == "vulkan":
        if parsed["use_gpu_flag"] != 1:
            reasons.append("use_gpu_not_enabled")
        if parsed["using_backend"] is None:
            reasons.append("vulkan_backend_not_selected")
        if not parsed["vulkan_buffers"]:
            reasons.append("vulkan_gpu_buffers_missing")
    else:
        if parsed["use_gpu_flag"] != 0:
            reasons.append("use_gpu_not_disabled")
        if parsed["using_backend"] is not None:
            reasons.append("cpu_control_selected_vulkan")
        if parsed["vulkan_buffers"]:
            reasons.append("cpu_control_has_vulkan_buffers")
    return reasons


def cpu_control_reasons(parsed):
    """The same executable under --no-gpu must not touch Vulkan inference."""
    reasons = []
    if parsed["use_gpu_flag"] != 0:
        reasons.append("use_gpu_not_disabled")
    if parsed["using_backend"] is not None:
        reasons.append("cpu_control_selected_vulkan")
    if parsed["vulkan_buffers"]:
        reasons.append("cpu_control_has_vulkan_buffers")
    if not parsed["cpu_buffer"]:
        reasons.append("cpu_control_cpu_buffers_missing")
    if parsed["timings"]["op_count"]:
        reasons.append("cpu_control_has_vulkan_ops")
    return reasons


def validate_segments(segments, audio_seconds, min_words):
    """Return failure reasons for decoded whisper.cpp JSON; empty list is valid."""
    if not isinstance(segments, list) or not segments:
        return ["empty_transcription"]
    last_from = -1.0
    for segment in segments:
        if not isinstance(segment, dict):
            return ["invalid_transcription"]
        offsets = segment.get("offsets")
        text = segment.get("text")
        if not isinstance(offsets, dict) or not isinstance(text, str):
            return ["invalid_transcription"]
        start, end = offsets.get("from"), offsets.get("to")
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or not math.isfinite(start)
            or not math.isfinite(end)
        ):
            return ["invalid_timestamps"]
        if start < 0 or end < start:
            return ["invalid_timestamps"]
        if start < last_from:
            return ["nonmonotonic_timestamps"]
        last_from = start
        # Pinned CLI writes millisecond offsets (t0 * 10); keep the shared bound.
        if end > audio_seconds * 1000 + 500:
            return ["timestamp_exceeds_media"]
    if len(words(" ".join(segment["text"] for segment in segments))) < min_words:
        return ["empty_transcript"]
    return []


def _sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _load_clips(clips_dir, limit):
    manifest = json.loads((clips_dir / "references.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("clips/references.json must be a non-empty object")
    return list(manifest.items())[: limit or None]


def _verify_clip(clips_dir, name, data):
    path = clips_dir / name
    if not path.is_file():
        return False, "missing_clip"
    expected = data.get("sha256")
    if expected and _sha256(path) != expected:
        return False, "clip_hash_mismatch"
    if not isinstance(data.get("samples"), int) or data["samples"] <= 0:
        return False, "invalid_clip_metadata"
    if not isinstance(data.get("reference"), str) or not words(data["reference"]):
        return False, "invalid_reference"
    return True, None


def _json_path(prefix):
    return Path(str(prefix) + ".json")


def _cleanup(wav, prefix):
    for path in (wav, _json_path(prefix)):
        try:
            path.unlink()
        except OSError:
            pass


def _profiling_environment(base):
    environment = dict(base)
    environment[PERF_LOGGER_ENV] = "1"
    environment[PERF_FREQUENCY_ENV] = "1"
    environment.pop("GGML_VK_PERF_LOGGER_CONCURRENT", None)
    return environment


def _timed_environment(base):
    environment = dict(base)
    environment.pop(PERF_LOGGER_ENV, None)
    environment.pop(PERF_FREQUENCY_ENV, None)
    environment.pop("GGML_VK_PERF_LOGGER_CONCURRENT", None)
    return environment


def _engine_command(args, wav, prefix, device):
    command = [
        str(args.engine),
        "-m",
        str(args.model),
        "-l",
        "ru",
        "-t",
        str(args.threads),
        "-p",
        "1",
        "-f",
        str(wav),
        "-oj",
        "-of",
        str(prefix),
    ]
    command.extend(["-dev", "0"] if device == "vulkan" else ["-ng"])
    return command


def _run_engine(command, environment, timeout):
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=environment,
        )
    except subprocess.TimeoutExpired:
        return {"timed_out": True, "seconds": time.perf_counter() - started}
    except OSError:
        return {
            "timed_out": False,
            "start_failed": True,
            "seconds": time.perf_counter() - started,
        }
    return {
        "timed_out": False,
        "seconds": time.perf_counter() - started,
        "returncode": completed.returncode,
        "stderr": completed.stderr,
    }


def _read_segments(prefix):
    path = _json_path(prefix)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("transcription")
    except (OSError, json.JSONDecodeError):
        return None


def _profiling_run(args, clip, temp, device):
    """One instrumented diagnostic run; never part of the timed repetitions."""
    name, data = clip
    wav = temp / f"diagnostic-{device}.wav"
    wav.write_bytes((args.clips / name).read_bytes())
    prefix = temp / f"diagnostic-{device}"
    outcome = _run_engine(
        _engine_command(args, wav, prefix, device),
        _profiling_environment(args.environment),
        args.timeout,
    )
    if outcome.get("timed_out") or outcome.get("start_failed"):
        return {
            "status": "timeout" if outcome.get("timed_out") else "start_failed",
            "parsed": parse_log(""),
            "transcript_valid": False,
            "reasons": ["engine_did_not_finish"],
        }
    segments = _read_segments(prefix)
    transcript_reasons = (
        ["invalid_transcription"]
        if segments is None
        else validate_segments(
            segments, data["samples"] / 16000, args.min_transcript_words
        )
    )
    if outcome["returncode"] != 0:
        transcript_reasons.insert(0, "engine_exit_nonzero")
    parsed = parse_log(outcome.get("stderr", ""))
    if device == "vulkan":
        reasons = transcript_reasons + vulkan_evidence_reasons(parsed, args.adapter)
    else:
        reasons = transcript_reasons + cpu_control_reasons(parsed)
    return {
        "status": "ok" if not reasons else "invalid",
        "parsed": parsed,
        "transcript_valid": not transcript_reasons,
        "reasons": reasons,
    }


def _public_profiling(report):
    parsed = report["parsed"]
    return {
        "status": report["status"],
        "evidence_ok": not report["reasons"],
        "reasons": report["reasons"],
        "transcript_valid": report["transcript_valid"],
        "use_gpu_flag": parsed["use_gpu_flag"],
        "using_backend": parsed["using_backend"],
        "selected_adapter": parsed["selected_name"],
        "vulkan_buffers": parsed["vulkan_buffers"],
        "cpu_buffer": parsed["cpu_buffer"],
        "devices": [
            {"index": index, "name": device["name"], "driver": device["driver"]}
            for index, device in sorted(parsed["devices"].items())
        ],
        "timings": {
            key: value
            for key, value in parsed["timings"].items()
            if key != "ops"
        },
    }


def _timed_device(args, clips, temp, device, repetition):
    """One warm repetition over every clip on one device route."""
    runs = []
    edits = 0
    reference_words = 0
    reasons = []
    hashes = []
    backend_runs_ok = True
    instrumentation_leaked = False
    wall = 0.0
    environment = _timed_environment(args.environment)
    for index, (name, data) in enumerate(clips):
        wav = temp / f"{device}-{repetition}-{name}"
        wav.write_bytes((args.clips / name).read_bytes())
        prefix = temp / f"out-{device}-{repetition}-{index}"
        outcome = _run_engine(
            _engine_command(args, wav, prefix, device), environment, args.timeout
        )
        wall += outcome["seconds"]
        if outcome["timed_out"]:
            reasons.append(f"{device}:timeout")
            runs.append({"clip_index": index, "failure": "timeout"})
            _cleanup(wav, prefix)
            continue
        if outcome.get("start_failed") or outcome["returncode"] != 0:
            reasons.append(f"{device}:engine_failure")
            runs.append({"clip_index": index, "failure": "engine_failure"})
            _cleanup(wav, prefix)
            continue
        parsed = parse_log(outcome.get("stderr", ""))
        if parsed["timings"]["op_count"]:
            instrumentation_leaked = True
        if timed_route_reasons(parsed, device):
            backend_runs_ok = False
        segments = _read_segments(prefix)
        problem = (
            ["invalid_transcription"]
            if segments is None
            else validate_segments(
                segments, data["samples"] / 16000, args.min_transcript_words
            )
        )
        if problem:
            reasons.extend(f"{device}:{reason}" for reason in problem)
            runs.append({"clip_index": index, "failure": problem[0]})
            _cleanup(wav, prefix)
            continue
        hypothesis_text = " ".join(segment["text"] for segment in segments)
        hypothesis = words(hypothesis_text)
        reference = words(data["reference"])
        edits += distance(reference, hypothesis)
        reference_words += len(reference)
        hashes.append(hashlib.sha256(hypothesis_text.encode("utf-8")).hexdigest())
        runs.append(
            {
                "clip_index": index,
                "seconds": round(outcome["seconds"], 3),
                "audio_seconds": round(data["samples"] / 16000, 3),
                "transcript_sha256": hashes[-1],
            }
        )
        _cleanup(wav, prefix)
    return {
        "device": device,
        "repetition": repetition,
        "wall_seconds": round(wall, 3),
        "wer": (edits / reference_words) if reference_words else None,
        "clips_attempted": len(clips),
        "clips_valid": sum(1 for run in runs if "seconds" in run),
        "runs": runs,
        "failure_reasons": sorted(set(reasons)),
        "backend_runs_ok": backend_runs_ok,
        "instrumentation_leaked": instrumentation_leaked,
        "transcript_sha256": hashlib.sha256("\n".join(hashes).encode()).hexdigest(),
    }


def _stats(values, digits=3):
    clean = [float(v) for v in values if v is not None and math.isfinite(v)]
    if not clean:
        return None
    return {
        "count": len(clean),
        "median": round(statistics.median(clean), digits),
        "min": round(min(clean), digits),
        "max": round(max(clean), digits),
    }


def _device_summary(runs):
    valid = [run for run in runs if run["clips_valid"] == run["clips_attempted"]]
    hashes = {run["transcript_sha256"] for run in valid}
    return {
        "runs": runs,
        "valid_runs": len(valid),
        "failed_runs": len(runs) - len(valid),
        "wall_seconds": _stats([run["wall_seconds"] for run in valid]),
        "wer_percent": _stats([run["wer"] * 100 for run in valid if run["wer"] is not None]),
        "backend_runs_ok": bool(runs) and all(run["backend_runs_ok"] for run in runs),
        "transcript_hashes_stable": len(hashes) == 1 and bool(valid),
        "instrumentation_leaked": any(run["instrumentation_leaked"] for run in runs),
        "failure_reasons": sorted({r for run in runs for r in run["failure_reasons"]}),
    }


BLOCKER_LABELS = {
    "use_gpu_not_enabled": "vulkan_use_gpu_not_enabled",
    "vulkan_backend_not_selected": "vulkan_backend_not_selected",
    "vulkan_adapter_unmapped": "vulkan_adapter_unmapped",
    "vulkan_adapter_not_matched": "vulkan_adapter_not_matched",
    "vulkan_gpu_buffers_missing": "vulkan_gpu_buffers_missing",
    "vulkan_timings_missing": "vulkan_operation_evidence_missing",
    "vulkan_inference_ops_missing": "vulkan_inference_ops_missing",
    "use_gpu_not_disabled": "cpu_control_use_gpu_not_disabled",
    "cpu_control_selected_vulkan": "cpu_negative_control_shows_vulkan",
    "cpu_control_has_vulkan_buffers": "cpu_negative_control_has_vulkan_buffers",
    "cpu_control_cpu_buffers_missing": "cpu_negative_control_cpu_buffers_missing",
    "cpu_control_has_vulkan_ops": "cpu_negative_control_shows_vulkan",
    "invalid_transcription": "profiling_transcript_invalid",
    "invalid_timestamps": "profiling_transcript_invalid",
    "empty_transcript": "profiling_transcript_invalid",
    "engine_exit_nonzero": "profiling_engine_exit_nonzero",
    "engine_did_not_finish": "profiling_engine_did_not_finish",
}


def _blockers(profiling, devices):
    """Exact, fail-closed blockers: profiling reasons plus instrumentation leaks."""
    blockers = []
    for key in ("vulkan", "cpu_negative_control"):
        report = profiling[key]
        if not report["evidence_ok"]:
            blockers.extend(BLOCKER_LABELS.get(r, r) for r in report["reasons"])
    if devices["vulkan"]["instrumentation_leaked"] or devices["cpu"][
        "instrumentation_leaked"
    ]:
        blockers.append("profiling_instrumentation_leaked_into_timed_runs")
    return list(dict.fromkeys(blockers))


def run(args):
    args.engine = Path(args.engine)
    args.model = Path(args.model)
    args.clips = Path(args.clips)
    args.environment = dict(os.environ)
    for name in ("engine", "model", "clips"):
        if not getattr(args, name).exists():
            raise ValueError(f"{name} does not exist")
    engine_sha = _sha256(args.engine)
    model_sha = _sha256(args.model)
    if args.model_sha256 and args.model_sha256.lower() != model_sha:
        raise ValueError("model SHA-256 does not match --model-sha256")
    engine_sha_pinned = False
    if args.engine_sha256:
        if args.engine_sha256.lower() != engine_sha:
            raise ValueError("engine SHA-256 does not match --engine-sha256")
        engine_sha_pinned = True
    clips = _load_clips(args.clips, args.limit)
    if not clips:
        raise ValueError("no clips selected")
    for name, data in clips:
        ok, reason = _verify_clip(args.clips, name, data)
        if not ok:
            raise ValueError(f"clip rejected: {reason}")

    with tempfile.TemporaryDirectory(prefix="vulkan-asr-") as raw:
        temp = Path(raw)
        diagnostic_clip = clips[0]
        raw_profiling = {
            device: _profiling_run(args, diagnostic_clip, temp, device)
            for device in ("vulkan", "cpu")
        }
        sequences = []
        for repetition in range(1, args.repetitions + 1):
            order = ("vulkan", "cpu") if repetition % 2 else ("cpu", "vulkan")
            for device in order:
                sequences.append(_timed_device(args, clips, temp, device, repetition))

    profiling = {
        "separate_from_timings": True,
        "timed_phase_instrumented": False,
        "source": (
            "pinned ggml-vulkan timestamp-query logger "
            "(GGML_VK_PERF_LOGGER + GGML_VK_PERF_LOGGER_FREQUENCY)"
        ),
        "pinned_commit": PINNED_COMMIT,
        "vulkan": _public_profiling(raw_profiling["vulkan"]),
        "cpu_negative_control": _public_profiling(raw_profiling["cpu"]),
    }
    devices = {
        device: _device_summary([run for run in sequences if run["device"] == device])
        for device in ("vulkan", "cpu")
    }
    blockers = _blockers(profiling, devices)

    vulkan_wall = devices["vulkan"]["wall_seconds"]
    cpu_wall = devices["cpu"]["wall_seconds"]
    wall_reduction = (
        (cpu_wall["median"] - vulkan_wall["median"]) / cpu_wall["median"] * 100
        if vulkan_wall and cpu_wall and cpu_wall["median"]
        else None
    )
    vulkan_wer = devices["vulkan"]["wer_percent"]
    cpu_wer = devices["cpu"]["wer_percent"]
    wer_change = (
        vulkan_wer["median"] - cpu_wer["median"] if vulkan_wer and cpu_wer else None
    )
    repetitions_ok = all(
        devices[device]["valid_runs"] >= args.repetitions
        and devices[device]["backend_runs_ok"]
        for device in devices
    )
    wall_ok = wall_reduction is not None and wall_reduction >= args.min_wall_reduction_pct
    wer_ok = wer_change is not None and wer_change <= args.max_wer_degradation_pp
    overall = bool(repetitions_ok and wall_ok and wer_ok and not blockers)

    warnings = []
    for device in ("vulkan", "cpu"):
        if devices[device]["valid_runs"] and not devices[device]["transcript_hashes_stable"]:
            warnings.append(f"{device} transcript hashes differ across repetitions")
    if not raw_profiling["vulkan"]["parsed"]["devices"]:
        warnings.append(
            "adapter enumeration lines were absent; upstream logs them at DEBUG "
            "level during backend registration, so the adapter mapping fails closed"
        )
    timed_devices = {
        device: devices[device]["backend_runs_ok"] for device in devices
    }
    if not all(timed_devices.values()):
        warnings.append(
            "a timed repetition did not confirm its device route; treat its timing "
            "as unverified"
        )
    build_provenance = {
        "engine_sha256_pinned": engine_sha_pinned,
        "model_sha256_pinned": bool(args.model_sha256),
        "build_note": args.build_note or None,
        "provenance": (
            "verified" if engine_sha_pinned and args.model_sha256 else "labeled_only"
        ),
    }
    if build_provenance["provenance"] != "verified":
        warnings.append(
            "build/input provenance is labeled only; pass --engine-sha256 and "
            "--model-sha256 to verify pinned hashes"
        )

    return {
        "script": "compare_vulkan_asr",
        "script_version": SCRIPT_VERSION,
        "scope": {
            "one_executable": True,
            "same_model_and_decode_params": True,
            "profiling_separate_from_timings": True,
            "gpu_share_claim": (
                "operation-level offload evidence only; not a claim that all "
                "inference ran on the GPU"
            ),
            "integration": False,
            "gpu_default": False,
            "followup": "full-import qualification only; not an integration",
        },
        "inputs": {
            "engine_sha256": engine_sha,
            "model_sha256": model_sha,
            "model_sha256_pinned": bool(args.model_sha256),
            "build_note": args.build_note or None,
            "build": build_provenance,
            "clips": len(clips),
            "clips_sha256": [data.get("sha256") for _, data in clips],
            "clips_ok": True,
        },
        "params": {
            "language": "ru",
            "threads": args.threads,
            "processors": 1,
            "repetitions": args.repetitions,
            "adapter": args.adapter,
            "profiling_env": [PERF_LOGGER_ENV, PERF_FREQUENCY_ENV],
            "timed_env_has_profiling": False,
        },
        "profiling": profiling,
        "devices": devices,
        "warnings": warnings,
        "gate": {
            "min_wall_reduction_pct": args.min_wall_reduction_pct,
            "max_wer_degradation_pp": args.max_wer_degradation_pp,
            "required_repetitions": args.repetitions,
            "wall_reduction_pct": round(wall_reduction, 3)
            if wall_reduction is not None
            else None,
            "wer_degradation_pp": round(wer_change, 3) if wer_change is not None else None,
            "gates": {
                "repetitions_ok": repetitions_ok,
                "wall_ok": wall_ok,
                "wer_ok": wer_ok,
                "overall_pass": overall,
            },
            "blockers": blockers,
            "recommendation": (
                "qualify_full_import"
                if overall
                else "do_not_qualify: gates or offload evidence failed"
            ),
            "scope_note": "experiment only; no integration, GPU default, or release",
        },
    }


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True, help="whisper.cpp whisper-cli executable")
    parser.add_argument("--model", required=True, help="ggml model weights")
    parser.add_argument("--clips", required=True, help="directory with references.json")
    parser.add_argument("--output", required=True, help="new JSON summary destination")
    parser.add_argument("--adapter", required=True, help="expected physical GPU name")
    parser.add_argument("--repetitions", type=int, default=DEFAULT_REPETITIONS)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--min-transcript-words", type=int, default=1)
    parser.add_argument("--model-sha256", default="")
    parser.add_argument(
        "--engine-sha256",
        default="",
        help="expected SHA-256 of the engine binary; verifies pinned build provenance",
    )
    parser.add_argument(
        "--build-note",
        default="",
        help="recorded verbatim, e.g. whisper.cpp tag, Vulkan SDK and MSVC versions",
    )
    parser.add_argument(
        "--min-wall-reduction-pct", type=float, default=MIN_WALL_REDUCTION_PCT
    )
    parser.add_argument(
        "--max-wer-degradation-pp", type=float, default=MAX_WER_DEGRADATION_PP
    )
    parser.add_argument("--fail-on-gate", action="store_true")
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    return parser


def _write_report(destination, summary):
    """Write the report atomically so a failure never leaves a partial summary.

    The bytes go to a sibling temp file first and are then moved into place with
    ``os.replace``. A crash mid-write cannot leave a truncated JSON report.
    """

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temporary = destination.with_name(destination.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, destination)


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.repetitions < 1 or args.threads < 1 or args.timeout <= 0:
        print("compare_vulkan_asr: invalid numeric option", file=sys.stderr)
        return 3
    destination = Path(args.output)
    if destination.exists():
        print("compare_vulkan_asr: output already exists", file=sys.stderr)
        return 3
    try:
        summary = run(args)
    except ValueError as exc:
        print(f"compare_vulkan_asr: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("compare_vulkan_asr: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # Keep unexpected failures redacted.
        print(f"compare_vulkan_asr: internal error ({type(exc).__name__})", file=sys.stderr)
        return 3
    _write_report(destination, summary)
    print(json.dumps(summary, ensure_ascii=True))
    if summary["devices"]["vulkan"]["failed_runs"] or summary["devices"]["cpu"]["failed_runs"]:
        return 2
    if summary["gate"]["blockers"]:
        return 2
    if args.fail_on_gate and summary["gate"]["gates"]["overall_pass"] is not True:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
