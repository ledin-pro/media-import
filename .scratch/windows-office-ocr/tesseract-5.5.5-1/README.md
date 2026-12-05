# Portable Tesseract 5.5.5-1 staging for Windows OCR qualification

Isolated, verified staging of the Tesseract engine plus `eng`/`rus` language data
for the native Windows OCR route in `.scratch/windows-office-ocr/spec.md`.
Nothing here installs anything system-wide, and nothing needs host access beyond
HTTPS to `repo.msys2.org`.

- `manifest.json` — pinned, sealed closure (50 packages, every SHA-256 verified).
- `stage-tesseract.ps1` — download → verify → extract → re-verify into a chosen directory.
- `resolve-closure.py` — re-derive the closure from an `ucrt64.db` and diff it
  against the manifest (read-only; used to prove the 50-package list).
- `selftest.sh` — synthetic archive tests for staging, verification and rejection paths.

## What gets staged

| Path in stage dir | Content |
| --- | --- |
| `bin/` | `tesseract.exe`, `libtesseract-5.5.dll` and the 39 transitive dependency DLLs |
| `share/tessdata/` | `eng.traineddata`, `rus.traineddata`, `osd.traineddata`, `configs/`, `tessconfigs/` |
| `staging-report.json` | per-package hashes, byte counts, tar version, manifest hash |

Totals from the manifest: 50 packages / 70,535,231 downloaded bytes;
135 staged files / 50,523,019 bytes.

Pins: engine `mingw-w64-ucrt-x86_64-tesseract-ocr` **5.5.5-1**; language data
`tesseract-data-eng` and `tesseract-data-rus` **4.1.0-3**. The manifest was
resolved from `%DEPENDS%` of those three roots. `tesseract-ocr` depends on the
virtual `omp` package, which `mingw-w64-ucrt-x86_64-libgomp` 16.2.0-7 provides;
that is why `libgomp-1.dll` is in the closure.

## Provenance and scope of the signature check

- `ucrt64.db` (index) SHA-256 `3297dc5b…d49899`, gpg-verified:
  `gpg --verify ucrt64.db.sig ucrt64.db` → **Good signature**, key
  `5F944B027F7FE2091985AA2EFA11531AA0AA7F57`
  (Christoph Reiter, MSYS2 development key), imported from the signed
  `msys2-keyring-1~20261203-1` package (`…6cc88f665a3cac431`).
- All 50 packages verify against the same key (detached `.sig` next to each).
- What that proves: the packages are what MSYS2 published on 2026-12-04/05.
  What it does not prove: the keyring package itself is delivered over the same
  TLS channel, so the root of trust is **TLS to `repo.msys2.org` plus the pinned
  SHA-256 inventory in this manifest**. The helper does not re-run gpg; it
  enforces the pinned per-file hashes, which is the reproducible guarantee.
  If MSYS2 rotates a package, this manifest fails closed rather than drifting.

## Stage it

```powershell
# from this directory
pwsh -File .\stage-tesseract.ps1 -StageDir D:\tools\tesseract-5.5.5

# if the system tar.exe cannot read .tar.zst in your Windows build
pwsh -File .\stage-tesseract.ps1 -StageDir D:\tools\tesseract-5.5.5 -ZstdExe C:\tools\zstd\zstd.exe

# re-check an existing stage directory without network or writes
pwsh -File .\stage-tesseract.ps1 -StageDir D:\tools\tesseract-5.5.5 -VerifyOnly
```

Downloads are cached next to the stage dir (`<StageDir>-cache`) and re-verified
on every reuse. `-SkipDownload` makes a cold cache a hard error.

### Process-local use

The script prints these; it never edits `PATH`, the registry, or file
associations.

```powershell
$env:PATH = "D:\tools\tesseract-5.5.5\bin;" + $env:PATH
$env:TESSDATA_PREFIX = "D:\tools\tesseract-5.5.5\share\tessdata"
tesseract --version      # expect tesseract 5.5.5
tesseract --list-langs   # expect eng, osd, rus
```

## Safety properties enforced by the helper

