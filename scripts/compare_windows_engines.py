"""Compare portable whisper.cpp CPU and Const-me D3D11 on public FLEURS clips."""

import argparse
import json
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path


def words(text: str) -> list[str]:
    return re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold().replace("ё", "е"))


def distance(reference: list[str], hypothesis: list[str]) -> int:
    row = list(range(len(hypothesis) + 1))
    for i, word in enumerate(reference, 1):
        previous, row = row, [i]
        for j, candidate in enumerate(hypothesis, 1):
            row.append(min(row[-1] + 1, previous[j] + 1,
                           previous[j - 1] + (word != candidate)))
    return row[-1]


def run(args: argparse.Namespace) -> dict:
    clips = json.loads((args.clips / "references.json").read_text(encoding="utf-8"))
    reports = {"cpu": [], "d3d11": []}
    with tempfile.TemporaryDirectory(prefix="public-asr-") as temp:
        work = Path(temp)
        for idx, (name, data) in enumerate(clips.items()):
            if args.limit and idx >= args.limit:
                break
            wav = work / name
            shutil.copyfile(args.clips / name, wav)
            prefix = work / wav.stem
            ref = words(data["reference"])
            common = ["-m", str(args.model), "-l", "ru", "-t", "8", "-p", "1"]
            commands = {
                "cpu": [str(args.cpu), *common, "-ng", "-nfa", "-f", str(wav), "-oj",
                        "-of", str(prefix)],
                "d3d11": [str(args.gpu), *common, "-gpu", args.adapter, "-ovtt", str(wav)],
            }
            for mode in list(commands) if idx % 2 == 0 else list(reversed(commands)):
                start = time.perf_counter()
                try:
                    result = subprocess.run(commands[mode], cwd=work, capture_output=True,
                                            timeout=args.timeout)
                except subprocess.TimeoutExpired:
                    reports[mode].append({"clip": name, "failure": "timeout"})
                    continue
                elapsed = time.perf_counter() - start
                if result.returncode:
                    reports[mode].append({"clip": name, "failure": result.returncode,
                                          "diagnostic": (result.stderr + result.stdout)
                                          .decode("utf-8", errors="replace")[-1800:]})
                    continue
                if mode == "cpu":
                    output = prefix.with_suffix(".json")
                    if not output.exists():
                        reports[mode].append({"clip": name, "failure": "missing JSON"})
                        continue
                    segments = json.loads(output.read_text(encoding="utf-8"))["transcription"]
                    hyp = words(" ".join(segment["text"] for segment in segments))
                    timed = all(0 <= s["offsets"]["from"] < s["offsets"]["to"]
                                <= data["samples"] / 16 + 500 for s in segments)
                else:
                    outputs = list(work.glob(wav.stem + "*.webvtt")) + list(
                        work.glob(wav.stem + "*.vtt"))
                    if not outputs:
                        reports[mode].append({"clip": name, "failure": "missing VTT"})
                        continue
                    body = outputs[0].read_text(encoding="utf-8-sig")
                    cues = re.findall(r"(?m)^([\d:.]+) --> ([\d:.]+).*\n([^\n]+)", body)
                    hyp = words(" ".join(cue[2] for cue in cues))
                    timed = body.startswith("WEBVTT") and all(a < b for a, b, _ in cues)
                if not hyp or not timed:
                    reports[mode].append({"clip": name, "failure": "invalid transcript"})
                    continue
                reports[mode].append({"clip": name, "seconds": elapsed,
                                      "audio_seconds": data["samples"] / 16000,
                                      "edits": distance(ref, hyp), "words": len(ref)})
    summary = {}
    for mode, rows in reports.items():
        success = [row for row in rows if "seconds" in row]
        if success:
            wall = [row["seconds"] for row in success]
            summary[mode] = {
                "success": len(success), "attempted": len(rows),
                "median_seconds_per_clip": statistics.median(wall),
                "throughput": sum(row["audio_seconds"] for row in success) / sum(wall),
                "wer_pct": 100 * sum(row["edits"] for row in success)
                / sum(row["words"] for row in success),
            }
    shared = set.intersection(*(
        {row["clip"] for row in rows if "seconds" in row} for rows in reports.values()
    ))
    paired = {}
    if shared:
        for mode, rows in reports.items():
            common = [row for row in rows if row["clip"] in shared]
            wall = sum(row["seconds"] for row in common)
            paired[mode] = {
                "clips": len(common),
                "total_seconds": wall,
                "throughput": sum(row["audio_seconds"] for row in common) / wall,
                "wer_pct": 100 * sum(row["edits"] for row in common)
                / sum(row["words"] for row in common),
            }
    return {"summary": summary, "paired": paired, "runs": reports,
            "comparison": "same weights, different engines; not device-only acceleration"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("clips", "cpu", "gpu", "model", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--adapter", required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=90)
    args = parser.parse_args()
    for name in ("clips", "cpu", "gpu", "model", "output"):
        setattr(args, name, getattr(args, name).resolve())
    result = run(args)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
    print(json.dumps({key: result[key] for key in ("summary", "paired")}, ensure_ascii=True))
    if any("failure" in row for rows in result["runs"].values() for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
