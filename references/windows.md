# Windows audio and video import

Use native Windows Python and the `media-import` executable from PowerShell. A
WSL result does not qualify the native configuration. Make `ffmpeg.exe` and
`ffprobe.exe` visible on the current process's `PATH`. On a clean x64 host,
install the official [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist)
if PyTorch cannot load its DLLs. The Windows-ready package does not request
Docling's diarization extra: frame sampling and ASR do not need its native
`webrtcvad` build. An older package requesting `format-video` may still need
Microsoft C++ Build Tools and a Windows SDK.

## First import on this machine

1. After `inspect`, run `media-import asr-profile status --json`. It reports the
   CPU name and logical cores, available memory, display adapters with drivers,
   installed engine packages, and the ASR device those engines can actually use.
   `device_baseline` is the default route for this platform: on Windows it stays
   `cpu` even when `asr_capability` shows a usable GPU, so do not read the
   baseline as "the best this machine can do". If you need an alternative local
   binary, check it yourself; the report is a starting inventory, not a limit.
   Adapter enumeration alone does not establish that a backend can run inference
   on that GPU.
2. If the matching profile is current, reuse it. If missing, stale, or the user
   requests a new comparison, propose short calibration with public local audio
   and a reference transcript for the languages being tuned. Get approval for
   model downloads and additional dependencies. If calibration is declined,
   proceed with the built-in CPU route without saving a calibrated profile.
3. Compare the built-in GigaAM v3 route for Russian and the multilingual Docling
   Whisper route with relevant local alternatives. These are starting points,
   not a list of permitted engines. The agent may investigate other runtimes,
   models, and GPU APIs for this hardware. Test alternatives in isolation;
   don't present an external experiment as an integrated `media-import` route.
   A compatible timestamped WebVTT from an external local tool can be used via
   the existing transcript workflow. Verify the sidecar's naming, coverage and
   timestamps before treating it as reusable.
4. For every candidate, check conversion success, nonempty speech, and
   compatible timestamps and corpus output. Score WER on public, reference-labelled
   speech using identical normalization. Compare complete import wall times on
   the same input and count successful runs only. Separate download time. A
   candidate should be no more than 2 percentage points worse in WER and at
   least 20% faster at the median of three comparable warmed full imports. Keep
   the baseline when evidence is inconclusive. Confirm actual ASR GPU execution
   against a matched CPU run; decoding acceleration does not count.
5. Show measured trade-offs and save only the routes the user selects, keyed by
   language branch in the local Windows profile. Leave untested branches on the
   built-in route. A saved GPU route is an explicit choice, not a new default.
   If that route becomes unusable, report why and offer rechecking or an explicit
   CPU override. Do not silently drop to CPU. Do not store input audio or
   transcripts in the profile.

After the user selects a verified result, save it with `media-import asr-profile
save --branch 'ru=gigaam:v3_e2e_rnnt:cpu' --confirmed --json` (example syntax;
substitute the actual selection). The branch keys are `ru` and `other`. Windows
imports reuse a current saved profile by default; `--asr-profile off` bypasses
it for an import. Use `media-import asr-profile check --json` to verify its state
without writing. Use `--profile-dir` on profile commands and `--asr-profile-dir`
on imports to test a profile without modifying the user's usual settings.

Continue with `import --dry-run`, approval, `import --confirmed`, and `validate`.
Inspection and dry run do not calibrate or download models. A reusable transcript
still takes priority under the normal transcript policy. An explicit ASR choice
bypasses the saved selection rather than combining settings from both. Read the
manifest for the route actually used.

Ebook image policy `ocr` needs a Windows-compatible checkpoint writer in
`pro-ledin-docling-ebook`. Version 0.2.0 cannot write those checkpoints on
Windows; ask for `referenced` or `skip`, or run ebook OCR on a supported host.

Keep private inputs local. Do not enable a remote inference service without
explicit consent; changing the system driver, global settings, or installing
outside the agreed environment also needs separate approval.