- Downloads only the `filename` values listed in `manifest.json`. The base URL
  is fixed to the manifest `source.repo` or an explicit `-BaseUrl`, and is
  validated before use: only an **official HTTPS** base or a **local
  `file://`** source is accepted (a plain-HTTP mirror, an embedded `..`
  segment, or a remote `file://` host is refused). A package `filename` must be
  a bare name — separators, drive letters, and `.`/`..` are rejected — so no URL
  or cache path is ever built from hostile input.
- Verifies size and SHA-256 of every archive before extraction; a failed download
  is deleted, not used.
- Accepts only a whitelisted member list per package. Member names are rejected
  if absolute, drive-qualified, backslash-containing, containing `..`, or empty
  segments — before `tar` runs.
- Extracts into a fresh empty temp dir with `tar -x --no-same-owner` and only the
  whitelisted members.
- After extraction, each file must be a regular file, not a symlink or reparse
  point, must resolve inside the temp dir, and must match its per-file SHA-256.
- Every staged `dest` must be a relative path inside `StageDir`; absolute,
  drive-qualified, or `..`-escaping destinations are refused, so staging can
  never write outside the chosen trees.
- `StageDir` and `CacheDir` must be separate trees; nesting either inside the
  other (or sharing a root) is refused.
- Final pass re-verifies every manifest destination inside the stage dir.
- No pacman, no `.INSTALL` scripts, no post-install hooks, no registry, no
  system `PATH`, no service.

## Verification performed locally (macOS, synthetic + real archives)

Same script, PowerShell 7.5.4, bsdtar 3.5.3 / libarchive 3.7.4. `./selftest.sh`
reproduces the synthetic cases (22/22 passing):

1. Synthetic single-package archive via `file://` mirror → staged, `-VerifyOnly`
   passes, determinism confirmed.
2. Corrupted archive byte → hard failure at "download failed verification".
3. Archive containing a symlink member → hard failure at "extracted member is a
   link".
4. Manifest with `../../etc/passwd` member → hard failure at "parent traversal".
5. `-SkipDownload` with a cold cache → hard failure.
6. **Full real closure** from a local `file://` mirror of the 50 verified
   packages → `staged 135 files, 50,523,019 bytes from 50 packages`, 41 entries
   in `bin/`, `eng/osd/rus` traineddata present. Repeated with `-ZstdExe` →
   byte-identical tree. `-VerifyOnly` passes 135/135.
7. One real package fetched over **HTTPS** from `repo.msys2.org` through the
   normal download path → hash verified and staged.
8. PE import scan of every staged `.exe`/`.dll`: **no unresolved non-system
   imports** (only `KERNEL32`, `api-ms-win-crt-*`, `GDI32`, `USER32`, `WS2_32`,
   `ole32`, `CRYPT32`, etc. remain), i.e. the DLL set is complete.
9. `resolve-closure.py` against the pinned `ucrt64.db` → "manifest matches the
   index closure exactly" (3 roots → 50 packages).
10. Input/output containment: a package `filename` or staged `dest` that is
    absolute, drive-qualified, separator-bearing, or `..`-escaping is refused
    before any write; a `StageDir`/`CacheDir` pair that is nested or identical
    is refused. No escaped file appears outside the chosen trees.
11. URL provenance: a plain-HTTP base, a base URL with a `..` segment, and a
    remote `file://` host are all refused; a local `file://` source still
    stages.

Not yet run on Windows itself: `tesseract --version` / `--list-langs` and an OCR
pass are the host-side acceptance step, and are for the OCR fixture agent to
perform. `libarchive`'s own package trips a bsdtar listing quirk (nonzero exit on
`-t` while extraction succeeds); the helper warns and lets per-file hashes decide,
which is why no failure was hidden in the real run.

## Deliberate limits

- x64 UCRT64 packages only; no i686, CLANG64, or MSYS runtime.
- `eng`/`rus`/`osd` only. Other languages would change the closure and the pin.
- No training tools staged beyond `tesseract.exe`; the archive still ships them,
  but only the binary and its DLLs are copied out.
- TLS trust for the initial download is not independently audited; see scope above.
