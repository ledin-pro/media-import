#!/usr/bin/env python3
"""Self-contained synthetic tests for scripts/compare_vulkan_asr.py.

Run with: python scripts/test_compare_vulkan_asr.py
The fixtures reproduce the exact pinned whisper.cpp v1.9.6 log formats; the
fake engine stands in for the real binary, so no model, hardware, or network is
touched.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "compare_vulkan_asr", HERE / "compare_vulkan_asr.py"
)
assert SPEC and SPEC.loader
vulkan = importlib.util.module_from_spec(SPEC)
sys.modules["compare_vulkan_asr"] = vulkan
SPEC.loader.exec_module(vulkan)

PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"ok - {name}")
    else:
        FAIL += 1
        print(f"FAIL - {name}" + (f": {detail}" if detail else ""))


# Log fixtures copied from the pinned source formats. The adapter line is DEBUG
# level upstream, which is exactly why its absence must fail closed.
DEVICE_LINES = (
    "ggml_vulkan: 0 = Fake Radeon (TM) Graphics (fake-driver) | uma: 1 | rebar: 0 | "
    "fp16: 1 | bf16: 0 | fp4: 0 | warp size: 64 | shared memory: 65536 | int dot: 1 | "
    "matrix cores: none"
)
TIMINGS_BLOCK = (
    "----------------\n"
    "Vulkan Timings:\n"
    "MUL_MAT f16 m=3840 n=512 k=512: 4 x 1234.5678 us = 4938.2712 us (12.3456 GFLOPS/s)\n"
    "MUL_MAT_VEC f16 m=3840 n=1 k=512: 8 x 321.5 us = 2572.0 us (1.5 GFLOPS/s)\n"
    "ADD: 2 x 10.0 us = 20.0 us\n"
    "Total time: 7530.2712 us."
)

FAKE_ENGINE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys, time
    from pathlib import Path

    args = sys.argv[1:]
    no_gpu = "-ng" in args or "--no-gpu" in args
    mode = "cpu" if no_gpu else "vulkan"

    def opt(*names, default=None):
        for name in names:
            if name in args:
                return args[args.index(name) + 1]
        return default

    prefix = opt("-of")
    text = "привет мир"
    if os.environ.get("FAKE_WRONG_TRANSCRIPT") == mode:
        text = "совсем другой текст"
    if os.environ.get("FAKE_EMPTY_TRANSCRIPT") == mode:
        text = ""

    log = []
    if os.environ.get("FAKE_LOG"):
        with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as handle:
            handle.write(mode + "\\n")

    # Adapter enumeration is DEBUG level upstream; a release build may not
    # surface it, which the harness must treat as a hard failure.
    if not os.environ.get("FAKE_NO_DEVICE_LINES"):
        log.append(
            "ggml_vulkan: 0 = Fake Radeon (TM) Graphics (fake-driver) | uma: 1 | "
            "rebar: 0 | fp16: 1 | bf16: 0 | fp4: 0 | warp size: 64 | "
            "shared memory: 65536 | int dot: 1 | matrix cores: none"
        )
    log.append("whisper_init_with_params_no_state: use gpu    = %d" % (0 if no_gpu else 1))
    if no_gpu:
        log.append("whisper_model_load:           CPU total size =   100.00 MB")
        if os.environ.get("FAKE_CPU_VULKAN"):
            log.append("whisper_backend_init_gpu: using Vulkan0 backend")
            log.append("whisper_model_load:      Vulkan0 total size =   100.00 MB")
            if os.environ.get("GGML_VK_PERF_LOGGER") is not None:
                log.extend(os.environ["FAKE_TIMINGS_BLOCK"].splitlines())
    else:
        log.append("whisper_model_load:      Vulkan0 total size =   100.00 MB")
        log.append(
            "whisper_model_load:           CPU total size =    10.00 MB"
        )
        log.append("whisper_backend_init_gpu: using Vulkan0 backend")
        perf = (
            os.environ.get("GGML_VK_PERF_LOGGER") is not None
            or os.environ.get("FAKE_ALWAYS_TIMINGS") == "1"
        )
        if perf:
            if os.environ.get("FAKE_NO_TIMINGS"):
                pass
            elif os.environ.get("FAKE_ADD_ONLY_TIMINGS"):
                log.append("----------------")
                log.append("Vulkan Timings:")
                log.append("ADD: 2 x 10.0 us = 20.0 us")
                log.append("Total time: 20.0 us.")
            else:
                log.extend(os.environ["FAKE_TIMINGS_BLOCK"].splitlines())

    # Make the "warm" repetitions measurably different without real work.
    if os.environ.get("FAKE_SLEEP_" + mode.upper()):
        time.sleep(float(os.environ["FAKE_SLEEP_" + mode.upper()]))

    end = -1 if os.environ.get("FAKE_BAD_TIMESTAMP") == mode else 1500
    segments = [
        {
            "timestamps": {"from": "00:00:00,000", "to": "00:00:01,500"},
            "offsets": {"from": 0, "to": end},
            "text": " " + text,
        }
    ]
    Path(prefix + ".json").write_text(
        json.dumps({"transcription": segments}), encoding="utf-8"
    )
    print("\\n".join(log), file=sys.stderr)
    print(text)
    """
)


