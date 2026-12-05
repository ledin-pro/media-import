#!/usr/bin/env python3
"""Self-contained synthetic tests for scripts/benchmark_asr.py.

Run with: python scripts/test_benchmark_asr.py
These tests use a fake media-import executable and generated media metadata;
they never touch real recordings, models, or networks.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import textwrap
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("benchmark_asr", HERE / "benchmark_asr.py")
assert SPEC and SPEC.loader
bench = importlib.util.module_from_spec(SPEC)
sys.modules["benchmark_asr"] = bench
SPEC.loader.exec_module(bench)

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


FAKE_MEDIA_IMPORT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    from datetime import datetime, timezone
    from pathlib import Path

    args = sys.argv[1:]
    if args and args[0] == "--fail":
        sys.exit(2)
    if args and args[0] == "--hang":
        import time
        time.sleep(60)
    import time as _time
    _time.sleep(0.15)
    if args and args[0] == "--empty":
        transcript = ""
    else:
        transcript = "# Recording\\n\\n## Content\\n\\nThe quick brown fox jumps"

    def opt(name, default=None):
        if name in args:
            return args[args.index(name) + 1]
        return default

    vault = Path(opt("--vault-root"))
    output_dir = opt("--output-dir", "out")
    out = vault / output_dir
    out.mkdir(parents=True, exist_ok=True)
    marker = out / "manifest.json"
    now = datetime.now(timezone.utc).isoformat()
    created = now
    if marker.exists():
        try:
            created = json.loads(marker.read_text())["created_at"]
        except Exception:
            pass
    source = Path(args[0]).name if args else "audio.mp3"
    md = out / "recording.md"
    md.write_text(
        '---\\n'
        'type: "source"\\n'
        'importer: "media-import"\\n'
        'status: "complete"\\n'
        '---\\n\\n' + transcript + "\\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": 1,
        "created_at": created,
        "updated_at": now,
        "items": [
            {
                "source_path": source,
                "kind": "media",
                "status": "complete",
                "output_path": md.name,
                "events": [
                    {"track": {"start_time": 0.0, "end_time": 1.5}},
                    {"track": {"start_time": 2.0, "end_time": 3.0}},
                ],
            }
        ],
    }
    marker.write_text(json.dumps(manifest), encoding="utf-8")
    print(json.dumps({"message": "Import completed"}))
    """
)


def write_fake(tmp: Path) -> Path:
    path = tmp / "fake_media_import"
    path.write_text(FAKE_MEDIA_IMPORT, encoding="utf-8")
    path.chmod(0o755)
    return path


def make_audio(tmp: Path) -> Path:
    path = tmp / "audio.mp3"
    path.write_bytes(b"\x00" * 16)
    return path


def make_cache(tmp: Path) -> Path:
    cache = tmp / "models"
    (cache / "hub").mkdir(parents=True)
    (cache / "hub" / "marker").write_text("prewarmed", encoding="utf-8")
    return cache


