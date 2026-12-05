#!/usr/bin/env python3
"""Re-derive and check manifest.json against an MSYS2 UCRT64 index.

Reads `ucrt64.db` (a zstd-compressed tar of per-package `desc` files) plus the
manifest, resolves %DEPENDS% from the three declared roots, and reports any
difference. Read-only: it never downloads or writes.

    python resolve-closure.py --db ucrt64.db --manifest manifest.json

Exit codes: 0 identical, 1 differences found, 2 bad input.
"""

from __future__ import annotations

import argparse
import json
import sys
import tarfile
from pathlib import Path

ROOTS = (
    "mingw-w64-ucrt-x86_64-tesseract-ocr",
    "mingw-w64-ucrt-x86_64-tesseract-data-eng",
    "mingw-w64-ucrt-x86_64-tesseract-data-rus",
)


def read_index(db: Path) -> dict[str, dict]:
    packages: dict[str, dict] = {}
    with tarfile.open(db) as tar:
        for member in tar.getmembers():
            if not member.name.endswith("/desc"):
                continue
            text = tar.extractfile(member).read().decode("utf-8", "replace")
            fields: dict[str, list[str]] = {}
            for block in text.split("\n\n"):
                lines = block.strip().splitlines()
                if len(lines) < 2 or not lines[0].startswith("%"):
                    continue
                fields[lines[0].strip("%")] = lines[1:]
            name = (fields.get("NAME") or [""])[0]
            packages[name] = {
                "version": (fields.get("VERSION") or [""])[0],
                "filename": (fields.get("FILENAME") or [""])[0],
                "sha256": (fields.get("SHA256SUM") or [""])[0],
                "bytes": int((fields.get("CSIZE") or ["0"])[0]),
                "depends": fields.get("DEPENDS", []),
                "provides": fields.get("PROVIDES", []),
            }
    return packages


def resolve(packages: dict[str, dict], roots: tuple[str, ...]) -> tuple[set[str], set[str]]:
    providers: dict[str, list[str]] = {}
    for name, pkg in packages.items():
        for provided in pkg["provides"]:
            providers.setdefault(provided.split("=")[0], []).append(name)

    seen: set[str] = set()
    missing: set[str] = set()

    def visit(name: str) -> None:
        if name in seen:
            return
        pkg = packages.get(name)
        if pkg is None:
            for provider in providers.get(name, []):
                visit(provider)
            if name not in providers:
                seen.add(name)
                missing.add(name)
            return
        seen.add(name)
        for dep in pkg["depends"]:
            visit(dep.split("=")[0])

    for root in roots:
        visit(root)
    return seen, missing


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()

    if not args.db.is_file() or not args.manifest.is_file():
        print("bad input: missing db or manifest", file=sys.stderr)
        return 2

    index = read_index(args.db)
    manifest = json.loads(args.manifest.read_text())
    declared = {pkg["name"]: pkg for pkg in manifest["packages"]}

    resolved, missing = resolve(index, ROOTS)
    problems: list[str] = []

    if missing:
        problems.append("unresolved dependencies: " + ", ".join(sorted(missing)))

    # `resolve` records virtual names (e.g. `...-omp`) only when nothing
    # provides them; drop any leftover that is not itself a package name.
    resolved = {name for name in resolved if name in index}

    for name in sorted(resolved - declared.keys()):
        problems.append(f"in index closure but not in manifest: {name}")
    for name in sorted(declared.keys() - resolved):
        problems.append(f"in manifest but not reachable from roots: {name}")

    for name in sorted(resolved & declared.keys()):
        want = declared[name]
        have = index[name]
        for field in ("version", "filename", "sha256", "bytes"):
            if want[field] != have[field]:
                problems.append(f"{name}: {field} manifest={want[field]!r} index={have[field]!r}")

    print(f"roots: {len(ROOTS)}  closure: {len(resolved)}  manifest: {len(declared)}")
    if problems:
        for problem in problems:
            print("DIFF " + problem)
        return 1
    print("manifest matches the index closure exactly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