def write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def make_inputs(tmp: Path) -> tuple[Path, Path, Path]:
    clips = tmp / "clips"
    clips.mkdir()
    references = {}
    for name, reference in (("1.wav", "привет мир"), ("2.wav", "привет мир")):
        payload = b"RIFF" + name.encode()
        (clips / name).write_bytes(payload)
        references[name] = {
            "reference": reference,
            "samples": 80000,
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    (clips / "references.json").write_text(json.dumps(references), encoding="utf-8")
    model = tmp / "ggml-small.bin"
    model.write_bytes(b"fake-weights")
    return clips, model, tmp / "fake-engine"


def run_main(argv: list[str]) -> tuple[int, dict | None]:
    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = vulkan.main(argv)
    text = buffer.getvalue().strip()
    return code, json.loads(text) if text else None


def base_args(engine: Path, clips: Path, model: Path, output: Path) -> list[str]:
    return [
        "--engine",
        str(engine),
        "--model",
        str(model),
        "--clips",
        str(clips),
        "--output",
        str(output),
        "--repetitions",
        "3",
        "--threads",
        "2",
        "--timeout",
        "30",
        "--adapter",
        "Fake Radeon",
    ]


def set_env(**values: str) -> None:
    os.environ.update({key: value for key, value in values.items()})


def clear_env(*keys: str) -> None:
    for key in keys:
        os.environ.pop(key, None)


def main() -> int:
    set_env(FAKE_TIMINGS_BLOCK=TIMINGS_BLOCK)
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        clips, model, engine = make_inputs(tmp)
        engine = write_executable(engine, FAKE_ENGINE)
        digest = hashlib.sha256(model.read_bytes()).hexdigest()

        # --- Shared WER normalization (same convention as the external engine) ---
        check(
            "words normalize case, punctuation and ё",
            vulkan.words("Привет, Ёлка! WORLD") == ["привет", "елка", "world"],
        )
        check("distance is symmetric", vulkan.distance(["a", "b"], ["b"]) == 1)

        # --- Pinned timing parser ---
        timings = vulkan.parse_timings(TIMINGS_BLOCK)
        check("timing block count parsed", timings["blocks"] == 1)
        check("all timing ops parsed", timings["op_count"] == 3, str(timings["op_count"]))
        check(
            "mul_mat counted as inference",
            timings["inference_op_count"] == 2,
            str(timings["inference_ops"]),
        )
        check(
            "gflops parsed when present",
            "MUL_MAT f16 m=3840 n=512 k=512" in timings["inference_ops"]
            and timings["inference_total_us"] > 0,
        )
        check("total time parsed", timings["total_us"] == 7530.2712)
        check(
            "scientific and integer timings parse",
            vulkan.parse_timings(
                "----------------\nVulkan Timings:\n"
                "MUL_MAT_VEC f16 m=3840 n=1 k=512: 8 x 3.2e+02 us = 2572 us\n"
                "ADD: 2 x 10 us = 20 us\nTotal time: 2592 us."
            )["inference_op_count"]
            == 1,
        )
        check(
            "no timing block is empty",
            vulkan.parse_timings("whisper_model_load: loading\n")["blocks"] == 0,
        )
        check(
            "add-only block has no inference op",
            vulkan.parse_timings(
                "----------------\nVulkan Timings:\nADD: 2 x 10.0 us = 20.0 us\n"
                "Total time: 20.0 us."
            )["inference_op_count"]
            == 0,
        )

        # --- Pinned backend/buffer parser ---
        parsed = vulkan.parse_log(
            DEVICE_LINES
            + "\nwhisper_init_with_params_no_state: use gpu    = 1\n"
            "whisper_model_load:      Vulkan0 total size =   100.00 MB\n"
            "whisper_backend_init_gpu: using Vulkan0 backend\n"
            + TIMINGS_BLOCK
        )
        check("selected backend parsed", parsed["using_backend"] == "Vulkan0")
        check("selected adapter mapped", parsed["selected_name"] == "Fake Radeon (TM) Graphics")
        check("vulkan buffers detected", parsed["vulkan_buffers"] == ["Vulkan0"])
        check(
            "vulkan operation evidence passes",
            vulkan.vulkan_evidence_reasons(parsed, "Fake Radeon") == [],
            str(vulkan.vulkan_evidence_reasons(parsed, "Fake Radeon")),
        )
        check(
            "adapter match ignores spacing and case",
            vulkan.adapter_matches("AMD Radeon (TM) Graphics", "amd radeon(tm) graphics")
            and vulkan.adapter_matches("AMD Radeon(TM) Graphics", "AMD Radeon (TM) Graphics"),
        )
        check(
            "adapter match rejects a different device",
            not vulkan.adapter_matches("AMD Radeon(TM) Graphics", "NVIDIA"),
        )
        check(
            "wrong adapter fails closed",
            "vulkan_adapter_not_matched"
            in vulkan.vulkan_evidence_reasons(parsed, "NVIDIA"),
        )

        # --- Fail-closed negative control ---
        cpu_log = (
            "whisper_init_with_params_no_state: use gpu    = 0\n"
            "whisper_model_load:           CPU total size =   100.00 MB\n"
        )
        cpu_parsed = vulkan.parse_log(cpu_log)
        check(
            "clean cpu control passes",
            vulkan.cpu_control_reasons(cpu_parsed) == [],
            str(vulkan.cpu_control_reasons(cpu_parsed)),
        )
        leaked = vulkan.parse_log(
            cpu_log
            + "whisper_backend_init_gpu: using Vulkan0 backend\n"
            "whisper_model_load:      Vulkan0 total size =   100.00 MB\n"
            + TIMINGS_BLOCK
        )
        leaked_reasons = vulkan.cpu_control_reasons(leaked)
        check(
            "cpu control with Vulkan ops fails",
            "cpu_control_has_vulkan_ops" in leaked_reasons,
            str(leaked_reasons),
        )
        no_cpu_buffer = vulkan.parse_log(
            "whisper_init_with_params_no_state: use gpu    = 0\n"
        )
        check(
            "cpu control without CPU buffers fails",
            "cpu_control_cpu_buffers_missing" in vulkan.cpu_control_reasons(no_cpu_buffer),
        )

        # --- Enumeration alone is not evidence ---
        enumeration_only = vulkan.parse_log(
            DEVICE_LINES
            + "\nwhisper_init_with_params_no_state: use gpu    = 1\n"
            "whisper_model_load:      Vulkan0 total size =   100.00 MB\n"
            "whisper_backend_init_gpu: using Vulkan0 backend\n"
        )
        check(
            "backend selection without ops is not enough",
            "vulkan_timings_missing"
            in vulkan.vulkan_evidence_reasons(enumeration_only, "Fake Radeon"),
        )
        no_device = vulkan.parse_log(
            "whisper_init_with_params_no_state: use gpu    = 1\n"
            "whisper_model_load:      Vulkan0 total size =   100.00 MB\n"
            "whisper_backend_init_gpu: using Vulkan0 backend\n" + TIMINGS_BLOCK
        )
        check(
            "missing device mapping fails closed",
            "vulkan_adapter_unmapped"
            in vulkan.vulkan_evidence_reasons(no_device, "Fake Radeon"),
        )

        # --- Timestamp validation ---
        good = [{"offsets": {"from": 0, "to": 1500}, "text": " hi"}]
        check("good segments valid", vulkan.validate_segments(good, 5.0, 1) == [])
        check(
            "negative end rejected",
            vulkan.validate_segments(
                [{"offsets": {"from": 0, "to": -1}, "text": " hi"}], 5.0, 1
            )
            != [],
        )
        check(
            "segment beyond audio rejected",
            vulkan.validate_segments(
                [{"offsets": {"from": 0, "to": 9000}, "text": " hi"}], 5.0, 1
            )
            != [],
        )

        # --- Timed route check: INFO-level facts only, adapter line optional ---
        timed_ok = vulkan.parse_log(
            "whisper_init_with_params_no_state: use gpu    = 1\n"
            "whisper_model_load:      Vulkan0 total size =   100.00 MB\n"
            "whisper_backend_init_gpu: using Vulkan0 backend\n"
        )
        check(
            "timed route passes without DEBUG adapter line",
            vulkan.timed_route_reasons(timed_ok, "vulkan") == [],
            str(vulkan.timed_route_reasons(timed_ok, "vulkan")),
        )
        fell_back = vulkan.parse_log(
            "whisper_init_with_params_no_state: use gpu    = 1\n"
            "whisper_backend_init_gpu: no GPU found\n"
        )
        check(
            "timed route fails on silent CPU fallback",
            "vulkan_backend_not_selected"
            in vulkan.timed_route_reasons(fell_back, "vulkan"),
        )
        check(
            "timed CPU route fails if Vulkan selected",
            "cpu_control_selected_vulkan"
            in vulkan.timed_route_reasons(timed_ok, "cpu"),
        )

        # --- Configuration errors are exit 3 with no summary ---
        code, summary = run_main(
            base_args(engine, clips, model, tmp / "bad-hash.json")
            + ["--model-sha256", "0" * 64]
        )
        check("model hash mismatch exits 3", code == 3, str(code))
        check("model hash mismatch emits no summary", summary is None)

        bad_clips = tmp / "bad-clips"
        bad_clips.mkdir()
        (bad_clips / "1.wav").write_bytes(b"tampered")
        (bad_clips / "references.json").write_text(
            json.dumps(
                {
                    "1.wav": {
                        "reference": "привет мир",
                        "samples": 80000,
                        "sha256": hashlib.sha256(b"original").hexdigest(),
                    }
                }
            ),
            encoding="utf-8",
        )
        code, _ = run_main(base_args(engine, bad_clips, model, tmp / "bad-clips.json"))
        check("clip hash mismatch exits 3", code == 3, str(code))

        # --- Full passing comparison ---
        output = tmp / "summary.json"
        log = tmp / "order.log"
        set_env(FAKE_SLEEP_VULKAN="0.01", FAKE_SLEEP_CPU="0.25", FAKE_LOG=str(log))
        try:
            code, summary = run_main(
                base_args(engine, clips, model, output)
                + ["--model-sha256", digest, "--build-note", "whisper.cpp test tag"]
            )
        finally:
            clear_env(
                "FAKE_SLEEP_VULKAN",
                "FAKE_SLEEP_CPU",
                "FAKE_LOG",
            )
        check("passing comparison exits 0", code == 0, str(code))
        assert summary is not None

        order = log.read_text(encoding="utf-8").split()
        timed_order = order[2:]  # first two entries are the profiling runs
        check(
            "repetitions alternate device order",
            timed_order
            == ["vulkan", "vulkan", "cpu", "cpu", "cpu", "cpu", "vulkan", "vulkan",
                "vulkan", "vulkan", "cpu", "cpu"],
            str(order),
        )
        check(
            "three timed repetitions per device",
            len(summary["devices"]["vulkan"]["runs"]) == 3
            and len(summary["devices"]["cpu"]["runs"]) == 3,
        )
        check(
            "profiling is separate from timings",
            summary["profiling"]["separate_from_timings"] is True
            and summary["profiling"]["timed_phase_instrumented"] is False,
        )
        check(
            "profiling records pinned commit",
            summary["profiling"]["pinned_commit"] == vulkan.PINNED_COMMIT,
        )
        check(
            "diagnostics prove operation-level GPU work",
            summary["profiling"]["vulkan"]["evidence_ok"] is True
            and summary["profiling"]["vulkan"]["timings"]["inference_op_count"] > 0,
            str(summary["profiling"]["vulkan"]),
        )
        check(
            "operation evidence names a matmul",
            any(
                "MUL_MAT" in name
                for name in summary["profiling"]["vulkan"]["timings"]["inference_ops"]
            ),
        )
        check(
            "cpu negative control is clean",
            summary["profiling"]["cpu_negative_control"]["evidence_ok"] is True,
        )
        check(
            "timed runs prove device route without profiler",
            summary["devices"]["vulkan"]["backend_runs_ok"] is True
            and summary["devices"]["cpu"]["backend_runs_ok"] is True,
        )
        check(
            "profiling instrumentation never leaked into timed runs",
            summary["devices"]["vulkan"]["instrumentation_leaked"] is False
            and "profiling_instrumentation_leaked_into_timed_runs"
            not in summary["gate"]["blockers"],
        )
        check(
            "wall reduction gate passes",
            summary["gate"]["wall_reduction_pct"] > 20
            and summary["gate"]["gates"]["wall_ok"] is True,
            str(summary["gate"]),
        )
        check(
            "wer gate passes on paired clips",
            summary["gate"]["wer_degradation_pp"] <= 2
            and summary["gate"]["gates"]["wer_ok"] is True,
        )
        check(
            "overall gate passes",
            summary["gate"]["gates"]["overall_pass"] is True,
            str(summary["gate"]["blockers"]),
        )
        check(
            "input hashes recorded",
            summary["inputs"]["engine_sha256"] == hashlib.sha256(engine.read_bytes()).hexdigest()
            and summary["inputs"]["model_sha256"] == digest
            and summary["inputs"]["clips_ok"] is True,
        )
        check(
            "build note recorded",
            summary["inputs"]["build_note"] == "whisper.cpp test tag",
        )
        check(
            "transcript hashes stable across repetitions",
            summary["devices"]["vulkan"]["transcript_hashes_stable"] is True
            and summary["devices"]["cpu"]["transcript_hashes_stable"] is True,
        )
        check(
            "claim is operation-level, not full GPU share",
            "operation-level" in summary["scope"]["gpu_share_claim"],
        )
        check("no temp path leaked", str(tmp) not in json.dumps(summary))
        check("summary written", output.is_file())

        # --- Fail-closed regressions ---
        set_env(FAKE_NO_TIMINGS="1")
        try:
            code, missing = run_main(base_args(engine, clips, model, tmp / "no-timings.json"))
        finally:
            clear_env("FAKE_NO_TIMINGS")
        assert missing is not None
        check("no operation timings exits 2", code == 2, str(code))
        check(
            "no operation timings is an explicit blocker",
            "vulkan_operation_evidence_missing" in missing["gate"]["blockers"],
            str(missing["gate"]["blockers"]),
        )
        check(
            "no operation timings cannot pass",
            missing["gate"]["gates"]["overall_pass"] is False,
        )

        set_env(FAKE_ADD_ONLY_TIMINGS="1")
        try:
            code, add_only = run_main(base_args(engine, clips, model, tmp / "add-only.json"))
        finally:
            clear_env("FAKE_ADD_ONLY_TIMINGS")
        assert add_only is not None
        check("non-inference timings exit 2", code == 2, str(code))
        check(
            "non-inference timings block on inference ops",
            "vulkan_inference_ops_missing" in add_only["gate"]["blockers"],
            str(add_only["gate"]["blockers"]),
        )

        set_env(FAKE_NO_DEVICE_LINES="1")
        try:
            code, unmapped = run_main(base_args(engine, clips, model, tmp / "unmapped.json"))
        finally:
            clear_env("FAKE_NO_DEVICE_LINES")
        assert unmapped is not None
        check("missing adapter mapping exits 2", code == 2, str(code))
        check(
            "missing adapter mapping fails closed",
            "vulkan_adapter_unmapped" in unmapped["gate"]["blockers"],
            str(unmapped["gate"]["blockers"]),
        )
        check(
            "missing adapter mapping warns",
            any("fails closed" in warning for warning in unmapped["warnings"]),
            str(unmapped["warnings"]),
        )

        code, mismatch = run_main(
            base_args(engine, clips, model, tmp / "adapter.json") + ["--adapter", "NVIDIA"]
        )
        assert mismatch is not None
        check("adapter mismatch exits 2", code == 2, str(code))
        check(
            "adapter mismatch blocker",
            "vulkan_adapter_not_matched" in mismatch["gate"]["blockers"],
            str(mismatch["gate"]["blockers"]),
        )

        set_env(FAKE_CPU_VULKAN="1")
        try:
            code, leak = run_main(base_args(engine, clips, model, tmp / "leak.json"))
        finally:
            clear_env("FAKE_CPU_VULKAN")
        assert leak is not None
        check("cpu control running Vulkan exits 2", code == 2, str(code))
        check(
            "cpu control Vulkan leak recorded",
            "cpu_negative_control_shows_vulkan" in leak["gate"]["blockers"],
            str(leak["gate"]["blockers"]),
        )

        # --- Instrumentation leak is fail-closed ---
        set_env(FAKE_ALWAYS_TIMINGS="1")
        try:
            code, leaked = run_main(base_args(engine, clips, model, tmp / "leaked.json"))
        finally:
            clear_env("FAKE_ALWAYS_TIMINGS")
        assert leaked is not None
        check("leaked profiler output exits 2", code == 2, str(code))
        check(
            "leaked profiler output is an explicit blocker",
            "profiling_instrumentation_leaked_into_timed_runs"
            in leaked["gate"]["blockers"],
            str(leaked["gate"]["blockers"]),
        )
        check(
            "leaked profiler output cannot pass the gate",
            leaked["gate"]["gates"]["overall_pass"] is False,
        )

        # --- Timing / accuracy gates ---
        set_env(FAKE_SLEEP_VULKAN="0.05", FAKE_SLEEP_CPU="0.05")
        try:
            slow_code, slow = run_main(
                base_args(engine, clips, model, tmp / "slow.json") + ["--fail-on-gate"]
            )
        finally:
            clear_env("FAKE_SLEEP_VULKAN", "FAKE_SLEEP_CPU")
        assert slow is not None
        check("equal speed fails wall gate", slow["gate"]["gates"]["wall_ok"] is False)
        check("equal speed keeps wer gate true", slow["gate"]["gates"]["wer_ok"] is True)
        check("fail-on-gate exits 1", slow_code == 1, str(slow_code))

        set_env(FAKE_WRONG_TRANSCRIPT="vulkan")
        try:
            wer_code, wer = run_main(
                base_args(engine, clips, model, tmp / "wer.json") + ["--fail-on-gate"]
            )
        finally:
            clear_env("FAKE_WRONG_TRANSCRIPT")
        assert wer is not None
        check("wrong Vulkan transcript fails wer gate", wer["gate"]["gates"]["wer_ok"] is False)
        check("wer regression exits 1", wer_code == 1, str(wer_code))

        # --- Invalid timestamps and empty transcript ---
        set_env(FAKE_BAD_TIMESTAMP="cpu")
        try:
            code, bad = run_main(base_args(engine, clips, model, tmp / "bad.json"))
        finally:
            clear_env("FAKE_BAD_TIMESTAMP")
        assert bad is not None
        check("bad timestamps exit 2", code == 2, str(code))
        check(
            "bad timestamp reason recorded",
            any(
                "invalid_timestamps" in reason
                for run in bad["devices"]["cpu"]["runs"]
                for reason in run["failure_reasons"]
            ),
        )

        set_env(FAKE_EMPTY_TRANSCRIPT="vulkan")
        try:
            code, empty = run_main(base_args(engine, clips, model, tmp / "empty.json"))
        finally:
            clear_env("FAKE_EMPTY_TRANSCRIPT")
        assert empty is not None
        check("empty transcript exits 2", code == 2, str(code))

        # --- --limit ---
        code, limited = run_main(
            base_args(engine, clips, model, tmp / "limited.json") + ["--limit", "1"]
        )
        assert limited is not None
        check(
            "limit restricts clip count",
            limited["devices"]["vulkan"]["runs"][0]["clips_attempted"] == 1,
        )

        # --- Provenance: verified pins vs. labeled-only ---
        set_env(FAKE_SLEEP_VULKAN="0.01", FAKE_SLEEP_CPU="0.25")
        try:
            engine_digest = hashlib.sha256(engine.read_bytes()).hexdigest()
            code, pinned = run_main(
                base_args(engine, clips, model, tmp / "pinned.json")
                + [
                    "--build-note",
                    "whisper.cpp v1.9.6 96ec4d9",
                    "--model-sha256",
                    digest,
                    "--engine-sha256",
                    engine_digest,
                ]
            )
        finally:
            clear_env("FAKE_SLEEP_VULKAN", "FAKE_SLEEP_CPU")
        assert pinned is not None
        check(
            "build provenance records engine hash",
            pinned["inputs"]["engine_sha256"] == engine_digest,
        )
        check(
            "matching build pin is verified",
            pinned["inputs"]["build"]["engine_sha256_pinned"] is True,
            str(pinned["inputs"]["build"]),
        )
        check(
            "matching build pin is labeled verified",
            pinned["inputs"]["build"]["provenance"] == "verified",
            str(pinned["inputs"]["build"]),
        )
        code, wrong_pin = run_main(
            base_args(engine, clips, model, tmp / "pin-mismatch.json")
            + ["--engine-sha256", "0" * 64]
        )
        check("engine pin mismatch exits 3", code == 3, str(code))

        set_env(FAKE_SLEEP_VULKAN="0.01", FAKE_SLEEP_CPU="0.25")
        try:
            code, labeled = run_main(
                base_args(engine, clips, model, tmp / "labeled.json")
                + ["--build-note", "unverified local build"]
            )
        finally:
            clear_env("FAKE_SLEEP_VULKAN", "FAKE_SLEEP_CPU")
        assert labeled is not None
        check(
            "unpinned build is labeled, not verified",
            labeled["inputs"]["build"]["provenance"] == "labeled_only"
            and labeled["inputs"]["build"]["engine_sha256_pinned"] is False,
            str(labeled["inputs"]["build"]),
        )
        check(
            "unpinned build is flagged in warnings",
            any("provenance" in warning for warning in labeled["warnings"]),
            str(labeled["warnings"]),
        )

        # --- Atomic report write: a failing write leaves no partial summary ---
        atomic_dir = tmp / "atomic"
        atomic_dir.mkdir()
        target = atomic_dir / "summary.json"
        target.write_text("preexisting", encoding="utf-8")
        vulkan._write_report(target, {"ok": True})
        check(
            "report write replaces atomically",
            json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
            and not list(atomic_dir.glob("*.tmp")),
            str(list(atomic_dir.iterdir())),
        )

    clear_env("FAKE_TIMINGS_BLOCK")
    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