def run_main(argv: list[str]) -> tuple[int, dict | None]:
    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = bench.main(argv)
    text = buffer.getvalue().strip()
    return code, json.loads(text) if text else None


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        fake = write_fake(tmp)
        audio = make_audio(tmp)
        cache = make_cache(tmp)

        # Normalization
        text = '---\nimporter: "media-import"\n---\n\n# T\n\nHi [time: 0:01] [[asset.png]] world'
        check(
            "normalize strips frontmatter, time, wikilinks",
            bench.normalize_words(text) == ["hi", "world"],
            str(bench.normalize_words(text)),
        )

        # WER
        result = bench.word_error_rate(["a", "b", "c", "d"], ["a", "b", "x", "d"])
        check("WER is 0.25", result is not None and abs(result["wer"] - 0.25) < 1e-9)
        check("WER empty reference is None", bench.word_error_rate([], ["a"]) is None)

        # Candidate parsing
        candidate = bench.parse_candidate(
            {
                "name": "candidate-a",
                "args": ["--transcription-provider", "docling-mlx"],
                "env": {"MEDIA_IMPORT_TRANSCRIPTION_MODEL": "whisper_turbo"},
            }
        )
        check("candidate parsed", candidate.args == ("--transcription-provider", "docling-mlx"))
        for bad in (
            {"name": "bad name"},
            {"name": "ok", "args": ["--output-dir", "x"]},
            {"name": "ok", "args": ["--transcription-timeout-seconds", "60"]},
            {"name": "ok", "env": {"MEDIA_IMPORT_VISION_API_KEY": "secret"}},
            {"name": "ok", "env": {"HOME": "/tmp"}},
        ):
            try:
                bench.parse_candidate(bad)
                check(f"rejects {bad}", False)
            except bench.BenchmarkError:
                check(f"rejects {bad}", True)

        # Optional drift guard: every allowed flag must exist on the real CLI.
        try:
            sys.path.insert(0, str(HERE.parent / "src"))
            from pro.ledin.media_import.cli import _parser as real_parser
        except Exception:
            print("skip - real CLI not importable; flag drift check skipped")
        else:
            import_options: set[str] = set()
            for action in real_parser()._subparsers._group_actions:  # type: ignore[attr-defined]
                for name, sub in action.choices.items():
                    if name == "import":
                        import_options = {
                            option
                            for sub_action in sub._actions  # type: ignore[attr-defined]
                            for option in sub_action.option_strings
                        }
            missing = set(bench.ALLOWED_ARGUMENTS) - import_options
            check("allowed flags exist on real CLI", not missing, str(missing))

        # Verification of a real run output produced by the fake
        vault = tmp / "verify"
        command = [
            str(fake),
            "import",
            str(audio),
            "--vault-root",
            str(vault),
            "--output-dir",
            "out",
        ]
        out = bench.execute_run(
            command, environment=dict(os.environ), timeout_seconds=30, passthrough=True
        )
        check("fake run exits 0", out.returncode == 0, str(out.returncode))
        start, end = 0.0, datetime.now(UTC).timestamp()
        verification = bench.verify_run(
            vault / "out",
            run_start=start,
            run_end=end,
            min_transcript_words=1,
            duration_seconds=10.0,
        )
        check("valid run verifies", verification.valid, str(verification.reasons))
        check("transcript words counted", verification.transcript_words == 5)

        # Timeout handling kills and returns quickly
        import time

        started = time.perf_counter()
        timeout_outcome = bench.execute_run(
            [str(fake), "--hang"],
            environment=dict(os.environ),
            timeout_seconds=0.5,
            passthrough=False,
        )
        elapsed = time.perf_counter() - started
        check("timeout flagged", timeout_outcome.timed_out)
        check("timeout returns promptly", elapsed < 20, f"{elapsed:.1f}s")
        check("timeout cleanup reported", timeout_outcome.cleanup is not None)

        # Full benchmark summary (non-smoke, 3 reps, baseline comparison)
        manifest_path = tmp / "bench.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "audio": str(audio),
                    "model_cache_dir": str(cache),
                    "repetitions": 3,
                    "timeout_seconds": 20,
                    "baseline": "base",
                    "candidates": [
                        {"name": "base"},
                        {
                            "name": "fast",
                            "args": ["--transcription-provider", "docling-mlx"],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        summary_path = tmp / "summary.json"
        code, summary = run_main(
            [
                "--manifest",
                str(manifest_path),
                "--media-import",
                str(fake),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--summary-out",
                str(summary_path),
            ]
        )
        check("benchmark exits 0", code == 0, str(code))
        assert summary is not None
        check("two candidates summarized", len(summary["candidates"]) == 2)
        base = summary["candidates"][0]
        check("three runs recorded", len(base["runs"]) == 3)
        check("steady stats have median", base["steady_state"]["wall_seconds"]["median"] > 0)
        check("summary written", summary_path.is_file())
        check(
            "manifest fallback marks duration source",
            summary["media_seconds_source"] == "manifest_fallback",
        )
        check("no reference means WER gate incomplete", summary["reference"]["used"] is False)
        check("script records zero API calls", summary["script_api_calls"] == 0)
        # Confirm no absolute temp paths leaked into the summary
        blob = json.dumps(summary)
        check("no temp path leaked", str(tmp) not in blob)
        check("no audio filename leaked", "audio.mp3" not in blob)

        # Gate evaluation with reference text
        reference = tmp / "reference.txt"
        reference.write_text(
            "The quick brown fox jumps", encoding="utf-8"
        )
        execute_run = bench.execute_run

        def run_with_equal_timing(*args, **kwargs):
            return replace(execute_run(*args, **kwargs), wall_seconds=1.0)

        # Keep the real process/manifest checks, but don't let runner jitter
        # decide whether two equivalent candidates clear the speed threshold.
        with patch.object(bench, "execute_run", run_with_equal_timing):
            gate_code, gate_summary = run_main(
                [
                    "--manifest",
                    str(manifest_path),
                    "--media-import",
                    str(fake),
                    "--ffprobe",
                    "/nonexistent-ffprobe",
                    "--reference-text",
                    str(reference),
                    "--fail-on-gate",
                ]
            )
        assert gate_summary is not None
        comparison = gate_summary["comparison"]
        fast_gate = comparison["candidates"]["fast"]["gates"]
        check("WER computed from reference", fast_gate["wer_ok"] is True)
        check(
            "identical timing fails 20% wall gate",
            comparison["candidates"]["fast"]["gates"]["overall_pass"] is False,
        )
        check("fail-on-gate returns 1", gate_code == 1, str(gate_code))

        # Smoke mode: single run, gates not claimed
        smoke_code, smoke_summary = run_main(
            [
                "--manifest",
                str(manifest_path),
                "--media-import",
                str(fake),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--smoke",
                "--fail-on-gate",
            ]
        )
        assert smoke_summary is not None
        check("smoke runs once", len(smoke_summary["candidates"][0]["runs"]) == 1)
        check("smoke does not fail on gates", smoke_code == 0, str(smoke_code))
        check(
            "smoke makes no gate claim",
            smoke_summary["comparison"]["candidates"]["fast"]["gates"]["overall_pass"] is None,
        )

        # Cold cache: first run separated from steady state
        cold_code, cold_summary = run_main(
            [
                "--manifest",
                str(manifest_path),
                "--media-import",
                str(fake),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--cold-model-cache",
            ]
        )
        assert cold_summary is not None
        cold_base = cold_summary["candidates"][0]
        check(
            "cold cache run recorded empty model cache",
            cold_base["runs"][0]["model_cache"] == "empty",
        )
        check(
            "cold cache later runs use shared cache",
            cold_base["runs"][1]["model_cache"] == "shared",
        )
        check("cold cache steady excludes first", cold_base["steady_state"]["run_count"] == 2)
        check("cold cache marker set", cold_base["steady_state"]["excludes_first_run"] is True)

        # The gate counts three *warm* runs. With a cold first run, three
        # repetitions are only two usable warm measurements, so the gate must
        # not claim three.
        cold_gate_manifest = tmp / "bench-cold-gate.json"
        cold_gate_manifest.write_text(
            json.dumps(
                {
                    "audio": str(audio),
                    "model_cache_dir": str(cache),
                    "repetitions": 3,
                    "timeout_seconds": 20,
                    "baseline": "base",
                    "cold_model_cache": True,
                    "candidates": [{"name": "base"}, {"name": "fast"}],
                }
            ),
            encoding="utf-8",
        )
        cold_gate_code, cold_gate_summary = run_main(
            [
                "--manifest",
                str(cold_gate_manifest),
                "--media-import",
                str(fake),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--reference-text",
                str(reference),
                "--fail-on-gate",
            ]
        )
        assert cold_gate_summary is not None
        cold_gates = cold_gate_summary["comparison"]["candidates"]["fast"]["gates"]
        check(
            "cold + two warm runs do not satisfy the three-warm-run gate",
            cold_gates["repetitions_ok"] is False,
            str(cold_gates),
        )
        check(
            "incomplete repetitions fail --fail-on-gate",
            cold_gate_code == 1,
            str(cold_gate_code),
        )

        four_warm_manifest = tmp / "bench-four-warm.json"
        four_warm_manifest.write_text(
            json.dumps(
                {
                    "audio": str(audio),
                    "model_cache_dir": str(cache),
                    "repetitions": 4,
                    "timeout_seconds": 20,
                    "baseline": "base",
                    "cold_model_cache": True,
                    "candidates": [{"name": "base"}, {"name": "fast"}],
                }
            ),
            encoding="utf-8",
        )
        _, four_warm_summary = run_main(
            [
                "--manifest",
                str(four_warm_manifest),
                "--media-import",
                str(fake),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--reference-text",
                str(reference),
            ]
        )
        assert four_warm_summary is not None
        four_gates = four_warm_summary["comparison"]["candidates"]["fast"]["gates"]
        check(
            "cold + three warm runs satisfy the gate",
            four_gates["repetitions_ok"] is True,
            str(four_gates),
        )

        # Failure propagation: nonzero exit -> exit 2
        failing = tmp / "failing"
        failing.write_text(
            "#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n", encoding="utf-8"
        )
        failing.chmod(0o755)
        fail_code, fail_summary = run_main(
            [
                "--audio",
                str(audio),
                "--model-cache-dir",
                str(cache),
                "--candidate-json",
                json.dumps({"name": "broken"}),
                "--media-import",
                str(failing),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--repetitions",
                "1",
                "--timeout-seconds",
                "10",
            ]
        )
        check("failed runs return 2", fail_code == 2, str(fail_code))
        assert fail_summary is not None
        check(
            "failure records exit code",
            fail_summary["candidates"][0]["runs"][0]["exit_code"] == 2,
        )

        # Empty transcript is invalid
        empty = tmp / "empty"
        empty.write_text(
            FAKE_MEDIA_IMPORT.replace("if args and args[0] == \"--empty\"", "if True"),
            encoding="utf-8",
        )
        empty.chmod(0o755)
        empty_code, empty_summary = run_main(
            [
                "--audio",
                str(audio),
                "--model-cache-dir",
                str(cache),
                "--candidate-json",
                json.dumps({"name": "empty"}),
                "--media-import",
                str(empty),
                "--ffprobe",
                "/nonexistent-ffprobe",
                "--repetitions",
                "1",
                "--timeout-seconds",
                "10",
            ]
        )
        check("empty transcript is invalid", empty_code == 2, str(empty_code))
        assert empty_summary is not None
        check(
            "empty transcript reason recorded",
            "empty_transcript" in empty_summary["candidates"][0]["runs"][0]["failure_reasons"],
        )

    print(f"\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
