"""Extract a deterministic smoke subset from the pinned Google FLEURS ru_ru test set."""

import argparse
import csv
import hashlib
import json
import shutil
import tarfile
from pathlib import Path, PurePosixPath

ARCHIVE_SHA256 = "8a0d6a0d23c3421f50c575bcf65d875cd19dadae2f7cabb415024f81b65178b1"
TSV_SHA256 = "cd54f261220f49afbb4c128633a737eca4a22f6c0a8233d3cc891478d06676e6"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tsv", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    for path, digest in ((args.archive, ARCHIVE_SHA256), (args.tsv, TSV_SHA256)):
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                parser.error(f"{path.name} does not match the pinned FLEURS ru_ru test revision")
    seen: set[str] = set()
    clips = {}
    with args.tsv.open(encoding="utf-8", newline="") as source:
        for row in csv.reader(source, delimiter="\t", quoting=csv.QUOTE_NONE):
            sentence_id, name, _, reference, _, samples, *_ = row
            if sentence_id in seen or not 80000 <= int(samples) <= 160000:
                continue
            if not name.removesuffix(".wav").isdigit() or not name.endswith(".wav"):
                parser.error("invalid WAV name in TSV")
            seen.add(sentence_id)
            clips[name] = {"reference": reference, "samples": int(samples)}
            if len(clips) == 20:
                break
    if len(clips) != 20 or next(iter(clips)) != "13632175593719991398.wav":
        parser.error("unexpected sample selection")

    args.output.mkdir()
    extracted: set[str] = set()
    with tarfile.open(args.archive, mode="r|gz") as archive:
        for member in archive:
            name = PurePosixPath(member.name).name
            if name not in clips:
                continue
            if name in extracted or not member.isfile() or not 0 < member.size <= 2_000_000:
                parser.error(f"unexpected member for {name}")
            wav = archive.extractfile(member)
            if wav is None:
                parser.error(f"missing content for {name}")
            destination = args.output / name
            with wav, destination.open("xb") as output:
                shutil.copyfileobj(wav, output)
            with destination.open("rb") as output:
                clips[name]["sha256"] = hashlib.file_digest(output, "sha256").hexdigest()
            extracted.add(name)
    if extracted != clips.keys():
        parser.error("archive is missing selected clips")
    (args.output / "references.json").write_text(
        json.dumps(clips, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
